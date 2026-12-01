# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: calumet.de
# sel_container: .cms-element-product-listing a.c-product-tile
#
# Notas de auditoria (2026-10-01):
# - calumetphoto.de es un dominio heredado: TODAS sus URLs responden 301 a
#   www.calumet.de (home y rutas internas). El dominio real de la tienda es
#   calumet.de; las URLs se canonicalizan siempre a calumet.de.
# - HTML estatico: httpx devuelve el listado completo -> tier1 (antes tier3 con
#   Playwright, innecesario).
# - Precios SIEMPRE brutos, con IVA aleman incluido ("inkl. MwSt." en todos los
#   tiles y en la ficha). No hay modo neto/B2B en el escaparate publico.
# - El precio de venta es .c-Price-final .c-Price-finalValue; el tachado es
#   .c-Price-strikePriceValue (UVP). Verificado contra ficha de producto.
# - Paginacion real por querystring ?p=N (nav.c-Pagination[data-url-parameter]).
# - NO se emite asin: la tienda no publica ASIN. Los numeros del slug son
#   referencias de fabricante y provocaban matches falsos contra Amazon.
# - ean solo si es GTIN-13 con digito de control valido (los UPC-A de 12 digitos
#   se normalizan a 13 con cero a la izquierda).
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.calumet.de"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9",
}

TILE = "a.c-product-tile"
# Contenedores del listado de categoria (Shopware/tema Calumet).
SEL_LISTING = ".cms-element-product-listing, .js-listing-wrapper, .cms-listing-row"
# Bloques que NO son el listado: accesorios/cross-sell de la ficha de producto.
SEL_CROSS = ".c-accessories, .accessories-tile, [class*='cross-selling'], [class*='crossSelling']"
MAX_PAGES = 20


def _clean(txt):
    return re.sub(r"\s+", " ", (txt or "").replace("\xa0", " ")).strip()


def _valid_gtin13(value):
    """Devuelve el GTIN-13 normalizado si el digito de control cuadra; si no, None."""
    v = re.sub(r"\D", "", value or "")
    if len(v) == 12:          # UPC-A -> GTIN-13 con cero a la izquierda
        v = "0" + v
    if len(v) != 13:
        return None
    digits = [int(c) for c in v]
    total = sum(d * (1 if i % 2 == 0 else 3) for i, d in enumerate(digits[:12]))
    return v if (total + digits[12]) % 10 == 0 else None


def _canon(href, base_url):
    if not href:
        return base_url
    u = urljoin(BASE, href)
    # calumetphoto.de -> calumet.de (el dominio viejo solo redirige)
    u = re.sub(r"^https?://(www\.)?calumetphoto\.de", BASE, u)
    return u


def _image(item):
    img = item.select_one("img.product-image")
    if img is None:
        for cand in item.select("img"):
            cls = " ".join(cand.get("class") or [])
            if "manufacturer" in cls or "logo" in cls:   # logo de marca, no la foto
                continue
            img = cand
            break
    if img is None:
        return ""
    src = (img.get("src") or "").strip()
    if not src:
        # lazy-load / responsive: coger la candidata mas ancha del srcset
        best, best_w = "", -1
        for part in (img.get("srcset") or img.get("data-srcset") or "").split(","):
            bits = part.strip().split()
            if not bits:
                continue
            w = int(re.sub(r"\D", "", bits[-1]) or 0) if len(bits) > 1 else 0
            if w >= best_w:
                best, best_w = bits[0], w
        src = best or (img.get("data-src") or img.get("data-original") or "").strip()
    if src.startswith("//"):
        src = "https:" + src
    elif src and not src.startswith("http"):
        src = urljoin(BASE, src)
    return src


def _tiles(soup):
    """Acota el scope: solo los tiles del listado de la categoria.

    Si la pagina no es un listado (ficha de producto, home) se usan los tiles de
    la pagina EXCLUYENDO los bloques de accesorios/cross-sell, que no pertenecen
    a la categoria.
    """
    listings = soup.select(SEL_LISTING)
    if listings:
        out, seen = [], set()
        for box in listings:
            for t in box.select(TILE):
                if id(t) not in seen:
                    seen.add(id(t))
                    out.append(t)
        if out:
            return out
    cross = {id(t) for box in soup.select(SEL_CROSS) for t in box.select(TILE)}
    return [t for t in soup.select(TILE) if id(t) not in cross]


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    productos = []
    for item in _tiles(soup):
        nombre_el = item.select_one("div.c-product-name, .c-product-name")
        nombre = _clean(nombre_el.get_text(" ", strip=True)) if nombre_el else ""
        # El atributo title del tile trae el nombre completo: usarlo si es mas largo
        titulo = _clean(item.get("title", ""))
        if len(titulo) > len(nombre):
            nombre = titulo

        # Precio de VENTA: siempre dentro de .c-Price-final.
        # El tachado (UVP) vive en .c-Price-strikePriceValue y se ignora.
        precio_el = (item.select_one(".c-Price-final .c-Price-finalValue")
                     or item.select_one(".c-Price-finalValue"))
        precio = _clean(precio_el.get_text(" ", strip=True)) if precio_el else ""

        imagen = _image(item)
        url = _canon(item.get("href", ""), base_url)

        prod = {"nombre": nombre, "precio": precio, "imagen": imagen, "url": url}

        ean = None
        for prop in ("gtin13", "gtin", "gtin12", "gtin14"):
            meta = item.find("meta", itemprop=prop)
            if meta:
                ean = _valid_gtin13(meta.get("content", ""))
                if ean:
                    break
        if ean:
            prod["ean"] = ean          # solo GTIN-13 con digito de control valido

        if nombre and precio:
            productos.append(prod)
    return productos


def _page_urls(html, cat_url):
    """URLs de las paginas siguientes del listado (paginacion real por ?p=N)."""
    soup = BeautifulSoup(html, "lxml")
    nav = soup.select_one("nav.c-Pagination, [data-total-pages]")
    if not nav:
        return []
    try:
        total = int(nav.get("data-total-pages") or 0)
    except ValueError:
        total = 0
    if total < 2:
        return []
    param = nav.get("data-url-parameter") or "p"
    parts = urlsplit(_canon(cat_url, cat_url))
    out = []
    for n in range(2, min(total, MAX_PAGES) + 1):
        q = [(k, v) for k, v in parse_qsl(parts.query) if k != param]
        q.append((param, str(n)))
        out.append(urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), "")))
    return out


async def extract_products(page):          # <- lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    try:
        html = await page.content()
    except Exception:
        html = ""
    urls = [_canon(cat_url, cat_url)] + _page_urls(html, cat_url)
    if len(urls) == 1:
        r = httpx.get(_canon(cat_url, cat_url), headers=HEADERS,
                      follow_redirects=True, timeout=25)
        urls += _page_urls(r.text, cat_url)
    vistos, out = set(), []
    for u in urls:
        if u not in vistos:
            vistos.add(u)
            out.append(u)
    return out


def scrape(url):                           # <- para probar y standalone
    r = httpx.get(_canon(url, url), headers=HEADERS, follow_redirects=True, timeout=25)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(u), ensure_ascii=False))
