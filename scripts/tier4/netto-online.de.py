# requirements: playwright
# tier: 4
# domain: netto-online.de
"""Scraper de netto-online.de (tienda online de Netto Marken-Discount).

ACCESO (medido 2026-10-02 desde este servidor, misma IP, sin proxy):
    httpx + cabeceras completas .................... 403 "Access Denied"
    httpx sobre /robots.txt y /sitemap.xml ......... 403
    Chrome real CON pantalla (Xvfb) ................ 200               <- via buena
Akamai Bot Manager (sensor_data) protege la zona. No hay API de catalogo: es
Intershop con render en servidor (los unicos XHR son GTM y ViewMMPHeader-Status).
De ahi el tier 4.

QUE SE SCRAPEA Y QUE NO:
  * Solo el listado del shop online: `ul.product-list.js-gtm-product-list`, cuyas
    tarjetas llevan `addToBasketActive` y boton "In den Warenkorb" (compra online
    real, con IVA incluido).
  * Se EXCLUYEN a proposito las listas `ul.product-list.ts-store-offers-list` /
    `.store-offers__inner__content__list`: son los **Filialangebote**, precios de
    folleto de la tienda fisica, no comprables online.
  * Se EXCLUYEN las tarjetas cuyo precio lleva el prefijo "ab" (14 de 60 en
    /online-wochenangebote/): es el precio de la variante mas barata de un rango
    y no se puede resolver el unitario desde el listado. Mejor perder el producto
    que publicar un precio que no corresponde al articulo casado.

ESTRUCTURA DEL LISTADO (verificada 2026-10-02):
  tarjeta: li.product-list__item
  nombre : h4.product__title  (completo en el DOM; el recorte es solo CSS line-clamp)
  precio : el <span class="sr-only"> "Aktueller Preis: 5399,-EUR" de
           `.product__current-price`.  El numero visible esta partido
           ("5.399." + ".-" + asterisco) y leerlo da basura.
           Se descartan a proposito:
             .product__strike-price / .product__uvp / .product__old-price -> UVP tachado
             .product__percent-saving__text + su sr-only "Sie Sparen 28 Prozent"
             .product-property__base-price / .product-property__reference-price
                 -> precio por unidad de medida (EUR/kg, EUR/l)
           El formato aleman "5399,-EUR" se normaliza a "5399,00 EUR".
  imagen : `data-src`. El `src` es SIEMPRE el mismo placeholder
           (media.netto-online.de/content/Fallback/fallback-weiss.tiff) -> fallo 4
           de la auditoria (imagen placeholder por lazyload).
  url    : href de a.product__link, sin el `?GTMList=...` de tracking.
  SIN `ean` ni `asin`: `data-sku` ("2696869000") es el numero de articulo interno
           de Netto, de 10 digitos; no es un GTIN y pasarlo como EAN provocaria
           matches falsos contra Amazon.

PAGINACION: sufijo de ruta `/<N>` sobre la URL de categoria
  (/online-wochenangebote/c-N0794/2). La propia web pinta /1, /2, /3.
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit, urlunsplit

BASE_URL = "https://www.netto-online.de"
LOCALE = "de-DE"
TIMEZONE = "Europe/Berlin"
MAX_PAGES = 5
SCRAPE_PAGES = 2

_JS_EXTRACT = r"""
() => {
  const listas = Array.from(document.querySelectorAll("ul.product-list, ol.product-list"))
    .filter(l => !l.classList.contains("ts-store-offers-list")
              && !l.classList.contains("store-offers__inner__content__list")
              && !l.closest(".store-offers"));
  const clean = s => (s || "").replace(/ /g, " ").replace(/\s+/g, " ").trim();
  const out = [];
  const vistos = new Set();
  for (const lista of listas) {
    for (const t of Array.from(lista.querySelectorAll("li.product-list__item"))) {
      const h = t.querySelector("h4.product__title, .product__title");
      const nombre = h ? clean(h.textContent) : "";

      const zona = t.querySelector(".product__current-price");
      if (!zona) continue;
      const z = zona.cloneNode(true);
      for (const sel of [".product__strike-price", ".product__uvp", ".product__old-price",
                         ".product__percent-saving__text", ".product-property__base-price",
                         ".product-property__reference-price"]) {
        z.querySelectorAll(sel).forEach(e => e.remove());
      }
      const sr = z.querySelector(".sr-only");
      const txt = clean(sr ? sr.textContent : z.textContent);
      // "ab" = precio de la variante mas barata -> no se puede resolver: fuera.
      if (/(^|[^a-z])ab\s/i.test(txt) || t.querySelector(".product__current-price--prefix")) continue;
      const m = txt.match(/(\d[\d.\s]*)(?:,\s*(\d{1,2})|,\s*(–|-))?\s*€/);
      if (!m) continue;
      let precio = m[1].replace(/[\s.]/g, "") + "," + (m[2] ? (m[2].length === 1 ? m[2] + "0" : m[2]) : "00");

      let url = "";
      const a = t.querySelector("a.product__link[href], a[href*='/p-']");
      if (a) { try { url = a.href; } catch (e) { url = a.getAttribute("href") || ""; } }

      let imagen = "";
      const img = t.querySelector("img.product__image, img");
      if (img) {
        imagen = img.getAttribute("data-src") || "";
        const src = img.getAttribute("src") || "";
        if (!imagen && src && !/fallback|placeholder|blank/i.test(src)) imagen = src;
      }

      if (!nombre || !precio) continue;
      const clave = url || (nombre + "|" + precio);
      if (vistos.has(clave)) continue;
      vistos.add(clave);
      out.push({nombre: nombre, precio: precio + " €", imagen: imagen, url: url});
    }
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
        out.append({"nombre": n, "precio": p, "imagen": i, "url": u or base_url})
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


_PAG_RE = re.compile(r"/(\d+)$")


def _page_url(cat_url: str, n: int) -> str:
    parts = urlsplit(cat_url)
    path = _PAG_RE.sub("", parts.path.rstrip("/"))
    if n > 1:
        path = path + "/" + str(n)
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


async def discover_listing_urls(page, cat_url: str) -> list:
    """Paginacion por sufijo de ruta `/<N>` (la web pinta /1, /2, /3)."""
    return [_page_url(cat_url, n) for n in range(1, MAX_PAGES + 1)]


async def scrape(url: str) -> list:
    """Camino de prueba / standalone: sesion propia de Chrome real con pantalla."""
    try:
        page = await _fresh_page()
        if page is None:
            return []
        tiene_pag = bool(_PAG_RE.search(urlsplit(url).path.rstrip("/")))
        paginas = [url] if tiene_pag else [_page_url(url, n)
                                           for n in range(1, SCRAPE_PAGES + 1)]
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
    urls = sys.argv[1:] or [BASE_URL + "/online-wochenangebote/c-N0794"]
    todos = []
    for u in urls:
        todos.extend(await scrape(u))
    print(json.dumps(todos, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(_main())
