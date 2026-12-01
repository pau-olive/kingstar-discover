# requirements: httpx, beautifulsoup4, lxml
# tier: 4
# domain: wonduu.com
# base: generico PrestaShop (_generico_prestashop.py) — el dominio sale de la URL
# tecnica: HTML estatico. Tarjeta article.product-miniature / div.thumbnail-container
#          acotada al contenedor del listado (#js-product-list) para no colar
#          carruseles de cross-sell. Precio span.price excluyendo el tachado
#          (span.regular-price / .old-price / .product-discount). Nombre completo
#          del JSON-LD ItemList o del title del enlace (el h3 viene truncado).
#          EAN del final del slug SOLO si pasa el digito de control GTIN.
#          Paginacion ?page=N con deteccion de "el servidor la ignora": si la
#          pagina 2 solapa con la 1 se usa la via ajax ?from-xhr=1&ajax=1.
#          Nunca emite "asin" (el id_product de PrestaShop provoca matches falsos).
import base64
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


# ----------------------------------------------- puntos de entrada del contrato

async def extract_products(page):
    html = await page.content()
    if '"products"' in html[:4000] and "<html" not in html[:200].lower():
        got = _parse_ajax(html, page.url)
        if got:
            return got
    m = re.search(r"<pre[^>]*>(.*?)</pre>", html, re.S)
    if m and '"products"' in m.group(1):
        got = _parse_ajax(BeautifulSoup(html, "lxml").get_text(), page.url)
        if got:
            return got
    got = _parse(html, page.url)
    if got:
        return got
    # Vacio: ¿muro de Cloudflare, o categoria sin productos?
    try:
        titulo = await page.title()
    except Exception:
        titulo = ""
    url = getattr(page, "url", "") or ""
    if not url.startswith("http") or not _es_reto(html, titulo):
        return []
    fresco = await _fresco_html_async(url)
    return _parse(fresco, url) if fresco else []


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
    if not ok and not _es_reto(html):
        return [cat_url]
    for n in range(2, min(declared, MAX_PAGES) + 1):
        urls.append(_page_url(cat_url, n))
    return urls


def _scrape_httpx(url):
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




# ─────────────────────────────────────────────────────────────────────────────
# Chrome real CON pantalla (Xvfb): la unica via que pasa el anti-bot de esta web
# ─────────────────────────────────────────────────────────────────────────────
# Medido el 2026-10-04 desde este servidor, misma IP, SIN proxy:
#
#     httpx + cabeceras minimas ................................ 403 (Cloudflare "Just a moment...")
#     httpx + cabeceras completas de navegador
#       (Sec-Fetch-*, sec-ch-ua, sec-ch-ua-platform, Priority) . 403 (Cloudflare "Just a moment...")  (mismo muro)
#     Chromium bundled headless ................................ 403 (Cloudflare "Just a moment...")
#     Chrome real CON pantalla (Xvfb) .......................... 200  <- via buena
#
# El discriminante no es la IP, es el binario: Chrome de verdad con display
# resuelve el reto solo en 1-3 s y luego la cookie vale para el resto de URLs.
# Por eso la sesion de Chrome se reutiliza entre llamadas (`_FRESCO`).
#
# `extract_products(page)` sigue intentando primero la pagina que le da el
# worker; solo si viene vacia Y con marcas de reto se rehace la peticion con
# Chrome real. Asi nunca se inventa nada: dato fresco o lista vacia.
import asyncio as _aio
import os as _os
import subprocess as _sp
import threading as _th
import time as _tm

_XVFB_DISPLAY = ":98"
_XVFB_PROC = None

_CHALLENGE_MARKS = (
    "just a moment", "checking your browser", "attention required",
    "access to this page has been denied", "perimeterx", "px-captcha",
    "challenge-platform", "__cf_chl", "cf-browser-verification",
    "enable javascript and cookies to continue", "press & hold",
    "are you a human", "verificando", "request unsuccessful",
)

_CHROME_CANDIDATES = [
    "/usr/bin/google-chrome-stable", "/usr/bin/google-chrome",
    "/opt/google/chrome/chrome",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]

_LAUNCH_ARGS = [
    "--no-sandbox", "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
    "--no-first-run", "--no-default-browser-check",
    "--window-size=1920,1080", "--lang=es-ES",
]

_FRESCO = {"pw": None, "browser": None, "ctx": None, "page": None}


def _ensure_display():
    """En Linux sin DISPLAY arranca un Xvfb. Chrome DEBE tener pantalla."""
    global _XVFB_PROC
    import sys as _sys
    if _sys.platform.startswith("win") or _sys.platform == "darwin":
        return True
    if _XVFB_PROC is not None and _XVFB_PROC.poll() is None:
        _os.environ["DISPLAY"] = _XVFB_DISPLAY
        return True
    if _os.path.exists("/tmp/.X%s-lock" % _XVFB_DISPLAY.lstrip(":")):
        _os.environ["DISPLAY"] = _XVFB_DISPLAY
        return True
    try:
        _XVFB_PROC = _sp.Popen(
            ["Xvfb", _XVFB_DISPLAY, "-screen", "0", "1920x1080x24", "-nolisten", "tcp"],
            stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)
        _tm.sleep(2)
        _os.environ["DISPLAY"] = _XVFB_DISPLAY
        return _XVFB_PROC.poll() is None
    except Exception:
        return bool(_os.environ.get("DISPLAY") or _os.environ.get("WAYLAND_DISPLAY"))


