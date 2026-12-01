# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: allesfuerzuhause.de
"""Scraper de allesfuerzuhause.de (EURONICS XXL, plataforma "CS Designer 2").

HTML estatico completo con httpx, sin anti-bot. Dominio canonico SIN www
(www.allesfuerzuhause.de -> 301 al apex).

Tarjeta de producto: div.ep-prev, dentro del contenedor del listado
#product-grid (ojo: div.product-text, el selector del registry, es solo el
bloque de texto de marketing dentro de la tarjeta, no la tarjeta).

Precio: hay cuatro numeros por tarjeta y solo uno es el de venta:
  .product-price--original  -> PVP tachado          (1.699,00 EUR)
  .product-price--sale      -> el AHORRO, no un precio (1.100,00 EUR)
  .product-price--sale-percent -> % descuento       (64%)
  .product-price--final     -> precio de venta real (599,00 EUR)  <-- este
Verificado contra la ficha /product/samsung-gq55qn85fau-5278442/ cuyo JSON-LD
declara offers.price = 599.00. Equivalente en la tarjeta: el primer
strong.ep-prev--price__price (se usa como respaldo).

Imagen: src relativo tipo "WD_GetRenditeImage.ashx?...&wd_pk=..." que resuelve
contra el <base href="https://allesfuerzuhause.de/"> de la pagina, NO contra la
ruta de la categoria. Cada tarjeta trae su wd_pk propio (no hay placeholder).

EAN/ASIN: el listado no publica gtin ni ean (el 5278442 de los ids internos es
el SKU de la tienda, no un EAN) -> no se emiten.

Paginacion real: ?comID=l15$c1$c3$c1&pix=N con N 0-based (pix=1 = pagina 2);
comprobado que la pagina 2 devuelve 16 productos sin solape con la 1.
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
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
}
BASE = "https://allesfuerzuhause.de"


def _txt(el):
    return el.get_text(" ", strip=True) if el else ""


def _abs(src, base_url):
    if not src:
        return ""
    src = src.strip()
    if src.startswith("//"):
        return "https:" + src
    if src.startswith("http"):
        return src
    return urljoin(base_url or BASE, src.lstrip("./"))


def _listado(soup):
    """Tarjetas del listado, acotadas al grid para no colar cross-sell."""
    for sel in ("#product-grid .ep-prev", "div.grid-ep .ep-prev", "div.ep-prev"):
        items = soup.select(sel)
        if items:
            return items
    return []


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    # las src relativas de las imagenes cuelgan del <base href>, no de la ruta
    base_el = soup.select_one("base[href]")
    img_base = _abs(base_el["href"], base_url) if base_el else (base_url or BASE)

    out, seen = [], set()
    for item in _listado(soup):
        a_el = (item.select_one("h3.ep-prev__title a[href]")
                or item.select_one(".ep-prev__title a[href]")
                or item.select_one("figure.ep-prev__img a[href]")
                or item.select_one("a[href*='/product/']"))

        n_el = item.select_one("h3.ep-prev__title") or item.select_one(".ep-prev__title")
        n = _txt(n_el)
        if a_el and a_el.get("title") and len(a_el["title"].strip()) > len(n):
            n = a_el["title"].strip()          # nombre completo del atributo title

        p_el = (item.select_one(".product-price--final")
                or item.select_one("strong.ep-prev--price__price")
                or item.select_one(".ep-prev--price__price"))
        p = _txt(p_el)
        if not n or not p:
            continue

        img_el = item.select_one("figure.ep-prev__img img") or item.select_one("img")
        i = ""
        if img_el:
            i = (img_el.get("src") or img_el.get("data-src")
                 or img_el.get("data-original") or "")
            if i.startswith("data:"):
                i = img_el.get("data-src") or ""
            if not i:
                ss = img_el.get("srcset") or ""
                if ss:
                    i = ss.split(",")[0].strip().split(" ")[0]
        i = _abs(i, img_base)

        u = urljoin(base_url or BASE, a_el["href"]) if a_el else (base_url or BASE)
        u = u.split("#")[0]
        if u in seen:
            continue
        seen.add(u)
        out.append({"nombre": n, "precio": p, "imagen": i, "url": u})
    return out


def _page_urls(html, cat_url, limit=40):
    """URLs de las paginas siguientes del listado (?comID=...&pix=N)."""
    soup = BeautifulSoup(html, "lxml")
    com_id, max_pix = "", 0
    for a in soup.select("nav.pagination-outer a[href], ul.pagination a[href]"):
        full = urljoin(cat_url or BASE, a["href"])
        qs = parse_qs(urlparse(full).query)
        if "pix" not in qs:
            continue
        try:
            n = int(qs["pix"][0])
        except ValueError:
            continue
        com_id = com_id or (qs.get("comID", [""])[0])
        max_pix = max(max_pix, n)
    if not com_id or max_pix < 1:
        return []
    sep = "&" if "?" in (cat_url or "") else "?"
    base = (cat_url or BASE).split("#")[0]
    return ["%s%scomID=%s&pix=%d" % (base, sep, com_id, n)
            for n in range(1, min(max_pix, limit) + 1)]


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
