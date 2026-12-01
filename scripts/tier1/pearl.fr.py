# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: pearl.fr
"""Listados de pearl.fr (tienda propia, no Magento).

Fallo que se corrige (medido el 2026-10-02): el precio del listado salia el
TACHADO. La tarjeta `div.article_bloc` publica dos precios dentro del mismo
`span.price`:
  - `span.price-striked.tooltip-suggested-price` -> "Prix conseille" (PVPR del
    fabricante, 329,90 EUR), que NO es lo que se cobra.
  - `span.price-current` -> el precio de venta, PARTIDO en dos nodos:
    `span.price_whole` ("239") + `span.endPrice_symbol` (",95EUR"). Leyendo solo
    el primero sale "239" y leyendo el span entero cuela ademas el
    `span.discount_arrowed_label` ("-27 %").
Verificado contra ficha: ZX7193 listado 239,95 EUR = ficha 239,95 EUR (JSON-LD
239.95, con "Prix conseille" 249,90); ZX5671 listado 749,95 EUR = ficha 749,95 EUR
(PVPR 1.499,90 en el listado).

Nombre: del JSON-LD `ItemList` (nombre completo, indexado por URL); el `span.title`
de la tarjeta lleva pegada la marca en un hijo.
EAN: NO se emite. El GTIN existe solo en la ficha; el `data-article` de la
tarjeta (TG2936) es la referencia interna de la tienda. `asin` nunca.
Paginacion: `?page=N`.
"""
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.pearl.fr"
MAX_PAGES = 20

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "sec-ch-ua": '"Chromium";v="129", "Not=A?Brand";v="8", "Google Chrome";v="129"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}


def _abs(url, base):
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    return urljoin(base or BASE, url)


def _nombres_jsonld(soup):
    """url -> nombre completo, del ItemList de la categoria."""
    out = {}
    for sc in soup.select('script[type="application/ld+json"]'):
        txt = (sc.string or sc.get_text() or "").strip()
        if '"ItemList"' not in txt:
            continue
        try:
            data = json.loads(txt)
        except ValueError:
            continue
        for el in (data.get("itemListElement") or []):
            u, n = el.get("url"), el.get("name")
            if u and n:
                out[u.split("?")[0].rstrip("/")] = re.sub(r"\s+", " ", n).strip()
    return out


def _precio(item):
    """Precio de VENTA: price_whole + endPrice_symbol, sin el tachado."""
    cur = item.select_one(".price-current")
    if cur is None:
        return ""
    entero = cur.select_one(".price_whole")
    fin = cur.select_one(".endPrice_symbol")
    if entero is not None and fin is not None:
        txt = entero.get_text(strip=True).rstrip(",.") + fin.get_text(strip=True)
        txt = re.sub(r"\s+", " ", txt.replace(" ", " ")).strip()
        if re.search(r"\d", txt):
            return txt
    # Respaldo: texto del price-current quitando el badge de descuento.
    for junk in cur.select(".discount_arrowed_label, .price-striked, script, style"):
        junk.decompose()
    txt = re.sub(r"\s+", " ", cur.get_text(" ", strip=True).replace(" ", " ")).strip()
    m = re.search(r"\d[\d\s.]*,\d{2}\s*€|\d[\d\s.]*\s*€", txt)
    return m.group(0).strip() if m else ""


def _nombre(item, nombres, url):
    clave = url.split("?")[0].rstrip("/")
    if clave in nombres:
        return nombres[clave]
    t = item.select_one(".info_container .title") or item.select_one(".title")
    if t is None:
        return ""
    import copy
    node = copy.copy(t)
    for junk in node.select(".brand_name"):
        junk.decompose()
    return re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()


def _imagen(item, base):
    for img in item.select(".image_container img, img"):
        for attr in ("data-src", "data-original", "src"):
            v = (img.get(attr) or "").strip()
            if v and not v.startswith("data:") and "placeholder" not in v.lower():
                return _abs(v, base)
    return ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    base = base_url or BASE
    nombres = _nombres_jsonld(soup)
    out, vistos = [], set()
    for item in soup.select("div.article_bloc"):
        a = item.select_one('a[href*="/article/"]') or item.select_one("a[href]")
        if a is None:
            continue
        url = _abs(a.get("href") or "", base)
        if "/article/" not in url:
            continue
        precio = _precio(item)
        nombre = _nombre(item, nombres, url)
        if not (nombre and precio):
            continue
        if url in vistos:
            continue
        vistos.add(url)
        out.append({"nombre": nombre, "precio": precio,
                    "imagen": _imagen(item, base), "url": url})
    return out


def _page_urls(html, cat_url):
    soup = BeautifulSoup(html, "lxml")
    nums = set()
    for a in soup.select("a[href]"):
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
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/famille/informatique_1"
    print(json.dumps(scrape(target), ensure_ascii=False))
