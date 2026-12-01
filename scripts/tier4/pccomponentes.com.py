# requirements: playwright
# tier: 4
# domain: pccomponentes.com
"""
Script de scraping para pccomponentes.com.

Cloudflare (Enterprise) protege el catálogo. Medido el 2026-10-01 desde este
mismo servidor, misma IP, sin proxy:

    httpx / requests  .............. 403  (cf-mitigated: challenge)
    Chromium bundled headless ...... 403  ("Un momento…", no se resuelve en 30 s)
    Chrome real --headless=new ..... 403  ("Un momento…", no se resuelve en 30 s)
    Chrome real CON pantalla ....... 200  en 1,7 s, sin challenge        ← vía buena

O sea: el discriminante NO es la IP (el README viejo decía que sí, y es falso:
la misma IP de datacenter pasa sin Tor), es el binario. Chrome de verdad con un
display real/Xvfb pasa el challenge solo; cualquier variante headless no.

Estrategia:
  1. DOM del `page` que ya trae el worker (en producción es Chrome real visible
     vía `browser/anti_detect.py::launch_browser_session`, así que suele bastar).
  2. Si ese page viene bloqueado por Cloudflare, abrimos NOSOTROS una sesión de
     Chrome real con pantalla (Xvfb en Linux) y releemos la URL. Sesión
     persistente: el challenge se resuelve una vez y vale para el resto de URLs.
  3. Si tampoco hay datos frescos → lista VACÍA.

NO hay fallback a archive.org (lo había hasta la v16). Devolvía precios de
Wayback de hace meses sin marcarlos, y para un sistema de arbitraje eso es
peor que no devolver nada: se calculan márgenes sobre precios que ya no existen.
Ahora, si no hay dato fresco, no hay dato.
"""
import asyncio
import json
import os
import subprocess
import sys
import time

BASE_URL = "https://www.pccomponentes.com"

# Ámbito del listado: el grid real de la categoría. Deja fuera los carruseles
# de cross-sell / "también te puede interesar", que usan la misma tarjeta.
SEL_SCOPE = "#product-listing-product-grid, #product-listing-product-list"
# `product-card` es la clase BEM sin hash. Las hasheadas (`productCard-Y_mbUE`,
# antes `container-iTDhwB`) rotan en cada deploy: ya rompieron el script una vez.
SEL_CARD = "div.product-card"

_CHALLENGE_MARKS = ("just a moment", "un momento", "attention required",
                    "checking your browser", "verifying you are human")

# ── Extractor único (mismo código para el worker y para scrape()) ────────────

_JS_EXTRACT = r"""
() => {
  const SCOPE_SEL = "#product-listing-product-grid, #product-listing-product-list";
  const scope = document.querySelector(SCOPE_SEL) || document;
  let cards = Array.from(scope.querySelectorAll("div.product-card"));
  if (!cards.length) {
    // por si algún día cae la clase BEM y solo queda la hasheada
    cards = Array.from(scope.querySelectorAll('div[class*="productCard-"]'));
  }
  const txt = el => (el && el.textContent ? el.textContent.trim() : "");
  const out = [];
  for (const c of cards) {
    const tEl = c.querySelector("h3.product-card__title")
             || c.querySelector('[class*="product-card__title"]');
    const imgEl = c.querySelector(".product-card__img-container img")
               || c.querySelector("img");
    // Precio de VENTA. `data-e2e="price-card"` es el id de test de la web y es
    // estable; el tachado es `data-e2e="crossedPrice"` (.crossedOutPrice-*) y
    // nunca casa con estos selectores. Verificado contra ficha: listado 69,99 €
    // PDP 69,99 € (PVPR tachado 94,99 €).
    const pEl = c.querySelector('[data-e2e="price-card"]')
             || c.querySelector('span[class*="priceBase-"]');

    let nombre = txt(tEl);
    if (!nombre && imgEl) nombre = (imgEl.getAttribute("title") || imgEl.getAttribute("alt") || "").trim();

    const precio = txt(pEl);

    let imagen = "";
    if (imgEl) {
      imagen = imgEl.getAttribute("src") || imgEl.getAttribute("data-src") || "";
      if ((!imagen || imagen.startsWith("data:")) && imgEl.getAttribute("srcset")) {
        imagen = imgEl.getAttribute("srcset").split(",")[0].trim().split(" ")[0];
      }
      if (imagen && !/^https?:/.test(imagen)) {
        try { imagen = new URL(imagen, location.origin).href; } catch (e) {}
      }
    }

    let url = "";
    const a = c.closest("a[href]") || c.querySelector("a[href]");
    if (a) url = a.href;

    if (nombre && precio) out.push({nombre, precio, imagen, url});
  }
  return out;
}
"""

