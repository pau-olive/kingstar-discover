# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: bergfreunde.de
# sel_container: ul#product-list li.product-item
#
# Notas de auditoria (2026-10-01):
#  - El listado es HTML estatico (httpx, 200). Sin JSON-LD de ItemList: se parsea CSS.
#  - PRECIO: en cada ficha del listado hay hasta dos precios:
#      span.uvp[data-codecept="strokePrice"]   -> PVPR tachado  (NUNCA se emite)
#      span.price[data-codecept="currentPrice"] -> precio de venta real
#    Mucho material de montana tiene variantes de talla/color, y entonces el precio
#    de venta viene como "ab 195,97 EUR" (desde). Verificado contra la ficha
#    /patagonia-isthmus-parka-parka/ (JSON-LD ProductGroup, 36 variantes): el
#    minimo real comprable es 195,97 EUR y 279,95 EUR es el tachado.
#    => emitimos el MINIMO REAL DE VENTA, sin el prefijo "ab" y sin el tachado.
#    Si alguna vez apareciese un rango "89,95 EUR - 129,95 EUR" se toma el primero
#    (el mas bajo), coherente con el resto del lote.
#  - EAN/ASIN: el listado solo trae el id interno de tienda (data-artnum / data-id).
#    Los GTIN reales solo existen por variante en la ficha, asi que NO se emite nada.
#  - IMAGEN: img.product-image trae src real (no hay lazyload/placeholder).
#  - PAGINACION: por path, /categoria/2/ ... Verificado: pagina 1 vs 2, 0 solapes.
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
BASE = "https://www.bergfreunde.de"
MAX_PAGES = 20

_PRICE_RE = re.compile(r"\d{1,3}(?:\.\d{3})*,\d{2}\s*(?:€|EUR)")


def _clean(text):
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()


def _sale_price(item):
    """Precio de venta real (minimo si hay variantes). Nunca el tachado."""
    el = (item.select_one('div.product-price span.price[data-codecept="currentPrice"]')
          or item.select_one('span.price[data-codecept="currentPrice"]')
          or item.select_one("div.product-price span.price")
          or item.select_one("div.product-price span:not(.uvp)"))
    if el is None:
        return ""
    # defensa: si por lo que sea cae el contenedor entero, quitamos el tachado
    if "product-price" in (el.get("class") or []):
        el = BeautifulSoup(el.decode(), "lxml")
        for bad in el.select('span.uvp, [data-codecept="strokePrice"]'):
            bad.decompose()
    txt = _clean(el.get_text(" ", strip=True))
    nums = _PRICE_RE.findall(txt)
    if nums:
        return _clean(nums[0])          # "ab 195,97 €" -> "195,97 €"; rango -> el minimo
    return txt[:30]


def _name(item):
    b_el = item.select_one("div.manufacturer-title")
    brand = _clean(b_el.get_text(" ", strip=True)) if b_el is not None else ""
    t_el = item.select_one("div.product-title")
    parts = []
    if t_el is not None:
        spans = t_el.select("span")
        if spans:
            parts = [_clean(s.get_text(" ", strip=True)) for s in spans]
        else:
            parts = [_clean(t_el.get_text(" ", strip=True))]
    chunks = ([brand] if brand else []) + [p for p in parts if p]
    return " - ".join(chunks)[:200]


def _image(item):
    img = item.select_one("img.product-image") or item.select_one("img[src], img[data-src]")
    if img is None:
        return ""
    src = img.get("src") or img.get("data-src") or img.get("data-original") or ""
    srcset = img.get("srcset") or img.get("data-srcset") or ""
    if srcset:
        best, best_w = src, -1
        for cand in srcset.split(","):
            bits = cand.strip().split()
            if not bits:
                continue
            try:
                w = int(bits[1].rstrip("w")) if len(bits) > 1 else 0
            except ValueError:
                w = 0
            if w > best_w:
                best, best_w = bits[0], w
        if best_w > 0:
            src = best
    if src.startswith("//"):
        src = "https:" + src
    return urljoin(BASE, src) if src else ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    scope = soup.select_one("ul#product-list") or soup
    out = []
    seen = set()
    for item in scope.select("li.product-item"):
        nombre = _name(item)
        precio = _sale_price(item)
        a_el = item.select_one("a.product-link[href]") or item.select_one("a[href]")
        url = urljoin(base_url or BASE, a_el["href"]) if a_el else (base_url or BASE)
        if not (nombre and precio):
            continue
        if url in seen:
            continue
        seen.add(url)
        out.append({"nombre": nombre, "precio": precio, "imagen": _image(item), "url": url})
    return out


def _listing_urls(html, cat_url):
    """URLs de las paginas siguientes: bergfreunde pagina por path /N/."""
    soup = BeautifulSoup(html, "lxml")
    nxt = soup.select_one('link[rel="next"]')
    if nxt is None or not nxt.get("href"):
        return []
    next_url = urljoin(cat_url or BASE, nxt["href"])
    m = re.match(r"^(.*/)(\d+)/$", next_url)
    if not m:
        return [next_url]
    prefix, start = m.group(1), int(m.group(2))
    last = start
    for a in soup.select('a[href]'):
        mm = re.match(re.escape(prefix) + r"(\d+)/$", urljoin(cat_url or BASE, a["href"]))
        if mm:
            last = max(last, int(mm.group(1)))
    last = min(last, start + MAX_PAGES - 1)
    return [f"{prefix}{n}/" for n in range(start, last + 1)]


# ── puntos de entrada del contrato KSD ───────────────────────────────────
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _listing_urls(html, cat_url or page.url)


def scrape(url):
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=30)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(u), ensure_ascii=False))
