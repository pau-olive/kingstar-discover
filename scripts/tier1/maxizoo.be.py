# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: maxizoo.be
#
# Maxi Zoo Bélgica (plataforma Fressnapf, Nuxt 3 con SSR).
#
# IDIOMA: se trabaja en NEERLANDÉS (/nl/). www.maxizoo.be redirige 200->/nl/ y no
# sale del dominio. La versión francesa (/fr/) tiene la misma estructura; el
# parser vale para las dos, pero las URLs de categoría que se piden son /nl/.
#
# PRECIO: el listado muestra TRES números por producto y hay que distinguirlos:
#   .pt-price-current        -> precio de venta real (con --discount si está rebajado)
#   .pt-price-former--strike -> precio tachado (NO usar)
#   .pt-price-per-unit       -> precio por unidad de medida, "(€ 5,97/kg)" / "/L" / "/m"
#                               (NO usar: es la trampa típica de tienda de animales)
#   .pt-price-savings        -> "Je bespaart: 49%" (NO usar)
#   .pt-price-friends        -> precio con tarjeta Friends (NO usar); cuando aparece,
#                               el precio público va en .pt-price-regular-value
# Verificado contra la ficha: /nl/p/anione--sisaltouw-roppy-zwart-1309477/
#   listado 6,75 € (tachado 13,49 €) == JSON-LD Product offers.price 6.75.
#
# VARIANTES POR PESO: cada saco (3/7/15 kg) es un producto propio en el listado con
# su precio concreto; no hay precios "vanaf X €" en el grid, así que se emite el
# precio del artículo tal cual aparece, sin inventar mínimos.
#
# DATOS: el SSR trae un payload Nuxt (script#__NUXT_DATA__, formato devalue con
# referencias por índice) con name, brandName, url, pricing y analytics.ean. Se usa
# para el nombre completo (marca + nombre), la imagen sin recorte y el EAN REAL.
# El EAN solo se emite si pasa el dígito de control GTIN. NUNCA se emite `asin`:
# el número de la URL (1322239, 1803883...) es el artículo interno de la tienda.
#
# SCOPE: solo div.product-grid (el grid de la categoría). Los carruseles de
# cross-sell que monta el cliente usan el mismo div.product-teaser fuera del grid.
#
# PAGINACIÓN: ?currentPage=N (verificado: página 2 no solapa con la 1).
import json, re, sys
import httpx
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "nl-BE,nl;q=0.9,fr-BE;q=0.8",
}
BASE = "https://www.maxizoo.be"

_HYDRA = {"ShallowReactive", "Reactive", "Ref", "ShallowRef", "EmptyRef",
          "NuxtError", "Date", "Set", "Map", "RegExp", "BigInt"}


# ---------------------------------------------------------------- payload Nuxt
def _resolver(arr):
    """Resuelve el array 'devalue' de Nuxt 3 (los enteros son índices)."""
    def res(i, depth=0):
        if not isinstance(i, int) or isinstance(i, bool) or i < 0 or i >= len(arr) or depth > 10:
            return None
        v = arr[i]
        if isinstance(v, dict):
            return {k: res(x, depth + 1) for k, x in v.items()}
        if isinstance(v, list):
            if len(v) == 2 and isinstance(v[0], str) and v[0] in _HYDRA:
                return res(v[1], depth + 1)
            return [res(x, depth + 1) for x in v]
        return v
    return res


def _pkey(href):
    """Clave común entre el href del DOM (/nl/p/...) y el url del payload (/p/...)."""
    if not href:
        return ""
    h = href.split("?")[0].split("#")[0]
    i = h.find("/p/")
    return h[i:] if i >= 0 else h


def _nuxt_tiles(soup):
    """{clave_producto: tile} desde script#__NUXT_DATA__."""
    tag = soup.find("script", id="__NUXT_DATA__")
    if not tag:
        return {}
    try:
        arr = json.loads(tag.string or tag.get_text() or "[]")
    except Exception:
        return {}
    if not isinstance(arr, list):
        return {}
    res = _resolver(arr)
    tiles = {}
    for idx, raw in enumerate(arr):
        if not (isinstance(raw, dict) and "url" in raw and "pricing" in raw):
            continue
        t = res(idx) or {}
        k = _pkey(t.get("url") or "")
        if k and k not in tiles:
            tiles[k] = t
    return tiles


# ---------------------------------------------------------------------- helpers
# Prefijos GS1 de circulacion restringida: NO identifican el producto fuera de
# la tienda que los imprime, pero SI pueden casar con otro articulo ajeno en
# Amazon. 02/04/20-29 = peso variable / uso interno; 98-99 = cupones y vales.
# Medido en maxizoo.be: 10 de 48 productos salian con un "EAN" 205.......
# (codigo interno de Fressnapf) que pasaba el digito de control.
# Mismo criterio que backend/app/ean_utils.py.
_PREFIJOS_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                          "25", "26", "27", "28", "29", "98", "99")


def _gtin(raw):
    """Devuelve el GTIN utilizable, o cadena vacia.

    Condiciones (todas): longitud 8/12/13/14, no todo ceros, digito de control
    GS1 correcto y prefijo no restringido. UPC-12 se normaliza a GTIN-13.
    Nunca se rellena con ceros una longitud rara: eso fabricaba codigos.
    """
    d = re.sub(r"\D", "", str(raw or ""))
    if len(d) not in (8, 12, 13, 14) or set(d) == {"0"}:
        return ""
    digits = [int(x) for x in d]
    body = digits[:-1][::-1]
    s = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(body))
    if (10 - s % 10) % 10 != digits[-1]:
        return ""
    if len(d) == 12:
        d = "0" + d
    if d[:2] in _PREFIJOS_RESTRINGIDOS:
        return ""
    return d


