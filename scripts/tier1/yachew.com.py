# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: yachew.com
"""Scraper GENERICO para tiendas Shopify (no es un script por web).

Correcciones plegadas el 2026-10-02 desde las copias de la tanda de
recuperadas, donde se detectaron dos fallos:
  - _num() se comia el separador final: "£12.49 ex. VAT" devolvia 1249.0,
    y el cruce DOM/JSON creia que products.json estaba desviado x100.
  - _in_noise() subia por TODOS los ancestros: el <ul> del grid de
    petplanet.co.uk se llama "collection-quick-add-bulk" y casaba con la
    pista "quick-add", dejando el DOM a cero (y sin DOM no hay cruce que
    detecte precios netos). Ahora la subida para en el contenedor del grid.


Todo lo que depende de la tienda se deduce de la propia URL que recibe
(`page.url` / el argumento de `scrape`): dominio, prefijo de idioma del
mercado (`/es/`, `/en-gb/`...), handle de la coleccion, moneda. No hay
ninguna constante con un dominio concreto, asi que el mismo fichero sirve
para todas las candidatas Shopify de KSD.

Orden de extraccion (de mas fiable a menos)
-------------------------------------------
1. **`/collections/<handle>/products.json?limit=250&page=N`** — el endpoint
   publico del Storefront. Es la mejor fuente y la razon de ser de este
   script:
     - devuelve hasta **250 productos por peticion** (el DOM suele pintar
       24/36/51), asi que una sola llamada cubre varias paginas del listado;
     - el nombre viene **completo** (nunca truncado con "…");
     - trae `variants[].price`, `variants[].compare_at_price`,
       `variants[].available`, `variants[].sku`, a veces `variants[].barcode`,
       e `images[].src` a resolucion original (sin placeholders de lazyload).
   Si la URL es la raiz de la tienda (o no hay `/collections/<handle>/`) se
   usa `<base>/products.json`, que lista el catalogo entero.

2. **DOM del listado** cuando `products.json` esta desactivado (403/404/HTML)
   o la URL lleva filtros de tag. Se acota **siempre al contenedor del grid**
   (`#product-grid`, `ul.product-grid`, `.collection .grid`, ...) y nunca a
   toda la pagina: los temas Shopify meten carruseles de "tambien te puede
   interesar", logos de fabricantes y productos recomendados en el footer que
   si no se acota entran como productos de la categoria.

3. **JSON-LD `ItemList`/`Product`** del listado como relleno de nombre y EAN
   (`gtin13`) cuando el tema lo emite.

Reglas duras
------------
- **Precio de venta = `variants[].price`.** `compare_at_price` es el
  **tachado** y NO se emite como precio. Ojo al caso real medido en
  apohealth.de: en 186 de 250 productos `compare_at_price` era *menor* que
  `price` (restos de precios viejos, no rebajas). Por eso solo se publica
  `precio_anterior` cuando `compare_at_price > price`; en cualquier otro
  caso se ignora. Se emite el precio de la variante **disponible mas
  barata** (y si ninguna esta disponible, la mas barata a secas), que es lo
  que pinta Shopify en la tarjeta del listado ("desde X").
- **EAN**: solo se emite si pasa el digito de control GTIN-8/12/13/14, no es
  todo ceros y no lleva prefijo de circulacion restringida (02, 04, 20-29,
  codigos internos de tienda). UPC-12 se normaliza a GTIN-13. Mismo criterio
  que `backend/app/ean_utils.py`. Fuentes, en este orden:
    1. `variants[].barcode`;
    2. **EAN-13 embebido en el SKU** (`MS-8412345678901`, `EAN8412345678901`):
       caso real de multishop.pt, donde `products.json` no trae `barcode`.
       solo se aceptan rachas de 13/14 digitos y se rechazan las que huelen
       a id interno (menos de 5 digitos distintos, o terminadas en 4 ceros):
       keipper.shop tiene SKUs de 12 cifras como "135091000000" que pasan el
       checksum por casualidad;
    3. EAN **etiquetado** en `body_html` ("EAN: 5010996360274", caso
       toyplanet.com) o un `tag` que es literalmente el EAN-13 (caso
       inpexopcion.com), y solo si el producto tiene **una sola variante**:
       la descripcion y los tags describen el producto, no la variante, y con
       tallas/colores el codigo no corresponderia al precio emitido.
  El EAN sale siempre de la **misma variante** cuyo precio se publica.
  Nunca se deriva el EAN de la URL ni de un id numerico suelto.
- **Nunca se emite `asin`**: el `id` de Shopify no es un ASIN y provocaria
  matches falsos contra Amazon.
- **Mercado y moneda** (lo mas delicado de Shopify Markets): sin fijar nada,
  `products.json` devuelve el precio del mercado que GeoIP decida en cada
  peticion, y el MISMO articulo vuelve con dos precios distintos entre
  llamadas (medido en escentual.com: 178.00 y 245.00). La solucion es pedir
  `products.json?...&country=XX` con el pais del mercado que la tienda nos
  esta sirviendo (leido del HTML: `Shopify.country`, el `country_code` del
  formulario /localization...). Con el pais fijado, el precio del JSON coincide
  exactamente con el que pinta el HTML (verificado en escentual.com,
  hogiesonline.co.uk y e-trena.de). La moneda sale del
  `Shopify.currency.active` del mismo HTML, nunca de `/meta.json`, que da la
  moneda BASE de la tienda: e-trena.de es la misma tienda que trena.pl y
  `/meta.json` dice PLN mientras factura en EUR.
- **products.json sin impuestos**: hay tiendas donde el JSON trae el precio
  neto aunque la ficha pinte el precio con IVA (inpexopcion.com: 6.38 en el
  JSON, 7.72 en la ficha = x1,21). Para no publicar un precio un 21% por
  debajo, se cruzan los precios comunes entre el JSON y el DOM del mismo
  listado; si aparece una desviacion sistematica se publica el **DOM**, que
  trae menos productos pero el precio de verdad, y `discover_listing_urls`
  pagina entonces como el DOM y no de 250 en 250.
- **Paginacion**: Shopify pagina por `?page=N` y `products.json` acepta el
  mismo parametro, de modo que la pagina N del JSON (limit=250) cubre los
  productos [(N-1)*250+1 .. N*250] sin solape ni huecos con la N-1.
  `discover_listing_urls` mide cuantas paginas de 250 existen de verdad
  (pide la siguiente y comprueba que trae productos nuevos) en vez de
  fiarse de un `?page=N` que el servidor podria ignorar.

Contrato KSD: `extract_products(page)`, `discover_listing_urls(page, cat_url)`,
`scrape(url)` y bloque `__main__`.
"""
from __future__ import annotations

import json
import re
import sys
from urllib.parse import urljoin, urlparse, urlunparse, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

# ── HTTP ──────────────────────────────────────────────────────────────────

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

