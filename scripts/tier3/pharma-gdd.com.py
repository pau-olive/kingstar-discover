# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: pharma-gdd.com
"""pharma-gdd.com (farmacia, FR) — Sylius + Hotwire/Stimulus, maquetado con
clases utilitarias de Tailwind (no hay clases semanticas tipo `.product-card`).

POR QUE SE HABIA DESCARTADO: "listado por JS". No lo es: el listado llega
servido, pero NO hay selector estable que agarrar (las clases son
`text-(--color-secondary) text-lg font-semibold ...`). La via buena es el JSON
que la propia web embebe para GTM:

    <script type="application/json" data-gtm-view-item-list-items>
      [{"item_id":"3551100751189","item_name":"...","index":0,
        "item_brand":"Picot","item_category":"...","price":2.44,...}, ...]

`item_id` es el EAN-13 y `price` es el precio de VENTA (verificado en un
rebajado: Picot Pepti Junior -> JSON 2.44, tarjeta 2,44 € con 3,49 € tachado).
El `index` empareja 1:1 con el atributo `data-gtm-select-item-index-value` de
cada tarjeta del DOM, de donde se saca la URL y la imagen. Tier 3 (JSON
embebido de la propia web, sin navegador).

SCOPE: el contenedor `div[data-gtm-view-item-list-name-value]` que SI tiene
  tarjetas dentro. En /fr/genouillere-c237-html hay dos contenedores con ese
  atributo: uno es un banner de un solo producto ("Prix bas Ligastrap Genu...")
  sin tarjetas, y el otro el listado (32). Los carruseles `swiper` de arriba
  quedan fuera porque no estan en ese contenedor.

PRECIO: gana el texto visible del `span` que NO lleva `line-through`
  (el `line-through` es el tachado); si no se encuentra, el `price` del JSON
  formateado. Precios TTC (farmacia francesa B2C). Moneda EUR.
EAN: `item_id`, validado con el digito de control GS1 y descartando prefijos de
  circulacion restringida. `asin` NUNCA se emite.
PAGINACION: `?page=N` (los enlaces de la propia paginacion: /fr/promotions
  anuncia hasta ?page=38). Las categorias que caben en una pagina no emiten
  ningun enlace y entonces no se pagina.
"""
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.pharma-gdd.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "fr-FR,fr;q=0.9",
}
MAX_PAGES = 6
SCRAPE_PAGES = 2
_PRECIO_RE = re.compile(r"\d{1,4}(?:[ . ]\d{3})*(?:,\d{1,2})?\s*€")
_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                 "25", "26", "27", "28", "29")


def _clean(t):
    return re.sub(r"\s+", " ", (t or "").replace(" ", " ")).strip()


def _gtin(valor):
    c = re.sub(r"\D", "", str(valor or ""))
    if len(c) not in (8, 12, 13, 14) or set(c) == {"0"}:
        return ""
    d = [int(x) for x in c]
    cuerpo = d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    if (10 - suma % 10) % 10 != d[-1]:
        return ""
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _RESTRINGIDOS:
        return ""
    return c


def _fmt(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return ""
    if f <= 0:
        return ""
    return f"{f:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".") + " €"


def _gtm_items(soup):
    """La lista que la web embebe para GTM: EAN, nombre y precio de venta."""
    for sc in soup.select('script[type="application/json"][data-gtm-view-item-list-items]'):
        raw = sc.string or sc.get_text() or ""
        try:
            arr = json.loads(raw)
        except ValueError:
            continue
        if isinstance(arr, list) and arr:
            return {int(it.get("index", i)): it for i, it in enumerate(arr)
                    if isinstance(it, dict)}
    return {}


def _scope(soup):
    for el in soup.select("[data-gtm-view-item-list-name-value]"):
        if el.select("[data-gtm-select-item-index-value]"):
            return el
    return None


def _precio_dom(card):
    """Texto visible del precio de VENTA (el tachado lleva `line-through`)."""
    cands = []
    for el in card.find_all("span"):
        cls = el.get("class") or []
        if "line-through" in cls:
            continue
        txt = _clean(el.get_text(" ", strip=True))
        if not re.fullmatch(_PRECIO_RE.pattern + r"\s*", txt + " "):
            continue
        peso = 2 if any("font-semibold" in c or "font-bold" in c for c in cls) else 1
        cands.append((peso, txt))
    if not cands:
        return ""
    cands.sort(key=lambda t: -t[0])
    return cands[0][1]


def _imagen(card):
    img = card.select_one("picture img") or card.select_one("img")
    if img is None:
        return ""
    for attr in ("src", "data-src"):
        v = (img.get(attr) or "").strip()
        if v and not v.startswith("data:"):
            return urljoin(BASE, v)
    return ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    gtm = _gtm_items(soup)
    scope = _scope(soup)
    if scope is None:
        return []
    out, vistos = [], set()
    for card in scope.select("[data-gtm-select-item-index-value]"):
        try:
            idx = int(card.get("data-gtm-select-item-index-value"))
        except (TypeError, ValueError):
            idx = -1
        info = gtm.get(idx, {})

        a = card.select_one("h3 a[href]") or card.select_one("a[href]")
        nombre = _clean(info.get("item_name")) or (
            _clean(a.get_text(" ", strip=True)) if a is not None else "")
        if not nombre:
            continue

        precio = _precio_dom(card) or _fmt(info.get("price"))
        if not precio:
            continue

        href = (a.get("href") if a is not None else "") or ""
        url = urljoin(base_url or BASE, href) if href else (base_url or BASE)
        if url in vistos:
            continue
        vistos.add(url)

        prod = {"nombre": nombre[:200], "precio": precio,
                "imagen": _imagen(card), "url": url}
        ean = _gtin(info.get("item_id"))
        if ean:
            prod["ean"] = ean          # sin `asin`: nunca se inventa
        out.append(prod)
    return out


def _page_url(cat_url, n):
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"]
    if n > 1:
        q.append(("page", str(n)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def _listing_urls(html, cat_url):
    nums = {int(x) for x in re.findall(r"[?&]page=(\d{1,4})", html or "")}
    last = min(max(nums) if nums else 1, MAX_PAGES)
    return [_page_url(cat_url, n) for n in range(2, last + 1)]


async def extract_products(page):           # <- lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _listing_urls(html, cat_url or page.url)


def scrape(url):                            # <- para probar y para standalone
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as cli:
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
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/fr/genouillere-c237-html"
    print(json.dumps(scrape(u), ensure_ascii=False))
