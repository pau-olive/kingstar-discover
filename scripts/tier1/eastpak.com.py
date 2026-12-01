# requirements: httpx
# tier: 1
# domain: eastpak.com
"""Scraper de la tienda oficial Eastpak (eastpak.com → eu.eastpak.com, Shopify).

Medido el 2026-10-02 desde este servidor, misma IP, sin proxy:

    httpx sobre www.eastpak.com/...                      403 Akamai
    Chrome real con pantalla sobre www.eastpak.com/...   200 (redirige a eu.*)
    httpx sobre eu.eastpak.com/.../products.json         200  ← vía buena

`www.eastpak.com` está detrás de Akamai y redirige la tienda real a
`eu.eastpak.com/<locale>/`. Esa tienda es **Shopify** (`eastpak-emea.myshopify.com`,
`Shopify.currency = {"active":"EUR"}`, `Shopify.country = "ES"`) y su
`/collections/<handle>/products.json` NO está protegido: 250 productos por
petición frente a los ~24 del DOM.

MERCADO FIJADO: **España, EUR**, a través del prefijo de locale `/es-es/` en la
ruta. Es obligatorio: sin fijar el mercado, Shopify sirve el precio del país que
decida GeoIP en cada llamada. Dos llamadas seguidas con `/es-es/` devolvieron el
mismo precio (60,00 € / 45,50 €), así que el prefijo fija el mercado de verdad.

Precio verificado contra ficha de un REBAJADO (2026-10-02):
    products.json  OUT OF OFFICE  price 45.50  compare_at_price 65.00
    ficha es-es    muestra        €45,50       tachado €65,00          Ojo: el JSON-LD de la ficha dice 40.2 / 67.0 — NO es lo que se cobra (otro
mercado/sin impuestos). Por eso la fuente es `products.json` del locale, no el
JSON-LD de la ficha.

`compare_at_price` solo es el tachado si es MAYOR que `price`: en Eastpak la
mayoría de artículos a precio completo lo traen IGUAL (60,00 / 60,00). Cuando
es mayor se emite aparte en `pvp`, nunca en `precio`.

EAN: `products.json` no expone `barcode`. Los GTIN existen pero solo en el
JSON-LD de cada ficha (una petición por producto, fuera del límite de ritmo), y
el `sku` (`EK:0A5BG4:008:OS::1:`) es la **referencia de fabricante**, no un
GTIN. No se emite `ean` ni `asin`.
"""
import json
import re
import sys
from urllib.parse import urlparse

import httpx

