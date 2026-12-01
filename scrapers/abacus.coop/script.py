# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: abacus.coop
"""Scraper de abacus.coop (cooperativa catalana: llibres, papereria, joguines).

Notas de la auditoria (2026-10-01):
  * La web es Salesforce Commerce Cloud (Demandware) pero el listado llega
    RENDERIZADO EN EL HTML -> no hace falta navegador (tier 2 -> tier 1).
  * El listado real vive en `div.product-grid`. Las URLs de categoria "landing"
    (p.ej. /ca/llibres/novelles/juvenil) NO tienen grid: solo carruseles de
    recomendacion. Hay que acotar el scope al grid para no mezclar productos
    de otras categorias; si la pagina no tiene grid se cae al carrusel.
  * PRECIO: cada tile puede traer DOS `span.sales`:
      - `.priceblock.memberPrice span.sales`  -> "Preu Abacus" (socio, mas bajo,
        mostrado pequeño y en naranja; NO es el precio que paga cualquiera).
      - `.priceblock.standardPrice span.sales` -> precio publico de venta
        (el grande de la ficha) y coincide siempre con `data-price` del tile.
      - `.priceblock.standardPrice del .strike-through` -> PVP tachado.
    Se usa SIEMPRE el de standardPrice (= precio de venta real, no el tachado
    ni el de socio). En libros ese es el PVP con el 5% de descuento legal.
  * Imagenes con lazyload: el src bueno esta en `data-src`.
  * NO hay EAN/GTIN/ISBN en el listado ni en el JSON-LD: `data-pid` es el id
    interno de la tienda ("1604855.67"), asi que no se emite `ean` ni `asin`.
  * Paginacion real: `?pageNo=N`, 24 productos por pagina, total de paginas en
    `ul.pagination[data-count-pages]`. Las paginas fuera de rango devuelven 200
    con 0 productos (de ahi el historico fallo con `?pageNo=81`), por eso
    discover_listing_urls se limita al numero de paginas anunciado.
"""
import json
import re
import sys
from urllib.parse import urljoin, urlparse, urlunparse, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.abacus.coop"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ca-ES,ca;q=0.9,es-ES;q=0.8,es;q=0.7",
}
MAX_PAGES = 100


def _abs(u):
    if not u:
        return ""
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("http"):
        return u
    return urljoin(BASE, u)


def _tiles(soup):
    """Productos del listado, acotados al contenedor del grid."""
    for sel in ("div.product-grid div.product-tile",
                "div.search-container div.product-tile",
                "div.experience-layouts-product-carrousel div.product-tile"):
        tiles = soup.select(sel)
        if tiles:
            return tiles
    return []


def _price(tile):
    # 1) precio publico de venta (el grande). Nunca el tachado (<del>) ni el de socio.
    el = tile.select_one(".priceblock.standardPrice span.sales")
    if el:
        txt = el.get_text(strip=True)
        if txt:
            return txt
    # 2) tile sin bloques member/standard: el primer span.sales que no sea de socio
    for cand in tile.select("span.sales"):
        if cand.find_parent(class_="memberPrice"):
            continue
        if cand.find_parent("del") or cand.find_parent(class_="strike-through"):
            continue
        txt = cand.get_text(strip=True)
        if txt:
            return txt
    # 3) ultimo recurso: atributo data-price del tile (= precio publico)
    dp = tile.get("data-price")
    if dp:
        try:
            return f"{float(dp):.2f}".replace(".", ",") + "€"
        except ValueError:
            return str(dp)
    return ""


def _image(tile):
    img = tile.select_one("img.tile-image, img")
    if not img:
        return ""
    for attr in ("data-src", "data-original", "data-lazy", "src"):
        v = (img.get(attr) or "").strip()
        if v and not v.startswith("data:") and "placeholder" not in v.lower():
            return _abs(v)
    ss = (img.get("data-srcset") or img.get("srcset") or "").strip()
    if ss:
        return _abs(ss.split(",")[0].strip().split(" ")[0])
    return ""


def _url(tile):
    a = tile.select_one("a.link[href]")
    if a:
        return _abs(a["href"])
    fk = tile.select_one("[data-href]")
    if fk:
        return _abs(fk.get("data-href"))
    for a in tile.select("a[href]"):
        href = a.get("href") or ""
        if ".html" in href:
            return _abs(href)
    return ""


def _parse(html, base_url=BASE):
    soup = BeautifulSoup(html, "lxml")
    out, seen = [], set()
    for tile in _tiles(soup):
        pid = tile.get("data-pid") or ""
        nombre = (tile.get("data-name") or "").strip()
        if not nombre:
            n_el = tile.select_one("a.link") or tile.select_one(".pdp-link h2, .pdp-link h3")
            nombre = n_el.get_text(" ", strip=True) if n_el else ""
        nombre = re.sub(r"\s+", " ", nombre).strip()
        precio = _price(tile)
        url = _url(tile) or base_url
        key = pid or url or nombre
        if key in seen:
            continue
        if nombre and precio:
            seen.add(key)
            out.append({"nombre": nombre, "precio": precio,
                        "imagen": _image(tile), "url": url})
    return out


def _page_urls(html, cat_url):
    """URLs de las paginas 2..N segun lo que anuncia la propia paginacion."""
    soup = BeautifulSoup(html, "lxml")
    pag = soup.select_one("ul.pagination[data-count-pages]")
    total = 0
    if pag:
        try:
            total = int(float(pag.get("data-count-pages") or 0))
        except ValueError:
            total = 0
    if not total:
        nums = [int(a["data-page"]) for a in soup.select("a.order-pagination[data-page]")
                if (a.get("data-page") or "").isdigit()]
        total = max(nums) if nums else 1
    total = min(total, MAX_PAGES)
    parts = urlparse(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "pageNo"]
    urls = []
    for n in range(2, total + 1):
        urls.append(urlunparse(parts._replace(query=urlencode(q + [("pageNo", str(n))]))))
    return urls


# ---------- puntos de entrada del contrato KSD ----------

async def extract_products(page):
    """Worker de KingStar: la pagina ya esta cargada. No cerrarla ni esperar."""
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _page_urls(html, cat_url or page.url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, url)


def listing_urls(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        return _page_urls(r.text, url)


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/ca/llibres"
    print(json.dumps(scrape(target), ensure_ascii=False))
