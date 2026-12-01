# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: parfum.de
"""Scraper GENERICO de listados Shopware 6 (HTML plano, httpx).

Hecho a partir de las recetas verificadas el 2026-10-01 en 0815.eu, bresser.de,
berrybase.de, bellaffair.de, babyone.de y banemo.de, y revalidado en
farmasave.it, pollin.de, tondoseviersen.de, zurbrueggen.de, thomas-philipps.de
y steinehelden.de.

Reglas que vienen de errores reales (no cambiarlas a la ligera):

1. SCOPE acotado a `.cms-element-product-listing`. Sin acotar, `div.card` cuela
   `.card.cookie-consent-group`, el menu de cuenta y los acordeones de FAQ
   (11 basuras por categoria en bresser.de), y en la home los carruseles de
   promocion (37 productos que no son del catalogo).
2. PRECIO: nunca del JSON `data-product-information` (en 0815.eu ese JSON decia
   40,81 cuando la web cobra 45,67). Orden real:
     a) `meta[itemprop="price"]` de la tarjeta (cuando el tema lo publica),
     b) el texto propio de `span.product-price` DESPUES de `decompose()` del
        tachado, que en Shopware vive DENTRO del mismo span
        (`.list-price`, `.list-price-price`, `.custom-price-style-instead`,
        `.product-card-suggested-price`, labels `.visually-hidden`).
   Si el tema parte el numero en `.custom-price-value` + `.custom-price-decimals`
   hay que juntar los dos trozos o sale `"583, €"` (bug real de 0815.eu).
3. NOMBRE: `data-product-information.name` o el `title` del enlace antes que el
   texto del `<h*>`, que suele venir cortado con puntos suspensivos.
4. IMAGEN: `data-src`/`data-srcset`/`srcset`; el `src` es un PNG base64 de 1px
   y el primer `<img>` de la tarjeta puede ser un badge o el logo de la marca.
5. EAN: solo si es GTIN con digito de control correcto y sin prefijo de
   circulacion restringida (02/04/20-29). En babyone.de el numero de 13 digitos
   del listado empezaba por 20 = codigo interno de tienda. `asin` NUNCA se emite.
6. PAGINACION `?p=N` (Shopware). Se leen los `input[name="p"]` del paginador.
"""
import copy
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = ""           # las copias por dominio lo rellenan (solo para __main__)
SIN_ENLACE_OK = False   # True solo en tiendas cuyo listado es un catalogo sin
                        # enlace de producto (ver thomas-philipps.de)
EAN_DE_IMAGEN = False   # True solo donde se ha comprobado contra la ficha que el
                        # nombre del fichero de la imagen lleva el GTIN
                        # (verificado en zurbrueggen.de: ..._4002398901996_...)
MAX_PAGES = 20

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8,it;q=0.7,fr;q=0.7,es;q=0.7",
}

LISTING_SCOPE = ".cms-element-product-listing, .cms-element-product-listing-wrapper"
SLIDER_SCOPE = ".cms-element-product-slider"
ITEM_SEL = ".card.product-box, .cms-listing-col > .card, .product-box"
# Sin tag fijo a proposito: tuul.zone usa <article class="card product-box">
# y `div.card.product-box` devolvia 0. El scope ya evita la basura.

# Todo lo que NO es el precio de venta y vive dentro de span.product-price.
PRICE_JUNK = (
    ".list-price, .list-price-price, .list-price-percentage, .list-price-label, "
    ".list-price-info, .list-price-badge, .product-cheapest-price, "
    ".product-detail-list-price-wrapper, .custom-price-style-instead, "
    ".product-card-suggested-price, .product-card-suggested-price-value, "
    ".price-icon, .visually-hidden, .product-price-label, .product-price-unit, "
    ".product-price-reference, .product-advanced-price, svg, script, style"
)

