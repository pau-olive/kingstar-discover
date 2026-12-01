# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: ars24.com
# sel_container: div.product-box
# notas: Shopware 6. Listado scopeado a .cms-element-product-listing (fuera cross-sell).
#        Imagen real en data-src/data-srcset (src es un GIF base64 de lazyload).
#        Precio de venta en .product-price (se excluye .list-price tachado).
#        Nombres doble-escapados en el HTML (&amp;amp;) -> unescape dos veces.
#        Paginacion Shopware por ?p=N (verificada: p=2 trae productos distintos).
import html as _html
import json
import re
import sys
from urllib.parse import urljoin, urlparse, urlunparse, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
           "Accept-Language": "en-US,en;q=0.9,de;q=0.8"}
BASE = "https://www.ars24.com"

_LISTING_SCOPES = ("div.cms-element-product-listing", "div.js-listing-wrapper",
                   "div.cms-element-product-listing-wrapper")


def _clean_text(value):
    if not value:
        return ""
    txt = _html.unescape(_html.unescape(str(value)))
    return re.sub(r"\s+", " ", txt).strip()


def _best_image(img):
    """La imagen real vive en data-src / data-srcset; src es un placeholder base64."""
    if img is None:
        return ""
    for attr in ("data-src", "data-original", "data-full-size-image-url"):
        v = (img.get(attr) or "").strip()
        if v and not v.startswith("data:"):
            return v
    for attr in ("data-srcset", "srcset"):
        raw = (img.get(attr) or "").strip()
        if not raw:
            continue
        best, best_w = "", -1
        for part in raw.split(","):
            bits = part.strip().split()
            if not bits or bits[0].startswith("data:"):
                continue
            w = -1
            if len(bits) > 1:
                m = re.match(r"(\d+)[wx]", bits[1])
                if m:
                    w = int(m.group(1))
            if w > best_w:
                best, best_w = bits[0], w
        if best:
            return best
    v = (img.get("src") or "").strip()
    return "" if v.startswith("data:") else v


def _price(item):
    """Precio de venta: .product-price, descartando el tachado (.list-price/before-price)."""
    scope = item.select_one(".product-price-wrapper") or item.select_one(".product-price-info") or item
    for el in scope.select(".product-price"):
        # Ojo: "with-list-price" SI es el precio de venta; "list-price" es el tachado.
        tokens = set(el.get("class") or [])
        if tokens & {"list-price", "before-price", "list-price-price", "product-price--list"}:
            continue
        txt = _clean_text(el.get_text(" ", strip=True))
        if txt and re.search(r"\d", txt):
            return txt
    # Productos con variantes por vehiculo: "From / ab EUR X" en .product-cheapest-price
    cheap = item.select_one(".product-cheapest-price")
    if cheap:
        txt = _clean_text(cheap.get_text(" ", strip=True))
        if txt and re.search(r"\d", txt):
            return txt
    return ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    scopes = []
    for sel in _LISTING_SCOPES:
        scopes = soup.select(sel)
        if scopes:
            break
    boxes = []
    seen_box = set()
    for sc in (scopes or [soup]):
        for b in sc.select("div.product-box"):
            if id(b) not in seen_box:
                seen_box.add(id(b))
                boxes.append(b)

    out = []
    seen_url = set()
    for item in boxes:
        a_el = (item.select_one("a.product-name[href]")
                or item.select_one("a.product-image-link[href]")
                or item.select_one("a[href]"))
        nombre = ""
        n_el = item.select_one("a.product-name") or item.select_one(".product-name")
        if n_el is not None:
            nombre = _clean_text(n_el.get("title") or n_el.get_text(" ", strip=True))
        if not nombre:
            dpi = item.get("data-product-information")
            if dpi:
                try:
                    nombre = _clean_text(json.loads(dpi).get("name", ""))
                except Exception:
                    pass
        if not nombre and a_el is not None:
            nombre = _clean_text(a_el.get("title") or a_el.get_text(" ", strip=True))

        precio = _price(item)
        imagen = _best_image(item.select_one(".product-image-wrapper img") or item.select_one("img"))
        if imagen.startswith("//"):
            imagen = "https:" + imagen
        elif imagen:
            imagen = urljoin(BASE, imagen)
        url = urljoin(base_url or BASE, a_el["href"]) if a_el is not None else (base_url or BASE)

        if not (nombre and precio):
            continue
        if url in seen_url:
            continue
        seen_url.add(url)
        out.append({"nombre": nombre, "precio": precio, "imagen": imagen, "url": url})
    return out


def _page_urls(html, cat_url, max_pages=5):
    """Paginacion Shopware: ?p=N (radios name="p" dentro de ul.pagination)."""
    soup = BeautifulSoup(html, "lxml")
    nums = set()
    for inp in soup.select("ul.pagination input[name='p'][value]"):
        try:
            n = int(inp["value"])
        except (ValueError, KeyError):
            continue
        if n > 1:
            nums.add(n)
    for lbl in soup.select("ul.pagination .page-link"):
        t = lbl.get_text(strip=True)
        if t.isdigit() and int(t) > 1:
            nums.add(int(t))
    parts = urlparse(cat_url)
    urls = []
    for n in sorted(nums)[:max_pages]:
        q = [(k, v) for k, v in parse_qsl(parts.query) if k != "p"]
        q.append(("p", str(n)))
        urls.append(urlunparse(parts._replace(query=urlencode(q))))
    return urls


async def extract_products(page):          # <- lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return [cat_url] + _page_urls(html, cat_url)


def scrape(url):                           # <- para probar y para standalone
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=25)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/en/car-radios/"
    print(json.dumps(scrape(u), ensure_ascii=False))
