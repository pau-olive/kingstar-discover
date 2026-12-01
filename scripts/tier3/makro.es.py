# requirements: httpx
# tier: 3
# domain: makro.es
"""
Script de scraping para makro.es (tienda online: tienda.makro.es).

Medido el 2026-10-02 desde este servidor, misma IP, SIN proxy:

    httpx sobre www.makro.es/ ................................ 403 (Akamai Bot Manager)
    httpx sobre tienda.makro.es/shop/... (HTML) .............. reta / sin precios en el DOM
    httpx sobre la API interna de catalogo .................... 200  ← via buena
    Chrome real con pantalla (Xvfb) ........................... 200, pero el DOM NO trae precios

O sea: el HTML de categoria de tienda.makro.es se pinta en cliente y **no contiene
ningun precio** (comprobado: 0 coincidencias de `\\d,\\d\\d €` en 1,1 MB de DOM
renderizado). La fuente real son dos endpoints internos que SI responden a httpx:

  1) listado  GET https://tienda.makro.es/searchdiscover/articlesearch/search
                  ?storeId=00001&language=es-ES&country=ES&query=*&rows=24&page=N
                  &filter=category%3A<path de la categoria>
     -> {"amount","totalPages","resultIds":[...],"results":{id:{price,...}}}
  2) ficha    GET https://tienda.makro.es/evaluate.article.v1/betty-variants
                  ?storeIds=00001&ids=<id>&ids=<id>...&country=ES&locale=es-ES
     -> nombre, marca, imagen, GTIN y el bloque de precios completo

** makro.es NO es makro.pt. ** makro.pt se descarto el 2026-10-01 porque los precios
exigian cuenta de socio (`sellingPriceInfo: null` incluso en la API). En makro.es,
de forma ANONIMA (sin cookies, sin login, sin registrarse), la API devuelve el bloque
de precios entero. Verificado con BTY-X223999:
    sellingPriceInfo = {netPrice: 4.19, grossPrice: 4.61, shelfPrice: 4.45,
                        vatPercent: 0.1, priceHiddenReason: null, valid: true}

PRECIO QUE SE EMITE: `stores.00001.sellingPriceInfo.grossPrice` = precio de venta
CON IVA. Razon y descartes (verificado contra la ficha
https://tienda.makro.es/shop/pv/BTY-X223999/0032/0021 , articulo en "Oferta"):

    ficha: 4,19 €  (grande)            = netPrice  / basePrice / listNetPrice
           4,45 € (neto)               = shelfPrice   <- precio NETO de tarifa (el tachado)
           4,61 € / kg IVA/IGIC incl.  = grossPrice   <- ESTE se emite
    y la API de listado (`results[id].price`) devuelve **4.45**, o sea el
    precio de tarifa TACHADO, no el de oferta: por eso el precio NUNCA se coge
    del endpoint de listado, solo de `betty-variants`.

Makro es mayorista y pinta el neto en grande, pero KSD compara contra precios de
consumidor (con IVA), asi que se emite el bruto de la oferta (netPrice * (1+vatPercent)
ya calculado por la propia API). Se descartan a proposito:
  * `netPrice`/`basePrice`/`listNetPrice`  -> sin IVA
  * `shelfPrice`                           -> tarifa neta sin la oferta (el tachado)
  * `averagePerUnit.*` y `basePriceData.pricePerUnit.*` -> precio por kg/litro
    (la trampa del €/kg: en este articulo 11,01 €/kg frente a 4,61 € de precio)
  * `customerIndividualPrice`              -> precio negociado de un cliente (null en anonimo)

ARTICULOS AL PESO: los que traen `isWeightArticle == "WEIGHT"` publican el precio
POR KILO, no por pieza (la pieza es "aprox. 2,39 KG"). Emitirlos seria exactamente
la trampa del precio por unidad de medida, asi que **se descartan**.

EAN: `bundles.*.gtins[].number`. Se emite solo el GTIN-13 (o UPC-12 normalizado a 13)
con digito de control correcto; se descartan los de 14 digitos, que son el GTIN de la
caja/pale, y los prefijos de circulacion restringida (02, 04, 20-29), que son codigos
internos de balanza. Ademas solo se emite cuando el articulo tiene **un unico**
GTIN-13 valido: 30 de 50 articulos medidos traian entre 2 y 10 (cosechas o
proveedores distintos bajo el mismo articulo Makro) y elegir uno al azar provoca
un match falso. Nunca se emite `asin`.

VERIFICACION DE PRECIO (2026-10-02, articulo REBAJADO):
  listado/script -> 1,44 €
  ficha https://tienda.makro.es/shop/pv/BTY-X168312/0032/0021 (BATUTA vino tinto roble 75cl):
      1,19 €                  <- neto de oferta (lo que pinta en grande)
      1,49 € (neto)           <- neto de tarifa, TACHADO
      1,44 € IVA/IGIC incl.   <- coincide con lo que emite el script
      1,59 € / 1 lt (net)     <- precio por litro, la trampa que se descarta
      1,73 € desde 30+        <- precio escalonado por cantidad, tambien descartado
  Tambien verificado antes con BTY-X223999 (4,19 / 4,45 neto tachado / 4,61 con IVA).

PAGINACION: `page=N` sobre el endpoint de listado, con `totalPages` en la respuesta.
Verificado que NO solapa: page=1 y page=2 de alimentacion-general/bebidas/vinos
devuelven conjuntos de `resultIds` disjuntos.
"""
import asyncio
import json
import re
import sys
from urllib.parse import quote, unquote, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx

