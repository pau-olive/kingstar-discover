# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: trotec.com
"""Trotec (fabricante aleman que ADEMAS vende directo, D2C).

www.trotec.com es solo un selector de idioma sin catalogo: las tiendas reales
viven en subdominios por pais, `https://<pais>.trotec.com/shop/...`, y son
**Magento 2 con el listado renderizado por Algolia InstantSearch** (Alpine.js).
El HTML de la categoria NO trae los productos: solo las plantillas `x-for` y un
`window.algoliaConfig` con la app, la apiKey publica (de busqueda) y el `path`
de la categoria. Por eso se lee ese config y se consulta la API de Algolia, que
es la misma que usa la web (orden de preferencia: API interna primero).

Trampas comprobadas el 02/10/2026 en de.trotec.com:
- La apiKey de `algoliaConfig` es una *secured key* con `validUntil` de ~1 dia:
  NUNCA cablearla, se saca del HTML en cada ejecucion.
- `price.EUR.default_formated` es el precio de VENTA **con IVA**. Verificado en
  ficha: feuchtemessgeraet-feuchteindikator-bm31 muestra 74,99 € con el rotulo
  "Inkl. gesetzlicher MwSt. (63,02 € exkl. MwSt.)" y el DOM lleva
  data-price-amount-incl-tax="74.99". El listado renderizado muestra lo mismo
  (14,99 € de venta frente a 29,99 € tachado y "-50%").
- `price.EUR.default_original_formated` es el TACHADO (PVP antes de la rebaja):
  no se emite nunca.
- La tienda tiene vista neta para empresas (`$store.priceType.inclTax`), pero el
  valor de Algolia es el bruto, que es el que ve un particular.
- `price_on_request` = "Preis auf Anfrage": sin precio comprable -> se descarta.
- El catalogo NO publica EAN/GTIN en el listado (solo `sku`, de 10 cifras, que
  no es un GTIN). El `gtin` existe en la ficha, pero no se emite desde el
  listado: nunca se inventa. `asin` jamas.
- Moneda: la del `currencyCode` de la tienda (EUR en de/at/es/it/fr/nl/be...,
  CHF en ch, PLN en pl...). El precio va con su simbolo, sin convertir.
"""
import json
import re
import sys
import urllib.parse as _up
from urllib.parse import urlsplit

import httpx

BASE = "https://de.trotec.com/shop/"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-User": "?1",
    "Sec-Fetch-Dest": "document",
    "sec-ch-ua": '"Chromium";v="140", "Not=A?Brand";v="24", "Google Chrome";v="140"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

_IDIOMAS = {"de": "de-DE,de;q=0.9", "at": "de-AT,de;q=0.9", "ch": "de-CH,de;q=0.9",
            "es": "es-ES,es;q=0.9", "it": "it-IT,it;q=0.9", "fr": "fr-FR,fr;q=0.9",
            "nl": "nl-NL,nl;q=0.9", "be": "nl-BE,nl;q=0.9", "pl": "pl-PL,pl;q=0.9",
            "uk": "en-GB,en;q=0.9", "pt": "pt-PT,pt;q=0.9", "se": "sv-SE,sv;q=0.9",
            "dk": "da-DK,da;q=0.9", "no": "nb-NO,nb;q=0.9", "fi": "fi-FI,fi;q=0.9",
            "cz": "cs-CZ,cs;q=0.9", "hu": "hu-HU,hu;q=0.9", "hr": "hr-HR,hr;q=0.9",
            "ro": "ro-RO,ro;q=0.9", "tr": "tr-TR,tr;q=0.9"}
_SIMBOLO = {"EUR": "€", "CHF": "CHF", "PLN": "zł", "GBP": "£", "SEK": "kr",
            "DKK": "kr", "NOK": "kr", "CZK": "Kč", "HUF": "Ft", "RON": "lei",
            "TRY": "₺", "HRK": "kn"}
MAX_PAGINAS = 10
HITS = 100


def _headers(url):
    h = dict(HEADERS)
    host = urlsplit(url or BASE).netloc.split(".")[0].lower()
    h["Accept-Language"] = _IDIOMAS.get(host, "en-GB,en;q=0.9")
    return h


# ── algoliaConfig: el unico sitio donde estan app, key, indice y categoria ──
def _bloque_json(texto, inicio):
    """Recorta el objeto JSON que empieza en `inicio` contando llaves."""
    depth, en_str, esc = 0, False, False
    for j in range(inicio, len(texto)):
        c = texto[j]
        if en_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                en_str = False
            continue
        if c == '"':
            en_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return texto[inicio:j + 1]
    return ""


def _algolia_config(html):
    m = re.search(r"window\.algoliaConfig\s*=\s*\{", html or "")
    if not m:
        return None
    raw = _bloque_json(html, m.end() - 1)
    try:
        return json.loads(raw)
    except Exception:
        return None


def _consulta(cfg, pagina=0):
    """Una pagina de la categoria tal como la pide la propia web."""
    app = cfg.get("applicationId")
    key = cfg.get("apiKey")
    indice = (cfg.get("indexName") or "") + "_products"
    path = ((cfg.get("request") or {}).get("path") or "").strip()
    if not (app and key and indice and path):
        return None
    filtros = json.dumps([["categoryPageId:" + path]], ensure_ascii=False)
    params = ("query=&hitsPerPage=%d&page=%d&facetFilters=%s"
              % (HITS, pagina, _up.quote(filtros)))
    cuerpo = {"requests": [{"indexName": indice, "params": params}]}
    h = {"x-algolia-application-id": app, "x-algolia-api-key": key,
         "Content-Type": "application/json",
         "User-Agent": HEADERS["User-Agent"],
         "Referer": "https://" + (urlsplit(cfg.get("baseUrl") or BASE).netloc) + "/",
         "Origin": "https://" + (urlsplit(cfg.get("baseUrl") or BASE).netloc)}
    url = f"https://{app}-dsn.algolia.net/1/indexes/*/queries"
    with httpx.Client(timeout=30, follow_redirects=True) as c:
        r = c.post(url, json=cuerpo, headers=h)
    if r.status_code != 200:
        return None
    try:
        return r.json()["results"][0]
    except Exception:
        return None


