# requirements: httpx
# tier: 3
# domain: magicmadhouse.co.uk
"""[magicmadhouse.co.uk] BigCommerce Stencil (tienda s-b4ioc4fed9) cuyo listado
de categoria **no se renderiza en servidor**: el grid lo pinta **Klevu** por
JavaScript. El HTML de `/accessories/deck-protectors/magic-artwork` trae 0
`li.product`, 0 `article.card` y ni un solo `£` fuera de los `<script>`, asi
que cualquier parser de tarjetas CSS devuelve lista vacia y la web parece
"sin precios". No lo esta: hay que hablar con la API de Klevu, que es el mismo
XHR que usa la propia pagina.

Via usada (API interna, sin navegador):

    POST https://eucs25.ksearchnet.com/cs/v2/search
    {"context":{"apiKeys":["klevu-161710301480613427"]},
     "recordQueries":[{"id":"productList","typeOfRequest":"CATNAV",
       "settings":{"query":{"categoryPath":"<ruta>"},
                   "typeOfRecords":["KLEVU_PRODUCT"],
                   "limit":100,"offset":N,"priceFieldSuffix":"GBP"}}]}

La `categoryPath` ("Accessories;Deck Protectors;Magic Artwork") y la apiKey
salen del propio HTML de la categoria (`klevu_page_meta` y `apiKey:`), no van
cableadas; los valores de arriba quedan solo como respaldo.
`limit` acepta 100 (frente a los 24-36 del grid) y `totalResultsFound` dice
cuantas hay: 167 en esa categoria.

## Trampas medidas
- **`rrp` NO es el precio**: es el PVP del fabricante y es MAYOR
  (rrp 23.99 vs price 17.95). La ficha lo confirma: "RRP: £23.99 ... Now
  £17.95 (saved £6.04)". Se emite `price`; `rrp` se ignora, igual que
  `discount` (importe de ahorro).
- **LIBRAS**: `currency`/`storeBaseCurrency` = GBP y la ficha marca el precio
  como `.price--withTax` (£17.95), o sea CON IVA. Se emite con el simbolo £ y
  **sin convertir**: la conversion a euros la hace `app/moneda_utils.py` al
  guardar, y necesita el simbolo. La tienda tiene selector GBP/EUR/USD, pero
  la moneda de cobro es la base (GBP) y es la que se publica.
- **EAN**: Klevu no lo trae. El `sku` es la referencia del fabricante
  ("DS16513") y el `id`/`itemGroupId` es el id de producto de BigCommerce; ni
  uno ni otro son GTIN, asi que **no se emite `ean` ni `asin`**. (El EAN sí
  existe en la ficha, pero eso seria una peticion por producto.)
- `startPrice`/`toPrice` vienen vacios salvo en productos con variantes; si
  `price` esta vacio el producto se descarta antes que publicar un rango.

Sin dato fresco → lista vacia. Nunca cache.

Contrato KSD: `extract_products(page)`, `discover_listing_urls(page, cat_url)`,
`scrape(url)` y `__main__`.
"""
import json
import re
import sys

import httpx

API_URL = "https://eucs25.ksearchnet.com/cs/v2/search"
API_KEY = "klevu-161710301480613427"  # gitleaks:allow - clave publica de Klevu incrustada en la web
BASE = "https://magicmadhouse.co.uk"
LIMITE = 100          # por peticion; el grid del tema solo pide 24
MAX_PRODUCTOS = 300   # 3 peticiones como mucho por categoria

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36")

SIMBOLO = {"GBP": "£", "EUR": "€", "USD": "$"}


def _headers_html():
    return {"User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-GB,en;q=0.9",
            "Accept-Encoding": "gzip, deflate, br",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none", "Sec-Fetch-User": "?1",
            "Referer": BASE + "/"}


def _headers_api():
    return {"User-Agent": UA, "Accept": "application/json",
            "Content-Type": "application/json",
            "Accept-Language": "en-GB,en;q=0.9",
            "Origin": BASE, "Referer": BASE + "/"}


# ── lectura del HTML de la categoria ───────────────────────────────────────
def _cfg_desde_html(html):
    """(categoryPath, apiKey, api_url, moneda) sacados del HTML de la categoria."""
    cat = ""
    m = re.search(r"'categoryName'\s*:\s*'([^']+)'", html or "")
    if not m:
        m = re.search(r'klevu_pageCategory\s*=\s*"([^"]+)"', html or "")
    if m:
        cat = m.group(1).strip()
    key = API_KEY
    m = re.search(r'apiKey\s*:\s*"(klevu-[0-9A-Za-z\-]+)"', html or "")
    if m:
        key = m.group(1)
    url = API_URL
    m = re.search(r'search\s*:\s*"(https://[^"]+/cs/v2/search)"', html or "")
    if m:
        url = m.group(1)
    mon = "GBP"
    m = re.search(r'klevu_currentCurrencyCode\s*=\s*"([A-Z]{3})"', html or "")
    if m:
        mon = m.group(1)
    return cat, key, url, mon


