# requirements: httpx
# tier: 3
# domain: drim.es
"""Scraper de drim.es — tienda **VTEX**, tier3 sin navegador.

Medido el 2026-10-02 desde este servidor, misma IP, sin proxy:

    httpx sobre www.drim.es                                      200
    /api/catalog_system/pub/category/tree/3                      200 (árbol)
    /api/catalog_system/pub/products/search/<ruta>?map=c,c       206 + cabecera
                                                                 `resources: 0-5/1094`
    Ficha /twister-junior-170237-1/p                             200 pero es una
      SPA de VTEX IO: **el precio no viene renderizado** en el HTML.

La API pública de catálogo de VTEX responde **sin autenticación** y es la vía
buena. Dos formas de pedir una categoría y se usan las dos:
  1. por ruta SEO:  `/products/search/<seg1>/<seg2>?map=c,c`  (un `c` por
     segmento) — no hace falta resolver ids.
  2. por id:        `/products/search?fq=C:/103/103002/`       — respaldo si la
     ruta no casa, con los ids que da el árbol de categorías.

Verificación del precio (lo que de verdad se cobra, no un PVP):
`commertialOffer.Price` coincide con el importe del **enlace de añadir a la
cesta** que emite la propia API:

    Twister Junior → Price 12.99 · ListPrice 19.99
    addToCartLink  → .../checkout/cart/add?sku=125768&qty=1&seller=1&price=1299

1299 céntimos = 12,99 €, o sea `Price`. `ListPrice` (19,99 €) es el PVP y se
emite **aparte** en `pvp`, solo cuando es mayor. `Installments` es la **cuota
de financiación** (mismo importe partido en plazos): nunca se mira.
Moneda **EUR**.

EAN: `items[].ean` cuando viene (Twister → 5010994209193) y si no la
especificación `EanMarketplace` del producto; siempre pasando el dígito de
control GS1. Los Mattel de /juguetes/munecas traen `items[].ean` vacío y el
EAN solo en `EanMarketplace`, de ahí los dos sitios.
**`AmazonAsin` existe en la respuesta (32 de 50 productos lo traen) y NO se
emite**: la norma del lote es no publicar `asin` nunca.

Sin dato fresco → lista vacía. Nunca caché ni fichero.
"""
import json
import re
import sys
import time
from urllib.parse import urlparse, urljoin, quote

import httpx

