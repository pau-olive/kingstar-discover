# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: haarshoppro.nl
"""Scraper GENÉRICO para tiendas Magento (no es un script por web).

Todo lo que depende de la tienda se deduce de la propia URL que recibe
(`base_url` / `page.url`): el dominio, el idioma y la moneda. No hay ninguna
constante con un dominio concreto, así que el mismo fichero sirve para las 96
candidatas Magento de KSD.

Orden de extracción (de más fiable a menos):

1. **JSON-LD `ItemList`** del listado (Magento 2 + Hyvä y muchos temas lo
   emiten): trae `name`, `url`, `image`, `sku`, `gtin*` y `offers`. Es la mejor
   fuente porque el nombre viene completo y el EAN es real.
   Precio: `offers.priceSpecification.price` con `priceType` de venta si
   existe; si no, `offers.price`.
2. **Tarjetas del grid** (`li.product-item`, `.product-item-info`, …) acotadas
   al contenedor del listado (`.products-grid`, `#product-list`, `ol.products`…)
   para no colar carruseles de cross-sell / "vistos recientemente".
   Precio: `[data-price-type="finalPrice"] .price` primero; se descartan
   explícitamente `.old-price`, `.regular-price`, `del`, `s` (el tachado).
3. Se fusionan ambas: JSON-LD manda en nombre/EAN, el DOM rellena el precio o
   la imagen que falten (match por URL de producto).

Reglas duras:
- **EAN**: solo se emite si pasa el dígito de control GTIN-8/12/13/14, no es
  todo ceros y no lleva prefijo de circulación restringida (02, 04, 20-29, que
  son códigos internos de tienda). UPC-12 se normaliza a GTIN-13.
  (Mismo criterio que backend/app/ean_utils.py)
- **Nunca se emite `asin`**: el `data-product-id` de Magento no es un ASIN y
  provocaría matches falsos contra Amazon.
- **Imagen**: se respeta el lazyload (`data-src`, `data-original`, `srcset`) y
  se descarta la imagen secundaria de hover (clases `*hover*`, `*secondary*`,
  `*back*`) y los placeholders.
- **Paginación**: Magento pagina por querystring `?p=N`. `discover_listing_urls`
  la saca de `.pages a[href]` y, si no hay, del contador de la toolbar.

Contrato KSD: `extract_products(page)`, `discover_listing_urls(page, cat_url)`,
`scrape(url)` y bloque `__main__`.
"""
from __future__ import annotations

import html as _html
import json
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup

# ── HTTP ──────────────────────────────────────────────────────────────────

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# idioma por TLD (algunas Magento sirven contenido/moneda según Accept-Language)
_TLD_LANG = {
    "de": "de-DE,de;q=0.9", "at": "de-AT,de;q=0.9", "ch": "de-CH,de;q=0.9",
    "es": "es-ES,es;q=0.9", "pt": "pt-PT,pt;q=0.9", "fr": "fr-FR,fr;q=0.9",
    "it": "it-IT,it;q=0.9", "nl": "nl-NL,nl;q=0.9", "be": "nl-BE,nl;q=0.9",
    "se": "sv-SE,sv;q=0.9", "dk": "da-DK,da;q=0.9", "fi": "fi-FI,fi;q=0.9",
    "no": "nb-NO,nb;q=0.9", "pl": "pl-PL,pl;q=0.9", "co.uk": "en-GB,en;q=0.9",
    "uk": "en-GB,en;q=0.9", "ie": "en-IE,en;q=0.9",
}
_TLD_CURRENCY = {
    "se": "SEK", "dk": "DKK", "no": "NOK", "pl": "PLN", "ch": "CHF",
    "uk": "GBP", "co.uk": "GBP", "cz": "CZK", "hu": "HUF",
}
_CURRENCY_SYMBOL = {"EUR": "€", "GBP": "£", "USD": "$", "SEK": "kr", "DKK": "kr",
                    "NOK": "kr", "PLN": "zł", "CHF": "CHF", "CZK": "Kč", "HUF": "Ft"}


def headers_for(url: str) -> dict:
    tld = urlparse(url).netloc.rsplit(".", 1)[-1].lower()
    return {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": _TLD_LANG.get(tld, "en-US,en;q=0.9"),
        "Accept-Encoding": "gzip, deflate, br",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Cache-Control": "no-cache",
    }


def _default_currency(url: str) -> str:
    netloc = urlparse(url).netloc.lower()
    for suffix, cur in _TLD_CURRENCY.items():
        if netloc.endswith("." + suffix):
            return cur
    return "EUR"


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
    """GTIN utilizable, o "" si el código no sirve (no se emite basura)."""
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


# ── utilidades de precio ──────────────────────────────────────────────────

_MONEY_RE = re.compile(r"\d[\d\s.,  ]*\d|\d")


def _fmt_price(value, currency="EUR") -> str:
    try:
        num = float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return str(value or "").strip()
    sym = _CURRENCY_SYMBOL.get((currency or "EUR").upper(), currency or "")
    txt = f"{num:.2f}".replace(".", ",")
    return f"{txt} {sym}".strip()


def _has_money(text: str) -> bool:
    return bool(_MONEY_RE.search(text or ""))


def _clean_price_text(text: str) -> str:
    txt = re.sub(r"\s+", " ", (text or "").replace(" ", " ")).strip()
    # quita etiquetas tipo "Precio especial", "Sonderpreis", "ab", "a partir de"
    txt = re.sub(r"^(?:[A-Za-zÀ-ÿ'’\.]+\s){0,3}(?=[\d€£$])", "", txt).strip()
    txt = re.sub(r"(\d)\s*([.,])\s+(\d)", r"\1\2\3", txt)   # "24, 99" -> "24,99"
    return txt


