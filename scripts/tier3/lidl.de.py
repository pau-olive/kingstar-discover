# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: lidl.de
"""lidl.de (Lidl Onlineshop, Alemania) — Nuxt 3. Via: API interna de catalogo.

POR QUE SE HABIA DESCARTADO: "listado por JS". Cierto que el DOM servido son
esqueletos (`s-grid-box-skeleton`), pero cada tarjeta trae ya el producto
completo en el atributo `data-grid-data` (JSON), y ademas existe la API interna
que usa el boton "cargar mas productos":

    GET https://www.lidl.de/q/api/category/<slug>/<id_categoria>
        ?offset=<n>&fetchsize=48&locale=de_DE&assortment=DE&version=2.1.0

Esa API responde 200 a httpx SIN navegador, pero EXIGE la cabecera
    Accept: application/mindshift.search+json;version=2
(con `Accept: application/json` lidl.de devuelve 406 Not Acceptable; el propio
406 lo chiva en su cabecera `accept:`). `numFound` dice el total de la categoria
(886 en /h/spielzeug/h10067573) y `maxfetchsize` es 1000.

ESTRUCTURA: `items[].gridbox.data` = el mismo JSON que el `data-grid-data` del
DOM (nombre, precio, imagen, URL) y `items[].gridbox.meta.ean` = el EAN, que
NO esta en el DOM. Por eso la API es la fuente primaria: el DOM no da EAN.

PRECIO: `price.price` + `price.currencySymbol` (€). Es el precio de VENTA:
  el tachado es `price.oldPrice` / `price.discount.deletedPrice` (LEGO DUPLO
  10913: price 18.99, oldPrice 20.49; la ficha muestra 18,99 € y su JSON-LD
  `offers.price` dice 18.99). `price.hasVat` es true (IVA incluido, `tax` 19/20).
  `price.packaging` NO es un precio por unidad, es la descripcion del envase
  ({"amount":1.0,"unit":"l"}), asi que no interfiere.
  SE DESCARTAN los productos con `variantsHaveDifferentPrices` = true: la web los
  pinta como "ab/des X €" (precio de la variante mas barata, no del articulo), y
  emitirlo seria un precio falso. Son ~6 de 48 por categoria.

EAN: `gridbox.meta.ean`, validado con el digito de control GS1 y descartando
  prefijos de circulacion restringida. `asin` NUNCA se emite (el `erpNumber` y
  los `ians` son codigos internos de Lidl).

PAGINACION: `?offset=N` — vale tanto en la API como en la propia URL de
  categoria (comprobado: /h/spielzeug/h10067573?offset=48 devuelve 48 productos
  con solo 2 repetidos de la primera pagina). `?page=N` se IGNORA (devuelve
  siempre los mismos 48), por eso no se usa.

RESPALDO: algunas URLs de campana (/c/vegan/s10007709) no existen en la API
  (0 items) ni traen tarjetas; otras (/c/wein/s10068342) si. Cuando la API no
  da nada se cae al DOM `[data-grid-data]`, y si tampoco hay nada se devuelve
  lista vacia — nunca cache.
"""
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.lidl.de"
LOCALE = "de_DE"
ASSORTMENT = "DE"
IDIOMA = "de-DE,de;q=0.9"
FETCHSIZE = 48
MAX_PAGES = 4
SCRAPE_PAGES = 2

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": IDIOMA,
}
# La API rechaza application/json con 406: exige su propio media type.
API_HEADERS = {
    "User-Agent": HEADERS["User-Agent"],
    "Accept": "application/mindshift.search+json;version=2",
    "Accept-Language": IDIOMA,
}
_CAT_RE = re.compile(r"^/(?:[a-z]/)?(?P<slug>[^/]+)/(?P<cid>[a-z]\d{4,})/?$", re.I)
_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                 "25", "26", "27", "28", "29")


def _gtin(valor):
    """GTIN utilizable o "". Mismo criterio que backend/app/ean_utils.py."""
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


def _fmt(valor, simbolo="€"):
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    txt = f"{v:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    return f"{txt} {simbolo or '€'}"


