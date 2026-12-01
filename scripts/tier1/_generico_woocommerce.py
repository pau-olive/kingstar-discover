# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: *  (GENERICO WooCommerce / WordPress — el dominio se deduce de la URL)
# tecnica: HTML estatico. Tarjeta li.product / div.product-inner ACOTADA al
#          contenedor del listado (ul.products del archive), porque los carruseles
#          de "productos relacionados" / "upsells" usan la MISMA clase (en
#          ligatu.pt colaban 10 items ajenos).
#          PRECIO: span.price > ins (el precio de venta) con respaldo a span.price
#          descartando lo que cuelgue de <del>. En WooCommerce el <del> (tachado)
#          va ANTES del <ins> en el DOM, asi que "el primer importe" devuelve el
#          precio VIEJO (en ligatu.pt eso daba 29,99 € donde el real era 9,99 € en
#          20 de 20 productos).
#          Productos variables con rango ("12,00 € - 25,00 €") -> se emite el
#          MINIMO real de venta.
#          NOMBRE: h2/h3.woocommerce-loop-product__title; si viene truncado se
#          completa con el item_name de gtm4wp, el JSON-LD o el title del enlace.
#          IMAGEN: img.wp-post-image (NO el primer <img>, que puede ser un badge
#          o la imagen de hover; en clickclack.es el 2o <img> era la
#          hover-gallery-image). Se leen tambien los atributos de lazy-load de
#          los temas que ponen un data: SVG en el src (data-nectar-img-src del
#          tema Salient, data-wood-src de Woodmart, data-src, data-srcset...).
#          EAN: el sku de Woo a veces es un GTIN real (en ligatu.pt lo era en 78
#          de 100) -> se emite SOLO si pasa el digito de control GTIN.
#          Nunca emite "asin" (el data-product_id es el post_id de WordPress y
#          provocaria matches falsos contra Amazon).
#          PAGINACION: /page/N/ de WordPress, con deteccion de paginacion muerta
#          (si la pagina 2 solapa con la 1 se prueba ?paged=N y si no, se para).
import json
import re
import sys
import time
from urllib.parse import urljoin, urlparse, parse_qs, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8,fr;q=0.7,it;q=0.7,pt;q=0.7,"
                       "nl;q=0.6,de;q=0.6,pl;q=0.6,ro;q=0.6,cs;q=0.6",
}
MAX_PAGES = 4

# --------------------------------------------------------------- contenedores

#: contenedor del LISTADO, en orden de preferencia. Acotar aqui es lo que evita
#: que se cuelen los carruseles de cross-sell (misma clase ul.products).
SCOPE_SELECTORS = (
    "div.archive-products ul.products",
    "div.woocommerce-products-wrapper ul.products",
    "div.products-wrapper ul.products",
    "main ul.products",
    "#main ul.products",
    ".site-main ul.products",
    "#primary ul.products",
    ".content-area ul.products",
    "ul.products.columns-1, ul.products.columns-2, ul.products.columns-3, "
    "ul.products.columns-4, ul.products.columns-5, ul.products.columns-6",
    "ul.wc-block-grid__products",
    "div.wc-block-product-template",
    "ul.wp-block-post-template",
    "ul.products",
    "div.products",
    "div.product-grid",
    "div.products-grid",
)

#: tarjetas, en orden de preferencia (no se mezclan: li.product CONTIENE
#: div.product-inner, mezclarlas duplicaria).
CARD_SELECTORS = (
    "li.product",
    "li.wc-block-grid__product",
    "li.wc-block-product",
    "li.product-col",
    "li.type-product",
    "div.wc-block-grid__product",
    "li.wp-block-post",
    "div.product-item",
    "div.type-product",
    "article.product",
    "div.product-inner",
    "div.product-wrapper",
    "div.product",
)