# ── JSON-LD ───────────────────────────────────────────────────────────────

def _iter_jsonld(soup):
    for sc in soup.select('script[type="application/ld+json"]'):
        raw = sc.string or sc.get_text() or ""
        raw = raw.strip()
        if not raw:
            continue
        try:
            yield json.loads(raw)
        except Exception:
            # algunos temas concatenan varios objetos o dejan comas finales
            try:
                yield json.loads(re.sub(r",\s*([}\]])", r"\1", raw))
            except Exception:
                continue


def _types(obj) -> list:
    t = obj.get("@type", "") if isinstance(obj, dict) else ""
    return [str(x) for x in (t if isinstance(t, list) else [t])]


def _iter_itemlists(data):
    if isinstance(data, dict):
        if "ItemList" in _types(data) and data.get("itemListElement"):
            yield data
        for v in data.values():
            yield from _iter_itemlists(v)
    elif isinstance(data, list):
        for v in data:
            yield from _iter_itemlists(v)


def _iter_products(data):
    """Productos sueltos en el JSON-LD (temas que emiten N bloques Product)."""
    if isinstance(data, dict):
        if "Product" in _types(data) and data.get("name"):
            yield data
        for v in data.values():
            yield from _iter_products(v)
    elif isinstance(data, list):
        for v in data:
            yield from _iter_products(v)


def _first_image(image) -> str:
    if isinstance(image, list):
        image = image[0] if image else ""
    if isinstance(image, dict):
        image = image.get("url") or image.get("contentUrl") or ""
    return str(image or "")


def _offer_price(offers, fallback_currency="EUR"):
    """(precio_final_txt, precio_tachado_txt). Prefiere el precio de venta."""
    if isinstance(offers, list):
        offers = next((o for o in offers if isinstance(o, dict)), {})
    if not isinstance(offers, dict):
        return "", ""
    if "offers" in offers and not offers.get("price") and not offers.get("priceSpecification"):
        return _offer_price(offers.get("offers"), fallback_currency)
    cur = offers.get("priceCurrency") or fallback_currency
    regular = offers.get("price", "")
    special = ""
    spec = offers.get("priceSpecification") or {}
    specs = spec if isinstance(spec, list) else [spec]
    # 1ª pasada: priceType de venta explícito
    for sp in specs:
        if not isinstance(sp, dict):
            continue
        ptype = str(sp.get("priceType", ""))
        if "SalePrice" in ptype and sp.get("price") not in (None, ""):
            special = sp.get("price")
            cur = sp.get("priceCurrency") or cur
            break
    # 2ª pasada: sin priceType (Hyvä emite el final price así)
    if special in ("", None):
        for sp in specs:
            if not isinstance(sp, dict):
                continue
            ptype = str(sp.get("priceType", ""))
            if not ptype and sp.get("price") not in (None, ""):
                special = sp.get("price")
                cur = sp.get("priceCurrency") or cur
                break
    # precio tachado explícito (StrikethroughPrice / ListPrice / MSRP).
    # OJO: va a su propia variable. Antes se escribia sobre `regular`, que es el
    # `offers.price` y en Schema.org es el precio de VENTA; si la tienda no emitia
    # un SalePrice explicito, se devolvia el tachado como precio. Medido en
    # box.co.uk: publicaba 2.299,99 £ cobrando 1.829,99 £ en los 25 productos.
    tachado = ""
    for sp in specs:
        if not isinstance(sp, dict):
            continue
        ptype = str(sp.get("priceType", ""))
        if any(k in ptype for k in ("Strikethrough", "ListPrice", "MSRP", "RegularPrice")) \
                and sp.get("price") not in (None, ""):
            tachado = sp.get("price")
            break
    if special in ("", None) and tachado not in ("", None) and regular not in ("", None):
        # hay tachado y no hay SalePrice: el de venta es el `offers.price`
        special, regular = regular, tachado
    elif tachado not in ("", None):
        regular = tachado
    # el "tachado" solo es tal si es MAYOR que el de venta
    try:
        if special not in ("", None) and regular not in ("", None):
            if float(str(special).replace(",", ".")) > float(str(regular).replace(",", ".")):
                special, regular = regular, special
    except (TypeError, ValueError):
        pass
    if special not in ("", None):
        old = _fmt_price(regular, cur) if regular not in ("", None) else ""
        return _fmt_price(special, cur), old
    return _fmt_price(regular, cur), ""


def _brand_name(brand) -> str:
    if isinstance(brand, dict):
        return str(brand.get("name") or "")
    if isinstance(brand, list):
        return _brand_name(brand[0]) if brand else ""
    return str(brand or "")


def _ean_from_jsonld(item: dict) -> str:
    for key in ("gtin13", "gtin", "gtin14", "gtin12", "gtin8", "ean", "ean13"):
        val = item.get(key)
        if isinstance(val, list):
            val = val[0] if val else ""
        ean = normalizar_ean(val)
        if ean:
            return ean
    ident = item.get("identifier")
    if isinstance(ident, dict) and str(ident.get("propertyID", "")).lower() in ("gtin", "gtin13", "ean"):
        ean = normalizar_ean(ident.get("value"))
        if ean:
            return ean
    # muchas Magento usan el EAN como SKU; solo si es un GTIN-13/14 válido
    sku = _solo_digitos(item.get("sku"))
    if len(sku) in (13, 14):
        return normalizar_ean(sku)
    return ""


