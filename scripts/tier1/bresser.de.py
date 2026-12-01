# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: bresser.de
# sel_container: .cms-element-product-listing div.card.product-box
# notas: Shopware 6. El precio de venta es el texto propio de .product-price;
#        .list-price-price es el PVP tachado (NO usarlo). Paginacion por ?p=N.
#        El listado NO publica EAN/GTIN (data-sku es la referencia Bresser, no
#        un GTIN) -> no se emiten ean ni asin.
import json
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9",
}
BASE = "https://www.bresser.de"
MAX_PAGES = 15

_PRICE_RE = re.compile(r"\d{1,3}(?:[.\s]\d{3})*,\d{2}\s*€|\d+,\d{2}\s*€")
_GTIN_RE = re.compile(r"\b\d{13}\b")


def _clean_price(price_el):
    """Precio de venta real: texto propio de .product-price sin el PVP tachado."""
    if price_el is None:
        return ""
    import copy
    node = copy.copy(price_el)
    for junk in node.select(".list-price, .list-price-price, .list-price-percentage, "
                            ".product-detail-list-price-wrapper, .product-price-unit, "
                            ".product-cheapest-price, .list-price-badge"):
        junk.decompose()
    txt = " ".join(node.get_text(" ", strip=True).split())
    m = _PRICE_RE.search(txt)
    if m:
        return re.sub(r"\s+", " ", m.group(0)).strip()
    return txt.replace("*", "").strip()


def _best_image(img):
    if img is None:
        return ""
    src = (img.get("src") or img.get("data-src") or img.get("data-original") or "").strip()
    if not src or "placeholder" in src.lower() or src.startswith("data:"):
        srcset = img.get("srcset") or img.get("data-srcset") or ""
        best, best_w = "", -1
        for part in srcset.split(","):
            bits = part.strip().split()
            if not bits:
                continue
            w = 0
            if len(bits) > 1 and bits[1].endswith("w"):
                try:
                    w = int(bits[1][:-1])
                except ValueError:
                    w = 0
            if w > best_w:
                best, best_w = bits[0], w
        src = best
    if src.startswith("//"):
        src = "https:" + src
    elif src and not src.startswith("http"):
        src = urljoin(BASE, src)
    return src


def _scope(soup):
    """Acota al listado de la categoria; si no hay listado (p.ej. la home),
    cae a los carruseles/resto de la pagina."""
    listing = soup.select(".cms-element-product-listing")
    if listing:
        return listing
    sliders = soup.select(".cms-element-product-slider")
    return sliders or [soup]


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out, seen = [], set()
    for root in _scope(soup):
        for item in root.select("div.card"):
            a_el = item.select_one("a.product-name") or item.select_one("a.product-image-link")
            if a_el is None:
                continue  # card de cookies / menu de cuenta, no es producto

            nombre = ""
            raw = item.get("data-product-information")
            if raw:
                try:
                    nombre = (json.loads(raw).get("name") or "").strip()
                except (ValueError, AttributeError):
                    nombre = ""
            if not nombre:
                n_el = item.select_one("a.product-name") or item.select_one(".product-name")
                nombre = n_el.get_text(" ", strip=True) if n_el else ""
                if not nombre:
                    nombre = (a_el.get("title") or "").strip()
            nombre = " ".join(nombre.split())

            precio = _clean_price(item.select_one(".product-price"))
            if not precio:
                precio = _clean_price(item.select_one(".product-price-wrapper"))

            imagen = _best_image(item.select_one("img"))

            href = a_el.get("href") or ""
            url = urljoin(base_url or BASE, href) if href else (base_url or BASE)

            # EAN: solo si la tarjeta publica un GTIN de 13 digitos de verdad.
            # Bresser no lo hace en el listado (data-sku = referencia interna),
            # asi que en la practica no se emite nada. Nunca se inventa un asin.
            ean = ""
            for attr in ("data-gtin", "data-gtin13", "data-ean", "data-ean13"):
                val = str(item.get(attr) or "")
                node = item.find(attrs={attr: True})
                if not val and node is not None:
                    val = str(node.get(attr) or "")
                m = _GTIN_RE.search(val)
                if m:
                    ean = m.group(0)
                    break

            if not (nombre and precio):
                continue
            if url in seen:
                continue
            seen.add(url)
            prod = {"nombre": nombre, "precio": precio, "imagen": imagen, "url": url}
            if ean:
                prod["ean"] = ean
            out.append(prod)
    return out


def _page_urls(html, cat_url):
    """URLs de todas las paginas del listado (Shopware: ?p=N)."""
    soup = BeautifulSoup(html, "lxml")
    maxp = 1
    for inp in soup.select("nav.pagination-nav input[name='p'], .pagination input[name='p']"):
        el_id = inp.get("id") or ""
        if not re.fullmatch(r"p\d+", el_id):
            continue  # p-first / p-prev / p-next / p-last
        try:
            maxp = max(maxp, int(inp.get("value") or 1))
        except ValueError:
            pass
    maxp = min(maxp, MAX_PAGES)
    parts = urlparse(cat_url)
    urls = []
    for n in range(1, maxp + 1):
        q = [(k, v) for k, v in parse_qsl(parts.query) if k != "p"]
        q.append(("p", str(n)))
        urls.append(urlunparse(parts._replace(query=urlencode(q))))
    return urls


# ── puntos de entrada del contrato KSD ──────────────────────────────────────

async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    try:
        html = await page.content()
    except Exception:
        html = httpx.get(cat_url, headers=HEADERS, follow_redirects=True, timeout=25).text
    return _page_urls(html, cat_url or page.url)


def scrape(url):
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=25)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


def scrape_all(url, max_pages=MAX_PAGES):
    """Listado completo recorriendo ?p=N (dedup por URL de producto)."""
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=25)
    r.raise_for_status()
    out = _parse(r.text, str(r.url))
    seen = {p["url"] for p in out}
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=25) as c:
        for u in _page_urls(r.text, str(r.url))[1:max_pages]:
            for p in _parse(c.get(u).text, u):
                if p["url"] not in seen:
                    seen.add(p["url"])
                    out.append(p)
    return out


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(json.dumps([]))
        sys.exit()
    print(json.dumps(scrape(sys.argv[1]), ensure_ascii=False))
