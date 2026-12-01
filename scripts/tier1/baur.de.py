# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: baur.de
# sel_container: li.product-card
#
# baur.de (grupo Otto) es Next.js con App Router: el listado renderiza en SSR solo
# las ~8 primeras tarjetas; de la 9 a la 72 son esqueletos grises sin precio ni
# imagen. El dato completo de las 72 viaja en el payload RSC
# (self.__next_f.push) como objetos StylePreviewItem, con el precio en centimos.
# Por eso la fuente primaria es el payload y el DOM solo complementa/confirma.
#
# Precios: en moda el PVP tachado es casi universal (36/72 en la categoria de
# prueba). El de venta es price.currentPrice (DOM: span.price-value, label
# "Aktueller Preis"); el tachado es price.discount.previousPrice (DOM:
# span.price-old-price, "UVP ..."). Verificado en ficha /p/AKLBB678693885:
# venta 68,99 EUR, tachado UVP 109,95 EUR.
# isStartPrice=true es el "ab X EUR" (precio por talla/variante): se emite el
# importe desde el que arranca, sin el prefijo "ab".
#
# ean/asin: NO se emiten. En el listado no hay ningun GTIN; articleNumber y sku
# son ids internos de la tienda. El gtin13 solo existe en la ficha de producto.
import json, re, sys
import httpx
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
           "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
           "Accept-Language": "de-DE,de;q=0.9"}
BASE = "https://www.baur.de"

GRID_SEL = "ul.product-card-grid li.product-card"   # acota al listado (fuera cross-sell)
CARD_SEL = "li.product-card"
PAGE_SIZE = 72
MAX_PAGES = 20

_PRICE_RE = re.compile(r"(\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2})\s*(?:€|EUR)")
_CHUNK_RE = re.compile(r'self\.__next_f\.push\(\[1,\s*("(?:[^"\\]|\\.)*")\s*\]\)')


# ---------------------------------------------------------------- utilidades
def _clean_name(brand, name):
    """Marca + nombre, sin la elipsis con la que la web corta el nombre largo."""
    name = re.sub(r"\s+", " ", (name or "")).strip()
    truncado = bool(re.search(r"(\.{2,}|…)$", name))
    name = re.sub(r"(\.{2,}|…)$", "", name).strip().rstrip(",").strip()
    if truncado and "," in name:
        # la cola cortada es una clausula incompleta: se tira entera
        name = name.rsplit(",", 1)[0].strip()
    brand = re.sub(r"\s+", " ", (brand or "")).strip()
    if brand and not name.lower().startswith(brand.lower()):
        name = f"{brand} {name}".strip()
    return name[:200]


def _fmt_cents(cents):
    """6899 -> '68,99 €'   109950 -> '1.099,50 €'"""
    try:
        cents = int(cents)
    except (TypeError, ValueError):
        return ""
    euros, rest = divmod(abs(cents), 100)
    return f"{euros:,}".replace(",", ".") + f",{rest:02d} €"


def _clean_img(url):
    url = (url or "").strip()
    if url.startswith("//"):
        url = "https:" + url
    return url.split("#")[0]        # fuera el '#imwidth=750' del <img> de Next


def _first_srcset(val):
    for part in (val or "").split(","):
        cand = part.strip().split(" ")[0]
        if cand:
            return cand
    return ""


def _url_for(style_id, href):
    if style_id:
        return f"{BASE}/p/{style_id}"
    if href:
        return urljoin(BASE, urlparse(href).path)   # fuera sku/nav-c/ref de tracking
    return ""


# ------------------------------------------------- fuente 1: payload RSC
def _json_objects(text, key='"styleId"'):
    """Extrae por emparejado de llaves los objetos que contienen `key`."""
    out = []
    for m in re.finditer(re.escape(key), text):
        start = text.rfind("{", 0, m.start())
        if start < 0:
            continue
        depth = 0
        in_str = False
        esc = False
        j = start
        while j < len(text):
            c = text[j]
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = not in_str
            elif not in_str:
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        break
            j += 1
        if depth != 0:
            continue
        try:
            out.append(json.loads(text[start:j + 1]))
        except ValueError:
            continue
    return out


def _flight_text(html):
    chunks = []
    for raw in _CHUNK_RE.findall(html):
        try:
            chunks.append(json.loads(raw))
        except ValueError:
            continue
    return "".join(chunks)