DOMAIN = "drim.es"
HOST = "www.drim.es"
BASE = "https://www.drim.es"
API = BASE + "/api/catalog_system/pub"
MONEDA = "EUR"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept": "application/json, text/plain, */*",
           "Accept-Language": "es-ES,es;q=0.9", "Referer": BASE + "/",
           "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors",
           "Sec-Fetch-Site": "same-origin"}

PAGINA = 50          # tope duro de la API de VTEX por petición
MAX_PRODUCTOS = 250
PAUSA = 0.2

# ── EAN: solo con dígito de control GS1 válido ───────────────────────────────
# (misma regla que backend/app/ean_utils.py de Open Profit)
_PREFIJOS_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                          "25", "26", "27", "28", "29")


def _ean_valido(valor):
    c = "".join(ch for ch in str(valor or "") if ch.isdigit())
    if len(c) not in (12, 13, 14) or set(c) == {"0"}:
        return ""
    if c[:2] in _PREFIJOS_RESTRINGIDOS:
        return ""
    cuerpo = [int(x) for x in c[:-1]][::-1]
    suma = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(cuerpo))
    if (10 - suma % 10) % 10 != int(c[-1]):
        return ""
    return "0" + c if len(c) == 12 else c


def _fmt(valor):
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    ent = "{:,.2f}".format(v)
    return ent.replace(",", "\x00").replace(".", ",").replace("\x00", ".") + " €"


def _ean_de(prod, item):
    for cand in (item.get("ean"),
                 (prod.get("EanMarketplace") or [None])[0],
                 (prod.get("EAN") or [None])[0] if isinstance(prod.get("EAN"), list) else prod.get("EAN")):
        ean = _ean_valido(cand)
        if ean:
            return ean
    return ""


def _oferta(item):
    """Vendedor con precio real. Se prefiere el que tenga stock."""
    mejor = None
    for s in item.get("sellers") or []:
        co = s.get("commertialOffer") or {}
        try:
            precio = float(co.get("Price") or 0)
        except (TypeError, ValueError):
            precio = 0
        if precio <= 0:
            continue
        disponible = bool(co.get("IsAvailable")) and (co.get("AvailableQuantity") or 0) > 0
        if mejor is None or (disponible and not mejor[0]):
            mejor = (disponible, co)
        if disponible:
            break
    return mejor[1] if mejor else None


def _parse(productos_api):
    out = []
    for prod in productos_api or []:
        if not isinstance(prod, dict):
            continue
        nombre = str(prod.get("productName") or prod.get("productTitle") or "").strip()
        co = imagen = ""
        item_ok = None
        for item in prod.get("items") or []:
            co = _oferta(item)
            if co:
                item_ok = item
                break
        if not nombre or not item_ok or not co:
            continue
        precio = _fmt(co.get("Price"))
        if not precio:
            continue
        imgs = item_ok.get("images") or []
        imagen = (imgs[0].get("imageUrl") or "") if imgs else ""
        reg = {"nombre": nombre, "precio": precio, "imagen": imagen,
               "url": prod.get("link") or BASE, "moneda": MONEDA}
        # PVP aparte, solo si de verdad es MAYOR que el precio de venta
        try:
            lp, pv = float(co.get("ListPrice") or 0), float(co.get("Price") or 0)
        except (TypeError, ValueError):
            lp = pv = 0
        if lp > pv > 0:
            reg["pvp"] = _fmt(lp)
        ean = _ean_de(prod, item_ok)
        if ean:
            reg["ean"] = ean
        # `AmazonAsin` viene en la respuesta: NO se emite a propósito.
        out.append(reg)
    return out


def _ruta_categoria(url):
    """Segmentos de categoría de una URL de listado (vacío si es ficha)."""
    p = urlparse(url or "")
    if p.netloc and p.netloc.replace("www.", "") not in ("drim.es",):
        return []
    trozos = [t for t in p.path.split("/") if t]
    if not trozos or trozos[-1] == "p":        # /slug-123-1/p es una ficha
        return []
    return trozos[:4]


def _pide(cli, ruta, desde, hasta):
    if ruta.startswith("fq="):
        u = "%s/products/search?%s&_from=%d&_to=%d" % (API, ruta, desde, hasta)
    else:
        u = "%s/products/search/%s?map=%s&_from=%d&_to=%d" % (
            API, ruta, ",".join(["c"] * (ruta.count("/") + 1)), desde, hasta)
    try:
        r = cli.get(u)
    except Exception:
        return None
    if r.status_code not in (200, 206):
        return None
    try:
        return r.json()
    except Exception:
        return None


def _productos_de_ruta(cli, ruta):
    salida, vistos, desde = [], set(), 0
    while len(salida) < MAX_PRODUCTOS:
        lote = _pide(cli, ruta, desde, desde + PAGINA - 1)
        if not lote:
            break
        for reg in _parse(lote):
            if reg["url"] in vistos:
                continue
            vistos.add(reg["url"])
            salida.append(reg)
        if len(lote) < PAGINA:
            break
        desde += PAGINA
        time.sleep(PAUSA)
    return salida


def _arbol(cli):
    try:
        r = cli.get("%s/category/tree/4" % API)
        return r.json() if r.status_code == 200 else []
    except Exception:
        return []


def _id_por_url(arbol, trozos):
    """Resuelve la ruta SEO contra el árbol y devuelve `fq=C:/a/b/`."""
    objetivo = "/" + "/".join(trozos)
    pila = [(c, []) for c in arbol or []]
    while pila:
        nodo, ids = pila.pop()
        ruta = urlparse(nodo.get("url") or "").path.rstrip("/")
        propios = ids + [str(nodo.get("id"))]
        if ruta == objetivo.rstrip("/"):
            return "fq=C:/" + "/".join(propios) + "/"
        for h in nodo.get("children") or []:
            pila.append((h, propios))
    return ""


def _productos(url):
    trozos = _ruta_categoria(url)
    if not trozos:
        return []
    with httpx.Client(timeout=40, headers=HEADERS, follow_redirects=True) as cli:
        salida = _productos_de_ruta(cli, "/".join(quote(t) for t in trozos))
        if salida:
            return salida
        fq = _id_por_url(_arbol(cli), trozos)      # respaldo por id
        return _productos_de_ruta(cli, fq) if fq else []


# ── Puntos de entrada del contrato KSD ──────────────────────────────────────
async def extract_products(page):
    import asyncio
    try:
        url = page.url or ""
    except Exception:
        url = ""
    if not url.startswith("http"):
        return []
    return await asyncio.to_thread(_productos, url)


async def discover_listing_urls(page, cat_url):
    import asyncio
    return await asyncio.to_thread(_categorias, cat_url)


def _categorias(cat_url):
    with httpx.Client(timeout=40, headers=HEADERS, follow_redirects=True) as cli:
        arbol = _arbol(cli)
    urls, pila = [], list(arbol or [])
    while pila:
        nodo = pila.pop(0)
        u = (nodo.get("url") or "").replace("http://", "https://")
        if u.startswith(BASE) and nodo.get("hasChildren") is not None:
            if u not in urls:
                urls.append(u)
        pila.extend(nodo.get("children") or [])
    if cat_url and cat_url not in urls:
        urls.insert(0, cat_url)
    return urls[:60]


def scrape(url):
    """Camino de prueba / standalone: httpx puro, sin navegador."""
    return _productos(url)


if __name__ == "__main__":
    todos = []
    for u in sys.argv[1:] or [BASE + "/juguetes"]:
        todos.extend(scrape(u))
    print(json.dumps(todos, ensure_ascii=False))
