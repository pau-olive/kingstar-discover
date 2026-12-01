# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: probems.be
"""Scraper KSD para probems.be (BEMS — mayorista belga de merchandising pop culture).

Hallazgos de la investigacion:
  * El listado es HTML estatico servido por httpx (sin JS, sin anti-bot).
  * Cada producto es `div[id^="TILE_<id>"].card.card-custom.gutter-b`.
  * El precio MAYORISTA (PA) exige login ("Prix accessible aux professionnels
    uniquement"), pero el PVP (precio de venta publico recomendado TTC) SI esta
    en el listado, en un `<a title="Prix de vente public conseille TTC.">PVP: 34.99€</a>`.
  * Refuerzo: cada tile lleva un `gtag("event","add_to_cart",{...value: 34.99,
    items:[{item_id,item_name}]})` inline con nombre y precio exactos.
  * Si un tile no trae PVP ni gtag, se entra a la ficha del producto
    (`precio_ficha`) donde el PVP tambien aparece. Maximo MAX_FICHAS peticiones
    a ~1 req/s.
  * Paginacion: NO es querystring (?paged=N se ignora). Va dentro del slug:
    el 4o numero contando desde el final es la pagina.
      Liste-arrivages-1-<pagina>-8-6-1.html
      Shop-Lorcana-234-<pagina>-1-6-1.html
      Theme-Figurine-1-9-<pagina>-1-6-1.html
    20 productos por pagina; el total sale de "N article(s) correspondant(s)".
"""
import asyncio
import json
import math
import re
import sys
import time
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.probems.be/fr/"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "fr-BE,fr;q=0.9,nl;q=0.8",
}
PER_PAGE = 20
MAX_PAGES = 40          # tope de paginas que devuelve discover_listing_urls
MAX_FICHAS = 6          # tope de fichas de producto por pagina de listado
REQ_DELAY = 1.1         # ~1 peticion/segundo

_GTAG_RE = re.compile(
    r'gtag\(\s*"event"\s*,\s*"add_to_cart"\s*,\s*\{\s*currency:\s*"[A-Z]*"\s*,\s*'
    r'value:\s*([\d.]*)\s*,\s*items:\s*\[\s*\{\s*item_id:\s*"(\d+)"\s*,\s*'
    r'item_name:\s*"(.*?)"\s*,', re.S)
_PVP_RE = re.compile(r'PVP\s*:?\s*([\d]+[.,]?[\d]*)\s*€')
_TOTAL_RE = re.compile(r'([\d]+)\s*article\(s\)')


# ---------------------------------------------------------------- helpers
def _txt(el):
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""


def _gtag_map(html):
    """{item_id: (precio, nombre)} a partir de los gtag add_to_cart inline."""
    out = {}
    for value, iid, name in _GTAG_RE.findall(html):
        try:
            name = json.loads('"%s"' % name.replace('"', '\\"'))
        except Exception:
            name = name.replace("\\'", "'").replace('\\"', '"')
        out[iid] = (value.strip(), name.strip())
    return out


def _price_from_tile(tile):
    """PVP del tile: el <a> con el tooltip de 'Prix de vente public conseille'."""
    for a in tile.select('a[title*="public"], a[title*="PVP"], strong, span'):
        m = _PVP_RE.search(_txt(a))
        if m:
            return m.group(1).replace(",", ".") + "€"
    m = _PVP_RE.search(_txt(tile))
    return m.group(1).replace(",", ".") + "€" if m else ""


