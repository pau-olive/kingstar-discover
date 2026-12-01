# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: gomibo.it
"""Listados de gomibo.it (React con SSR).

Fallo que se corrige (medido el 2026-10-02): el precio del listado salia
troceado (7,0 cuando la ficha cobra 1.007,00). El importe del listado se escribe
sin separador de millares ("1135,00 €") y, en las tarjetas con outlet, conviven
DOS numeros:
  - `span.price` -> precio de venta del articulo nuevo (el que se cobra),
  - `.outlet-offer-link__price` -> "Outlet da 915,00 €", que es el precio de
    OTRO articulo (el reacondicionado) y siempre es menor.
El importe completo se lee del `aria-label` del propio nodo de precio
("Prezzo: 1135,00 €"), que es la etiqueta de accesibilidad y nunca viene partida;
el texto visible se usa como respaldo. El resultado se reformatea con separador
de millares, como lo escribe la ficha.
Verificado contra ficha: Samsung Galaxy S26 Ultra 512GB Nero listado 1.135,00 €
= ficha 1.135,00 € (JSON-LD price 1135); Samsung Galaxy A17 5G 128GB Nero listado
200,00 € = ficha 200,00 € (JSON-LD price 200), con "Outlet da 192,00 €" en la
tarjeta que se descarta por ser otro articulo.

EAN: el listado NO lo publica (el GTIN solo esta en el JSON-LD de la ficha). No
se emite `ean` ni, en ningun caso, `asin`.
Paginacion: `?page=N`, leida del paginador `.pagination__pagination-item`.
"""
import copy
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.gomibo.it"
MAX_PAGES = 20

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "sec-ch-ua": '"Chromium";v="129", "Not=A?Brand";v="8", "Google Chrome";v="129"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

ITEM_SEL = ".grid-hardware-offer-item, .offers-container__item"


def _fmt(v):
    s = f"{v:,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")
    return f"{s} €"


def _num(txt):
    m = re.search(r"\d[\d.\s]*,\d{1,2}|\d[\d,\s]*\.\d{1,2}|\d+", str(txt or ""))
    if not m:
        return None
    raw = m.group(0).replace(" ", "").replace(" ", "")
    if "," in raw and "." in raw:
        raw = raw.replace(".", "") if raw.rfind(",") > raw.rfind(".") else raw.replace(",", "")
    raw = raw.replace(",", ".")
    try:
        return float(raw)
    except ValueError:
        return None


def _abs(url, base):
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    return urljoin(base or BASE, url)


def _precio(item):
    """Precio de venta del articulo nuevo. El 'Outlet da' queda fuera."""
    zona = item.select_one(".hardware-offer-pricing") or item.select_one(".price-information")
    if zona is None:
        return ""
    node = copy.copy(zona)
    for junk in node.select(".outlet-offer-link__price, .pricing-details, del, s, svg"):
        junk.decompose()
    el = node.select_one("span.price") or node
    bruto = (el.get("aria-label") or "") if el.name == "span" else ""
    if not re.search(r"\d", bruto):
        bruto = el.get_text(" ", strip=True)
    bruto = bruto.replace(" ", " ")
    v = _num(re.sub(r"^\s*Prezzo\s*:\s*", "", bruto, flags=re.I))
    if v is None:
        return ""
    return _fmt(v)


def _imagen(item, base):
    for img in item.select(".offer-item-hero__image-wrapper img, img.image, img"):
        for attr in ("src", "data-src", "srcset"):
            v = (img.get(attr) or "").strip().split(",")[0].split(" ")[0]
            if v and not v.startswith("data:"):
                return _abs(v, base)
    return ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    base = base_url or BASE
    out, vistos = [], set()
    for item in soup.select(ITEM_SEL):
        t = item.select_one(".offer-item-title a[href]") or \
            item.select_one("a.offer-item-hero__link[href]")
        if t is None:
            continue
        url = _abs(t.get("href") or "", base)
        nombre = re.sub(r"\s+", " ", t.get_text(" ", strip=True)).strip()
        if not nombre:
            img = item.select_one("img[alt]")
            nombre = (img.get("alt") or "").strip() if img is not None else ""
        precio = _precio(item)
        if not (nombre and precio) or url in vistos:
            continue
        vistos.add(url)
        out.append({"nombre": nombre, "precio": precio,
                    "imagen": _imagen(item, base), "url": url})
    return out


def _page_urls(html, cat_url):
    soup = BeautifulSoup(html, "lxml")
    nums = set()
    for a in soup.select('.pagination__pagination-item, .product-grid-pagination a[href]'):
        m = re.search(r"[?&]page=(\d+)", a.get("href") or "")
        if m:
            nums.add(int(m.group(1)))
    if not nums:
        return []
    last = min(max(nums), MAX_PAGES)
    parts = urlsplit(cat_url)
    urls = []
    for n in range(2, last + 1):
        q = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"] + [("page", str(n))]
        urls.append(urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), "")))
    return urls


async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    try:
        html = await page.content()
    except Exception:
        html = ""
    if not html:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
            html = c.get(cat_url).text
    return [cat_url] + _page_urls(html, cat_url or page.url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/it/telefono/samsung"
    print(json.dumps(scrape(target), ensure_ascii=False))