_TLD_LANG = {
    "de": "de-DE,de;q=0.9", "at": "de-AT,de;q=0.9", "ch": "de-CH,de;q=0.9",
    "es": "es-ES,es;q=0.9", "pt": "pt-PT,pt;q=0.9", "fr": "fr-FR,fr;q=0.9",
    "it": "it-IT,it;q=0.9", "nl": "nl-NL,nl;q=0.9", "be": "nl-BE,nl;q=0.9",
    "se": "sv-SE,sv;q=0.9", "dk": "da-DK,da;q=0.9", "fi": "fi-FI,fi;q=0.9",
    "no": "nb-NO,nb;q=0.9", "pl": "pl-PL,pl;q=0.9", "uk": "en-GB,en;q=0.9",
    "ie": "en-IE,en;q=0.9", "eu": "en-GB,en;q=0.9",
}
_TLD_CURRENCY = {
    "se": "SEK", "dk": "DKK", "no": "NOK", "pl": "PLN", "ch": "CHF",
    "uk": "GBP", "co.uk": "GBP", "cz": "CZK", "hu": "HUF", "com": "EUR",
}
_CURRENCY_SYMBOL = {"EUR": "€", "GBP": "£", "USD": "$", "SEK": "kr",
                    "DKK": "kr", "NOK": "kr", "PLN": "zł", "CHF": "CHF",
                    "CZK": "Kč", "HUF": "Ft", "RON": "lei", "BGN": "лв"}
# monedas que se escriben con el simbolo delante
_CURRENCY_PREFIX = ("GBP", "USD", "CHF")


def _tld(url: str) -> str:
    host = urlparse(url).netloc.lower()
    if host.endswith(".co.uk"):
        return "co.uk"
    return host.rsplit(".", 1)[-1] if "." in host else ""


def headers_for(url: str) -> dict:
    return {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": _TLD_LANG.get(_tld(url), "en-US,en;q=0.9"),
        "Accept-Encoding": "gzip, deflate",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
    }


def _default_currency(url: str) -> str:
    return _TLD_CURRENCY.get(_tld(url), "EUR")


# ── EAN / GTIN (criterio de backend/app/ean_utils.py) ─────────────────────

_PREFIJOS_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                          "25", "26", "27", "28", "29")
_LONGITUDES_VALIDAS = (8, 12, 13, 14)


def _solo_digitos(valor) -> str:
    return "".join(c for c in str(valor or "") if c.isdigit())


def _checksum_valido(codigo: str) -> bool:
    c = _solo_digitos(codigo)
    if len(c) not in _LONGITUDES_VALIDAS:
        return False
    digitos = [int(x) for x in c]
    control = digitos[-1]
    cuerpo = digitos[:-1][::-1]
    suma = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == control


def normalizar_ean(valor) -> str:
    """GTIN utilizable, o "" si el codigo no sirve (no se emite basura)."""
    c = _solo_digitos(valor)
    if not c or len(c) not in _LONGITUDES_VALIDAS:
        return ""
    if set(c) == {"0"}:
        return ""
    if not _checksum_valido(c):
        return ""
    if len(c) == 12:
        c = "0" + c
    if len(c) >= 2 and c[:2] in _PREFIJOS_RESTRINGIDOS:
        return ""
    return c


# rachas de 13-14 digitos dentro de un SKU: "MS-8412345678901", "EAN8412345678901"
# (12 digitos queda fuera a proposito: los ids internos de 12 cifras de
#  keipper.shop tipo "135091000000" pasaban el checksum por casualidad)
_SKU_RUN_RE = re.compile(r"(?<!\d)(\d{13,14})(?!\d)")


def _parece_id_interno(codigo: str) -> bool:
    """Descarta rachas que son ids de tienda disfrazados de EAN.

    Un GTIN real reparte los digitos; los ids internos acaban en ceros
    ('135091000000') o repiten muy pocos digitos distintos.
    """
    c = _solo_digitos(codigo)
    if len(c) < 8:
        return True
    if len(set(c)) < 5:
        return True
    if c.endswith("0000"):
        return True
    return False
# EAN explicitamente etiquetado en body_html / tags
_EAN_LABEL_RE = re.compile(
    r"(?:ean(?:[\s-]?13)?|gtin(?:[\s-]?1[34])?|barcode|c[oó]digo\s+de\s+barras|"
    r"codice\s+a\s+barre|strichcode)\s*[:#]?\s*</?[a-z/ ]{0,20}>?\s*(\d{8,14})",
    re.I)


def _ean_de_sku(sku) -> str:
    """EAN-13 embebido en el SKU (caso multishop.pt: 'MS-<ean13>')."""
    for run in _SKU_RUN_RE.findall(str(sku or "")):
        if _parece_id_interno(run):
            continue
        ean = normalizar_ean(run)
        if ean:
            return ean
    return ""


def _ean_etiquetado(texto) -> str:
    for m in _EAN_LABEL_RE.finditer(str(texto or "")):
        if _parece_id_interno(m.group(1)):
            continue
        ean = normalizar_ean(m.group(1))
        if ean:
            return ean
    return ""


def _ean_de_tag(tag) -> str:
    """Tag que es literalmente el EAN ('8436604226034'), caso inpexopcion.com."""
    t = str(tag or "").strip()
    if not re.fullmatch(r"\d{13,14}", t) or _parece_id_interno(t):
        return ""
    return normalizar_ean(t)


# ── precio ────────────────────────────────────────────────────────────────

_MONEY_RE = re.compile(r"\d[\d\s.,  ]*\d|\d")


def _to_float(value):
    try:
        return float(str(value).replace(",", ".").strip())
    except (TypeError, ValueError):
        return None


def _fmt_price(value, currency="EUR") -> str:
    """Texto limpio y sin separador de miles ('1234.56 €').

    Sin miles el parser de KSD (`take_first_price`, que toma el ultimo
    separador como decimal) no puede equivocarse con 1.234 vs 1,234.
    """
    num = _to_float(value)
    if num is None:
        return str(value or "").strip()
    cur = (currency or "EUR").upper()
    sym = _CURRENCY_SYMBOL.get(cur, cur)
    txt = f"{num:.2f}"
    return f"{sym}{txt}" if cur in _CURRENCY_PREFIX else f"{txt} {sym}"


def _has_money(text: str) -> bool:
    return bool(_MONEY_RE.search(text or ""))


def _clean_price_text(text: str) -> str:
    txt = re.sub(r"\s+", " ", (text or "").replace(" ", " ")).strip()
    # quita etiquetas de accesibilidad de los temas Shopify
    txt = re.sub(r"(?i)\b(sale price|regular price|precio (?:habitual|de venta|rebajado)|"
                 r"prezzo (?:di saldo|normale|scontato)|preço (?:promocional|normal)|"
                 r"normaler preis|sonderpreis|angebotspreis|prix (?:normal|réduit)|"
                 r"unit price|per|from|desde|ab|a partir de|dal|da|des|vanaf|fr[åa]n)\b",
                 " ", txt)
    txt = re.sub(r"\s+", " ", txt).strip(" :·|")
    return txt


# ── URL / coleccion ───────────────────────────────────────────────────────

def _base_root(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme or 'https'}://{p.netloc}"


def _split_locale(path: str) -> tuple:
    """Separa el prefijo de mercado Shopify ('/es', '/en-gb') del resto."""
    parts = [x for x in path.split("/") if x]
    if parts and re.fullmatch(r"[a-z]{2}(?:-[a-z]{2})?", parts[0]) \
            and parts[0] not in ("collections", "products", "pages"):
        return "/" + parts[0], "/" + "/".join(parts[1:])
    return "", "/" + "/".join(parts)


def _collection_info(url: str) -> tuple:
    """(prefijo_json, handle, exacta) para construir products.json.

    `prefijo_json` ya incluye el prefijo de idioma y, si la hay, la coleccion.
    `exacta` es False cuando la URL lleva segmentos extra (filtro por tag),
    en cuyo caso products.json devolveria un superconjunto y conviene el DOM.
    """
    p = urlparse(url)
    locale, rest = _split_locale(p.path)
    root = _base_root(url) + locale
    segs = [x for x in rest.split("/") if x]
    if segs and segs[0] == "collections" and len(segs) >= 2:
        handle = segs[1]
        exacta = len(segs) == 2
        return f"{root}/collections/{handle}", handle, exacta
    return root, "", True


