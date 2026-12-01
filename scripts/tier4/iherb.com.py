# requirements: playwright, beautifulsoup4, lxml
# tier: 4
# domain: iherb.com
"""Scraper de iHerb (iherb.com → es.iherb.com).

Medido el 2026-10-02 desde este servidor, misma IP, sin proxy:

    httpx / requests  ................ 403  Cloudflare "Just a moment…"
    Chrome real CON pantalla (Xvfb) .. 200  en ~3 s, sin challenge   ← vía buena

Además de Cloudflare hay PerimeterX (`collector-*.px-cloud.net`), así que no
sirve ninguna variante headless: el discriminante es tener display, no la IP.
Una única petición suelta colό un 200 con httpx y las seis siguientes volvieron
a 403: no es una vía fiable.

MERCADO FIJADO: **España, EUR**. iHerb sirve precio por país (`?country=ES&
currency=EUR` en su propio GraphQL) y `iherb.com` redirige por GeoIP, así que
cualquier URL se reescribe al host `es.iherb.com`, que es el que fija ES/EUR.
Sin fijarlo, el mismo artículo valdría distinto en cada llamada.

Fuente del dato: el JSON `data-cart-info` del botón "Añadir al carrito" de cada
tarjeta (lo que de verdad se cobra: `discountPrice`), con el `.product-price
.price bdi` del DOM como respaldo. `listPrice` solo se emite aparte en `pvp`
cuando es MAYOR que `discountPrice`.

Trampas evitadas:
  · Ámbito acotado a `#FilteredProducts .products.product-cells` (48 tarjetas):
    la página trae 62 enlaces a fichas, los otros 14 son carruseles de
    "vistos recientemente" y cross-sell que no son de la categoría.
  · Los descuentos de iHerb son por cupón ("20% dto. con OCT26SUPPS"), no un
    tachado: el `.price` ya es el precio de estante y no hay old-price que
    confundir.
  · Nombre completo del `title`/`aria-label` del enlace (el visible se corta).
  · Imagen de `iURLMedium` del JSON (con lazy-load, `img[src]` puede repetir).
  · Los artículos agotados no traen precio: se descartan, no se inventan.

Sin EAN: el listado solo expone `PartNumber` / `itemprop="sku"` (p.ej.
CGN-00932, SWV-11298), que es la referencia interna de iHerb. No es un GTIN ni
un ASIN: no se emite.
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import time

from bs4 import BeautifulSoup

_CHALLENGE_MARKS = ("just a moment", "un momento", "attention required",
                    "checking your browser", "verifying you are human",
                    "access denied", "pardon our interruption")

# ── EAN: solo con dígito de control GS1 válido ───────────────────────────────
_PREFIJOS_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                          "25", "26", "27", "28", "29")


def _ean_valido(valor):
    c = "".join(ch for ch in str(valor or "") if ch.isdigit())
    if len(c) not in (12, 13, 14) or set(c) == {"0"}:
        return ""
    if c[:2] in _PREFIJOS_RESTRINGIDOS:
        return ""
    cuerpo = [int(x) for x in c[:-1]][::-1]
    suma = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(cuerpo))
    if (10 - suma % 10) % 10 != int(c[-1]):
        return ""
    return "0" + c if len(c) == 12 else c


def _num(texto):
    """'£1,199.00' / '16,82 €' / '1.299,00' → float. 0.0 si no hay número."""
    t = re.sub(r"[^\d.,]", "", str(texto or ""))
    if not t:
        return 0.0
    if "," in t and "." in t:
        t = t.replace(".", "").replace(",", ".") if t.rfind(",") > t.rfind(".") \
            else t.replace(",", "")
    elif "," in t:
        t = t.replace(",", ".") if len(t.split(",")[-1]) == 2 else t.replace(",", "")
    try:
        return float(t)
    except ValueError:
        return 0.0


def _img_de(el):
    if el is None:
        return ""
    for attr in ("src", "data-src", "data-original", "data-lazy"):
        v = (el.get(attr) or "").strip()
        if v and not v.startswith("data:"):
            return v
    # el srcset de estos CDN lleva comas DENTRO de la URL: no se puede partir
    # por comas, hay que buscar la URL seguida del descriptor.
    ss = el.get("srcset") or ""
    m = re.search(r"(https?://\S+?)\s+\d+(?:\.\d+)?[wx]", ss)
    if m:
        return m.group(1)
    m = re.match(r"\s*(https?://\S+)", ss)
    return m.group(1) if m else ""


async def _is_challenged(page):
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



BASE_URL = "https://es.iherb.com"
LOCALE = "es-ES"
TZ = "Europe/Madrid"
MONEDA = "EUR"
_XVFB_DISPLAY = ":96"
SCROLLS = 3
URL_DEMO = BASE_URL + "/c/vitamin-c"

SEL_SCOPE = "#FilteredProducts"
SEL_CARD = "div.product-cell-container"


def _fix_url(url):
    """Cualquier host de iHerb → es.iherb.com (fija mercado ES/EUR)."""
    if not url:
        return url
    return re.sub(r"https?://[a-z0-9.\-]*iherb\.com", BASE_URL, url, count=1)


def _parse(html, base_url):
    soup = BeautifulSoup(html or "", "lxml")
    scope = soup.select_one(SEL_SCOPE) or soup
    productos, vistos = [], set()
    for card in scope.select(SEL_CARD):
        a = card.select_one("a.product-link") or card.select_one('a[href*="/pr/"]')
        if a is None:
            continue
        url = (a.get("href") or "").strip()
        if not url or url in vistos:
            continue
        nombre = (a.get("title") or a.get("aria-label") or a.get_text(" ", strip=True) or "").strip()

        info = {}
        btn = card.select_one("button[data-cart-info]")
        if btn is not None:
            try:
                info = (json.loads(btn["data-cart-info"]).get("lineItems") or [{}])[0] or {}
            except Exception:
                info = {}

        precio = str(info.get("discountPrice") or "").strip()
        if not precio:
            p_el = (card.select_one(".product-price .price bdi")
                    or card.select_one(".product-price .price"))
            precio = p_el.get_text(strip=True) if p_el is not None else ""
        if not nombre:
            nombre = str(info.get("productName") or "").strip()
        if not nombre or not precio:
            continue

        imagen = str(info.get("iURLMedium") or "").strip()
        if not imagen:
            imagen = _img_de(card.select_one("span.product-image img") or card.select_one("img"))

        if url.startswith("/"):
            url = BASE_URL + url
        vistos.add(url)
        prod = {"nombre": nombre, "precio": precio, "imagen": imagen,
                "url": _fix_url(url), "moneda": MONEDA}
        lp = str(info.get("listPrice") or "").strip()
        if lp and _num(lp) > _num(precio) > 0:
            prod["pvp"] = lp
        productos.append(prod)
    return productos


async def discover_listing_urls(page, cat_url):
    """Categorías /c/<slug> del propio menú, siempre en es.iherb.com."""
    try:
        html = await page.content()
    except Exception:
        html = ""
    slugs = set(re.findall(r"/c/([a-z0-9][a-z0-9\-]{2,60})(?=[\"'?/])", html or ""))
    urls = ["%s/c/%s" % (BASE_URL, s) for s in sorted(slugs)]
    if cat_url:
        urls.insert(0, _fix_url(cat_url))
    return urls[:60]


# ── Sesión propia de Chrome real (con pantalla) ──────────────────────────────
_XVFB_PROC = None


def _ensure_display():
    """En Linux sin DISPLAY arranca un Xvfb. Chrome DEBE tener pantalla: medido
    hoy, headless (bundled o Chrome real) da 403 y con pantalla da 200."""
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
            ["Xvfb", _XVFB_DISPLAY, "-screen", "0", "1366x900x24", "-nolisten", "tcp"],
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
    "--no-sandbox", "--disable-dev-shm-usage", "--lang=" + LOCALE,
    "--disable-blink-features=AutomationControlled",
    "--no-first-run", "--no-default-browser-check", "--disable-gpu",
    "--window-size=1366,900",
]

_FRESH = {"pw": None, "browser": None, "ctx": None, "page": None}
_FRESH_LOCK = asyncio.Lock()


async def _fresh_page():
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
        # Sin Chrome real no se pasa el challenge. Mejor nada que un dato falso.
        try:
            await pw.stop()
        except Exception:
            pass
        return None
    ctx = await browser.new_context(locale=LOCALE, timezone_id=TZ,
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


async def _scroll(page):
    try:
        for _ in range(SCROLLS):
            await page.mouse.wheel(0, 2200)
            await page.wait_for_timeout(900)
    except Exception:
        pass


async def _fetch_fresh(url):
    """Chrome real con pantalla. Dato FRESCO o lista vacía: nunca cacheado ni
    de archive.org (un precio de hace meses falsea el margen)."""
    if not url or not url.startswith("http"):
        return []
    async with _FRESH_LOCK:
        page = await _fresh_page()
        if page is None:
            return []
        url = _fix_url(url)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception:
            pass
        deadline = time.time() + 45
        libre = 0
        while time.time() < deadline:
            try:
                html = await page.content()
            except Exception:
                html = ""
            productos = _parse(html, url)
            if productos:
                await _scroll(page)
                try:
                    html = await page.content()
                except Exception:
                    pass
                return _parse(html, url) or productos
            if await _is_challenged(page):
                libre = 0
            else:
                libre += 1
                if libre >= 3:      # cargada y sin challenge: no hay productos
                    return []
            await page.wait_for_timeout(1500)
        return []


# ── Puntos de entrada del contrato KSD ───────────────────────────────────────
async def extract_products(page):
    # 1 — el page del worker (en producción es Chrome real visible → suele valer)
    try:
        html = await page.content()
    except Exception:
        html = ""
    productos = _parse(html, getattr(page, "url", BASE_URL))
    if productos:
        await _scroll(page)
        try:
            html = await page.content()
        except Exception:
            pass
        return _parse(html, getattr(page, "url", BASE_URL)) or productos

    try:
        url = page.url or ""
    except Exception:
        url = ""
    if not url.startswith("http"):
        return []
    # 2 — ¿bloqueado, o categoría sin productos?
    if not await _is_challenged(page):
        return []
    # 3 — reintento con Chrome real + pantalla
    return await _fetch_fresh(url)


async def scrape(url):
    """Camino de prueba / standalone: sesión propia, autocontenida."""
    try:
        return await _fetch_fresh(url)
    finally:
        await _close_fresh()


async def _main():
    urls = sys.argv[1:] or [URL_DEMO]
    todos = []
    for u in urls:
        todos.extend(await _fetch_fresh(u))
    await _close_fresh()
    print(json.dumps(todos, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(_main())
