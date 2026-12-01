# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: 4gsm.com
# sel_container: #search div.product_wrapper
"""4gsm.com — IdoSell / IAI-Shop (mayorista de accesorios de móvil).

HTML estático: el listado (`div#search`) ya trae los 30 productos por página.

Detalles de la plantilla que hay que respetar:
- El PRIMER `<a>` de cada `div.product_wrapper` es el botón "Compare"
  (`/en/settings.html?comparers=add&product=ID`), NO la ficha. La ficha es
  `a.product-link[href]`.
- `img[src]` es siempre el placeholder `/gfx/standards/loader.gif` (b-lazy);
  la imagen real está en `data-src` (grande) / `data-src-small`.
- Dentro de `div.product_prices` el precio de venta es `span.price`;
  `span.max-price` es el PVPR TACHADO (CSS: `text-decoration:line-through`) y
  `span.point-price` es el precio en puntos. Hay que coger solo `span.price`.
- Los `div.product_wrapper` de la portada / carruseles de cross-sell
  (`.main_hotspot`, `#products_associated_zone4`, slick) vienen vacíos y los
  rellena JS: se acotan fuera con el scope `#search`.
- Paginación real por querystring `?counter=N` (verificado: counter=2 no solapa
  con la página 1).
"""
import json
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
BASE = "https://www.4gsm.com"

# scope del listado; si no existe #search se usa el documento entero pero
# descartando los carruseles/hotspots que no son de la categoría
LIST_SCOPES = ("#search", "div.search_page #content", ".products_wrapper")
BAD_ZONES = ("main_hotspot", "products_associated", "slick-slider", "slick-track",
             "dialog_wrapper", "menu_preloader", "products_associated_zone4")

BAD_IMG = ("loader.gif", "/gfx/standards/", "placeholder", "nophoto", "no_photo",
           "blank.gif", "spacer.gif", "transparent.")

_NUM = re.compile(r"\d")
_PRICE = re.compile(r"\d[\d\s. ]*,\d{2}\s*(?:EUR|€|PLN|zł)?|\d+[.,]\d{2}")


def _clean(txt):
    return re.sub(r"\s+", " ", (txt or "").replace(" ", " ")).strip()


def _in_bad_zone(item):
    for parent in item.parents:
        cls = " ".join(parent.get("class") or [])
        pid = parent.get("id") or ""
        blob = (cls + " " + pid).lower()
        if any(b in blob for b in BAD_ZONES):
            return True
    return False


def _items(soup):
    """Las tarjetas del listado de la categoría, sin carruseles de cross-sell."""
    for scope_sel in LIST_SCOPES:
        scope = soup.select_one(scope_sel)
        if scope is None:
            continue
        items = scope.select("div.product_wrapper")
        if items:
            return items
    return [i for i in soup.select("div.product_wrapper") if not _in_bad_zone(i)]


def _name(item):
    a = item.select_one("a.product-link[title]")
    cands = []
    if a:
        cands.append(a.get("title", ""))
    for sel in ("h3.product-name", ".product-name", "h2.product-name"):
        el = item.select_one(sel)
        if el:
            cands.append(el.get_text(" ", strip=True))
    img = item.select_one("img[alt]")
    if img:
        cands.append(img.get("alt", ""))
    best = ""
    for c in cands:
        c = _clean(c).rstrip("…").strip()
        # el h3 del listado puede venir cortado con "…": gana el más largo
        if len(c) > len(best):
            best = c
    return best[:250]


def _price(item):
    zone = item.select_one("div.product_prices") or item
    for el in zone.select("span.price, ins.price, b.price, strong.price, ins"):
        classes = el.get("class") or []
        if "max-price" in classes or "point-price" in classes:
            continue
        if el.find_parent(["del", "s", "strike"]) is not None:
            continue
        txt = _clean(el.get_text(" ", strip=True))
        if _NUM.search(txt):
            return txt[:40]
    # fallback: texto de la zona de precios quitando el tachado y los puntos
    tachado = [_clean(x.get_text(" ", strip=True))
               for x in zone.select(".max-price, .point-price, del, s, strike")]
    whole = _clean(zone.get_text(" ", strip=True))
    for t in tachado:
        if t:
            whole = whole.replace(t, " ")
    m = _PRICE.search(whole)
    return _clean(m.group(0))[:40] if m else ""


def _image(item, base_url):
    for img in item.select("img"):
        for attr in ("data-src", "data-original", "data-src-small", "data-lazy", "src"):
            v = (img.get(attr) or "").strip()
            if not v or any(b in v.lower() for b in BAD_IMG):
                continue
            if v.startswith("//"):
                v = "https:" + v
            return urljoin(base_url or BASE, v)
        ss = img.get("data-srcset") or img.get("srcset") or ""
        for part in ss.split(","):
            v = part.strip().split(" ")[0]
            if v and not any(b in v.lower() for b in BAD_IMG):
                if v.startswith("//"):
                    v = "https:" + v
                return urljoin(base_url or BASE, v)
    return ""


def _url(item, base_url):
    a = (item.select_one("a.product-link[href]")
         or item.select_one('a[href*="/products/"]')
         or item.select_one('a[href*="/product-"]'))
    if a is None:
        # nunca el botón Compare (settings.html?comparers=add)
        for cand in item.select("a[href]"):
            href = cand.get("href") or ""
            if "comparers" in href or "settings.html" in href or "basket" in href:
                continue
            a = cand
            break
    if a is None:
        icon = item.select_one("[href]")
        if icon is not None:
            a = icon
    return urljoin(base_url or BASE, a.get("href")) if a is not None else (base_url or BASE)


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out, seen = [], set()
    for item in _items(soup):
        nombre = _name(item)
        precio = _price(item)
        url = _url(item, base_url)
        if not (nombre and precio):
            continue
        if url in seen:
            continue
        seen.add(url)
        out.append({
            "nombre": nombre,
            "precio": precio,
            "imagen": _image(item, base_url),
            "url": url,
        })
    return out


def _with_counter(url, n):
    parts = urlparse(url)
    q = dict(parse_qsl(parts.query))
    q["counter"] = str(n)
    return urlunparse(parts._replace(query=urlencode(q)))


def _page_urls(soup, cat_url, max_pages=20):
    """Páginas siguientes del listado (IdoSell: ?counter=N)."""
    last = 1
    for a in soup.select("ul.pagination a[href], .pagination a[href]"):
        href = a.get("href") or ""
        if "counter=" not in href:
            continue
        q = dict(parse_qsl(urlparse(urljoin(cat_url, href)).query))
        try:
            last = max(last, int(q.get("counter", 1)))
        except ValueError:
            continue
    if last <= 1:
        return []
    return [_with_counter(cat_url, n) for n in range(2, min(last, max_pages) + 1)]


# ── contrato KSD ──────────────────────────────────────────────────────────

async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _page_urls(BeautifulSoup(html, "lxml"), cat_url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=25) as cli:
        r = cli.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/en/menu/apple-73131"
    print(json.dumps(scrape(target), ensure_ascii=False))
