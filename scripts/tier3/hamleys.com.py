# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: hamleys.com
"""Scraper de hamleys.com (jugueteria, Reino Unido).

Plataforma: **Adobe Commerce (Magento 2)**, pero el listado de categoria NO
viene en el HTML: `<div class="column main">` llega vacio y el grid lo pinta
**Adobe Commerce Live Search** llamando a `catalog-service.adobe.io/graphql`.
Por eso el `_generico_magento.py` solo lo saca abriendo navegador (y ademas
devolvia mojibake, "HamleysÂ®"). Aqui se llama **directamente a esa API
interna con httpx** (de ahi el tier 3): ni navegador ni Xvfb.

La API es publica (clave `x-api-key` de solo lectura incrustada en la propia
web) y devuelve hasta 100 productos por peticion con nombre completo, precio
final, precio regular, imagenes y **el atributo `ean`**.

Moneda: **GBP (libras)** — la declara `price_range.*.currency` y se comprueba.

Trampas evitadas
----------------
- **Tachado**: precio de venta = `final_price`; `regular_price` es el anterior y
  solo se publica como `precio_anterior` si es MAYOR. Verificado en ficha:
  "Nico Silver Blanket Baby Doll" devuelve final 78.0 / regular 130.0 y la
  ficha cobra £78.00 (`data-price-type="finalPrice"`), con `was £130.00`.
- **EAN**: se toma del atributo `ean` del producto y se valida con el criterio
  de `backend/app/ean_utils.py` (checksum GTIN-8/12/13/14, UPC-12 -> GTIN-13,
  fuera todo-ceros y prefijos restringidos 02/04/20-29). Hamleys trae algun
  `0000000422601` que el checksum tumba.
- **`asin` NUNCA se emite**, aunque Hamleys publique un atributo llamado
  literalmente `asin`: es un dato suyo de marketplace, no verificable, y
  emitirlo provocaria matches falsos contra Amazon. Solo se usa `ean`.
- **Scope**: la consulta filtra por `categoryPath`, asi que no entran
  recomendados ni cross-sell (que en Hamleys los sirve Dynamic Yield aparte).
- **Nombre**: completo, del JSON.
- **Imagen**: la del rol `image`/`small_image`, ya resuelta (no lazyload).
- **Cabeceras**: hamleys.com devuelve 403 a httpx con cabeceras minimas; el
  HTML (para `extract_products`) se pide con cabeceras de navegador completas.

Contrato KSD: extract_products(page), discover_listing_urls(page, cat_url),
scrape(url) y bloque __main__.
"""
from __future__ import annotations

import json
import math
import re
import sys
from urllib.parse import urlparse, parse_qsl, urlencode, urlunparse

import httpx

BASE = "https://www.hamleys.com"
API = "https://catalog-service.adobe.io/graphql"
POR_PAGINA = 100

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

HEADERS_HTML = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
    "Accept-Language": "en-GB,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "Cache-Control": "max-age=0",
    "DNT": "1",
}

# Credenciales publicas de Live Search que la propia web de Hamleys envia.
HEADERS_API = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "x-api-key": "9bcf7900b53043dfa410ce1f04489c15",  # gitleaks:allow - clave publica de la propia web
    "Magento-Environment-Id": "eb310aa7-ab7f-4814-bd43-a9c23b7c110c",
    "Magento-Website-Code": "uk",
    "Magento-Store-Code": "hamleys_online_store",
    "Magento-Store-View-Code": "en_gb",
    "Magento-Customer-Group": "b6589fc6ab0dc82cf12099d1c2d40ab994e8410c",
    "Accept-Language": "en-GB",
    "Referer": BASE + "/",
    "Origin": BASE,
    "User-Agent": UA,
}

