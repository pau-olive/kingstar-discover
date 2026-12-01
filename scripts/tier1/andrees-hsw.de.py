# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: andrees-hsw.de
# sel_container: div.product-item
#
# Tienda ePages (storefront React). Todo el listado viene YA en el HTML estatico,
# dentro de  window.__EP = { storeInitialState: "<json>" }  ->  categoryProductData
# [catId].products[] con name / price.formatted / strikePrice / gtin / href / image.
# OJO: el precio de venta es price.formatted; strikePrice es el TACHADO (no usar).
# Fallback: microdata schema.org de div.product-item (meta[itemprop=price] = venta).
# Paginacion: ?page=N es ACUMULATIVA (page=3 devuelve las 3 paginas), 12 por pagina,
# asi que con una sola peticion a ?page=<total_paginas> se saca la categoria entera.
import json, math, re, sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.andrees-hsw.de"
PER_PAGE = 12
MAX_PAGES = 30
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.6",
}
_STATE_RE = re.compile(r'storeInitialState:\s*"((?:[^"\\]|\\.)*)"', re.S)


def _state(html):
    """Devuelve el dict storeInitialState, o None si no esta."""
    m = _STATE_RE.search(html or "")
    if not m:
        return None
    try:
        return json.loads(json.loads('"' + m.group(1) + '"'))
    except Exception:
        return None


def _img(url):
    if not url:
        return ""
    url = url.replace("{width}", "600")
    url = urljoin(BASE, url)
    if "width=" not in url:
        url += ("&" if "?" in url else "?") + "width=600"
    return url


def _ean(value):
    """Solo EAN/GTIN de verdad (8/12/13/14 digitos). Nada de SKU interno."""
    v = re.sub(r"\D", "", str(value or ""))
    return v if len(v) in (8, 12, 13, 14) else ""


def _from_state(state):
    """Productos del listado de categoria (nunca del carrusel de cross-selling)."""
    out, total = [], 0
    for cat in (state.get("categoryProductData") or {}).values():
        if not isinstance(cat, dict):
            continue
        total = max(total, int(cat.get("totalNumberOfProducts") or 0))
        for p in cat.get("products") or []:
            if not isinstance(p, dict):
                continue
            nombre = (p.get("name") or "").strip()
            price = p.get("price") or {}
            precio = (price.get("formatted") or "").strip()
            if not precio and price.get("amount") is not None:
                precio = "%s €" % ("%.2f" % float(price["amount"])).replace(".", ",")
            href = p.get("href") or (("/p/" + p["slug"]) if p.get("slug") else "")
            prod = {
                "nombre": nombre,
                "precio": precio,
                "imagen": _img((p.get("image") or {}).get("url")),
                "url": urljoin(BASE, href) if href else BASE,
            }
            ean = _ean(p.get("gtin"))
            if ean:
                prod["ean"] = ean
            if nombre and precio:
                out.append(prod)
    return out, total


def _from_html(soup):
    """Fallback microdata. meta[itemprop=price] es SIEMPRE el precio de venta."""
    out = []
    scope = soup.select_one("div.product-list") or soup
    for item in scope.select("div.product-item"):
        t_el = item.select_one("h2.product-item-title, .product-item-title")
        nombre = t_el.get_text(strip=True) if t_el else ""

        precio = ""
        p_el = item.select_one(".product-item-price-new span[aria-hidden='true']")
        if p_el:
            precio = p_el.get_text(strip=True)
        if not precio:
            meta_p = item.select_one("meta[itemprop='price']")
            if meta_p and meta_p.get("content"):
                try:
                    precio = ("%.2f" % float(meta_p["content"])).replace(".", ",") + " €"
                except Exception:
                    precio = meta_p["content"]

        imagen = ""
        meta_i = item.select_one("meta[itemprop='image']")
        if meta_i and meta_i.get("content"):
            imagen = _img(meta_i["content"])
        if not imagen:
            img = item.select_one("img")
            if img:
                imagen = _img(img.get("data-src") or img.get("src") or "")

        a_el = item.select_one("a.product-item-link[href], a[itemprop='url'][href]")
        url = urljoin(BASE, a_el["href"]) if a_el else BASE

        prod = {"nombre": nombre, "precio": precio, "imagen": imagen, "url": url}
        meta_g = item.select_one("meta[itemprop='gtin13'], meta[itemprop='gtin']")
        ean = _ean(meta_g.get("content")) if meta_g else ""
        if ean:
            prod["ean"] = ean
        if nombre and precio:
            out.append(prod)
    return out


def _parse(html, base_url=BASE):
    """Devuelve (productos, total_en_la_categoria)."""
    state = _state(html)
    if state:
        prods, total = _from_state(state)
        if prods:
            return prods, total
    return _from_html(BeautifulSoup(html or "", "lxml")), 0


def _page_url(url, page):
    parts = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"]
    if page > 1:
        q.append(("page", str(page)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def _get(client, url):
    r = client.get(url, headers=HEADERS, follow_redirects=True, timeout=30)
    r.raise_for_status()
    return r.text


def scrape(url):
    """Categoria completa. 1-2 peticiones: ?page=N es acumulativa."""
    with httpx.Client(http2=False) as client:
        prods, total = _parse(_get(client, url), url)
        pages = min(MAX_PAGES, max(1, math.ceil(total / PER_PAGE))) if total else 1
        if total and len(prods) < total and pages > 1:
            try:
                more, _ = _parse(_get(client, _page_url(url, pages)), url)
                if len(more) > len(prods):
                    prods = more
            except Exception:
                pass
    seen, uniq = set(), []
    for p in prods:
        if p["url"] in seen:
            continue
        seen.add(p["url"])
        uniq.append(p)
    return uniq


async def extract_products(page):
    """Worker KSD: la pagina ya esta cargada. Nunca cerrar page."""
    prods, _ = _parse(await page.content(), page.url)
    return prods


async def discover_listing_urls(page, cat_url):
    """?page=N trae TODAS las paginas hasta N, asi que basta la ultima."""
    try:
        _, total = _parse(await page.content(), cat_url)
    except Exception:
        total = 0
    pages = min(MAX_PAGES, max(1, math.ceil(total / PER_PAGE))) if total else 1
    return [_page_url(cat_url, pages)] if pages > 1 else [cat_url]


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(u), ensure_ascii=False))
