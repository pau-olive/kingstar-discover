# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: boomstore.de
# sel_container: a.c-product-item  (dentro de div.c-product-listing#articles_wrap)
#
# Notas de auditoria (2026-10-01):
#  - El listado real vive en div.c-product-listing#articles_wrap (schema.org/ItemList).
#    Fuera de ese contenedor hay carruseles de cross-sell (c-product-item--card /
#    --teaser) que NO pertenecen a la categoria: se descartan.
#  - El precio de venta esta en .c-product-item__price-render .cssprice[title].
#    El PVP tachado esta en .c-product-item__price-old > del ("statt € 210,96"),
#    que es lo que devolvia el selector [class*='price'] del script anterior.
#  - Las imagenes son lazyload: src = ajax-loader.gif, la buena en data-src.
#  - El EAN/GTIN-13 es el numero de 13 digitos del slug de la ficha
#    (...8887910061152.html); verificado contra itemprop="gtin13" de la ficha.
#    Se valida el digito de control y solo se emite si cuadra. NO se emite asin.
#  - Paginacion por ruta: /Categoria/2/, /Categoria/3/ ... (no ?page=N).
import json
import re
import sys
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "de-DE,de;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
BASE = "https://www.boomstore.de"

_WS = re.compile(r"\s+")
_EAN_IN_URL = re.compile(r"\.(\d{13})\.html")
_PRICE_SUFFIX = re.compile(r"\s*f[uü]r\s+[\d.,]+\s*Euro\s*$", re.I)
_PLACEHOLDER = re.compile(r"(ajax-loader|placeholder|blank|spacer|dummy)", re.I)


def _clean(text):
    return _WS.sub(" ", (text or "").replace("\xa0", " ")).strip()


def _valid_ean13(code):
    """Digito de control GS1 (mod 10). Evita emitir ids internos como EAN."""
    if not code or len(code) != 13 or not code.isdigit():
        return False
    total = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(code[:12]))
    return (10 - total % 10) % 10 == int(code[12])


def _name(item):
    # 1) microdato con el nombre completo y limpio (paginas de categoria)
    meta = item.select_one('meta[itemprop="name"][content]')
    if meta and _clean(meta["content"]):
        return _clean(meta["content"])
    # 2) marca + nombre en spans separados (carruseles y home): hay que unirlos
    #    con espacio, si no sale "Logitech1920 x 1080 Pixel Webcam".
    vendor_el = item.select_one(".c-product-item__vendor")
    name_el = item.select_one(".c-product-item__name")
    if name_el:
        for junk in name_el.select(".ewdiscounttitleappendix"):
            junk.decompose()
        parts = []
        if vendor_el:
            parts.append(_clean(vendor_el.get_text(" ", strip=True)))
        parts.append(_clean(name_el.get_text(" ", strip=True)))
        joined = _clean(" ".join(p for p in parts if p))
        if joined:
            return joined
    # 3) atributo title del visual: "<nombre completo> für 267,96 Euro"
    vis = item.select_one(".c-product-item__visual[title], img[title], img[alt]")
    if vis:
        raw = vis.get("title") or vis.get("alt") or ""
        return _clean(_PRICE_SUFFIX.sub("", raw))
    return ""


def _price(item):
    # Precio de VENTA. Nunca .c-product-item__price-old (el <del> con el PVP).
    css = item.select_one(".c-product-item__price-render .cssprice") \
        or item.select_one(".cssprice")
    if css:
        title = _clean(css.get("title"))
        if title and re.search(r"\d", title):
            return title
        fill = css.select_one(".cssprice-fill") or css.select_one(".cssprice-outline")
        if fill:
            txt = _clean(fill.get_text(" ", strip=True))
            if txt:
                return "€ " + txt if "€" not in txt else txt
    meta = item.select_one('meta[itemprop="price"][content]')
    if meta:
        val = _clean(meta["content"]).replace(".", ",")
        if val:
            return "€ " + val
    return ""


def _old_price(item):
    """PVP tachado, solo informativo (NO es el precio de venta)."""
    el = item.select_one(".c-product-item__price-old del") \
        or item.select_one(".c-product-item__price-old")
    if not el:
        return ""
    m = re.search(r"[\d.]+,\d{2}", _clean(el.get_text(" ", strip=True)))
    return ("€ " + m.group(0)) if m else ""


def _image(item):
    img = item.select_one("img.c-product-item__img") or item.select_one("img")
    if img:
        for attr in ("data-src", "data-original", "data-lazy", "src"):
            val = (img.get(attr) or "").strip()
            if val and not _PLACEHOLDER.search(val):
                if val.startswith("//"):
                    val = "https:" + val
                return urljoin(BASE, val)
    meta = item.select_one('meta[itemprop="image"][content]')
    if meta:
        return urljoin(BASE, _clean(meta["content"]))
    return ""


def _scope(soup):
    """Acota al contenedor del listado; si no existe (home, landings) usa todo."""
    cont = soup.select_one("div.c-product-listing#articles_wrap") \
        or soup.select_one("div.c-product-listing") \
        or soup.select_one('[itemtype$="/ItemList"]')
    return cont or soup


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out, seen = [], set()
    for item in _scope(soup).select("a.c-product-item"):
        href = (item.get("href") or "").strip()
        url = urljoin(BASE, href.split("?")[0]) if href else base_url
        nombre = _name(item)
        precio = _price(item)
        if not (nombre and precio):
            continue
        if url in seen:
            continue
        seen.add(url)
        prod = {"nombre": nombre, "precio": precio, "imagen": _image(item), "url": url}
        m = _EAN_IN_URL.search(url)
        if m and _valid_ean13(m.group(1)):
            prod["ean"] = m.group(1)
        old = _old_price(item)
        if old and old != precio:
            prod["precio_anterior"] = old
        out.append(prod)
    return out


def _page_urls(html, cat_url):
    soup = BeautifulSoup(html, "lxml")
    urls, seen = [], {cat_url.split("?")[0].rstrip("/") + "/"}
    for a in soup.select("a.c-pagination__page[href], .c-pagination a[href]"):
        if not re.fullmatch(r"\d+", a.get_text(strip=True) or ""):
            continue
        u = urljoin(BASE, a["href"].split("?")[0])
        if not u.endswith("/"):
            u += "/"
        if u not in seen:
            seen.add(u)
            urls.append(u)
    return urls


async def extract_products(page):          # ← lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):   # ← paginacion por ruta /2/, /3/
    html = await page.content()
    return _page_urls(html, cat_url)


def scrape(url):                           # ← para probar y para standalone
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=25)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(url), ensure_ascii=False))