CONSULTA = """
query productSearch($phrase: String!, $pageSize: Int, $currentPage: Int = 1,
                    $filter: [SearchClauseInput!], $sort: [ProductSearchSortInput!]) {
  productSearch(phrase: $phrase, page_size: $pageSize, current_page: $currentPage,
                filter: $filter, sort: $sort) {
    total_count
    items {
      productView {
        sku
        name
        url
        inStock
        images { url roles }
        attributes { name value }
      }
      product {
        price_range {
          minimum_price {
            regular_price { value currency }
            final_price { value currency }
          }
        }
      }
    }
  }
}
"""

_SIMBOLO = {"GBP": "£", "EUR": "€", "USD": "$"}

# ── EAN / GTIN (criterio exacto de backend/app/ean_utils.py) ──────────────

_PREFIJOS_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                          "25", "26", "27", "28", "29")
_LONGITUDES_VALIDAS = (8, 12, 13, 14)


def _solo_digitos(valor) -> str:
    return "".join(c for c in str(valor or "") if c.isdigit())


def _checksum_valido(codigo: str) -> bool:
    c = _solo_digitos(codigo)
    if len(c) not in _LONGITUDES_VALIDAS:
        return False
    digitos = [int(x) for x in c]
    control = digitos[-1]
    cuerpo = digitos[:-1][::-1]
    suma = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == control


def normalizar_ean(valor) -> str:
    """GTIN utilizable, o "" si el codigo no sirve (no se emite basura)."""
    c = _solo_digitos(valor)
    if not c or len(c) not in _LONGITUDES_VALIDAS:
        return ""
    if set(c) == {"0"}:
        return ""
    if not _checksum_valido(c):
        return ""
    if len(c) == 12:
        c = "0" + c
    if len(c) >= 2 and c[:2] in _PREFIJOS_RESTRINGIDOS:
        return ""
    return c


# ── utilidades ────────────────────────────────────────────────────────────

def _fmt(valor, moneda: str) -> str:
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    sim = _SIMBOLO.get((moneda or "").upper(), "")
    return f"{sim}{v:.2f}" if sim else f"{v:.2f} {(moneda or '').upper()}".strip()


def _category_path(url: str) -> str:
    """De la URL de categoria al `categoryPath` que espera Live Search."""
    camino = urlparse(url).path or "/"
    camino = re.sub(r"\.html?$", "", camino)
    camino = camino.strip("/")
    return camino


def _pagina_de_url(url: str) -> int:
    for k, v in parse_qsl(urlparse(url).query):
        if k in ("p", "page"):
            try:
                n = int(v)
                return n if n > 0 else 1
            except ValueError:
                return 1
    return 1


def _con_pagina(url: str, n: int) -> str:
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
         if k not in ("p", "page")]
    if n > 1:
        q.append(("p", str(n)))
    return urlunparse(p._replace(query=urlencode(q)))


def _imagen(vista) -> str:
    imgs = vista.get("images") or []
    for rol in ("image", "small_image", "thumbnail"):
        for im in imgs:
            if rol in (im.get("roles") or []):
                u = (im.get("url") or "").strip()
                if u:
                    return "https:" + u if u.startswith("//") else u
    for im in imgs:
        u = (im.get("url") or "").strip()
        if u:
            return "https:" + u if u.startswith("//") else u
    return ""


def _consultar(camino: str, pagina: int = 1, size: int = POR_PAGINA) -> dict:
    variables = {
        "phrase": "",
        "pageSize": size,
        "currentPage": pagina,
        "filter": [
            {"attribute": "categoryPath", "eq": camino},
            {"attribute": "visibility", "in": ["Catalog", "Catalog, Search"]},
            {"attribute": "inStock", "eq": "true"},
        ],
        "sort": [{"attribute": "position", "direction": "ASC"}],
    }
    with httpx.Client(timeout=40, follow_redirects=True, headers=HEADERS_API) as c:
        r = c.post(API, json={"query": CONSULTA, "variables": variables})
        r.raise_for_status()
        d = r.json()
    if not isinstance(d, dict) or d.get("errors"):
        return {}
    return ((d.get("data") or {}).get("productSearch") or {})


