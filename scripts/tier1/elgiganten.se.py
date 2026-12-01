# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: elgiganten.se
#
# Elgiganten (grupo Elkjop, Suecia). El listado de categoria NO viene en el HTML:
# lo pinta en cliente el Algolia interno (app Z0FL7R8UBH, indice
# commerce_b2c_OCSEELG). El HTML crudo SI trae el id de taxonomia en el payload
# RSC de Next ("pim":"PTxxx" / Product_Taxonomy.ID:PT.../PT...), asi que:
#   1) GET del HTML de categoria  -> id de taxonomia (PTxxx)
#   2) GET /api/algolia/signed-api-key -> clave firmada (caduca en ~15 min)
#   3) POST a Algolia filtrando productTaxonomy.id:PTxxx -> hits paginados
# Da nombre completo, precio de venta numerico, imagen CDN real y GTIN de verdad.
#
# Precio: hit["price"]["amount"] = precio de venta (verificado contra el JSON-LD
# de la ficha: SalePrice/"Current price"). hit["beforePrice"] es el TACHADO
# (schema.org/StrikethroughPrice) y NO se usa. hit["customerClubPrice"] es el
# precio de socio del club y tampoco se usa.
# ean: solo el campo GTIN del indice (8/12/13/14 digitos). El numero final de la
# URL es el articleNumber interno de la tienda: NO es EAN ni ASIN, no se emite.
# Paginacion: la web no pagina por querystring (scroll infinito sobre Algolia);
# se recorre con el parametro "page" de la propia consulta Algolia.
#
# Imagen: hit["imageUrl"] la trae el indice para casi todos los articulos, pero
# hay hits SIN esa clave (medido el 2026-10-04 en /datorer-kontor/datorer/laptop:
# 1 de 300, el "HP EliteBook Barbar dator DE7C2AT#UUW" art. 1137052, que es un
# producto de verdad y SI tiene foto en su ficha). Para esos, y solo para esos,
# se abre la ficha (maximo MAX_IMG_FETCH peticiones) y se saca la foto del
# <link rel=preload> de la cabecera, exigiendo que la ruta del CDN lleve el
# articleNumber del propio producto (next-media.elkjop.com/image/<media>/<art>/)
# para no colar la foto de un accesorio ni el icono de la categoria
# (next-media.elkjop.com/resource/blob/...).
import json
import re
import sys
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.elgiganten.se"
ALGOLIA_APP = "Z0FL7R8UBH"
ALGOLIA_HOST = "https://z0fl7r8ubh-dsn.algolia.net"
ALGOLIA_INDEX = "commerce_b2c_OCSEELG"
ALGOLIA_AGENT = "Algolia for JavaScript (5.56.0); Lite (5.56.0); Browser"
KEY_URL = BASE + "/api/algolia/signed-api-key"

HITS_PER_PAGE = 100
MAX_PAGES = 3
# fichas que se abren para rescatar la imagen que el indice no trae
MAX_IMG_FETCH = 5

# El HTML de la web va detras del "Vercel Security Checkpoint": devuelve 429 si
# no se mandan cabeceras de navegador completas (Sec-Fetch-*, sec-ch-ua...).
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "sv-SE,sv;q=0.9,en;q=0.8",
    "sec-ch-ua": '"Google Chrome";v="140", "Chromium";v="140", "Not?A_Brand";v="24"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}
API_HEADERS = {
    "User-Agent": HEADERS["User-Agent"],
    "Accept": "application/json",
    "Accept-Language": "sv-SE,sv;q=0.9",
    "Content-Type": "text/plain",
    "Origin": BASE,
    "Referer": BASE + "/",
}

_PT_RE = re.compile(r'pim\\*"\s*:\s*\\*"(PT\d+)')
_PT_FILTER_RE = re.compile(r'Product_Taxonomy\.ID:((?:PT\d+/?)+)')


# --------------------------------------------------------------------------- #
# utilidades puras
# --------------------------------------------------------------------------- #
def _taxonomy_id(html):
    """Id de taxonomia mas profundo de la pagina de categoria (PTxxx)."""
    m = _PT_FILTER_RE.search(html)
    if m:
        parts = [p for p in m.group(1).split("/") if p]
        if parts:
            return parts[-1]
    m = _PT_RE.search(html)
    if m:
        return m.group(1)
    return ""


def _clean_ean(value):
    """Solo GTIN de verdad: 8, 12, 13 o 14 digitos."""
    s = re.sub(r"\D", "", str(value or ""))
    return s if len(s) in (8, 12, 13, 14) else ""


def _articulo_de_url(url):
    """articleNumber (el id interno) de una URL de ficha: .../<slug>/1137052."""
    m = re.search(r"/(\d{4,})(?:[/?#]|$)", str(url or ""))
    return m.group(1) if m else ""