def _product_from_jsonld(item: dict, base_url: str, currency: str):
    name = re.sub(r"\s+", " ", str(item.get("name", ""))).strip()
    url = item.get("url") or item.get("@id") or ""
    if isinstance(url, dict):
        url = url.get("url") or url.get("@id") or ""
    price, old = _offer_price(item.get("offers") or {}, currency)
    prod = {
        "nombre": name,
        "precio": price,
        "imagen": urljoin(base_url, _first_image(item.get("image") or "")),
        "url": urljoin(base_url, str(url)) if url else "",
        "ean": _ean_from_jsonld(item),
        "sku": str(item.get("sku") or item.get("mpn") or ""),
        "marca": _brand_name(item.get("brand")),
    }
    if old and old != price:
        prod["precio_anterior"] = old
    return prod


def _parse_jsonld(soup, base_url, currency):
    out, seen = [], set()
    for data in _iter_jsonld(soup):
        for il in _iter_itemlists(data):
            for entry in il.get("itemListElement") or []:
                item = entry.get("item", entry) if isinstance(entry, dict) else {}
                if not isinstance(item, dict) or "Product" not in _types(item):
                    continue
                prod = _product_from_jsonld(item, base_url, currency)
                key = prod["url"] or prod["nombre"]
                if not prod["nombre"] or key in seen:
                    continue
                seen.add(key)
                out.append(prod)
    if len(out) < 2:  # algunos temas no usan ItemList: Product sueltos
        sueltos = []
        for data in _iter_jsonld(soup):
            for item in _iter_products(data):
                prod = _product_from_jsonld(item, base_url, currency)
                key = prod["url"] or prod["nombre"]
                if not prod["nombre"] or key in seen:
                    continue
                seen.add(key)
                sueltos.append(prod)
        if len(sueltos) > len(out):
            out = sueltos
    return out


# ── DOM: tarjetas del grid ────────────────────────────────────────────────

GRID_SCOPES = (
    ".products-grid", ".products.wrapper", "ol.products", "ul.products",
    "#product-list", ".product-items", '[data-role="products-grid"]',
    ".category-products", ".search.results", ".product-list", ".products-list",
    ".product-grid", ".catalog-category-view .products", "#amasty-shopby-product-list",
    ".plp-grid", ".product_list", ".listing-grid", ".listing", ".product-tiles",
    ".products", "#products", ".category-list", ".cmp-product-list",
)
CARD_SELECTORS = (
    "li.product-item", "li.item.product", ".product-item-info", "div.product-item",
    "li.product", "article.product-item", ".item.product-item", ".product-card",
    "[data-product-sku]", ".product-tile", "article[data-product-id]",
    "li[data-product-id]", "section.product-card", ".card-item", ".product-box",
    ".product-wrapper", ".item-product",
)
NOISE_SCOPES = (
    ".block-related", ".block.upsell", ".block.crosssell", ".upsell", ".crosssell",
    ".block-viewed-products-grid", ".block-viewed-products", ".block-compare",
    ".block-wishlist", ".widget-product-carousel", ".product-slider", ".swiper",
    ".owl-carousel", ".slick-slider", ".block-products-list", "footer", "header",
    ".sidebar", ".page-footer", ".breadcrumbs", ".minicart-wrapper",
    ".block-search", ".block-recently", ".recently-viewed",
)
OLD_PRICE_CLASSES = ("old-price", "old_price", "regular-price", "price-was", "was-price",
                     "price-old", "msrp", "price-msrp", "list-price", "price-strike",
                     "strike", "crossed", "rrp", "price-rrp", "uvp", "pvpr",
                     "price-container-old", "price-before", "line-through",
                     "standard_price", "price-standard", "before-price",
                     "price-compare", "compare-at", "discount", "saving",
                     "gespart", "sparen", "ahorro", "risparmio", "economie",
                     "list-price-wrapper",
                     # tachado en otros idiomas / temas no-Magento
                     "ancien_prix", "ancien-prix", "prix_barre", "prix-barre",
                     "prezzo_vecchio", "vecchio-prezzo", "precio_antiguo",
                     "precio-anterior", "prix-precedent", "oude-prijs",
                     "alte-preis", "alt-preis", "streichpreis", "durchgestrichen",
                     "statt-preis", "gammalt-pris", "tachado", "barrado")
PRICE_SELECTORS = (
    '[data-price-type="finalPrice"] .price',
    '[data-price-type="finalPrice"] .price-wrapper',
    '.special-price .price',
    '.price-final_price .price',
    '[class*="current_prix"]',
    '[class*="prix_actuel"]',
    '[class*="current-price"]',
    '.product-detail-price',
    '.product-price-info .product-detail-price',
    '.price-box .price-wrapper .price',
    '.price-including-tax .price',
    'span.price-container span.price',
    '[itemprop="price"]',
    '.product-price .price',
    '.price-box .price',
    '.price',
    '.product-price',
    '.p-i-price strong',
    'strong.price',
    '[class*="product-price"]',
    '[class*="price-value"]',
)
IMG_BAD = ("placeholder", "data:image", "blank.", "loader", "spacer", "dummy",
           "no_selection", "noimage", "no-image", "default_", "/default.", "lazy.gif",
           "transparent.")
IMG_HOVER_HINT = ("hover", "secondary", "second", "back", "alt-image", "image-2",
                  "image2", "img-2", "img2", "swap", "rollover", "position-absolute")


