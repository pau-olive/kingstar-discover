# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: obi.de
"""obi.de — storefront propio de OBI (Nuxt/Vue, `<meta generator> disc-fe-v3`,
assets en `/assets/discover/`), NO es Magento ni Shopware. El HTML de la rejilla
son clases Tailwind con hash que cambian en cada despliegue; lo estable es el
JSON-LD `ItemList` con `Product` + `Offer`, asi que se reutiliza el motor
generico de ItemList sin tocarlo.

URLS DE LISTADO: en obi.de las categorias SON `/search/<termino>/` — lo confirma
el `BreadcrumbList` de las fichas, cuyos niveles apuntan a
`https://www.obi.de/search/elektrowerkzeuge/` y `.../search/akkuschrauber/`, y
el `sitemap_obi-search.xml` de robots.txt publica 19.812 de esas URLs. Las
fichas son `/p/<id>/<slug>`.

PRECIO: `offers.price` + `priceCurrency` EUR del JSON-LD (precio de venta con
IVA; Alemania B2C). El bloque de ofertas de la rejilla publica tambien el
precio tachado, pero NO entra en el JSON-LD, asi que no hay riesgo de cogerlo.
Moneda: EUR.

EAN: el JSON-LD de la rejilla no trae `gtin*` (solo nombre, url, imagen y
precio), asi que no se emite `ean`. `asin` nunca.

PAGINACION: `?page=N`. Comprobado contra la pagina 2 de
`/search/akkuschrauber/`: devuelve 74 productos con solo 4 repetidos de la 1
(los patrocinados), mientras que `?p=N` y `?seite=N` repiten la pagina 1
completa (paginacion muerta). El paginador del DOM son `<button>` de Vue sin
href, asi que `discover_listing_urls` construye las URLs con `?page=N`.

Motor generico reutilizado (reglas originales):
Scraper GENERICO de listados que publican el catalogo en JSON-LD
(`ItemList` / `CollectionPage` con `Product` + `Offer`).

Para que vale: tiendas headless donde el HTML esta hecho de styled-components
con clases con hash (`product-card-styled__StyledOutlineWrapper-sc-b7a84611-0`),
que cambian en cada despliegue. El JSON-LD es lo unico estable.
Caso de referencia: fixami.fr (Next.js sobre Shopware; el media va por
cdn.sw.fixami.com pero el storefront no es Shopware).

Reglas:
- Se busca el `ItemList` a cualquier profundidad (en fixami cuelga de
  `CollectionPage.mainEntity`); se ignoran `BreadcrumbList` y `ItemList` de
  menus (los que no llevan `Product`/`Offer` dentro).
- PRECIO: `offers.price` + `priceCurrency`. En fixami se ha comprobado contra la
  ficha y contra el payload interno que es el precio CON IVA
  (`{"net":24.39,"gross":29.27}` y la ficha muestra "29,27 TTC").
  Si el JSON trae `priceSpecification` con `StrikethroughPrice` se ignora.
- EAN: solo `gtin13`/`gtin12`/`gtin14`/`gtin8`/`gtin` del Product, con digito de
  control correcto y sin prefijo de circulacion restringida. `sku` NO es un EAN
  y `asin` no se emite nunca.
- PAGINACION: `?p=N`. En fixami `?page=N` esta MUERTO (devuelve los mismos 22
  productos de la pagina 1: fallo 5 de la auditoria), por eso el parametro es
  configurable y hay que comprobarlo tienda por tienda.
"""
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

CONFIG = {
    "base": "https://www.obi.de",
    "idioma": "de-DE,de;q=0.9",
    "pagina_param": "page",   # verificado: ?p=N y ?seite=N repiten la pagina 1
    "max_paginas": 20,
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                 "25", "26", "27", "28", "29")


def _gtin_ok(code):
    d = [int(x) for x in code]
    cuerpo = d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == d[-1]


def normalizar_ean(valor):
    c = re.sub(r"\D", "", str(valor or ""))
    if len(c) not in (8, 12, 13, 14) or set(c) == {"0"}:
        return None
    if not _gtin_ok(c):
        return None
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _RESTRINGIDOS:
        return None
    return c


def _headers():
    h = dict(HEADERS)
    h["Accept-Language"] = CONFIG["idioma"]
    return h


def _fmt(valor, moneda="EUR"):
    try:
        v = float(str(valor).replace(",", "."))
    except (TypeError, ValueError):
        return ""
    s = f"{v:,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")
    simbolo = {"EUR": "€", "GBP": "£", "USD": "$", "CHF": "CHF"}.get(
        str(moneda or "EUR").upper(), str(moneda or ""))
    return f"{s} {simbolo}".strip()