_PRICE_RE = re.compile(
    # 1o el formato ingles con MILES por coma y decimal por punto. Sin esta
    # alternativa delante, "£1,299.99" se leia "£1,29": la coma de miles se
    # tomaba por separador decimal -> error de x1000. Medido en tiendas
    # britanicas (£12,500.00 -> 12,50) y en dolares ($2,499.00 -> 2,49).
    #
    # El (?!\d) de cada alternativa con decimales evita el mismo error al
    # reves: sin el, "1.299EUR" casaba solo "1.29" (el \d{1,2} se quedaba
    # con dos de los tres digitos de los MILES) y un articulo de 1.299 EUR
    # entraba como 1,29. Medido 2026-10-04.
    #
    # La ultima alternativa admite el entero con la moneda DETRAS y sin
    # decimales, que es como se escribe el precio fuera de la zona euro:
    # "990 Ft", "34 190 Ft", "1 995 kr", "49 zl", "1 299 Kc". Antes no
    # casaba ninguna alternativa y el producto se descartaba por no tener
    # precio (regiojatek.hu devolvia 0 productos con el listado correcto).
    r"(?:€|EUR|CHF|\$|£)\s*\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?(?!\d)"
    r"|\d{1,3}(?:,\d{3})+\.\d{1,2}(?!\d)\s*(?:€|EUR|CHF|\$|£)?"
    r"|(?:€|EUR|CHF|\$|£)\s*\d[\d.\s ']*(?:,\d{1,2})?(?!\d)"
    r"|\d[\d.\s ']*,\d{1,2}(?!\d)\s*(?:€|EUR|CHF|\$|£)?"
    r"|\d[\d,\s ']*\.\d{1,2}(?!\d)\s*(?:€|EUR|CHF|\$|£)?"
    r"|\d{1,3}(?:[.,\s ']\d{3})*\s*(?:Ft|HUF|kr|SEK|NOK|DKK|z[\u0142l]|PLN|K[\u010dc]|CZK|RON|lei|€|EUR|CHF|\$|£)(?!\w)",
    re.I)

_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24", "25", "26", "27", "28", "29")


# ── EAN (mismas reglas que backend/app/ean_utils.py) ────────────────────────
def _gtin_ok(code):
    d = [int(x) for x in code]
    cuerpo = d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == d[-1]


def normalizar_ean(valor):
    """GTIN-13/14/8 utilizable, o None. UPC-12 -> GTIN-13 con cero delante."""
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


_EAN_EN_NOMBRE = re.compile(r"[_\-](\d{13})[_\-.]")


def _ean_de_imagen(item):
    """GTIN del nombre del fichero de la imagen. SOLO con EAN_DE_IMAGEN=True.

    Comprobado en zurbrueggen.de: `..._4002398901996_creme_807701.jpg` y la
    ficha publica `itemprop="gtin13" = 4002398901996` (2 de 2 comprobaciones).
    Va detras de un flag porque en otra tienda esos 13 digitos podrian ser un
    timestamp en milisegundos; el checksum GTIN filtra casi todos.
    """
    for img in item.select("img[src], img[data-src], source[srcset]"):
        for attr in ("src", "data-src", "srcset"):
            val = (img.get(attr) or "").split("?")[0]
            for cand in _EAN_EN_NOMBRE.findall(val.split("/")[-1]):
                ean = normalizar_ean(cand)
                if ean:
                    return ean
    return None


def _ean_de_tarjeta(item):
    for attr in ("gtin13", "gtin14", "gtin12", "gtin8", "gtin"):
        for el in item.select(f'[itemprop="{attr}"]'):
            val = el.get("content") or el.get_text(strip=True)
            ean = normalizar_ean(val)
            if ean:
                return ean
    for attr in ("data-gtin", "data-gtin13", "data-ean", "data-ean13", "data-barcode"):
        if item.get(attr):
            ean = normalizar_ean(item.get(attr))
            if ean:
                return ean
        el = item.find(attrs={attr: True})
        if el is not None:
            ean = normalizar_ean(el.get(attr))
            if ean:
                return ean
    if EAN_DE_IMAGEN:
        return _ean_de_imagen(item)
    return None


# ── precio ──────────────────────────────────────────────────────────────────
def _num(txt):
    m = _PRICE_RE.search(txt or "")
    if not m:
        return None
    raw = re.sub(r"[^\d.,]", "", m.group(0))
    if "," in raw and "." in raw:
        raw = raw.replace(".", "") if raw.rfind(",") > raw.rfind(".") else raw.replace(",", "")
    raw = raw.replace(",", ".")
    try:
        return float(raw)
    except ValueError:
        return None


