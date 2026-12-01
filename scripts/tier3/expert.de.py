# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: expert.de
"""expert.de (electronica, DE) — Nuxt 3. Via: API de busqueda interna.

POR QUE SE HABIA DESCARTADO: "listado solo por JS (Nuxt)". Es verdad que el HTML
servido solo trae esqueletos (`skeleton-price`): no hay ni un precio en el DOM.
Pero la web resuelve el listado con su propia API (Algolia detras de un proxy
propio, SIN clave), que responde a httpx:

    POST https://production.brntgs.expert.de/api/search/
    cabecera OBLIGATORIA:  fmarktheader: e_2879130      <- id de la tienda online
    cuerpo: [{"indexName":"expert_article_search",
              "params":{"filters":"(categories:<id_categoria>)",
                        "hitsPerPage":50,"page":<n>,"query":""}}]

Sin `fmarktheader` el proxy contesta 204 sin cuerpo (no 4xx: parece exito y
devuelve vacio). Con la cabecera: 200 y `results[0].hits`, `nbHits`, `nbPages`.

ID DE CATEGORIA: se saca del HTML de la categoria (`categoryId=e_174`); si ahi
no aparece (pasa en las categorias de nivel medio, p.ej. /tv-audio/fernseher)
se resuelve con el arbol de navegacion, que tambien es publico:
    GET https://production.brntgs.expert.de/api/navigation?tag=MAIN&storeId=e_2879130
donde cada nodo tiene `url` (slug) y `extId` (el e_NNN). Se camina por los
slugs de la ruta /shop/unsere-produkte/<slug>/<slug>/...

PRECIO: `storeData.<tienda>.priceGross` (= `pubData.price.gross`), precio de
  VENTA CON IVA ("inkl. MwSt., zzgl. Versand" en la ficha; `taxRate` 0.19).
  Se descartan a proposito:
   * `articleView.contextSensitiveData.formerPrice` -> el tachado (state "uvp";
     Samsung GU65U8099FUXZG: priceGross 529, formerPrice 999),
   * `pubData.onlineShipment[].price` -> son los PORTES (79,90 € en un TV de
     459 €): confundirlos seria catastrofico,
   * `pubData.basicPrice` / `basicPriceUnit` -> precio por unidad de medida.
  Verificado contra la web: KENDO 65 QLED 9231 TS -> API 459, pagina "459.-".
  Moneda EUR.

NOMBRE: `headline` (marca + modelo + caracteristicas, completo).
URL: /shop/unsere-produkte/<cadena de slugs de categoriesByDistance, de mayor a
  menor distancia>/<slug>. Comprobado: 200 y sin redireccion.
IMAGEN: https://cdn.expert.de/<primaryImageData.originalData>.
EAN: la API NO lo publica (ni `ean` ni `gtin` en ningun hit; `objectID` e_882626
  es el id interno de expert). No se emite `ean` ni `asin`.
PAGINACION: `page` de la API (50 por pagina, `nbPages` lo dice). Para el worker
  se emiten URLs `?page=N`, que es lo que la propia web usa y el robots.txt
  permite explicitamente ("Allow: /shop/unsere-produkte/*/*?page=*$").
"""
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.expert.de"
API = "https://production.brntgs.expert.de/api/search/"
NAV = "https://production.brntgs.expert.de/api/navigation?tag=MAIN&storeId={store}"
CDN = "https://cdn.expert.de/"
STORE = "e_2879130"          # tienda online por defecto de expert.de
HITS = 50
MAX_PAGES = 4
SCRAPE_PAGES = 2
PREFIJO = "/shop/unsere-produkte/"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA,
           "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
           "Accept-Language": "de-DE,de;q=0.9"}
API_HEADERS = {"User-Agent": UA, "Content-Type": "application/json",
               "Accept": "*/*", "Accept-Language": "de-DE",
               "Origin": BASE, "Referer": BASE + "/",
               "fmarktheader": STORE}

_NAV_CACHE = {}


def _fmt(valor):
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    return f"{v:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".") + " €"


def _slugs(cat_url):
    path = urlsplit(cat_url).path
    if PREFIJO not in path:
        return []
    resto = path.split(PREFIJO, 1)[1].strip("/")
    return [s for s in resto.split("/") if s and not s.endswith(".html")]


def _cat_id_de_nav(cli, slugs):
    """Camina el arbol de navegacion publico buscando los slugs de la ruta."""
    if not slugs:
        return ""
    arbol = _NAV_CACHE.get("tree")
    if arbol is None:
        try:
            r = cli.get(NAV.format(store=STORE), headers=API_HEADERS)
            arbol = r.json() if r.status_code == 200 else []
        except Exception:
            arbol = []
        _NAV_CACHE["tree"] = arbol
    nodos = arbol if isinstance(arbol, list) else []
    ext = ""
    for slug in slugs:
        siguiente = None
        for n in nodos:
            if isinstance(n, dict) and (n.get("url") or "").strip("/") == slug:
                siguiente = n
                break
        if siguiente is None:
            break
        ext = siguiente.get("extId") or ext
        nodos = siguiente.get("descendants") or []
    return ext