def _in_noise(el) -> bool:
    for parent in el.parents:
        cls = " ".join(parent.get("class") or []) if hasattr(parent, "get") else ""
        pid = parent.get("id", "") if hasattr(parent, "get") else ""
        blob = f"{cls} {pid}".lower()
        for hint in ("block-related", "upsell", "crosssell", "viewed-products",
                     "recently", "carousel", "swiper", "owl-", "slick",
                     "page-footer", "block-search", "minicart"):
            if hint in blob:
                return True
        if getattr(parent, "name", "") in ("footer", "header"):
            return True
    return False


def _is_old_price(el) -> bool:
    node = el
    depth = 0
    while node is not None and depth < 6:
        name = getattr(node, "name", "")
        if name in ("del", "s", "strike"):
            return True
        tokens = [t.lower() for t in (node.get("class") or [])] if hasattr(node, "get") else []
        for tok in tokens:
            if tok.startswith(("with-", "has-", "no-")):
                continue          # modificadores tipo "with-list-price"
            if any(bad in tok for bad in OLD_PRICE_CLASSES):
                return True
        if hasattr(node, "get") and str(node.get("data-price-type", "")) in ("oldPrice", "basePrice", "msrpPrice"):
            return True
        if hasattr(node, "get") and "line-through" in str(node.get("style", "")).lower():
            return True
        node = node.parent
        depth += 1
    return False


_MONEY_TXT = re.compile(
    r"(?:[€£$]|EUR|GBP|CHF|SEK|DKK|NOK|PLN|K\u010d|z\u0142|kr)\s?\d{1,3}(?:[.\s\u00a0]\d{3})*(?:[.,]\d{1,2})?"
    r"|\d{1,3}(?:[.\s\u00a0]\d{3})*(?:[.,]\d{1,2})?\s?(?:[€£$]|EUR|GBP|CHF|SEK|DKK|NOK|PLN|K\u010d|z\u0142|kr)",
    re.IGNORECASE)
# "176,90 € / 1 l", "2,39 €/100 ml", "12,00 € pro kg" → precio por unidad, no es el PVP
_UNIT_PRICE = re.compile(r"(?:/|pro\b|per\b|por\b|al\b)\s*\d*\s*"
                         r"(?:l\b|ml\b|cl\b|kg\b|g\b|gr\b|st\b|stk\b|stück|pz\b|pcs?\b|un\b|m\b|m2|m²)",
                         re.IGNORECASE)


def _scan_price(card) -> str:
    """Último recurso: busca textos con símbolo de moneda dentro de la tarjeta.

    Salta el tachado y los precios por unidad de medida. Devuelve el primero,
    que en la práctica es el precio de venta (el por-unidad va después)."""
    for el in card.find_all(string=_MONEY_TXT):
        parent = el.parent
        if parent is None or _is_old_price(parent) or _es_omnibus(parent):
            continue
        txt = re.sub(r"\s+", " ", str(el)).strip()
        if not txt or "%" in txt or txt.lstrip().startswith(("-", "\u2212")):
            continue
        contexto = re.sub(r"\s+", " ", parent.get_text(" ", strip=True))
        if _UNIT_PRICE.search(contexto) and _MONEY_TXT.search(contexto):
            # el nodo puede ser solo el precio y el "/1 l" un hermano: descarta
            if _UNIT_PRICE.search(contexto[contexto.find(txt):]):
                continue
        m = _MONEY_TXT.search(txt)
        if m:
            return m.group(0).strip()
    return ""


# Precio "Omnibus" (más bajo de los últimos 30 días): NO es el PVP de venta
_OMNIBUS = re.compile(
    r"30\s*(?:giorni|days|tage|jours|d[ií]as|dagen|dni|dagar)"
    r"|lowest price|prezzo pi[uù] basso|niedrigste\w*\s+preis|precio m[aá]s bajo"
    r"|prix le plus bas|laagste prijs|l[äa]gsta pris|previous price|vorheriger preis"
    r"|preis der letzten|precio anterior", re.IGNORECASE)


def _es_omnibus(el) -> bool:
    node, depth = el, 0
    while node is not None and depth < 3:
        try:
            txt = node.get_text(" ", strip=True)
        except AttributeError:
            txt = str(node)
        if _OMNIBUS.search(txt or ""):
            return True
        node = node.parent
        depth += 1
    return False


def _solo_un_importe(txt: str, old_txt: str) -> str:
    """Si el texto trae varios importes, deja el de venta (el primero que no
    sea el tachado). Evita precios como "69,99 € 89,99 € -22%"."""
    if not txt:
        return txt
    importes = [m.group(0).strip() for m in _MONEY_TXT.finditer(txt)
                if not re.search(r"[-−]\s*$", txt[:m.start()])]
    if not importes:
        return txt
    if len(importes) == 1:
        # limpia la morralla pegada ("69,95 € inkl. MwSt. Versandkosten")
        return importes[0]
    viejo = (old_txt or "").strip()
    candidatos = [i for i in importes if not viejo or i not in viejo] or importes
    return candidatos[0]