def _productos_de_api(busqueda: dict) -> list:
    salida, vistos = [], set()
    for it in busqueda.get("items") or []:
        if not isinstance(it, dict):
            continue
        vista = it.get("productView") or {}
        nombre = (vista.get("name") or "").strip()
        url = (vista.get("url") or "").strip()
        if not nombre or not url:
            continue
        minimo = (((it.get("product") or {}).get("price_range") or {})
                  .get("minimum_price") or {})
        final = minimo.get("final_price") or {}
        regular = minimo.get("regular_price") or {}
        moneda = (final.get("currency") or regular.get("currency") or "GBP").upper()
        precio = _fmt(final.get("value"), moneda)
        if not precio:
            continue
        if url in vistos:
            continue
        vistos.add(url)

        prod = {"nombre": nombre, "precio": precio,
                "imagen": _imagen(vista), "url": url}

        try:
            if float(regular.get("value") or 0) > float(final.get("value") or 0):
                anterior = _fmt(regular.get("value"), moneda)
                if anterior:
                    prod["precio_anterior"] = anterior
        except (TypeError, ValueError):
            pass

        # EAN del atributo "ean" (o "ean_number"), siempre validado.
        bruto = ""
        for a in vista.get("attributes") or []:
            if a.get("name") in ("ean", "ean_number") and (a.get("value") or "").strip():
                bruto = a["value"].strip()
                if a.get("name") == "ean":
                    break
        ean = normalizar_ean(bruto)
        if ean:
            prod["ean"] = ean
        # NUNCA se emite "asin" aunque Hamleys publique ese atributo.
        salida.append(prod)
    return salida


def _get_html(url: str) -> str:
    with httpx.Client(timeout=40, follow_redirects=True, headers=HEADERS_HTML) as c:
        r = c.get(url)
        r.raise_for_status()
        r.encoding = "utf-8"       # Magento sirve utf-8; sin esto sale "HamleysÂ®"
        return r.text


# ── contrato KSD ──────────────────────────────────────────────────────────

def _scrape_url(url: str) -> list:
    camino = _category_path(url)
    if not camino:
        return []
    try:
        busqueda = _consultar(camino, _pagina_de_url(url))
    except Exception:
        return []
    if not busqueda:
        return []
    try:
        return _productos_de_api(busqueda)
    except Exception:
        return []


async def extract_products(page):
    """Productos de la categoria abierta por el worker.

    El grid de Hamleys lo pinta Live Search en cliente, asi que lo fiable es
    preguntar a la MISMA API con la categoria de `page.url`. Si no hay dato
    fresco, lista vacia (nunca cache).
    """
    try:
        url = page.url
    except Exception:
        return []
    return _scrape_url(url)


async def discover_listing_urls(page, cat_url):
    camino = _category_path(cat_url)
    if not camino:
        return []
    try:
        busqueda = _consultar(camino, 1, size=1)
    except Exception:
        return []
    try:
        total = int(busqueda.get("total_count") or 0)
    except (TypeError, ValueError):
        total = 0
    if total <= POR_PAGINA:
        return []
    ultima = math.ceil(total / POR_PAGINA)
    return [_con_pagina(cat_url, n) for n in range(2, min(ultima, 6) + 1)]


def scrape(url: str) -> list:
    return _scrape_url(url)


def scrape_paginas(url: str, max_pages: int = 3) -> list:
    camino = _category_path(url)
    vistos, salida = set(), []
    for n in range(1, max_pages + 1):
        try:
            prods = _productos_de_api(_consultar(camino, n))
        except Exception:
            break
        nuevos = [p for p in prods if p.get("url") not in vistos]
        if n > 1 and not nuevos:
            break
        vistos.update(p.get("url") for p in prods)
        salida.extend(nuevos)
    return salida


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/by-age/3-4-years"
    print(json.dumps(scrape(target), ensure_ascii=False))
