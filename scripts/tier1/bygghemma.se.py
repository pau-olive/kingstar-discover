# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: bygghemma.se
"""Bygghemma.se (bricolaje/construccion SE).

El HTML del listado es estatico (Next.js SSR) y cada tarjeta de producto es un
<a data-testid="product-card"> que lleva los datos ya estructurados en atributos
data-* de Constructor.io:

    data-cnstrc-item-id    -> id interno de la tienda (P-1776856)  [NO es EAN/ASIN]
    data-cnstrc-item-name  -> nombre COMPLETO, sin truncar
    data-cnstrc-item-price -> precio de VENTA numerico (el de pagar)

Se usan esos atributos en vez del texto visible porque el texto mete, pegados y
sin clase propia, el precio tachado ("Rek." / line-through) y el prefijo "fr."
(fran = desde, productos con variantes). El precio de venta solo se distingue
por POSICION entre spans de utilidad Tailwind -> fragil. Verificado contra las
fichas: 155 / 27 / 525 kr en JSON-LD = data-cnstrc-item-price del listado.

Scope: solo #product-grid y data-variant="productList". Las paginas "hub"
(p.ej. /golv-och-vagg/golv/) no tienen grid y solo llevan carruseles de
cross-sell con data-variant="productSlider": esas NO son de la categoria.

No se emite ean ni asin: la web no publica gtin en ningun sitio (ni listado ni
ficha), solo el sku interno, que generaria matches falsos contra Amazon.
"""
import json
import re
import sys

import httpx
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

BASE = "https://www.bygghemma.se"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "sv-SE,sv;q=0.9,en;q=0.8",
}

CARD_SEL = 'a[data-cnstrc-item-name], a[data-testid="product-card"]'
# "1 350 kr", "289 kr/m2", "49 kr/st"
_PRICE_RE = re.compile(r"(\d[\d\s  ]*(?:[.,]\d{1,2})?)\s*(kr(?:\s*/\s*[^\s,;)]{1,6})?)",
                       re.IGNORECASE)


def _num(txt):
    """'1 350' -> '1350' ; '289,50' -> '289.50'"""
    t = re.sub(r"[\s  ]", "", txt or "").replace(",", ".")
    try:
        return f"{float(t):g}"
    except ValueError:
        return ""


def _price_with_unit(card, attr_price):
    """Precio de venta + su unidad real (kr, kr/m2, kr/st).

    attr_price es el numero autoritativo. Se busca ese mismo numero en el texto
    de la tarjeta para recuperar como lo escribe la web y con que unidad, sin
    depender del orden de los spans.
    """
    want = _num(attr_price)
    text = card.get_text(" ", strip=True)
    if want:
        for raw, unit in _PRICE_RE.findall(text):
            if _num(raw) == want:
                unit = re.sub(r"\s*/\s*", "/", unit.strip())
                return f"{raw.strip()} {unit}"
        return f"{attr_price} kr"
    # Sin atributo: el precio de venta es el span de precio que NO va tachado.
    cands = []
    for sp in card.select("span"):
        cls = sp.get("class") or []
        if "line-through" not in cls and sp.find_parent(class_="line-through") is None:
            m = _PRICE_RE.fullmatch(sp.get_text(" ", strip=True))
            if m:
                unit = re.sub(r"\s*/\s*", "/", m.group(2).strip())
                cands.append(m.group(1).strip() + " " + unit)
    return cands[-1] if cands else ""


def _image(card):
    """Imagen del producto: la del contenedor aspect-square (las de
    .variant-swatches son muestras de color, no el producto)."""
    holder = card.select_one('div[class*="aspect-square"]') or card
    img = holder.select_one("img[srcset], img[src]")
    if img is None:
        for cand in card.select("img[src]"):
            if cand.find_parent(class_="variant-swatches") is None:
                img = cand
                break
    if img is None:
        return ""
    best = ""
    srcset = img.get("srcset") or ""
    if srcset:
        # elegir ~640w en vez del 3840w que trae src (misma imagen, 1/6 de peso)
        cands = []
        for part in srcset.split(","):
            bits = part.strip().rsplit(" ", 1)
            if len(bits) == 2 and bits[1].endswith("w"):
                try:
                    cands.append((int(bits[1][:-1]), bits[0].strip()))
                except ValueError:
                    pass
        if cands:
            cands.sort()
            best = next((u for w, u in cands if w >= 640), cands[-1][1])
    best = best or img.get("src") or img.get("data-src") or ""
    if best.startswith("//"):
        best = "https:" + best
    return urljoin(BASE, best) if best else ""


def _cards(soup):
    """Solo el grid del listado; nunca los carruseles de cross-sell."""
    scope = soup.select_one("#product-grid") or soup.select_one("#products-area")
    if scope is None:
        return []
    out = []
    for c in scope.select(CARD_SEL):
        if (c.get("data-variant") or "productList") == "productList":
            out.append(c)
    return out


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out = []
    seen = set()
    for card in _cards(soup):
        nombre = (card.get("data-cnstrc-item-name") or "").strip()
        if not nombre:
            n_el = card.select_one("p.flex-wrap") or card.select_one("h2, h3")
            nombre = n_el.get_text(" ", strip=True) if n_el else ""
        nombre = re.sub(r"\s+", " ", nombre)
        precio = _price_with_unit(card, (card.get("data-cnstrc-item-price") or "").strip())
        url = urljoin(base_url or BASE, card.get("href") or "") or base_url
        if url in seen:
            continue
        seen.add(url)
        if nombre and precio:
            out.append({"nombre": nombre, "precio": precio,
                        "imagen": _image(card), "url": url})
    return out


def _page_url(url, n):
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query) if k != "page"]
    q.append(("page", str(n)))
    return urlunparse(p._replace(query=urlencode(q)))


async def extract_products(page):          # <- lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    """?page=N funciona de verdad (verificado: page 2 trae productos distintos)."""
    try:
        html = await page.content()
    except Exception:
        html = ""
    pages = set()
    for m in re.finditer(r'[?&]page=(\d{1,3})\b', html):
        n = int(m.group(1))
        if 1 < n <= 50:
            pages.add(n)
    nums = sorted(pages)[:10] or [2, 3]
    return [_page_url(cat_url, n) for n in nums]


def scrape(url):                           # <- para probar y para standalone
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=25)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(u), ensure_ascii=False))