def _card_price(card, currency="EUR") -> tuple:
    """(precio_txt, precio_anterior_txt) de una tarjeta, evitando el tachado."""
    final_txt = ""
    for sel in PRICE_SELECTORS:
        for el in card.select(sel):
            if _is_old_price(el) or _es_omnibus(el):
                continue
            txt = _clean_price_text(el.get_text(" ", strip=True))
            if txt and _has_money(txt):
                final_txt = txt
                break
            # <span class="price-wrapper" data-price-amount="12.3">
            amount = el.get("data-price-amount") or el.get("content")
            if amount:
                final_txt = _fmt_price(amount, currency)
                break
        if final_txt:
            break
    if not final_txt:
        holder = card.select_one("[data-price-amount]")
        if holder is not None and not _is_old_price(holder):
            final_txt = _fmt_price(holder.get("data-price-amount"), currency)
    if not final_txt:
        meta = card.select_one('meta[itemprop="price"][content]')
        if meta is not None:
            final_txt = _fmt_price(meta.get("content"), currency)
    if not final_txt:
        final_txt = _scan_price(card)
    old_txt = ""
    for sel in (".old-price .price", ".old-price", ".price-was", "del .price", "del",
                "[class*='line-through']", "[style*='line-through']", "s", "strike"):
        el = card.select_one(sel)
        if el is not None:
            cand = _clean_price_text(el.get_text(" ", strip=True))
            if cand and _has_money(cand):
                old_txt = _solo_un_importe(cand, "")
                break
    # "69,99 € 89,99 € -22%" (el nodo trae venta + tachado + descuento juntos):
    # se queda el precio de venta, nunca el tachado
    final_txt = _solo_un_importe(final_txt, old_txt)
    return final_txt, old_txt


# "Mehr Informationen auf<nombre>" y similares: prefijos de accesibilidad que
# algunos temas meten en el title del enlace
_PREFIJO_TITULO = re.compile(
    r"^(?:mehr informationen(?:\s+auf)?|weitere informationen(?:\s+zu)?"
    r"|more information(?:\s+(?:on|about))?|more info(?:rmation)?(?:\s+about)?"
    r"|plus d.informations?(?:\s+sur)?|m[aá]s informaci[oó]n(?:\s+sobre)?"
    r"|maggiori informazioni(?:\s+su)?|meer informatie(?:\s+over)?"
    r"|ver(?:\s+m[aá]s)?|voir(?:\s+plus)?)\s*[:\-]?\s*", re.IGNORECASE)


def _limpia_nombre(txt: str) -> str:
    txt = re.sub(r"\s+", " ", _html.unescape(txt or "")).strip()
    prev = None
    while prev != txt:
        prev = txt
        txt = _PREFIJO_TITULO.sub("", txt).strip()
    return txt


def _card_name(card) -> str:
    for sel in ("a.product-item-link", ".product-item-name a", ".product-item-name",
                ".product-name a", ".product-name", ".product-item-link",
                "h2.product-title a", ".product-title", "h2 a", "h3 a", "h2", "h3",
                "a.product-link"):
        el = card.select_one(sel)
        if el is None:
            continue
        txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
        truncado = txt.endswith("…") or txt.endswith("...")
        # nombre completo si está en un atributo
        for attr_el, attr in ((el, "title"), (el, "data-product-name"),
                              (card, "data-product-name"), (card, "data-name")):
            val = _limpia_nombre(str(attr_el.get(attr) or "")) if hasattr(attr_el, "get") else ""
            if val and (truncado or not txt or len(val) > len(txt)):
                txt, truncado = val, False
        if txt and not truncado:
            return txt
        if txt:
            img = card.select_one("img[alt]")
            alt = re.sub(r"\s+", " ", str(img.get("alt") or "")).strip() if img else ""
            return alt if len(alt) > len(txt) else txt
    # último recurso: title del enlace al producto, alt de la imagen, o el
    # texto de enlace más largo de la tarjeta (nunca "Añadir al carrito")
    mejor = ""
    for a in card.select("a[title]"):
        val = _limpia_nombre(str(a.get("title") or ""))
        if len(val) > len(mejor):
            mejor = val
    img = card.select_one("img[alt]")
    alt = re.sub(r"\s+", " ", str(img.get("alt") or "")).strip() if img else ""
    if len(alt) > len(mejor):
        mejor = alt
    if not mejor:
        for a in card.select("a[href]"):
            val = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
            if len(val) > len(mejor) and not _MONEY_TXT.search(val):
                mejor = val
    return mejor


def _pick_srcset(value: str) -> str:
    best, best_w = "", -1
    for part in (value or "").split(","):
        bits = part.strip().split()
        if not bits:
            continue
        url = bits[0]
        width = -1
        if len(bits) > 1:
            m = re.match(r"(\d+)[wx]", bits[1])
            if m:
                width = int(m.group(1))
        if width > best_w:
            best, best_w = url, width
    return best


def _looks_bad_img(url: str) -> bool:
    low = (url or "").lower()
    return not low or any(bad in low for bad in IMG_BAD)


def _card_image(card, base_url) -> str:
    imgs = card.select("img")
    candidatos = []
    for img in imgs:
        blob = " ".join(img.get("class") or []).lower()
        parent_cls = " ".join(img.parent.get("class") or []).lower() if img.parent is not None and hasattr(img.parent, "get") else ""
        hover = any(h in blob or h in parent_cls for h in IMG_HOVER_HINT)
        for attr in ("data-src", "data-original", "data-lazy", "data-lazy-src",
                     "data-full-size-image-url", "data-image", "data-srcset",
                     "srcset", "src"):
            val = img.get(attr) or ""
            if attr in ("srcset", "data-srcset"):
                val = _pick_srcset(val)
            if val and not _looks_bad_img(val):
                candidatos.append((hover, urljoin(base_url, val)))
                break
    if not candidatos:
        # temas que pintan la foto con un <div data-src> (canvas/lazy propio)
        for attr in ("data-src", "data-image", "data-original", "data-bg",
                     "data-background", "data-lazy"):
            for el in card.select(f"[{attr}]"):
                val = el.get(attr) or ""
                if val and not _looks_bad_img(val):
                    return urljoin(base_url, val)
        src = card.select_one("source[srcset]")
        if src is not None:
            val = _pick_srcset(src.get("srcset") or "")
            if val and not _looks_bad_img(val):
                return urljoin(base_url, val)
        # fondo por CSS
        bg = card.select_one("[style*='background-image']")
        if bg is not None:
            m = re.search(r"url\((['\"]?)(.+?)\1\)", bg.get("style") or "")
            if m and not _looks_bad_img(m.group(2)):
                return urljoin(base_url, m.group(2))
        return ""
    no_hover = [u for h, u in candidatos if not h]
    return (no_hover or [u for _, u in candidatos])[0]


