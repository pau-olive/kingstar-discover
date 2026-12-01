# requirements: httpx
# tier: 3
# domain: elcorteingles.es
# fuente: API interna firefly/vuestore (/api/firefly/vuestore/products_list/<path>/<pag>/)
#         con respaldo en el estado SSR window.__MOONSHINE_STATE__ de la propia pagina.
#
# elcorteingles.es pertenece al grupo El Corte Ingles: misma plataforma (firefly/vuestore
# + Akamai) que elcorteingles.es / primeriti.es, asi que el parser es el mismo y
# solo cambia BASE. El 403 que la tenia descartada era por cabeceras pobres: con
# cabeceras de navegador completas httpx devuelve 200 tanto en el HTML como en la
# API interna, por eso es tier3 y NO necesita navegador.
#
# PRECIO (comprobado abriendo la ficha, no por intuicion):
#   _my_colors[].variants[].sale_price  -> PRECIO DE VENTA  <- es el que se emite
#   _my_colors[].variants[].price       -> precio original / tachado  (NO se emite)
#   price_specification.minimum_prices[].total_price -> otro numero distinto (en
#       A55025505 decia 509,15 cuando el de venta eran 495,01). NO se usa.
#   provider_sale_price -> precio de proveedor. NO se usa.
# # Verificacion (02/10/2026) producto A55025505 — API sale_price=495.01, price=799;
# la ficha pinta literalmente "Precio de venta 495,01 €" / "Precio original 799 €"
# y su JSON-LD da offers.price=495.01 con StrikethroughPrice=799.
#   listado 495,01 €  <->  ficha 495,01 €
#   https://www.elcorteingles.es/electrodomesticos/A55025505-4242005502493-pr-lavadora-bosch-10-kg-1400-rpm-serie-6-wgg254zees-blanco/
#
# EAN: variants[].gtin es un GTIN real, pero en ropa/calzado cada TALLA tiene el
# suyo, y el precio es del producto, no de esa talla. Solo se emite `ean` cuando
# el producto tiene exactamente un color y una variante y sin rango de precio.
# Siempre se valida el digito de control GS1 y se descartan prefijos de
# circulacion restringida (02/04/20-29), que son codigos internos de tienda.
import json
import re
import sys
from urllib.parse import urlsplit, urlunsplit, urljoin

import httpx

BASE = "https://www.elcorteingles.es"
MAX_PAGES = 8
API_TPL = "{base}/api/firefly/vuestore/products_list/{path}/{page}/?showDimensions=none"

# Cabeceras de navegador COMPLETAS: sin Sec-Fetch-*/sec-ch-ua/Upgrade-Insecure-Requests
# Akamai responde 403.
HEADERS_DOC = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
    "Accept-Language": "es-ES,es;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "Cache-Control": "max-age=0",
    "sec-ch-ua": '"Chromium";v="140", "Not=A?Brand";v="24", "Google Chrome";v="140"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Priority": "u=0, i",
}


def _headers_api(referer):
    """Mismas cabeceras pero de XHR del mismo host (si no, la API da 403)."""
    h = {k: v for k, v in HEADERS_DOC.items()
         if k not in ("Upgrade-Insecure-Requests", "Sec-Fetch-User", "Cache-Control")}
    h.update({
        "Accept": "application/json, text/plain, */*",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
        "Referer": referer,
        "Priority": "u=1, i",
    })
    return h


# ---------------------------------------------------------------- EAN (GS1)
# Logica copiada de backend/app/ean_utils.py (no se importa: el script se
# ejecuta con exec() dentro del worker y no tiene el modulo disponible).
_PREFIJOS_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                          "25", "26", "27", "28", "29")
_LONGITUDES_VALIDAS = (8, 12, 13, 14)


def _ean_valido(valor):
    """Devuelve el GTIN-8/13/14 utilizable, o None si el codigo no identifica nada."""
    c = "".join(ch for ch in str(valor or "") if ch.isdigit())
    if len(c) not in _LONGITUDES_VALIDAS or set(c) == {"0"}:
        return None
    digitos = [int(x) for x in c]
    cuerpo = digitos[:-1][::-1]
    suma = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(cuerpo))
    if (10 - suma % 10) % 10 != digitos[-1]:
        return None
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _PREFIJOS_RESTRINGIDOS:
        return None
    return c


