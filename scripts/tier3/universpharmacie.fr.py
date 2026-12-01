# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: universpharmacie.fr
# tecnica: HTML estatico. Tarjeta article.product-miniature / div.thumbnail-container
#          acotada al contenedor del listado (#js-product-list) para no colar
#          carruseles de cross-sell. Precio span.price excluyendo el tachado
#          (span.regular-price / .old-price / .product-discount). Nombre completo
#          del JSON-LD ItemList o del title del enlace (el h3 viene truncado).
#          EAN del final del slug SOLO si pasa el digito de control GTIN.
#          Paginacion ?page=N con deteccion de "el servidor la ignora": si la
#          pagina 2 solapa con la 1 se usa la via ajax ?from-xhr=1&ajax=1.
#          Nunca emite "asin" (el id_product de PrestaShop provoca matches falsos).
# ---------------------------------------------------------------------------
# universpharmacie.fr (PrestaShop 8, farmacia) — adaptacion del generico.
#
# POR QUE SE HABIA DESCARTADO: "PrestaShop pero categorias 0 productos sin JS".
# Es cierto a medias: la categoria HOJA (p.ej. /690-paracetamol) sirve el
# `#js-product-list` VACIO y lo rellena por XHR. La via buena NO es el navegador,
# es el propio XHR de PrestaShop:
#       GET <url_categoria>?from-xhr=1&ajax=1   -> 200 application/json
#   con `products[]` (54 por pagina), `rendered_products` (el mismo HTML de las
#   tarjetas, con `meta[itemprop=gtin13]`) y `pagination.pages_count`.
# Las categorias HUB (/661-medicaments) no tienen `#js-product-list` y si traen
# 12 tarjetas servidas ("Nos Meilleures Ventes" de esa rama); se aprovechan.
#
# PRECIO: `span.price` del `rendered_products` = precio de VENTA con IVA
#   (`price` del JSON dice lo mismo: 2,18 €). El tachado es
#   `span.regular-price`, que el generico excluye. Moneda EUR.
# EAN: `meta[itemprop="gtin13"]` de cada tarjeta, validado con digito de control.
#   El `reference` (3595583, CIP7 frances) NO es un GTIN y no se emite.
#   `asin` NUNCA se emite.
# PAGINACION: `?from-xhr=1&ajax=1&page=N`, con `pages_count` del propio JSON.
# ---------------------------------------------------------------------------
import base64
import json
import re
import unicodedata
import sys
import time
from urllib.parse import urljoin, urlparse, parse_qs, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9,fr;q=0.8,it;q=0.8,pt;q=0.8,en;q=0.7",
}
MAX_PAGES = 4

# ----------------------------------------------------------------- utilidades

#: contenedores del listado, en orden de preferencia. Acotar aqui es lo que
#: evita que se cuelen los carruseles ("tambien te puede interesar", portada...).
SCOPE_SELECTORS = (
    "#js-product-list",
    "#js-product-list-wrapper",
    "div.js-product-list",
    "section#products #product-list",
    "section#products",
    "#products",
    "#product-list",
    "#center_column ul.product_list",
    "#center_column div.product_list",
    "ul.product_list",
    "div.product_list",
    "#category-products",
)

#: tarjetas, en orden de preferencia (no se mezclan para no duplicar:
#: article.product-miniature CONTIENE div.thumbnail-container).
CARD_SELECTORS = (
    "article.product-miniature",
    "div.product-miniature",
    "li.product-miniature",
    "article.js-product-miniature",
    "div.js-product-miniature",
    "li.js-product-miniature",
    "article.product",
    "div.thumbnail-container",
    "li.ajax_block_product",
    "div.ajax_block_product",
    "li.product_list_item",
    "div.js-product",
    "div.product-container",
)

#: si no hay contenedor de listado, se descartan las tarjetas que cuelgan de
#: estos bloques (carruseles / cross-sell / bloques de portada).
CAROUSEL_HINTS = (
    "carousel", "slider", "slick", "swiper", "owl", "tabs", "tab-pane",
    "crossselling", "cross-selling", "accessories", "product-accessories",
    "featured-products", "productscategory", "viewed-products", "blockcart",
    "footer", "header", "homeslider", "bestsellers", "newproducts",
    "specials", "block_content", "sidebar", "left_column", "right_column",
    "modal", "popup", "quickview", "related",
)

