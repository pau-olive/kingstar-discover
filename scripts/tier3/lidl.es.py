# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: lidl.es
#
# Lidl Espana. Escrito DESDE CERO: no hay hermana de la que partir (lidl.de y
# lidl.fr las lleva otro agente y no se han tocado). Nada que ver con el resto
# del lote.
#
# QUE PAGINAS SIRVEN DE LISTADO: las de campania/surtido
# `/c/<slug>/a<id>` (p.ej. /c/bricolaje-y-jardin/a10099760,
# /c/camping/a10093947). Las paginas `/c/<slug>/s<id>` son hubs de contenido y
# NO llevan rejilla de producto (0 tarjetas). Varias `/a<id>` antiguas
# redirigen al folleto; las que valen devuelven 200 con tarjetas.
#
# FUENTE DEL DATO: el atributo **`data-grid-data`** de cada
# `div.AProductGridbox__GridTilePlaceholder`, que contiene el JSON COMPLETO del
# producto (`fullTitle`, `title`, `brand`, `image`, `imageList_V1`,
# `productId`, `canonicalUrl` y el bloque `price`). Es obligatorio: la tarjeta
# se pinta en cliente, asi que el texto del DOM esta VACIO (`get_text()` de un
# tile devuelve ""). Si el atributo no esta, no hay dato: lista vacia, nunca
# cache.
#
# PRECIO QUE SE EMITE: `price.price` (= el que cobra Lidl, IVA incluido; la
# ficha lo rotula "IVA incluido"). Se descartan a proposito:
#   * `price.oldPrice`                -> el tachado (11.99 frente a 9.99),
#   * `price.recommendedPrice`        -> PVP recomendado del fabricante (16 €
#     en unos calcetines que se venden a 4,99 €),
#   * `price.discount.deletedPrice`   -> el mismo tachado por otra via,
#   * `price.regionsPrices[*]`        -> precios POR REGION (1,69 € frente al
#     nacional 1,49 €); se publica el nacional de `price.price`,
#   * `price.basePrice` / `packaging` -> precio por unidad de medida y formato.
#   No hay precio de socio en el listado: Lidl Plus no publica importe en la
#   rejilla, asi que no hay nada que confundir con el precio normal.
#
# PRODUCTOS SIN PRECIO: el surtido de **alimentacion** sale con
# `price.price: null` (Lidl Espana no publica online el precio del super: en
# /c/pescado/a10090962 los 12 productos vienen sin importe). Esos se descartan
# (nombre sin precio no vale) en vez de inventar un 0.
# Los articulos "Solo en tienda" (ids p111xxxxx) SI traen precio y se publican:
# verificado /p/parkside-camiseta/p11041000 -> 8,99 € "IVA incluido" en ficha.
#
# VERIFICACION DE PRECIO (02/10/2026), producto rebajado:
#   /p/parkside-detector-de-metales-recargable-de-4-v-pamd-4-a1-con-bateria-y-cable-usb/p100400898
#   listado price 9.99 (oldPrice 11.99) <-> ficha "9.99€ IVA incluido" con
#   "11.99 €" tachado y "-16%"; su JSON-LD declara price 9.99 EUR. Coincide.
#
# MONEDA: EUROS (`price.currencyCode "EUR"`, `currencySymbol "€"`). Se emite con
# el simbolo que declara la propia web y SIN convertir; la conversion la hace
# app/moneda_utils.py al guardar.
#
# EAN: el listado NO lo publica. El JSON de la tarjeta trae `ians` (el IAN
# interno de Lidl, 6 cifras) y `erpNumber` (= productId), que NO son GTIN y no
# pasarian el checksum; el `gtin13` solo existe en la ficha, fuera del alcance
# de `extract_products(page)`. Asi que este script NO emite `ean` (mejor sin
# EAN que con un IAN que casaria con cualquier cosa). Nunca emite `asin`.
#
# PAGINACION: estas paginas NO paginan — todo el surtido viene en el HTML y el
# boton "Ver más" solo despliega la rejilla que ya esta. `discover_listing_urls`
# devuelve por tanto OTRAS paginas de surtido `/c/<slug>/a<id>` enlazadas desde
# la que se esta mirando (26 por pagina en las medidas).
import json
import re
import sys
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.lidl.es"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/avif,image/webp,image/apng,*/*;q=0.8,"
              "application/signed-exchange;v=b3;q=0.7",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "sec-ch-ua": '"Chromium";v="140", "Not=A?Brand";v="24", "Google Chrome";v="140"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "Priority": "u=0, i",
}

