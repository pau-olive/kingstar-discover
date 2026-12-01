# requirements: playwright, beautifulsoup4, lxml
# tier: 4
# domain: hornbach.se
#
# ANTI-BOT: hornbach.se va detrás de Fastly Bot Management ("Client Challenge",
# rutas /_fs-ch-*/). Consecuencias comprobadas (01/10/2026) desde este host:
#   - httpx / requests  -> SIEMPRE 200 con 3036 bytes de HTML "Client Challenge".
#     No hay forma de sacar productos sin navegador. Tampoco robots.txt ni sitemap.
#   - Playwright con headless clásico (chromium_headless_shell, el de
#     launch(headless=True) a secas) -> el challenge ESCALA a CAPTCHA visual/audio
#     de Fastly y no se resuelve nunca. Eso es lo que hacía fallar al script tier1.
#   - Playwright con el BINARIO REAL de Chrome/Chromium en modo "new headless"
#     (--headless=new) o headful -> el challenge se resuelve solo en <2 s y la
#     página llega entera (SSR, 72 productos por página). <- esto es lo que usamos.
#
# DATOS: el listado viene renderizado en servidor. El JSON-LD ItemList solo trae
# los 8 primeros productos, así que el DOM es la fuente buena (72/página) y el
# JSON-LD queda como red de seguridad. Las clases CSS están hasheadas (al_xxxx),
# por eso nos agarramos a los data-testid, que sí son estables:
#   [data-testid="item-list"] > li[data-testid="article-card"]
#     [data-testid="article-title"]  -> nombre + href
#     [data-testid="article-image"]  -> imagen
#     span oculto "pris — 1049,00 kr ..." -> precio (el PRIMERO es el que
#     Hornbach declara en su propio JSON-LD; el segundo, si existe, es precio
#     promocional más bajo)
# PAGINACIÓN: [data-testid="pagination-bar-next-button"] -> ?page=N&pageSize=72
#             y el texto "Sida 1 av 45" da el total de páginas.
import asyncio
import json
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

from bs4 import BeautifulSoup

BASE = "https://www.hornbach.se"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36")

CARD_SEL = '[data-testid="article-card"]'
TITLE_SEL = '[data-testid="article-title"]'
IMG_SEL = '[data-testid="article-image"]'

# "pris — 1 049,00 kr" / "1049,00 kr"
_PRIS_RE = re.compile(r"pris\s*[—–-]\s*([\d\s .]*\d(?:,\d{2})?)\s*kr", re.I)
_KR_RE = re.compile(r"([\d\s .]*\d(?:,\d{2})?)\s*kr")
_ID_RE = re.compile(r"/p/[^/]+/(\d{3,})/?")
_PAGES_RE = re.compile(r"\bav\s+(\d+)\b", re.I)
MAX_DISCOVER_PAGES = 12  # no nos pasamos pidiendo páginas en DISCOVER


# ── parseo ────────────────────────────────────────────────────────────────

def _clean(txt):
    return re.sub(r"\s+", " ", (txt or "").replace(" ", " ")).strip()


def _card_price(card):
    """Precio del card. El 1er 'pris — X kr' es el que Hornbach pone en JSON-LD."""
    for span in card.select("span"):
        txt = _clean(span.get_text(" ", strip=True))
        m = _PRIS_RE.search(txt)
        if m:
            return f"{_clean(m.group(1))} kr"
    m = _KR_RE.search(_clean(card.get_text(" ", strip=True)))
    return f"{_clean(m.group(1))} kr" if m else ""


def _card_image(card):
    img = card.select_one(IMG_SEL) or card.select_one("img[src]")
    if not img:
        return ""
    src = img.get("src") or img.get("data-src") or ""
    if src.startswith("//"):
        src = "https:" + src
    return urljoin(BASE, src) if src else ""


def _parse_dom(soup, base_url):
    out = []
    for card in soup.select(CARD_SEL):
        a = card.select_one(TITLE_SEL) or card.select_one('a[href*="/p/"]')
        if a is None:
            continue
        name = _clean(a.get("title") or a.get_text(" ", strip=True))
        url = urljoin(base_url or BASE, a.get("href") or "")
        price = _card_price(card)
        if not (name or price):
            continue
        m = _ID_RE.search(url)
        out.append({
            "nombre": name,
            "precio": price,
            "imagen": _card_image(card),
            "url": url,
            "asin": m.group(1) if m else "",
            "ean": "",
        })
    return out


def _ld_price(offers):
    if isinstance(offers, dict):
        offers = [offers]
    for off in offers or []:
        if not isinstance(off, dict):
            continue
        price = off.get("price")
        if price in (None, ""):
            continue
        try:
            txt = f"{float(price):.2f}".replace(".", ",")
        except (TypeError, ValueError):
            txt = str(price)
        cur = str(off.get("priceCurrency") or "SEK")
        return f"{txt} kr" if cur.upper() == "SEK" else f"{txt} {cur}"
    return ""


def _ld_image(image):
    if isinstance(image, list):
        image = image[0] if image else ""
    if isinstance(image, dict):
        image = image.get("url", "")
    return str(image or "")