def _imagen_de_ficha(html, articulo):
    """Foto del producto en el HTML de su ficha.

    Exige el articleNumber en la ruta del CDN: asi no se coge la foto de un
    accesorio del carrusel, ni el logo del fabricante, ni los iconos de
    categoria (que van por /resource/blob/, no por /image/).
    """
    if not articulo:
        return ""
    m = re.search(r"next-media\.elkjop\.com/image/[^/\"'\\\s]+/"
                  + re.escape(articulo) + r"/[^\"'?\\\s]+?\.(?:jpg|jpeg|png|webp)",
                  html or "")
    return "https://" + m.group(0) if m else ""


def _price_text(amount):
    if amount is None:
        return ""
    try:
        f = float(amount)
    except (TypeError, ValueError):
        return ""
    if f <= 0:
        return ""
    if abs(f - round(f)) < 0.005:
        return "%d kr" % int(round(f))
    return "%.2f kr" % f


def _map_hits(hits):
    """hits de Algolia -> productos del contrato KSD."""
    out = []
    seen = set()
    for h in hits or []:
        if not isinstance(h, dict):
            continue
        nombre = (h.get("title") or h.get("name") or "").strip()
        price = h.get("price") or {}
        if not isinstance(price, dict):
            price = {}
        # precio de VENTA. beforePrice = tachado, customerClubPrice = socio.
        precio = _price_text(price.get("amount"))
        url = (h.get("productUrl") or "").strip()
        if not url:
            art = str(h.get("articleNumber") or h.get("objectID") or "").strip()
            url = urljoin(BASE, "/product/%s/%s" % (art, art)) if art else BASE
        if not url.startswith("http"):
            url = urljoin(BASE, url)
        imagen = (h.get("imageUrl") or "").strip()
        if imagen.startswith("//"):
            imagen = "https:" + imagen
        elif imagen and not imagen.startswith("http"):
            imagen = urljoin(BASE, imagen)
        if not nombre or not precio:
            continue
        if url in seen:
            continue
        seen.add(url)
        prod = {"nombre": nombre, "precio": precio, "imagen": imagen, "url": url}
        ean = _clean_ean(h.get("GTIN"))
        if ean:
            prod["ean"] = ean
        out.append(prod)
    return out


def _parse_dom(html):
    """Respaldo: lee las tarjetas ya pintadas del listado.

    Se acota al contenedor del listado (ol[data-component=Algolia-ProductHitList])
    para no colar carruseles de cross-sell. El <a data-item> lleva el nombre
    COMPLETO sin truncar y el precio de venta en su querystring de analitica.
    """
    soup = BeautifulSoup(html, "lxml")
    scope = (soup.select_one('ol[data-component="Algolia-ProductHitList"]')
             or soup.select_one('div[data-component="Algolia-PLP-ProductResults"]'))
    if scope is None:
        return []
    out, seen = [], set()
    for li in scope.select('li[data-cro="product-item"], li[data-sku]'):
        a = li.select_one('a[data-testid="product-card"][data-item]') or li.select_one("a[href]")
        if a is None:
            continue
        nombre = precio = ""
        raw = a.get("data-item") or ""
        if raw:
            from urllib.parse import parse_qs
            q = parse_qs(raw)
            nombre = (q.get("item_name") or [""])[0].strip()
            precio = _price_text((q.get("price") or [""])[0] or None)
        if not nombre:
            h2 = li.select_one("h2, h3")
            nombre = h2.get_text(" ", strip=True) if h2 else ""
        href = a.get("href") or ""
        url = urljoin(BASE, href) if href else ""
        img = li.select_one("img")
        imagen = ""
        if img is not None:
            for attr in ("src", "data-src", "data-original"):
                v = img.get(attr) or ""
                if v and not v.startswith("data:"):
                    imagen = v
                    break
            if not imagen:
                ss = img.get("srcset") or ""
                if ss:
                    imagen = ss.split(",")[0].strip().split(" ")[0]
            if imagen.startswith("//"):
                imagen = "https:" + imagen
            elif imagen and not imagen.startswith("http"):
                imagen = urljoin(BASE, imagen)
        if not nombre or not precio or not url or url in seen:
            continue
        seen.add(url)
        out.append({"nombre": nombre, "precio": precio, "imagen": imagen, "url": url})
    return out


# --------------------------------------------------------------------------- #
# camino httpx (tier1): HTML -> taxonomia -> Algolia
# --------------------------------------------------------------------------- #
def _algolia_requests(pt, page):
    return {"requests": [{
        "indexName": ALGOLIA_INDEX,
        "filters": "productTaxonomy.id:%s" % pt,
        "hitsPerPage": HITS_PER_PAGE,
        "page": page,
        "query": "",
        "clickAnalytics": False,
        "analyticsTags": ["plp", "plp-category", "plp-navigational", "external"],
        "ruleContexts": ["desktop"],
    }]}


def _algolia_http(client, key, pt, max_pages=MAX_PAGES):
    hits = []
    page = 0
    while page < max_pages:
        r = client.post(
            ALGOLIA_HOST + "/1/indexes/*/queries",
            params={"x-algolia-agent": ALGOLIA_AGENT,
                    "x-algolia-api-key": key,
                    "x-algolia-application-id": ALGOLIA_APP},
            headers=API_HEADERS,
            content=json.dumps(_algolia_requests(pt, page)),
            timeout=30,
        )
        r.raise_for_status()
        res = (r.json().get("results") or [{}])[0]
        hits.extend(res.get("hits") or [])
        nb = int(res.get("nbPages") or 1)
        page += 1
        if page >= nb:
            break
    return hits


