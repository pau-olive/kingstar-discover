# requirements: playwright
# tier: 4
# domain: rossmann.de
"""Scraper de rossmann.de (drogueria, Alemania).

ACCESO (medido 2026-10-02 desde este servidor, misma IP, sin proxy):
    httpx + cabeceras completas .................... 403 (cuerpo vacio, 0 bytes)
    httpx sobre /robots.txt y /sitemap.xml ......... 403
    Chrome real CON pantalla (Xvfb) ................ 200               <- via buena
No hay API/XHR de catalogo: el listado es Next.js servido ya renderizado sobre
Hybris (los unicos fetch son /api/cart, /api/hybris-session y los labels i18n de
api-ocm-de-prod.rossmann.net). De ahi el tier 4.

ESTRUCTURA DEL LISTADO (verificada 2026-10-02):
  scope  : [data-testid="categoryPage"]  (deja fuera banners y carruseles)
  tarjeta: [data-testid="product-card"]
  nombre : atributos `data-item-brand` + `data-item-name` de la tarjeta.
           NO se usa el <div> del titulo: viene recortado a 2 lineas con un
           degradado CSS (fallo 3 de la auditoria, nombre truncado).
  precio : el <span class="sr-only"> "Aktueller Artikelpreis: 18,40 EUR" que hay
           dentro de [data-testid="product-price"].  El numero VISIBLE esta
           partido en trozos ("18" "." "40" "EUR") y concatenarlo da "18.40".
           Se descartan a proposito:
             [data-testid="product-strikethrough-price"] -> "Ehemaliger Preis"
             [data-testid="product-baseprice"]           -> "(1L = 613,33 EUR)",
                                                            precio por unidad
           Verificado contra ficha (ver abajo).
  ean    : `data-item-ean` de la tarjeta, validado con el digito de control GS1.
           Es el EAN de verdad: la URL del producto es /p/<ean>.
           `data-item-id` ("038194") es el id interno de Rossmann y NO se emite.
           Nunca se emite `asin`.
  imagen : `src` del <img> (www.rossmann.de/media-neu/..., absoluta).
  url    : href del enlace del bloque [data-testid="product-brandAndName"].

PAGINACION: `?pageIndex=N` (base 0), 24 productos por pagina. La propia web
pinta pageIndex=0..4 en [data-testid="search-page-N"]. `pageSize` no sirve: el
servidor lo ignora y sigue devolviendo 24.
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

BASE_URL = "https://www.rossmann.de"
LOCALE = "de-DE"
TIMEZONE = "Europe/Berlin"
MAX_PAGES = 8
SCRAPE_PAGES = 2

_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                 "25", "26", "27", "28", "29")


def _gtin(valor):
    """GTIN-13/14 utilizable, o "". Mismo criterio que backend/app/ean_utils.py."""
    c = "".join(ch for ch in str(valor or "") if ch.isdigit())
    if len(c) not in (8, 12, 13, 14) or set(c) == {"0"}:
        return ""
    d = [int(x) for x in c]
    cuerpo = d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    if (10 - suma % 10) % 10 != d[-1]:
        return ""
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _RESTRINGIDOS:
        return ""
    return c


_JS_EXTRACT = r"""
() => {
  const scope = document.querySelector('[data-testid="categoryPage"]')
             || document.querySelector('[data-testid="searchPage"]')
             || document.body;
  if (!scope) return [];
  const cards = Array.from(scope.querySelectorAll('[data-testid="product-card"]'));
  const clean = s => (s || "").replace(/ /g, " ").replace(/\s+/g, " ").trim();
  const out = [];
  for (const card of cards) {
    const marca = clean(card.getAttribute("data-item-brand"));
    const base = clean(card.getAttribute("data-item-name"));
    let nombre = (marca && base && !base.toLowerCase().startsWith(marca.toLowerCase()))
               ? (marca + " " + base) : (base || marca);
    if (!nombre) {
      const h = card.querySelector('[data-testid="product-brandAndName"]');
      nombre = h ? clean(h.textContent) : "";
    }

    // Precio de venta: el sr-only "Aktueller Artikelpreis: X €".
    let precio = "";
    const zona = card.querySelector('[data-testid="product-price"]');
    if (zona) {
      const z = zona.cloneNode(true);
      const tachado = z.querySelector('[data-testid="product-strikethrough-price"]');
      if (tachado) tachado.remove();
      for (const sr of z.querySelectorAll(".sr-only")) {
        const t = clean(sr.textContent);
        const m = t.match(/(\d[\d.\s]*(?:,\d{1,2})?)\s*€/);
        if (m && /artikelpreis|aktueller/i.test(t)) { precio = m[1] + " €"; break; }
      }
      if (!precio) {
        // Respaldo: texto del bloque sin el tachado. Ojo: llega partido.
        const t = clean(z.textContent);
        const m = t.match(/(\d[\d.\s]*(?:,\d{1,2})?)\s*€/);
        if (m) precio = m[1] + " €";
      }
    }

    let url = "";
    const a = card.querySelector('[data-testid="product-brandAndName"] a[href]')
           || card.querySelector('a[href*="/p/"]');
    if (a) { try { url = a.href; } catch (e) { url = a.getAttribute("href") || ""; } }

    let imagen = "";
    const img = card.querySelector('[data-testid="product-image"] img')
             || card.querySelector("img");
    if (img) {
      imagen = img.getAttribute("src") || img.getAttribute("data-src") || "";
      if (imagen.startsWith("data:")) {
        const ss = img.getAttribute("srcset") || "";
        imagen = ss ? ss.split(",")[0].trim().split(/\s+/)[0] : "";
      }
    }

    out.push({nombre: nombre, precio: precio, imagen: imagen, url: url,
              ean: clean(card.getAttribute("data-item-ean"))});
  }
  return out;
}
"""


def _limpiar(data, base_url):
    out, vistos = [], set()
    for d in data or []:
        if not isinstance(d, dict):
            continue
        n = re.sub(r"\s+", " ", str(d.get("nombre") or "")).strip()
        p = re.sub(r"\s+", " ", str(d.get("precio") or "")).strip()
        if not n or not p or not any(c.isdigit() for c in p):
            continue
        u = str(d.get("url") or "").strip()
        if u.startswith("/"):
            u = BASE_URL + u
        # El href lleva `?rm_tt=<JWT>` de retail media (cientos de bytes, caduca):
        # nos quedamos con la ruta canonica /de/<slug>/p/<ean>.
        u = u.split("#")[0].split("?")[0]
        i = str(d.get("imagen") or "").strip()
        if i.startswith("//"):
            i = "https:" + i
        elif i.startswith("/"):
            i = BASE_URL + i
        clave = u or (n + "|" + p)
        if clave in vistos:
            continue
        vistos.add(clave)
        prod = {"nombre": n, "precio": p, "imagen": i, "url": u or base_url}
        ean = _gtin(d.get("ean"))
        if ean:
            prod["ean"] = ean
        out.append(prod)
    return out


async def _extract_from_page(page) -> list:
    try:
        data = await page.evaluate(_JS_EXTRACT)
    except Exception:
        return []
    try:
        url = page.url
    except Exception:
        url = BASE_URL
    return _limpiar(data, url)


# --- Chrome real con pantalla (Xvfb) -----------------------------------------
# Medido el 2026-10-02 desde este servidor, misma IP, SIN proxy:
#   httpx con cabeceras completas .................. 403 (reto anti-bot)
#   Chrome real --headless=new ..................... 403
#   Chrome real CON pantalla (Xvfb) ................ 200
# El discriminante es tener display, no la IP. Mismo patron que desbloqueo
# hornbach.se, pccomponentes.com y decathlon.es.

_CHALLENGE_MARKS = ("just a moment", "nur einen moment", "un momento",
                    "attention required", "access denied", "sicherheits-check",
                    "checking your browser", "verifying you are human",
                    "wird ueberprueft", "pardon our interruption")

_XVFB_DISPLAY = ":98"
_XVFB_PROC = None


def _ensure_display() -> bool:
    """Chrome DEBE tener pantalla. En Linux sin DISPLAY arranca un Xvfb."""
    global _XVFB_PROC
    if sys.platform.startswith("win") or sys.platform == "darwin":
        return True
    if os.environ.get("DISPLAY") and os.path.exists(
            "/tmp/.X11-unix/X" + os.environ["DISPLAY"].lstrip(":").split(".")[0]):
        return True
    if _XVFB_PROC is not None and _XVFB_PROC.poll() is None:
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return True
    if os.path.exists("/tmp/.X%s-lock" % _XVFB_DISPLAY.lstrip(":")):
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return True
    try:
        _XVFB_PROC = subprocess.Popen(
            ["Xvfb", _XVFB_DISPLAY, "-screen", "0", "1366x900x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(2)
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return _XVFB_PROC.poll() is None
    except Exception:
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


_CHROME_CANDIDATES = [
    "/usr/bin/google-chrome-stable", "/usr/bin/google-chrome",
    "/opt/google/chrome/chrome",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]

_LAUNCH_ARGS = [
    "--no-sandbox", "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
    "--no-first-run", "--no-default-browser-check",
    "--window-size=1366,900", "--lang=" + LOCALE,
]

_FRESH = {"pw": None, "browser": None, "ctx": None, "page": None}
_FRESH_LOCK = asyncio.Lock()


async def _fresh_page():
    """Sesion propia de Chrome real con pantalla. El reto se resuelve una vez y
    la cookie vale para las URLs siguientes. Sin Chrome real -> None (mejor
    nada que un precio inventado)."""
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
        try:
            await pw.stop()
        except Exception:
            pass
        return None
    ctx = await browser.new_context(locale=LOCALE, timezone_id=TIMEZONE,
                                    viewport={"width": 1366, "height": 900})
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


async def _is_challenged(page) -> bool:
    try:
        title = (await page.title() or "").lower()
    except Exception:
        title = ""
    if any(m in title for m in _CHALLENGE_MARKS):
        return True
    try:
        head = (await page.content())[:8000].lower()
    except Exception:
        return False
    return any(m in head for m in _CHALLENGE_MARKS) or "challenge-platform" in head


async def _load(page, url: str) -> list:
    """Carga `url`, espera a que caiga el reto y extrae. Nunca cierra `page`."""
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    except Exception:
        pass
    deadline = time.time() + 40
    libre = 0
    while time.time() < deadline:
        productos = await _extract_from_page(page)
        if productos:
            return productos
        if await _is_challenged(page):
            libre = 0
        else:
            libre += 1
            if libre >= 4:
                return []
        await page.wait_for_timeout(1500)
    return []


async def _fetch_fresh(url: str) -> list:
    if not url or not url.startswith("http"):
        return []
    async with _FRESH_LOCK:
        page = await _fresh_page()
        if page is None:
            return []
        return await _load(page, url)


# --- Puntos de entrada del contrato KSD --------------------------------------

async def extract_products(page) -> list:
    """Lo llama el worker de KSD sobre la pagina ya cargada. NUNCA cierra `page`.

    Si la pagina trae el reto anti-bot, abre una sesion propia de Chrome real con
    pantalla y la recarga. Si no consigue dato FRESCO devuelve [] -- jamas un
    precio cacheado.
    """
    productos = await _extract_from_page(page)
    if productos:
        return productos
    try:
        url = page.url or ""
    except Exception:
        url = ""
    if not url.startswith("http"):
        return []
    if not await _is_challenged(page):
        return []
    return await _fetch_fresh(url)


def _page_url(cat_url: str, idx: int) -> str:
    """`?pageIndex=N` tal cual lo pinta la web. `pageSize` NO se toca: el
    servidor lo ignora (con pageSize=48 sigue devolviendo 24 productos)."""
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
         if k != "pageIndex"]
    q += [("pageIndex", str(idx))]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


async def discover_listing_urls(page, cat_url: str) -> list:
    """Paginacion `?pageIndex=N` (base 0), 24 productos por pagina."""
    return [_page_url(cat_url, n) for n in range(MAX_PAGES)]


async def scrape(url: str) -> list:
    """Camino de prueba / standalone: sesion propia de Chrome real con pantalla."""
    try:
        page = await _fresh_page()
        if page is None:
            return []
        tiene_pag = "pageIndex=" in (urlsplit(url).query or "")
        paginas = [url] if tiene_pag else [_page_url(url, n) for n in range(SCRAPE_PAGES)]
        todos, vistos = [], set()
        for i, u in enumerate(paginas):
            if i:
                await page.wait_for_timeout(2500)
            nuevos = [p for p in await _load(page, u) if p.get("url") not in vistos]
            for p in nuevos:
                vistos.add(p.get("url"))
            todos.extend(nuevos)
            if not nuevos:
                break
        return todos
    finally:
        await _close_fresh()


async def _main():
    urls = sys.argv[1:] or [BASE_URL + "/de/make-up/c/olcat1_1"]
    todos = []
    for u in urls:
        todos.extend(await scrape(u))
    print(json.dumps(todos, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(_main())