_TLD_PAIS = {"de": "DE", "at": "AT", "ch": "CH", "es": "ES", "pt": "PT",
             "fr": "FR", "it": "IT", "nl": "NL", "be": "BE", "se": "SE",
             "dk": "DK", "fi": "FI", "no": "NO", "pl": "PL", "ie": "IE",
             "co.uk": "GB", "uk": "GB"}
_PAIS_EN_JS = (
    re.compile(r'Shopify\.country\s*=\s*"([A-Z]{2})"'),
    re.compile(r'name=["\']country_code["\'][^>]*value=["\']([A-Z]{2})["\']'),
    re.compile(r'value=["\']([A-Z]{2})["\'][^>]*name=["\']country_code["\']'),
    re.compile(r'"countryCode"\s*:\s*"([A-Z]{2})"'),
    re.compile(r'"country"\s*:\s*\{\s*"iso_code"\s*:\s*"([A-Z]{2})"'),
)


def _country_from_html(html: str, url: str) -> str:
    """Pais del mercado que la tienda nos esta sirviendo.

    Hace falta para fijar `?country=XX` en products.json: sin el, Shopify
    Markets decide por GeoIP en cada peticion y el MISMO producto vuelve con
    precios de mercados distintos entre llamadas (medido en escentual.com:
    178.00 y 245.00 para el mismo articulo). Con el pais fijado, el precio del
    JSON coincide exactamente con el que pinta el HTML.
    """
    for rx in _PAIS_EN_JS:
        m = rx.search(html or "")
        if m:
            return m.group(1)
    return _TLD_PAIS.get(_tld(url), "")


def _json_url(url: str, page: int = 1, limit: int = 250, country: str = "") -> str:
    prefix, _handle, _exacta = _collection_info(url)
    extra = f"&country={country}" if country else ""
    return f"{prefix}/products.json?limit={limit}&page={page}{extra}"


def _page_param(url: str) -> int:
    for k, v in parse_qsl(urlparse(url).query):
        if k == "page":
            try:
                return max(1, int(v))
            except ValueError:
                return 1
    return 1


def _with_page(url: str, n: int) -> str:
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query) if k != "page"]
    if n > 1:
        q.append(("page", str(n)))
    return urlunparse(p._replace(query=urlencode(q)))


_HREF_PRODUCTO_RE = re.compile(r'href=["\'](https?://[^"\'>]+?/products/[^"\'>]*)')


def _storefront_host_html(html: str, url: str) -> str:
    """Igual que `_storefront_host` pero sobre el HTML crudo, para poder
    detectar el escaparate real incluso cuando la pagina servida no tiene
    ningun listado que parsear (la landing catch-all)."""
    enlaces = [{"url": u} for u in _HREF_PRODUCTO_RE.findall(html or "")]
    host = _storefront_host(enlaces, url)
    if host:
        return host
    # las landing suelen dejar el escaparate real en el canonical / og:url
    m = re.search(r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\'](https?://[^"\']+)',
                  html or "") or re.search(
        r'<meta[^>]+property=["\']og:url["\'][^>]+content=["\'](https?://[^"\']+)',
        html or "")
    if not m:
        return ""
    return _storefront_host([{"url": m.group(1)}], url)


def _storefront_host(prods, url: str) -> str:
    """Host real del escaparate segun las fichas del listado, o "".

    Hay dominios que son solo una landing y sirven la MISMA pagina para
    cualquier ruta, con la tienda de verdad en un subdominio (caso real:
    roccogiocattoli.eu servia un catch-all de 3 productos mientras la tienda
    vivia en shop.roccogiocattoli.eu). Si las fichas apuntan mayoritariamente
    a otro host, ese es el escaparate y ahi hay que pedir products.json.
    """
    pedido = urlparse(url).netloc.lower()
    cuenta = {}
    for p in prods or []:
        host = urlparse(p.get("url") or "").netloc.lower()
        if host:
            cuenta[host] = cuenta.get(host, 0) + 1
    if not cuenta:
        return ""
    host, n = max(cuenta.items(), key=lambda kv: kv[1])
    if host == pedido or n * 2 <= sum(cuenta.values()):
        return ""
    sin_www = lambda h: h[4:] if h.startswith("www.") else h
    if sin_www(host) == sin_www(pedido):
        return ""
    return host


def _con_host(url: str, host: str) -> str:
    return urlunparse(urlparse(url)._replace(netloc=host))


def _norm_url(url: str) -> str:
    p = urlparse(url or "")
    return (p.netloc + p.path).rstrip("/").lower()


# ── moneda ────────────────────────────────────────────────────────────────

_CUR_IN_JS = (
    re.compile(r'Shopify\.currency\s*=\s*\{[^{}]*?"active"\s*:\s*"([A-Z]{3})"'),
    re.compile(r'"currency"\s*:\s*\{\s*"active"\s*:\s*"([A-Z]{3})"'),
    re.compile(r'"shopCurrency"\s*:\s*"([A-Z]{3})"'),
    re.compile(r'"currencyCode"\s*:\s*"([A-Z]{3})"'),
)


def _currency_from_html(html: str, url: str) -> str:
    for rx in _CUR_IN_JS:
        m = rx.search(html or "")
        if m:
            return m.group(1)
    m = re.search(r'property=["\']product:price:currency["\']\s+content=["\']([A-Z]{3})',
                  html or "")
    if m:
        return m.group(1)
    return ""


# `products.json` sirve siempre la moneda BASE de la tienda, no la del mercado
# geolocalizado del visitante, asi que la moneda hay que leerla de /meta.json
# (campo "currency") y no del `Shopify.currency.active` del HTML, que con
# Shopify Markets puede ser otra. Caso real: hogiesonline.co.uk servia HTML en
# EUR a una IP española mientras products.json seguia en GBP.
_CURRENCY_CACHE = {}


def _currency_from_meta(text, url: str) -> str:
    try:
        data = json.loads(text or "")
    except Exception:
        return ""
    cur = str((data or {}).get("currency") or "").upper()
    return cur if re.fullmatch(r"[A-Z]{3}", cur) else ""


# ── 1. products.json ──────────────────────────────────────────────────────

def _pick_variant(variants):
    """Variante que pinta el listado: la disponible mas barata."""
    buenas = []
    for v in variants or []:
        if not isinstance(v, dict):
            continue
        precio = _to_float(v.get("price"))
        if precio is None:
            continue
        buenas.append((0 if v.get("available") else 1, precio, v))
    if not buenas:
        return None
    buenas.sort(key=lambda t: (t[0], t[1]))
    return buenas[0][2]


def _image_from_product(prod) -> str:
    imgs = prod.get("images") or []
    for img in imgs:
        src = (img.get("src") if isinstance(img, dict) else img) or ""
        if src:
            return "https:" + src if src.startswith("//") else src
    feat = prod.get("featured_image")
    if isinstance(feat, str) and feat:
        return "https:" + feat if feat.startswith("//") else feat
    if isinstance(feat, dict) and feat.get("src"):
        src = feat["src"]
        return "https:" + src if src.startswith("//") else src
    return ""