def _from_payload(html):
    """{styleId: dict} a partir de los StylePreviewItem del payload RSC."""
    flight = _flight_text(html)
    if not flight:
        return {}
    found = {}
    for obj in _json_objects(flight):
        if not isinstance(obj, dict):
            continue
        if obj.get("__typename") != "StylePreviewItem" and not (
                obj.get("styleName") and obj.get("primaryVariationGroup")):
            continue
        sid = obj.get("styleId")
        if not sid or sid in found:
            continue
        grp = obj.get("primaryVariationGroup") or {}
        if not grp:
            groups = obj.get("variationGroups") or []
            grp = groups[0] if groups else {}
        price = grp.get("price") or {}
        brand = (obj.get("brand") or {}).get("name", "")
        found[sid] = {
            "nombre": _clean_name(brand, obj.get("styleName")),
            "precio": _fmt_cents(price.get("currentPrice")),
            "imagen": _clean_img(grp.get("image")),
            "url": _url_for(sid, grp.get("href")),
        }
    return found


# ------------------------------------------------------- fuente 2: DOM
def _dom_cards(soup):
    cards = soup.select(GRID_SEL)
    return cards if cards else soup.select(CARD_SEL)


def _dom_price(card):
    """Solo 'Aktueller Preis'. Nunca price-old-price (UVP tachado) ni el Grundpreis."""
    el = card.select_one("span.price-value") or card.select_one("[class*='price-value']")
    if el is None:
        return ""
    txt = el.get_text(" ", strip=True)
    m = _PRICE_RE.search(txt)
    if m:
        return f"{m.group(1)} €"
    return re.sub(r"^\s*(ab|von)\s*", "", re.sub(r"\s+", " ", txt)).strip()


def _dom_image(card):
    img = card.select_one(".product-card-image img") or card.select_one("img")
    if img is None:
        return ""
    for attr in ("src", "data-src", "data-original"):
        val = img.get(attr)
        if val and "placeholder" not in val.lower():
            return _clean_img(val)
    return _clean_img(_first_srcset(img.get("srcset")))


def _from_dom(soup):
    out = {}
    for card in _dom_cards(soup):
        sid = card.get("id") or ""
        name_el = card.select_one("a.product-card-name, [class*='product-card-name']")
        brand_el = card.select_one("[class*='product-card-brand']")
        a_el = card.select_one("a[href]")
        href = a_el.get("href") if a_el else ""
        if not sid and href:
            m = re.search(r"/p/([A-Za-z0-9]+)", href)
            sid = m.group(1) if m else ""
        if not sid:
            continue
        out[sid] = {
            "nombre": _clean_name(brand_el.get_text(strip=True) if brand_el else "",
                                  name_el.get_text(strip=True) if name_el else ""),
            "precio": _dom_price(card),
            "imagen": _dom_image(card),
            "url": _url_for(sid, href),
        }
    return out


# ------------------------------------------------------------- parseo
def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    payload = _from_payload(html)
    dom = _from_dom(soup)

    # El orden y el scope los manda el grid del listado (aunque sean esqueletos).
    order = [c.get("id") for c in _dom_cards(soup) if c.get("id")]
    if not order:
        order = list(payload.keys()) or list(dom.keys())
    seen = set()

    productos = []
    for sid in order:
        if sid in seen:
            continue
        seen.add(sid)
        # el DOM hidratado (Playwright) gana; el esqueleto SSR no aporta nada y
        # entonces manda el payload RSC, que sí trae las 72 fichas completas
        base = dict(payload.get(sid) or {})
        extra = dom.get(sid) or {}
        for key in ("nombre", "precio", "imagen", "url"):
            if extra.get(key):
                base[key] = extra[key]
        nombre = base.get("nombre", "")
        precio = base.get("precio", "")
        if nombre and precio:
            productos.append({"nombre": nombre, "precio": precio,
                              "imagen": base.get("imagen", ""),
                              "url": base.get("url") or base_url})
    return productos


def _page_url(cat_url, n):
    base = cat_url.split("#")[0]
    base = re.sub(r"([?&])p=\d+&?", r"\1", base).rstrip("?&")
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}p={n}"


def _total_pages(html):
    m = re.search(r'aria-setsize="(\d+)"', html)
    if not m:
        return 1
    total = int(m.group(1))
    return max(1, min(MAX_PAGES, -(-total // PAGE_SIZE)))


# ------------------------------------------------- puntos de entrada KSD
async def extract_products(page):           # <- lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    n = _total_pages(html)
    return [_page_url(cat_url, i) for i in range(2, n + 1)]


def scrape(url):                            # <- para probar y para standalone
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=30)
    r.raise_for_status()
    return _parse(r.text, url)


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else BASE + "/damenmode/bekleidung/"
    print(json.dumps(scrape(url), ensure_ascii=False))
