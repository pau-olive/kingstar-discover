# requirements: playwright, beautifulsoup4, lxml
# tier: 4
# domain: elettroaffare.it
"""Scraper de elettroaffare.it (PrestaShop 1.7, tema ZOneTheme).

Medido el 02/10/2026 desde este servidor, misma IP, sin proxy:

    peticion plana con cabeceras de navegador COMPLETAS ... 403
                                            (1.242 b, Imperva/Incapsula)
    Chrome real CON pantalla (Xvfb) ....................... 200, categoria entera

O sea: el discriminante es el binario, no la IP. Por eso tier4: Chrome real
(channel="chrome") con `headless=False` y un DISPLAY de verdad. **Nunca headless.**
Si no hay Chrome con pantalla -> lista VACIA, jamas un precio cacheado.

El PARSER es el generico ya probado
`scripts/tier1/_generico_prestashop.py`
copiado tal cual (solo cambia la OBTENCION del HTML). Lo que aporta aqui:
  * Scope `#js-product-list`: la pagina tiene ADEMAS carruseles
    `article.product-miniature.slick-slide` de cross-sell fuera del listado
    (en /193-televisori hay 13 miniaturas pero solo 4 son de la categoria);
    sin acotar se colarian productos de otras categorias.
  * Precio de venta `span.price.product-price`, descartando
    `span.regular-price` (tachado) y `span.discount-percentage`.
  * Nombre completo: `p.product-name[title]` + JSON-LD `ItemList`
    (el texto del listado puede venir truncado del servidor).
  * EAN del final del slug (`...-8002829815546.html`), solo con digito de
    control GTIN valido; los ids `data-id-product` NUNCA se emiten, ni `asin`.
  * Vende nuevo Y ricondizionato: cuando el nombre lo dice, la palabra
    "RICONDIZIONATO/RIGENERATO" se queda DENTRO del nombre para que un
    reacondicionado no empareje con un articulo nuevo.
  * Paginacion `?page=N` verificada contra solapamiento; si el servidor la
    ignora se usa la via `?from-xhr=1&ajax=1`.

VERIFICACION DE PRECIO: ver el bloque VERIF al final del fichero.
"""
import asyncio
import base64
import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import urljoin, urlparse, parse_qs, urlencode, urlunparse

from bs4 import BeautifulSoup

BASE_URL = "https://www.elettroaffare.it"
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


def _name(card, ld_name):
    """Nombre completo. El h3 del listado suele venir truncado con "..." desde el
    servidor; el completo esta en el JSON-LD ItemList o en el title del enlace.
    Pero si el h3 YA esta completo se respeta: el alt de la imagen puede estar
    truncado aunque el h3 no lo este (pixelatoy.com)."""
    h3 = _txt(card.select_one("h3.product-title") or card.select_one(".product-title")
              or card.select_one("h2.product-title") or card.select_one("h3")
              or card.select_one("h2") or card.select_one(".product-name"))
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
            return mejor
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
        nombre = _name(card, info.get("nombre", ""))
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


# ------------------------------------- Chrome real CON pantalla (obligatorio)

_CHALLENGE_MARKS = (
    "403 forbidden", "request unsuccessful", "incident id", "just a moment",
    "un momento", "attention required", "verifica che sei un essere umano",
    "checking your browser", "_incapsula_", "radware",
)

_XVFB_DISPLAY = ":94"
_XVFB_PROC = None

_CHROME_CANDIDATES = [
    "/usr/bin/google-chrome-stable", "/usr/bin/google-chrome",
    "/opt/google/chrome/chrome",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]

_LAUNCH_ARGS = [
    "--no-sandbox", "--disable-dev-shm-usage", "--lang=it-IT",
    "--disable-blink-features=AutomationControlled",
    "--no-first-run", "--no-default-browser-check",
    "--window-size=1366,900",
]

_SESION = {"pw": None, "browser": None, "ctx": None, "page": None}


