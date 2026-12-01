# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: pharma24.pt
"""pharma24.pt — Laravel/Livewire + Typesense.

El listado vive dentro de `div.typesense-results` (el carrusel de cross-selling de
las fichas usa la MISMA clase `article.product-card-365`, por eso el scope importa).
Cada tarjeta lleva un componente Livewire `cart-actions` cuyo `wire:snapshot` trae el
producto completo en JSON: name, price, original_price, price_display, ean, cnp, image.
Se usa ese JSON como fuente de verdad y el DOM como respaldo.

Precio: `span.product-price` es el precio de venta; el tachado, cuando existe, usa la
clase `product-price-old` (CSS: text-decoration-line:line-through). NUNCA se lee el
contenedor `div.product-card-price-365`, que envolvería ambos.

EAN: `data-ean` / `ean` del snapshot. Solo se emite si normaliza a GTIN-13 con dígito
de control válido y prefijo GS1 real (la web también sirve códigos internos de 14
dígitos como 60000000135421, que se descartan).

No se emite `asin`: el `data-sku`/`data-cnp` es el CNP portugués de 7 dígitos, no un
ASIN de Amazon (emitirlo provocaba matches falsos).
"""
import json
import math
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-PT,pt;q=0.9",
}
BASE = "https://www.pharma24.pt"
PER_PAGE = 16          # per_page por defecto del listado
MAX_PAGES = 25         # tope de páginas que pedimos en DISCOVER

_BAD_EAN_PREFIX = re.compile(r"^(0{4}|02\d|04\d|2\d\d|97[789]|98[0-4]|99\d)")


def _norm_ean(raw):
    """Devuelve el GTIN-13 válido o "" si no lo es."""
    d = re.sub(r"\D", "", str(raw or ""))
    if len(d) == 14 and d[0] == "0":
        d = d[1:]
    elif len(d) == 12:
        d = "0" + d
    if len(d) != 13:
        return ""
    chk = sum((3 if i % 2 else 1) * int(c) for i, c in enumerate(d[:12]))
    if (10 - chk % 10) % 10 != int(d[12]):
        return ""
    if _BAD_EAN_PREFIX.match(d):
        return ""
    return d


def _money(txt):
    """'4,44€' -> 4.44 ; '' -> None"""
    m = re.search(r"(\d[\d\s.]*,\d{1,2}|\d+[.,]?\d*)", str(txt or "").replace("\xa0", " "))
    if not m:
        return None
    s = m.group(1).replace(" ", "")
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        return round(float(s), 2)
    except ValueError:
        return None


def _snapshot(item):
    """Producto del wire:snapshot de la tarjeta (dict) o {}."""
    for el in item.select("[wire\\:snapshot]"):
        try:
            data = json.loads(el["wire:snapshot"]).get("data") or {}
        except (ValueError, KeyError):
            continue
        prod = data.get("product")
        if isinstance(prod, list) and prod and isinstance(prod[0], dict) and "price" in prod[0]:
            return prod[0]
    return {}


def _dom_prices(item):
    """Textos de precio de venta del DOM, excluyendo tachados/PVPR."""
    out = []
    for el in item.select("span.product-price, span.price-product"):
        cls = " ".join(el.get("class", []) or []).lower()
        if "old" in cls or "original" in cls or "riscado" in cls:
            continue
        if "line-through" in (el.get("style") or "").lower():
            continue
        t = el.get_text(" ", strip=True)
        if t:
            out.append(re.sub(r"\s+", " ", t).strip())
    return out


def _pick_price(item, prod):
    """Precio de venta como texto. El snapshot manda; el DOM confirma."""
    dom = _dom_prices(item)
    snap_val = prod.get("price")
    if isinstance(snap_val, (int, float)):
        snap_val = round(float(snap_val), 2)
        for t in dom:                                 # texto del DOM que cuadra
            if _money(t) == snap_val:
                return t
        disp = str(prod.get("price_display") or "").strip()
        return (disp + "€") if disp else "{:.2f}€".format(snap_val).replace(".", ",")
    return dom[0] if dom else ""


def _pick_image(item, prod):
    img = item.select_one("img.product-card-image-365") or item.select_one("img")
    i = ""
    if img:
        i = (img.get("src") or img.get("data-src") or img.get("data-original")
             or img.get("data-lazy") or "")
        if not i:
            ss = img.get("srcset") or img.get("data-srcset") or ""
            if ss:
                i = ss.split(",")[0].strip().split(" ")[0]
    if not i:
        i = str(prod.get("image") or "")
    if i.startswith("//"):
        i = "https:" + i
    elif i and not i.startswith("http"):
        i = urljoin(BASE, i)
    return i


def _pick_name(item, prod):
    el = item.select_one("a.title-product span") or item.select_one("a.title-product")
    n = el.get_text(" ", strip=True) if el else ""
    img = item.select_one("img.product-card-image-365")
    if img:                                           # title/alt traen el nombre entero
        full = (img.get("title") or img.get("alt") or "").strip()
        if len(full) > len(n):
            n = full
    snap = str(prod.get("name") or "").strip()
    if len(snap) > len(n):
        n = snap
    return re.sub(r"\s+", " ", n).strip().rstrip("…").strip()


_CAROUSEL = re.compile(r"splide__slide|swiper-slide|slick-slide|crossselling")


def _scope(soup):
    """Acota al listado: fuera carruseles de cross-selling y de destacados."""
    zones = soup.select("div.typesense-results")
    return zones if zones else [soup]


def _in_carousel(item):
    return item.find_parent(class_=_CAROUSEL) is not None


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out, vistos = [], set()
    for zone in _scope(soup):
        for item in zone.select("article.product-card-365"):
            if _in_carousel(item):
                continue
            prod = _snapshot(item)
            a_el = (item.select_one("a.product-image-link-365[href]")
                    or item.select_one("a.title-product[href]")
                    or item.select_one("a[href]"))
            u = (a_el.get("href") if a_el else "") or str(prod.get("url") or "")
            u = urljoin(base_url or BASE, u) if u else (base_url or BASE)
            n = _pick_name(item, prod)
            p = _pick_price(item, prod)
            ean = _norm_ean(item.get("data-ean") or prod.get("ean") or "")
            if not (n or p) or u in vistos:
                continue
            vistos.add(u)
            row = {"nombre": n, "precio": p, "imagen": _pick_image(item, prod), "url": u}
            if ean:
                row["ean"] = ean
            out.append(row)
    return out


def _page_url(url, n):
    pr = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(pr.query, keep_blank_values=True) if k != "page"]
    q.append(("page", str(n)))
    return urlunparse(pr._replace(query=urlencode(q)))


def _total_pages(html):
    m = re.search(r"of\s*(?:<[^>]+>\s*)*([\d.\s]+?)\s*(?:<[^>]+>\s*)*results", html, re.S)
    if not m:
        return 1
    total = int(re.sub(r"\D", "", m.group(1)) or 0)
    return max(1, min(MAX_PAGES, math.ceil(total / PER_PAGE))) if total else 1


# ---------------------------------------------------------------- contrato KSD
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    n = _total_pages(html)
    return [_page_url(cat_url, i) for i in range(2, n + 1)]


def scrape(url):
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=25)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(u), ensure_ascii=False))
