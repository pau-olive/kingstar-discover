# requirements: playwright
# tier: 4
# domain: flaconi.de
"""Scraper de flaconi.de (perfumeria y cosmetica, Alemania).

ACCESO (medido 2026-10-02 desde este servidor, misma IP, sin proxy):
    httpx + cabeceras completas .................... 403 ("Just a moment", Cloudflare)
    httpx sobre /robots.txt y /sitemap.xml ......... 403
    Chrome real CON pantalla (Xvfb) ................ 200 en ~3 s        <- via buena
No hay API/XHR de catalogo que llamar sin navegador: el listado llega renderizado
en el HTML (los unicos fetch del navegador son promobar, carrito y recomendaciones
del flyout). Por eso tier 4.

FUENTE DEL DATO: el JSON-LD `CollectionPage.mainEntity` -> `ItemList` que Flaconi
sirve en el HTML del listado. Es la unica fuente estable: el DOM esta hecho de
clases utilitarias y `data-testid` que cambian, y el precio visible viene partido
("ab 108,88 EUR" + "UVP 184,00 EUR" al lado).
  nombre : `item.name`   (completo, con marca delante, sin truncar)
  precio : `item.offers.price` + `priceCurrency`  -> precio de VENTA del variante
           Verificado contra el DOM del mismo listado: la tarjeta pinta
           "ab 108,88 EUR" y el UVP tachado "184,00 EUR"; el JSON-LD trae 108.88,
           o sea el de venta, NO el UVP.  (Alemania B2C: precio CON IVA; el pie
           del listado dice "inkl. MwSt.")
  url    : `item.offers.url` (lleva ?variant=... del variante con ese precio)
  imagen : `item.image` (cdn.flaconi.net, absoluta, sin lazyload)
  ean    : `item.gtin13` -- 40/40 productos de la categoria lo traen. Se valida
           el digito de control GS1 y se descartan prefijos de circulacion
           restringida. No se emite `asin` nunca.

PAGINACION: `?page=N`. Comprobado: la pagina 2 de /kategorie/damenparfum/ no
solapa ningun producto con la 1 (40 items distintos).
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

BASE_URL = "https://www.flaconi.de"
LOCALE = "de-DE"
TIMEZONE = "Europe/Berlin"
MAX_PAGES = 6
SCRAPE_PAGES = 2          # en prueba/standalone: 2 paginas, para no bombardear

_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                 "25", "26", "27", "28", "29")
_LD_RE = re.compile(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
                    re.S | re.I)


def _gtin(valor):
    """GTIN-13/14 utilizable, o "" . Mismo criterio que backend/app/ean_utils.py."""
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


def _fmt_price(amount, currency="EUR"):
    """108.88 -> '108,88 EUR' con el simbolo de la moneda."""
    try:
        v = float(str(amount).replace(",", "."))
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    simbolo = {"EUR": "€", "CHF": "CHF", "PLN": "zł"}.get(
        (currency or "EUR").upper(), currency)
    txt = ("%.2f" % v).replace(".", ",")
    entera, dec = txt.split(",")
    if len(entera) > 3:
        grupos = []
        while len(entera) > 3:
            grupos.insert(0, entera[-3:])
            entera = entera[:-3]
        grupos.insert(0, entera)
        entera = ".".join(grupos)
    return "%s,%s %s" % (entera, dec, simbolo)


def _itemlists(html):
    """Todos los ItemList con productos, a cualquier profundidad del JSON-LD.
    Se ignoran BreadcrumbList y FAQPage."""
    listas = []

    def dig(obj):
        if isinstance(obj, dict):
            if obj.get("@type") == "ItemList" and obj.get("itemListElement"):
                listas.append(obj)
            for v in obj.values():
                dig(v)
        elif isinstance(obj, list):
            for v in obj:
                dig(v)

    for m in _LD_RE.finditer(html or ""):
        try:
            dig(json.loads(m.group(1)))
        except Exception:
            continue
    return listas


def _parse(html, base_url):
    out, vistos = [], set()
    for lista in _itemlists(html):
        for el in lista.get("itemListElement") or []:
            item = el.get("item") if isinstance(el, dict) else None
            if not isinstance(item, dict) or item.get("@type") != "Product":
                continue
            nombre = re.sub(r"\s+", " ", str(item.get("name") or "")).strip()
            offers = item.get("offers")
            if isinstance(offers, list):
                offers = offers[0] if offers else {}
            if not isinstance(offers, dict):
                offers = {}
            precio = _fmt_price(offers.get("price"), offers.get("priceCurrency") or "EUR")
            if not nombre or not precio:
                continue
            url = str(offers.get("url") or item.get("url") or "").strip()
            if url.startswith("/"):
                url = BASE_URL + url
            imagen = item.get("image")
            if isinstance(imagen, list):
                imagen = imagen[0] if imagen else ""
            if isinstance(imagen, dict):
                imagen = imagen.get("url") or ""
            imagen = str(imagen or "").strip()
            if imagen.startswith("//"):
                imagen = "https:" + imagen
            elif imagen.startswith("/"):
                imagen = BASE_URL + imagen
            clave = url or (nombre + "|" + precio)
            if clave in vistos:
                continue
            vistos.add(clave)
            prod = {"nombre": nombre, "precio": precio, "imagen": imagen,
                    "url": url or base_url}
            ean = _gtin(item.get("gtin13") or item.get("gtin") or item.get("gtin14")
                        or item.get("gtin12"))
            if ean:
                prod["ean"] = ean
            out.append(prod)
    return out


async def _extract_from_page(page) -> list:
    try:
        html = await page.content()
    except Exception:
        return []
    try:
        url = page.url
    except Exception:
        url = BASE_URL
    return _parse(html, url)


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


def _page_url(cat_url: str, n: int) -> str:
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "page"]
    if n > 1:
        q.append(("page", str(n)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


async def discover_listing_urls(page, cat_url: str) -> list:
    """Paginacion `?page=N` (comprobada: la 2 no solapa con la 1)."""
    return [_page_url(cat_url, n) for n in range(1, MAX_PAGES + 1)]


async def scrape(url: str) -> list:
    """Camino de prueba / standalone: sesion propia de Chrome real con pantalla."""
    try:
        page = await _fresh_page()
        if page is None:
            return []
        tiene_pag = "page=" in (urlsplit(url).query or "")
        paginas = [url] if tiene_pag else [_page_url(url, n)
                                           for n in range(1, SCRAPE_PAGES + 1)]
        todos, vistos = [], set()
        for i, u in enumerate(paginas):
            if i:
                await page.wait_for_timeout(2500)   # 2-3 s entre paginas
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
    urls = sys.argv[1:] or [BASE_URL + "/kategorie/damenparfum/"]
    todos = []
    for u in urls:
        todos.extend(await scrape(u))
    print(json.dumps(todos, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(_main())