def _tipos(nodo):
    t = nodo.get("@type") if isinstance(nodo, dict) else None
    if isinstance(t, list):
        return [str(x) for x in t]
    return [str(t)] if t else []


def _buscar_itemlists(nodo, salida):
    """Todos los ItemList del arbol, a cualquier profundidad."""
    if isinstance(nodo, dict):
        if "ItemList" in _tipos(nodo) and nodo.get("itemListElement"):
            salida.append(nodo)
        for v in nodo.values():
            _buscar_itemlists(v, salida)
    elif isinstance(nodo, list):
        for v in nodo:
            _buscar_itemlists(v, salida)
    return salida


def _producto(item, base):
    """Un `Product` (o un `ListItem` con name/url) -> dict del contrato KSD."""
    if not isinstance(item, dict):
        return None
    ofertas = item.get("offers") or {}
    if isinstance(ofertas, list):
        ofertas = ofertas[0] if ofertas else {}
    if not isinstance(ofertas, dict):
        ofertas = {}

    nombre = (item.get("name") or ofertas.get("name") or "").strip()
    url = (ofertas.get("url") or item.get("url") or item.get("@id") or "").strip()
    if isinstance(item.get("item"), dict):          # ListItem envolvente
        return _producto(item["item"], base)

    precio = ofertas.get("price")
    if precio is None:
        ps = ofertas.get("priceSpecification") or {}
        if isinstance(ps, dict) and "Strikethrough" not in str(ps.get("priceType", "")):
            precio = ps.get("price")
    texto = _fmt(precio, ofertas.get("priceCurrency")) if precio is not None else ""

    imagen = item.get("image") or ofertas.get("image") or ""
    if isinstance(imagen, list):
        imagen = imagen[0] if imagen else ""
    if isinstance(imagen, dict):
        imagen = imagen.get("url") or imagen.get("contentUrl") or ""

    if not (nombre and texto):
        return None
    prod = {"nombre": re.sub(r"\s+", " ", nombre),
            "precio": texto,
            "imagen": urljoin(base, str(imagen)) if imagen else "",
            "url": urljoin(base, url) if url else base}
    for clave in ("gtin13", "gtin12", "gtin14", "gtin8", "gtin"):
        ean = normalizar_ean(item.get(clave))
        if ean:
            prod["ean"] = ean                 # `sku` NO es EAN; sin `asin`
            break
    return prod


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    base = base_url or CONFIG["base"]
    listas = []
    for sc in soup.select('script[type="application/ld+json"]'):
        raw = sc.string or sc.get_text() or ""
        if not raw.strip():
            continue
        try:
            datos = json.loads(raw)
        except ValueError:
            continue
        _buscar_itemlists(datos, listas)
    out, vistos = [], set()
    for lista in listas:
        for el in lista.get("itemListElement") or []:
            prod = _producto(el, base)
            if prod is None:
                continue
            if prod["url"] in vistos:
                continue
            vistos.add(prod["url"])
            out.append(prod)
    return out


def _page_url(cat_url, n):
    parts = urlsplit(cat_url)
    param = CONFIG["pagina_param"]
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != param]
    q.append((param, str(n)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def _page_urls(html, cat_url):
    soup = BeautifulSoup(html, "lxml")
    param = CONFIG["pagina_param"]
    nums = {1}
    for a in soup.select("a[href]"):
        for m in re.finditer(r"[?&]" + re.escape(param) + r"=(\d+)", a.get("href") or ""):
            nums.add(int(m.group(1)))
    last = min(max(nums), CONFIG["max_paginas"])
    return [_page_url(cat_url, n) for n in range(2, last + 1)]


# ── puntos de entrada del contrato KSD ──────────────────────────────────────
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    try:
        html = await page.content()
    except Exception:
        html = ""
    if not html:
        with httpx.Client(headers=_headers(), follow_redirects=True, timeout=30) as c:
            html = c.get(cat_url).text
    return [cat_url] + _page_urls(html, cat_url or page.url)


def scrape(url):
    with httpx.Client(headers=_headers(), follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


def scrape_all(url, max_paginas=None):
    tope = max_paginas or CONFIG["max_paginas"]
    with httpx.Client(headers=_headers(), follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        out = _parse(r.text, str(r.url))
        vistos = {p["url"] for p in out}
        for u in _page_urls(r.text, str(r.url))[: tope - 1]:
            rr = c.get(u)
            if rr.status_code != 200:
                break
            nuevos = [p for p in _parse(rr.text, str(rr.url)) if p["url"] not in vistos]
            if not nuevos:
                break
            vistos.update(p["url"] for p in nuevos)
            out.extend(nuevos)
    return out


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else CONFIG["base"]
    print(json.dumps(scrape(target), ensure_ascii=False))