def _money(txt):
    """'€ 6,75' -> '€ 6,75'; descarta lo que no sea un importe (porcentajes, etc.)."""
    t = re.sub(r"\s+", " ", (txt or "")).strip()
    if not t or "%" in t:
        return ""
    return t if re.search(r"\d", t) else ""


def _pricing_text(pricing):
    """Precio público desde el payload: regular (si hay precio Friends) o current."""
    if not isinstance(pricing, dict):
        return ""
    for key in ("regular", "current"):
        blk = pricing.get(key)
        if isinstance(blk, dict):
            v = blk.get("formattedValue")
            if v:
                return _money(v)
            if isinstance(blk.get("value"), (int, float)):
                return "€ " + ("%.2f" % blk["value"]).replace(".", ",")
    return ""


def _dom_price(item):
    """Precio público desde el DOM, evitando tachado / €-por-kg / Friends / ahorro."""
    for sel in ("div.pt-price-regular-value", "span.pt-price-regular-value",
                "div.pt-price-current", "span.pt-price-current"):
        el = item.select_one(sel)
        if el is None:
            continue
        cls = " ".join(el.get("class") or [])
        if "friends" in cls or "per-unit" in cls or "former" in cls or "savings" in cls:
            continue
        p = _money(el.get_text(" ", strip=True))
        if p:
            return p
    return ""


def _dom_name(item):
    sub = item.select_one("div.pt-subhead")
    head = item.select_one("div.pt-head")
    parts = [e.get_text(" ", strip=True) for e in (sub, head) if e is not None]
    n = re.sub(r"\s+", " ", " ".join([p for p in parts if p])).strip()
    if not n:
        n = re.sub(r"\s+", " ", item.get("aria-label") or "").strip()
    return n


def _dom_image(item):
    el = item.select_one("div.pt-figure img") or item.select_one("img")
    if el is None:
        return ""
    for attr in ("data-src", "data-original", "data-full-size-image-url", "src"):
        v = (el.get(attr) or "").strip()
        if v and not v.startswith("data:"):
            return v
    ss = el.get("srcset") or el.get("data-srcset") or ""
    for cand in ss.split(","):
        u = cand.strip().split(" ")[0]
        if u and not u.startswith("data:"):
            return u
    return ""


def _items(soup):
    """Teasers del grid de la categoría, sin carruseles de cross-sell."""
    out = []
    for grid in soup.select("div.product-grid"):
        out += grid.select("div.product-teaser")
    if out:
        return out
    for grid in soup.select("div.pl-main-column"):
        out += grid.select("div.product-teaser")
    if out:
        return out
    bad = re.compile(r"swiper|carousel|slider|recommend|cross|upsell|teaser-row", re.I)
    for t in soup.select("div.product-teaser"):
        if not t.find_parent(class_=bad):
            out.append(t)
    return out


# ------------------------------------------------------------------------ parse
def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    tiles = _nuxt_tiles(soup)
    out, seen = [], set()
    for item in _items(soup):
        a = item.select_one("a.pt-header[href]") or item.select_one("a[href*='/p/']")
        href = a.get("href") if a else ""
        key = _pkey(href)
        tile = tiles.get(key) or {}

        brand = (tile.get("brandName") or "").strip()
        tname = (tile.get("name") or "").strip()
        nombre = re.sub(r"\s+", " ", (brand + " " + tname)).strip() if tname else ""
        if not nombre:
            nombre = _dom_name(item)

        precio = _pricing_text(tile.get("pricing")) or _dom_price(item)

        img = tile.get("image")
        if isinstance(img, dict):
            img = img.get("url") or ""
        elif not isinstance(img, str):
            img = ""
        imagen = img.strip() or _dom_image(item)
        if imagen.startswith("//"):
            imagen = "https:" + imagen
        elif imagen.startswith("/"):
            imagen = urljoin(BASE, imagen)

        url = urljoin(base_url or BASE, href) if href else (base_url or BASE)
        ean = _gtin(((tile.get("analytics") or {}) if isinstance(tile.get("analytics"), dict) else {}).get("ean"))

        if not (nombre and precio):
            continue
        dedup = url or nombre
        if dedup in seen:
            continue
        seen.add(dedup)
        prod = {"nombre": nombre, "precio": precio, "imagen": imagen, "url": url}
        if ean:
            prod["ean"] = ean
        out.append(prod)
    return out


# ----------------------------------------------------------------- paginación
def _page_url(url, n):
    s = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(s.query, keep_blank_values=True) if k != "currentPage"]
    if n > 1:
        q.append(("currentPage", str(n)))
    return urlunsplit((s.scheme, s.netloc, s.path, urlencode(q), ""))


def _total_pages(html, max_pages=10):
    soup = BeautifulSoup(html, "lxml")
    best = 1
    el = soup.select_one(".pagination .p-header")
    if el:
        m = re.search(r"(\d+)\s*[/]|\b(?:van|sur|of|von)\s+(\d+)", el.get_text(" ", strip=True), re.I)
        if m:
            best = max(best, int(m.group(1) or m.group(2)))
    for a in soup.select(".pagination a[href*='currentPage=']"):
        m = re.search(r"currentPage=(\d+)", a.get("href") or "")
        if m:
            best = max(best, int(m.group(1)))
    return min(best, max_pages)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    n = _total_pages(html)
    return [_page_url(cat_url, i) for i in range(2, n + 1)]


# --------------------------------------------------------------- puntos de uso
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


def scrape(url):
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=30)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/nl/c/hond/hondenvoer/droogvoeder/"
    print(json.dumps(scrape(u), ensure_ascii=False))
