# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: kontrolsat.com
"""Kontrolsat (PrestaShop 1.7, PT).

Listado estatico: httpx basta (Cloudflare no exige JS).
Puntos verificados contra la web el 2026-10-01:
  * El producto del listado es `article.product` y SOLO aparece dentro de
    `#js-product-list` (0 articulos fuera -> no hay carruseles de cross-sell
    que colar, pero el scope se acota igual por seguridad).
  * El `h2.product__title` VIENE TRUNCADO con "..." cuando el nombre es largo;
    el nombre completo esta en su atributo `title` (y en `itemprop="name"`).
  * Precio de venta = `span.price` (y `meta[itemprop=price]`). El precio
    tachado/anterior es un `div.text--xs.line-through` hermano, y el precio de
    tienda fisica es `div.text--xs` con el texto "Loja ...": NINGUNO de los dos
    lleva clase *price*, pero `[class*=price]` si casaria con el contenedor
    `div.product__price` (texto "notifications 107,90 €"), asi que no se usa.
    Verificado: listado 107,90 € == JSON-LD de la ficha (gtin13 5603936022518,
    price 107.9), con 139,90 € tachado al lado.
  * Imagenes reales en `src` (.webp), sin placeholder de lazyload.
  * Paginacion `?page=N` SI funciona (page 1 y page 2 de
    acessorios-de-telemovel-284 no solapan ningun id).
  * En el listado NO hay EAN/GTIN: `meta[itemprop=sku]` es una referencia
    interna (p.ej. "MIDE32ESMART") y el numero final del slug es el id de
    PrestaShop. Por eso NO se emite `ean` ni `asin` (el script anterior metia
    el id interno como `asin` -> matches falsos contra Amazon).
"""
import json
import re
import sys
from urllib.parse import urljoin, urlparse, urlunparse, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.kontrolsat.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-PT,pt;q=0.9,en;q=0.8",
}

_NUM = re.compile(r"\d[\d.\s ]*(?:,\d{1,2})?|\d+(?:\.\d{1,2})?")


def _to_float(text):
    """'1.234,56 €' -> 1234.56 ; '107.9' -> 107.9 ; None si no hay numero."""
    if not text:
        return None
    t = str(text).replace(" ", " ").strip()
    m = re.search(r"\d[\d.,\s]*", t)
    if not m:
        return None
    s = m.group(0).strip().replace(" ", "")
    if "," in s:                      # formato europeo: coma = decimal
        s = s.replace(".", "").replace(",", ".")
    elif s.count(".") > 1:            # 1.234.567 -> miles
        s = s.replace(".", "")
    try:
        return round(float(s), 2)
    except ValueError:
        return None


def _is_scratched(el):
    """True si el nodo (o un ancestro cercano) es el precio tachado/de tienda."""
    node = el
    for _ in range(4):
        if node is None or getattr(node, "get", None) is None:
            break
        cls = " ".join(node.get("class") or [])
        if "line-through" in cls or "old-price" in cls or "regular-price" in cls:
            return True
        node = node.parent
    return False


def _pick_price(item):
    """Precio de venta como texto. Se cruza con meta[itemprop=price] para no
    confundirlo nunca con el tachado ni con el 'Loja xx €'."""
    meta = item.select_one('meta[itemprop="price"]')
    target = _to_float(meta.get("content")) if meta and meta.get("content") else None

    cands = []
    for el in item.select("span.price, span.product-price, .current-price span"):
        if _is_scratched(el):
            continue
        txt = el.get_text(" ", strip=True).replace(" ", " ")
        if not any(c.isdigit() for c in txt):
            continue
        cands.append((txt, _to_float(txt)))

    if target is not None:
        for txt, val in cands:
            if val is not None and abs(val - target) < 0.015:
                return txt
    if cands:
        return cands[0][0]
    if target is not None:
        return ("%.2f €" % target).replace(".", ",")
    return ""


def _pick_name(item):
    for sel in ("h2.product__title", "h3.product__title", ".product__title",
                "h2.product-title", "h3.product-title", "h2", "h3"):
        el = item.select_one(sel)
        if not el:
            continue
        full = (el.get("title") or "").strip()
        txt = el.get_text(" ", strip=True)
        # el texto del listado se corta con "..."; el title lleva el nombre entero
        if full and (len(full) >= len(txt) or txt.rstrip().endswith(("...", "…"))):
            return full
        if txt:
            return txt
    meta = item.select_one('meta[itemprop="name"], [itemprop="name"][content]')
    if meta and meta.get("content"):
        return meta["content"].strip()
    return ""