def _fmt(v):
    s = f"{v:,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")
    return f"{s} €"


def _texto_precio(item):
    """Precio de venta del DOM: texto propio de product-price sin el tachado."""
    for sel in ("span.product-price", ".product-price", ".custom-price-style",
                "span.unit-price", ".price-value", ".product-price-wrapper"):
        el = item.select_one(sel)
        if el is None:
            continue
        if el.find_parent(class_=re.compile(r"\blist-price\b|custom-price-style-instead")):
            continue
        node = copy.copy(el)
        for junk in node.select(PRICE_JUNK):
            junk.decompose()
        # tema que parte el numero: 583 + 85 -> "583,85"
        v = node.select_one(".custom-price-value, .price-value")
        d = node.select_one(".custom-price-decimals")
        if v is not None and d is not None:
            txt = v.get_text(strip=True).rstrip(",.") + "," + d.get_text(strip=True)
        else:
            txt = node.get_text(" ", strip=True)
        txt = txt.replace(" ", " ")
        txt = re.sub(r"\s*\*+\s*", " ", txt)
        txt = re.sub(r"\s+", " ", txt).strip()
        if not re.search(r"\d", txt):
            continue
        m = _PRICE_RE.search(txt)
        return m.group(0).strip() if m else txt
    return ""


_DESDE_RE = re.compile(r"^\s*(?:ab|from|a partire da|d[eè]s|desde|vanaf|fr[\u00e5a]n)\b", re.I)


def _es_precio_desde(item, visible):
    """True si el numero visible es un precio 'Ab/desde' y NO lo que cuesta una
    unidad del producto que abre la ficha.

    Dos casos reales distintos:
      - pollin.de: 'Ab 0,15 €' es el precio por cantidad; la ficha cobra 0,39 €.
      - tuul.zone: 'Ab 6,49 €' es la variante mas barata; la ficha cobra 6,95 €.
    En tuul el 'Ab' es un nodo de texto suelto del wrapper, no un elemento con
    clase, por eso hay que mirar tambien el texto del wrapper."""
    if item.select_one(".product-price-from-text, .product-cheapest-price-price, "
                       ".product-price-from, .price-from"):
        return True
    for sel in ("span.product-price", ".product-price", ".product-price-wrapper"):
        el = item.select_one(sel)
        if el is None:
            continue
        node = copy.copy(el)
        for junk in node.select(".visually-hidden, .list-price, svg"):
            junk.decompose()
        if _DESDE_RE.match(node.get_text(" ", strip=True)):
            return True
    return bool(visible and _DESDE_RE.match(visible))


def _precio_json(item):
    """Precio del JSON `data-product-information`. Solo como RESPALDO.

    No es de fiar como fuente principal: en 0815.eu decia 40,81 cuando la web
    cobraba 45,67. Pero cuando la tarjeta solo publica un precio 'Ab' (escalonado)
    es el unico sitio del listado donde esta el precio unitario, y ahi SI cuadra
    con la ficha (pollin.de: JSON 0.39 = ficha 0,39 €, visible 'Ab 0,15 €')."""
    raw = item.get("data-product-information")
    if not raw:
        return None
    try:
        v = json.loads(raw).get("price")
        return float(v) if v is not None else None
    except (ValueError, TypeError, AttributeError):
        return None


def _precio(item):
    """Precio de VENTA de una unidad.

    Orden: texto visible (sin el tachado) -> meta[itemprop=price] si el visible
    no cuadra -> JSON solo si el visible es un precio 'Ab' escalonado.
    """
    visible = _texto_precio(item)
    meta_val = None
    for meta in item.select('meta[itemprop="price"], [itemprop="price"][content]'):
        if meta.find_parent(class_=re.compile(r"\blist-price\b")):
            continue
        try:
            meta_val = float(str(meta.get("content")).replace(",", "."))
        except (TypeError, ValueError):
            meta_val = None
        if meta_val is not None:
            break

    if _es_precio_desde(item, visible):
        unidad = meta_val if meta_val is not None else _precio_json(item)
        if unidad is not None:
            return _fmt(unidad)
        # Sin fuente del precio unitario se DESCARTA el producto: emitir el
        # 'Ab' falsea la rentabilidad (tuul.zone: 'Ab 6,49 €' contra 6,95 €
        # reales en la ficha).
        return ""

    if meta_val is not None:
        vis = _num(visible)
        if vis is not None and abs(vis - meta_val) < 0.011:
            return visible
        return _fmt(meta_val)
    return visible


