# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: bike-discount.de
# sel_container: div.card.product-box (dentro de div.cms-element-product-listing)
#
# Shopware 6. El listado llega completo en el HTML plano (48 productos/pagina),
# no hace falta navegador.
#
# OJO (verificado contra fichas reales): el 100% del catalogo lleva PVP tachado
# ("UVP* 4.399,00 €") DENTRO del mismo <span class="product-price"> que el precio
# de venta. Cualquier selector tipo [class*='price'] / span.product-price leido en
# bloque devuelve el tachado PRIMERO. Aqui se elimina span.list-price antes de leer.
import json
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.bike-discount.de"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
}
MAX_PAGES = 5          # tope de paginas en discover_listing_urls
SEL_LISTING = "div.cms-element-product-listing, div.js-listing-wrapper"
SEL_CARD = "div.card.product-box"
# los carruseles de recomendados/cross-sell usan el mismo card: hay que excluirlos
SEL_SLIDER = ("product-slider-item", "cms-element-product-slider", "product-slider")


def _clean(text):
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()


def _price_text(card):
    """Precio de VENTA. Quita span.list-price (el UVP tachado) y el 'ab' de variantes."""
    for sel in ("span.product-price", "div.product-cheapest-price"):
        el = card.select_one(sel)
        if el is None:
            continue
        clone = BeautifulSoup(str(el), "lxml")
        for bad in clone.select("span.list-price, .list-price-price, del, s, "
                                ".product-price-unit, .visually-hidden"):
            bad.decompose()
        txt = _clean(clone.get_text(" "))
        txt = re.sub(r"^(?:ab|from|Ab)\s+", "", txt)
        txt = re.sub(r"^UVP\*?\s*", "", txt)
        if re.search(r"\d", txt):
            return txt
    return ""


def _name(card, info):
    """Nombre completo = marca + nombre. El h3/title del card trae solo el modelo."""
    marca = _clean(info.get("brand"))
    nombre = _clean(info.get("name"))
    if not nombre:
        t = card.select_one("div.product-title a")
        if t is not None:
            b = t.find("b")
            marca = marca or _clean(b.get_text() if b else "")
            if b:
                b.decompose()
            nombre = _clean(t.get_text(" ")) or _clean(t.get("title"))
    if marca and not nombre.lower().startswith(marca.lower()):
        return f"{marca} {nombre}".strip()
    return nombre


def _image(card):
    """El src del listado es un GIF base64 de 1x1 (lazysizes): el bueno va en data-src."""
    img = card.select_one("img.product-image") or card.select_one("img")
    if img is None:
        return ""
    for attr in ("data-src", "data-original", "src"):
        v = (img.get(attr) or "").strip()
        if v and not v.startswith("data:"):
            return urljoin(BASE, v)
    for attr in ("data-srcset", "srcset"):
        v = (img.get(attr) or "").strip()
        for part in v.split(","):
            cand = part.strip().split(" ")[0].strip()
            if cand and not cand.startswith("data:"):
                return urljoin(BASE, cand)
    return ""


def _url(card, base_url):
    a = card.select_one("div.product-title a[href]") or card.select_one("a.product-image-link[href]") \
        or card.select_one("a.product-button-detail[href]") or card.select_one("a[href]")
    if a is None:
        return base_url
    return urljoin(BASE, a["href"])


def _in_slider(card):
    node = card
    for _ in range(6):
        node = node.parent
        if node is None or getattr(node, "get", None) is None:
            return False
        classes = node.get("class") or []
        if any(c in SEL_SLIDER for c in classes):
            return True
    return False


def _cards(soup):
    listing = soup.select_one(SEL_LISTING)
    if listing is not None:
        return listing.select(SEL_CARD)
    # sin contenedor de listado: no es una categoria (home, ficha...). Se descartan
    # los carruseles para no colar cross-sell como si fuera el listado.
    return [c for c in soup.select(SEL_CARD) if not _in_slider(c)]


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out = []
    for card in _cards(soup):
        info = {}
        raw = card.get("data-product-information")
        if raw:
            try:
                info = json.loads(raw)
            except Exception:
                info = {}
        nombre = _name(card, info)
        precio = _price_text(card)
        if not precio and isinstance(info.get("price"), (int, float)):
            precio = f"{info['price']:,.2f} €".replace(",", "#").replace(".", ",").replace("#", ".")
        imagen = _image(card)
        url = _url(card, base_url)
        # 'sku' / data-product-information.id son referencias internas de la tienda,
        # NO son EAN/GTIN (el gtin13 solo existe en la ficha y por talla) -> no se emiten.
        if nombre and precio:
            out.append({"nombre": nombre, "precio": precio, "imagen": imagen, "url": url})
    return out


def _page_urls(html, cat_url):
    soup = BeautifulSoup(html, "lxml")
    last = 1
    for a in soup.select("nav.pagination-nav a.page-link[data-page]"):
        try:
            last = max(last, int(a["data-page"]))
        except Exception:
            continue
    urls = [cat_url]
    parts = urlparse(cat_url)
    for n in range(2, min(last, MAX_PAGES) + 1):
        q = [(k, v) for k, v in parse_qsl(parts.query) if k != "p"]
        q.append(("p", str(n)))
        urls.append(urlunparse(parts._replace(query=urlencode(q))))
    return urls


def _get(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as cli:
        return cli.get(url).text


# ── puntos de entrada del contrato KSD ────────────────────────────────────────
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    try:
        html = await page.content()
    except Exception:
        html = _get(cat_url)
    return _page_urls(html, cat_url)


def scrape(url):
    return _parse(_get(url), url)


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/de/fahrrad"
    print(json.dumps(scrape(u), ensure_ascii=False))