# ---------------------------------------------------------------- utilidades
def _money(value):
    """495.01 -> '495,01 €'   |   799 -> '799 €'  (como lo pinta la web).
    Sin separador de miles: '1079,99 €' no deja dudas al normalizador."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    if abs(v - round(v)) < 0.005:
        return f"{int(round(v))} €"
    return f"{v:.2f}".replace(".", ",") + " €"


def _clean_url(url, base_url):
    """URL absoluta y sin querystring: _base_url trae ?parentCategoryId=... que
    no hace falta (la ficha responde 200 sin el) y ensuciaria el deduplicado."""
    if not url:
        return base_url
    parts = urlsplit(urljoin(BASE + "/", url))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _img(color, prod):
    for cand in (color.get("all_images") or []):
        if not isinstance(cand, dict):
            continue
        src = cand.get("default_source") or (cand.get("sources") or {}).get("medium") \
            or (cand.get("sources") or {}).get("big")
        if src:
            return src
    img = color.get("image")
    if isinstance(img, str) and img:
        return img
    for cand in (prod.get("image"), prod.get("default_image")):
        if isinstance(cand, dict):
            src = cand.get("default_source") or (cand.get("sources") or {}).get("medium")
            # default_image suele ser el placeholder no-image.png
            if src and "no-image" not in src:
                return src
    return ""


def _api_url(url):
    """URL de categoria -> (url de la API, nº de pagina).
    La paginacion de la web es /<path>/<N>/ (comprobado: /lavadoras/2/ responde
    _current=2 y no repite ningun producto de la 1)."""
    parts = urlsplit(url)
    segs = [s for s in parts.path.split("/") if s]
    page = "1"
    if len(segs) >= 2 and segs[-1].isdigit() and len(segs[-1]) <= 4:
        page = str(int(segs[-1]) or 1)
        segs = segs[:-1]
    base = f"{parts.scheme or 'https'}://{parts.netloc}" if parts.netloc else BASE
    return API_TPL.format(base=base, path="/".join(segs), page=page), int(page)


# ---------------------------------------------------------------- parser unico
def _parse_api(payload, base_url):
    """payload = respuesta de products_list (o el nodo con products+pagination
    del estado SSR). Devuelve la lista de productos del contrato KSD."""
    if isinstance(payload, (str, bytes)):
        payload = json.loads(payload)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    out, vistos = [], set()

    for prod in (data.get("products") or []):
        if not isinstance(prod, dict):
            continue
        colores = [c for c in (prod.get("_my_colors") or []) if isinstance(c, dict)]
        # los colores agotados no marcan el precio; si no queda ninguno, se usan todos
        disponibles = [c for c in colores if not c.get("not_available")] or colores
        if not disponibles:
            continue

        precios, variantes = [], []
        for col in disponibles:
            for var in (col.get("variants") or []):
                if not isinstance(var, dict):
                    continue
                variantes.append((col, var))
                val = var.get("sale_price")
                if val is None:          # sin rebaja no siempre viene sale_price
                    val = var.get("price")
                try:
                    val = float(val)
                except (TypeError, ValueError):
                    continue
                if val > 0:
                    precios.append(val)
        if not precios:
            continue
        # rango de precio entre variantes -> el minimo, y sin ean
        precio = _money(min(precios))
        if not precio:
            continue

        unico = (len(disponibles) == 1 and len(variantes) == 1
                 and len(set(precios)) == 1
                 and not any(c.get("hasPriceRange") for c in disponibles)
                 and not prod.get("_is_collection"))

        ean = None
        if unico:
            var = variantes[0][1]
            canon = prod.get("_canonical")
            for cand in (var.get("gtin"),
                         (prod.get("_single_sku") or {}).get("gtin"),
                         canon.get("gtin") if isinstance(canon, dict) else None):
                ean = _ean_valido(cand)
                if ean:
                    break

        # nombre completo: `title` del producto (no el h2 del DOM, que se trunca).
        # `_my_colors[].title` es el COLOR, no el nombre: no sirve.
        nombre = (prod.get("title") or "").strip()
        if not nombre and variantes:
            nombre = (variantes[0][1].get("_computed_title") or "").strip()
        marca = (prod.get("brand") or {}).get("name") if isinstance(prod.get("brand"), dict) else ""
        marca = (marca or "").strip()
        if marca and marca.lower() not in nombre.lower():
            nombre = f"{marca} {nombre}".strip()
        if not nombre:
            continue

        canon = prod.get("_canonical")
        href = prod.get("_base_url") or (canon.get("url") if isinstance(canon, dict) else canon)
        url = _clean_url(href, base_url)
        if url in vistos:
            continue
        vistos.add(url)

        item = {"nombre": nombre, "precio": precio,
                "imagen": _img(disponibles[0], prod), "url": url}
        if ean:
            item["ean"] = ean
        out.append(item)
    return out


_STATE_MARKER = "window.__MOONSHINE_STATE__"


def _state_from_html(html):
    """Extrae el objeto JS window.__MOONSHINE_STATE__ (el SSR de la pagina trae
    los mismos `products` y `pagination` que la API). Respaldo sin red."""
    i = html.find(_STATE_MARKER)
    if i < 0:
        return None
    i = html.find("{", i)
    if i < 0:
        return None
    depth, en_cadena, escapa = 0, False, False
    for k in range(i, len(html)):
        ch = html[k]
        if en_cadena:
            if escapa:
                escapa = False
            elif ch == "\\":
                escapa = True
            elif ch == '"':
                en_cadena = False
            continue
        if ch == '"':
            en_cadena = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(html[i:k + 1])
                except ValueError:
                    return None
    return None


def _listado_del_estado(state):
    """Busca el nodo con products+pagination dentro del estado SSR."""
    pila = [state]
    while pila:
        nodo = pila.pop()
        if isinstance(nodo, dict):
            if isinstance(nodo.get("products"), list) and isinstance(nodo.get("pagination"), dict):
                return nodo
            pila.extend(nodo.values())
        elif isinstance(nodo, list):
            pila.extend(nodo)
    return None


def _pages_from_total(cat_url, total):
    """_total de `pagination` es el nº de paginas. /<path>/<N>/ es la URL de cada una."""
    parts = urlsplit(cat_url)
    segs = [s for s in parts.path.split("/") if s]
    if len(segs) >= 2 and segs[-1].isdigit() and len(segs[-1]) <= 4:
        segs = segs[:-1]
    path = "/".join(segs)
    urls = []
    for n in range(2, min(int(total or 1), MAX_PAGES) + 1):
        urls.append(urlunsplit((parts.scheme or "https", parts.netloc or urlsplit(BASE).netloc,
                                f"/{path}/{n}/", "", "")))
    return urls


# ---------------------------------------------------------------- puntos de entrada
async def _api_json_en_navegador(page, api_url):
    """Llama a la API desde dentro del navegador para reutilizar su sesion y las
    cookies de Akamai. NUNCA cierra la page."""
    return await page.evaluate(
        "async u => (await fetch(u, {headers: {'Accept': 'application/json, text/plain, */*'},"
        " credentials: 'same-origin'})).text()", api_url)


async def extract_products(page):          # <- lo llama el worker de KSD
    api_url, npag = _api_url(page.url)
    # 1) el estado SSR de la pagina ya cargada: dato fresco y cero peticiones
    try:
        html = await page.content()
        nodo = _listado_del_estado(_state_from_html(html) or {})
        if nodo and str((nodo.get("pagination") or {}).get("_current", npag)) == str(npag):
            prods = _parse_api(nodo, page.url)
            if prods:
                return prods
    except Exception:
        pass
    # 2) la API interna, desde el propio navegador
    try:
        raw = await _api_json_en_navegador(page, api_url)
        prods = _parse_api(raw, page.url)
        if prods:
            return prods
    except Exception:
        pass
    return []          # sin dato fresco: lista vacia, jamas un precio inventado


async def discover_listing_urls(page, cat_url):   # <- fase DISCOVER (paginacion)
    total = 1
    try:
        html = await page.content()
        nodo = _listado_del_estado(_state_from_html(html) or {})
        if nodo:
            total = (nodo.get("pagination") or {}).get("_total") or 1
    except Exception:
        pass
    if total <= 1:
        try:
            api_url, _ = _api_url(cat_url)
            data = json.loads(await _api_json_en_navegador(page, api_url)).get("data") or {}
            total = (data.get("pagination") or {}).get("_total") or 1
        except Exception:
            total = 1
    return [cat_url] + _pages_from_total(cat_url, total)


def scrape(url):                           # <- para probar y para standalone
    api_url, _ = _api_url(url)
    with httpx.Client(follow_redirects=True, timeout=30) as cli:
        r = cli.get(api_url, headers=_headers_api(url))
        if r.status_code == 200:
            try:
                prods = _parse_api(r.json(), url)
                if prods:
                    return prods
            except ValueError:
                pass
        # respaldo: el HTML de la categoria trae el mismo listado en el SSR
        r = cli.get(url, headers=HEADERS_DOC)
        r.raise_for_status()
        nodo = _listado_del_estado(_state_from_html(r.text) or {})
        return _parse_api(nodo, url) if nodo else []


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else "https://www.elcorteingles.es/electrodomesticos/lavadoras/"
    print(json.dumps(scrape(url), ensure_ascii=False))