def _query(url, key, cat, moneda, offset, limite):
    return {"context": {"apiKeys": [key]},
            "recordQueries": [{
                "id": "productList",
                "typeOfRequest": "CATNAV",
                "settings": {
                    "query": {"categoryPath": cat},
                    "typeOfRecords": ["KLEVU_PRODUCT"],
                    "limit": limite, "offset": offset,
                    "priceFieldSuffix": moneda,
                    "typeOfSearch": "WILDCARD_AND"}}]}


def _precio(rec, moneda):
    """Precio de VENTA con su simbolo. `rrp` (PVP del fabricante, mas alto) y
    `discount` (importe de ahorro) se ignoran a proposito."""
    for campo in ("price_" + moneda, "price", "salePrice", "basePrice"):
        v = str(rec.get(campo) or "").strip()
        if not v:
            continue
        try:
            n = float(v.replace(",", ""))
        except ValueError:
            continue
        if n <= 0:
            continue
        sim = SIMBOLO.get((rec.get("currency") or moneda).upper(), "")
        return f"{sim}{n:,.2f}"
    return ""


def _producto(rec, moneda):
    nombre = re.sub(r"\s+", " ", str(rec.get("name") or "")).strip()
    precio = _precio(rec, moneda)
    if not (nombre and precio):
        return None
    url = str(rec.get("url") or "").strip()
    if url and not url.startswith("http"):
        url = BASE + ("" if url.startswith("/") else "/") + url
    img = str(rec.get("imageUrl") or rec.get("image") or "").strip()
    if img.startswith("//"):
        img = "https:" + img
    # sin `ean`: el sku es referencia de fabricante y el id es de BigCommerce.
    # sin `asin`: nunca.
    return {"nombre": nombre, "precio": precio, "imagen": img, "url": url or BASE}


def _recoger(client, api_url, key, cat, moneda):
    out, vistos, offset = [], set(), 0
    while offset < MAX_PRODUCTOS:
        r = client.post(api_url, json=_query(api_url, key, cat, moneda, offset, LIMITE))
        if r.status_code != 200:
            break
        try:
            qr = r.json()["queryResults"][0]
        except Exception:
            break
        recs = qr.get("records") or []
        total = (qr.get("meta") or {}).get("totalResultsFound") or 0
        for rec in recs:
            p = _producto(rec, moneda)
            if p and p["url"] not in vistos:
                vistos.add(p["url"])
                out.append(p)
        offset += LIMITE
        if len(recs) < LIMITE or offset >= total:
            break
    return out


def scrape(url):
    with httpx.Client(headers=_headers_html(), follow_redirects=True, timeout=40) as c:
        r = c.get(url)
        if r.status_code != 200:
            return []
        cat, key, api_url, moneda = _cfg_desde_html(r.text)
    if not cat:
        return []
    with httpx.Client(headers=_headers_api(), follow_redirects=True, timeout=40) as c:
        return _recoger(c, api_url, key, cat, moneda)


# ── contrato KSD ───────────────────────────────────────────────────────────
async def extract_products(page):
    try:
        html = await page.content()
    except Exception:
        return []
    cat, key, api_url, moneda = _cfg_desde_html(html)
    if not cat:
        return []
    out, vistos, offset = [], set(), 0
    async with httpx.AsyncClient(headers=_headers_api(), follow_redirects=True,
                                 timeout=40) as c:
        while offset < MAX_PRODUCTOS:
            r = await c.post(api_url, json=_query(api_url, key, cat, moneda, offset, LIMITE))
            if r.status_code != 200:
                break
            try:
                qr = r.json()["queryResults"][0]
            except Exception:
                break
            recs = qr.get("records") or []
            total = (qr.get("meta") or {}).get("totalResultsFound") or 0
            for rec in recs:
                p = _producto(rec, moneda)
                if p and p["url"] not in vistos:
                    vistos.add(p["url"])
                    out.append(p)
            offset += LIMITE
            if len(recs) < LIMITE or offset >= total:
                break
    return out


async def discover_listing_urls(page, cat_url):
    # La API devuelve la categoria entera por `offset`, no hay que paginar URLs.
    return [cat_url]


if __name__ == "__main__":
    target = (sys.argv[1] if len(sys.argv) > 1
              else "https://magicmadhouse.co.uk/accessories/deck-protectors/magic-artwork")
    print(json.dumps(scrape(target), ensure_ascii=False))