#: tokens de clase que NUNCA son el precio de venta: tachado, PVPR, % de
#: descuento, precio por unidad de medida, trozos del precio partido en dos...
_BAD_CLS_RE = re.compile(
    r"(?:^|[-_ ])(old|was|regular|crossed|strike|rrp|pvpr|pvp|before|ancien|"
    r"barre|barree|listino|tachado|prime|unit|tax|ecotax|percent|"
    r"pourcent|reduction|saving|economie|economia|risparmio|discount|decimal|"
    r"cents|centimes|integer|entier|currency|symbol|sign|suffix|prefix|label|"
    r"old_price|ht)(?:$|[-_ ])", re.I)

#: "no-discount"/"has-discount" NO son precio tachado: se borran antes de mirar
_NEG_CLS_RE = re.compile(r"(?:^|[-_ ])(?:no|non|has|sans|without|senza|sin)[-_]"
                         r"(?:discount|reduction|sale|promo|rebaja|sconto)", re.I)

#: si la clase dice "current"/"sale" manda ella aunque tambien diga "discount"
#: (fitadium.com: class="price current-price-discount" ES el precio de venta).
_GOOD_CLS_RE = re.compile(r"(?:^|[-_ ])(current|sale|final|now|actual|venta|vendita)(?:$|[-_ ])", re.I)

#: precio con IVA cuando la tienda muestra HT y TTC (achat-electrique.com).
TTC_SELECTORS = (
    "div.price_ttc", "span.price_ttc", ".price_ttc", ".price-ttc",
    ".product-price-ttc", ".price-with-tax", ".prix-ttc",
)

#: texto que delata un precio por unidad de medida (nunca el del producto)
_UNIT_TXT_RE = re.compile(r"/\s*(kg|g|l|ml|cl|m2|m²|m|cm|pc|pz|ud|unidad|unit|"
                          r"unité|stk|st|lb|oz|dose|capsule|caps)\b", re.I)
#: fallback: selectores clasicos de PrestaShop si el barrido por clase no da nada
PRICE_SELECTORS = (
    "div.product-price-and-shipping span.price",
    "div.current-price span.price",
    "span.product-price span.price",
    "span.price",
    "div.price",
    "span.product-price",
    "div.product-price",
    "span[itemprop='price']",
    "div.content_price span.price",
    "p.our_price_display",
    "span.current-price-value",
)

_SPLIT_PRICE_RE = re.compile(r"^(\d{1,6})\s*([€$£])\s*(\d{2})$")
_NUM_RE = re.compile(r"\d{1,3}(?:[.\s\u00a0]\d{3})*(?:[.,]\d{1,2})?|\d+[.,]\d{1,2}|\d+")

_PRICE_RE = re.compile(r"\d")
_TRUNC_RE = re.compile(r"(\.\.\.|…)\s*$")
_EAN_SLUG_RE = re.compile(r"[-_/](\d{12,14})(?:\.html?|/?)$", re.I)
_LONGITUDES_GTIN = (8, 12, 13, 14)
_PREFIJOS_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                          "25", "26", "27", "28", "29")


def _solo_digitos(v):
    return "".join(c for c in str(v or "") if c.isdigit())


def _checksum_gtin(c):
    """Digito de control GS1 (GTIN-8/12/13/14). Copiado de backend/app/ean_utils.py."""
    if len(c) not in _LONGITUDES_GTIN:
        return False
    d = [int(x) for x in c]
    control, cuerpo = d[-1], d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == control


def _normalizar_ean(valor):
    """GTIN utilizable o "" . UPC-12 -> GTIN-13; fuera checksum malo y 02/04/20-29."""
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


def _base_of(url):
    p = urlparse(url)
    return f"{p.scheme or 'https'}://{p.netloc}"


def _key_of(url):
    p = urlparse(url)
    return (p.path or "/").rstrip("/").lower() or "/"


def _txt(el):
    return el.get_text(" ", strip=True) if el else ""


def _norm_name(s):
    return re.sub(r"[^0-9a-z]+", "", (s or "").lower())