def _cat_id(cli, cat_url, html=""):
    m = re.search(r"categoryId=(e_\d+)", html or "")
    if m:
        return m.group(1)
    ext = _cat_id_de_nav(cli, _slugs(cat_url))
    if ext:
        return ext
    try:
        r = cli.get(cat_url, headers=HEADERS)
        m = re.search(r"categoryId=(e_\d+)", r.text)
        if m:
            return m.group(1)
    except Exception:
        pass
    return ""


def _producto(hit):
    if not isinstance(hit, dict):
        return None
    sd = hit.get("storeData") or {}
    bloque = sd.get(STORE) or (next(iter(sd.values())) if sd else {})
    if not isinstance(bloque, dict):
        return None
    bruto = bloque.get("priceGross")
    if bruto in (None, 0):
        pub = bloque.get("pubData") or {}
        bruto = ((pub.get("price") or {}) or {}).get("gross")
    precio = _fmt(bruto)
    nombre = (hit.get("headline") or hit.get("name") or "").strip()
    if not nombre or not precio:
        return None

    cbd = hit.get("categoriesByDistance") or {}
    cadena = []
    for k in sorted(cbd.keys(), key=lambda x: -int(x)):
        lista = cbd.get(k) or []
        if lista and isinstance(lista[0], dict) and lista[0].get("slug"):
            cadena.append(lista[0]["slug"])
    slug = (hit.get("slug") or "").lstrip("/")
    url = BASE + PREFIJO + ("/".join(cadena + [slug]) if cadena else slug) if slug else BASE

    img = (hit.get("primaryImageData") or {}).get("originalData") or ""
    imagen = CDN + img.lstrip("/") if img else ""

    # sin `ean`/`asin`: la API no publica GTIN y objectID es interno
    return {"nombre": re.sub(r"\s+", " ", nombre)[:200], "precio": precio,
            "imagen": imagen, "url": url}


def _buscar(cli, cat_id, pagina):
    cuerpo = [{"indexName": "expert_article_search",
               "params": {"facets": [], "filters": f"(categories:{cat_id})",
                          "hitsPerPage": HITS, "maxValuesPerFacet": 100,
                          "page": int(pagina), "query": ""}}]
    try:
        r = cli.post(API, headers=API_HEADERS, json=cuerpo)
        if r.status_code != 200 or not r.content:
            return [], 0
        res = (r.json().get("results") or [{}])[0]
    except Exception:
        return [], 0
    out = []
    for hit in res.get("hits") or []:
        p = _producto(hit)
        if p:
            out.append(p)
    return out, int(res.get("nbPages") or 1)


def _page_url(cat_url, n):
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"]
    if n > 1:
        q.append(("page", str(n)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


# ── puntos de entrada del contrato KSD ──────────────────────────────────────

async def extract_products(page):
    """El DOM no sirve (esqueletos): se llama a la API con el id de la categoria
    que trae el propio HTML de la pagina ya cargada. Dato fresco o nada."""
    try:
        url = page.url or ""
        html = await page.content()
    except Exception:
        return []
    if not url.startswith("http"):
        return []
    try:
        pagina = int(dict(parse_qsl(urlsplit(url).query)).get("page") or 1)
    except ValueError:
        pagina = 1
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as cli:
        cat_id = _cat_id(cli, url, html)
        if not cat_id:
            return []
        prods, _ = _buscar(cli, cat_id, max(pagina, 1) - 1)
    return prods


async def discover_listing_urls(page, cat_url):
    base = cat_url or page.url
    return [_page_url(base, n) for n in range(1, MAX_PAGES + 1)]


def scrape(url):
    todos, vistos = [], set()
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as cli:
        try:
            r = cli.get(url, headers=HEADERS)
            html = r.text if r.status_code == 200 else ""
        except Exception:
            html = ""
        cat_id = _cat_id(cli, url, html)
        if not cat_id:
            return []
        q = dict(parse_qsl(urlsplit(url).query))
        fija = "page" in q
        try:
            p0 = max(int(q.get("page") or 1), 1) - 1
        except ValueError:
            p0 = 0
        paginas = [p0] if fija else list(range(SCRAPE_PAGES))
        total = None
        for n in paginas:
            if total is not None and n >= total:
                break
            prods, total = _buscar(cli, cat_id, n)
            nuevos = [p for p in prods if p["url"] not in vistos]
            if not nuevos:
                break
            vistos.update(p["url"] for p in nuevos)
            todos.extend(nuevos)
    return todos


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + PREFIJO + "tv-audio/fernseher"
    print(json.dumps(scrape(u), ensure_ascii=False))
