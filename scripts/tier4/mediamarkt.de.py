# requirements: playwright, beautifulsoup4, lxml
# tier: 4
# domain: mediamarkt.de
"""Scraper de mediamarkt.de (MediaMarktSaturn, Alemania).

ACCESO (medido 2026-10-02 desde este servidor, misma IP, sin proxy):
    httpx + cabeceras completas (incluso con UA de ClaudeBot/GPTBot, que el
      robots.txt permite) ............................ 403
    httpx sobre /robots.txt .......................... 200  (solo el robots)
    Chrome real CON pantalla (Xvfb) .................. 200               <- via buena
El /api/v1/graphql del propio MediaMarkt solo responde a operaciones persistidas con
el sha256Hash del despliegue y detras del mismo muro, asi que no hay via sin
navegador. Tier 4.

MISMA PLATAFORMA QUE mediamarkt.es / mediamarkt.be / saturn.de (ya en
produccion): el listado llega resuelto en `window.__PRELOADED_STATE__`
(cache normalizada de Apollo). De ahi salen nombre completo, precio de venta,
imagen canonica, URL y EAN indexados por `productId`, sin depender de las clases
hash de emotion/styled-components, que rotan en cada despliegue.

PRECIO QUE SE EMITE: `CofrPriceFeature.price.amount`, el numero grande de la
tarjeta. Comprobado producto a producto contra el JSON-LD `ItemList` de la misma
pagina (14/14 coinciden). Se descartan a proposito:
  * `strikePrice.amount` con type RRP/LOP -> tachado (PVP o "precio mas bajo"),
  * `promoPriceApp` y `loyaltyPromoPrice`  -> condicionados a app / myMediaMarkt.
Alemania B2C: precios CON IVA (el listado dice "inkl. MwSt.").

SCOPE: solo los `ProductListPage:` del estado. En /de/category/laptops-notebooks-362.html
el estado trae 14 `CofrPriceFeature` pero la lista de la categoria son 12: los
otros 2 son cross-sell/patrocinado y quedan fuera.

EAN: `CofrCoreFeature.ean`, validado con el digito de control GS1 (se descartan
prefijos de circulacion restringida). Nunca se emite `asin`.

PAGINACION: `?page=N`. Son 12 productos por pagina.
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import urljoin, urlparse, urlunparse, parse_qsl, urlencode

from bs4 import BeautifulSoup

BASE = "https://www.mediamarkt.de"
BASE_URL = BASE
LOCALE = "de-DE"
TIMEZONE = "Europe/Berlin"
MAX_PAGES = 8
SCRAPE_PAGES = 2

_STATE_MARK = "window.__PRELOADED_STATE__"
_PAGED_RE = re.compile(r"paged(\d+)")
_ASSET_BASE = "https://assets.mmsrg.com/isr/166325/c1/-/"
_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                 "25", "26", "27", "28", "29")


def _fmt_price(amount):
    """649 -> '649,00 EUR'; 199.9 -> '199,90 EUR'. None/no numerico -> ''."""
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return f"{value:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".") + " €"


def _valid_gtin(raw):
    """Solo EAN/UPC/GTIN de verdad. Mismo criterio que backend/app/ean_utils.py."""
    s = re.sub(r"\D", "", str(raw or ""))
    if len(s) not in (8, 12, 13, 14) or set(s) == {"0"}:
        return ""
    digits = [int(c) for c in s]
    body = digits[:-1][::-1]
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(body))
    if (-total) % 10 != digits[-1]:
        return ""
    if len(s) == 12:
        s = "0" + s
    if s[:2] in _RESTRINGIDOS:
        return ""
    return s


def _load_state(html):
    """Devuelve el apolloState de window.__PRELOADED_STATE__ (o {})."""
    i = html.find(_STATE_MARK)
    if i < 0:
        return {}
    j = html.find("=", i)
    if j < 0:
        return {}
    blob = html[j + 1:].lstrip()
    try:
        obj, _ = json.JSONDecoder().raw_decode(blob.replace(":undefined", ":null"))
    except ValueError:
        try:
            obj, _ = json.JSONDecoder().raw_decode(blob)
        except ValueError:
            return {}
    if isinstance(obj, dict):
        state = obj.get("apolloState")
        if isinstance(state, dict):
            return state
    return {}


def _itemlist_ld(html):
    """JSON-LD ItemList del listado -> {product_id: {...}} (respaldo y control)."""
    out = {}
    for m in re.finditer(
            r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>', html, re.S):
        try:
            data = json.loads(m.group(1))
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("@type") != "ItemList":
            continue
        for el in data.get("itemListElement") or []:
            item = (el or {}).get("item") or {}
            url = item.get("url") or ""
            mm = re.search(r"-(\d{5,})\.html", url)
            pid = mm.group(1) if mm else ""
            rec = {
                "nombre": (item.get("name") or "").strip(),
                "precio": _fmt_price(((item.get("offers") or {}).get("price"))),
                "imagen": item.get("image") or "",
                "url": urljoin(BASE, url) if url else "",
            }
            out[pid or rec["url"]] = rec
    return out


def _from_state(state, ld):
    products, prices, cores, media = {}, {}, {}, {}
    pages = []

    for key, val in state.items():
        if not isinstance(val, dict):
            continue
        if key.startswith("GraphqlProduct:"):
            pid = str(val.get("id") or "")
            if pid:
                products[pid] = val
        elif key.startswith("CofrPriceFeature:"):
            pid = str(val.get("id") or "").split(":")[-1]
            if pid:
                prices[pid] = val
        elif key.startswith("CofrCoreFeature:"):
            pid = str(val.get("id") or "").split(":")[-1]
            if pid:
                cores[pid] = val
        elif key.startswith("CofrMediaAssetsFeature:"):
            pid = str(val.get("id") or "").split(":")[-1]
            if pid:
                media[pid] = val
        elif key.startswith("ProductListPage:"):
            mm = _PAGED_RE.search(key)
            n = int(mm.group(1)) if mm else 1
            ids = [str(p.get("productId")) for p in (val.get("products") or [])
                   if isinstance(p, dict) and p.get("productId")]
            if ids:
                pages.append((n, ids))

    ordered, seen = [], set()
    for _, ids in sorted(pages, key=lambda t: t[0]):
        for pid in ids:
            if pid not in seen:
                seen.add(pid)
                ordered.append(pid)
    if not ordered:
        return []

    out = []
    for pid in ordered:
        prod = products.get(pid) or {}
        pf = prices.get(pid) or {}
        core = cores.get(pid) or {}
        fallback = ld.get(pid) or {}

        nombre = (prod.get("title") or core.get("productName")
                  or fallback.get("nombre") or "").strip()

        precio = ""
        for block in (pf.get("price"), pf.get("promoPrice")):
            if isinstance(block, dict):
                precio = _fmt_price(block.get("amount"))
                if precio:
                    break
        if not precio:
            precio = fallback.get("precio") or ""

        imagen = ""
        main = (media.get(pid) or {}).get("productMainImage")
        if isinstance(main, dict):
            imagen = main.get("link") or ""
        if not imagen:
            asset = prod.get("titleImageId") or prod.get("featureImageId")
            if asset:
                imagen = _ASSET_BASE + str(asset)
        if not imagen:
            imagen = fallback.get("imagen") or ""

        rel = prod.get("url") or (media.get(pid) or {}).get("urlRelative") or ""
        url = urljoin(BASE, rel) if rel else (fallback.get("url") or "")

        if not nombre or not precio:
            continue
        item = {"nombre": re.sub(r"\s+", " ", nombre), "precio": precio,
                "imagen": imagen, "url": url}
        ean = _valid_gtin(core.get("ean"))
        if ean:
            item["ean"] = ean
        out.append(item)
    return out


_PRICE_TXT_RE = re.compile(r"\d[\d.]*(?:,(?:\d+|–|-))?\s*€")


def _from_dom(soup, base_url):
    """Ultimo recurso: DOM acotado al listado (nunca carruseles)."""
    scope = (soup.select_one('[data-test="mms-search-srp-productlist"]')
             or soup.select_one('[data-test="mms-product-list"]')
             or soup)
    out = []
    for card in scope.select('[data-test="mms-product-card"]'):
        t_el = card.select_one('[data-test="product-title"]')
        nombre = ""
        if t_el:
            holder = t_el.find_parent(attrs={"title": True})
            nombre = (holder.get("title") if holder else "") or t_el.get_text(" ", strip=True)
        nombre = re.sub(r"\s+", " ", nombre).strip()

        precio = ""
        p_el = card.select_one('[data-test="mms-price"]')
        if p_el:
            block = BeautifulSoup(str(p_el), "lxml")
            for junk in block.select('[data-test^="mms-strike-price"]'):
                junk.decompose()
            txt = re.sub(r"-\d+\s*%", " ", block.get_text(" ", strip=True))
            mm = _PRICE_TXT_RE.search(txt)
            if mm:
                precio = re.sub(r"\s+", " ", mm.group(0)).strip()

        imagen = ""
        i_el = card.select_one('[data-test="product-image"] img') or card.select_one("img")
        if i_el:
            imagen = (i_el.get("src") or i_el.get("data-src")
                      or (i_el.get("srcset") or "").split(" ")[0] or "")
            imagen = imagen.split("?")[0]
        if imagen.startswith("//"):
            imagen = "https:" + imagen

        a_el = (card.select_one('a[data-test^="mms-router-link-product-list-item-link"]')
                or card.select_one("a[href]"))
        url = urljoin(BASE, a_el.get("href")) if a_el and a_el.get("href") else base_url

        if nombre and precio:
            out.append({"nombre": nombre, "precio": precio, "imagen": imagen, "url": url})
    return out


def _parse(html, base_url):
    ld = _itemlist_ld(html)
    items = _from_state(_load_state(html), ld)
    if items:
        return items
    items = [v for v in ld.values() if v.get("nombre") and v.get("precio")]
    if items:
        return items
    return _from_dom(BeautifulSoup(html, "lxml"), base_url)


async def _extract_from_page(page) -> list:
    try:
        html = await page.content()
    except Exception:
        return []
    try:
        url = page.url
    except Exception:
        url = BASE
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


def _page_url(url, n):
    parts = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"]
    if n > 1:
        q.append(("page", str(n)))
    return urlunparse(parts._replace(query=urlencode(q)))


async def discover_listing_urls(page, cat_url: str) -> list:
    """Paginacion `?page=N` (comprobado: la 2 no comparte ningun producto con la 1).

    Si el estado trae `maxPage` se respeta; si no, se emiten MAX_PAGES.
    """
    try:
        html = await page.content()
    except Exception:
        html = ""
    base = cat_url or (page.url if page else BASE)
    max_page = 0
    for key, val in (_load_state(html) or {}).items():
        if key.startswith("ProductList:") and isinstance(val, dict):
            try:
                max_page = max(max_page, int(val.get("maxPage") or 0))
            except (TypeError, ValueError):
                pass
    last = min(max_page or MAX_PAGES, MAX_PAGES)
    return [_page_url(base, n) for n in range(1, last + 1)]


async def scrape(url: str) -> list:
    """Camino de prueba / standalone: sesion propia de Chrome real con pantalla."""
    try:
        page = await _fresh_page()
        if page is None:
            return []
        tiene_pag = "page=" in (urlparse(url).query or "")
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
    urls = sys.argv[1:] or [BASE + "/de/category/laptops-notebooks-362.html"]
    todos = []
    for u in urls:
        todos.extend(await scrape(u))
    print(json.dumps(todos, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(_main())