BASE = "https://tienda.makro.es"
STORE_ID = "00001"
COUNTRY = "ES"
LOCALE = "es-ES"
ROWS = 24
MAX_PAGES = 8
SCRAPE_PAGES = 2          # en prueba/standalone: 2 paginas como mucho

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": _UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "es-ES,es;q=0.9",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
    "sec-ch-ua": '"Chromium";v="140", "Not=A?Brand";v="24", "Google Chrome";v="140"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Referer": BASE + "/shop",
}

_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24", "25", "26", "27", "28", "29")


# ------------------------------------------------------------------ utilidades

def _checksum_ok(code):
    d = [int(c) for c in code]
    cuerpo = d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == d[-1]


def _ean(valor):
    """GTIN-13 utilizable, o '' . Descarta el GTIN-14 de caja y los prefijos internos."""
    c = re.sub(r"\D", "", str(valor or ""))
    if len(c) == 12:
        c = "0" + c
    if len(c) != 13 or set(c) == {"0"}:
        return ""
    if c[:2] in _RESTRINGIDOS:
        return ""
    return c if _checksum_ok(c) else ""


def _mejor_ean(gtins):
    """Solo si el articulo tiene UN unico GTIN-13 valido.

    Medido sobre 50 articulos de 2 categorias: 18 traen un solo GTIN-13, pero 30
    traen entre 2 y 10 (cosechas/proveedores distintos bajo el mismo articulo
    Makro). Con varios no se sabe cual es el que esta en el estante, y un EAN
    equivocado provoca un match falso contra Amazon: en ese caso no se emite.
    """
    validos = set()
    for g in gtins or []:
        e = _ean(g.get("number") if isinstance(g, dict) else g)
        if e:
            validos.add(e)
    return validos.pop() if len(validos) == 1 else ""


def _fmt(valor):
    """4.61 -> '4,61 €'. None / <= 0 -> ''."""
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    return ("%.2f" % v).replace(".", ",") + " €"


def _cat_filter(url):
    """URL de categoria -> valor del filtro 'category:<path>'.

    /shop/category/frescos/carne                      -> frescos/carne
    /shop/category/alimentaci%C3%B3n-general/bebidas   -> alimentación-general/bebidas
    """
    path = unquote(urlsplit(url or "").path or "")
    m = re.search(r"/shop/category/(.+?)/?$", path)
    return m.group(1) if m else ""


def _page_of(url):
    q = dict(parse_qsl(urlsplit(url or "").query))
    try:
        n = int(q.get("page") or 1)
    except ValueError:
        n = 1
    return max(1, n)


