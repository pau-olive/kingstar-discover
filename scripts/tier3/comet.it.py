# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: comet.it
"""comet.it (Comet, electrodomesticos y electronica en Italia) — plataforma
propia sobre "Flex" (`/flex/Extensions/...`, Alpine.js), NO es Magento,
Shopware, PrestaShop ni Shopify. El HTML de la categoria NO trae ni un precio:
la rejilla la pinta un widget de ALGOLIA en el navegador.

API INTERNA (por eso tier3, sin navegador): la propia pagina de categoria
publica las credenciales publicas de busqueda y el filtro de la categoria en un
`<script id="js-app-..." type="application/json">`:

    {"algolia":{"appId":"...","appKey":"..."},
     "hierarchicalMenu":{"hierarchicalCategories.lvl0":
        ["Console e Games","Playstation","Giochi PS5"]},
     "indexes":{"prodotti":{"main":"products", ...}}}

Con eso se llama a `https://<appid>-dsn.algolia.net/1/indexes/<index>/query`
filtrando por `hierarchicalCategories.lvlN` (la ruta se reconstruye uniendo los
niveles con " > ", que es como estan indexados). Nada esta cableado: appId,
appKey, indice y categoria se leen del HTML en cada llamada.

PRECIO: `pFinale` es el precio de venta final. Verificado contra la ficha del
producto rebajado "Koch Media Onimusha: Way Of The Sword Ps5":
`c-cd-acquista__prezzo-finale` = 71,78 € = `pFinale`, mientras
`c-cd-acquista__prezzo-iniziale` (tachado, -10,3 %) = 79,99 € = `pListino`.
Descartados a proposito:
  - `pListino`     -> precio de lista / TACHADO.
  - `pConsigliato` -> PVP recomendado del fabricante (80,99 € en un articulo
                      que se vende a 66,64 €).
  - `pDelta` / `pDeltaPC` -> importe y porcentaje de AHORRO, no un precio.
Moneda: EUR, con IVA (B2C italiano). Se emite con su simbolo, sin convertir.

EAN: el campo `eans` del indice es una lista de GTIN reales
(p.ej. 5055060906477); se valida digito de control y prefijo antes de emitirlo.
`sku`/`objectID` son referencias internas de Comet y NUNCA se emiten como ean,
ni se emite `asin`.

Paginacion: por el parametro `page` de Algolia; `scrape` ya trae hasta
`hitsPerPage` 200 de una sola peticion, asi que una categoria normal entra
entera en una llamada.
"""
import json
import re
import sys
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.comet.it"
HITS = 200
MAX_PAGINAS_ALGOLIA = 5

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
}

_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                 "25", "26", "27", "28", "29")


# ── EAN (mismas reglas que backend/app/ean_utils.py) ────────────────────────
def _gtin_ok(code):
    d = [int(x) for x in code]
    cuerpo = d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == d[-1]


def normalizar_ean(valor):
    c = re.sub(r"\D", "", str(valor or ""))
    if len(c) not in (8, 12, 13, 14) or set(c) == {"0"}:
        return None
    if not _gtin_ok(c):
        return None
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _RESTRINGIDOS:
        return None
    return c


def _fmt(valor):
    s = f"{float(valor):,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")
    return f"{s} €"


# ── configuracion de Algolia que publica la propia pagina ───────────────────
def _config(html):
    soup = BeautifulSoup(html, "lxml")
    for sc in soup.select('script[type="application/json"]'):
        crudo = sc.string or sc.get_text() or ""
        if '"algolia"' not in crudo:
            continue
        try:
            d = json.loads(crudo)
        except ValueError:
            continue
        alg = d.get("algolia") or {}
        app = (alg.get("appId") or "").strip()
        key = (alg.get("appKey") or alg.get("apiKey") or "").strip()
        if not (app and key):
            continue
        indice = "products"
        try:
            indice = d["indexes"]["prodotti"]["main"] or indice
        except (KeyError, TypeError):
            pass
        niveles = []
        hm = d.get("hierarchicalMenu") or {}
        for v in hm.values():
            if isinstance(v, list) and v:
                niveles = [str(x) for x in v]
                break
        return {"app": app, "key": key, "indice": indice, "niveles": niveles}
    return None


def _consulta(cfg, pagina):
    filtros = []
    if cfg["niveles"]:
        nivel = len(cfg["niveles"]) - 1
        ruta = " > ".join(cfg["niveles"])
        filtros = [[f"hierarchicalCategories.lvl{nivel}:{ruta}"]]
    params = f"hitsPerPage={HITS}&page={pagina}"
    if filtros:
        params += "&facetFilters=" + json.dumps(filtros, ensure_ascii=False)
    url = f"https://{cfg['app'].lower()}-dsn.algolia.net/1/indexes/{cfg['indice']}/query"
    hdr = {"x-algolia-application-id": cfg["app"],
           "x-algolia-api-key": cfg["key"],
           "Content-Type": "application/json",
           "Origin": BASE,
           "Referer": BASE + "/",
           "User-Agent": HEADERS["User-Agent"]}
    with httpx.Client(timeout=40) as c:
        r = c.post(url, headers=hdr, json={"params": params})
        r.raise_for_status()
        return r.json()


def _producto(hit):
    nombre = re.sub(r"\s+", " ", str(hit.get("name") or "")).strip()
    precio = hit.get("pFinale")          # NUNCA pListino/pConsigliato/pDelta
    if precio in (None, "", 0):
        return None
    try:
        texto = _fmt(precio)
    except (TypeError, ValueError):
        return None
    url = str(hit.get("url") or "").strip()
    if url and not url.startswith("http"):
        url = urljoin(BASE, url)
    if not (nombre and url):
        return None
    prod = {"nombre": nombre, "precio": texto,
            "imagen": str(hit.get("image") or "").strip(), "url": url}
    for valor in (hit.get("eans") or []):
        ean = normalizar_ean(valor)
        if ean:
            prod["ean"] = ean            # sin `asin`, y nunca el sku interno
            break
    return prod


def _desde_html(html):
    cfg = _config(html)
    if not cfg:
        return []
    out, vistos = [], set()
    for pagina in range(MAX_PAGINAS_ALGOLIA):
        try:
            d = _consulta(cfg, pagina)
        except Exception:
            break
        hits = d.get("hits") or []
        for hit in hits:
            prod = _producto(hit)
            if prod is None or prod["url"] in vistos:
                continue
            vistos.add(prod["url"])
            out.append(prod)
        if pagina + 1 >= int(d.get("nbPages") or 1):
            break
    return out


# ── puntos de entrada del contrato KSD ──────────────────────────────────────
async def extract_products(page):
    """Sin cache: si la pagina no publica la config de Algolia, lista vacia."""
    try:
        html = await page.content()
    except Exception:
        return []
    return _desde_html(html)


async def discover_listing_urls(page, cat_url):
    """Las subcategorias enlazadas; la paginacion la resuelve Algolia dentro."""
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
    urls = [base]
    for a in soup.select("div.--prods a[href]"):
        u = urljoin(base, a.get("href") or "")
        if u.startswith(BASE) and "-prdtt" not in u and u not in urls:
            urls.append(u)
    return urls[:20]


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
        r = c.get(url)
        r.raise_for_status()
        return _desde_html(r.text)


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(target), ensure_ascii=False))
