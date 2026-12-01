# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: sportfiskeprylar.se
"""Scraper de sportfiskeprylar.se (tienda sueca de pesca deportiva).

HTML estatico servido completo por httpx (Cloudflare delante pero sin reto).
Nota: sportfiskeprylar.se NO redirige a sportfishtackle.com; son dos webs
distintas que comparten plataforma (Abicart/APE, markup "PT_Wrapper").
Listado: div.PT_Wrapper.product  ·  nombre: div.product__title > a
Precio actual: div.product__price--regular (el --campaign es el tachado).
Extras: el div.lipscore-rating-small lleva data-ls-product-id / data-ls-gtin.
Paginacion por querystring ?page=N.
"""
import json
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qs

import httpx
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "sv-SE,sv;q=0.9,en;q=0.8",
}
BASE = "https://www.sportfiskeprylar.se"


def _txt(el):
    return el.get_text(" ", strip=True) if el else ""


def _abs(src, base_url=BASE):
    if not src:
        return ""
    if src.startswith("//"):
        return "https:" + src
    if src.startswith("http"):
        return src
    return urljoin(base_url or BASE, src)


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out = []
    seen = set()
    for item in soup.select("div.PT_Wrapper"):
        n_el = item.select_one("div.product__title > a") or item.select_one("div.product__title a")
        p_el = item.select_one("div.product__price--regular")
        if not p_el:
            p_el = item.select_one("div.product__price--campaign") or item.select_one("div.product__price")
        n = _txt(n_el)
        p = _txt(p_el)
        if not n or not p:
            continue

        img_el = item.select_one("div.product__img--container img") or item.select_one("img")
        i = ""
        if img_el:
            i = (img_el.get("src") or img_el.get("data-src")
                 or img_el.get("data-original") or img_el.get("data-lazy") or "")
            if i.startswith("data:"):
                i = img_el.get("data-src") or ""
        i = _abs(i, base_url)

        a_el = n_el if (n_el and n_el.get("href")) else item.select_one("a.link--overlay[href]")
        if not a_el:
            a_el = item.select_one("a[href]")
        u = urljoin(base_url, a_el["href"]) if (a_el and a_el.get("href")) else base_url

        asin, ean = "", ""
        ls = item.select_one("[data-ls-product-id], [data-ls-gtin]")
        if ls:
            asin = (ls.get("data-ls-product-id") or "").strip()
            ean = (ls.get("data-ls-gtin") or "").strip()
        if not ean:
            m = re.search(r"\b(\d{13})\b", item.get("id", "") or "")
            ean = m.group(1) if m else ""
        if not asin:
            lager = item.select_one("[id^='PT_Ikon_Lager_']")
            if lager:
                asin = re.sub(r"^PT_Ikon_Lager_\d+", "", lager.get("id", ""))

        if u in seen:
            continue
        seen.add(u)
        out.append({"nombre": n, "precio": p, "imagen": i, "url": u,
                    "asin": asin, "ean": ean})
    return out


def _page_urls(html, cat_url, limit=40):
    """URLs de las paginas siguientes del listado (?page=N)."""
    soup = BeautifulSoup(html, "lxml")
    pages = {}
    for a in soup.select("a[href*='page=']"):
        full = urljoin(cat_url, a["href"])
        qs = parse_qs(urlparse(full).query)
        try:
            n = int(qs.get("page", ["0"])[0])
        except ValueError:
            continue
        if n >= 2:
            pages[n] = full.split("#")[0]
    return [pages[k] for k in sorted(pages)][:limit]


# ---------- puntos de entrada ----------

async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _page_urls(html, cat_url or page.url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(url), ensure_ascii=False))