# ── imagen ──────────────────────────────────────────────────────────────────
def _mejor_srcset(valor):
    best, best_w = "", -1
    for part in (valor or "").split(","):
        bits = part.strip().split()
        if not bits or bits[0].startswith("data:"):
            continue
        w = 0
        if len(bits) > 1:
            w = int(re.sub(r"\D", "", bits[-1]) or 0)
        if w > best_w:
            best, best_w = bits[0], w
    return best


def _imagen(item, base):
    cands = (item.select("img.product-image") or
             item.select(".product-image-wrapper img") or
             item.select(".product-image-link img") or
             item.select("img"))
    for img in cands:
        cls = " ".join(img.get("class") or [])
        if re.search(r"manufacturer-logo|badge|flag|icon", cls, re.I):
            continue
        for attr in ("data-src", "data-original", "data-image", "data-full-size-image-url"):
            v = (img.get(attr) or "").strip()
            if v and not v.startswith("data:"):
                return _abs(v, base)
        for attr in ("data-srcset", "srcset"):
            v = _mejor_srcset(img.get(attr))
            if v:
                return _abs(v, base)
        v = (img.get("src") or "").strip()
        if v and not v.startswith("data:") and "placeholder" not in v.lower():
            return _abs(v, base)
    return ""


def _abs(url, base):
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    return urljoin(base, url)


# ── parseo ──────────────────────────────────────────────────────────────────
def _es_ficha_de_producto(soup):
    """La pagina es una FICHA, no un listado."""
    return bool(soup.select_one(".product-detail, .product-detail-buy, "
                                ".cms-page-type-product, .product-detail-content"))


def _scope(soup):
    """Siempre acotado al listado. Si no hay listado y la pagina es una ficha,
    se devuelve vacio: los `div.card.product-box` que quedan son carruseles de
    cross-sell / 'visto recientemente' y NO son productos de la categoria
    (en bresser.de el script viejo devolvia 37 promociones de la portada)."""
    listing = soup.select(LISTING_SCOPE)
    if listing:
        return listing
    if _es_ficha_de_producto(soup):
        return []
    sliders = soup.select(SLIDER_SCOPE)
    return sliders or [soup]


