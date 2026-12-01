# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: sprintersports.com
#
# Sprinter (Salesforce Commerce Cloud + Algolia, front en Next.js/React).
# httpx con cabeceras de navegador COMPLETAS da 200 y ~1,6 MB (02/10/2026);
# NO hace falta navegador. La rejilla de producto la pinta el cliente: en el
# HTML servido NO existe ni una tarjeta (`.product-tile`, `[data-pid]`,
# `.price` -> 0 nodos), asi que el DOM no sirve de nada. Lo unico que viene
# resuelto es el JSON-LD `ItemList` del listado, con un `Product` completo por
# producto (`name`, `image`, `url`, `offers.price`, `offers.priceCurrency`).
# Esa es la fuente, y coincide uno a uno con lo que pinta la pagina: medidos
# los 36 productos de /zapatillas-running-mujer contra el innerText de las
# tarjetas, 36/36 cuadran y 0 discrepancias.
#
# PRECIO QUE SE EMITE: `offers.price` del JSON-LD = precio REBAJADO, el numero
# grande de la tarjeta. Sprinter esta en rebaja permanente y cada tarjeta pinta
# dos importes ("89,99 € 109,99 €" con un "-18%"): el segundo es el tachado
# ("Precio ultimos 30 dias") y el JSON-LD NUNCA lo trae. Comprobado item a item
# en las dos categorias de prueba.
#
# VERIFICACION DE PRECIO (02/10/2026), producto rebajado:
#   https://www.sprintersports.com/nike-pegasus-42-0412707
#   listado 89,99 € <-> ficha 89,99 € (tachado 109,99 €, -18%).
#   En la ficha: JSON-LD Product offers.price = 89.99 y el payload del front
#   dice {"total":89.99,"original":109.99,"discountPercent":18}.
#   Precios con IVA incluido (tienda de consumo ES).
#
# PAGINACION: `?page=N`. Comprobado que page=1 y page=2 no comparten NI UN
# producto (36 vs 36, solape 0). El tope real de enlaces que publica la web es
# 28 paginas.
#
# EAN: NO se emite. El JSON-LD solo trae `identifier`/`sku` = id interno de
# Sprinter (`0412707`), y en la ficha los `offers[].sku` son codigos POR TALLA
# (`0412707088067`), no GTIN del fabricante: identifican una talla, no el
# producto. Emitirlos envenenaria el matching con Amazon.
import json
import math
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.sprintersports.com"
HEADERS = {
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

_POR_PAGINA = 36
_MAX_DISCOVER_PAGES = 10
_SIMBOLO = {"EUR": "€", "GBP": "£", "USD": "$", "CHF": "CHF"}


def _fmt(valor, moneda="EUR"):
    """89.99 -> '89,99 €'. None/no numerico/<=0 -> ''."""
    try:
        v = float(str(valor).replace(",", "."))
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    s = f"{v:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    return (s + " " + _SIMBOLO.get(str(moneda or "EUR").upper(), str(moneda or ""))).strip()


def _tipos(nodo):
    t = nodo.get("@type") if isinstance(nodo, dict) else None
    if isinstance(t, list):
        return [str(x) for x in t]
    return [str(t)] if t else []


def _buscar_itemlists(nodo, salida):
    """ItemList a cualquier profundidad; se quedan fuera BreadcrumbList,
    FAQPage y los ItemList de menus (no llevan Product dentro)."""
    if isinstance(nodo, dict):
        if "ItemList" in _tipos(nodo) and nodo.get("itemListElement"):
            salida.append(nodo)
        for v in nodo.values():
            _buscar_itemlists(v, salida)
    elif isinstance(nodo, list):
        for v in nodo:
            _buscar_itemlists(v, salida)
    return salida


def _itemlists(html):
    soup = BeautifulSoup(html, "lxml")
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
    return listas


def _producto(el, base):
    item = el.get("item") if isinstance(el, dict) else None
    if not isinstance(item, dict):
        item = el if isinstance(el, dict) else None
    if not isinstance(item, dict) or "Product" not in _tipos(item):
        return None

    ofertas = item.get("offers") or {}
    if isinstance(ofertas, list):
        ofertas = ofertas[0] if ofertas else {}
    if not isinstance(ofertas, dict):
        ofertas = {}

    nombre = re.sub(r"\s+", " ", str(item.get("name") or "")).strip()
    precio = _fmt(ofertas.get("price"), ofertas.get("priceCurrency"))
    if not (nombre and precio):
        return None

    imagen = item.get("image") or ""
    if isinstance(imagen, list):
        imagen = imagen[0] if imagen else ""
    if isinstance(imagen, dict):
        imagen = imagen.get("url") or imagen.get("contentUrl") or ""
    imagen = str(imagen or "")
    if imagen.startswith("//"):
        imagen = "https:" + imagen
    elif imagen:
        imagen = urljoin(BASE, imagen)

    url = str(item.get("url") or item.get("mainEntityOfPage") or "")
    # `identifier`/`sku` son el id interno de Sprinter: NO son EAN, no se emiten.
    return {"nombre": nombre,
            "precio": precio,
            "imagen": imagen,
            "url": urljoin(BASE, url) if url else base}


def _parse(html, base_url):
    base = base_url or BASE
    out, vistos = [], set()
    for lista in _itemlists(html):
        for el in lista.get("itemListElement") or []:
            prod = _producto(el, base)
            if prod is None or prod["url"] in vistos:
                continue
            vistos.add(prod["url"])
            out.append(prod)
    return out


# --------------------------------------------------------------- paginacion

def _page_url(cat_url, n):
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"]
    if n > 1:
        q.append(("page", str(n)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def _page_urls(html, cat_url):
    """`?page=N`. Tope: el mayor `page=` que publica la web (28) y, si el
    ItemList declara `numberOfItems`, lo que de ese reparto a 36/pagina."""
    nums = {1} | {int(m.group(1)) for m in re.finditer(r"[?&]page=(\d+)", html)}
    tope_web = max(nums)
    total = 0
    for lista in _itemlists(html):
        try:
            total = max(total, int(lista.get("numberOfItems") or 0))
        except (TypeError, ValueError):
            pass
    if total:
        tope_web = min(tope_web, max(1, math.ceil(total / _POR_PAGINA)))
    ultima = min(tope_web, _MAX_DISCOVER_PAGES)
    return [_page_url(cat_url, n) for n in range(2, ultima + 1)]


# ------------------------------------------ puntos de entrada del contrato

async def extract_products(page):
    """Worker de KingStar: la pagina ya esta cargada. NO cerrarla."""
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    url = cat_url or page.url
    try:
        html = await page.content()
    except Exception:
        html = ""
    if not html:
        try:
            with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
                html = c.get(url).text
        except Exception:
            return []
    return _page_urls(html, url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
        r = c.get(url)
        if r.status_code != 200:
            return []
        return _parse(r.text, str(r.url))


def listing_urls(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
        r = c.get(url)
        r.raise_for_status()
        return _page_urls(r.text, url)


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/zapatillas-running-mujer"
    print(json.dumps(scrape(target), ensure_ascii=False))
