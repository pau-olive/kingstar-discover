# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: berrybase.de
# sel_container: div.cms-listing-row div.card.product-box
# notas: Shopware 6. Precio de venta = texto directo de span.product-price
#        (hay que quitar span.list-price, que es el tachado/PVPR).
#        Paginacion por ?p=N. El listado NO trae EAN/GTIN (solo SKU interno) -> no se emite.
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
}
BASE = "https://www.berrybase.de"

# Solo el grid del listado: evita el slider de fabricantes y los carruseles de
# cross-sell (en /sale/ metian 58 "productos" que eran logos de marca).
SCOPES = ["div.cms-listing-row", "div.cms-element-product-listing", "div.cms-listing-col"]
CARD = "div.card.product-box"
PRICE_RE = re.compile(r"\d[\d.\s]*,\d{2}\s*€|\d+\s*€")


def _cards(soup):
    for scope in SCOPES:
        nodes = soup.select(scope)
        if nodes:
            cards, seen = [], set()
            for node in nodes:
                found = node.select(CARD) or ([node] if CARD.split(".")[-1] in (node.get("class") or []) else [])
                for c in found:
                    if id(c) not in seen:
                        seen.add(id(c))
                        cards.append(c)
            if cards:
                return cards
    return soup.select(CARD)


def _price(card):
    """Precio de venta sin el tachado. span.product-price lleva dentro
    span.list-price (PVPR + % ahorrado); hay que sacarlo antes de leer texto."""
    el = card.select_one(".product-price-wrapper span.product-price") \
        or card.select_one("span.product-price") \
        or card.select_one(".product-price")
    if el is None:
        return ""
    txt = " ".join(s.strip() for s in el.find_all(string=True, recursive=False) if s.strip())
    if not txt:
        # algun tema envuelve el importe en otro span; coge solo lo que no sea list-price
        clone = BeautifulSoup(str(el), "lxml")
        for junk in clone.select(".list-price, .list-price-price, .list-price-percentage, "
                                 ".product-price-unit, .product-price-tax"):
            junk.decompose()
        txt = clone.get_text(" ", strip=True)
    txt = txt.replace("\xa0", " ")
    txt = re.sub(r"\s+", " ", txt).strip()
    m = PRICE_RE.search(txt)
    if m:
        prefix = "ab " if txt.lower().startswith("ab ") else ""
        return (prefix + m.group(0)).replace("  ", " ").strip()
    return txt[:40]


def _image(card):
    for img in card.select("div.product-image-wrapper img, img.product-image"):
        classes = img.get("class") or []
        if "cover-switch" in classes:       # 2a imagen (hover), siempre en data-src
            continue
        src = img.get("src") or img.get("data-src") or ""
        if not src:
            ss = img.get("srcset") or img.get("data-srcset") or ""
            if ss:
                src = ss.split(",")[-1].strip().split(" ")[0]
        if src and "placeholder" not in src.lower():
            if src.startswith("//"):
                src = "https:" + src
            return urljoin(BASE, src)
    img = card.select_one("img[data-src], img[src]")
    if img:
        src = img.get("src") or img.get("data-src") or ""
        return urljoin(BASE, src) if src else ""
    return ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out, vistos = [], set()
    for card in _cards(soup):
        info = {}
        raw = card.get("data-product-information")
        if raw:
            try:
                info = json.loads(raw)
            except Exception:
                info = {}
        a_el = card.select_one("a.product-name[href]") or card.select_one("h2 a[href], h3 a[href]")
        nombre = (a_el.get("title") or "").strip() if a_el else ""
        if not nombre and a_el:
            nombre = a_el.get_text(" ", strip=True)
        if not nombre:
            nombre = str(info.get("name") or "").strip()
        nombre = re.sub(r"\s+", " ", nombre).strip(" …….")

        precio = _price(card)
        if not precio and info.get("price") is not None:
            precio = ("%.2f" % float(info["price"])).replace(".", ",") + " €"

        url = urljoin(base_url or BASE, a_el["href"]) if a_el else (base_url or BASE)
        # El listado solo publica SKU interno (product-ordernumber) y el id de Shopware:
        # ninguno es un GTIN -> no se emite ean/asin para no cruzar mal con Amazon.
        prod = {"nombre": nombre, "precio": precio, "imagen": _image(card), "url": url}
        if nombre and precio and url not in vistos:
            vistos.add(url)
            out.append(prod)
    return out


def _page_url(url, n):
    parts = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "p"]
    if n > 1:
        q.append(("p", str(n)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def _pages(html, cat_url, max_pages=5):
    """Shopware pagina con ?p=N (verificado: p=1 y p=2 no solapan)."""
    soup = BeautifulSoup(html, "lxml")
    nums = {1}
    for a in soup.select("nav.pagination a[href], .pagination a[href], a[href*='?p=']"):
        m = re.search(r"[?&]p=(\d+)", a.get("href", ""))
        if m:
            nums.add(int(m.group(1)))
    for inp in soup.select("input.page-input[value], .pagination input[value]"):
        try:
            nums.add(int(inp["value"]))
        except Exception:
            pass
    top = min(max(nums), max_pages)
    return [_page_url(cat_url, n) for n in range(1, top + 1)]


async def extract_products(page):          # <- lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _pages(html, cat_url or page.url)


def scrape(url):                           # <- para probar y para standalone
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=25)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(json.dumps([]))
        sys.exit()
    print(json.dumps(scrape(sys.argv[1]), ensure_ascii=False))
