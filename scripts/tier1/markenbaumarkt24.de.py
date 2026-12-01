# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: markenbaumarkt24.de
"""markenbaumarkt24.de (bricolaje) — Shopware 6 con TEMA PROPIO.

POR QUE SE HABIA DESCARTADO: "Shopware 6 con listado por JS, NO Magento". El
listado NO va por JS: viene en el HTML servido (`.cms-element-product-listing
.product-box`, 24 por pagina). Lo que falla es el selector de PRECIO del
generico Shopware: aqui el precio de venta es un `div.unit-price#unitPrice`
(no el `span.unit-price` estandar) y no hay `.custom-price-value`. Con httpx y
estos selectores salen los 24. Tier 1.

SCOPE: `.cms-element-product-listing` — sin acotar, `div.card` suelto cuela
  consentimiento de cookies, menus de cuenta y acordeones (en esta pagina
  coinciden 24 y 24, pero el scope protege de las portadas con carruseles).

PRECIO: `#unitPrice` / `div.unit-price` = precio de VENTA (texto "5,19 €*", se
  quita el asterisco de la nota legal). El TACHADO es `span.uvp-price`
  (`UVP: 5,49 €`, con sus badges `-5%` / `-0,30 €` de ahorro), que queda fuera
  por construccion. Contrastado con el `price` del JSON
  `data-product-information` (coincide en 6/6) y con la ficha. IVA INCLUIDO:
  la propia tarjeta dice "Preise inkl. MwSt. zzgl. Versandkosten". Moneda EUR.

NOMBRE: `a.product-name` (atributo `title`, completo).
IMAGEN: `img` del `a.product-image-link` (`src` ya absoluto, con ?format=webp).
EAN: NO se publica. El `sku` del JSON (`19200`) es la referencia del fabricante,
  no un GTIN. No se emite `ean` ni `asin`.
PAGINACION: `?p=N` (comprobado: de 24+24 productos entre p=1 y p=2 solo 3
  repetidos — el servidor pagina de verdad; 3.336 articulos en la categoria).
"""
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.markenbaumarkt24.de"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9",
}
MAX_PAGES = 6
SCRAPE_PAGES = 2
_PRECIO_RE = re.compile(r"\d[\d.\s]*(?:,\d{1,2})?\s*€")


def _clean(t):
    return re.sub(r"\s+", " ", (t or "").replace(" ", " ")).strip()


def _cards(soup):
    scope = soup.select(".cms-element-product-listing")
    cards = []
    for sc in scope:
        cards.extend(sc.select("div.product-box"))
    return cards or soup.select(".cms-element-product-listing div.card.product-box")


def _precio(card):
    """Precio de VENTA. Nunca `span.uvp-price` (el tachado/UVP)."""
    el = (card.select_one("#unitPrice") or card.select_one("div.unit-price")
          or card.select_one("span.unit-price"))
    if el is None:
        return ""
    # el div trae un <div> vacio de estilo dentro; el texto directo basta
    txt = _clean(el.get_text(" ", strip=True)).replace("*", " ")
    m = _PRECIO_RE.search(txt)
    if m:
        return _clean(m.group(0))
    val = el.get("data-value")
    if val:
        try:
            v = float(val)
        except ValueError:
            return ""
        if v > 0:
            return f"{v:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".") + " €"
    return ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out, vistos = [], set()
    for card in _cards(soup):
        info = {}
        raw = card.get("data-product-information")
        if raw:
            try:
                info = json.loads(raw)
            except Exception:
                info = {}

        a = card.select_one("a.product-name[href]") or card.select_one("a.product-image-link[href]")
        nombre = ""
        if a is not None:
            nombre = _clean(a.get("title") or a.get_text(" ", strip=True))
        if not nombre:
            nombre = _clean(info.get("name"))
        if not nombre:
            continue

        precio = _precio(card)
        if not precio:
            continue

        imagen = ""
        img = card.select_one("a.product-image-link img") or card.select_one("img")
        if img is not None:
            for attr in ("src", "data-src", "data-original"):
                v = (img.get(attr) or "").strip()
                if v and not v.startswith("data:"):
                    imagen = urljoin(BASE, v)
                    break
            if not imagen:
                ss = img.get("srcset") or ""
                primero = ss.split(",")[0].strip().split(" ")[0] if ss else ""
                if primero and not primero.startswith("data:"):
                    imagen = urljoin(BASE, primero)

        href = (a.get("href") if a is not None else "") or ""
        url = urljoin(base_url or BASE, href) if href else (base_url or BASE)
        if url in vistos:
            continue
        vistos.add(url)
        # sin `ean`/`asin`: el sku de Shopware es la referencia del fabricante
        out.append({"nombre": nombre[:200], "precio": precio,
                    "imagen": imagen, "url": url})
    return out


def _page_url(cat_url, n):
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "p"]
    if n > 1:
        q.append(("p", str(n)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def _listing_urls(html, cat_url):
    nums = {int(x) for x in re.findall(r"[?&]p=(\d{1,4})", html or "")}
    last = min(max(nums) if nums else 1, MAX_PAGES)
    return [_page_url(cat_url, n) for n in range(2, last + 1)]


async def extract_products(page):           # <- lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _listing_urls(html, cat_url or page.url)


def scrape(url):                            # <- para probar y para standalone
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as cli:
        r = cli.get(url)
        r.raise_for_status()
        todos = _parse(r.text, str(r.url))
        vistos = {p["url"] for p in todos}
        for extra in _listing_urls(r.text, str(r.url))[:SCRAPE_PAGES - 1]:
            try:
                r2 = cli.get(extra)
                if r2.status_code != 200:
                    break
                nuevos = [p for p in _parse(r2.text, str(r2.url)) if p["url"] not in vistos]
            except Exception:
                break
            if not nuevos:
                break
            vistos.update(p["url"] for p in nuevos)
            todos.extend(nuevos)
    return todos


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/bauen-renovieren"
    print(json.dumps(scrape(u), ensure_ascii=False))
