# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: gotools.de
"""gotools.de — PLENTYMARKETS (plentyONE) con tema Ceres y plugins propios
(`cdn02.plentyone.com/.../plugin/134/ceres/`, `__INITIAL_STATE__`,
`/rest/io/session`). NO es Magento, Shopware ni Shopify, y tampoco es un Ceres
estandar: el listado de categoria lo pinta un merchandising de NOSTO en Vue
(`nosto-item-grid-list`), asi que el HTML de la categoria llega SIN un solo
precio (comprobado tambien con Chrome real: 0 precios en el DOM renderizado).

API INTERNA (por eso tier3 y no navegador): la rejilla se alimenta de la API de
busqueda de Nosto, `POST https://search.nosto.com/v1/graphql`, sin
autenticacion, con el `accountId` de la tienda y el `categoryPath` igual a la
ruta de la URL de la categoria. Se devuelven `name`, `price`, `listPrice`,
`priceCurrencyCode`, `imageUrl` y `url` por producto.

PRECIO: `price` es el de venta. Verificado contra la ficha de
"Bosch Koffersystem L-BOXX 238 Professional Gr. 3" (`..._118810_9806`):
la ficha muestra 45,29 € con 104,72 € tachado y "-56%", y la API devuelve
`price: 45.29` / `listPrice: 104.72`. `listPrice` es el TACHADO y no se usa.

IVA: NO es una B2B de precios netos. `__INITIAL_STATE__` trae
`showNetPrices: false` y la ficha remata con "inkl. MwSt., ggf. zzgl.
Versandkosten", o sea precios BRUTOS con IVA. Se sube.

Moneda: EUR (`priceCurrencyCode`), con su simbolo y sin convertir.

EAN: la respuesta de Nosto NO trae GTIN (sus `customFields` solo llevan
`custom_mfg_part_number`, `variationid`, disponibilidad y badges, que son
referencias internas). El GTIN existe en la FICHA (`gtin13` del JSON-LD), pero
sacarlo obligaria a una peticion por producto, asi que este scraper NO emite
`ean`. `asin` NUNCA se emite.

Sin dato fresco de la API -> lista VACIA, nunca cache.
"""
import json
import re
import sys
from urllib.parse import urlsplit, urljoin

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.gotools.de"
# Id publico de la cuenta de Nosto de la tienda (el mismo que viaja en
# `connect.nosto.com/include/<id>`). Se intenta descubrir del HTML primero;
# esto es solo el respaldo, igual que un appId de Algolia.
NOSTO_ACCOUNT = "nzvf6gxa"
NOSTO_URL = "https://search.nosto.com/v1/graphql"
TAM_PAGINA = 100
MAX_PAGINAS = 10

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
}

QUERY = """query ($accountId: String, $products: InputSearchProducts) {
  search(accountId: $accountId, products: $products) {
    products {
      total
      hits { productId name price listPrice priceCurrencyCode imageUrl url }
    }
  }
}"""

SIMBOLOS = {"EUR": "€", "GBP": "£", "USD": "$", "CHF": "CHF"}


def _fmt(valor, moneda="EUR"):
    v = float(valor)
    s = f"{v:,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")
    simbolo = SIMBOLOS.get(str(moneda or "EUR").upper(), str(moneda or ""))
    return f"{s} {simbolo}".strip()


def _cuenta(html):
    m = re.search(r"connect\.nosto\.com/include/([A-Za-z0-9]{6,20})", html or "")
    if m:
        return m.group(1)
    m = re.search(r"[\"']accountId[\"']\s*:\s*[\"']([A-Za-z0-9]{6,20})[\"']", html or "")
    if m:
        return m.group(1)
    return NOSTO_ACCOUNT


def _category_path(url):
    ruta = urlsplit(url or "").path or "/"
    ruta = re.sub(r"/+$", "", ruta) or "/"
    return ruta


def _pedir(cuenta, ruta, desde):
    variables = {"accountId": cuenta,
                 "products": {"categoryPath": ruta, "from": desde,
                              "size": TAM_PAGINA, "filter": []}}
    hdr = {"Content-Type": "application/json",
           "Accept": "application/json",
           "Origin": BASE,
           "Referer": BASE + "/",
           "User-Agent": HEADERS["User-Agent"]}
    with httpx.Client(timeout=40) as c:
        r = c.post(NOSTO_URL, headers=hdr,
                   json={"query": QUERY, "variables": variables})
        r.raise_for_status()
        return r.json()


def _producto(hit):
    nombre = re.sub(r"\s+", " ", str(hit.get("name") or "")).strip()
    url = str(hit.get("url") or "").strip()
    if url and not url.startswith("http"):
        url = urljoin(BASE, url)
    precio = hit.get("price")            # NUNCA listPrice (es el tachado)
    if not nombre or not url or precio in (None, "", 0):
        return None
    try:
        texto = _fmt(precio, hit.get("priceCurrencyCode") or "EUR")
    except (TypeError, ValueError):
        return None
    return {"nombre": nombre, "precio": texto,
            "imagen": str(hit.get("imageUrl") or "").strip(), "url": url}


def _productos(cuenta, ruta):
    out, vistos = [], set()
    for pagina in range(MAX_PAGINAS):
        try:
            d = _pedir(cuenta, ruta, pagina * TAM_PAGINA)
        except Exception:
            break
        try:
            bloque = d["data"]["search"]["products"]
        except (KeyError, TypeError):
            break
        hits = bloque.get("hits") or []
        for hit in hits:
            prod = _producto(hit)
            if prod is None or prod["url"] in vistos:
                continue
            vistos.add(prod["url"])
            out.append(prod)
        total = int(bloque.get("total") or 0)
        if len(hits) < TAM_PAGINA or len(out) >= total:
            break
    return out


# ── puntos de entrada del contrato KSD ──────────────────────────────────────
async def extract_products(page):
    try:
        html = await page.content()
        url = page.url
    except Exception:
        return []
    return _productos(_cuenta(html), _category_path(url))


async def discover_listing_urls(page, cat_url):
    """Subcategorias enlazadas en el menu; la paginacion la hace la API."""
    try:
        html = await page.content()
    except Exception:
        html = ""
    if not html:
        try:
            with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
                html = c.get(cat_url).text
        except Exception:
            return [cat_url]
    soup = BeautifulSoup(html, "lxml")
    base = cat_url or BASE
    raiz = _category_path(base)
    urls = [base]
    for a in soup.select("a[href]"):
        href = (a.get("href") or "").strip()
        if not href.startswith(raiz + "/"):
            continue
        u = urljoin(base, href)
        if u not in urls:
            urls.append(u)
    return urls[:20]


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
        r = c.get(url)
        r.raise_for_status()
        html, final = r.text, str(r.url)
    return _productos(_cuenta(html), _category_path(final))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(target), ensure_ascii=False))