def _de_gridbox(data, meta=None):
    """Un producto a partir de `gridbox.data` (+ `gridbox.meta` si la hay)."""
    if not isinstance(data, dict):
        return None
    precio_obj = data.get("price") or {}
    # "ab/des X €": precio de la variante mas barata -> no se emite
    if precio_obj.get("variantsHaveDifferentPrices"):
        return None
    if data.get("havingPrice") is False:
        return None
    precio = _fmt(precio_obj.get("price"), precio_obj.get("currencySymbol") or "€")
    nombre = (data.get("fullTitle") or data.get("title") or "").strip()
    if not nombre or not precio:
        return None
    rel = data.get("canonicalUrl") or data.get("canonicalPath") or ""
    url = urljoin(BASE, rel) if rel else ""
    imagen = data.get("image") or ""
    if not imagen:
        lista = data.get("imageList") or []
        imagen = lista[0] if lista else ""
    if imagen.startswith("//"):
        imagen = "https:" + imagen
    elif imagen and not imagen.startswith("http"):
        imagen = urljoin(BASE, imagen)
    prod = {"nombre": re.sub(r"\s+", " ", nombre)[:200], "precio": precio,
            "imagen": imagen, "url": url or BASE}
    ean = _gtin((meta or {}).get("ean"))
    if ean:
        prod["ean"] = ean
    return prod


# ── API interna ─────────────────────────────────────────────────────────────

def _api_url(cat_url, offset=0):
    parts = urlsplit(cat_url)
    m = _CAT_RE.match(parts.path)
    if not m:
        return ""
    q = urlencode([("offset", str(offset)), ("fetchsize", str(FETCHSIZE)),
                   ("locale", LOCALE), ("assortment", ASSORTMENT),
                   ("version", "2.1.0")])
    return f"{BASE}/q/api/category/{m.group('slug')}/{m.group('cid')}?{q}"


def _api_page(cli, cat_url, offset):
    u = _api_url(cat_url, offset)
    if not u:
        return []
    try:
        r = cli.get(u, headers=API_HEADERS)
        if r.status_code != 200:
            return []
        data = r.json()
    except Exception:
        return []
    out = []
    for it in data.get("items") or []:
        gb = (it or {}).get("gridbox") or {}
        prod = _de_gridbox(gb.get("data"), gb.get("meta"))
        if prod:
            out.append(prod)
    return out


# ── respaldo: DOM con data-grid-data (sin EAN) ──────────────────────────────

def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out, vistos = [], set()
    for el in soup.select("[data-grid-data]"):
        try:
            data = json.loads(el.get("data-grid-data"))
        except Exception:
            continue
        prod = _de_gridbox(data)
        if prod and prod["url"] not in vistos:
            vistos.add(prod["url"])
            out.append(prod)
    return out


def _offset_url(cat_url, offset):
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k not in ("offset", "page")]
    if offset:
        q.append(("offset", str(offset)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


# ── puntos de entrada del contrato KSD ──────────────────────────────────────

async def extract_products(page):
    """La API es primaria (es la unica que trae EAN); el DOM, respaldo."""
    try:
        url = page.url or ""
    except Exception:
        url = ""
    if url.startswith("http") and _api_url(url):
        try:
            off = int(dict(parse_qsl(urlsplit(url).query)).get("offset") or 0)
        except ValueError:
            off = 0
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as cli:
            prods = _api_page(cli, url, off)
        if prods:
            return prods
    html = await page.content()
    return _parse(html, url or BASE)


async def discover_listing_urls(page, cat_url):
    """Paginacion por `?offset=N` (48 por pagina). `?page=N` lo ignora el
    servidor, por eso no se emite."""
    base = cat_url or page.url
    return [_offset_url(base, n * FETCHSIZE) for n in range(MAX_PAGES)]


def scrape(url):
    todos, vistos = [], set()
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as cli:
        fijo = "offset=" in (urlsplit(url).query or "")
        try:
            off0 = int(dict(parse_qsl(urlsplit(url).query)).get("offset") or 0)
        except ValueError:
            off0 = 0
        paginas = [off0] if fijo else [n * FETCHSIZE for n in range(SCRAPE_PAGES)]
        for off in paginas:
            nuevos = [p for p in _api_page(cli, url, off) if p["url"] not in vistos]
            if not nuevos:
                break
            vistos.update(p["url"] for p in nuevos)
            todos.extend(nuevos)
        if not todos:
            # respaldo DOM (campanas que no existen en la API)
            try:
                r = cli.get(_offset_url(url, off0))
                if r.status_code == 200:
                    todos = [p for p in _parse(r.text, str(r.url))
                             if not (p["url"] in vistos or vistos.add(p["url"]))]
            except Exception:
                return []
    return todos


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/h/spielzeug/h10067573"
    print(json.dumps(scrape(u), ensure_ascii=False))
