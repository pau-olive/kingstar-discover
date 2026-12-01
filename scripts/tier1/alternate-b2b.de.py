# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: alternate-b2b.de
# sel_container: div.listing-container a.productBox  (listados reales)
#                div.product-carousel-card           (portada / landing con carruseles)
# nota: los precios son PUBLICOS sin login pero son NETOS, "zzgl. MwSt." (sin IVA aleman 19%).
# nota: span.price es el precio de venta; span.line-through / .strike-price es el
#       "Bestpreis der letzten 30 Tage" (tachado) y NO debe emitirse.
# nota: el listado no publica EAN/GTIN (solo esta en la ficha), y data-articleid es el
#       id interno de ALTERNATE -> no se emite ni asin ni ean.
import json, re, sys
import httpx
from bs4 import BeautifulSoup
from urllib.parse import urljoin

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
           "Accept-Language": "de-DE,de;q=0.9"}
BASE = "https://www.alternate-b2b.de"

STRUCK = ".line-through, .strike-price, .campaign-timer-striked-price-section, .best-price"
PRICE_RE = re.compile(r"\d")


def _txt(el):
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""


def _price(item):
    for bad in item.select(STRUCK):          # fuera el tachado (Bestpreis 30 Tage)
        bad.decompose()
    for sel in ("span.price", "div.price", "[class~='price']"):
        for el in item.select(sel):
            t = _txt(el)
            if t and PRICE_RE.search(t):
                return t
    return ""


def _name(item):
    n = _txt(item.select_one("div.product-name, [class~='product-name']"))
    man = _txt(item.select_one("div.manufacturer, [class~='manufacturer']"))
    if man and not n.lower().startswith(man.lower()):
        n = (man + " " + n).strip()
    sub = _txt(item.select_one("span.product-name-sub, [class~='product-name-sub']"))
    if sub and sub not in n:
        n = (n + ", " + sub).strip()
    return n


def _image(item):
    img = item.select_one("img.productPicture") or item.select_one("img[src]")
    if not img:
        return ""
    src = (img.get("src") or img.get("data-src") or img.get("data-original") or "").strip()
    if not src:
        srcset = img.get("srcset") or ""
        src = srcset.split(",")[0].strip().split(" ")[0] if srcset else ""
    if src.startswith("//"):
        src = "https:" + src
    return urljoin(BASE, src) if src else ""


def _url(item, base_url):
    href = item.get("href") if item.name == "a" else None
    if not href:
        a = item.select_one("a[href*='/html/product/']") or item.select_one("a[href]")
        href = a.get("href") if a else None
    return urljoin(BASE, href) if href else base_url


def _items(soup):
    """Listado real si existe; si no (portada/landing), tarjetas de carrusel."""
    cont = soup.select_one("div.listing-container") or soup.select_one("div.listing")
    if cont:
        boxes = cont.select("a.productBox, .productBox")
        if boxes:
            return boxes
    boxes = soup.select("a.productBox, .productBox")
    if boxes:
        return boxes
    return soup.select("div.product-carousel-card")


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out, vistos = [], set()
    for item in _items(soup):
        nombre = _name(item)
        precio = _price(item)
        u = _url(item, base_url)
        if not nombre or not precio:
            continue
        if u in vistos:
            continue
        vistos.add(u)
        out.append({"nombre": nombre, "precio": precio, "imagen": _image(item), "url": u})
    return out


def _pages(html, cat_url, limit=5):
    """URLs de paginacion (?page=N). Verificado: page=2 no solapa con page=1."""
    nums = {int(n) for n in re.findall(r"[?&]page=(\d+)", html.replace("&amp;", "&"))}
    last = max(nums) if nums else 1
    sep = "&" if "?" in cat_url else "?"
    base = re.sub(r"([?&])page=\d+", r"\1", cat_url).rstrip("?&")
    sep = "&" if "?" in base else "?"
    return [f"{base}{sep}page={n}" for n in range(2, min(last, limit) + 1)]


async def extract_products(page):          # lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return [cat_url] + _pages(html, cat_url)


def scrape(url):                           # para probar y para standalone
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=25)
    return _parse(r.text, url)


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(url), ensure_ascii=False))