def _ean_from_product(prod, variant) -> str:
    """EAN de la variante que se publica. Nunca de otra variante.

    Con tallas/colores cada variante tiene su propio EAN; mezclarlas daria un
    codigo que no corresponde al precio emitido (bug visto en keipper.shop).
    """
    v = variant if isinstance(variant, dict) else {}
    ean = normalizar_ean(v.get("barcode"))
    if ean:
        return ean
    ean = _ean_de_sku(v.get("sku"))
    if ean:
        return ean
    # descripcion y tags describen el producto, no la variante: solo valen
    # cuando el producto tiene una sola variante.
    if len(prod.get("variants") or []) > 1:
        return ""
    ean = _ean_etiquetado(prod.get("body_html"))
    if ean:
        return ean
    for tag in prod.get("tags") or []:
        ean = _ean_etiquetado(tag) or _ean_de_tag(tag)
        if ean:
            return ean
    return ""


def _products_from_json(data, url: str, currency: str) -> list:
    prefix, _handle, _ex = _collection_info(url)
    root = prefix.split("/collections/")[0]
    out = []
    for prod in (data or {}).get("products") or []:
        if not isinstance(prod, dict):
            continue
        nombre = re.sub(r"\s+", " ", str(prod.get("title") or "")).strip()
        var = _pick_variant(prod.get("variants"))
        if not nombre or var is None:
            continue
        precio = _to_float(var.get("price"))
        item = {
            "nombre": nombre,
            "precio": _fmt_price(precio, currency),
            "imagen": _image_from_product(prod),
            "url": f"{root}/products/{prod.get('handle')}" if prod.get("handle") else url,
        }
        # compare_at_price es el TACHADO: solo vale si es MAYOR que el precio.
        cap = _to_float(var.get("compare_at_price"))
        if cap is not None and precio is not None and cap > precio:
            item["precio_anterior"] = _fmt_price(cap, currency)
        ean = _ean_from_product(prod, var)
        if ean:
            item["ean"] = ean
        sku = str(var.get("sku") or "").strip()
        if sku:
            item["sku"] = sku
        if prod.get("vendor"):
            item["marca"] = str(prod["vendor"]).strip()
        out.append(item)
    return out


# ── 2. DOM del listado (respaldo) ─────────────────────────────────────────

GRID_SELECTORS = (
    "#product-grid", "ul#product-grid", "ul.product-grid", ".product-grid",
    "#main-collection-product-grid", "#CollectionProductGrid",
    "#CollectionLoopGrid", ".collection-grid", ".collection__products",
    ".collection-page__products", ".collection .grid", "#Collection",
    "main .product-list", ".product-list--collection", "#shopify-section-collection",
    '[data-section-type="collection-template"]', '[data-section-type="collection"]',
    "div.products-grid", "ul.products", ".search-results",
)
CARD_SELECTORS = (
    "li.grid__item", ".grid__item", ".card-wrapper", ".product-card",
    ".product-card-wrapper", ".grid-product", ".product-item",
    ".product-block", ".product-thumbnail", "li.product", ".indiv-product",
    ".productitem", ".product-loop__item",
)
NOISE_HINTS = ("recommend", "related", "upsell", "cross-sell", "crosssell",
               "recently-viewed", "recently_viewed", "complementary", "slider",
               "carousel", "swiper", "slick", "flickity", "splide", "marquee",
               "logo-list", "brand-list", "vendor-list", "footer", "newsletter",
               "cart-drawer", "quick-add", "predictive-search", "mini-cart")
OLD_PRICE_HINTS = ("price__compare", "price-compare", "compare-at", "compare_at",
                   "was-price", "price--was", "price-item--regular",
                   "old-price", "price-old", "rrp", "uvp", "pvpr", "msrp",
                   "strike", "crossed", "line-through")
SALE_PRICE_SELECTORS = (
    ".price__sale .price-item--sale", ".price-item--sale", ".price__sale",
    ".price--on-sale .price__current", ".price--sale", ".price-sale",
    ".product-price__sale", ".price__current", ".money.sale",
)
PRICE_SELECTORS = (
    ".price__regular .price-item--regular", ".price-item--regular",
    ".price__container .price-item", ".product-price", ".price .money",
    "span.money", ".price", "[data-price]", '[itemprop="price"]',
)
IMG_BAD = ("placeholder", "data:image", "blank.", "loader", "spacer", "dummy",
           "noimage", "no-image", "lazy.gif", "transparent.", "/pixel.")
IMG_HOVER_HINT = ("hover", "secondary", "second", "back", "alt-image", "image-2",
                  "swap", "rollover")


def _in_noise(el, stop=None) -> bool:
    for parent in el.parents:
        if stop is not None and parent is stop:
            return False
        if not hasattr(parent, "get"):
            continue
        blob = (" ".join(parent.get("class") or []) + " " +
                str(parent.get("id") or "") + " " +
                str(parent.get("data-section-type") or "")).lower()
        if any(h in blob for h in NOISE_HINTS):
            return True
        if getattr(parent, "name", "") in ("footer", "header", "aside"):
            return True
    return False


def _is_old_price(el) -> bool:
    node, depth = el, 0
    while node is not None and depth < 6:
        if getattr(node, "name", "") in ("del", "s", "strike"):
            return True
        if hasattr(node, "get"):
            cls = " ".join(node.get("class") or []).lower()
            if any(h in cls for h in OLD_PRICE_HINTS):
                # price-item--regular solo es el tachado cuando hay precio de oferta
                if "price-item--regular" in cls and "price__compare" not in cls:
                    root = node.find_parent(class_=re.compile("price"))
                    hay_oferta = bool(root and root.select_one(".price-item--sale")) \
                        if root is not None else False
                    if not hay_oferta:
                        return False
                return True
        node = node.parent
        depth += 1
    return False


def _card_price(card) -> tuple:
    final_txt = ""
    for sel in SALE_PRICE_SELECTORS + PRICE_SELECTORS:
        for el in card.select(sel):
            if _is_old_price(el):
                continue
            txt = _clean_price_text(el.get_text(" ", strip=True))
            if txt and _has_money(txt):
                final_txt = txt
                break
            amount = el.get("data-price") or el.get("content")
            if amount and _has_money(str(amount)):
                final_txt = str(amount).strip()
                break
        if final_txt:
            break
    old_txt = ""
    for sel in (".price__compare .price-item", ".price__compare", "s .money",
                "del .money", "s", "del", ".compare-at", ".was-price"):
        el = card.select_one(sel)
        if el is not None:
            cand = _clean_price_text(el.get_text(" ", strip=True))
            if cand and _has_money(cand):
                old_txt = cand
                break
    return final_txt, old_txt


def _card_name(card) -> str:
    for sel in (".card__heading a", ".card-information__text", ".product-card__title",
                ".product-item__title", ".full-unstyled-link", ".grid-product__title",
                ".product-title", "h3 a", "h2 a", "h3", "h2",
                'a[href*="/products/"]'):
        el = card.select_one(sel)
        if el is None:
            continue
        txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
        truncado = txt.endswith("…") or txt.endswith("...")
        for attr in ("title", "aria-label", "data-product-title"):
            val = re.sub(r"\s+", " ", str(el.get(attr) or "")).strip()
            if val and (truncado or len(val) > len(txt)):
                txt, truncado = val, False
        if txt and not truncado:
            return txt
        if txt:
            img = card.select_one("img[alt]")
            alt = re.sub(r"\s+", " ", str(img.get("alt") or "")).strip() if img else ""
            return alt if len(alt) > len(txt) else txt
    img = card.select_one("img[alt]")
    return re.sub(r"\s+", " ", str(img.get("alt") or "")).strip() if img else ""