def _classes_of(el):
    cl = el.get("class") or []
    if isinstance(cl, str):
        cl = cl.split()
    return " ".join(cl).lower() + " " + (el.get("id") or "").lower()


# ----------------------------------------------------------------- JSON-LD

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


def _jsonld_index(soup):
    """{path_url: {"nombre":..., "ean":...}} desde el ItemList / los Product."""
    idx = {}

    def _add(u, nombre, ean):
        if not u:
            return
        k = _key_of(u)
        if not k or k == "/":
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
                _add(item.get("url") or it.get("url"),
                     (item.get("name") or "").strip(), gt)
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
            _add(u, (block.get("name") or "").strip(), gt)
    return idx


# ----------------------------------------------------------------- scope

def _cards(soup):
    """Tarjetas del LISTADO (acotado) — nunca las de los carruseles."""
    for sel in SCOPE_SELECTORS:
        for scope in soup.select(sel):
            for csel in CARD_SELECTORS:
                found = scope.select(csel)
                if len(found) >= 2:
                    return found
    # sin contenedor de listado: tarjetas sueltas, descartando carruseles
    for csel in CARD_SELECTORS:
        found = soup.select(csel)
        if not found:
            continue
        limpio = []
        for c in found:
            malo = False
            p = c.parent
            depth = 0
            while p is not None and depth < 7:
                blob = _classes_of(p) if hasattr(p, "get") else ""
                if any(h in blob for h in CAROUSEL_HINTS):
                    malo = True
                    break
                p = p.parent
                depth += 1
            if not malo:
                limpio.append(c)
        if limpio:
            return limpio
    return []


# ----------------------------------------------------------------- campos

def _cls_blob(el):
    cl = el.get("class") or []
    if isinstance(cl, str):
        cl = cl.split()
    return " ".join(cl)


def _bad_price_el(el, card):
    """True si el elemento (o algun ancestro dentro de la tarjeta) marca el
    precio tachado / PVPR / % / precio por unidad / trozo del precio."""
    cur, depth = el, 0
    while cur is not None and cur is not card and depth < 6:
        if getattr(cur, "name", "") in ("del", "s", "strike"):
            return True
        if hasattr(cur, "get"):
            blob = _cls_blob(cur)
            # "no-discount" / "has-discount" son del contenedor de la tarjeta,
            # no marcan un precio tachado (parapharmatop.fr).
            blob = _NEG_CLS_RE.sub(" ", blob)
            if "line-through" in (cur.get("style") or ""):
                return True
            if _BAD_CLS_RE.search(blob) and not _GOOD_CLS_RE.search(blob):
                return True
        cur = cur.parent
        depth += 1
    return False


def _clean_price(t):
    t = re.sub(r"\s+", " ", (t or "")).strip()
    m = _SPLIT_PRICE_RE.match(t)          # "64 €99" (temas franceses) -> "64,99 €"
    if m:
        return f"{m.group(1)},{m.group(3)} {m.group(2)}"
    return t


def _num(t):
    """Primer importe del texto como float, o None."""
    t = re.sub(r"\s|\u00a0", "", t or "")
    m = re.search(r"\d+(?:[.,]\d{3})*(?:[.,]\d{1,2})?", t)
    if not m:
        return None
    v = m.group(0)
    if v.count(",") and v.count("."):
        v = v.replace(".", "").replace(",", ".") if v.rindex(",") > v.rindex(".") \
            else v.replace(",", "")
    elif v.count(",") == 1 and len(v.split(",")[1]) <= 2:
        v = v.replace(",", ".")
    elif v.count(",") >= 1:
        v = v.replace(",", "")
    elif v.count(".") > 1 or (v.count(".") == 1 and len(v.split(".")[1]) == 3):
        v = v.replace(".", "")
    try:
        return float(v)
    except ValueError:
        return None


def _es_precio(t):
    if not t or not _PRICE_RE.search(t):
        return False
    if _UNIT_TXT_RE.search(t):
        return False
    if "%" in t and not re.search(r"[€$£]|\d[.,]\d{2}", t):
        return False
    return _num(t) is not None