def _ensure_display():
    """Chrome DEBE tener pantalla. En Linux sin DISPLAY arranca un Xvfb."""
    global _XVFB_PROC
    if sys.platform.startswith("win") or sys.platform == "darwin":
        return True
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        return True
    if _XVFB_PROC is not None and _XVFB_PROC.poll() is None:
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return True
    if os.path.exists("/tmp/.X11-unix/X%s" % _XVFB_DISPLAY.lstrip(":")):
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return True
    try:
        _XVFB_PROC = subprocess.Popen(
            ["Xvfb", _XVFB_DISPLAY, "-screen", "0", "1366x900x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(40):
            if os.path.exists("/tmp/.X11-unix/X%s" % _XVFB_DISPLAY.lstrip(":")):
                break
            time.sleep(0.25)
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return _XVFB_PROC.poll() is None
    except Exception:
        return False


async def _abrir():
    if _SESION["page"] is not None:
        try:
            await _SESION["page"].evaluate("1")
            return _SESION["page"]
        except Exception:
            await _cerrar()
    if not _ensure_display():
        return None
    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    browser = None
    try:
        browser = await pw.chromium.launch(channel="chrome", headless=False,
                                           args=_LAUNCH_ARGS)
    except Exception:
        for exe in _CHROME_CANDIDATES:
            if not os.path.exists(exe):
                continue
            try:
                browser = await pw.chromium.launch(executable_path=exe,
                                                   headless=False, args=_LAUNCH_ARGS)
                break
            except Exception:
                continue
    if browser is None:
        try:
            await pw.stop()
        except Exception:
            pass
        return None     # sin Chrome real no hay dato: el llamante devuelve []
    ctx = await browser.new_context(locale="it-IT", timezone_id="Europe/Rome",
                                    viewport={"width": 1366, "height": 900})
    page = await ctx.new_page()
    _SESION.update({"pw": pw, "browser": browser, "ctx": ctx, "page": page})
    return page


async def _cerrar():
    global _XVFB_PROC
    for key, closer in (("browser", "close"), ("pw", "stop")):
        obj = _SESION.get(key)
        if obj is not None:
            try:
                await getattr(obj, closer)()
            except Exception:
                pass
    _SESION.update({"pw": None, "browser": None, "ctx": None, "page": None})
    if _XVFB_PROC is not None and _XVFB_PROC.poll() is None:
        try:
            _XVFB_PROC.terminate()
            _XVFB_PROC.wait(timeout=5)
        except Exception:
            pass
    _XVFB_PROC = None


async def _bloqueado(page):
    try:
        titulo = (await page.title() or "").lower()
    except Exception:
        titulo = ""
    if any(m in titulo for m in _CHALLENGE_MARKS):
        return True
    try:
        cab = (await page.content())[:6000].lower()
    except Exception:
        return False
    return any(m in cab for m in _CHALLENGE_MARKS)


async def _html_fresco(url, page=None):
    """HTML de `url` con Chrome real. "" si no se consigue dato fresco."""
    propia = page is None
    if propia:
        page = await _abrir()
    if page is None:
        return ""
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    except Exception:
        pass
    limite = time.time() + 35
    libre = 0
    while time.time() < limite:
        try:
            if await page.query_selector("#js-product-list article.product-miniature, "
                                         "#js-product-list div.product-miniature"):
                return await page.content()
        except Exception:
            pass
        if await _bloqueado(page):
            libre = 0
        else:
            libre += 1
            if libre >= 3:          # cargada y sin bloqueo: no hay productos
                try:
                    return await page.content()
                except Exception:
                    return ""
        await page.wait_for_timeout(1000)
    return ""


# ----------------------------------------------- puntos de entrada del contrato

async def extract_products(page):
    """`page` del worker (en produccion Chrome real visible). NUNCA la cierra."""
    try:
        html = await page.content()
    except Exception:
        html = ""
    if html and not await _bloqueado(page):
        got = _parse(html, page.url)
        if got:
            return got
        return []
    # venia bloqueado: reintento con sesion propia de Chrome real con pantalla
    try:
        url = page.url or ""
    except Exception:
        url = ""
    if not url.startswith("http"):
        return []
    html = await _html_fresco(url)
    return _parse(html, url) if html else []


async def discover_listing_urls(page, cat_url):
    """?page=N comprobando que la pagina 2 NO solapa con la 1."""
    try:
        html = await page.content()
    except Exception:
        html = ""
    if "js-product-list" not in html:
        html = await _html_fresco(cat_url, page=page)
    if not html:
        return [cat_url]
    declared = _declared_pages(html, cat_url)
    if declared <= 1:
        return [cat_url]
    p1 = _parse(html, cat_url)
    try:
        await page.wait_for_timeout(2500)
        h2 = await _html_fresco(_page_url(cat_url, 2), page=page)
    except Exception:
        h2 = ""
    if not h2 or not p1 or _solapan(p1, _parse(h2, cat_url)):
        return [cat_url]
    return [cat_url] + [_page_url(cat_url, n)
                        for n in range(2, min(declared, MAX_PAGES) + 1)]


async def scrape(url):
    """Camino de prueba / standalone: sesion propia que se cierra al salir
    (cada llamada abre su propio event loop y Playwright no sobrevive al cierre).
    """
    try:
        html = await _html_fresco(url)
        if not html:
            return []          # sin dato fresco: lista vacia, nunca cacheado
        out = _parse(html, url)
        if not out:
            return []
        declared = _declared_pages(html, url)
        if declared <= 1:
            return out
        seen = {p["url"] for p in out}
        page = _SESION["page"]
        for n in range(2, min(declared, MAX_PAGES) + 1):
            if page is None:
                break
            await page.wait_for_timeout(2500)
            hn = await _html_fresco(_page_url(url, n), page=page)
            if not hn:
                break
            pn = _parse(hn, url)
            if not pn or _solapan(out, pn):
                break          # el servidor ignora ?page=N: paginacion muerta
            nuevos = [p for p in pn if p["url"] not in seen]
            if not nuevos:
                break
            seen.update(p["url"] for p in nuevos)
            out.extend(nuevos)
        return out
    finally:
        await _cerrar()


async def _main():
    urls = sys.argv[1:] or [BASE_URL + "/13-cellulari-e-smartphone"]
    todos = []
    for u in urls:
        todos.extend(await scrape(u))
    print(json.dumps(todos, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(_main())

# ---------------------------------------------------------------------- VERIF
# VERIFICACION DE PRECIO (02/10/2026, Chrome real con pantalla)
#   Producto REBAJADO de /187-giocattoli:
#   https://www.elettroaffare.it/giocattoli/5336-TAPPETO-MUSICALE-FAO-SCHWARZ-DANCE-PARTY-MIXER-DA-BALLO-INGRESSO-AUX--4894088064490.html
#   listado 28,49 € ficha 28,49 € "(Tasse incl.)"   (tachado 29,99 €)
#   El parser coge span.price.product-price (28,49) y descarta
#   span.regular-price (29,99) y span.discount-percentage (-5%). Los 49,00 € /
#   99,00 € / 75,00 € que tambien salen en la ficha son del carrusel de
#   cross-sell, fuera de #js-product-list.
#   Precios CON IVA ("Tasse incl."): precio_sin_iva = NO.
#
# PAGINACION (comprobada, no solapa)
#   /13-cellulari-e-smartphone  pag.1 -> 24 items (declara 4 paginas)
#        pag.1 empieza en PANASONIC KX-TG1611JTH ... 19,99 €
#   /120-toner                  pag.1 -> 24 items (declara 2 paginas)
#   _solapan() aborta la paginacion si el servidor devuelve la pagina 1 otra vez.
#
# CATEGORIAS DE PRUEBA
#   https://www.elettroaffare.it/13-cellulari-e-smartphone
#   https://www.elettroaffare.it/120-toner