def _sin_imagen(prods):
    """Productos a los que el indice no dio imagen (acotado a MAX_IMG_FETCH)."""
    return [p for p in prods if not p.get("imagen")][:MAX_IMG_FETCH]


def _rellenar_imagenes_http(client, prods):
    for p in _sin_imagen(prods):
        try:
            r = client.get(p["url"], headers=HEADERS, timeout=30)
            if r.status_code == 200:
                p["imagen"] = _imagen_de_ficha(r.text, _articulo_de_url(p["url"]))
        except Exception:
            pass
    return prods


def scrape(url):
    with httpx.Client(follow_redirects=True, timeout=30) as client:
        r = client.get(url, headers=HEADERS)
        html = r.text if r.status_code == 200 else ""
        pt = _taxonomy_id(html)
        if pt:
            key = client.get(KEY_URL, headers=API_HEADERS, timeout=20).json().get("apiKey")
            if key:
                prods = _map_hits(_algolia_http(client, key, pt))
                if prods:
                    return _rellenar_imagenes_http(client, prods)
        return _parse_dom(html)


# --------------------------------------------------------------------------- #
# camino worker (Playwright): misma fuente, pedida desde la propia pagina
# --------------------------------------------------------------------------- #
_JS = """
async ([pt, index, app, host, agent, hpp, maxPages]) => {
  const kr = await fetch('/api/algolia/signed-api-key', {headers: {accept: 'application/json'}});
  const key = (await kr.json()).apiKey;
  const qs = new URLSearchParams({
    'x-algolia-agent': agent,
    'x-algolia-api-key': key,
    'x-algolia-application-id': app
  });
  const out = [];
  for (let p = 0; p < maxPages; p++) {
    const r = await fetch(host + '/1/indexes/*/queries?' + qs.toString(), {
      method: 'POST',
      headers: {'content-type': 'text/plain'},
      body: JSON.stringify({requests: [{
        indexName: index,
        filters: 'productTaxonomy.id:' + pt,
        hitsPerPage: hpp,
        page: p,
        query: '',
        clickAnalytics: false,
        ruleContexts: ['desktop']
      }]})
    });
    if (!r.ok) break;
    const res = (await r.json()).results[0];
    for (const h of (res.hits || [])) out.push(h);
    if (p + 1 >= (res.nbPages || 1)) break;
  }
  return out;
}
"""


# Igual que _rellenar_imagenes_http pero desde la propia pagina (con sus
# cookies, que es lo que el Vercel Security Checkpoint quiere ver). Se devuelve
# solo la cabecera del HTML: la foto va en un <link rel=preload> del <head>.
_JS_FICHAS = """
async ([urls]) => {
  const out = [];
  for (const u of urls) {
    let html = '';
    try {
      const r = await fetch(u, {headers: {accept: 'text/html'}});
      if (r.ok) html = (await r.text()).slice(0, 300000);
    } catch (e) {}
    out.push(html);
  }
  return out;
}
"""


async def _rellenar_imagenes_page(page, prods):
    faltan = _sin_imagen(prods)
    if not faltan:
        return prods
    try:
        htmls = await page.evaluate(_JS_FICHAS, [[p["url"] for p in faltan]])
    except Exception:
        return prods
    for p, html in zip(faltan, htmls or []):
        p["imagen"] = _imagen_de_ficha(html, _articulo_de_url(p["url"]))
    return prods


async def extract_products(page):
    """Lo llama el worker de KSD sobre la pagina de categoria ya cargada."""
    try:
        html = await page.content()
    except Exception:
        html = ""
    pt = _taxonomy_id(html)
    if pt:
        try:
            hits = await page.evaluate(_JS, [pt, ALGOLIA_INDEX, ALGOLIA_APP,
                                             ALGOLIA_HOST, ALGOLIA_AGENT,
                                             HITS_PER_PAGE, MAX_PAGES])
            prods = _map_hits(hits)
            if prods:
                return await _rellenar_imagenes_page(page, prods)
        except Exception:
            pass
    return _parse_dom(html)


async def discover_listing_urls(page, cat_url):
    """La web no pagina por querystring (scroll infinito sobre Algolia): la
    propia URL de categoria ya da todo el catalogo via el parametro `page` de
    la consulta. Se devuelven ademas las subcategorias del mismo arbol."""
    urls = [cat_url]
    try:
        html = await page.content()
    except Exception:
        return urls
    base_path = urlparse(cat_url).path.rstrip("/")
    soup = BeautifulSoup(html, "lxml")
    for a in soup.select("a[href]"):
        href = a.get("href") or ""
        if not href.startswith("/") or "/product/" in href:
            continue
        p = href.split("?")[0].rstrip("/")
        if p.startswith(base_path + "/") and p.count("/") == base_path.count("/") + 1:
            full = urljoin(BASE, p)
            if full not in urls:
                urls.append(full)
    return urls[:30]


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(url), ensure_ascii=False))