def _es_reto(html, titulo=""):
    blob = ((titulo or "") + " " + (html or "")[:8000]).lower()
    return any(m in blob for m in _CHALLENGE_MARKS)


async def _fresco_page():
    """Chrome real con pantalla; sesion persistente (el reto se pasa una vez)."""
    if _FRESCO["page"] is not None:
        try:
            await _FRESCO["page"].evaluate("1")
            return _FRESCO["page"]
        except Exception:
            await _fresco_close()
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
            if not _os.path.exists(exe):
                continue
            try:
                browser = await pw.chromium.launch(executable_path=exe, headless=False,
                                                   args=_LAUNCH_ARGS)
                break
            except Exception:
                continue
    if browser is None:
        # Sin Chrome real no se pasa el reto. Mejor nada que dato inventado.
        try:
            await pw.stop()
        except Exception:
            pass
        return None
    ctx = await browser.new_context(locale="es-ES", viewport={"width": 1920, "height": 1080})
    page = await ctx.new_page()
    _FRESCO.update({"pw": pw, "browser": browser, "ctx": ctx, "page": page})
    return page


async def _fresco_close():
    for key, closer in (("browser", "close"), ("pw", "stop")):
        obj = _FRESCO.get(key)
        if obj is not None:
            try:
                await getattr(obj, closer)()
            except Exception:
                pass
    _FRESCO.update({"pw": None, "browser": None, "ctx": None, "page": None})


async def _fresco_html_async(url, espera=60):
    """HTML de `url` con Chrome real, esperando a que caiga el reto.

    En la PRIMERA visita de una sesion nueva el muro puede pintar su captcha
    (medido: PerimeterX saca el "press & hold" la primera vez y pasa sola en la
    recarga, una vez que su JS ha sembrado las cookies _px*). Por eso, mientras
    siga habiendo reto, se recarga cada 8 s hasta 3 veces. Con las cookies ya
    puestas las URLs siguientes cargan en ~1 s.
    """
    page = await _fresco_page()
    if page is None:
        return ""
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    except Exception:
        pass
    limite = _tm.time() + espera
    libre = 0
    recargas = 0
    proxima_recarga = _tm.time() + 8
    html = ""
    while _tm.time() < limite:
        try:
            html = await page.content()
            titulo = await page.title()
        except Exception:
            html, titulo = "", ""
        for sel in ("#js-product-list article", "span.price"):
            try:
                if await page.query_selector(sel):
                    return html
            except Exception:
                pass
        if _es_reto(html, titulo):
            libre = 0
            if _tm.time() >= proxima_recarga and recargas < 3:
                recargas += 1
                proxima_recarga = _tm.time() + 8
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=60000)
                except Exception:
                    pass
        else:
            # Cargada y sin reto: 3 s de gracia al render. Si no salen tarjetas,
            # esta categoria simplemente no tiene productos.
            libre += 1
            if libre >= 3:
                return html
        await page.wait_for_timeout(1000)
    return html


def _fresco_html(url, espera=60, cerrar=True):
    """Version sincrona (prueba / standalone). Se cierra el navegador al salir."""
    async def _run():
        try:
            return await _fresco_html_async(url, espera)
        finally:
            if cerrar:
                await _fresco_close()

    try:
        _aio.get_running_loop()
    except RuntimeError:
        return _aio.run(_run())
    # Ya hay un loop corriendo: se usa un hilo con su propio loop.
    caja = {}

    def _hilo():
        try:
            caja["r"] = _aio.run(_run())
        except Exception as exc:
            caja["e"] = exc

    t = _th.Thread(target=_hilo, daemon=True)
    t.start()
    t.join(timeout=espera + 90)
    if "e" in caja:
        raise caja["e"]
    return caja.get("r", "")


def scrape(url):
    """Prueba / standalone: httpx primero; si sale el muro de Cloudflare (403
    \"Just a moment...\"), se reintenta con Chrome real + pantalla.

    Por el camino de Chrome se devuelve SOLO la primera pagina: cada pagina
    cuesta una carga de navegador completa, y la paginacion ya la resuelve
    `discover_listing_urls` para el worker.
    """
    try:
        prods = _scrape_httpx(url)
        if prods:
            return prods
    except Exception:
        pass
    html = _fresco_html(url)
    return _parse(html, url) if html else []


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else 'https://www.wonduu.com/45-artes-graficas'
    if not u:
        raise SystemExit("uso: _generico_prestashop.py <url_categoria>")
    print(json.dumps(scrape(u), ensure_ascii=False))

