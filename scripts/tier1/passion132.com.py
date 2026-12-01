# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: passion132.com
# PrestaShop 1.7 (classic/passion-child theme), HTML estatico, multi-idioma /fr /nl /gb.
# Listado: article.product-miniature > div.thumbnail-container. Paginacion ?page=N.
# El EAN13 va al final del slug del producto y el id interno al principio.
import json
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qs, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.passion132.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "fr-BE,fr;q=0.9,nl;q=0.8,en;q=0.7",
}

_EAN_RE = re.compile(r"-(\d{12,14})\.html(?:[?#]|$)")
_PID_RE = re.compile(r"/(\d{3,})-[^/]*\.html")


def _clean(txt):
    return re.sub(r"\s+", " ", txt or "").strip()


def _ids(item, url):
    pid = ""
    el = item.select_one("input.product_page_product_id, input[name='id_product']")
    if el and el.get("value"):
        pid = str(el["value"]).strip()
    if not pid:
        for attr in ("data-id-product", "data-id_product", "data-product-id"):
            node = item if item.get(attr) else item.find(attrs={attr: True})
            if node and node.get(attr):
                pid = str(node.get(attr)).strip()
                break
    if not pid:
        m = _PID_RE.search(url)
        if m:
            pid = m.group(1)
    ean = ""
    m = _EAN_RE.search(url)
    if m:
        ean = m.group(1)
    return pid, ean


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out = []
    seen = set()
    items = soup.select("article.product-miniature div.thumbnail-container") \
        or soup.select("div.thumbnail-container") \
        or soup.select("article.product-miniature")
    for item in items:
        n_el = item.select_one("h2.h3.product-title > a") \
            or item.select_one("h2.h3 > a") \
            or item.select_one(".product-title a")
        p_el = item.select_one(".product-price-and-shipping span.price") \
            or item.select_one("span.price")
        i_el = item.select_one("a.thumbnail img") or item.select_one("img")
        a_el = item.select_one("a.thumbnail[href]") or (n_el if n_el and n_el.get("href") else None) \
            or item.select_one("a[href]")

        nombre = _clean(n_el.get_text()) if n_el else ""
        precio = _clean(p_el.get_text()) if p_el else ""
        imagen = ""
        if i_el:
            imagen = i_el.get("data-full-size-image-url") or i_el.get("src") \
                or i_el.get("data-src") or ""
            if imagen.startswith("//"):
                imagen = "https:" + imagen
            elif imagen and not imagen.startswith("http"):
                imagen = urljoin(BASE, imagen)
        url = urljoin(base_url or BASE, a_el["href"]) if a_el and a_el.get("href") else (base_url or BASE)

        if not (nombre or precio):
            continue
        if url in seen:
            continue
        seen.add(url)
        pid, ean = _ids(item, url)
        prod = {"nombre": nombre, "precio": precio, "imagen": imagen, "url": url}
        if ean:
            prod["ean"] = ean
        if pid:
            prod["asin"] = pid
        out.append(prod)
    return out


def _page_url(cat_url, n):
    parts = urlparse(cat_url)
    qs = parse_qs(parts.query)
    qs["page"] = [str(n)]
    return urlunparse(parts._replace(query=urlencode(qs, doseq=True)))


async def discover_listing_urls(page, cat_url):
    """URLs de las paginas siguientes del listado (PrestaShop ?page=N)."""
    try:
        html = await page.content()
    except Exception:
        html = ""
    return _listing_urls(html, cat_url)


def _listing_urls(html, cat_url):
    urls = []
    last = 1
    if html:
        soup = BeautifulSoup(html, "lxml")
        for a in soup.select(".pagination a[href], nav.pagination a[href]"):
            m = re.search(r"[?&]page=(\d+)", a.get("href", ""))
            if m:
                last = max(last, int(m.group(1)))
    last = min(last, 20)
    for n in range(2, last + 1):
        urls.append(_page_url(cat_url, n))
    return urls


async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/fr/1437-avions"
    print(json.dumps(scrape(target), ensure_ascii=False))
