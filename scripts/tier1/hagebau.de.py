# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: hagebau.de
"""hagebau.de (bricolaje, DE) — Vue/SSR. Via: JSON embebido en el HTML servido.

POR QUE SE HABIA DESCARTADO: "listado solo por JS; con Chrome no salio rejilla".
El DOM servido efectivamente no trae ni un precio (la rejilla la hidrata Vue),
pero el HTML de httpx SI trae el listado completo en el estado inicial:

    <script> window.__initialAppState = { ... modules: { productsListPage: {
        headline: " Autobatterien", resultCount: 90,
        elementsList: [{"type":"product","data":{...}}, ...] } } }

`elementsList` es JSON limpio (se decodifica con raw_decode desde el `[` que
sigue a la clave) y da 59 productos por pagina con `name`, `url`, `ean`,
`images`, `price`. No hace falta navegador: tier 1.
OJO: hay elementos con `type` != "product" (`tile_teaser`, banners) que hay que
filtrar; sin filtrarlos se cuelan tarjetas sin producto.

PRECIO: `price.onlinePrices.displayPrice.displayValue` y, cuando ese bloque no
  existe (40 de 59 productos), `price.prices.displayPrice.displayValue`.
  Ya viene formateado con simbolo ("29,99 €") y CON IVA (vatClass 1, B2C
  aleman). Se descartan a proposito:
   * `strikePrice` -> el tachado / PVP (AEG Batteriepulser: displayPrice
     29,99 €, strikePrice 34,99 € con `strikePriceIsRrp` true). Verificado
     contra la ficha, que muestra 29,99 €.
   * `customerCardDisplayPrice` -> precio con tarjeta de cliente (29,09 €),
     condicionado, NO es el precio de venta normal.
   * `reservationPrices` -> precio de reserva para recogida en tienda.
   * `savedAmount` / `savedPercentage` -> importes de ahorro.
  Se DESCARTAN los productos con `isFromPrice` = true ("ab X €": precio de la
  variante mas barata, no del articulo).

NOMBRE: `name` completo (sin truncar).
IMAGEN: `images[0].src` (ya absoluta, image.hagebau.de).
URL: BASE + `url` (`/p/<slug>-an<id>/`).
EAN: campo `ean` del propio JSON, validado con el digito de control GS1 y
  descartando prefijos de circulacion restringida. `asin` NUNCA se emite
  (`itemId`/`sku` son ids internos de hagebau).
PAGINACION: `?p=N`. Comprobado: `?page=N` y `?seite=N` los IGNORA el servidor
  (devuelven los mismos 59); `?p=2` devuelve 31 productos distintos, 0 solapados.
"""
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx

BASE = "https://www.hagebau.de"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9",
}
MAX_PAGES = 5
SCRAPE_PAGES = 2
_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                 "25", "26", "27", "28", "29")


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


def _elements(html):
    """`elementsList` del window.__initialAppState (o [])."""
    i = (html or "").find("elementsList")
    if i < 0:
        return []
    j = html.find("[", i)
    if j < 0:
        return []
    try:
        arr, _ = json.JSONDecoder().raw_decode(html[j:])
    except ValueError:
        return []
    return arr if isinstance(arr, list) else []


def _precio(bloque):
    """Precio de VENTA: displayPrice de onlinePrices y, si no, de prices."""
    if not isinstance(bloque, dict):
        return ""
    if bloque.get("isFromPrice"):
        return ""          # "ab X €": no es el precio del articulo
    for clave in ("onlinePrices", "prices"):
        grupo = bloque.get(clave) or {}
        if not isinstance(grupo, dict):
            continue
        disp = grupo.get("displayPrice") or {}
        if isinstance(disp, dict):
            txt = (disp.get("displayValue") or "").strip()
            if txt and any(c.isdigit() for c in txt):
                return re.sub(r"\s+", " ", txt.replace(" ", " ")).strip()
            try:
                v = float(disp.get("value"))
            except (TypeError, ValueError):
                v = 0.0
            if v > 0:
                s = f"{v:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
                return s + " €"
    return ""


def _parse(html, base_url):
    out, vistos = [], set()
    for el in _elements(html):
        if not isinstance(el, dict) or el.get("type") != "product":
            continue           # tile_teaser / banners fuera
        d = el.get("data") or {}
        nombre = re.sub(r"\s+", " ", (d.get("name") or "")).strip()
        precio = _precio(d.get("price"))
        if not nombre or not precio:
            continue
        rel = d.get("url") or ""
        url = urljoin(BASE, rel) if rel else (base_url or BASE)
        if url in vistos:
            continue
        vistos.add(url)
        imagen = ""
        imgs = d.get("images") or []
        if imgs and isinstance(imgs[0], dict):
            imagen = imgs[0].get("src") or imgs[0].get("fallbackSrc") or ""
        if imagen.startswith("//"):
            imagen = "https:" + imagen
        prod = {"nombre": nombre[:200], "precio": precio,
                "imagen": imagen, "url": url}
        ean = _gtin(d.get("ean"))
        if ean:
            prod["ean"] = ean      # sin `asin`: itemId/sku son internos
        out.append(prod)
    return out


def _page_url(cat_url, n):
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "p"]
    if n > 1:
        q.append(("p", str(n)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def _total_paginas(html):
    i = (html or "").find("resultCount")
    if i < 0:
        return 1
    m = re.search(r"resultCount\s*:\s*(\d+)", html[i:i + 120])
    if not m:
        return 1
    total = int(m.group(1))
    return max(1, -(-total // 59))


async def extract_products(page):           # <- lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    """Paginacion `?p=N` (verificada). `?page=N` la ignora el servidor."""
    try:
        html = await page.content()
    except Exception:
        html = ""
    base = cat_url or page.url
    last = min(_total_paginas(html), MAX_PAGES)
    return [_page_url(base, n) for n in range(2, last + 1)]


def scrape(url):                            # <- para probar y para standalone
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=60) as cli:
        r = cli.get(url)
        r.raise_for_status()
        todos = _parse(r.text, str(r.url))
        vistos = {p["url"] for p in todos}
        last = min(_total_paginas(r.text), SCRAPE_PAGES)
        for n in range(2, last + 1):
            try:
                r2 = cli.get(_page_url(url, n))
                if r2.status_code != 200:
                    break
                nuevos = [p for p in _parse(r2.text, str(r2.url))
                          if p["url"] not in vistos]
            except Exception:
                break
            if not nuevos:
                break
            vistos.update(p["url"] for p in nuevos)
            todos.extend(nuevos)
    return todos


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/auto-zweirad-autobatterien/"
    print(json.dumps(scrape(u), ensure_ascii=False))