#: bloques que NO son el listado de la categoria.
BAD_SCOPE_HINTS = (
    "related", "upsell", "up-sells", "cross-sell", "crosssell", "cross_sell",
    "slider", "carousel", "swiper", "slick", "owl", "flickity",
    "recently-viewed", "recently_viewed", "viewed-products", "also-bought",
    "widget_", "widget-area", "sidebar", "footer", "header", "offcanvas",
    "off-canvas", "modal", "popup", "quick-view", "quickview", "mini-cart",
    "mini_cart", "cart-drawer", "wishlist", "bestseller-slider",
)

# ------------------------------------------------------------------- utilidades

_AMOUNT_RE = re.compile(r"\d[\d.,\s  ']*")
_TRUNC_RE = re.compile(r"(\.\.\.|…)\s*$")
_UNIT_TXT_RE = re.compile(r"/\s*(kg|g|l|ml|cl|m2|m²|m|cm|pc|pz|ud|unidad|unit|"
                          r"unité|stk|st|szt|buc|lb|oz|dose|capsule|caps)\b", re.I)
_LONGITUDES_GTIN = (8, 12, 13, 14)
_PREFIJOS_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                          "25", "26", "27", "28", "29", "98", "99")


def _solo_digitos(v):
    return "".join(c for c in str(v or "") if c.isdigit())


def _checksum_gtin(c):
    """Digito de control GS1 (GTIN-8/12/13/14). Mismo algoritmo que
    backend/app/ean_utils.py."""
    if len(c) not in _LONGITUDES_GTIN:
        return False
    d = [int(x) for x in c]
    control, cuerpo = d[-1], d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == control


def _normalizar_ean(valor):
    """GTIN utilizable o "". Asi se descartan los sku de Woo que en realidad son
    el post_id de WordPress o una referencia interna."""
    c = _solo_digitos(valor)
    if not c or len(c) not in _LONGITUDES_GTIN or set(c) == {"0"}:
        return ""
    # un sku con letras NO es un GTIN aunque sus digitos cuadren
    if _solo_digitos(valor) != str(valor or "").strip():
        return ""
    if not _checksum_gtin(c):
        return ""
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _PREFIJOS_RESTRINGIDOS:
        return ""
    return c


def _limpia(t):
    return re.sub(r"\s+", " ", str(t or "").replace(" ", " ")).strip()


def _num(texto):
    """'3,149.00 €' / '9,99€' / '1 299 Kc' / '49 zl' -> float. El separador
    decimal es el ultimo punto/coma SOLO si deja 1-2 decimales; si deja 3 es
    separador de millares (1.299 = 1299)."""
    crudo = re.sub(r"[^\d.,]", "", str(texto or "").replace(" ", "").replace(" ", ""))
    if not crudo:
        return None
    corte = max(crudo.rfind("."), crudo.rfind(","))
    if corte == -1:
        entero, decimal = re.sub(r"\D", "", crudo), ""
    else:
        cola = re.sub(r"\D", "", crudo[corte + 1:])
        if len(cola) in (1, 2):
            entero, decimal = re.sub(r"\D", "", crudo[:corte]), cola
        else:                               # 1.299 / 1,299 -> millares
            entero, decimal = re.sub(r"\D", "", crudo), ""
    if not entero and not decimal:
        return None
    try:
        return float(f"{entero or '0'}.{decimal or '0'}")
    except ValueError:
        return None


def _base_of(url):
    p = urlparse(url or "")
    return f"{p.scheme or 'https'}://{p.netloc}"


def _cls_blob(el):
    cl = el.get("class") or []
    if isinstance(cl, str):
        cl = cl.split()
    return (" ".join(cl) + " " + (el.get("id") or "")).lower()


def _en_mal_sitio(el, limite=9):
    cur, d = el, 0
    while cur is not None and d < limite:
        if hasattr(cur, "get"):
            blob = _cls_blob(cur)
            if any(h in blob for h in BAD_SCOPE_HINTS):
                return True
        cur = cur.parent
        d += 1
    return False


# ------------------------------------------------------------------- JSON-LD