# ── de hit de Algolia a producto KSD ────────────────────────────────────────
def _fmt(valor, simbolo):
    s = f"{float(valor):,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")
    return f"{s} {simbolo}".strip()


_AFIRMA = {"ja", "yes", "oui", "si", "sí", "sim", "tak", "da", "igen",
           "kyllä", "evet", "1", "true", "ano", "yep"}


def _si(valor):
    """Banderas de Magento: llegan como texto localizado ('Ja'/'Nein'), no bool.
    Un `if hit["price_on_request"]` a secas descarta TODO el catalogo porque
    'Nein' es truthy."""
    if isinstance(valor, bool):
        return valor
    return str(valor or "").strip().lower() in _AFIRMA


def _imagen(hit):
    """`image_url`/`thumbnail_url` traen el placeholder de Magento
    (trotec-fallback-image) en buena parte del catalogo; la buena esta en el
    CDN propio. Antes de emitir un placeholder, no se emite nada."""
    for clave in ("trotec_thumbnail_image_url", "image_url", "thumbnail_url"):
        v = (hit.get(clave) or "").strip()
        if v and not re.search(r"placeholder|fallback-image", v, re.I):
            return v
    return ""


def _producto(hit, cfg):
    if _si(hit.get("price_on_request")):
        return None                      # "Preis auf Anfrage": no hay precio real
    moneda = cfg.get("currencyCode") or "EUR"
    simbolo = cfg.get("currencySymbol") or _SIMBOLO.get(moneda, moneda)
    bloque = (hit.get("price") or {}).get(moneda) or {}
    # `default` es el precio de venta CON IVA; `default_original_formated` es el
    # tachado y `special_price` del hit viene NETO: ninguno de los dos se usa.
    try:
        valor = float(bloque.get("default"))
    except (TypeError, ValueError):
        valor = 0.0
    if valor <= 0:
        return None                      # sin importe comprable no se emite nada
    precio = (bloque.get("default_formated") or "").strip() or _fmt(valor, simbolo)
    precio = re.sub(r"\s+", " ", precio.replace("\xa0", " ")).strip()
    if not re.search(r"\d", precio):
        return None
    if not re.search(r"[€$£]|CHF|PLN|zł|kr|Kč|Ft|lei|₺", precio):
        precio = f"{precio} {simbolo}".strip()
    nombre = re.sub(r"\s+", " ", (hit.get("name") or "").replace("\xa0", " ")).strip()
    url = (hit.get("url") or "").strip()
    imagen = _imagen(hit)
    if not (nombre and precio and url):
        return None
    # sin `ean`: el listado no publica GTIN (sku de 10 cifras no lo es).
    # sin `asin`: jamas se inventa.
    return {"nombre": nombre, "precio": precio, "imagen": imagen, "url": url}


def _productos_de(resultado, cfg):
    out, vistos = [], set()
    for hit in (resultado or {}).get("hits") or []:
        p = _producto(hit, cfg)
        if p and p["url"] not in vistos:
            vistos.add(p["url"])
            out.append(p)
    return out


# ── puntos de entrada del contrato KSD ──────────────────────────────────────
async def extract_products(page):
    """Productos de la categoria ya abierta. Sin dato fresco -> lista vacia."""
    try:
        html = await page.content()
    except Exception:
        return []
    cfg = _algolia_config(html)
    if not cfg:
        return []
    res = _consulta(cfg, 0)
    if not res:
        return []
    return _productos_de(res, cfg)


async def discover_listing_urls(page, cat_url):
    """La categoria y sus paginas siguientes (Algolia pagina con ?page=N)."""
    urls = [cat_url]
    try:
        html = await page.content()
    except Exception:
        html = ""
    if not html:
        html = _get(cat_url)
    cfg = _algolia_config(html)
    if not cfg:
        return urls
    res = _consulta(cfg, 0)
    total = int((res or {}).get("nbPages") or 1)
    sep = "&" if "?" in (cat_url or "") else "?"
    for n in range(1, min(total, MAX_PAGINAS)):
        urls.append(f"{cat_url}{sep}page={n + 1}")
    return urls


def _get(url):
    with httpx.Client(headers=_headers(url), follow_redirects=True, timeout=40) as c:
        r = c.get(url)
        r.raise_for_status()
        return r.text


def scrape(url):
    """Para probar y para standalone: HTML de la categoria -> config -> Algolia."""
    html = _get(url)
    cfg = _algolia_config(html)
    if not cfg:
        return []
    m = re.search(r"[?&]page=(\d+)", url or "")
    pagina = max(0, int(m.group(1)) - 1) if m else 0
    res = _consulta(cfg, pagina)
    return _productos_de(res, cfg)


def scrape_all(url, max_paginas=MAX_PAGINAS):
    html = _get(url)
    cfg = _algolia_config(html)
    if not cfg:
        return []
    out, vistos = [], set()
    for n in range(0, max_paginas):
        res = _consulta(cfg, n)
        lote = _productos_de(res, cfg)
        if not lote:
            break
        for p in lote:
            if p["url"] not in vistos:
                vistos.add(p["url"])
                out.append(p)
        if n + 1 >= int((res or {}).get("nbPages") or 1):
            break
    return out


if __name__ == "__main__":
    destino = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(destino), ensure_ascii=False))