def _price_from_ficha(url, client=None):
    """Entra a la ficha del producto y saca el PVP (precio_ficha)."""
    try:
        if client is None:
            r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=25)
        else:
            r = client.get(url, timeout=25)
        m = _PVP_RE.search(r.text)
        if m:
            return m.group(1).replace(",", ".") + "€"
        m = _GTAG_RE.search(r.text)
        if m and m.group(1):
            return m.group(1) + "€"
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------- parseo
def _parse(html, base_url, fichas=True, client=None):
    soup = BeautifulSoup(html, "lxml")
    gt = _gtag_map(html)
    base_url = base_url or BASE
    out, pendientes = [], []

    for tile in soup.select('div[id^="TILE_"]'):
        iid = (tile.get("id") or "").replace("TILE_", "")
        a_name = tile.select_one('.card-title a[href]') or tile.select_one('a[id^="href_modele_"]')
        h_name = tile.select_one(".card-title h2") or tile.select_one(".card-title")
        nombre = _txt(a_name) or (h_name.get("title", "").strip() if h_name else "")
        if not nombre and h_name:
            nombre = _txt(h_name)
        precio = _price_from_tile(tile)
        if iid in gt:
            g_precio, g_nombre = gt[iid]
            nombre = nombre or g_nombre
            if not precio and g_precio:
                precio = g_precio + "€"

        img_el = tile.select_one("img[data-src], img[src]")
        imagen = ""
        if img_el:
            imagen = (img_el.get("data-src") or img_el.get("src") or "").strip()
            if imagen.startswith("//"):
                imagen = "https:" + imagen
            elif imagen and not imagen.startswith("http"):
                imagen = urljoin(base_url, imagen)

        url = urljoin(base_url, a_name["href"]) if (a_name and a_name.get("href")) else base_url
        prod = {"nombre": nombre, "precio": precio, "imagen": imagen, "url": url}
        if nombre and not precio and fichas:
            pendientes.append(prod)
        if nombre or precio:
            out.append(prod)

    # precio_ficha: los que no traian PVP en el listado
    for prod in pendientes[:MAX_FICHAS]:
        if prod["url"] and prod["url"] != base_url:
            time.sleep(REQ_DELAY)
            prod["precio"] = _price_from_ficha(prod["url"], client)

    return out


# ------------------------------------------------- paginacion / discover
def _page_urls(html, cat_url):
    """URLs de las paginas siguientes del mismo listado."""
    path = urlsplit(cat_url).path
    name = path.rsplit("/", 1)[-1]
    m = re.match(r"^(.*?)((?:-\d+){5})\.html$", name)
    if not m:
        return []
    head, nums = m.group(1), m.group(2).strip("-").split("-")
    # nums = [<id>, <pagina>, x, y, z]  →  la pagina es el 4o numero desde el final
    total = 0
    mt = _TOTAL_RE.search(html or "")
    if mt:
        total = int(mt.group(1))
    paginas = max(1, min(MAX_PAGES, math.ceil(total / PER_PAGE) if total else 1))
    urls = []
    for p in range(1, paginas + 1):
        nums[-4] = str(p)
        urls.append(urljoin(BASE, "%s-%s.html" % (head, "-".join(nums))))
    return urls


async def discover_listing_urls(page, cat_url):
    """Fase DISCOVER: todas las paginas de la categoria (incluida la primera)."""
    try:
        html = await page.content()
    except Exception:
        html = ""
    if cat_url and "article(s)" not in html:
        try:
            r = httpx.get(cat_url, headers=HEADERS, follow_redirects=True, timeout=25)
            html = r.text
        except Exception:
            pass
    urls = _page_urls(html, cat_url or (page.url if page else BASE))
    return urls or ([cat_url] if cat_url else [])


# ---------------------------------------------------------------- entradas
async def extract_products(page):
    """Fase VERIFY/scrape: productos de la pagina ya cargada por el worker."""
    html = await page.content()
    return _parse(html, page.url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url), client=c)


def scrape_all(cat_url, max_pages=3):
    """Utilidad: recorre varias paginas del listado (~1 req/s)."""
    vistos, out = set(), []
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(cat_url)
        html = r.text
        out += _parse(html, str(r.url), client=c)
        for u in _page_urls(html, cat_url)[1:max_pages]:
            time.sleep(REQ_DELAY)
            rr = c.get(u)
            out += _parse(rr.text, str(rr.url), client=c)
    res = []
    for p in out:
        if p["url"] in vistos:
            continue
        vistos.add(p["url"])
        res.append(p)
    return res


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else urljoin(BASE, "Liste-arrivages-1-1-8-6-1.html")
    print(json.dumps(scrape(url), ensure_ascii=False))