def _limpia_titulo(txt):
    """El `title` del enlace suele venir decorado: 'Details - X - Artikelnummer: 1278386'."""
    t = re.sub(r"^\s*(?:Details|Detalles|Dettagli|Zum Produkt)\s*[-\u2013:]\s*", "", txt or "")
    t = re.sub(r"\s*[-\u2013]\s*Artikel(?:nummer)?\s*:?\s*[\w.-]+\s*$", "", t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip()


_TRUNCADO = re.compile(r"(?:\u2026|\.\.\.)\s*$")


def _nombre(item, a_el):
    """Nombre completo. El `h*`/`a` del listado puede venir cortado con '...':
    en ese caso gana el atributo `title`, que lleva el nombre entero (fallo 3 de
    la auditoria). Pero si el texto esta completo, el texto gana: el `title`
    trae adornos ('Details - ... - Artikelnummer: N')."""
    raw = item.get("data-product-information")
    if raw:
        try:
            n = (json.loads(raw).get("name") or "").strip()
            if n:
                return re.sub(r"\s+", " ", n)
        except (ValueError, AttributeError, TypeError):
            pass
    for el in (item.select_one("a.product-name"), item.select_one(".product-name"),
               item.select_one('[itemprop="name"]'), a_el,
               item.select_one(".product-image-wrapper img[title]")):
        if el is None:
            continue
        texto = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
        titulo = _limpia_titulo(el.get("title") or el.get("content") or el.get("alt") or "")
        if texto and not texto.startswith("{{") and not _TRUNCADO.search(texto):
            return texto
        if titulo and not titulo.startswith("{{"):
            return titulo
        if texto and not texto.startswith("{{"):
            return texto
    return ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    base = base_url or BASE or ""
    items = []
    for sc in _scope(soup):
        items.extend(sc.select(ITEM_SEL))
    out, vistos = [], set()
    for item in items:
        a_el = (item.select_one("a.product-name[href]") or
                item.select_one("a.product-image-link[href]") or
                item.select_one(".product-info a[href]") or
                item.select_one("a[href]"))
        if a_el is None and not SIN_ENLACE_OK:
            continue                      # cookie-consent / menu de cuenta / FAQ
        nombre = _nombre(item, a_el)
        precio = _precio(item)
        if not (nombre and precio):
            continue
        url = _abs(a_el.get("href") or "", base) if a_el is not None else base
        clave = url if (a_el is not None and url != base) else nombre
        if clave in vistos:
            continue
        vistos.add(clave)
        prod = {"nombre": nombre, "precio": precio,
                "imagen": _imagen(item, base), "url": url}
        ean = _ean_de_tarjeta(item)
        if ean:
            prod["ean"] = ean            # sin `asin`: nunca se inventa
        out.append(prod)
    return out


def _page_urls(html, cat_url):
    """Paginas 2..N del listado (Shopware: ?p=N)."""
    soup = BeautifulSoup(html, "lxml")
    nums = set()
    for inp in soup.select('.pagination input[name="p"][value], '
                           'nav.pagination-nav input[name="p"][value]'):
        el_id = inp.get("id") or ""
        if el_id and not re.fullmatch(r"p\d+", el_id):
            continue                      # p-first / p-prev / p-next / p-last
        if str(inp.get("value", "")).isdigit():
            nums.add(int(inp["value"]))
    for a in soup.select(".pagination a[href], nav.pagination-nav a[href]"):
        m = re.search(r"[?&]p=(\d+)", a.get("href") or "")
        if m:
            nums.add(int(m.group(1)))
    # zurbrueggen.de pagina con href="#" y el numero en data-page; el
    # `.page-last` lleva el total real (41). Sin esto se queda en 1 pagina.
    for a in soup.select('.pagination a[data-page], nav.pagination-nav a[data-page]'):
        if str(a.get("data-page", "")).isdigit():
            nums.add(int(a["data-page"]))
    if not nums:
        return []
    last = min(max(nums), MAX_PAGES)
    parts = urlsplit(cat_url)
    urls = []
    for n in range(2, last + 1):
        q = [(k, v) for k, v in parse_qsl(parts.query) if k != "p"] + [("p", str(n))]
        urls.append(urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), "")))
    return urls


# ── puntos de entrada del contrato KSD ──────────────────────────────────────
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    try:
        html = await page.content()
    except Exception:
        html = ""
    if not html:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
            html = c.get(cat_url).text
    return [cat_url] + _page_urls(html, cat_url or page.url)


def _ajax_listing(html, base_url):
    """URL + params del listado por AJAX de Shopware.

    Hay tiendas (tuul.zone) donde el HTML de la categoria trae
    `data-listing-total="148"` pero NINGUNA tarjeta: el listado lo pide el JS a
    `dataUrl` (/widgets/cms/navigation/<id>). Sin esto el scraper devuelve 0.
    """
    soup = BeautifulSoup(html, "lxml")
    w = soup.select_one("[data-listing-options]")
    if w is None:
        return None, {}
    try:
        opts = json.loads(w["data-listing-options"])
    except (ValueError, KeyError):
        return None, {}
    data_url = opts.get("dataUrl")
    if not data_url:
        return None, {}
    params = {k: str(v) for k, v in (opts.get("params") or {}).items()}
    return urljoin(base_url, data_url), params