def _card_url(card, base_url) -> str:
    for sel in ("a.product-item-link", "a.product-item-photo", ".product-item-name a",
                ".product-item-photo a", "a.product-link", "a[href]"):
        a = card.select_one(sel)
        if a is not None and a.get("href"):
            href = a["href"].strip()
            if href.startswith(("javascript:", "#", "mailto:")):
                continue
            return urljoin(base_url, href)
    return ""


def _card_ean(card) -> str:
    for attr in ("data-ean", "data-gtin", "data-gtin13", "data-product-ean", "data-barcode"):
        el = card.find(attrs={attr: True})
        if el is not None:
            ean = normalizar_ean(el.get(attr))
            if ean:
                return ean
    for sel in ('[itemprop="gtin13"]', '[itemprop="gtin"]', '[itemprop="gtin12"]'):
        el = card.select_one(sel)
        if el is not None:
            ean = normalizar_ean(el.get("content") or el.get_text(strip=True))
            if ean:
                return ean
    sku_el = card.find(attrs={"data-product-sku": True})
    if sku_el is not None:
        sku = _solo_digitos(sku_el.get("data-product-sku"))
        if len(sku) in (13, 14):
            return normalizar_ean(sku)
    return ""


def _collect_cards(soup):
    """Tarjetas del listado, acotadas al grid (nunca a toda la página)."""
    scopes = []
    for sel in GRID_SCOPES:
        for node in soup.select(sel):
            if not _in_noise(node):
                scopes.append(node)
    cards, seen = [], set()
    for scope in scopes:
        for sel in CARD_SELECTORS:
            found = scope.select(sel)
            if len(found) >= 2:
                for c in found:
                    if id(c) not in seen and not _in_noise(c):
                        seen.add(id(c))
                        cards.append(c)
                break
    if len(cards) >= 2:
        return _dedupe_nested(cards)
    # sin contenedor reconocible: tarjetas de toda la página menos las zonas ruido
    for sel in CARD_SELECTORS:
        found = [c for c in soup.select(sel) if not _in_noise(c)]
        if len(found) >= 2:
            return _dedupe_nested(found)
    return []


def _dedupe_nested(cards):
    """Si una tarjeta contiene a otra (li.product-item > .product-item-info),
    se queda la más interna para no duplicar."""
    ids = {id(c) for c in cards}
    out = []
    for c in cards:
        tiene_hijo = any(id(d) in ids and d is not c for d in c.descendants
                         if getattr(d, "name", None))
        if not tiene_hijo:
            out.append(c)
    return out or cards


def _firma(el) -> tuple:
    clases = tuple(sorted(c for c in (el.get("class") or []) if not c.isdigit()))
    return (el.name, clases)


def _inferir_tarjetas(soup):
    """Último recurso: deduce la rejilla sin conocer el tema.

    Busca el bloque que se REPITE y que contiene a la vez un enlace y un precio
    (así no hace falta que la tienda use las clases de Magento). Se queda con el
    grupo más numeroso y descarta carruseles/cabecera/pie."""
    grupos = {}
    for el in soup.find_all(True):
        if el.name in ("html", "body", "script", "style", "head"):
            continue
        clase_precio = " ".join(el.get("class") or []).lower()
        propio = el.get_text(" ", strip=True) if "price" in clase_precio else ""
        if "price" not in clase_precio and not (
                el.string and _MONEY_TXT.search(str(el.string))):
            continue
        if propio and _is_old_price(el):
            continue
        nodo, nivel = el.parent, 0
        while nodo is not None and nivel < 7:
            if getattr(nodo, "name", "") in ("body", "html", None):
                break
            if nodo.find("a", href=True) is not None:
                grupos.setdefault(_firma(nodo), []).append(nodo)
            nodo = nodo.parent
            nivel += 1
    mejor, mejor_n = [], 0
    for firma, nodos in grupos.items():
        if not firma[1]:                     # sin clases: demasiado ambiguo
            continue
        unicos, vistos = [], set()
        for n in nodos:
            if id(n) in vistos or _in_noise(n):
                continue
            vistos.add(id(n))
            unicos.append(n)
        # el grupo bueno tiene muchas tarjetas y cada una es pequeña
        if len(unicos) >= 4 and len(unicos) > mejor_n:
            hijos = sum(1 for _ in unicos[0].find_all(True))
            if hijos <= 160:
                mejor, mejor_n = unicos, len(unicos)
    return _dedupe_nested(mejor) if mejor else []


def _parse_css(soup, base_url, currency):
    out, seen = [], set()
    tarjetas = _collect_cards(soup) or _inferir_tarjetas(soup)
    for card in tarjetas:
        nombre = _card_name(card)
        precio, anterior = _card_price(card, currency)
        if not nombre or not precio:
            continue
        url = _card_url(card, base_url) or base_url
        key = url or nombre
        if key in seen:
            continue
        seen.add(key)
        prod = {
            "nombre": nombre,
            "precio": precio,
            "imagen": _card_image(card, base_url),
            "url": url,
            "ean": _card_ean(card),
        }
        if anterior and anterior != precio:
            prod["precio_anterior"] = anterior
        out.append(prod)
    return out


