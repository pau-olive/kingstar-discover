# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: sportfishtackle.com
"""Scraper de sportfishtackle.com (tienda internacional de pesca deportiva, EUR).

Tienda hermana de sportfiskeprylar.se: misma plataforma (Abicart/APE, markup
"PT_Wrapper") y mismo parser, pero dominio y moneda distintos (EUR vs SEK).
NO hay redireccion entre ambas; son dos tiendas independientes.
El servidor fija SPRAK=EN y VALUTA=EUR por dominio, sin necesidad de cookies.

Listado (scope acotado): div.PT_Wrapper_All.PT_artgrp  ->  div.PT_Wrapper.product
  - se descartan los div.PT_Topoffer (vacios, marcador de APE)
  - se descartan los carruseles de cross-sell / variantes
    (.ace_slider, .variation_slider, div.PT_Wrapper_all) que en la home y en las
    fichas usan el mismo markup de producto.
Nombre : div.product__title > a  (completo, sin truncar; se contrasta con
         data-ls-product-name del widget lipscore y se usa el mas largo).
Precio : div.product__price--regular  = PRECIO DE VENTA REAL.
         div.product__price--campaign = precio TACHADO anterior (nombres al reves
         de lo esperable). Verificado en ficha: shimano-cardiff-folletta-50ss
         muestra PrisORD=10.90 (tachado) y PrisREA=7.80, y el listado da
         --regular=7.80 / --campaign=10.90.
         Los multivariante llevan prefijo "fr." (= from/desde); lo limpia
         normalize_json.
Imagen : div.product__img--container img (src real, sin placeholder aunque use
         loading="lazy"); respaldo data-ls-image-url (absoluta, tamano grande).
ean    : solo si data-ls-gtin trae un GTIN valido con digito de control correcto.
         NO se emite asin: data-ls-product-id es el codigo interno de la tienda
         ("Zalt17r", "1531904r"...), no un ASIN de Amazon.
Paginacion: ?page=N real (page 2 no solapa con page 1); discover_listing_urls
         lee los enlaces que trae el propio HTML, no el sitemap (ojo: el
         /sitemap.xml de este dominio devuelve las URLs de sportfiskeprylar.se).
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
    "Accept-Language": "en-US,en;q=0.9",
}
BASE = "https://www.sportfishtackle.com"

# contenedores de carrusel: mismo markup de producto, pero NO son de la categoria
_CAROUSEL_CLASSES = ("ace_slider", "variation_slider", "ace_slider_product_wrapper",
                     "PT_Wrapper_all", "pt_variation_slider_wrap")


def _txt(el):
    return el.get_text(" ", strip=True) if el else ""


def _abs(src, base_url=BASE):
    if not src:
        return ""
    src = src.strip()
    if src.startswith("//"):
        return "https:" + src
    if src.startswith("http"):
        return src
    return urljoin(base_url or BASE, src)


def _valid_gtin(code):
    """True si code es un GTIN-8/12/13/14 con digito de control correcto."""
    code = re.sub(r"\D", "", code or "")
    if len(code) not in (8, 12, 13, 14):
        return False
    digits = [int(c) for c in code]
    check = digits[-1]
    body = digits[:-1][::-1]
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(body))
    return (10 - total % 10) % 10 == check


def _ean(code):
    """Devuelve el GTIN-13 normalizado, o "" si no es un GTIN de verdad."""
    code = re.sub(r"\D", "", code or "")
    if not _valid_gtin(code):
        return ""
    if len(code) in (8, 12):
        code = code.zfill(13)
    return code if len(code) == 13 else ""


def _in_carousel(item, scope):
    node = item.parent
    while node is not None and node is not scope:
        classes = node.get("class") or []
        if any(c in _CAROUSEL_CLASSES for c in classes):
            return True
        node = node.parent
    return False


def _scope(soup):
    for sel in ("div.PT_Wrapper_All.PT_artgrp", "div.PT_Wrapper_All",
                "div.ArticleColumns", "main.page--width"):
        node = soup.select_one(sel)
        if node and node.select_one("div.PT_Wrapper"):
            return node
    return soup


def _first_src(img):
    if not img:
        return ""
    for attr in ("src", "data-src", "data-original", "data-lazy",
                 "data-full-size-image-url"):
        val = (img.get(attr) or "").strip()
        if val and not val.startswith("data:"):
            return val
    srcset = (img.get("srcset") or img.get("data-srcset") or "").strip()
    if srcset:
        cand = srcset.split(",")[-1].strip().split(" ")[0]
        if cand and not cand.startswith("data:"):
            return cand
    return ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    scope = _scope(soup)
    out = []
    seen = set()
    for item in scope.select("div.PT_Wrapper"):
        classes = item.get("class") or []
        if "PT_Topoffer" in classes:
            continue
        if _in_carousel(item, scope):
            continue

        ls = item.select_one(".lipscore-rating-small, [data-ls-product-name], [data-ls-gtin]")

        n_el = item.select_one("div.product__title > a") or item.select_one("div.product__title a")
        n = _txt(n_el)
        if ls:
            full = (ls.get("data-ls-product-name") or "").strip()
            # el listado no trunca, pero si lo hiciera ("...") gana el nombre completo
            if full and (not n or len(full) > len(n) or n.rstrip(". ").rstrip("…") != n):
                n = full

        # --regular es el precio de venta; --campaign es el tachado anterior
        p_el = item.select_one("div.product__price--regular")
        if not p_el:
            p_el = (item.select_one("div.product__price--campaign")
                    or item.select_one("div.product__price"))
        p = _txt(p_el)
        if not p and ls:
            p = (ls.get("data-ls-price") or "").strip()

        if not n or not p:
            continue

        img_el = (item.select_one("div.product__img--container img")
                  or item.select_one("img"))
        i = _abs(_first_src(img_el), base_url)
        if not i and ls:
            i = _abs((ls.get("data-ls-image-url") or ""), base_url)

        a_el = n_el if (n_el and n_el.get("href")) else item.select_one("a.link--overlay[href]")
        if not a_el:
            a_el = item.select_one("a[href]")
        u = urljoin(base_url or BASE, a_el["href"]) if (a_el and a_el.get("href")) else base_url

        ean = _ean(ls.get("data-ls-gtin")) if ls else ""

        if u in seen:
            continue
        seen.add(u)
        prod = {"nombre": n, "precio": p, "imagen": i, "url": u}
        if ean:
            prod["ean"] = ean
        out.append(prod)
    return out


def _page_urls(html, cat_url, limit=40):
    """URLs de las paginas siguientes del listado (?page=N), leidas del HTML."""
    soup = BeautifulSoup(html, "lxml")
    pages = {}
    for a in soup.select("a[href*='page=']"):
        full = urljoin(cat_url or BASE, a["href"])
        if urlparse(full).netloc != urlparse(cat_url or BASE).netloc:
            continue
        qs = parse_qs(urlparse(full).query)
        try:
            n = int(qs.get("page", ["0"])[0])
        except ValueError:
            continue
        if n >= 2:
            pages[n] = full.split("#")[0]
    return [pages[k] for k in sorted(pages)][:limit]


# ---------- puntos de entrada del contrato KSD ----------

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
