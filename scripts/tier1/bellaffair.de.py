# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: bellaffair.de
# sel_container: .cms-element-product-listing .product-box
# notas: Shopware 6. El precio de venta esta en span.product-price, que CONTIENE
#        anidado el PVP tachado (span.list-price) -> hay que quitarlo antes de leer
#        el texto. Ademas div.product-price-info incluye el precio por 100 ml
#        ("Inhalt: 60 ml (6,58 EUR / 100 ml)"), que NO es el precio.
#        Paginacion por ?p=N. No hay EAN/GTIN en el listado ni en la ficha:
#        product-ordernumber es un id interno de tienda, no se emite.
import json, re, sys
import httpx
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
           "Accept-Language": "de-DE,de;q=0.9"}
BASE = "https://www.bellaffair.de"
MAX_PAGES = 10


def _boxes(soup):
    """Solo el listado de categoria: fuera carruseles (home, cross-sell, topseller).

    En una pagina de categoria real hay .cms-element-product-listing y los
    carruseles de la portada / cross-sell quedan fuera. Los sliders solo se usan
    como ultimo recurso (paginas CMS sin listado, p.ej. la home).
    """
    boxes = []
    for lst in soup.select(".cms-element-product-listing"):
        boxes.extend(lst.select(".product-box"))
    if boxes:
        return boxes
    sin_slider = [b for b in soup.select(".product-box")
                  if not b.find_parent(class_=re.compile(r"product-slider|cross-selling"))]
    if sin_slider:
        return sin_slider
    return soup.select(".product-box")


def _clean(txt):
    return re.sub(r"\s+", " ", (txt or "").replace(" ", " ")).strip()


def _precio(box):
    """Precio de venta sin el PVP tachado (span.list-price) ni el precio por 100 ml."""
    el = box.select_one(".product-price-wrapper span.product-price") \
        or box.select_one("span.product-price")
    if el is None:
        return ""
    el = BeautifulSoup(str(el), "lxml")
    for junk in el.select(".list-price, .product-price-unit, .price-unit-reference, "
                          ".product-price-label, .product-cheapest-price"):
        junk.decompose()
    txt = _clean(el.get_text(" ", strip=True))
    m = re.search(r"\d[\d.\s]*,\d{2}\s*€", txt)
    return m.group(0).strip() if m else txt


def _imagen(box):
    for img in box.select("img.product-image") or box.select("img"):
        src = img.get("src") or img.get("data-src") or ""
        if not src:
            ss = img.get("srcset") or img.get("data-srcset") or ""
            if ss:
                src = ss.split(",")[0].strip().split(" ")[0]
        if src and "placeholder" not in src.lower():
            if src.startswith("//"):
                src = "https:" + src
            return urljoin(BASE, src)
    return ""


def _nombre(box):
    # El JSON de data-product-information trae el nombre completo sin truncar.
    raw = box.get("data-product-information") or ""
    if raw:
        try:
            n = _clean(json.loads(raw).get("name", ""))
            if n:
                return n
        except Exception:
            pass
    el = box.select_one("a.product-name") or box.select_one("[class*='product-name']")
    return _clean(el.get_text(" ", strip=True)) if el else ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out, vistos = [], set()
    for box in _boxes(soup):
        nombre = _nombre(box)
        precio = _precio(box)
        a_el = box.select_one("a.product-name[href]") or box.select_one("a[href]")
        url = urljoin(base_url or BASE, a_el["href"]) if a_el else (base_url or BASE)
        if not (nombre and precio):
            continue
        if url in vistos:
            continue
        vistos.add(url)
        out.append({"nombre": nombre, "precio": precio,
                    "imagen": _imagen(box), "url": url})
    return out


def _page_urls(html, cat_url):
    """URLs de las paginas siguientes (Shopware pagina con ?p=N)."""
    paginas = {int(m) for m in re.findall(r"[?&]p=(\d+)", html or "")}
    ultima = min(max(paginas) if paginas else 1, MAX_PAGES)
    partes = urlsplit(cat_url)
    out = []
    for n in range(2, ultima + 1):
        q = [(k, v) for k, v in parse_qsl(partes.query) if k != "p"] + [("p", str(n))]
        out.append(urlunsplit((partes.scheme, partes.netloc, partes.path,
                               urlencode(q), "")))
    return out


async def extract_products(page):          # <- lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return [cat_url] + _page_urls(html, cat_url)


def scrape(url):                           # <- para probar y para standalone
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=25)
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/haarpflege"
    print(json.dumps(scrape(u), ensure_ascii=False))