def _pick_srcset(value: str) -> str:
    best, best_w = "", -1
    for part in (value or "").split(","):
        bits = part.strip().split()
        if not bits:
            continue
        width = -1
        if len(bits) > 1:
            m = re.match(r"(\d+)[wx]", bits[1])
            if m:
                width = int(m.group(1))
        if width > best_w:
            best, best_w = bits[0], width
    return best


def _looks_bad_img(url: str) -> bool:
    low = (url or "").lower()
    return not low or any(b in low for b in IMG_BAD)


def _card_image(card, base_url: str) -> str:
    candidatos = []
    for img in card.select("img"):
        blob = " ".join(img.get("class") or []).lower()
        pcls = " ".join(img.parent.get("class") or []).lower() \
            if img.parent is not None and hasattr(img.parent, "get") else ""
        hover = any(h in blob or h in pcls for h in IMG_HOVER_HINT)
        for attr in ("data-src", "data-original", "data-srcset", "srcset",
                     "data-lazy-src", "data-image", "src"):
            val = img.get(attr) or ""
            if attr in ("srcset", "data-srcset"):
                val = _pick_srcset(val)
            if val and not _looks_bad_img(val):
                if val.startswith("//"):
                    val = "https:" + val
                candidatos.append((hover, urljoin(base_url, val)))
                break
    if not candidatos:
        src = card.select_one("source[srcset]")
        if src is not None:
            val = _pick_srcset(src.get("srcset") or "")
            if val:
                if val.startswith("//"):
                    val = "https:" + val
                candidatos.append((False, urljoin(base_url, val)))
    candidatos.sort(key=lambda t: t[0])
    return candidatos[0][1] if candidatos else ""


def _card_url(card, base_url: str) -> str:
    a = card.select_one('a[href*="/products/"]') or card.select_one("a[href]")
    if a is None:
        return base_url
    href = (a.get("href") or "").split("?")[0]
    return urljoin(base_url, href) if href else base_url


_NOISE_DURO = ("recommend", "related", "upsell", "cross-sell", "crosssell",
               "recently-viewed", "recently_viewed", "complementary", "carousel",
               "swiper", "slick", "flickity", "splide", "marquee", "logo-list",
               "brand-list", "vendor-list", "newsletter", "cart-drawer",
               "predictive-search", "mini-cart")


def _grid_root(soup):
    for sel in GRID_SELECTORS:
        for node in soup.select(sel):
            if _in_noise(node):
                continue
            blob = (" ".join(node.get("class") or []) + " " +
                    str(node.get("id") or "")).lower()
            if any(h in blob for h in _NOISE_DURO):
                continue
            if node.select('a[href*="/products/"]'):
                return node
    return None


def _parse_dom(html: str, base_url: str) -> list:
    soup = BeautifulSoup(html, "lxml")
    root = _grid_root(soup)
    sin_grid = root is None
    if sin_grid:
        # ultimo recurso: <main>, nunca todo el documento
        root = soup.select_one("main") or soup.select_one("#MainContent")
    if root is None:
        return []
    cards = []
    tope = None if sin_grid else root
    for sel in CARD_SELECTORS:
        found = [c for c in root.select(sel)
                 if c.select_one('a[href*="/products/"]')
                 and not _in_noise(c, stop=tope)]
        if len(found) >= max(2, len(cards) + 1):
            cards = found
            break
    if not cards:
        vistos, cards = set(), []
        for a in root.select('a[href*="/products/"]'):
            if _in_noise(a, stop=tope):
                continue
            key = (a.get("href") or "").split("?")[0]
            if key in vistos:
                continue
            vistos.add(key)
            padre = a
            for _ in range(4):
                if padre.parent is None:
                    break
                padre = padre.parent
                if _has_money(padre.get_text(" ", strip=True)):
                    break
            cards.append(padre)
    jsonld = _jsonld_index(soup)
    out, vistos = [], set()
    for card in cards:
        url = _card_url(card, base_url)
        clave = _norm_url(url)
        if clave in vistos:
            continue
        nombre = _card_name(card)
        precio, anterior = _card_price(card)
        extra = jsonld.get(clave, {})
        if extra.get("nombre") and len(extra["nombre"]) > len(nombre):
            nombre = extra["nombre"]
        if not precio and extra.get("precio"):
            precio = extra["precio"]
        if not (nombre and precio):
            continue
        vistos.add(clave)
        item = {"nombre": nombre, "precio": precio,
                "imagen": _card_image(card, base_url), "url": url}
        if anterior and anterior != precio:
            item["precio_anterior"] = anterior
        if extra.get("ean"):
            item["ean"] = extra["ean"]
        out.append(item)
    # sin contenedor de listado reconocible, un puñado de fichas suele ser un
    # carrusel de portada, no una categoria: mejor no devolver nada.
    if sin_grid and len(out) < 5:
        return []
    return out


# ── 3. JSON-LD de relleno ─────────────────────────────────────────────────

def _iter_jsonld(soup):
    for sc in soup.select('script[type="application/ld+json"]'):
        raw = (sc.string or sc.get_text() or "").strip()
        if not raw:
            continue
        try:
            yield json.loads(raw)
        except Exception:
            try:
                yield json.loads(re.sub(r",\s*([}\]])", r"\1", raw))
            except Exception:
                continue


def _types(obj) -> list:
    t = obj.get("@type", "") if isinstance(obj, dict) else ""
    return [str(x) for x in (t if isinstance(t, list) else [t])]


def _walk_products(data):
    if isinstance(data, dict):
        if "Product" in _types(data) and data.get("name"):
            yield data
        for v in data.values():
            yield from _walk_products(v)
    elif isinstance(data, list):
        for v in data:
            yield from _walk_products(v)


def _jsonld_ean(item) -> str:
    for key in ("gtin13", "gtin", "gtin14", "gtin12", "gtin8", "ean", "ean13"):
        ean = normalizar_ean(item.get(key))
        if ean:
            return ean
    return ""


def _jsonld_index(soup) -> dict:
    idx = {}
    for data in _iter_jsonld(soup):
        for item in _walk_products(data):
            url = item.get("url") or ""
            if isinstance(item.get("offers"), dict):
                precio = item["offers"].get("price")
            elif isinstance(item.get("offers"), list) and item["offers"]:
                precio = (item["offers"][0] or {}).get("price")
            else:
                precio = None
            idx[_norm_url(url)] = {
                "nombre": re.sub(r"\s+", " ", str(item.get("name") or "")).strip(),
                "precio": str(precio).strip() if precio not in (None, "") else "",
                "ean": _jsonld_ean(item),
            }
    idx.pop("", None)
    return idx


# ── cruce DOM / products.json ─────────────────────────────────────────────

def _num(texto) -> float:
    """Numero de un precio ya formateado ('7,72 €' / '£4.95') o None."""
    # el separador suelto de textos como "£12.49 ex. VAT" (el punto de "ex.")
    # hacia leer 1249.0 en vez de 12.49 -> x100 falso en el cruce DOM/JSON
    raw = re.sub(r"[^\d.,]", "", str(texto or "")).strip(".,")
    if not raw:
        return None
    corte = max(raw.rfind("."), raw.rfind(","))
    if corte == -1:
        try:
            return float(raw)
        except ValueError:
            return None
    ent = re.sub(r"[^\d]", "", raw[:corte])
    dec = re.sub(r"[^\d]", "", raw[corte + 1:])
    try:
        return float(f"{ent or 0}.{dec or 0}")
    except ValueError:
        return None