# ── fusión ────────────────────────────────────────────────────────────────

def _norm_url(url: str) -> str:
    parts = urlparse(url or "")
    return (parts.netloc.lower().replace("www.", "") + parts.path.rstrip("/")).lower()


def _clave_nombre(nombre: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (nombre or "").lower())[:60]


def _merge(jsonld, css):
    """JSON-LD manda; el DOM rellena lo que falte y aporta los que no estén."""
    if not jsonld:
        return css
    if not css:
        return jsonld
    por_url = {_norm_url(p["url"]): p for p in css if p.get("url")}
    por_nombre = {_clave_nombre(p.get("nombre")): p for p in css if p.get("nombre")}
    for prod in jsonld:
        gemelo = por_url.get(_norm_url(prod.get("url", "")))
        if gemelo is None:
            # JSON-LD sin `url` propia (ItemList incompleto): casa por nombre
            gemelo = por_nombre.get(_clave_nombre(prod.get("nombre")))
            if gemelo is not None and gemelo.get("url"):
                prod["url"] = gemelo["url"]
        if not gemelo:
            continue
        if not prod.get("precio"):
            prod["precio"] = gemelo.get("precio", "")
        if not prod.get("imagen"):
            prod["imagen"] = gemelo.get("imagen", "")
        if not prod.get("ean"):
            prod["ean"] = gemelo.get("ean", "")
        if not prod.get("precio_anterior") and gemelo.get("precio_anterior"):
            prod["precio_anterior"] = gemelo["precio_anterior"]
    vistos = {_norm_url(p.get("url", "")) for p in jsonld}
    extra = [p for p in css if _norm_url(p.get("url", "")) not in vistos]
    salida = jsonld + extra
    # si el JSON-LD vino sin precios y el DOM sí los tiene, manda el DOM
    con_precio_jl = sum(1 for p in jsonld if p.get("precio"))
    if con_precio_jl < len(jsonld) * 0.5 and len(css) >= len(jsonld) * 0.8:
        return css
    return salida


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    currency = _default_currency(base_url)
    jsonld = _parse_jsonld(soup, base_url, currency)
    css = _parse_css(soup, base_url, currency)
    prods = _merge(jsonld, css)
    salida = []
    for p in prods:
        if not str(p.get("nombre", "")).strip() or not str(p.get("precio", "")).strip():
            continue
        p.pop("asin", None)          # nunca se emite asin en Magento
        if not p.get("ean"):
            p.pop("ean", None)
        if not p.get("url"):
            p["url"] = base_url
        salida.append(p)
    return salida


# ── paginación (Magento: ?p=N) ────────────────────────────────────────────

def _with_page(url: str, n: int) -> str:
    parts = urlparse(url)
    q = dict(parse_qsl(parts.query))
    q["p"] = str(n)
    return urlunparse(parts._replace(query=urlencode(q)))


_PARAMS_PAGINA = ("p", "page", "pagina", "pageNumber", "seite", "currentPage")


def _page_of(url: str) -> int:
    """Nº de página de una URL de listado. Magento usa `p`, otros temas `page`."""
    q = dict(parse_qsl(urlparse(url).query))
    for key in _PARAMS_PAGINA:
        if key in q:
            try:
                return int(q[key])
            except ValueError:
                return 1
    return 1