def _jsonld_blocks(soup):
    for sc in soup.select('script[type="application/ld+json"]'):
        raw = (sc.string or sc.get_text() or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            try:
                data = json.loads(re.sub(r",\s*([}\]])", r"\1", raw))
            except Exception:
                continue
        stack = [data]
        while stack:
            cur = stack.pop()
            if isinstance(cur, list):
                stack.extend(cur)
            elif isinstance(cur, dict):
                yield cur
                for v in cur.values():
                    if isinstance(v, (list, dict)):
                        stack.append(v)


def _key_of(url):
    p = urlparse(url or "")
    return (p.path or "/").rstrip("/").lower() or "/"


def _jsonld_index(soup):
    """{path: {"nombre":..., "ean":...}} del ItemList / de los Product."""
    idx = {}

    def _add(u, nombre, ean):
        k = _key_of(u)
        if not u or not k or k == "/":
            return
        cur = idx.setdefault(k, {"nombre": "", "ean": ""})
        if nombre and len(nombre) > len(cur["nombre"]):
            cur["nombre"] = nombre
        if ean and not cur["ean"]:
            cur["ean"] = ean

    for block in _jsonld_blocks(soup):
        t = block.get("@type") or ""
        t = t if isinstance(t, str) else " ".join(x for x in t if isinstance(x, str))
        if "ItemList" in t:
            for it in block.get("itemListElement") or []:
                if not isinstance(it, dict):
                    continue
                item = it.get("item") if isinstance(it.get("item"), dict) else it
                gt = ""
                for g in ("gtin13", "gtin12", "gtin14", "gtin8", "gtin", "ean"):
                    if item.get(g):
                        gt = _normalizar_ean(item.get(g))
                        if gt:
                            break
                _add(item.get("url") or it.get("url"), _limpia(item.get("name")), gt)
        elif "Product" in t:
            gt = ""
            for g in ("gtin13", "gtin12", "gtin14", "gtin8", "gtin", "ean"):
                if block.get(g):
                    gt = _normalizar_ean(block.get(g))
                    if gt:
                        break
            u = block.get("url") or ""
            offers = block.get("offers")
            if not u and isinstance(offers, dict):
                u = offers.get("url") or ""
            _add(u, _limpia(block.get("name")), gt)
    return idx


# --------------------------------------------------------------------- scope

def _cards(soup):
    """Tarjetas del LISTADO de la categoria, nunca las de los carruseles."""
    mejor = []
    for sel in SCOPE_SELECTORS:
        buenos = [s for s in soup.select(sel) if not _en_mal_sitio(s)]
        for scope in buenos:
            for csel in CARD_SELECTORS:
                found = [c for c in scope.select(csel) if not _en_mal_sitio(c, 4)]
                if len(found) >= 2:
                    if len(found) > len(mejor):
                        mejor = found
                    break
        if mejor:
            return mejor
    # sin contenedor reconocible: tarjetas sueltas descartando carruseles
    for csel in CARD_SELECTORS:
        found = [c for c in soup.select(csel) if not _en_mal_sitio(c)]
        if len(found) >= 2:
            return found
    for csel in CARD_SELECTORS:
        found = soup.select(csel)
        if found:
            return found
    return []


# -------------------------------------------------------------------- campos

def _gtm(card):
    """JSON de Google Tag Manager for WordPress embebido en la tarjeta."""
    el = card.select_one("[data-gtm4wp_product_data]")
    if not el:
        return {}
    try:
        d = json.loads(el.get("data-gtm4wp_product_data") or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


NOMBRES_GENERICOS = (
    "vista rapida", "vista rápida", "quick view", "quick look", "apercu rapide",
    "aperçu rapide", "anteprima", "vista previa", "ver producto", "ver mas",
    "ver más", "add to cart", "anadir al carrito", "añadir al carrito",
    "leer mas", "leer más", "read more", "select options", "elegir opciones",
    "ajouter au panier", "aggiungi al carrello", "comprar", "detalles",
    "in den warenkorb", "toevoegen aan winkelwagen", "dodaj do koszyka",
    "product", "producto",
)


def _generico(s):
    t = _limpia(s).lower()
    return (not t) or t in NOMBRES_GENERICOS or len(t) < 4


def _nombre(card, datos, ld_name):
    el = (card.select_one("h2.woocommerce-loop-product__title")
          or card.select_one("h3.woocommerce-loop-product__title")
          or card.select_one(".woocommerce-loop-product__title")
          or card.select_one(".wc-block-grid__product-title")
          or card.select_one(".wp-block-post-title")
          or card.select_one("h2.product-title") or card.select_one("h3.product-title")
          or card.select_one(".product-title") or card.select_one(".product-name")
          or card.select_one("h2") or card.select_one("h3") or card.select_one("h4"))
    nombre = _limpia(el.get_text(" ", strip=True)) if el else ""
    if nombre and not _TRUNC_RE.search(nombre):
        return nombre
    stem = _TRUNC_RE.sub("", nombre).strip()
    cands = [_limpia(datos.get("item_name")), _limpia(ld_name)]
    for a in card.select("a[title], a[aria-label]"):
        cands.append(_limpia(a.get("title") or a.get("aria-label")))
    for img in card.select("img[alt]"):
        cands.append(_limpia(img.get("alt")))
    cands = [c for c in cands if not _generico(c)]
    enteros = [c for c in cands if not _TRUNC_RE.search(c)]
    for grupo in (enteros, cands):
        mejor = ""
        for c in grupo:
            if len(c) > len(mejor):
                mejor = c
        if mejor and len(mejor) > len(stem):
            return mejor
    return nombre or (cands[0] if cands else "")


def _caja_precio(card):
    for sel in ("span.price", "div.price", "p.price", ".price",
                ".wc-block-grid__product-price", ".woocommerce-Price-amount"):
        el = card.select_one(sel)
        if el is not None:
            return el
    return None


def _importes(card):
    """Lista de importes (texto) del PRECIO DE VENTA de la tarjeta.
    <ins> manda sobre <del>: en Woo el tachado va ANTES en el DOM."""
    caja = _caja_precio(card)
    if caja is None:
        return []
    rebajado = caja.find("ins")
    ambito = rebajado if rebajado is not None else caja
    nodos = [n for n in ambito.select("span.woocommerce-Price-amount, bdi")
             if rebajado is not None or n.find_parent("del") is None]
    # bdi anidado en span.woocommerce-Price-amount: quitar los contenedores
    hojas = [n for n in nodos if not any(o is not n and o in n.descendants for o in nodos)]
    nodos = hojas or nodos
    if nodos:
        return [_limpia(n.get_text(" ", strip=True)) for n in nodos]
    # tema sin span.woocommerce-Price-amount: texto plano, fuera <del> y los
    # literales de accesibilidad de WooCommerce
    trozos = []
    for hijo in ambito.descendants:
        if getattr(hijo, "name", None) is not None:
            continue
        if hijo.find_parent(class_="screen-reader-text") is not None:
            continue
        if rebajado is None and hijo.find_parent("del") is not None:
            continue
        trozos.append(str(hijo))
    texto = _limpia(" ".join(trozos))
    if _UNIT_TXT_RE.search(texto):
        texto = _UNIT_TXT_RE.split(texto)[0]
    return [m.group(0).strip() for m in _AMOUNT_RE.finditer(texto)]


def _moneda(card, texto):
    """Simbolo/codigo de moneda que acompana al importe, si el importe salio sin el."""
    if re.search(r"[€$£₺]|zł|zł|Kč|Kč|lei|RON|PLN|CZK|HUF|Ft|SEK|kr|CHF|USD|GBP|EUR",
                 texto, re.I):
        return ""
    caja = _caja_precio(card)
    blob = _limpia(caja.get_text(" ", strip=True)) if caja is not None else ""
    m = re.search(r"(?:[€$£₺]|zł|zł|Kč|Kč|lei|RON|PLN|CZK|Ft|kr|CHF|USD|GBP|EUR)",
                  blob, re.I)
    return m.group(0) if m else ""


def _precio(card, datos):
    importes = _importes(card)
    pares = [(_num(t), t) for t in importes]
    pares = [(v, t) for v, t in pares if v is not None and v > 0]
    if not pares:
        valor = datos.get("price")
        if isinstance(valor, (int, float)) and valor > 0:
            return f"{float(valor):.2f}"
        if isinstance(valor, str) and _num(valor):
            return valor
        return ""
    # rango de producto variable ("12,00 € - 25,00 €") -> minimo real de venta
    texto = min(pares, key=lambda p: p[0])[1]
    sufijo = _moneda(card, texto)
    return f"{texto} {sufijo}".strip() if sufijo else texto


def _url(card, datos, base_url):
    base = _base_of(base_url)
    for sel in ("a.woocommerce-LoopProduct-link[href]", "a.woocommerce-loop-product__link[href]",
                "a.product-loop-title[href]", "h2 a[href]", "h3 a[href]",
                ".woocommerce-loop-product__title a[href]",
                ".wc-block-grid__product-link[href]", ".product-title a[href]",
                "a.product-image-link[href]", "div.product-image a[href]",
                "a.wp-block-post-title[href]", "a[href]"):
        for a in card.select(sel):
            href = (a.get("href") or "").strip()
            if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                continue
            low = href.lower()
            if any(x in low for x in ("add-to-cart", "add_to_cart", "?add", "wishlist",
                                      "compare", "/cart", "quickview", "yith-wc")):
                continue
            return urljoin(base + "/", href) if not href.startswith("http") else href
    enlace = _limpia(datos.get("productlink"))
    return enlace or base_url


def _imagen(card, base_url):
    base = _base_of(base_url)
    img = (card.select_one("img.wp-post-image")
           or card.select_one("img.attachment-woocommerce_thumbnail")
           or card.select_one(".wc-block-grid__product-image img")
           or card.select_one("div.product-image img")
           or card.select_one("a img"))
    if img is None:
        return ""
    for attr in ("data-large_image", "data-src", "data-lazy-src", "data-original",
                 "data-nectar-img-src", "data-wood-src", "data-cfsrc", "src"):
        v = (img.get(attr) or "").strip()
        if v and not v.startswith("data:") and not re.search(
                r"(placeholder|woocommerce-placeholder|blank|loader|lazy|spacer|pixel)",
                v, re.I):
            return urljoin(base + "/", v)
    mejor, ancho = "", -1
    for parte in (img.get("srcset") or img.get("data-srcset")
                  or img.get("data-nectar-img-srcset") or "").split(","):
        tr = parte.strip().split()
        if not tr:
            continue
        w = 0
        if len(tr) > 1 and tr[1].endswith("w"):
            try:
                w = int(tr[1][:-1])
            except ValueError:
                w = 0
        if w >= ancho:
            mejor, ancho = tr[0], w
    return urljoin(base + "/", mejor) if mejor else ""


def _ean(card, datos, ld_ean):
    if ld_ean:
        return ld_ean
    e = _normalizar_ean(datos.get("sku"))
    if e:
        return e
    for attr in ("data-product_sku", "data-sku", "data-ean", "data-gtin",
                 "data-gtin13", "data-barcode"):
        for el in card.select(f"[{attr}]"):
            e = _normalizar_ean(el.get(attr))
            if e:
                return e
    for sel in ("[itemprop='gtin13']", "[itemprop='gtin12']", "[itemprop='gtin']",
                "span.sku", ".sku_wrapper .sku", "[class*='gtin']"):
        for el in card.select(sel):
            e = _normalizar_ean(el.get("content") or _limpia(el.get_text()))
            if e:
                return e
    return ""


# ---------------------------------------------------------------------- parse

def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    ld = _jsonld_index(soup)
    out, seen = [], set()
    for card in _cards(soup):
        datos = _gtm(card)
        u = _url(card, datos, base_url)
        info = ld.get(_key_of(u)) or {}
        nombre = _nombre(card, datos, info.get("nombre", ""))
        precio = _precio(card, datos)
        if not nombre or not precio:
            continue
        if u in seen:
            continue
        seen.add(u)
        p = {"nombre": nombre, "precio": precio,
             "imagen": _imagen(card, base_url), "url": u}
        ean = _ean(card, datos, info.get("ean", ""))
        if ean:
            p["ean"] = ean
        out.append(p)
    return out


# ----------------------------------------------------------------- paginacion

def _raiz(cat_url):
    p = urlparse(cat_url)
    path = re.sub(r"/page/\d+/?$", "/", p.path or "/")
    if not path.endswith("/"):
        path += "/"
    return urlunparse(p._replace(path=path))


def _page_url(cat_url, n, modo="path"):
    p = urlparse(_raiz(cat_url))
    if modo == "path":
        return urlunparse(p._replace(path=f"{p.path}page/{n}/"))
    q = parse_qs(p.query)
    q["paged"] = [str(n)]
    return urlunparse(p._replace(query=urlencode(q, doseq=True)))


def _declaradas(html, cat_url):
    soup = BeautifulSoup(html, "lxml")
    maxp = 1
    for a in soup.select("nav.woocommerce-pagination a.page-numbers, "
                         "ul.page-numbers a.page-numbers, a.page-numbers, "
                         ".wp-block-query-pagination a, .pagination a[href]"):
        m = re.search(r"/page/(\d+)", a.get("href") or "")
        if m:
            maxp = max(maxp, int(m.group(1)))
        m = re.search(r"[?&]paged?=(\d+)", a.get("href") or "")
        if m:
            maxp = max(maxp, int(m.group(1)))
        t = _limpia(a.get_text())
        if t.isdigit():
            maxp = max(maxp, int(t))
    return maxp


def _solapan(a, b):
    sa, sb = {p["url"] for p in a}, {p["url"] for p in b}
    if not sa or not sb:
        return True
    return len(sa & sb) / float(len(sb)) > 0.5


# ------------------------------------------- puntos de entrada del contrato KSD

async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    declaradas = _declaradas(html, cat_url)
    if declaradas <= 1:
        return [cat_url]
    p1 = _parse(html, cat_url)
    modo = ""
    try:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=25) as cli:
            for cand in ("path", "query"):
                r = cli.get(_page_url(cat_url, 2, cand))
                if r.status_code == 200 and p1 and not _solapan(p1, _parse(r.text, cat_url)):
                    modo = cand
                    break
                time.sleep(1.1)
    except Exception:
        modo = ""
    if not modo:
        return [cat_url]
    return [cat_url] + [_page_url(cat_url, n, modo)
                        for n in range(2, min(declaradas, MAX_PAGES) + 1)]


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as cli:
        r = cli.get(url)
        r.raise_for_status()
        prods = _parse(r.text, str(r.url))
        declaradas = _declaradas(r.text, str(r.url))
        if not prods or declaradas <= 1:
            return prods
        seen = {p["url"] for p in prods}
        modo = ""
        for cand in ("path", "query"):
            try:
                time.sleep(1.1)
                r2 = cli.get(_page_url(url, 2, cand))
                if r2.status_code != 200:
                    continue
                got = _parse(r2.text, str(r.url))
            except Exception:
                continue
            if got and not _solapan(prods, got):
                modo = cand
                nuevos = [p for p in got if p["url"] not in seen]
                seen.update(p["url"] for p in nuevos)
                prods.extend(nuevos)
                break
        if not modo:
            return prods
        for n in range(3, min(declaradas, MAX_PAGES) + 1):
            try:
                time.sleep(1.1)
                rp = cli.get(_page_url(url, n, modo))
                rp.raise_for_status()
            except Exception:
                break
            nuevos = [p for p in _parse(rp.text, str(r.url)) if p["url"] not in seen]
            if not nuevos:
                break
            seen.update(p["url"] for p in nuevos)
            prods.extend(nuevos)
    return prods


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else ""
    if not u:
        raise SystemExit("uso: _generico_woocommerce.py <url_categoria>")
    print(json.dumps(scrape(u), ensure_ascii=False))