def _pick_image(item):
    img = item.select_one("img")
    if not img:
        return ""
    for attr in ("data-full-size-image-url", "data-src", "data-original",
                 "data-lazy", "src"):
        val = (img.get(attr) or "").strip()
        if val and not val.startswith("data:") and "placeholder" not in val.lower():
            return urljoin(BASE, val)
    srcset = img.get("srcset") or img.get("data-srcset") or ""
    if srcset:
        first = srcset.split(",")[0].strip().split(" ")[0]
        if first and not first.startswith("data:"):
            return urljoin(BASE, first)
    return ""


def _pick_ean(item):
    """Solo EAN/GTIN de verdad (13 digitos). El sku de Kontrolsat es una
    referencia alfanumerica interna, y el numero del slug es el id_product:
    ninguno se emite."""
    for attr in ("data-ean", "data-ean13", "data-gtin", "data-gtin13", "data-barcode"):
        val = str(item.get(attr) or "").strip()
        if re.fullmatch(r"\d{13}", val):
            return val
    for sel in ('meta[itemprop="gtin13"]', 'meta[itemprop="gtin"]'):
        el = item.select_one(sel)
        if el and re.fullmatch(r"\d{13}", str(el.get("content") or "").strip()):
            return el["content"].strip()
    return ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")

    scope = (soup.select_one("#js-product-list")
             or soup.select_one("#js-product-list-top")
             or soup.select_one(".products")
             or soup)
    items = scope.select("article.product, article.product-miniature, .js-product-miniature")
    if not items:
        items = soup.select("article.product, .js-product-miniature")

    out, vistos = [], set()
    for item in items:
        nombre = _pick_name(item)
        precio = _pick_price(item)
        if not nombre and not precio:
            continue

        a_el = (item.select_one('a[itemprop="url"][href]')
                or item.select_one("a[href]"))
        url = urljoin(BASE, a_el["href"]) if a_el and a_el.get("href") else base_url
        if url in vistos:
            continue
        vistos.add(url)

        prod = {"nombre": nombre, "precio": precio,
                "imagen": _pick_image(item), "url": url}
        ean = _pick_ean(item)
        if ean:
            prod["ean"] = ean
        out.append(prod)
    return out


def _page_url(url, n):
    parts = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"]
    q.append(("page", str(n)))
    return urlunparse(parts._replace(query=urlencode(q)))


def _pages_from_html(html, cat_url, limit=12):
    """URLs de las paginas siguientes. ?page=N funciona (verificado)."""
    soup = BeautifulSoup(html, "lxml")
    nums = set()
    for a in soup.select("nav.pagination a[href], .pagination a[href], a.js-search-link[href]"):
        m = re.search(r"[?&]page=(\d+)", a["href"])
        if m:
            nums.add(int(m.group(1)))
    if not nums:
        return []
    return [_page_url(cat_url, n) for n in sorted(nums) if 1 < n <= limit]


def _get(url, client=None):
    own = client is None
    if own:
        client = httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30)
    try:
        for intento in range(3):
            r = client.get(url)
            if r.status_code == 200:
                return r.text
            if r.status_code in (403, 429, 503):
                import time
                time.sleep(2 + 2 * intento)
                continue
            r.raise_for_status()
        return ""
    finally:
        if own:
            client.close()


# ---------- puntos de entrada del contrato KSD ----------

async def extract_products(page):
    """Fase VERIFY del worker: la pagina ya esta cargada. Nunca cerrar page."""
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    """Fase DISCOVER: paginas siguientes del listado (?page=2, 3, ...)."""
    try:
        html = await page.content()
        if "js-product-list" not in html:
            html = _get(cat_url)
    except Exception:
        html = _get(cat_url)
    return _pages_from_html(html, cat_url)


def scrape(url):
    return _parse(_get(url), url)


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else BASE + "/pt/promocoes"
    print(json.dumps(scrape(url), ensure_ascii=False))