_LISTADO = re.compile(r"^/c/[^/]+(?:/[^/]+)*/a\d+/?$")


def _precio(bloque, simbolo):
    """'29,99 €' solo a partir de price.price. Nada de oldPrice/PVP/regiones."""
    if not isinstance(bloque, dict):
        return ""
    bruto = bloque.get("price")
    if bruto is None:
        return ""
    try:
        f = float(str(bruto).replace(",", "."))
    except (TypeError, ValueError):
        return ""
    if f <= 0:
        return ""
    return f"{f:.2f}".replace(".", ",") + f" {simbolo or '€'}"


def _imagen(d):
    img = d.get("image")
    if not isinstance(img, str) or not img:
        lista = d.get("imageList_V1") or d.get("imageList") or []
        if isinstance(lista, list) and lista:
            primero = lista[0]
            img = primero.get("image") if isinstance(primero, dict) else primero
    img = img if isinstance(img, str) else ""
    if img.startswith("//"):
        return "https:" + img
    return img if img.startswith("http") else (urljoin(BASE, img) if img else "")


def _nombre(d):
    for k in ("fullTitle", "title"):
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            nombre = v.strip()
            break
    else:
        kf = d.get("keyfacts") or {}
        nombre = (kf.get("fullTitle") or kf.get("title") or "").strip()
    # algunos titulos de surtido vienen con el guion de marca vacia: "- Dorada"
    nombre = re.sub(r"^[-\s]+", "", nombre)
    return re.sub(r"\s+", " ", nombre)


def _tarjetas(soup):
    """Los JSON de producto del listado, uno por tarjeta."""
    fuera = []
    for el in soup.select("[data-grid-data]"):
        raw = el.get("data-grid-data")
        if not raw or raw == "null":
            continue
        try:
            d = json.loads(raw)
        except Exception:
            continue
        if isinstance(d, dict) and d.get("productId"):
            fuera.append(d)
    return fuera


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    base_url = base_url or BASE
    out, vistos = [], set()
    for d in _tarjetas(soup):
        precio_blk = d.get("price") or {}
        simbolo = (precio_blk.get("displayedCurrency")
                   or precio_blk.get("currencySymbol") or "€")
        precio = _precio(precio_blk, simbolo)
        nombre = _nombre(d)
        ruta = d.get("canonicalUrl") or d.get("canonicalPath") or ""
        url = urljoin(base_url, ruta) if ruta else base_url
        if not (nombre and precio) or url in vistos:
            continue
        vistos.add(url)
        out.append({"nombre": nombre, "precio": precio,
                    "imagen": _imagen(d), "url": url})
    return out


def _listing_urls(html, cat_url):
    """Otras paginas de surtido `/c/<slug>/a<id>` (estas no paginan)."""
    soup = BeautifulSoup(html, "lxml")
    cat_url = cat_url or BASE
    actual = urlsplit(cat_url).path.rstrip("/")
    urls, vistos = [], set()
    for a in soup.select('a[href*="/a1"]'):
        href = (a.get("href") or "").split("#")[0].split("?")[0]
        u = urljoin(cat_url, href)
        p = urlsplit(u)
        if not p.netloc.endswith("lidl.es") or not _LISTADO.match(p.path):
            continue
        if p.path.rstrip("/") == actual or u in vistos:
            continue
        vistos.add(u)
        urls.append(u)
    return urls[:30]


async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _listing_urls(html, cat_url or page.url)


def scrape(url):
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=45)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else f"{BASE}/c/bricolaje-y-jardin/a10099760"
    print(json.dumps(scrape(u), ensure_ascii=False))
