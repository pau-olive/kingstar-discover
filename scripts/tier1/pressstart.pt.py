# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: pressstart.pt
# notas: PrestaShop. HTML estatico servible con httpx (200 sin anti-bot).
#        Cada tarjeta es div.thumbnail-container dentro de #js-product-list.
#        El precio de venta real es span[itemprop="price"] (el tachado va en
#        span.regular-price, que NO se coge). Paginacion por ?page=N.
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.pressstart.pt"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9,pt-PT;q=0.8",
}
MAX_PAGES = 10  # tope de paginas por categoria en discover_listing_urls


def _txt(el):
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""


def _price(card):
    """Precio de venta. Nunca el tachado (span.regular-price) ni el sr-only."""
    el = card.select_one('span[itemprop="price"]')
    if el:
        t = _txt(el)
        if t:
            return t
        c = (el.get("content") or "").strip()
        if c:
            return c.replace(".", ",") + " €"
    box = card.select_one("div.product-price-and-shipping")
    if box:
        el = box.select_one("span.price")
        if el:
            for junk in el.select("span.sr-only, span.regular-price"):
                junk.decompose()
            t = _txt(el)
            if t:
                return t
    return ""


def _image(card):
    img = card.select_one("img")
    if not img:
        return ""
    src = (img.get("src") or img.get("data-src") or img.get("data-original")
           or img.get("data-full-size-image-url") or "")
    src = src.strip()
    if src.startswith("//"):
        src = "https:" + src
    elif src and not src.startswith("http"):
        src = urljoin(BASE, src)
    return src


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    scope = soup.select_one("#js-product-list") or soup
    out = []
    seen = set()
    for card in scope.select("div.thumbnail-container"):
        title = card.select_one("h3.product-title") or card.select_one("h3")
        nombre = _txt(title)
        precio = _price(card)
        a = card.select_one("h3 a[href]") or card.select_one("a.product-thumbnail[href]") \
            or card.select_one("a[href]")
        url = urljoin(base_url or BASE, a["href"]) if a and a.get("href") else (base_url or BASE)
        if not nombre or not precio:
            continue
        if url in seen:
            continue
        seen.add(url)
        out.append({
            "nombre": nombre,
            "precio": precio,
            "imagen": _image(card),
            "url": url,
        })
    return out


def _page_url(cat_url, n):
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"]
    if n > 1:
        q.append(("page", str(n)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def _listing_urls(html, cat_url):
    soup = BeautifulSoup(html, "lxml")
    last = 1
    for a in soup.select("nav.pagination a[href], .pagination a[href]"):
        m = re.search(r"[?&]page=(\d+)", a.get("href") or "")
        if m:
            last = max(last, int(m.group(1)))
    last = min(last, MAX_PAGES)
    return [_page_url(cat_url, n) for n in range(2, last + 1)]


# ---- contrato KSD -----------------------------------------------------------

async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _listing_urls(html, cat_url or page.url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=25) as cli:
        r = cli.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/es/playstation-5/"
    print(json.dumps(scrape(target), ensure_ascii=False))
