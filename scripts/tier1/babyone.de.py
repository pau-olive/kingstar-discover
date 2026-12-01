# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: babyone.de
# sel_container: .cms-element-product-listing div.card.product-box
# notas: Shopware 6. El precio de venta es span.unit-price; span.product-price
#        incluye tambien el UVP tachado (span.list-price) -> NO usarlo.
#        La primera .product-image-wrapper es la imagen de HOVER (secundaria):
#        hay que coger la que NO lleva .product-image-wrapper-hover.
#        No se emite ean/asin: la web solo expone su numero de articulo interno
#        (sku 2000...., prefijo GTIN de uso interno) y no hay gtin en el JSON-LD.
#        Paginacion real: ?p=N (comprobado, pagina 2 no solapa con la 1).
import json, re, sys
import httpx
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
           "Accept-Language": "de-DE,de;q=0.9"}
BASE = "https://www.babyone.de"
MAX_PAGES = 5


def _clean(txt):
    return re.sub(r"\s+", " ", (txt or "").replace(" ", " ")).strip()


def _price(item):
    # span.unit-price = precio de venta real (coincide con el PDP).
    el = item.select_one("span.unit-price")
    if el is None:
        wrap = item.select_one("span.product-price")
        if wrap is not None:
            wrap = BeautifulSoup(str(wrap), "lxml")
            for junk in wrap.select(".list-price, .list-price-price, .product-price-unit"):
                junk.decompose()
            el = wrap
    p = _clean(el.get_text(" ", strip=True)) if el is not None else ""
    p = p.replace("*", "").strip()
    # "ab 29,99 €" / "29,99 € - 39,99 €": quedarse con el primero
    m = re.search(r"\d[\d.  ]*,\d{2}\s*€", p)
    return m.group(0).strip() if m else p


def _image(item):
    img = item.select_one(".product-image-wrapper:not(.product-image-wrapper-hover) img") \
        or item.select_one("img.product-image") or item.select_one("img")
    if img is None:
        return ""
    srcset = img.get("srcset") or ""
    best = ""
    for part in srcset.split(","):
        bits = part.strip().split()
        if len(bits) == 2 and bits[1] in ("500w", "390w", "350w"):
            best = bits[0]
            if bits[1] == "500w":
                break
    src = best or img.get("src") or img.get("data-src") or img.get("data-srcset") or ""
    src = src.strip().split()[0] if src.strip() else ""
    if src.startswith("//"):
        src = "https:" + src
    return urljoin(BASE, src) if src else ""


def _name(item):
    brand = item.select_one(".product-brand")
    brand = _clean(brand.get_text(strip=True)) if brand else ""
    # data-product-information lleva el nombre completo (el <p> puede venir cortado por CSS)
    name = ""
    raw = item.get("data-product-information")
    if raw:
        try:
            name = _clean(json.loads(raw).get("name", ""))
        except Exception:
            name = ""
    if not name:
        el = item.select_one("p.product-name, .product-name, a.product-link[title]")
        if el is not None:
            name = _clean(el.get("title") if el.name == "a" else el.get_text(strip=True))
    if brand and name and not name.lower().startswith(brand.lower()):
        return f"{brand} {name}".strip()
    return name or brand


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    # acotar al listado: div.card es generico en Shopware (acordeones FAQ,
    # consentimiento de cookies, menu de cuenta tambien son .card)
    scope = soup.select_one(".cms-element-product-listing") or \
        soup.select_one(".cms-listing-row") or soup
    out = []
    seen = set()
    for item in scope.select("div.card.product-box, div.product-box"):
        nombre = _name(item)
        precio = _price(item)
        a_el = item.select_one("a.product-link[href], a[href]")
        url = urljoin(BASE, a_el["href"]) if a_el and a_el.get("href") else base_url
        if not (nombre and precio):
            continue
        if url in seen:
            continue
        seen.add(url)
        out.append({"nombre": nombre, "precio": precio,
                    "imagen": _image(item), "url": url})
    return out


def _page_urls(html, cat_url):
    soup = BeautifulSoup(html, "lxml")
    pages = []
    for inp in soup.select(".pagination input[name='p'][value]"):
        try:
            pages.append(int(inp["value"]))
        except (ValueError, KeyError):
            pass
    last = max(pages) if pages else 1
    urls = []
    for n in range(2, min(last, MAX_PAGES) + 1):
        parts = urlparse(cat_url)
        q = [(k, v) for k, v in parse_qsl(parts.query) if k != "p"] + [("p", str(n))]
        urls.append(urlunparse(parts._replace(query=urlencode(q))))
    return urls


async def extract_products(page):          # <- lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return [cat_url] + _page_urls(html, cat_url)


def scrape(url):                            # <- para probar y para standalone
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=25)
    return _parse(r.text, url)


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(u), ensure_ascii=False))
