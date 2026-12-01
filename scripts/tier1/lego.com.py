# requirements: httpx
# tier: 1
# domain: lego.com
"""Scraper de la tienda oficial LEGO (lego.com).

Medido el 2026-10-02 desde este servidor, misma IP, sin proxy:

    httpx sobre /es-es/categories/all-sets ....... 200  ← vía buena, SIN navegador
    (el 403 del barrido previo era del `User-Agent` del barrido, no de la web)

LEGO es fabricante **y** tienda D2C: precio real, carrito propio y stock.
La página es Next.js y trae TODO el listado en `<script id="__NEXT_DATA__">`:

  props.pageProps.__APOLLO_STATE__
      SingleVariantProduct:<set>  → name, productCode, pdpPath, primaryImage,
                                    variant → ProductVariant:<id>
      ProductVariant:<id>         → price.formattedAmount  (precio de VENTA)
                                    listPrice.formattedAmount (PVP / antes)
                                    attributes.onSale

Precio: se usa SIEMPRE `price.formattedAmount`. El JSON-LD `ItemList` de la
misma página trae `offers.price`, pero en LEGO el descuento vive en el Apollo
(`onSale` + `listPrice`), así que el Apollo es la fuente y el JSON-LD el
respaldo. Cuando `listPrice` > `price` se emite aparte en `pvp`, nunca en
`precio` (es el tachado).

`productCode` (p.ej. 72306) es el **número de set** de LEGO: ni GTIN ni ASIN.
No se emite como `ean` ni como `asin` — provocaría matches falsos.

Moneda: la que diga el propio dato (`currencyCode`). Mercado por defecto es-ES
(EUR); si la URL trae otro locale (`/en-gb/`, `/de-de/`…) se respeta y la moneda
cambia con él, por eso se guarda en cada producto.
"""
import json
import re
import sys
from urllib.parse import urljoin, urlparse

import httpx

BASE = "https://www.lego.com"
LOCALE_DEFECTO = "es-es"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36")
_IDIOMAS = {"es-es": "es-ES,es;q=0.9", "en-gb": "en-GB,en;q=0.9",
            "de-de": "de-DE,de;q=0.9", "fr-fr": "fr-FR,fr;q=0.9",
            "it-it": "it-IT,it;q=0.9", "en-us": "en-US,en;q=0.9"}


def _locale(url):
    m = re.search(r"lego\.com/([a-z]{2}-[a-z]{2})(/|$)", url or "")
    return m.group(1) if m else LOCALE_DEFECTO


def _headers(url):
    loc = _locale(url)
    return {"User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": _IDIOMAS.get(loc, "en-US,en;q=0.9")}


def _next_data(html):
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except Exception:
        return None


def _jsonld_itemlist(html):
    """Respaldo: el ItemList de la misma página (name/url/image/offers.price)."""
    salida = {}
    for m in re.finditer(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>',
                         html or "", re.S):
        try:
            d = json.loads(m.group(1))
        except Exception:
            continue
        if not isinstance(d, dict) or d.get("@type") != "ItemList":
            continue
        for e in d.get("itemListElement") or []:
            it = (e or {}).get("item") or {}
            sku = str(it.get("sku") or "")
            if sku:
                salida[sku] = it
    return salida


def _parse(html, base_url):
    data = _next_data(html)
    jl = _jsonld_itemlist(html)
    productos, vistos = [], set()

    apollo = {}
    if data:
        try:
            apollo = data["props"]["pageProps"]["__APOLLO_STATE__"] or {}
        except Exception:
            apollo = {}

    for clave, nodo in apollo.items():
        if not clave.startswith("SingleVariantProduct:") or not isinstance(nodo, dict):
            continue
        code = str(nodo.get("productCode") or nodo.get("id") or "").strip()
        nombre = str(nodo.get("name") or "").strip()
        if not nombre or code in vistos:
            continue

        var = {}
        ref = (nodo.get("variant") or {}).get("__ref")
        if ref and isinstance(apollo.get(ref), dict):
            var = apollo[ref]

        precio = pvp = ""
        p = var.get("price") or {}
        lp = var.get("listPrice") or {}
        moneda = str(p.get("currencyCode") or "")
        if isinstance(p, dict) and p.get("formattedAmount"):
            precio = str(p["formattedAmount"]).replace("\xa0", " ").strip()
        if isinstance(lp, dict) and lp.get("formattedAmount"):
            try:
                if float(lp.get("centAmount") or 0) > float(p.get("centAmount") or 0) > 0:
                    pvp = str(lp["formattedAmount"]).replace("\xa0", " ").strip()
            except (TypeError, ValueError):
                pass

        it = jl.get(code) or {}
        if not precio:                      # respaldo JSON-LD
            of = it.get("offers") or {}
            if of.get("price"):
                precio = str(of["price"])
                moneda = moneda or str(of.get("priceCurrency") or "")
        if not precio:
            continue

        pdp = nodo.get("pdpPath") or nodo.get("overrideUrl") or ""
        url = urljoin(BASE, pdp) if pdp else (it.get("url") or base_url)
        imagen = nodo.get("primaryImage") or it.get("image") or ""

        vistos.add(code)
        prod = {"nombre": nombre, "precio": precio, "imagen": imagen, "url": url}
        if moneda:
            prod["moneda"] = moneda
        if pvp:
            prod["pvp"] = pvp
        # Sin `ean`/`asin`: productCode es el número de set de LEGO, no un GTIN.
        productos.append(prod)

    if productos:
        return productos

    # Respaldo puro JSON-LD (si cambiara el Apollo de sitio)
    for code, it in jl.items():
        of = it.get("offers") or {}
        nombre = str(it.get("name") or "").strip()
        if not nombre or not of.get("price"):
            continue
        prod = {"nombre": nombre, "precio": str(of["price"]),
                "imagen": it.get("image") or "", "url": it.get("url") or base_url}
        if of.get("priceCurrency"):
            prod["moneda"] = of["priceCurrency"]
        productos.append(prod)
    return productos


def _get(url):
    r = httpx.get(url, headers=_headers(url), follow_redirects=True, timeout=30)
    if r.status_code != 200:
        return ""
    return r.text


async def extract_products(page):
    html = await page.content()
    productos = _parse(html, page.url)
    if productos:
        return productos
    # Si el `page` viene bloqueado o vacío, se reintenta con httpx (que pasa).
    try:
        url = page.url or ""
    except Exception:
        url = ""
    if url.startswith("http"):
        import asyncio
        return await asyncio.to_thread(lambda: _parse(_get(url), url))
    return []


async def discover_listing_urls(page, cat_url):
    """Páginas 2..N de la categoría. Verificado: `?page=2` devuelve sets
    distintos de los de la 1 (no solapa), así que la paginación es real."""
    base = (cat_url or "").split("?")[0].rstrip("/")
    if not base.startswith("http"):
        return []
    urls = [cat_url]
    for n in range(2, 6):
        urls.append("%s?page=%d" % (base, n))
    return urls


def scrape(url):
    return _parse(_get(url), url)


if __name__ == "__main__":
    urls = sys.argv[1:] or ["%s/%s/categories/all-sets" % (BASE, LOCALE_DEFECTO)]
    todos = []
    for u in urls:
        todos.extend(scrape(u))
    print(json.dumps(todos, ensure_ascii=False))
