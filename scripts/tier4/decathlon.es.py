# requirements: playwright
# tier: 4
# domain: decathlon.es
"""
Script de scraping para decathlon.es.

Cloudflare (managed challenge en TODA la zona, incluido /robots.txt) protege la
web. Medido el 2026-10-01 desde este servidor, misma IP, SIN proxy:

    httpx + cabeceras completas (Sec-Fetch-*, sec-ch-ua) ... 403  (cf-mitigated: challenge,
                                                                   cType "managed", 6 KB)
    httpx sobre /robots.txt y sobre rutas /api/ ............ 403  (mismo challenge)
    Chromium bundled headless .............................. 403  (challenge clavado)
    Chrome real --headless=new ............................. 403  (challenge clavado)
    Chrome real CON pantalla (Xvfb) ........................ 200  en ~3 s           ← vía buena

El discriminante NO es la IP (se probaron IPs de proxy: mismo 403), es el binario:
Chrome de verdad con display resuelve el challenge solo en 1-2 s.

No hay API/XHR de catálogo que llamar: la web es Next.js con App Router (RSC), el
listado llega renderizado en el HTML y los únicos fetch del navegador son de CMS
(/api/cms/...) y cross-selling. O sea: el DOM del listado es la fuente.

Estructura del listado (verificada 2026-10-01):
  scope  : #product-list ul.product-grid     (deja fuera carruseles de cross-sell)
  tarjeta: article.product-card
  nombre : h2 > a   (completo, sin truncar; aria-label dice lo mismo)
  precio : span.vp-price-amount      ← precio de VENTA
           el tachado es span.vp-price-barred-amount, que NO lleva la clase
           `vp-price-amount` (solo el modificador `vp-price-amount--small`), así que
           con `.vp-price-amount` nunca se cuela. Dentro hay un <span class="sr-only">
           "Precio actual {{currentPrice}}" que HAY que quitar antes de leer el texto.
           Verificado contra ficha: listado 1540,00 € PDP 1540,00 €
           (tachado 2799,00 €) en /es/p/bicicleta-electrica-carretera-van-rysel-...
  imagen : img.product-card-image__img — `src` ya es absoluta (contents.mediadecathlon.com);
           se prefiere la variante ~640 px del srcset para no servir el f=3000x0.
  url    : el href del título, /es/p/<slug>/<id>/<modelo>

Sin `ean` ni `asin`: ni la tarjeta ni la ficha publican GTIN (no hay JSON-LD Product
con gtin13 en la PDP), y el id de la URL (345068, m8788538, c30c27m9026813) es
interno de Decathlon. Inventarlo provocaría matches falsos contra Amazon.

Paginación REAL (comprobada: 0 productos solapados entre página 1 y 2):
  ?from=<offset>&size=40 — `size` está topado en 40 por el servidor (size=120
  devuelve 40). La web solo pinta el enlace "siguiente".
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

BASE_URL = "https://www.decathlon.es"
PAGE_SIZE = 40
MAX_PAGES = 5
SCRAPE_PAGES = 2   # en prueba/standalone: 2 páginas, para no bombardear la web

_CHALLENGE_MARKS = ("just a moment", "un momento", "attention required",
                    "checking your browser", "verifying you are human")

SEL_SCOPE = "#product-list ul.product-grid"
SEL_CARD = "article.product-card"

# ── Extractor único (mismo JS para el worker y para scrape()) ────────────────

_JS_EXTRACT = r"""
() => {
  const scope = document.querySelector("#product-list ul.product-grid")
             || document.querySelector("#product-list")
             || document.querySelector(".product-listing__products");
  if (!scope) return [];
  const cards = Array.from(scope.querySelectorAll("article.product-card"));

  // Texto de un nodo de precio quitando el <span class="sr-only"> que Decathlon
  // mete dentro ("Precio actual {{currentPrice}}" / "Precio anterior").
  const priceText = el => {
    if (!el) return "";
    const c = el.cloneNode(true);
    c.querySelectorAll(".sr-only").forEach(s => s.remove());
    return (c.textContent || "").replace(/\s+/g, " ").trim();
  };

  const out = [];
  for (const card of cards) {
    const a = card.querySelector("h2 a[href], h3 a[href]")
           || card.querySelector(".product-card-details__item__title a[href]");
    let nombre = a ? (a.textContent || "").replace(/\s+/g, " ").trim() : "";
    if (!nombre && a) nombre = (a.getAttribute("aria-label") || "").trim();
    if (!nombre) {
      const img0 = card.querySelector("img[alt]");
      if (img0) nombre = (img0.getAttribute("alt") || "").replace(/ picture$/, "").trim();
    }

    // Precio de venta. `.vp-price-amount` excluye el tachado por construcción.
    // Si hubiera varios (rango "desde X"), se queda el MÍNIMO real de venta.
    const zone = card.querySelector(".product-card-details__item__price") || card;
    let nodes = Array.from(zone.querySelectorAll("span.vp-price-amount"));
    if (!nodes.length) nodes = Array.from(card.querySelectorAll("span.vp-price-amount"));
    let precio = "";
    if (nodes.length === 1) {
      precio = priceText(nodes[0]);
    } else if (nodes.length > 1) {
      let best = null, bestVal = Infinity;
      for (const n of nodes) {
        const t = priceText(n);
        const m = t.replace(/\u00a0/g, " ").match(/(\d[\d .]*)(?:,(\d{1,2}))?/);
        if (!m) continue;
        const val = parseFloat(m[1].replace(/[ .]/g, "") + "." + (m[2] || "0"));
        if (isFinite(val) && val > 0 && val < bestVal) { bestVal = val; best = t; }
      }
      precio = best || priceText(nodes[0]);
    }

    // Imagen: evitar lazyload/placeholder y el f=3000x0 del src.
    let imagen = "";
    const img = card.querySelector("img.product-card-image__img") || card.querySelector("img");
    if (img) {
      const ss = img.getAttribute("srcset") || "";
      if (ss) {
        const cands = ss.split(",").map(s => s.trim()).filter(Boolean).map(s => {
          const parts = s.split(/\s+/);
          return { u: parts[0], w: parseInt(parts[1] || "0", 10) || 0 };
        }).filter(c => c.u && !c.u.startsWith("data:"));
        if (cands.length) {
          cands.sort((x, y) => Math.abs(x.w - 640) - Math.abs(y.w - 640));
          imagen = cands[0].u;
        }
      }
      if (!imagen) {
        imagen = img.getAttribute("src") || img.getAttribute("data-src")
              || img.getAttribute("data-original") || "";
        if (imagen.startsWith("data:")) imagen = "";
      }
      if (imagen && !/^https?:/.test(imagen)) {
        try { imagen = new URL(imagen, location.origin).href; } catch (e) {}
      }
    }

    let url = "";
    if (a) { try { url = a.href; } catch (e) { url = a.getAttribute("href") || ""; } }

    if (nombre && precio) out.push({ nombre, precio, imagen, url });
  }
  return out;
}
"""


async def _extract_from_page(page) -> list:
    try:
        data = await page.evaluate(_JS_EXTRACT)
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    productos = []
    vistos = set()
    for d in data:
        if not isinstance(d, dict):
            continue
        n = re.sub(r"\s+", " ", str(d.get("nombre") or "")).strip()
        p = re.sub(r"\s+", " ", str(d.get("precio") or "")).strip()
        if not n or not p or not any(c.isdigit() for c in p):
            continue
        u = str(d.get("url") or "").strip()
        i = str(d.get("imagen") or "").strip()
        if u and u.startswith("/"):
            u = BASE_URL + u
        if i and i.startswith("//"):
            i = "https:" + i
        elif i and i.startswith("/"):
            i = BASE_URL + i
        clave = u or (n + "|" + p)
        if clave in vistos:
            continue
        vistos.add(clave)
        # Sin `ean`/`asin` a propósito: ver docstring.
        productos.append({"nombre": n, "precio": p, "imagen": i, "url": u})
    return productos


async def _is_challenged(page) -> bool:
    try:
        title = (await page.title() or "").lower()
    except Exception:
        title = ""
    if any(m in title for m in _CHALLENGE_MARKS):
        return True
    try:
        head = (await page.content())[:6000].lower()
    except Exception:
        return False
    return any(m in head for m in _CHALLENGE_MARKS) or "challenge-platform" in head


# ── Sesión propia de Chrome real (con pantalla) ──────────────────────────────

_XVFB_DISPLAY = ":98"
_XVFB_PROC = None


def _ensure_display() -> bool:
    """En Linux sin DISPLAY arranca un Xvfb. Chrome DEBE tener pantalla."""
    global _XVFB_PROC
    if sys.platform.startswith("win") or sys.platform == "darwin":
        return True
    if _XVFB_PROC is not None and _XVFB_PROC.poll() is None:
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return True
    lock = "/tmp/.X%s-lock" % _XVFB_DISPLAY.lstrip(":")
    if os.path.exists(lock):
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return True
    try:
        _XVFB_PROC = subprocess.Popen(
            ["Xvfb", _XVFB_DISPLAY, "-screen", "0", "1920x1080x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(2)
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return _XVFB_PROC.poll() is None
    except Exception:
        # Último recurso: el DISPLAY que ya traiga el entorno (PC con escritorio).
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


_CHROME_CANDIDATES = [
    "/usr/bin/google-chrome-stable", "/usr/bin/google-chrome",
    "/opt/google/chrome/chrome",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]

_LAUNCH_ARGS = [
    "--no-sandbox", "--disable-dev-shm-usage", "--lang=es-ES",
    "--disable-blink-features=AutomationControlled",
    "--no-first-run", "--no-default-browser-check",
    "--window-size=1920,1080",
]

_FRESH = {"pw": None, "browser": None, "ctx": None, "page": None}
_FRESH_LOCK = asyncio.Lock()


async def _fresh_page():
    """Chrome real con pantalla, sesión persistente (el challenge se resuelve una
    vez y el cookie __cf_bm vale para las URLs siguientes)."""
    if _FRESH["page"] is not None:
        try:
            await _FRESH["page"].evaluate("1")
            return _FRESH["page"]
        except Exception:
            await _close_fresh()

    if not _ensure_display():
        return None

    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    browser = None
    try:
        browser = await pw.chromium.launch(channel="chrome", headless=False, args=_LAUNCH_ARGS)
    except Exception:
        for exe in _CHROME_CANDIDATES:
            if not os.path.exists(exe):
                continue
            try:
                browser = await pw.chromium.launch(executable_path=exe, headless=False,
                                                   args=_LAUNCH_ARGS)
                break
            except Exception:
                continue
    if browser is None:
        # Sin Chrome real no se pasa el challenge. Mejor nada que dato inventado.
        try:
            await pw.stop()
        except Exception:
            pass
        return None

    ctx = await browser.new_context(locale="es-ES", timezone_id="Europe/Madrid",
                                    viewport={"width": 1920, "height": 1080})
    page = await ctx.new_page()
    _FRESH.update({"pw": pw, "browser": browser, "ctx": ctx, "page": page})
    return page


async def _close_fresh():
    for key, closer in (("browser", "close"), ("pw", "stop")):
        obj = _FRESH.get(key)
        if obj is not None:
            try:
                await getattr(obj, closer)()
            except Exception:
                pass
    _FRESH.update({"pw": None, "browser": None, "ctx": None, "page": None})


async def _load(page, url: str) -> list:
    """Carga `url` en `page`, espera a que caiga el challenge y extrae."""
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    except Exception:
        pass
    deadline = time.time() + 35
    libre = 0
    while time.time() < deadline:
        try:
            if await page.query_selector(SEL_CARD):
                return await _extract_from_page(page)
        except Exception:
            pass
        if await _is_challenged(page):
            libre = 0
        else:
            # Cargada y sin challenge: damos 3 s de gracia al render. Si no salen
            # tarjetas, esta categoría simplemente no tiene productos.
            libre += 1
            if libre >= 3:
                return await _extract_from_page(page)
        await page.wait_for_timeout(1000)
    return []


async def _fetch_fresh(url: str) -> list:
    if not url or not url.startswith("http"):
        return []
    async with _FRESH_LOCK:
        page = await _fresh_page()
        if page is None:
            return []
        return await _load(page, url)


def _page_url(cat_url: str, offset: int) -> str:
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
         if k not in ("from", "size")]
    q += [("from", str(offset)), ("size", str(PAGE_SIZE))]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


# ── Puntos de entrada del contrato KSD ───────────────────────────────────────

async def extract_products(page) -> list:
    """Lo llama el worker de KSD sobre la página ya cargada. **Nunca cierra `page`.**"""
    productos = await _extract_from_page(page)
    if productos:
        return productos

    try:
        url = page.url or ""
    except Exception:
        url = ""
    if not url.startswith("http"):
        return []

    # ¿Estaba bloqueado, o es que la categoría no tiene productos?
    if not await _is_challenged(page):
        return []

    # Reintento con Chrome real + pantalla (dato FRESCO o nada).
    return await _fetch_fresh(url)


async def discover_listing_urls(page, cat_url: str) -> list:
    """Paginación por querystring: ?from=<offset>&size=40 (size topado en 40).

    Se emite la página 1 y las siguientes mientras la web pinte el enlace
    "siguiente", con tope en MAX_PAGES para no bombardear.
    """
    urls = [_page_url(cat_url, 0)]
    try:
        hrefs = await page.eval_on_selector_all(
            'a[href*="from="]', "els => els.map(e => e.href)")
    except Exception:
        hrefs = []
    if not hrefs:
        return urls
    for n in range(1, MAX_PAGES):
        urls.append(_page_url(cat_url, n * PAGE_SIZE))
    return urls


async def scrape(url: str) -> list:
    """Camino de prueba / standalone: sesión propia de Chrome real con pantalla.

    Recorre la paginación hasta MAX_PAGES o hasta que una página no aporte nada
    nuevo. Se cierra al salir para que cada llamada sea autocontenida.
    """
    try:
        page = await _fresh_page()
        if page is None:
            return []
        tiene_pag = "from=" in url
        todos, vistos = [], set()
        offsets = [0] if tiene_pag else [n * PAGE_SIZE for n in range(SCRAPE_PAGES)]
        for idx, off in enumerate(offsets):
            u = url if tiene_pag else _page_url(url, off)
            if idx:
                await page.wait_for_timeout(1200)   # ≤ 1 petición/segundo
            lote = await _load(page, u)
            nuevos = [p for p in lote if p.get("url") not in vistos]
            for p in nuevos:
                vistos.add(p.get("url"))
            todos.extend(nuevos)
            if not nuevos:
                break
        return todos
    finally:
        await _close_fresh()


async def _main():
    urls = sys.argv[1:] or [BASE_URL + "/es/deportes/ciclismo/bicicletas-electricas"]
    todos = []
    for u in urls:
        todos.extend(await scrape(u))
    print(json.dumps(todos, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(_main())
