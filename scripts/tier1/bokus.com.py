# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: bokus.com
#
# Listado de bokus.com (Next.js + Sitecore) renderizado EN SERVIDOR: httpx basta,
# no hace falta navegador.
#
# Estructura del listado (verificada 2026-10-01):
#   <ul> ... <li><article class="border-primary ..." data-product-id="9789190117194"
#                     data-test-id="product-card-buy|product-card-unavailable">
#              <a class="product-list-image-wrapper" href="/bok/<id>/<slug>">
#                  <img src="https://image.bokus.com/images2/<id>_766">
#              <h3 class="product-list-title">Moder blod</h3>
#              <p class="product-list-author">Av <a>Katarina Wennstam</a></p>
#              <div class="product-list-price">
#                  <span class="price-large">69 kr</span>        <- PRECIO DE VENTA
#                  <span class="price-original">99 kr</span>     <- tachado (PVPR)
#
# PRECIO: se emite SOLO .price-large (precio de venta real del formato que muestra
# el listado). .price-original es el tachado y NO se emite. Verificado contra la
# ficha /bok/9789181050851/inte-den-du-tror (69 kr de oferta, 99 kr tachado) y
# contra la API pública /api/products/live?skus=... ("price":69,"originalPrice":99).
#
# FORMATOS: cada artículo del listado es UN formato concreto (pocket / inbunden /
# e-bok / ljudbok), con su propio ISBN y su propio precio. El precio emitido es el
# de ESE ISBN, no el del título en general (el mismo libro vale 69 kr en pocket y
# 269 kr en inbunden, y son URLs y EAN distintos).
#
# EAN: data-product-id es el ISBN-13 en libros y el EAN-13 del fabricante en no
# libros (puzles, juegos...). Se valida dígito de control y se descartan los
# prefijos de circulación restringida (2x, 02, 04) y las claves internas de Bokus
# tipo "B000436653" (libros firmados), que además parecen un ASIN de Amazon y
# provocarían matches falsos. No se emite `asin` nunca: Bokus no publica ninguno.
#
# SCOPE: solo article[data-product-id] con h3.product-list-title dentro del <ul>
# del listado. Los carruseles de recomendación de la misma página son
# article.product-card-portrait con .price-medium y NO llevan data-product-id.
#
# PAGINACIÓN: ?page=N funciona en servidor (página 2 devuelve 30 productos
# distintos). El botón button[data-test-id="listing-next-page"] indica que hay
# más páginas; pedir una página inexistente devuelve 0 productos sin error.
import json
import re
import sys
import time
from urllib.parse import urljoin, urlparse, urlunparse, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.bokus.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "sv-SE,sv;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
MAX_PAGES = 5


def _valid_ean13(code):
    """EAN-13/ISBN-13 real: 13 dígitos, dígito de control correcto y prefijo GS1
    de circulación global (fuera 2x / 02 / 04, que son códigos internos)."""
    code = str(code or "").strip()
    if len(code) != 13 or not code.isdigit():
        return False
    if code[0] == "2" or code[:2] in ("02", "04"):
        return False
    total = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(code[:12]))
    return (10 - total % 10) % 10 == int(code[12])


def _best_srcset(value):
    best, best_w = "", -1
    for part in str(value or "").split(","):
        bits = part.strip().split()
        if not bits:
            continue
        url = bits[0]
        w = -1
        if len(bits) > 1:
            m = re.match(r"(\d+)(w|x)$", bits[1])
            if m:
                w = int(m.group(1))
        if w > best_w:
            best, best_w = url, w
    return best


def _image(item):
    img = item.select_one("img")
    if not img:
        return ""
    src = (img.get("src") or "").strip()
    if not src or "placeholder" in src.lower() or src.startswith("data:"):
        src = (img.get("data-src") or img.get("data-original") or "").strip()
    if not src or src.startswith("data:"):
        src = _best_srcset(img.get("srcset") or img.get("data-srcset"))
    src = src.strip()
    if src.startswith("//"):
        src = "https:" + src
    elif src and not src.startswith("http"):
        src = urljoin(BASE, src)
    return src


def _items(soup):
    """article[data-product-id] del listado, acotado al <ul> del listado."""
    cands = [a for a in soup.select("article[data-product-id]")
             if a.select_one("h3.product-list-title")]
    if not cands:
        return []
    groups = {}
    for a in cands:
        ul = a.find_parent("ul")
        groups.setdefault(id(ul) if ul is not None else 0, []).append(a)
    best = max(groups.values(), key=len)
    return best if len(best) > 1 else cands


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out = []
    for item in _items(soup):
        n_el = item.select_one("h3.product-list-title")
        # precio de venta: NUNCA .price-original (tachado), ni el bloque entero
        p_el = (item.select_one(".product-list-price .price-large")
                or item.select_one(".price-large"))
        a_el = (item.select_one("a.product-list-image-wrapper[href]")
                or item.select_one("a[href*='/bok/']")
                or item.select_one("a[href*='/produkt/']")
                or item.select_one("a[href]"))
        n = n_el.get_text(" ", strip=True) if n_el else ""
        p = (p_el.get_text(" ", strip=True).replace("\xa0", " ") if p_el else "")
        p = re.sub(r"\s+", " ", p).strip()
        i = _image(item)
        u = urljoin(base_url or BASE, a_el["href"]) if a_el and a_el.get("href") else (base_url or BASE)
        pid = (item.get("data-product-id") or "").strip()
        prod = {"nombre": n, "precio": p, "imagen": i, "url": u}
        if _valid_ean13(pid):
            prod["ean"] = pid
        if n and p:
            out.append(prod)
    return out


def _page_url(url, n):
    parts = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "page"]
    if n > 1:
        q.append(("page", str(n)))
    return urlunparse(parts._replace(query=urlencode(q)))


def _next_pages(html, cat_url, max_pages=MAX_PAGES):
    soup = BeautifulSoup(html, "lxml")
    if not soup.select_one("[data-test-id='listing-next-page']"):
        return []
    try:
        cur = int(dict(parse_qsl(urlparse(cat_url).query)).get("page", "1"))
    except ValueError:
        cur = 1
    return [_page_url(cat_url, n) for n in range(cur + 1, max_pages + 1)]


async def extract_products(page):          # <- lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _next_pages(html, cat_url or page.url)


def scrape(url, paginate=False):           # <- para probar y para standalone
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as client:
        r = client.get(url)
        r.raise_for_status()
        out = _parse(r.text, str(r.url))
        if paginate:
            seen = {p["url"] for p in out}
            for nxt in _next_pages(r.text, url):
                time.sleep(1.0)            # ~1 petición/segundo
                r2 = client.get(nxt)
                if r2.status_code != 200:
                    break
                extra = [p for p in _parse(r2.text, str(r2.url)) if p["url"] not in seen]
                if not extra:
                    break
                seen.update(p["url"] for p in extra)
                out.extend(extra)
        return out


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else BASE + "/kategori/deckare"
    print(json.dumps(scrape(url), ensure_ascii=False))