def _parse_jsonld(soup, base_url):
    """Red de seguridad: ItemList del JSON-LD (solo trae los ~8 primeros)."""
    out = []
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or "")
        except Exception:
            continue
        for blob in (data if isinstance(data, list) else [data]):
            if not isinstance(blob, dict) or blob.get("@type") != "ItemList":
                continue
            for entry in blob.get("itemListElement") or []:
                item = entry.get("item", entry) if isinstance(entry, dict) else {}
                if not isinstance(item, dict) or item.get("@type") != "Product":
                    continue
                url = str(item.get("url") or base_url or BASE)
                m = _ID_RE.search(url)
                name = _clean(item.get("name"))
                price = _ld_price(item.get("offers"))
                if not (name or price):
                    continue
                out.append({
                    "nombre": name,
                    "precio": price,
                    "imagen": _ld_image(item.get("image")),
                    "url": url,
                    "asin": m.group(1) if m else "",
                    "ean": str(item.get("gtin13") or item.get("gtin") or ""),
                })
    return out


def _parse(html, base_url):
    soup = BeautifulSoup(html or "", "lxml")
    products = _parse_dom(soup, base_url)
    if not products:
        products = _parse_jsonld(soup, base_url)
    seen, uniq = set(), []
    for p in products:
        key = p["url"] or p["nombre"]
        if key in seen:
            continue
        seen.add(key)
        uniq.append(p)
    return uniq


def _is_challenge(html):
    h = html or ""
    return "Client Challenge" in h or "_fs-ch-" in h


def _page_urls(html, cat_url):
    """URLs de las páginas siguientes a partir de la barra de paginación."""
    soup = BeautifulSoup(html or "", "lxml")
    bar = soup.select_one('[data-testid="pagination-bar"]')
    if bar is None:
        return []
    nxt = bar.select_one('[data-testid="pagination-bar-next-button"]')
    href = (nxt.get("href") or "") if nxt else ""
    if not href or href.startswith("#"):
        return []
    nxt_url = urljoin(cat_url or BASE, href)
    parts = urlparse(nxt_url)
    qs = dict(parse_qsl(parts.query))
    try:
        start = int(qs.get("page", "2"))
    except ValueError:
        start = 2
    m = _PAGES_RE.search(_clean(bar.get_text(" ", strip=True)))
    total = int(m.group(1)) if m else start
    last = min(total, start - 1 + MAX_DISCOVER_PAGES)
    urls = []
    for n in range(start, last + 1):
        qs["page"] = str(n)
        urls.append(urlunparse(parts._replace(query=urlencode(qs))))
    return urls


# ── puntos de entrada del contrato KSD ────────────────────────────────────

async def _wait_for_cards(page, attempts=20, step=1200):
    """Espera activa: el challenge de Fastly tarda ~1-2 s en resolverse."""
    for _ in range(attempts):
        try:
            n = await page.evaluate(
                "document.querySelectorAll('%s').length" % CARD_SEL)
        except Exception:
            n = 0
        if n:
            return True
        await page.wait_for_timeout(step)
    return False


async def extract_products(page):
    await _wait_for_cards(page)
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    await _wait_for_cards(page)
    html = await page.content()
    return _page_urls(html, cat_url or page.url)


# Cascada de lanzamiento: lo que manda es usar el BINARIO REAL del navegador.
# launch(headless=True) a secas usa chromium_headless_shell -> Fastly lo caza.
_LAUNCH_MODES = (
    {"headless": False, "args": ["--headless=new"]},            # chromium real, new headless
    {"headless": False, "args": ["--headless=new"], "channel": "chrome"},
    {"headless": True, "channel": "chrome"},
    {"headless": True},                                          # último recurso
)
_COMMON_ARGS = ["--no-sandbox", "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled"]


async def _scrape_async(url):
    from playwright.async_api import async_playwright

    last_html = ""
    async with async_playwright() as pw:
        for mode in _LAUNCH_MODES:
            kwargs = dict(mode)
            kwargs["args"] = list(kwargs.get("args", [])) + _COMMON_ARGS
            try:
                browser = await pw.chromium.launch(**kwargs)
            except Exception:
                continue
            try:
                ctx = await browser.new_context(
                    user_agent=UA, locale="sv-SE",
                    timezone_id="Europe/Stockholm",
                    viewport={"width": 1366, "height": 900},
                )
                await ctx.add_init_script(
                    "Object.defineProperty(navigator,'webdriver',"
                    "{get:()=>undefined});")
                page = await ctx.new_page()
                await page.goto(url, wait_until="domcontentloaded", timeout=60000)
                await _wait_for_cards(page)
                last_html = await page.content()
                products = _parse(last_html, page.url)
                if products:
                    return products
            except Exception:
                pass
            finally:
                await browser.close()
    if _is_challenge(last_html):
        raise RuntimeError(
            "hornbach.se: Fastly Bot Management no dejó pasar (Client Challenge / "
            "CAPTCHA). Hace falta el binario real de Chrome/Chromium en modo "
            "--headless=new o headful; el headless_shell de Playwright no sirve.")
    return []


def scrape(url):
    return asyncio.run(_scrape_async(url))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else \
        "https://www.hornbach.se/c/badrum-vvs/blandare/tvattstallsblandare/S18360/"
    print(json.dumps(scrape(target), ensure_ascii=False))
