# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: apohealth.de
# sel_container: li.productgrid--item
# notas: Shopify (tema Impulse/Flex). El precio de venta es div.price__current
#        ([data-price-container]); price__compare-at es el AVP/PVP tachado
#        ("Ursprünglicher Preis") y NO debe emitirse. Paginación real por ?page=N.
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
           "Accept-Language": "de-DE,de;q=0.9"}
BASE = "https://www.apohealth.de"

# Contenedores del listado, de más específico a más laxo: evita que entren
# productos de carruseles de recomendados fuera de la cuadrícula de la categoría.
_SCOPES = ("div.collection--section ul.productgrid--items",
           "ul.productgrid--items",
           "div.productgrid--outer")


def _clean(el):
    """Texto de un nodo quitando las etiquetas de lector de pantalla."""
    if el is None:
        return ""
    el = el.__copy__()
    for junk in el.select("span.visually-hidden, .visually-hidden"):
        junk.decompose()
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()


def _price(item):
    """Precio de VENTA. price__current / [data-price-container] es el vigente;
    price__compare-at ("Ursprünglicher Preis") es el tachado -> se ignora."""
    for sel in ("div.price__current[data-price-container]",
                "div.price__current",
                "[data-price-container]"):
        el = item.select_one(sel)
        if el is None:
            continue
        txt = _clean(el)
        if txt:
            # rangos "€ 9,76 - € 12,00" -> primer importe
            m = re.search(r"[€$£]?\s*\d[\d.,\s]*\s*[€$£]?", txt)
            return (m.group(0).strip() if m else txt)[:40]
    # último recurso: nunca el compare-at
    el = item.select_one("span.money[data-price]")
    return _clean(el)[:40]


def _image(item):
    for sel in ("img.productitem--image-primary",
                "figure.productitem--image img",
                "img"):
        for img in item.select(sel):
            src = (img.get("src") or "").strip()
            if not src or src.startswith("data:"):
                tpl = (img.get("data-rimg-template") or "").strip()
                src = tpl.replace("{size}", "512x512") if tpl else ""
            if src and not src.startswith("data:"):
                if src.startswith("//"):
                    src = "https:" + src
                return urljoin(BASE, src)
    return ""


def _items(soup):
    for scope in _SCOPES:
        root = soup.select_one(scope)
        if root is not None:
            found = root.select("li.productgrid--item")
            if found:
                return found
    return soup.select("li.productgrid--item")


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out, vistos = [], set()
    for item in _items(soup):
        n_el = item.select_one("h2.productitem--title a, h2.productitem--title, "
                               ".productitem--title a, .productitem--title")
        nombre = _clean(n_el)
        if not nombre:
            img = item.select_one("img.productitem--image-primary[alt]")
            nombre = (img.get("alt") or "").strip() if img else ""
        precio = _price(item)
        a_el = (item.select_one("a.productitem--image-link[href]")
                or item.select_one('a[href*="/products/"]'))
        url = urljoin(base_url or BASE, a_el["href"]) if a_el else (base_url or BASE)
        if nombre and precio and url not in vistos:
            vistos.add(url)
            out.append({"nombre": nombre, "precio": precio,
                        "imagen": _image(item), "url": url})
    return out


def _page_urls(html, cat_url):
    """URLs de las páginas siguientes (?page=N); la web pagina de verdad."""
    soup = BeautifulSoup(html, "lxml")
    nums = set()
    for a in soup.select('a[href*="page="]'):
        q = dict(parse_qsl(urlsplit(urljoin(cat_url, a["href"])).query))
        if q.get("page", "").isdigit():
            nums.add(int(q["page"]))
    if not nums:
        return []
    parts = urlsplit(cat_url)
    base_q = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"]
    out = []
    for n in sorted(nums):
        if n < 2:
            continue
        q = urlencode(base_q + [("page", str(n))])
        out.append(urlunsplit((parts.scheme, parts.netloc, parts.path, q, "")))
    return out


async def extract_products(page):          # lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _page_urls(html, cat_url or page.url)


def scrape(url):                           # para probar y standalone
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=25)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else BASE + "/collections/mittel-gegen-schmerzen"
    print(json.dumps(scrape(url), ensure_ascii=False))