def _price(card):
    """Precio de venta. Pasos: 1) TTC si la tienda lista HT y TTC. 2) elemento
    marcado "current"/"sale". 3) el candidato mas interno (se descartan los
    contenedores que envuelven a otro candidato) y, si quedan varios importes
    distintos, el MENOR (el rebajado; el otro es el tachado)."""
    # 1) HT vs TTC
    for sel in TTC_SELECTORS:
        for el in card.select(sel):
            t = _clean_price(_txt(el))
            if _es_precio(t):
                return t

    cands = []
    seen = set()
    for el in card.select("[class*='price'], [class*='Price'], [class*='prix'], "
                          "[class*='prezzo'], [class*='preco'], [itemprop='price']"):
        if id(el) in seen:
            continue
        seen.add(id(el))
        if _bad_price_el(el, card):
            continue
        t = _clean_price(_txt(el))
        if _es_precio(t):
            cands.append((el, t))
    if not cands:
        for sel in PRICE_SELECTORS:
            for el in card.select(sel):
                if _bad_price_el(el, card):
                    continue
                t = _clean_price(_txt(el))
                if _es_precio(t):
                    return t
        return ""

    # 2) el que la propia web marca como precio actual
    for el, t in cands:
        if _GOOD_CLS_RE.search(_cls_blob(el)):
            return t

    # 3) fuera los contenedores que envuelven a otro candidato
    els = [e for e, _ in cands]
    hojas = [(e, t) for e, t in cands
             if not any(o is not e and o in e.descendants for o in els)]
    hojas = hojas or cands
    vals = [(_num(t), t) for _, t in hojas]
    vals = [(v, t) for v, t in vals if v is not None]
    if not vals:
        return hojas[0][1]
    if len({v for v, _ in vals}) == 1:
        return vals[0][1]
    return min(vals)[1]          # el rebajado es el menor


def _url(card, base_url):
    base = _base_of(base_url)
    # modulo de ofuscacion de enlaces: la URL real va en base64 en data-o
    for el in card.select("[data-o]"):
        try:
            cand = base64.b64decode(el.get("data-o") or "", validate=True).decode("utf-8", "ignore")
        except Exception:
            continue
        if cand.startswith("http") and (".html" in cand or "/" in cand) and "/brand/" not in cand:
            return cand
    cands = ("h3.product-title a[href]", ".product-title a[href]", "h2 a[href]",
             "h3 a[href]", "a.product-thumbnail[href]", "a.thumbnail[href]",
             ".product-name[href]", "a.product-name[href]", "a[href]")
    for sel in cands:
        for a in card.select(sel):
            href = (a.get("href") or "").strip()
            if not href or href.startswith(("#", "javascript:", "mailto:")):
                continue
            low = href.lower()
            if any(x in low for x in ("add-to-cart", "addtocart", "wishlist",
                                      "compare", "/cart", "?add=", "quickview")):
                continue
            return urljoin(base + "/", href) if not href.startswith("http") else href
    return base_url


def _image(card, base_url):
    base = _base_of(base_url)
    imgs = (card.select("a.product-thumbnail img") or card.select(".product-image img")
            or card.select(".thumbnail img") or card.select("img"))
    for img in imgs:
        for attr in ("data-full-size-image-url", "data-image-large-src", "data-src",
                     "data-original", "data-lazy", "data-echo", "data-srcset", "srcset"):
            v = (img.get(attr) or "").strip()
            if v:
                v = v.split(",")[0].strip().split(" ")[0]
                if v and not v.startswith("data:"):
                    return urljoin(base + "/", v)
        v = (img.get("src") or "").strip()
        if v and not v.startswith("data:") and not re.search(
                r"(placeholder|blank|loader|lazy|spacer|pixel)\.(gif|png|jpg|svg)", v, re.I):
            return urljoin(base + "/", v)
    return ""


#: titles/alts genericos que no son el nombre del producto
NOMBRES_GENERICOS = (
    "vista rapida", "vista rápida", "quick view", "apercu rapide", "aperçu rapide",
    "anteprima", "anteprima rapida", "vista previa", "ver producto", "ver mas",
    "ver más", "add to cart", "anadir al carrito", "añadir al carrito",
    "ajouter au panier", "aggiungi al carrello", "comprar", "detalles",
    "mas informacion", "más información", "voir le produit", "product",
)