def _page_urls(soup, cat_url, max_pages=20):
    pages = set()
    for a in soup.select('.pages a[href], a.page[href], li.pages-item-next a[href], '
                         '.pagination a[href], nav.pagination a[href], a[href*="?p="], a[href*="&p="]'):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("javascript:", "#")):
            continue
        full = urljoin(cat_url, href)
        if urlparse(full).netloc != urlparse(cat_url).netloc:
            continue
        if _page_of(full) > 1:
            pages.add(full)
    # el contador de la toolbar solo se usa si la tienda pagina de verdad por ?p=
    magento = bool(soup.select_one('.pages, .toolbar-amount, #toolbar-amount, '
                                   '[data-price-type], li.product-item'))
    if not pages and magento:
        total = 0
        for sel in (".toolbar-amount", "#toolbar-amount", ".toolbar-number", ".amount"):
            tb = soup.select_one(sel)
            if tb is None:
                continue
            nums = re.findall(r"\d+", tb.get_text(" ", strip=True).replace(".", "").replace(" ", ""))
            if nums:
                total = max(int(n) for n in nums)
                break
        por_pagina = max(1, len(_collect_cards(soup)) or 24)
        if total > por_pagina:
            ultima = min(max_pages, (total + por_pagina - 1) // por_pagina)
            for n in range(2, ultima + 1):
                pages.add(_with_page(cat_url, n))
    return sorted(pages, key=_page_of)[:max_pages]


# ── contrato KSD ──────────────────────────────────────────────────────────

async def extract_products(page):
    """Fase VERIFY/scrape: productos de la página ya cargada. No cierra `page`."""
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    """Fase DISCOVER: páginas siguientes del listado (?p=N)."""
    html = await page.content()
    soup = BeautifulSoup(html, "lxml")
    return _page_urls(soup, cat_url)


FORZAR_NAVEGADOR = False   # las copias tier4 lo ponen en True


def _scrape_httpx(url):
    with httpx.Client(headers=headers_for(url), follow_redirects=True, timeout=30) as cli:
        r = cli.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


def _scrape_navegador(url):
    """Chrome real (Playwright) para las tiendas con anti-bot o render JS."""
    from playwright.sync_api import sync_playwright
    tld = urlparse(url).netloc.rsplit(".", 1)[-1].lower()
    locale = _TLD_LANG.get(tld, "en-US,en;q=0.9").split(",")[0]
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"])
        ctx = browser.new_context(user_agent=UA, locale=locale,
                                  viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            for sel in ("li.product-item", ".product-item-info", ".products-grid",
                        '[data-price-type="finalPrice"]'):
                try:
                    page.wait_for_selector(sel, timeout=8000)
                    break
                except Exception:
                    continue
            page.wait_for_timeout(1500)
            try:
                page.mouse.wheel(0, 4000)
                page.wait_for_timeout(1200)
            except Exception:
                pass
            return _parse(page.content(), page.url)
        finally:
            ctx.close()
            browser.close()


def scrape(url):
    """Para probar y para el modo standalone."""
    if not FORZAR_NAVEGADOR:
        try:
            prods = _scrape_httpx(url)
            if prods:
                return prods
        except Exception:
            prods = []
    try:
        return _scrape_navegador(url)
    except Exception:
        return []


def scrape_paginas(url, max_pages=3):
    """Utilidad: listado + páginas ?p=N siguientes (comprueba que no solapan)."""
    vistos, salida = set(), []
    for n in range(1, max_pages + 1):
        target = url if n == 1 else _with_page(url, n)
        prods = scrape(target)
        nuevos = [p for p in prods if _norm_url(p.get("url", "")) not in vistos]
        if n > 1 and not nuevos:
            break
        vistos.update(_norm_url(p.get("url", "")) for p in prods)
        salida.extend(nuevos)
    return salida




# ======================================================================
# AJUSTES PROPIOS DE haarshoppro.nl (el motor generico se deja intacto)
# ======================================================================
# IVA: haarshoppro.nl es una tienda PRO/B2B y el precio GRANDE de la tarjeta es
# el NETO ("excl. BTW"): € 17,09. El precio que paga el consumidor viene en la
# misma tarjeta, entre parentesis, en el nodo marcado `data-label="Incl. btw"`
# (.pro-grid-incl-tax / .price-including-tax): € 20,68. Medido el 2026-10-02:
# las 23 tarjetas de una categoria lo traen, asi que NO hace falta forzar
# ninguna vista. El motor generico mezclaba los dos (cogia el neto en unas
# tarjetas y el "Incl. btw" en otras).
# Regla: si una tarjeta no trae el nodo con IVA, el producto se DESCARTA; nunca
# se emite el neto, que infla el margen un 21%.
_SEL_IVA = ('[data-label="Incl. btw"] .price, .pro-grid-incl-tax .price, '
            '.price-including-tax .price')


def _precio_con_iva(card):
    el = card.select_one(_SEL_IVA)
    if el is None:
        return ""
    txt = _clean_price_text(el.get_text(" ", strip=True))
    return txt if _has_money(txt) else ""


_card_price_neto = _card_price


def _card_price(card, currency="EUR"):
    """Devuelve SIEMPRE el importe con IVA; sin el, cadena vacia."""
    con_iva = _precio_con_iva(card)
    if con_iva:
        return con_iva, ""
    return "", ""


# Los "Set"/bundle de la tienda publican "Incl. btw: € 0,00" en el listado (el
# importe real lo calcula JS en la ficha). Un 0,00 es dato falso: se descarta.
def _card_price(card, currency="EUR"):
    con_iva = _precio_con_iva(card)
    if con_iva and _num_eur(con_iva) > 0:
        return con_iva, ""
    return "", ""


def _num_eur(txt):
    t = re.sub(r"[^\d,.\-]", "", txt or "")
    t = t.replace(".", "").replace(",", ".") if "," in t else t
    try:
        return float(t)
    except Exception:
        return 0.0


def _merge(jsonld, css):
    """En esta tienda manda el DOM para el PRECIO.

    El JSON-LD del listado publica bien el precio con IVA de los articulos
    sueltos, pero da `0,00 €` en los packs/bundle (el importe lo calcula JS en
    la ficha), y en el merge original el JSON-LD gana -> se colaban ceros.
    El nodo `Incl. btw` del DOM si trae el importe correcto de los packs
    (Schwarzkopf OSiS+ Set: JSON-LD 0,00 vs DOM 20,68, que es el que cobra).
    Asi que: precio e imagen del DOM, nombre completo y EAN del JSON-LD.
    """
    if not css:
        return [p for p in (jsonld or []) if _num_eur(p.get("precio", "")) > 0]
    por_url = {_norm_url(p["url"]): p for p in (jsonld or []) if p.get("url")}
    por_nombre = {_clave_nombre(p.get("nombre")): p for p in (jsonld or []) if p.get("nombre")}
    salida = []
    for prod in css:
        if _num_eur(prod.get("precio", "")) <= 0:
            continue
        ld = por_url.get(_norm_url(prod.get("url", ""))) or \
            por_nombre.get(_clave_nombre(prod.get("nombre")))
        if ld:
            if len(str(ld.get("nombre", ""))) > len(str(prod.get("nombre", ""))):
                prod["nombre"] = ld["nombre"]
            if ld.get("ean") and not prod.get("ean"):
                prod["ean"] = ld["ean"]
        salida.append(prod)
    return salida


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else ""
    if not target:
        raise SystemExit("uso: _generico_magento.py <url_listado>")
    print(json.dumps(scrape(target), ensure_ascii=False))
