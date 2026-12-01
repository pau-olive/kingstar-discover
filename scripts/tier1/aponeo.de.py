# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: aponeo.de
# sel_container: div.apn-product-list div.apn-product-list-item
#
# Notas de la web (farmacia online alemana):
#  - Casi todos los productos llevan precio de referencia TACHADO (AVP/UVP/MRP) en
#    div.apn-price-label > span.apn-price-label-amount. El precio de VENTA real es
#    div.apn-product-list-price (y el atributo data-gross-price del input oculto).
#    OJO: [class*='price'] casa primero con el wrapper y devuelve el tachado delante.
#  - div.apn-product-list-price-info es el precio por unidad "(562,60 €/1 kg)": no es precio.
#  - La imagen real va en data-src / data-srcset (lazyload); img[src] es un GIF base64
#    y el primer <img> del item es el badge "Aponeos Choice".
#  - El id que la web llama "gtin" en su dataLayer es en realidad la PZN alemana
#    (8 dígitos), NO un EAN/GTIN-13 -> no se emite como ean.
#  - Paginación por slug: /categoria/seiteN.html (no acepta ?page=N).
#  - Las páginas "hub" de categoría madre no tienen listado, solo carruseles
#    div.apn-teaser.recommendations; se usan solo como respaldo.
import json, re, sys
import httpx
from bs4 import BeautifulSoup
from urllib.parse import urljoin

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
           "Accept-Language": "de-DE,de;q=0.9"}
BASE = "https://www.aponeo.de"


def _best_srcset(value):
    best, best_w = "", -1
    for part in (value or "").split(","):
        part = part.strip()
        if not part:
            continue
        bits = part.split()
        url = bits[0]
        w = 0
        if len(bits) > 1 and bits[1].endswith("w"):
            try:
                w = int(bits[1][:-1])
            except ValueError:
                w = 0
        if w > best_w:
            best, best_w = url, w
    return best


def _imagen(item):
    box = item.select_one("div.apn-product-list-product-image") or item
    img = box.select_one("img")
    src = ""
    if img:
        src = img.get("data-src") or img.get("data-original") or ""
        if not src:
            src = _best_srcset(img.get("data-srcset") or img.get("srcset"))
    if not src:
        for s in box.select("source"):
            src = _best_srcset(s.get("data-srcset") or s.get("srcset"))
            if src:
                break
    if not src and img:
        cand = img.get("src", "")
        if not cand.startswith("data:"):
            src = cand
    if src.startswith("//"):
        src = "https:" + src
    return urljoin(BASE, src) if src else ""


def _precio(item):
    # precio de VENTA: nunca el AVP/UVP/MRP tachado (div.apn-price-label)
    el = item.select_one("div.apn-product-list-price")
    if el:
        txt = el.get_text(" ", strip=True).replace("\xa0", " ")
        txt = re.sub(r"\s+", " ", txt).strip()
        if re.search(r"\d", txt):
            return txt
    inp = item.select_one("input[data-gross-price]")
    if inp:
        raw = (inp.get("data-gross-price") or "").strip()
        if re.match(r"^\d+(\.\d+)?$", raw):
            return f"{float(raw):.2f}".replace(".", ",") + " €"
    return ""


def _nombre(item):
    a = item.select_one("a.apn-product-list-product-name")
    if a:
        n = a.get_text(" ", strip=True)
        if n:
            return re.sub(r"\s+", " ", n)
    inp = item.select_one("input[data-name]")
    if inp and inp.get("data-name"):
        return inp["data-name"].strip()
    return ""


def _items(soup):
    # 1) listado real de categoría
    out = []
    for cont in soup.select("div.apn-product-list"):
        out.extend(cont.select("div.apn-product-list-item"))
    if out:
        return out
    # 2) respaldo: página hub sin listado (solo carruseles de la propia categoría)
    return soup.select("div.apn-product-list-item")


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    productos, vistos = [], set()
    for item in _items(soup):
        nombre = _nombre(item)
        precio = _precio(item)
        a = item.select_one("a.apn-product-list-product-name[href]") or item.select_one("a[href]")
        url = urljoin(base_url or BASE, a["href"]) if a else (base_url or BASE)
        if not (nombre and precio):
            continue
        if url in vistos:
            continue
        vistos.add(url)
        productos.append({"nombre": nombre, "precio": precio,
                          "imagen": _imagen(item), "url": url})
    return productos


def _paginas(html, cat_url, limite=5):
    soup = BeautifulSoup(html, "lxml")
    urls = []
    for a in soup.select("a[href*='seite']"):
        href = a.get("href") or ""
        if re.search(r"/seite\d+\.html$", href):
            u = urljoin(cat_url, href)
            if u not in urls and u != cat_url:
                urls.append(u)
    urls.sort(key=lambda u: int(re.search(r"seite(\d+)\.html", u).group(1)))
    return urls[:limite]


async def extract_products(page):          # lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    urls = [cat_url] + _paginas(html, page.url or cat_url)
    if len(urls) == 1:                      # hub sin listado: baja a subcategorías
        soup = BeautifulSoup(html, "lxml")
        base_path = re.sub(r"https?://[^/]+", "", cat_url).rstrip("/")
        for a in soup.select("a[href]"):
            href = a.get("href") or ""
            path = re.sub(r"https?://[^/]+", "", href)
            if base_path and path.startswith(base_path + "/") and path.endswith("/"):
                u = urljoin(cat_url, href)
                if u not in urls:
                    urls.append(u)
    return urls[:12]


def scrape(url):                            # para probar y para standalone
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=25)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(u), ensure_ascii=False))
