# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: rosalar.pt
"""Rosalar.pt (electrodomesticos PT) - HTML estatico, listado en div.item-wrapper.

Notas de la web (verificadas 2026-10-01):
  - No hay JSON-LD ItemList ni API/XHR interna de producto: solo HTML server-side.
  - Precio de venta  -> div.item-price            (p.ej. "479,98  EUR")
  - Precio tachado   -> div.item-price-pvpr       (PVPr, mas alto; NO usar)
  - Hay un precio de financiacion (span.product-detail-financing-price,
    159,99 EUR = cuota) que solo existe en la ficha; no se toca.
  - Imagen con lazyload: img.item-img tiene src="" y la buena en data-src.
  - EAN real en div.item-ean (GTIN-13). Se valida el digito de control.
  - El id interno (onclick $.get('/cart/add/32868')) NO se emite como asin/ean.
  - Paginacion por segmento de ruta: /produtos/<cat>/page/N (comprobado: la
    pagina 2 y 3 devuelven productos distintos, el servidor la respeta).
"""
import json
import re
import sys
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

BASE = "https://rosalar.pt"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "pt-PT,pt;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

# Scope del listado: evita carruseles de cross-sell / vistos recientemente.
LIST_SCOPES = ("div.prod-list-wrapper", "div.prod-list-block", "main")


def _valid_gtin13(code):
    """True solo si son 13 digitos con digito de control correcto."""
    if not code or not re.fullmatch(r"\d{13}", code):
        return False
    s = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(code[:12]))
    return (10 - s % 10) % 10 == int(code[12])


def _clean(txt):
    return re.sub(r"\s+", " ", txt or "").strip()


def _price(item):
    """Precio de venta. div.item-price es token exacto, asi que item-price-pvpr
    (el tachado) y item-prices (el contenedor) no casan."""
    el = item.select_one("div.item-price")
    if el is None:
        return ""
    txt = _clean(el.get_text(" ", strip=True))
    # "479,98  EUR" -> normaliza espacios dobles antes del simbolo
    return txt.replace(" ", " ")


def _image(item):
    img = item.select_one("img.item-img") or item.select_one(".item-img-block img")
    if img is None:
        return ""
    src = ""
    for attr in ("data-src", "data-original", "data-lazy", "src"):
        v = (img.get(attr) or "").strip()
        if v and "placeholder" not in v.lower() and not v.startswith("data:"):
            src = v
            break
    if not src:
        srcset = (img.get("data-srcset") or img.get("srcset") or "").strip()
        if srcset:
            src = srcset.split(",")[0].strip().split(" ")[0]
    if not src:
        return ""
    if src.startswith("//"):
        return "https:" + src
    return urljoin(BASE, src)


def _ean(item):
    el = item.select_one("div.item-ean")
    if el is None:
        return ""
    digits = re.sub(r"\D", "", el.get_text(" ", strip=True))
    return digits if _valid_gtin13(digits) else ""


def _scope(soup):
    for sel in LIST_SCOPES:
        node = soup.select_one(sel)
        if node and node.select_one("div.item-wrapper"):
            return node
    return soup


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    scope = _scope(soup)
    out = []
    seen = set()
    for item in scope.select("div.item-wrapper"):
        n_el = item.select_one("h1.item-title") or item.select_one(".item-title")
        a_el = item.select_one("a.item-link[href]") or item.select_one("a[href^='/product/']")

        nombre = _clean(n_el.get_text(" ", strip=True)) if n_el else ""
        precio = _price(item)
        if not nombre or not precio:
            continue

        url = urljoin(base_url or BASE, a_el["href"]) if a_el else (base_url or BASE)
        if url in seen:
            continue
        seen.add(url)

        prod = {
            "nombre": nombre,
            "precio": precio,
            "imagen": _image(item),
            "url": url,
        }
        ean = _ean(item)
        if ean:
            prod["ean"] = ean
        out.append(prod)
    return out


def _page_urls(html, cat_url):
    """URLs de las paginas siguientes a partir de ul.pagination (/.../page/N)."""
    soup = BeautifulSoup(html, "lxml")
    nums = set()
    for a in soup.select("ul.pagination a[href]"):
        m = re.search(r"/page/(\d+)", a["href"])
        if m:
            nums.add(int(m.group(1)))
    if not nums:
        return []
    last = max(nums)
    stem = re.sub(r"/page/\d+/?$", "", cat_url.rstrip("/")) or BASE
    return [f"{stem}/page/{n}" for n in range(1, last + 1)]


# --- puntos de entrada del contrato KSD -------------------------------------

async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    urls = _page_urls(html, cat_url)
    return urls or [cat_url]


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as cli:
        r = cli.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/produtos/maquinas-de-lavar-roupa"
    print(json.dumps(scrape(u), ensure_ascii=False))
