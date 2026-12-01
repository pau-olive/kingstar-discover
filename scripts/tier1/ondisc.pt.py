# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: ondisc.pt
# PrestaShop (tema Leo) + mod_pagespeed. HTML estatico, httpx basta.
# Notas de auditoria:
#  - precio de venta = span.price ; el tachado es span.regular-price (clases distintas)
#  - el h3 del listado viene TRUNCADO con "..." desde el servidor -> nombre completo
#    en el JSON-LD ItemList (el atributo alt de la imagen no es fiable: a veces es "2")
#  - imagen buena en data-full-size-image-url (src viene reescrito por pagespeed)
#  - el id de la URL es id_product de PrestaShop, NO un ASIN -> no se emite asin
#  - ean = los 13 digitos finales de la URL, solo si el digito de control es valido
import html as _html
import json
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qs, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "pt-PT,pt;q=0.9",
}
BASE = "https://ondisc.pt"


def _valid_gtin13(code):
    if not code or len(code) != 13 or not code.isdigit():
        return False
    s = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(code[:12]))
    return (10 - s % 10) % 10 == int(code[12])


def _ean_from(item, url):
    for attr in ("data-ean", "data-ean13", "data-gtin", "data-gtin13", "data-barcode"):
        v = (item.get(attr) or "").strip()
        if _valid_gtin13(v):
            return v
    for m in re.finditer(r"(\d{13})", urlparse(url).path):
        if _valid_gtin13(m.group(1)):
            return m.group(1)
    return ""


def _itemlist_names(soup):
    """Nombres completos del JSON-LD ItemList, indexados por URL y por posicion."""
    by_url, by_pos = {}, {}
    for sc in soup.select('script[type="application/ld+json"]'):
        raw = sc.string or sc.get_text() or ""
        if "ItemList" not in raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        blocks = data if isinstance(data, list) else [data]
        for blk in blocks:
            if not isinstance(blk, dict) or blk.get("@type") != "ItemList":
                continue
            for el in blk.get("itemListElement") or []:
                if not isinstance(el, dict):
                    continue
                name = _html.unescape(str(el.get("name") or "")).strip()
                if not name:
                    continue
                u = el.get("url") or ""
                if isinstance(u, dict):
                    u = u.get("@id") or u.get("url") or ""
                if u:
                    by_url[urlparse(str(u)).path] = name
                try:
                    by_pos[int(el.get("position"))] = name
                except (TypeError, ValueError):
                    pass
    return by_url, by_pos


def _clean(txt):
    return re.sub(r"\s+", " ", (txt or "").replace("\xa0", " ")).strip()


def _parse(html_text, base_url):
    soup = BeautifulSoup(html_text, "lxml")
    # scope: solo el listado, fuera carruseles de cross-sell / vistos recientemente
    scope = soup.select_one("#js-product-list") or soup.select_one("div.products") or soup
    ld_url, ld_pos = _itemlist_names(soup)

    out = []
    for idx, item in enumerate(scope.select("div.thumbnail-container")):
        a_el = item.select_one("h3.product-title a[href]") or item.select_one("a.product-thumbnail[href]") \
            or item.select_one("a[href]")
        u = urljoin(base_url or BASE, a_el["href"]) if a_el else (base_url or BASE)

        # --- nombre: JSON-LD (completo) > h3 (puede venir truncado) > alt de la imagen
        n = ld_url.get(urlparse(u).path, "")
        if not n:
            n = ld_pos.get(idx, "")
        h3 = item.select_one("h3.product-title a") or item.select_one("h3.product-title") or item.select_one("h3")
        h3_txt = _clean(h3.get_text(" ", strip=True)) if h3 else ""
        if not n or (n.endswith("...") and h3_txt and not h3_txt.endswith("...")):
            n = h3_txt or n
        if (not n or n.endswith("...")):
            img = item.select_one("a.product-thumbnail img")
            alt = _clean(img.get("alt")) if img else ""
            if len(alt) > len(n or "") and not alt.isdigit():
                n = alt

        # --- precio de venta: span.price (NO .regular-price, que es el tachado)
        box = item.select_one("div.product-price-and-shipping") or item
        p_el = None
        for cand in box.select("span.price, span.current-price, span[itemprop='price']"):
            cls = cand.get("class") or []
            if any(c in ("regular-price", "old-price", "product-discount") for c in cls):
                continue
            if cand.find_parent(class_=re.compile(r"regular-price|product-discount")):
                continue
            p_el = cand
            break
        p = _clean(p_el.get_text(" ", strip=True)) if p_el else ""
        if not p:
            meta = box.select_one("meta[itemprop='price'][content]")
            if meta:
                p = meta["content"].strip()

        # --- imagen: full-size (sin reescritura de pagespeed) > src > lazyload
        i = ""
        img = item.select_one("a.product-thumbnail img") or item.select_one("div.product-image img")
        if img:
            i = (img.get("data-full-size-image-url") or img.get("data-src")
                 or img.get("data-original") or img.get("src") or "")
            if not i:
                ss = img.get("srcset") or ""
                if ss:
                    i = ss.split(",")[0].strip().split(" ")[0]
            if i.startswith("//"):
                i = "https:" + i
            elif i and not i.startswith("http"):
                i = urljoin(BASE, i)

        ean = _ean_from(item, u)

        if n or p:
            prod = {"nombre": n, "precio": p, "imagen": i, "url": u}
            if ean:
                prod["ean"] = ean
            out.append(prod)
    return out


def _page_urls(html_text, cat_url):
    soup = BeautifulSoup(html_text, "lxml")
    urls, seen = [], set()
    for a in soup.select("nav.pagination a[href], div.pagination a[href]"):
        href = a.get("href") or ""
        if "page=" not in href:
            continue
        u = urljoin(cat_url, href)
        if u not in seen and u != cat_url:
            seen.add(u)
            urls.append(u)
    if not urls:
        tot = soup.select_one(".total-products")
        n = re.search(r"(\d+)", tot.get_text() if tot else "")
        shown = len(soup.select("#js-product-list div.thumbnail-container"))
        if n and shown:
            pages = -(-int(n.group(1)) // shown)
            pr = urlparse(cat_url)
            for i in range(2, min(pages, 20) + 1):
                q = parse_qs(pr.query)
                q["page"] = [str(i)]
                urls.append(urlunparse(pr._replace(query=urlencode(q, doseq=True))))
    return urls[:19]


async def extract_products(page):
    html_text = await page.content()
    return _parse(html_text, page.url)


async def discover_listing_urls(page, cat_url):
    html_text = await page.content()
    return [cat_url] + _page_urls(html_text, cat_url)


def scrape(url):
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=25)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(url), ensure_ascii=False))