def _with_page(url, n):
    parts = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "page"]
    if n > 1:
        q.append(("page", str(n)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


# ------------------------------------------------------------- API interna

def _search(client, cat, page):
    url = (f"{BASE}/searchdiscover/articlesearch/search?storeId={STORE_ID}"
           f"&language={LOCALE}&country={COUNTRY}&query=*&rows={ROWS}&page={page}"
           f"&filter={quote('category:' + cat, safe='')}&facets=false&categories=false")
    r = client.get(url, timeout=30)
    if r.status_code != 200:
        return [], 0
    try:
        d = r.json()
    except Exception:
        return [], 0
    ids = [i for i in (d.get("resultIds") or []) if isinstance(i, str)]
    try:
        total = int(d.get("totalPages") or 0)
    except (TypeError, ValueError):
        total = 0
    return ids, total


def _variants(client, ids):
    if not ids:
        return {}
    qs = "&".join("ids=" + quote(i, safe="") for i in ids)
    url = (f"{BASE}/evaluate.article.v1/betty-variants?storeIds={STORE_ID}&{qs}"
           f"&country={COUNTRY}&locale={LOCALE}")
    r = client.get(url, timeout=45)
    if r.status_code != 200:
        return {}
    try:
        return (r.json() or {}).get("result") or {}
    except Exception:
        return {}


def _productos_de(result):
    """result de betty-variants -> lista de productos del contrato KSD."""
    out = []
    for art_no, art in (result or {}).items():
        if not isinstance(art, dict):
            continue
        for var_no, var in (art.get("variants") or {}).items():
            if not isinstance(var, dict):
                continue
            for bun_no, b in (var.get("bundles") or {}).items():
                if not isinstance(b, dict):
                    continue
                if b.get("anonymousVisible") is False:
                    continue
                # Articulos al peso: el precio es POR KILO, no por pieza -> fuera.
                if str(b.get("isWeightArticle") or "").upper() == "WEIGHT":
                    continue
                store = (b.get("stores") or {}).get(STORE_ID) or {}
                spi = store.get("sellingPriceInfo") or {}
                if not spi or spi.get("valid") is False or spi.get("priceHiddenReason"):
                    continue
                precio = _fmt(spi.get("grossPrice"))
                if not precio:
                    continue
                nombre = re.sub(r"\s+", " ", str(b.get("description")
                                                or var.get("description") or "")).strip()
                if not nombre:
                    continue
                marca = ((b.get("brandInfo") or {}).get("displayBrandName")
                         or b.get("brandName") or "")
                marca = re.sub(r"\s+", " ", str(marca)).strip()
                if marca and marca.lower() not in nombre.lower():
                    nombre = f"{marca} {nombre}"
                imagen = (b.get("imageUrlL") or b.get("imageUrl") or "").strip()
                if imagen.startswith("//"):
                    imagen = "https:" + imagen
                url = f"{BASE}/shop/pv/{art_no}/{var_no}/{bun_no}"
                prod = {"nombre": nombre, "precio": precio, "imagen": imagen, "url": url}
                ean = _mejor_ean(b.get("gtins") or b.get("eanNumber"))
                if ean:
                    prod["ean"] = ean
                out.append(prod)
    return out


def _cliente():
    return httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30)


def _una_pagina(client, cat, page):
    ids, total = _search(client, cat, page)
    if not ids:
        return [], total
    return _productos_de(_variants(client, ids)), total


# ------------------------------------------------- puntos de entrada del contrato

async def extract_products(page):
    """Lo llama el worker de KSD sobre la pagina ya cargada. NUNCA cierra `page`.

    El DOM de makro no trae precios, asi que se resuelve por la API interna usando
    la categoria (y el `?page=`) de la URL en la que esta el worker. Si no se puede
    sacar dato FRESCO, devuelve lista vacia: nunca un precio cacheado.
    """
    try:
        url = page.url or ""
    except Exception:
        url = ""
    cat = _cat_filter(url)
    if not cat:
        return []
    n = _page_of(url)

    def _work():
        with _cliente() as c:
            prods, _ = _una_pagina(c, cat, n)
            return prods

    try:
        return await asyncio.get_running_loop().run_in_executor(None, _work)
    except Exception:
        return []


async def discover_listing_urls(page, cat_url):
    """Paginacion por `?page=N` sobre la URL de categoria (tope MAX_PAGES)."""
    cat = _cat_filter(cat_url)
    urls = [_with_page(cat_url, 1)]
    if not cat:
        return urls

    def _work():
        with _cliente() as c:
            return _search(c, cat, 1)[1]

    try:
        total = await asyncio.get_running_loop().run_in_executor(None, _work)
    except Exception:
        total = 0
    for n in range(2, min(int(total or 1), MAX_PAGES) + 1):
        urls.append(_with_page(cat_url, n))
    return urls


def scrape(url):
    """Camino de prueba / standalone: httpx puro contra la API interna."""
    cat = _cat_filter(url)
    if not cat:
        return []
    inicio = _page_of(url)
    tiene_pag = "page=" in (urlsplit(url).query or "")
    todos, vistos = [], set()
    with _cliente() as c:
        paginas = [inicio] if tiene_pag else list(range(1, SCRAPE_PAGES + 1))
        for i, n in enumerate(paginas):
            if i:
                import time
                time.sleep(1.2)          # <= 1 peticion/segundo por dominio
            lote, total = _una_pagina(c, cat, n)
            nuevos = [p for p in lote if p["url"] not in vistos]
            for p in nuevos:
                vistos.add(p["url"])
            todos.extend(nuevos)
            if not nuevos or (total and n >= total):
                break
    return todos


if __name__ == "__main__":
    urls = sys.argv[1:] or [BASE + "/shop/category/alimentaci%C3%B3n-general/bebidas/vinos"]
    todos = []
    for u in urls:
        todos.extend(scrape(u))
    print(json.dumps(todos, ensure_ascii=False))