DOMAIN = "eastpak.com"
SHOP = "https://eu.eastpak.com"
LOCALE_PATH = "/es-es"          # fija mercado ES / EUR
MONEDA = "EUR"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept": "application/json,text/plain,*/*",
           "Accept-Language": "es-ES,es;q=0.9"}
LIMITE = 250
MAX_PAGINAS = 4


def _handle(url):
    """Handle de colección a partir de cualquier URL de eastpak."""
    ruta = urlparse(url or "").path
    m = re.search(r"/collections/([a-z0-9][a-z0-9\-_]{1,80})", ruta, re.I)
    if m:
        return m.group(1)
    # /es_es/mochilas/ y similares no son colecciones Shopify: sin handle
    # fiable, se cae a la colección global (que sí existe en todas las tiendas).
    return "all"


def _fmt(valor):
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    return "{:,.2f}".format(v).replace(",", "\x00").replace(".", ",").replace("\x00", ".") + " €"


def _nombre(p, var):
    titulo = str(p.get("title") or "").strip()
    color = str((var or {}).get("option1") or "").strip()
    if color and color.lower() not in titulo.lower():
        return (titulo + " " + color).strip()
    return titulo


def _variante(p):
    """Variante que manda el precio: la primera disponible; si ninguna lo está,
    la primera. No se mezclan precios de variantes distintas."""
    variantes = [v for v in (p.get("variants") or []) if isinstance(v, dict)]
    if not variantes:
        return None
    for v in variantes:
        if v.get("available") and v.get("price"):
            return v
    return variantes[0]


def _parse_json(data, base_url):
    productos = []
    for p in (data or {}).get("products") or []:
        if not isinstance(p, dict):
            continue
        var = _variante(p)
        if not var:
            continue
        precio = _fmt(var.get("price"))
        nombre = _nombre(p, var)
        if not nombre or not precio:
            continue
        handle = str(p.get("handle") or "").strip()
        imagen = ""
        fi = var.get("featured_image") or {}
        if isinstance(fi, dict) and fi.get("src"):
            imagen = fi["src"]
        elif p.get("images"):
            imagen = (p["images"][0] or {}).get("src") or ""
        prod = {"nombre": nombre, "precio": precio, "imagen": imagen,
                "url": "%s%s/products/%s" % (SHOP, LOCALE_PATH, handle) if handle else base_url,
                "moneda": MONEDA}
        try:
            cap, pr = float(var.get("compare_at_price") or 0), float(var.get("price") or 0)
        except (TypeError, ValueError):
            cap = pr = 0
        if cap > pr > 0:                       # solo entonces es tachado real
            prod["pvp"] = _fmt(cap)
        # Sin `ean`/`asin`: el sku es referencia de fabricante, no un GTIN.
        productos.append(prod)
    return productos


def _pedir(handle, pagina, client):
    url = "%s%s/collections/%s/products.json" % (SHOP, LOCALE_PATH, handle)
    r = client.get(url, params={"limit": LIMITE, "page": pagina})
    if r.status_code != 200:
        return None
    try:
        return r.json()
    except Exception:
        return None


def _productos_de_url(url):
    handle = _handle(url)
    salida, vistos = [], set()
    with httpx.Client(timeout=40, headers=HEADERS, follow_redirects=True) as client:
        for pagina in range(1, MAX_PAGINAS + 1):
            data = _pedir(handle, pagina, client)
            if not data:
                break
            lote = _parse_json(data, url)
            nuevos = [p for p in lote if p["url"] not in vistos]
            for p in nuevos:
                vistos.add(p["url"])
            salida.extend(nuevos)
            if len(data.get("products") or []) < LIMITE or not nuevos:
                break
    return salida


# ── Puntos de entrada del contrato KSD ───────────────────────────────────────
async def extract_products(page):
    import asyncio
    try:
        url = page.url or ""
    except Exception:
        url = ""
    productos = await asyncio.to_thread(_productos_de_url, url)
    if productos:
        return productos
    # Respaldo: tarjetas del DOM del listado ya cargado (sin EAN, ~24 por página)
    js = r"""
    () => {
      const scope = document.querySelector('[class*="collection"] [class*="product-grid"], main') || document;
      const out = [];
      for (const c of scope.querySelectorAll('a[href*="/products/"]')) {
        const card = c.closest('li, article, div[class*="card"]') || c;
        const nombre = (c.getAttribute('aria-label') || c.textContent || '').trim();
        const p = card.querySelector('[class*="price"]:not([class*="compare"]):not([class*="was"])');
        const img = card.querySelector('img');
        if (!nombre || !p) continue;
        out.push({nombre: nombre.slice(0, 200), precio: p.textContent.trim(),
                  url: c.href, imagen: img ? (img.currentSrc || img.src || '') : ''});
      }
      return out;
    }
    """
    try:
        data = await page.evaluate(js)
    except Exception:
        return []
    salida, vistos = [], set()
    for d in data or []:
        if not d.get("nombre") or not d.get("precio") or d.get("url") in vistos:
            continue
        vistos.add(d["url"])
        d["moneda"] = MONEDA
        salida.append(d)
    return salida


async def discover_listing_urls(page, cat_url):
    """Colecciones del propio menú, siempre con el locale /es-es/ delante para
    no perder el mercado fijado."""
    try:
        html = await page.content()
    except Exception:
        html = ""
    handles = set(re.findall(r"/collections/([a-z0-9][a-z0-9\-_]{2,70})", html or ""))
    basura = {"all", "frontpage", "backpack-finder"}
    urls = ["%s%s/collections/%s" % (SHOP, LOCALE_PATH, h)
            for h in sorted(handles) if h not in basura]
    if cat_url:
        urls.insert(0, cat_url)
    return urls[:60]


def scrape(url):
    return _productos_de_url(url)


if __name__ == "__main__":
    urls = sys.argv[1:] or ["%s%s/collections/backpacks" % (SHOP, LOCALE_PATH)]
    todos = []
    for u in urls:
        todos.extend(scrape(u))
    print(json.dumps(todos, ensure_ascii=False))