async def _extract_from_page(page) -> list[dict]:
    try:
        data = await page.evaluate(_JS_EXTRACT)
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    productos = []
    for d in data:
        if not isinstance(d, dict):
            continue
        n = str(d.get("nombre") or "").strip()
        p = str(d.get("precio") or "").strip()
        if not n or not p:
            continue
        u = str(d.get("url") or "").strip()
        i = str(d.get("imagen") or "").strip()
        if u and not u.startswith("http"):
            u = BASE_URL + u
        if i and not i.startswith("http"):
            i = BASE_URL + i
        # Sin `ean`/`asin`: la tarjeta del listado no trae GTIN ni referencia.
        # El id interno (11031636) NO es un ASIN; inventarlo provocaba matches
        # falsos contra Amazon.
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
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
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
        return False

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
    """Chrome real con pantalla, sesión persistente (el challenge se resuelve
    una vez y vale para las URLs siguientes)."""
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
                browser = await pw.chromium.launch(executable_path=exe, headless=False, args=_LAUNCH_ARGS)
                break
            except Exception:
                continue
    if browser is None:
        # Sin Chrome real no hay forma de pasar el challenge. Mejor nada que
        # un dato inventado: el llamante devolverá [].
        try: await pw.stop()
        except Exception: pass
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

async def _fetch_fresh(url: str) -> list[dict]:
    if not url or not url.startswith("http"):
        return []
    async with _FRESH_LOCK:
        page = await _fresh_page()
        if page is None:
            return []
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception:
            pass
        # Espera activa: o aparece el grid, o se cae el challenge, o nos rendimos.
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
                # Cargada y sin challenge. Damos 3 s de gracia al render; si no
                # salen tarjetas, esta categoría simplemente no tiene productos.
                libre += 1
                if libre >= 3:
                    return await _extract_from_page(page)
            await page.wait_for_timeout(1000)
        return []

# ── Puntos de entrada del contrato KSD ───────────────────────────────────────

async def extract_products(page) -> list[dict]:
    # 1 — el page del worker (en producción, Chrome real visible → suele valer)
    productos = await _extract_from_page(page)
    if productos:
        return productos

    try:
        url = page.url or ""
    except Exception:
        url = ""
    if not url.startswith("http"):
        return []

    # 2 — ¿estaba bloqueado, o es que la categoría no tiene productos?
    if not await _is_challenged(page):
        return []

    # 3 — reintento con Chrome real + pantalla (dato FRESCO o nada)
    return await _fetch_fresh(url)


async def scrape(url: str) -> list[dict]:
    """Camino de prueba / standalone: el mismo extractor, con sesión propia.

    Se cierra al salir para que cada llamada sea autocontenida (los runners de
    prueba abren un event loop por URL y los objetos de Playwright no sobreviven
    al cierre del loop).
    """
    try:
        return await _fetch_fresh(url)
    finally:
        await _close_fresh()


async def _main():
    urls = sys.argv[1:] or [BASE_URL + "/monitores"]
    todos = []
    for u in urls:
        todos.extend(await _fetch_fresh(u))
    await _close_fresh()
    print(json.dumps(todos, ensure_ascii=False))

if __name__ == "__main__":
    asyncio.run(_main())
