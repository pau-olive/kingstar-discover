# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: bauhaus.se
#
# bauhaus.se = Magento 2 (Vaimo). El listado de categoria se sirve YA RENDERIZADO
# en el HTML (httpx basta). Notas de la auditoria:
#
#  * El producto es <a class="card">  (NO div.card) y lleva los datos buenos en
#    atributos: data-name (nombre completo), data-price (precio final numerico),
#    data-brand, data-id (num. de articulo BAUHAUS, NO es EAN).
#  * Scope: solo <ol class="product-items-block"> / div.products-grid. Las paginas
#    CMS (/golv, /toalettstolar) no tienen rejilla, solo carruseles de cross-sell
#    (.card-carousel) -> se usan solo como ultimo recurso.
#  * Precio: span.price-wrapper[data-price-type="finalPrice"] es el precio de venta.
#    En el mismo .price-box viven tambien oldPrice ("Ord. pris") y diffPrice
#    ("Du sparar"), por eso un selector [class*='price'] devuelve los tres pegados.
#  * Precio por unidad de medida: en categorias tipo laminado/pintura el .price-box
#    es "price-unit_price" y lo que se MUESTRA es "129,00 kr/M2", que NO es el precio
#    del producto. El paquete real (388,29 kr, el titular de la ficha) esta en
#    data-price del <a class="card">. Por eso data-price manda sobre el texto.
#  * Imagen: en HTML crudo solo hay data-src/data-srcset; cuando lo abre Playwright
#    el lazyload los convierte en src/srcset. Se aceptan los cuatro.
#  * Sin EAN/GTIN en el listado (si esta, es en la ficha: meta[itemprop=gtin]) y
#    data-id es un codigo interno -> no se emite ni ean ni asin.
#  * Paginacion real: ?p=N (verificado: p=1 y p=2 no solapan ningun producto).
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.bauhaus.se"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "sv-SE,sv;q=0.9,en;q=0.6",
}

GRID_SCOPES = ("ol.product-items-block", "div.products-grid", "div.column.main")


def _collapse(text):
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()


def _fmt_price(value):
    """1995 -> '1 995,00 kr'   388.29 -> '388,29 kr'  (formato sv-SE de la web)."""
    try:
        num = float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return ""
    if num <= 0:
        return ""
    whole, dec = divmod(round(num * 100), 100)
    groups = []
    whole_s = str(int(whole))
    while len(whole_s) > 3:
        groups.insert(0, whole_s[-3:])
        whole_s = whole_s[:-3]
    groups.insert(0, whole_s)
    return "%s,%02d kr" % (" ".join(groups), dec)


def _price_from_card(card):
    # 1) data-price del <a class="card">: precio final del articulo. Es el unico
    #    sitio donde el paquete aparece en las categorias con precio por m2/litro.
    p = _fmt_price(card.get("data-price"))
    if p:
        return p
    # 2) el wrapper marcado explicitamente como finalPrice
    el = card.select_one('span.price-wrapper[data-price-type="finalPrice"]')
    if el is None:
        # 3) el contenedor del precio de venta, nunca el .price-box entero
        #    (ahi estan pegados "Du sparar" y "Ord. pris")
        el = card.select_one("span.price-block__price")
    if el is None:
        return ""
    txt = _collapse(el.get_text(" ", strip=True))
    # por si cayo el contenedor: corta antes de "Du sparar" / "Ord. pris" / "Jmf"
    txt = re.split(r"(?:Du sparar|Ord\.?\s*pris|Jmf|Priset g)", txt)[0]
    return _collapse(txt)


def _image_from_card(card):
    img = card.select_one("img.card__image") or card.select_one("img")
    if img is None:
        return ""
    for attr in ("data-src", "src", "data-original", "data-full-size-image-url"):
        src = (img.get(attr) or "").strip()
        if src and not src.startswith("data:"):
            return urljoin(BASE, src)
    for attr in ("data-srcset", "srcset"):
        raw = (img.get(attr) or "").strip()
        if raw:
            first = raw.split(",")[0].strip().split(" ")[0]
            if first and not first.startswith("data:"):
                return urljoin(BASE, first)
    return ""


def _cards(soup):
    """Acota al listado de la categoria; los carruseles solo como ultimo recurso."""
    for sel in GRID_SCOPES:
        for scope in soup.select(sel):
            cards = scope.select("a.card")
            if cards:
                return cards
    # pagina CMS sin rejilla (/golv, /toalettstolar): ahi los unicos productos
    # que hay son los de los carruseles, asi no se devuelve vacio.
    return soup.select("a.card")


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out = []
    seen = set()
    for card in _cards(soup):
        nombre = _collapse(card.get("data-name"))
        if not nombre:
            n_el = card.select_one("div.card__name")
            nombre = _collapse(n_el.get_text(" ", strip=True)) if n_el else ""
        precio = _price_from_card(card)
        href = (card.get("href") or "").strip()
        url = urljoin(base_url or BASE, href) if href else (base_url or BASE)
        if url in seen:
            continue
        imagen = _image_from_card(card)
        if nombre and precio:
            seen.add(url)
            out.append({"nombre": nombre, "precio": precio, "imagen": imagen, "url": url})
    return out


def _page_url(url, num):
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "p"]
    if num > 1:
        query.append(("p", str(num)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def _next_pages(html, cat_url, limit=4):
    """URLs de las paginas siguientes (?p=N, verificado que el servidor las respeta)."""
    soup = BeautifulSoup(html, "lxml")
    nums = set()
    for a in soup.select('.pages a[href*="p="]'):
        m = re.search(r"[?&]p=(\d+)", a.get("href") or "")
        if m:
            nums.add(int(m.group(1)))
    if not nums:
        return []
    top = min(max(nums), 1 + limit)
    return [_page_url(cat_url, n) for n in range(2, top + 1)]


# ---------------------------------------------------------------- worker de KSD
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return [cat_url] + _next_pages(html, cat_url)


# ------------------------------------------------------------- pruebas / local
def scrape(url, pages=1):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as client:
        r = client.get(url)
        r.raise_for_status()
        out = _parse(r.text, str(r.url))
        for extra in _next_pages(r.text, url)[: max(0, pages - 1)]:
            r2 = client.get(extra)
            if r2.status_code == 200:
                out.extend(_parse(r2.text, str(r2.url)))
        return out


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(target), ensure_ascii=False))
