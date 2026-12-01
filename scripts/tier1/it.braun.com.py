# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: it.braun.com
# tecnica: HTML estatico (httpx basta, 200 sin anti-bot) + JSON embebido.
#
# Notas de la web (tienda oficial de Braun, Next.js + Contentful + Algolia):
#  - NO es PrestaShop ni WooCommerce. Las tarjetas del listado se pintan en
#    cliente, asi que no hay selector CSS que valga: 0 productos con cualquier
#    generico. Los datos viajan COMPLETOS en <script id="__NEXT_DATA__">, en
#    props.pageProps.content.page.algoliaInitialResults[], con los campos
#    productName / productShortName, price, rrp, discount, gtin, slug,
#    productImage.
#  - SI VENDE ONLINE: la pagina trae "Anadir al carrito" / "Comprar ahora",
#    AddToCart y checkout; no es un catalogo de "donde comprar". El precio NO es
#    el PVP de fabricante: para el Series 9 Pro+ 9675cc el listado dice 349.99 y
#    la ficha confirma "price":349.99 con "rrp":"679.99" TACHADO (discount 240).
#    O sea: `price` es el PRECIO DE VENTA y `rrp` el PVPR. Se emite `price`.
#    (En el array del listado `rrp` llega como booleano "tiene PVPR", por eso no
#    se usa de nada mas que de senal.)
#  - PRECIOS CON IVA, moneda EUR (el propio JSON lleva "currency":"EUR").
#  - EAN: el campo `gtin` es un EAN-13 real (8700216645522, 4210201433781...).
#    Se emite SOLO si pasa el digito de control GTIN. Los "Kit"/bundle repiten el
#    gtin del producto principal, cosa normal en los packs del fabricante.
#    NUNCA se emite asin (sfId / scalefastId son ids internos de Scalefast).
#  - Productos sin precio (price: null, descatalogados) se descartan.
#  - URL: slug relativo ("/male-grooming/shavers-for-men/series-5/...") que hay
#    que colgar del prefijo de idioma de la propia URL de categoria (es-es,
#    fr-fr, it-it).
#  - PAGINACION: no hay. El array ya trae TODA la categoria (23 en
#    es-es/shavers-for-men, 26 en fr-fr, 104 en it-it).
import json
import re
import sys
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "it-IT,it;q=0.9,en;q=0.7",
}

_LONGITUDES_GTIN = (8, 12, 13, 14)
_PREFIJOS_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                          "25", "26", "27", "28", "29", "98", "99")


def _solo_digitos(v):
    return "".join(c for c in str(v or "") if c.isdigit())


def _checksum_gtin(c):
    """Digito de control GS1 (GTIN-8/12/13/14). Igual que backend/app/ean_utils.py."""
    if len(c) not in _LONGITUDES_GTIN:
        return False
    d = [int(x) for x in c]
    control, cuerpo = d[-1], d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == control


def _normalizar_ean(valor):
    c = _solo_digitos(valor)
    if not c or len(c) not in _LONGITUDES_GTIN or set(c) == {"0"}:
        return ""
    if not _checksum_gtin(c):
        return ""
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _PREFIJOS_RESTRINGIDOS:
        return ""
    return c


def _limpia(t):
    return re.sub(r"\s+", " ", str(t or "").replace(" ", " ")).strip()


def _next_data(html):
    m = re.search(r'id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        return {}
    try:
        return json.loads(m.group(1))
    except Exception:
        return {}


def _listas(data):
    """Todos los arrays de productos que cuelgan del __NEXT_DATA__."""
    salida = []
    pila = [data]
    vistos = 0
    while pila and vistos < 40000:
        cur = pila.pop()
        vistos += 1
        if isinstance(cur, dict):
            for clave in ("algoliaInitialResults", "categoryBestsellers",
                          "categoryMegaPDPs", "products"):
                v = cur.get(clave)
                if isinstance(v, list) and v and isinstance(v[0], dict):
                    salida.append((clave, v))
            for v in cur.values():
                if isinstance(v, (dict, list)):
                    pila.append(v)
        elif isinstance(cur, list):
            for v in cur[:400]:
                if isinstance(v, (dict, list)):
                    pila.append(v)
    # el listado de la categoria manda; los bestsellers son un carrusel
    salida.sort(key=lambda t: 0 if t[0] == "algoliaInitialResults" else 1)
    return salida


def _prefijo_idioma(base_url):
    segs = [s for s in urlparse(base_url or "").path.split("/") if s]
    if segs and re.fullmatch(r"[a-z]{2}-[a-z]{2}", segs[0]):
        return "/" + segs[0]
    return ""


def _parse(html, base_url):
    data = _next_data(html)
    if not data:
        return []
    p = urlparse(base_url or "")
    raiz = "%s://%s" % (p.scheme or "https", p.netloc)
    prefijo = _prefijo_idioma(base_url)
    out, seen = [], set()
    for clave, arr in _listas(data):
        if clave != "algoliaInitialResults" and out:
            break                      # solo se cae a los carruseles si no hay listado
        for it in arr:
            if not isinstance(it, dict):
                continue
            precio = it.get("price")
            if not isinstance(precio, (int, float)) or precio <= 0:
                continue               # descatalogado / sin precio
            nombre = _limpia(it.get("productName") or it.get("productShortName"))
            slug = (it.get("slug") or "").strip()
            if not nombre or not slug:
                continue
            u = raiz + prefijo + (slug if slug.startswith("/") else "/" + slug)
            if u in seen:
                continue
            seen.add(u)
            img = (it.get("productImage") or it.get("heroImage") or "").strip()
            if img.startswith("//"):
                img = "https:" + img
            elif img and not img.startswith("http"):
                img = urljoin(raiz + "/", img)
            prod = {"nombre": nombre, "precio": "%.2f €" % float(precio),
                    "imagen": img, "url": u}
            ean = _normalizar_ean(it.get("gtin"))
            if ean:
                prod["ean"] = ean
            out.append(prod)
    return out


# ------------------------------------------- puntos de entrada del contrato KSD

async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    """No hay paginacion: el __NEXT_DATA__ trae la categoria entera."""
    return [cat_url]


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as cli:
        r = cli.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else ""
    if not u:
        raise SystemExit("uso: script.py <url_categoria>")
    print(json.dumps(scrape(u), ensure_ascii=False))