def _sin_tarjetas_pero_con_total(html):
    soup = BeautifulSoup(html, "lxml")
    if any(sc.select(ITEM_SEL) for sc in _scope(soup)):
        return False
    el = soup.select_one("[data-listing-total]")
    try:
        return int(el.get("data-listing-total") or 0) > 0 if el is not None else False
    except ValueError:
        return False


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        out = _parse(r.text, str(r.url))
        if not out and _sin_tarjetas_pero_con_total(r.text):
            ajax, params = _ajax_listing(r.text, str(r.url))
            if ajax:
                params["p"] = params.get("p", "1")
                r2 = c.get(ajax, params=params,
                           headers={"X-Requested-With": "XMLHttpRequest"})
                if r2.status_code == 200:
                    out = _parse(r2.text, str(r.url))
        return out


def scrape_all(url, max_pages=MAX_PAGES):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        out = _parse(r.text, str(r.url))
        seen = {p["url"] for p in out}
        for u in _page_urls(r.text, str(r.url))[: max_pages - 1]:
            for p in _parse(c.get(u).text, u):
                if p["url"] not in seen:
                    seen.add(p["url"])
                    out.append(p)
    return out




# ======================================================================
# AJUSTES PROPIOS DE parfum.de (el motor generico se deja intacto)
# ======================================================================
# PLATAFORMA REAL: Shopware 6 **headless** con frontend Nuxt 3. La huella decia
# "shopware" y acierta en el fondo, pero el storefront NO es el de Shopware: no
# existe `.cms-element-product-listing` con tarjetas ni `meta[itemprop=price]`
# (las clases `cms-element-*` que se ven son del CMS de Shopware renderizadas
# por Nuxt, y los productos viajan dentro de `window.__NUXT__`). El motor DOM de
# `_generico_shopware` devuelve 0 aqui, asi que se usa la via que la propia web
# usa: su **store-api** publica, declarada en el HTML
#   window.__NUXT__.config.public.shopware = {endpoint, accessToken}
# Es la opcion que la espec marca como mejor ("API/XHR interna").
#
# Lo que da la API (verificado el 2026-10-02 en /duefte/ y /pflege/):
#   name, manufacturer.name (la marca NO va en `name`: "This is Her!..." sin
#   "Zadig & Voltaire"), ean -> GTIN de verdad, cover.media.url, seoUrls.
# PRECIO: `calculatedPrice.unitPrice`. El contexto declara `taxState: "gross"`
#   y `currency.isoCode: "EUR"`, o sea precio CON IVA en euros -> se emite
#   "46,99 €". `calculatedPrice.listPrice.price` es el TACHADO y solo se toma
#   como precio_anterior si es MAYOR que el de venta (en la mitad del catalogo
#   viene igual al de venta sin ser rebaja, el mismo caso que el
#   `compare_at_price` de Shopify en apohealth.de).
# PAGINACION: parametro `p` del product-listing (comprobado: la pagina 2
#   devuelve productos distintos, no solapa).
# Si la API no responde o no trae precio fresco -> lista VACIA, nunca cache.
import time as _time

API = "https://www.parfum.de/store-api"
TOKEN_POR_DEFECTO = "SWSCN0THOXBJWERRYNA0S3F6MQ"  # gitleaks:allow - sw-access-key publica de la tienda
POR_PAGINA = 100
MAX_PAGINAS_API = 5
_ESPERAS = (1.0, 3.0)


def _api_headers(token):
    return {"sw-access-key": token,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/124.0.0.0 Safari/537.36"),
            "Accept-Language": "de-DE,de;q=0.9"}


def _token_de_html(html):
    m = re.search(r'accessToken\s*:\s*"([A-Z0-9]{16,})"', html or "")
    return m.group(1) if m else TOKEN_POR_DEFECTO


def _ruta_seo(url):
    """'https://www.parfum.de/duefte/damen/' -> 'duefte/damen/'."""
    path = urlsplit(url or "").path or "/"
    return path.lstrip("/") or ""


def _post(cli, ruta, token, cuerpo):
    """POST con reintento: un fallo silencioso aqui deja la tienda a cero."""
    for intento in range(len(_ESPERAS) + 1):
        try:
            r = cli.post(API + ruta, headers=_api_headers(token), json=cuerpo)
            if r.status_code == 200:
                return r.json()
            if r.status_code not in (429, 500, 502, 503):
                return None
        except Exception:
            pass
        if intento < len(_ESPERAS):
            _time.sleep(_ESPERAS[intento])
    return None