def _generico(s):
    t = (s or "").strip().lower()
    return (not t) or t in NOMBRES_GENERICOS or len(t) < 4


def _parece_precio(s):
    """True si el texto es un importe, no un nombre. Algunos temas de
    PrestaShop meten el precio en un <h3> suelto dentro de la tarjeta
    (kidylusion.com), y el <h3> generico lo cazaba como nombre."""
    t = (s or "").strip()
    if not t or re.search(r"[A-Za-z\u00c0-\u00ff]{3,}", t):
        return False
    return bool(re.search(r"\d", t)) and bool(re.match(r"^[\s\d.,:;%+\-/\u20ac$\u00a3kr]+$", t, re.I))


#: selectores del nombre, de mas especifico a mas generico. Los que llevan
#: clase/itemprop van primero: el "h3" pelado no es fiable.
NAME_SELECTORS = (
    "h3.product-title", "h2.product-title", "h1.product-title", ".product-title",
    "[itemprop='name']", ".product-name", "a.product-name", ".product_name",
    ".name", "h3", "h2", "h4",
)


def _fold(s):
    """Normaliza para comparar con el slug: sin acentos, solo [0-9a-z]."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return re.sub(r"[^0-9a-z]+", "", s.lower())


_EAN_TOK_RE = re.compile(r"^\d{8,14}$")


def _slug_tokens(url):
    """Palabras del slug del producto, sin la extension, sin el id de delante
    ni el EAN de detras."""
    try:
        path = urlparse(url).path
    except Exception:
        return []
    seg = [p for p in path.split("/") if p]
    if not seg:
        return []
    last = re.sub(r"\.(html?|php|aspx?)$", "", seg[-1], flags=re.I)
    last = last.split("#")[0]
    toks = [t for t in re.split(r"[-_]+", last) if t]
    while toks and _EAN_TOK_RE.match(toks[-1]):
        toks.pop()
    return toks


def _caps(tokens, muestra):
    """Pone los trozos del slug en la caja del trozo visible del nombre."""
    letras = [c for c in muestra if c.isalpha()]
    todo_mayus = bool(letras) and all(c.isupper() for c in letras)
    out = []
    for t in tokens:
        if todo_mayus:
            out.append(t.upper())
        elif t.islower() and t.isalpha():
            out.append(t[:1].upper() + t[1:])
        else:
            out.append(t)
    return out


def _completa_con_slug(stem, url):
    """Pega al trozo visible del nombre las palabras que faltan, sacadas del
    slug de la URL. Es la unica via cuando la web no publica el nombre entero
    en ningun sitio: el h3, el title y el alt vienen todos cortados por el
    servidor (legusplay.com, elpaisdejauja.es, babyprendas.com)."""
    toks = _slug_tokens(url)
    if len(toks) < 2:
        return ""
    folded = [_fold(t) for t in toks]
    palabras = (stem or "").split()
    if not palabras:
        return ""
    # "pre" = palabras del principio que el slug no trae (la marca: en
    # babyprendas.com el nombre es "Trixie - Mochila..." y el slug empieza en
    # "mochila"). "sobra" = palabras del final que se sueltan porque la ultima
    # puede venir cortada a media palabra ("Batal...").
    for pre in range(min(4, len(palabras))):
        prefijo = palabras[:pre]
        for sobra in range(len(palabras) - pre):
            vis = palabras[pre:len(palabras) - sobra]
            objetivo = _fold(" ".join(vis))
            if len(objetivo) < 5:
                break
            for ini in range(len(folded)):
                acc = ""
                for k in range(ini, len(folded)):
                    acc += folded[k]
                    if acc == objetivo:
                        resto = toks[k + 1:]
                        if not resto:
                            return ""
                        cand = " ".join(prefijo + vis + _caps(resto, " ".join(vis)))
                        return cand if len(cand) > len(stem) else ""
                    if not objetivo.startswith(acc):
                        break
    return ""


def _nombre_del_slug(url):
    """Nombre entero desde el slug cuando la tarjeta no da ninguno usable."""
    toks = _slug_tokens(url)
    while toks and toks[0].isdigit():
        toks.pop(0)
    if len(toks) < 2:
        return ""
    return " ".join(t[:1].upper() + t[1:] if t.islower() and t.isalpha() else t
                    for t in toks)


def _name(card, ld_name, url=""):
    """Nombre completo. El h3 del listado suele venir truncado con "..." desde el
    servidor; el completo esta en el JSON-LD ItemList, en el title del enlace o,
    si no, en el slug de la URL. Pero si el h3 YA esta completo se respeta: el
    alt de la imagen puede estar truncado aunque el h3 no lo este (pixelatoy.com)."""
    h3 = ""
    for sel in NAME_SELECTORS:
        for el in card.select(sel):
            t = _txt(el)
            if t and not _parece_precio(t):
                h3 = t
                break
        if h3:
            break
    if h3 and not _TRUNC_RE.search(h3):
        return h3                                   # ya viene entero

    title_attr = ""
    for a in card.select("a[title]"):
        t = (a.get("title") or "").strip()
        if not _generico(t) and len(t) > len(title_attr):
            title_attr = t
    alt = ""
    for img in card.select("img[alt]"):
        t = (img.get("alt") or "").strip()
        t = re.sub(r"\s+\d+$", "", t)              # "... 2" de la 2a miniatura
        if not _generico(t) and len(t) > len(alt):
            alt = t

    stem = _TRUNC_RE.sub("", h3).strip()
    core = _norm_name(stem)[:14]
    cands = [c for c in (ld_name, title_attr, alt) if c]
    if h3:
        cands = [c for c in cands if (not core) or _norm_name(c).startswith(core)]
    # el mejor: completo (sin "...") y mas largo que el h3
    enteros = [c for c in cands if not _TRUNC_RE.search(c)]
    for grupo in (enteros, cands):
        mejor = ""
        for c in grupo:
            if len(c) > len(mejor):
                mejor = c
        if mejor and len(mejor) > len(stem):
            if not _TRUNC_RE.search(mejor):
                return mejor
            stem = _TRUNC_RE.sub("", mejor).strip()  # sigue cortado: al slug
            h3 = mejor
    # ultimo recurso: completar el trozo visible con el slug de la URL
    if url:
        desde_slug = _completa_con_slug(stem, url)
        if desde_slug:
            return desde_slug
        if not stem:
            return _nombre_del_slug(url)
    return h3 or (cands[0] if cands else "")


def _ean(card, url, ld_ean):
    if ld_ean:
        return ld_ean
    for attr in ("data-ean", "data-ean13", "data-gtin", "data-gtin13", "data-barcode"):
        for el in card.select(f"[{attr}]"):
            e = _normalizar_ean(el.get(attr))
            if e:
                return e
    for sel in ("[itemprop='gtin13']", "[itemprop='gtin12']", "[itemprop='gtin14']",
                "[itemprop='gtin']", ".reference-ean13", "[class*='ean13']"):
        for el in card.select(sel):
            e = _normalizar_ean(el.get("content") or _txt(el))
            if e:
                return e
    m = _EAN_SLUG_RE.search(_key_of(url))
    if m:
        return _normalizar_ean(m.group(1))
    return ""


# ----------------------------------------------------------------- parse

def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    ld = _jsonld_index(soup)
    out, seen = [], set()
    for card in _cards(soup):
        u = _url(card, base_url)
        k = _key_of(u)
        info = ld.get(k) or {}
        nombre = _name(card, info.get("nombre", ""), u)
        precio = _price(card)
        if not nombre or not precio:
            continue
        if u in seen:
            continue
        seen.add(u)
        p = {"nombre": re.sub(r"\s+", " ", nombre).strip(), "precio": precio,
             "imagen": _image(card, base_url), "url": u}
        ean = _ean(card, u, info.get("ean", ""))
        if ean:
            p["ean"] = ean
        out.append(p)
    return out


def _parse_ajax(data, base_url):
    """Respuesta de ?from-xhr=1&ajax=1 : HTML renderizado o products[]."""
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            return []
    if not isinstance(data, dict):
        return []
    for k in ("rendered_products", "rendered_products_top", "products_html"):
        h = data.get(k)
        if isinstance(h, str) and "product" in h:
            got = _parse(h, base_url)
            if got:
                return got
    base = _base_of(base_url)
    out, seen = [], set()
    for pr in data.get("products") or []:
        if not isinstance(pr, dict):
            continue
        u = pr.get("url") or pr.get("link") or ""
        if u and not u.startswith("http"):
            u = urljoin(base + "/", u)
        nombre = (pr.get("name") or "").strip()
        precio = str(pr.get("price") or "").strip()
        if not precio:
            precio = str(pr.get("price_amount") or "").strip()
        img = ""
        cover = pr.get("cover") or pr.get("default_image") or {}
        if isinstance(cover, dict):
            img = cover.get("large", {}).get("url") if isinstance(cover.get("large"), dict) else ""
            img = img or cover.get("url") or ""
            bs = cover.get("bySize") or {}
            if not img and isinstance(bs, dict):
                for v in bs.values():
                    if isinstance(v, dict) and v.get("url"):
                        img = v["url"]
                        break
        if not nombre or not precio or u in seen:
            continue
        seen.add(u)
        item = {"nombre": nombre, "precio": precio, "imagen": img or "", "url": u or base_url}
        ean = _normalizar_ean(pr.get("ean13") or pr.get("ean") or "") or _ean_from_url_only(u)
        if ean:
            item["ean"] = ean
        out.append(item)
    return out


def _ean_from_url_only(url):
    m = _EAN_SLUG_RE.search(_key_of(url or ""))
    return _normalizar_ean(m.group(1)) if m else ""


# ----------------------------------------------------------------- paginacion

def _page_url(cat_url, n, ajax=False):
    parts = urlparse(cat_url)
    q = parse_qs(parts.query)
    q["page"] = [str(n)]
    if ajax:
        q["from-xhr"] = ["1"]
        q["ajax"] = ["1"]
    return urlunparse(parts._replace(query=urlencode(q, doseq=True)))


def _declared_pages(html, cat_url):
    """Nº de paginas que anuncia la propia paginacion de PrestaShop."""
    soup = BeautifulSoup(html, "lxml")
    maxp = 1
    for a in soup.select("nav.pagination a[href], .pagination a[href], #pagination a[href], "
                         "ul.page-list a[href]"):
        href = urljoin(cat_url, a.get("href") or "")
        n = parse_qs(urlparse(href).query).get("page") or []
        try:
            maxp = max(maxp, int(n[0]))
        except (ValueError, IndexError):
            pass
    return maxp


def _solapan(a, b):
    sa, sb = {p["url"] for p in a}, {p["url"] for p in b}
    if not sa or not sb:
        return True
    return len(sa & sb) / float(len(sb)) > 0.5


# ----------------------------------------------- puntos de entrada del contrato

async def extract_products(page):
    html = await page.content()
    if '"products"' in html[:4000] and "<html" not in html[:200].lower():
        got = _parse_ajax(html, page.url)
        if got:
            return got
    txt = html
    m = re.search(r"<pre[^>]*>(.*?)</pre>", html, re.S)
    if m and '"products"' in m.group(1):
        got = _parse_ajax(BeautifulSoup(html, "lxml").get_text(), page.url)
        if got:
            return got
    return _parse(txt, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    declared = _declared_pages(html, cat_url)
    if declared <= 1:
        return [cat_url]
    urls = [cat_url]
    # comprobar que ?page=2 NO devuelve la pagina 1 (krybuy.com la ignoraba)
    ok = False
    try:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=25) as cli:
            p1 = _parse(html, cat_url)
            r2 = cli.get(_page_url(cat_url, 2))
            ok = bool(p1) and not _solapan(p1, _parse(r2.text, cat_url))
    except Exception:
        ok = False
    if not ok:
        return [cat_url]
    for n in range(2, min(declared, MAX_PAGES) + 1):
        urls.append(_page_url(cat_url, n))
    return urls


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as cli:
        r = cli.get(url)
        r.raise_for_status()
        prods = _parse(r.text, url)
        declared = _declared_pages(r.text, url)
        if not prods or declared <= 1:
            return prods
        seen = {p["url"] for p in prods}
        # 1) via normal ?page=N
        via_ajax = False
        for n in range(2, min(declared, MAX_PAGES) + 1):
            try:
                time.sleep(1.1)
                rp = cli.get(_page_url(url, n))
                rp.raise_for_status()
            except Exception:
                break
            got = _parse(rp.text, url)
            if n == 2 and _solapan(prods, got):
                via_ajax = True
                break
            nuevos = [p for p in got if p["url"] not in seen]
            if not nuevos:
                break
            seen.update(p["url"] for p in nuevos)
            prods.extend(nuevos)
        # 2) el servidor ignora ?page=N -> via ajax (JSON con products[])
        if via_ajax:
            for n in range(2, min(declared, MAX_PAGES) + 1):
                try:
                    time.sleep(1.1)
                    rp = cli.get(_page_url(url, n, ajax=True))
                    rp.raise_for_status()
                    got = _parse_ajax(rp.text, url)
                except Exception:
                    break
                nuevos = [p for p in got if p["url"] not in seen]
                if not nuevos:
                    break
                seen.update(p["url"] for p in nuevos)
                prods.extend(nuevos)
    return prods




# ── universpharmacie.fr: via XHR de PrestaShop ──────────────────────────────
_AJAX_HEADERS = dict(HEADERS, **{"X-Requested-With": "XMLHttpRequest",
                                 "Accept-Language": "fr-FR,fr;q=0.9"})
_MAX_AJAX_PAGES = 4


def _ajax_url(cat_url, n=1):
    parts = urlparse(cat_url)
    q = parse_qs(parts.query)
    q["from-xhr"] = ["1"]
    q["ajax"] = ["1"]
    if n > 1:
        q["page"] = [str(n)]
    else:
        q.pop("page", None)
    return urlunparse(parts._replace(query=urlencode(q, doseq=True)))


def _ajax_scrape(cat_url, max_pages=_MAX_AJAX_PAGES):
    """Listado completo por el XHR propio de PrestaShop. Dato fresco o nada."""
    out, seen = [], set()
    try:
        with httpx.Client(headers=_AJAX_HEADERS, follow_redirects=True, timeout=30) as cli:
            r = cli.get(_ajax_url(cat_url, 1))
            if r.status_code != 200:
                return []
            data = r.json()
            paginas = 1
            pag = data.get("pagination") or {}
            try:
                paginas = int(pag.get("pages_count") or 1)
            except (TypeError, ValueError):
                paginas = 1
            for p in _parse_ajax(data, cat_url):
                if p["url"] not in seen:
                    seen.add(p["url"])
                    out.append(p)
            for n in range(2, min(paginas, max_pages) + 1):
                time.sleep(1.1)
                rp = cli.get(_ajax_url(cat_url, n))
                if rp.status_code != 200:
                    break
                nuevos = [p for p in _parse_ajax(rp.json(), cat_url)
                          if p["url"] not in seen]
                if not nuevos:
                    break
                seen.update(p["url"] for p in nuevos)
                out.extend(nuevos)
    except Exception:
        return out
    return out


_scrape_html = scrape          # el del generico (HTML servido + ?page=N)
_extract_dom = extract_products


def scrape(url):
    """XHR primero (es donde estan los productos); HTML servido como respaldo
    para las categorias HUB, que no usan #js-product-list."""
    prods = _ajax_scrape(url)
    if prods:
        return prods
    try:
        return _scrape_html(url)
    except Exception:
        return []


async def extract_products(page):
    """DOM ya hidratado si el worker uso navegador; si viene vacio, XHR."""
    prods = await _extract_dom(page)
    if prods:
        return prods
    try:
        url = page.url or ""
    except Exception:
        return []
    if not url.startswith("http"):
        return []
    return _ajax_scrape(url, max_pages=1)


async def discover_listing_urls(page, cat_url):
    """Una sola URL: `scrape`/`extract_products` ya recorren la paginacion del
    XHR. Emitir ?page=N del HTML no sirve: la hoja llega vacia."""
    return [cat_url or page.url]


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else "https://www.universpharmacie.fr/690-paracetamol"
    print(json.dumps(scrape(u), ensure_ascii=False))