def _cruzar_dom_json(json_prods, dom_prods):
    """Elige entre products.json y el DOM comparando los precios comunes.

    products.json puede servir precios **sin impuestos** aunque la tienda
    pinte el precio con IVA: medido en inpexopcion.com (mayorista), donde el
    JSON daba 6.38 y la ficha 7.72 (= 6.38 x 1,21). En ese caso el JSON miente
    sobre el precio de venta y vale mas el DOM, aunque traiga menos productos:
    48 correctos antes que 250 un 21% por debajo.

    Devuelve (lista, motivo). `motivo` != "" significa que se uso el DOM.
    """
    if not json_prods:
        return dom_prods, "sin json"
    if not dom_prods:
        return json_prods, ""
    por_url = {_norm_url(p.get("url", "")): p for p in json_prods}
    ratios = []
    for d in dom_prods:
        j = por_url.get(_norm_url(d.get("url", "")))
        if j is None:
            continue
        a, b = _num(d.get("precio")), _num(j.get("precio"))
        if a and b and b > 0:
            ratios.append(a / b)
    if len(ratios) < 4:
        return json_prods, ""
    ratios.sort()
    mediana = ratios[len(ratios) // 2]
    coinciden = sum(1 for r in ratios if abs(r - mediana) <= 0.005 * mediana)
    if abs(mediana - 1.0) <= 0.01 or coinciden < 0.8 * len(ratios):
        return json_prods, ""
    # el precio del JSON no vale, pero el resto de sus datos si: el EAN, el
    # nombre completo y la imagen a resolucion original no dependen del IVA.
    for d in dom_prods:
        j = por_url.get(_norm_url(d.get("url", "")))
        if j is None:
            continue
        if j.get("ean") and not d.get("ean"):
            d["ean"] = j["ean"]
        if j.get("sku") and not d.get("sku"):
            d["sku"] = j["sku"]
        if j.get("marca") and not d.get("marca"):
            d["marca"] = j["marca"]
        if len(str(j.get("nombre") or "")) > len(str(d.get("nombre") or "")):
            d["nombre"] = j["nombre"]
        if j.get("imagen") and not str(d.get("imagen") or "").startswith("http"):
            d["imagen"] = j["imagen"]
    return dom_prods, f"products.json desviado x{mediana:.4f} frente al DOM"


def mejores_posibles(dom) -> bool:
    """¿El DOM que tenemos puede ser un listado de categoria de verdad?

    Cuando se ha detectado que el escaparate vive en otro host, la pagina que
    nos han servido es una landing que responde igual a cualquier ruta
    (roccogiocattoli.eu). Su puñado de fichas es un carrusel de portada, no la
    categoria pedida: publicarlas seria publicar los mismos 3 productos para
    todas las categorias.
    """
    return len(dom) >= 20


# ── mercado fijado a GB ───────────────────────────────────────────────────
# Tienda britanica, pero Shopify Markets sirve el mercado que decida el
# GeoIP de quien pregunta. Desde una IP española esta cadena de tiendas
# responde con el mercado ES/EU: en staractionfigures.co.uk eso era un
# recargo plano del +0,84 % y **la perdida de `compare_at_price`** (231
# articulos de /batman, ratio ES/GB 1,0080-1,0102, 11 rebajas sin tachado),
# y en gibsonsgames.co.uk directamente otra moneda (14,95 € frente a
# £11,95). Asi que no basta con fijar `?country=` en products.json: hay que
# fijar el mercado de toda la sesion con POST /localization, de modo que el
# DOM y products.json hablen los dos de GB y el cruce que detecta precios
# netos siga comparando manzanas con manzanas. Si la tienda no acepta el
# mercado, se sigue con el que venga (comportamiento del generico).
PAIS_FIJO = "GB"


def _fijar_mercado_httpx(cli, url: str):
    """(html, url_final) del listado ya servido en PAIS_FIJO, o ("", "")."""
    base = _base_root(url)
    destino = urlparse(url).path or "/"
    # Reintento ante 429 ("Verifying your connection"), igual que _get_httpx:
    # medido en escentual.com y hogiesonline.co.uk, un 429 en ESTE POST deja el
    # mercado sin fijar EN SILENCIO y se publican euros donde se cobran libras.
    import time as _t
    r = None
    for _intento in range(len(ESPERAS_429) + 1):
        try:
            r = cli.post(base + "/localization",
                         data={"_method": "put", "country_code": PAIS_FIJO,
                               "return_to": destino},
                         headers={**headers_for(url),
                                  "Content-Type": "application/x-www-form-urlencoded",
                                  "Origin": base, "Referer": url})
        except Exception:
            return "", ""
        if r.status_code != 429:
            break
        if _intento < len(ESPERAS_429):
            _t.sleep(ESPERAS_429[_intento])
    if r is None:
        return "", ""
    if r.status_code != 200 or _country_from_html(r.text, url) != PAIS_FIJO:
        return "", ""
    return r.text, str(r.url)


async def _fijar_mercado_page(page, url: str):
    """HTML del listado en PAIS_FIJO desde la sesion del navegador, o ""."""
    base = _base_root(url)
    destino = urlparse(url).path or "/"
    try:
        await page.context.request.post(
            base + "/localization",
            form={"_method": "put", "country_code": PAIS_FIJO,
                  "return_to": destino},
            headers={"Origin": base, "Referer": url})
        resp = await page.context.request.get(url, timeout=30000)
        if resp.status != 200:
            return ""
        html = await resp.text()
    except Exception:
        return ""
    return html if _country_from_html(html, url) == PAIS_FIJO else ""


# ── entradas del contrato KSD ─────────────────────────────────────────────

MAX_PAGINAS_JSON = 40
ULTIMO_MOTIVO_DOM = ""   # diagnostico: por que se prefirio el DOM


ESPERAS_429 = (2.0, 5.0)   # Shopify devuelve 429 "Verifying your connection"


async def _fetch_text(page, url: str):
    """GET desde el contexto del navegador (comparte cookies y pasa anti-bot).

    Shopify limita por IP y responde 429 con una pagina "Verifying your
    connection": se reintenta con espera, porque el 429 es temporal y perderlo
    significa caer al DOM y bajar de 250 productos a los 24 de la tarjeta.
    """
    import asyncio
    for intento in range(len(ESPERAS_429) + 1):
        try:
            resp = await page.context.request.get(url, timeout=30000)
            if resp.status == 200:
                return await resp.text()
            if resp.status != 429:
                return None
        except Exception:
            return None
        if intento < len(ESPERAS_429):
            await asyncio.sleep(ESPERAS_429[intento])
    return None


def _get_httpx(cli, url: str, **kw):
    """GET con reintento ante 429 (mismo motivo que `_fetch_text`)."""
    import time as _t
    resp = None
    for intento in range(len(ESPERAS_429) + 1):
        try:
            resp = cli.get(url, **kw)
        except Exception:
            return None
        if resp.status_code != 429:
            return resp
        if intento < len(ESPERAS_429):
            _t.sleep(ESPERAS_429[intento])
    return resp


def _json_or_none(text):
    if not text:
        return None
    t = text.lstrip()
    if not t.startswith("{"):
        return None
    try:
        data = json.loads(t)
    except Exception:
        return None
    return data if isinstance(data, dict) and "products" in data else None


async def _currency_for(page, url: str, html: str) -> str:
    """Moneda activa del mercado que esta viendo el navegador (ver
    `_currency_httpx`): sale del HTML ya cargado, que es la misma sesion y el
    mismo mercado que sirve products.json."""
    cur = _currency_from_html(html, url) if html else ""
    if cur:
        return cur
    host = urlparse(url).netloc.lower()
    if host in _CURRENCY_CACHE:
        return _CURRENCY_CACHE[host]
    cur = _currency_from_meta(await _fetch_text(page, _base_root(url) + "/meta.json"),
                              url) or _default_currency(url)
    _CURRENCY_CACHE[host] = cur
    return cur


async def extract_products(page):
    """Fase VERIFY/scrape: productos de la pagina ya cargada."""
    url = page.url
    html = ""
    try:
        html = await page.content()
    except Exception:
        html = ""
    html_gb = await _fijar_mercado_page(page, url)
    if html_gb:
        html = html_gb            # DOM del mismo mercado que el JSON
    currency = await _currency_for(page, url, html)
    pais = _country_from_html(html, url) or PAIS_FIJO
    dom = _parse_dom(html, url) if html else []
    _prefix, _handle, exacta = _collection_info(url)
    if exacta:
        data = _json_or_none(await _fetch_text(
            page, _json_url(url, _page_param(url), country=pais)))
        if data is not None:
            prods = _products_from_json(data, url, currency)
            if prods:
                elegidos, _motivo = _cruzar_dom_json(prods, dom)
                return elegidos
            # pagina de JSON vacia con DOM lleno -> la URL no es una coleccion
    alt = _storefront_host(dom, url) or _storefront_host_html(html, url)
    if alt and _collection_info(_con_host(url, alt))[1]:
        alt_url = _con_host(url, alt)
        data = _json_or_none(await _fetch_text(
            page, _json_url(alt_url, _page_param(url), country=pais)))
        if data is not None:
            mejores = _products_from_json(data, alt_url, currency)
            if len(mejores) >= len(dom):
                return mejores
        if not mejores_posibles(dom):
            return []
    if dom:
        return dom
    if not exacta:
        data = _json_or_none(await _fetch_text(
            page, _json_url(url, _page_param(url), country=pais)))
        if data is not None:
            return _products_from_json(data, url, currency)
    return []


def _currency_httpx(cli, url: str, html: str = "") -> str:
    """Moneda ACTIVA del mercado que nos esta sirviendo la tienda.

    Se lee del HTML de la misma sesion (`Shopify.currency.active`), no de
    /meta.json: products.json aplica el mercado geolocalizado del visitante y
    /meta.json devuelve la moneda BASE de la tienda, que puede ser otra.
    Caso real: e-trena.de y trena.it son la misma tienda con base PLN
    (/meta.json dice PLN) pero sirven y facturan en EUR, y es en EUR como
    vienen los precios de products.json.
    """
    if html:
        cur = _currency_from_html(html, url)
        if cur:
            return cur
    host = urlparse(url).netloc.lower()
    if host in _CURRENCY_CACHE:
        return _CURRENCY_CACHE[host]
    cur = ""
    r = _get_httpx(cli, _base_root(url) + "/")
    if r is not None:
        cur = _currency_from_html(r.text, url)
    if not cur:
        r = _get_httpx(cli, _base_root(url) + "/meta.json",
                       headers={**headers_for(url), "Accept": "application/json"})
        if r is not None and r.status_code == 200:
            cur = _currency_from_meta(r.text, url)
    cur = cur or _default_currency(url)
    _CURRENCY_CACHE[host] = cur
    return cur


async def discover_listing_urls(page, cat_url):
    """Fase DISCOVER: las paginas siguientes del listado (?page=N).

    Con products.json cada pagina son 250 productos, asi que hay muchas
    menos paginas que en el DOM. Se comprueba de verdad que la pagina N+1
    trae productos nuevos (hay tiendas que ignoran ?page= y repiten la 1).
    """
    base = _with_page(cat_url, 1)
    urls, vistos_ids = [], set()
    _prefix, _handle, exacta = _collection_info(cat_url)
    try:
        html0 = await page.content()
    except Exception:
        html0 = ""
    pais = _country_from_html(html0, cat_url)
    # si products.json miente sobre el precio (ver `_cruzar_dom_json`) la
    # extraccion ira por el DOM, y entonces hay que paginar como el DOM.
    modo_dom = False
    if exacta and html0:
        d0 = _json_or_none(await _fetch_text(page, _json_url(cat_url, 1, country=pais)))
        if d0 is not None:
            _elegidos, motivo = _cruzar_dom_json(
                _products_from_json(d0, cat_url, await _currency_for(page, cat_url, html0)),
                _parse_dom(html0, cat_url))
            modo_dom = bool(motivo)
    if exacta and not modo_dom:
        n = 1
        while n <= MAX_PAGINAS_JSON:
            data = _json_or_none(await _fetch_text(
                page, _json_url(cat_url, n, country=pais)))
            if data is None:
                break
            ids = {p.get("id") for p in data.get("products") or [] if isinstance(p, dict)}
            if not ids or ids & vistos_ids:
                break
            vistos_ids |= ids
            if n > 1:
                urls.append(_with_page(base, n))
            if len(ids) < 250:
                break
            n += 1
        if vistos_ids:
            return urls
    # respaldo (o modo DOM): paginacion del propio listado
    if not html0:
        return urls
    soup = BeautifulSoup(html0, "lxml")
    maxn = 1
    for a in soup.select('.pagination a[href], nav[role="navigation"] a[href], '
                         'a[href*="page="]'):
        for k, v in parse_qsl(urlparse(a.get("href") or "").query):
            if k == "page":
                try:
                    maxn = max(maxn, int(v))
                except ValueError:
                    pass
    return [_with_page(base, n) for n in range(2, min(maxn, 100) + 1)]


FORZAR_NAVEGADOR = False   # las copias tier2/tier4 lo ponen en True


def _scrape_httpx(url: str) -> list:
    """Una sola sesion: primero el HTML del listado (da la moneda y el pais del
    mercado activo y sirve de respaldo), despues products.json con ese pais
    fijado, de modo que precio, moneda y DOM hablen del mismo mercado."""
    with httpx.Client(headers=headers_for(url), follow_redirects=True,
                      timeout=30) as cli:
        _prefix, _handle, exacta = _collection_info(url)
        html, final_url = _fijar_mercado_httpx(cli, url)
        if not html:
            r = _get_httpx(cli, url)
            if r is not None and r.status_code == 200:
                html, final_url = r.text, str(r.url)
        if not final_url:
            final_url = url
        if _collection_info(url)[1] and not _collection_info(final_url)[1]:
            # la tienda redirigio a la portada y se tragó la coleccion
            # (roccogiocattoli.eu): se conserva el handle pedido sobre el host
            # al que nos han llevado.
            final_url = _con_host(url, urlparse(final_url).netloc)
        currency = _currency_httpx(cli, final_url, html)
        pais = _country_from_html(html, final_url) or PAIS_FIJO
        dom = _parse_dom(html, final_url) if html else []
        if exacta:
            rj = _get_httpx(cli, _json_url(final_url, _page_param(url), country=pais),
                            headers={**headers_for(url), "Accept": "application/json"})
            data = _json_or_none(rj.text) if rj is not None and rj.status_code == 200 else None
            if data is not None:
                prods = _products_from_json(data, final_url, currency)
                if prods:
                    elegidos, motivo = _cruzar_dom_json(prods, dom)
                    if motivo:
                        globals()["ULTIMO_MOTIVO_DOM"] = motivo
                    return elegidos
        alt = _storefront_host(dom, final_url) or _storefront_host_html(html, final_url)
        if alt and _collection_info(_con_host(url, alt))[1]:
            # la coleccion se toma de la URL PEDIDA: hay landings que redirigen
            # a la portada del escaparate y se tragan la ruta (roccogiocattoli.eu)
            alt_url = _con_host(url, alt)
            rr = _get_httpx(cli, _json_url(alt_url, _page_param(url), country=pais),
                            headers={**headers_for(alt_url), "Accept": "application/json"})
            data = _json_or_none(rr.text) if rr is not None and rr.status_code == 200 else None
            if data is not None:
                mejores = _products_from_json(data, alt_url,
                                              _currency_httpx(cli, alt_url, html))
                if len(mejores) >= len(dom):
                    return mejores
            # la pagina servida no es el listado de verdad (es una landing que
            # responde igual a cualquier ruta): mejor nada que su carrusel.
            if not mejores_posibles(dom):
                return []
        if dom or exacta:
            return dom
        rz = _get_httpx(cli, _json_url(url, _page_param(url), country=pais))
        data = _json_or_none(rz.text) if rz is not None else None
        if data is not None:
            return _products_from_json(data, url, currency)
        return []


def _scrape_navegador(url: str) -> list:
    """Chrome real (Playwright) para tiendas con anti-bot o render JS."""
    from playwright.sync_api import sync_playwright
    locale = _TLD_LANG.get(_tld(url), "en-US,en;q=0.9").split(",")[0]
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"])
        ctx = browser.new_context(user_agent=UA, locale=locale,
                                  viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            for sel in ("#product-grid", ".product-grid", ".card-wrapper",
                        ".product-card", ".grid__item"):
                try:
                    page.wait_for_selector(sel, timeout=6000)
                    break
                except Exception:
                    continue
            page.wait_for_timeout(1200)
            html = page.content()
            currency = _currency_from_html(html, url) or _default_currency(url)
            _p, _h, exacta = _collection_info(url)
            if exacta:
                try:
                    resp = page.context.request.get(
                        _json_url(url, _page_param(url),
                                  country=_country_from_html(html, url)),
                        timeout=30000)
                    data = _json_or_none(resp.text()) if resp.status == 200 else None
                except Exception:
                    data = None
                if data is not None:
                    prods = _products_from_json(data, url, currency)
                    if prods:
                        return prods
            return _parse_dom(html, page.url)
        finally:
            try:
                ctx.close()
                browser.close()
            except Exception:
                pass


def scrape(url: str) -> list:
    """Para probar (ksd_test.py) y para el modo standalone."""
    if not FORZAR_NAVEGADOR:
        try:
            prods = _scrape_httpx(url)
            if prods:
                return prods
        except Exception:
            pass
    try:
        return _scrape_navegador(url)
    except Exception:
        return []


def scrape_paginas(url: str, max_pages: int = 3) -> list:
    """Utilidad de verificacion: listado + paginas siguientes sin solape."""
    vistos, salida = set(), []
    for n in range(1, max_pages + 1):
        prods = scrape(_with_page(url, n))
        nuevos = [p for p in prods if _norm_url(p.get("url", "")) not in vistos]
        if n > 1 and not nuevos:
            break
        vistos.update(_norm_url(p.get("url", "")) for p in prods)
        salida.extend(nuevos)
        if len(prods) < 250:
            break
    return salida


# ── OVERRIDES DE ESTA COPIA (el generico NO se toca) ─────────────────────
# yachew.com es tienda britanica (moneda base GBP) con Shopify Markets.
# Desde IP española la web redirige a /de-at y sirve el mercado AT con un
# precio DISTINTO, no una conversion: £15,01 en GB frente a 22,95 € en AT
# (+27 %). Medido el 02/10/2026 pidiendo el mismo products.json con
# ?country=GB (15.01) y ?country=AT (22.95).
# El POST /localization NO cambia el mercado (sigue devolviendo AT, con o sin
# form_type=localization, en /localization y en /de-at/localization) y las
# peticiones alternan 429. Lo unico fiable es products.json con ?country=GB
# sobre la ruta SIN prefijo de idioma. Y si el HTML que nos sirven es de otro
# mercado, su DOM no se usa: mezclar euros del DOM con libras del JSON
# dispararia el detector de "precio neto" y publicaria el precio equivocado.
MONEDA_FIJA = "GBP"

_pais_de_html = _country_from_html
_parse_dom_generico = _parse_dom
_collection_info_generico = _collection_info


def _sin_locale(url: str) -> str:
    """Misma URL sin el prefijo de mercado Shopify (/de-at, /en-gb...)."""
    p = urlparse(url or "")
    _loc, resto = _split_locale(p.path)
    return urlunparse(p._replace(path=resto))


def _collection_info(url: str) -> tuple:          # noqa: F811
    return _collection_info_generico(_sin_locale(url))


def _json_url(url: str, page: int = 1, limit: int = 250,
              country: str = "") -> str:          # noqa: F811
    prefix, _handle, _exacta = _collection_info(url)
    return (f"{prefix}/products.json?limit={limit}&page={page}"
            f"&country={PAIS_FIJO}")


def _parse_dom(html: str, base_url: str) -> list:  # noqa: F811
    if _pais_de_html(html, base_url) not in ("", PAIS_FIJO):
        return []
    return _parse_dom_generico(html, base_url)


def _currency_httpx(cli, url: str, html: str = "") -> str:   # noqa: F811
    return MONEDA_FIJA


async def _currency_for(page, url: str, html: str) -> str:   # noqa: F811
    return MONEDA_FIJA


# ── AÑADIDO DE ESTA COPIA: prefijo de emisor real ────────────────────────
# El digito de control es necesario pero NO suficiente: radiopopular.pt
# fabricaba EAN inflando su sku (1336013 -> 1336013000003) y e-stayon.com
# metia rellenos 1234567..., y los dos pasaban el checksum. Aqui se exige
# ademas que el prefijo de 3 digitos sea de un emisor GS1 de verdad y que el
# codigo no parezca un id interno. Va en la copia, no en el generico ni en el
# validador central (una tabla GS1 aproximada tumbaba el 733 sueco y el 694
# chino). `asin` NUNCA se emite.
# Bandas GS1 de 3 digitos que NO identifican emisor: 020-029 y 200-299
# (distribucion restringida), 040-049 (uso interno), 050-059 / 980-989 /
# 990-999 (cupones y vales), 140-199 (sin asignar).
_NO_EMISOR = ((20, 29), (40, 49), (50, 59), (140, 199), (200, 299),
              (980, 989), (990, 999))


def _prefijo_emisor_real(c):
    return not any(lo <= int(c[:3]) <= hi for lo, hi in _NO_EMISOR)


def _parece_relleno(c):
    if len(set(c)) < 5:
        return True
    if c.endswith("0000"):
        return True
    return all(int(c[i + 1]) == (int(c[i]) + 1) % 10
               for i in range(min(6, len(c) - 1)))


_ean_sin_prefijo = normalizar_ean


def normalizar_ean(valor):            # noqa: F811
    c = _ean_sin_prefijo(valor)
    if not c:
        return c
    if len(c) >= 13 and (not _prefijo_emisor_real(c) or _parece_relleno(c)):
        return ""
    return c


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else ""
    if not target:
        raise SystemExit("uso: _generico_shopify.py <url_listado>")
    print(json.dumps(scrape(target), ensure_ascii=False))