def _id_categoria(cli, ruta, token):
    for valor in (ruta, ruta.rstrip("/"), ruta.rstrip("/") + "/"):
        d = _post(cli, "/seo-url", token,
                  {"limit": 1,
                   "filter": [{"type": "equals", "field": "seoPathInfo", "value": valor}]})
        for el in (d or {}).get("elements") or []:
            if el.get("routeName") == "frontend.navigation.page" and el.get("foreignKey"):
                return el["foreignKey"]
    return ""


def _producto_api(e):
    nombre = (e.get("translated") or {}).get("name") or e.get("name") or ""
    marca = ((e.get("manufacturer") or {}).get("translated") or {}).get("name") \
        or (e.get("manufacturer") or {}).get("name") or ""
    if marca and not nombre.lower().startswith(marca.lower()):
        nombre = f"{marca} {nombre}".strip()
    cp = e.get("calculatedPrice") or {}
    precio = cp.get("unitPrice")
    if precio is None or float(precio) <= 0:
        return None                      # sin precio fresco no se emite nada
    prod = {"nombre": nombre, "precio": _fmt(float(precio)), "imagen": "", "url": ""}
    lista = (cp.get("listPrice") or {}).get("price")
    if lista and float(lista) > float(precio):
        prod["precio_anterior"] = _fmt(float(lista))
    media = ((e.get("cover") or {}).get("media") or {})
    if media.get("url"):
        prod["imagen"] = media["url"]
    for su in (e.get("seoUrls") or []):
        if su.get("seoPathInfo"):
            prod["url"] = "https://www.parfum.de/" + su["seoPathInfo"].lstrip("/")
            break
    ean = normalizar_ean(e.get("ean") or (e.get("translated") or {}).get("ean"))
    if ean:
        prod["ean"] = ean                # `productNumber` NO es un EAN
    return prod if prod["nombre"] else None


def _listado_api(url, token=TOKEN_POR_DEFECTO, max_paginas=1):
    ruta = _ruta_seo(url)
    if not ruta:
        return []
    salida, vistos = [], set()
    with httpx.Client(timeout=40, follow_redirects=True) as cli:
        cid = _id_categoria(cli, ruta, token)
        if not cid:
            return []
        for p in range(1, max_paginas + 1):
            d = _post(cli, f"/product-listing/{cid}", token,
                      {"limit": POR_PAGINA, "p": p,
                       "associations": {"seoUrls": {}, "manufacturer": {}}})
            elementos = (d or {}).get("elements") or []
            if not elementos:
                break
            nuevos = 0
            for e in elementos:
                prod = _producto_api(e)
                if prod is None:
                    continue
                clave = prod.get("url") or prod["nombre"]
                if clave in vistos:
                    continue
                vistos.add(clave)
                salida.append(prod)
                nuevos += 1
            if nuevos == 0:
                break                    # la pagina siguiente solapa: se corta
            _time.sleep(1.0)             # ~1 peticion/segundo
    return salida


def scrape(url):
    return _listado_api(url, TOKEN_POR_DEFECTO, max_paginas=1)


def scrape_all(url, max_pages=MAX_PAGINAS_API):
    return _listado_api(url, TOKEN_POR_DEFECTO, max_paginas=max_pages)


async def extract_products(page):
    """El DOM no trae tarjetas: se pregunta a la store-api de la propia web.

    El token se lee del HTML servido (por si rota) y si no aparece se usa el
    conocido. `page` no se cierra ni se navega.
    """
    try:
        html = await page.content()
    except Exception:
        html = ""
    return _listado_api(page.url, _token_de_html(html), max_paginas=1)


async def discover_listing_urls(page, cat_url):
    """Paginas siguientes del listado. La API pagina por `p`, y la URL publica
    de la categoria acepta el mismo parametro."""
    salida = []
    for n in range(2, 4):
        partes = urlsplit(cat_url)
        q = [(k, v) for k, v in parse_qsl(partes.query) if k != "p"]
        q.append(("p", str(n)))
        salida.append(urlunsplit((partes.scheme, partes.netloc, partes.path,
                                  urlencode(q), "")))
    return salida


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(target), ensure_ascii=False))
