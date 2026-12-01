# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: 0815.eu
"""Scraper de listados de 0815.eu (Shopware 6, HTML plano).

Notas de la auditoria (2026-10-01):
- El scope se acota a `.cms-element-product-listing`: en las fichas de producto y
  en la home hay 11-55 `div.card.product-box` de carruseles cross-sell/recomendados
  que NO son de la categoria.
- El precio de venta real esta en `meta[itemprop="price"]` (coincide al centimo con
  el precio grande de la ficha). El precio tachado es `.custom-price-style-instead`
  ("statt UVP ...") y NO debe emitirse.
- El texto visible se parte en `.custom-price-value` ("887,") + `.custom-price-decimals`
  ("85"): hay que juntar los dos o se pierden los centimos.
- La imagen va por lazyload: `src` es un PNG base64 de 1px y el primer `<img>` de la
  tarjeta es el badge de campana (GZG2024-badge.webp). La buena es
  `img.product-image[data-src]` (o `data-srcset`/`srcset`/`src` si falta).
- `product-id-value` (un numero de 9 cifras) es el numero de articulo interno de la tienda, NO un
  EAN: no se emite ni como `ean` ni como `asin`. El EAN solo existe en la ficha.
- Paginacion real por `?p=N`, 24 productos por pagina (verificado: pagina 2 no solapa).
"""
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.0815.eu"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "de-DE,de;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
LISTING_SCOPE = "div.cms-element-product-listing"
ITEM_SEL = "div.card.product-box"
CAROUSEL_CLASSES = re.compile(
    r"cms-element-product-slider|product-slider-item|product-slider-container|"
    r"cross-selling|recommendy-listing")
MAX_PAGES = 20


def _fmt_price(raw):
    """'887.85' -> '887,85 EUR' con separador de miles aleman, como lo muestra la web."""
    try:
        v = float(str(raw).replace(",", "."))
    except (TypeError, ValueError):
        return ""
    s = f"{v:,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")
    return f"{s} €"


def _num(txt):
    """Numero de un texto aleman ('1.849,00') -> float, o None."""
    m = re.search(r"\d[\d.\s]*(?:,\d{1,2})?", txt or "")
    if not m:
        return None
    try:
        return float(m.group(0).replace(".", "").replace(" ", "").replace(",", "."))
    except ValueError:
        return None


def _price(item):
    """Precio de VENTA. Prioriza meta[itemprop=price]; el texto visible solo se usa
    si coincide con el meta (o si el meta no esta)."""
    meta = item.select_one('meta[itemprop="price"]')
    meta_val = None
    if meta and meta.get("content"):
        try:
            meta_val = float(meta["content"])
        except ValueError:
            meta_val = None

    # Texto visible: solo dentro de .custom-price-style (el tachado vive en
    # .custom-price-style-instead, que queda fuera a proposito).
    shown = ""
    style = item.select_one(".custom-price-style")
    if style:
        v = style.select_one(".custom-price-value")
        d = style.select_one(".custom-price-decimals")
        if v:
            txt = v.get_text(strip=True)
            if d:
                txt += d.get_text(strip=True)
            if re.search(r"\d", txt):
                shown = f"{txt} €"

    if meta_val is not None:
        if shown and _num(shown) is not None and abs(_num(shown) - meta_val) < 0.011:
            return shown
        return _fmt_price(meta_val)
    return shown


def _image(item):
    img = item.select_one("img.product-image") or item.select_one(
        ".product-image-wrapper img")
    if not img:
        return ""
    for attr in ("data-src", "data-original"):
        v = (img.get(attr) or "").strip()
        if v and not v.startswith("data:"):
            return urljoin(BASE, v)
    for attr in ("data-srcset", "srcset"):
        v = (img.get(attr) or "").strip()
        if v:
            best, best_w = "", -1
            for part in v.split(","):
                bits = part.strip().split()
                if not bits:
                    continue
                w = int(re.sub(r"\D", "", bits[-1]) or 0) if len(bits) > 1 else 0
                if w > best_w:
                    best, best_w = bits[0], w
            if best and not best.startswith("data:"):
                return urljoin(BASE, best)
    v = (img.get("src") or "").strip()
    if v and not v.startswith("data:"):
        return urljoin(BASE, v)
    return ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    scopes = soup.select(LISTING_SCOPE)
    items = []
    for sc in scopes:
        items.extend(sc.select(ITEM_SEL))
    if not items and not scopes:
        # Fallback defensivo si cambia la clase del contenedor del listado, pero
        # dejando fuera los carruseles (cross-sell, "visto recientemente", home).
        items = [it for it in soup.select(ITEM_SEL)
                 if not it.find_parent(class_=CAROUSEL_CLASSES)]

    out, vistos = [], set()
    for item in items:
        nombre = ""
        info = item.get("data-product-information")
        if info:
            try:
                nombre = (json.loads(info).get("name") or "").strip()
            except (ValueError, AttributeError):
                nombre = ""
        a_el = item.select_one("a.product-name[href]") or item.select_one("a[href]")
        if not nombre and a_el:
            nombre = a_el.get_text(" ", strip=True)
        nombre = re.sub(r"\s+", " ", nombre).strip()

        precio = _price(item)
        imagen = _image(item)
        url = urljoin(BASE, a_el["href"]) if a_el else base_url

        if not (nombre and precio):
            continue
        if url in vistos:
            continue
        vistos.add(url)
        out.append({"nombre": nombre, "precio": precio, "imagen": imagen, "url": url})
    return out


def _page_urls(html, cat_url):
    """URLs de las paginas 2..N a partir de los enlaces ?p=N del paginador."""
    soup = BeautifulSoup(html, "lxml")
    nums = set()
    for a in soup.select('.pagination a[href], .pagination input[name="p"]'):
        href = a.get("href") or ""
        m = re.search(r"[?&]p=(\d+)", href)
        if m:
            nums.add(int(m.group(1)))
    for inp in soup.select('.pagination input[name="p"][value]'):
        if inp["value"].isdigit():
            nums.add(int(inp["value"]))
    if not nums:
        return []
    last = min(max(nums), MAX_PAGES)
    parts = urlsplit(cat_url)
    out = []
    for n in range(2, last + 1):
        q = [(k, v) for k, v in parse_qsl(parts.query) if k != "p"] + [("p", str(n))]
        out.append(urlunsplit((parts.scheme, parts.netloc, parts.path,
                               urlencode(q), "")))
    return out


# ---- puntos de entrada del contrato KSD -------------------------------------
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return [cat_url] + _page_urls(html, cat_url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(u), ensure_ascii=False))
