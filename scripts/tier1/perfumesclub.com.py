# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: perfumesclub.com
"""Perfume's Club perfumesclub.com (motor identico a perfumesclub.be, ya en produccion).

HTML estatico completo con httpx: cada producto es `div.productList` dentro de
`#ajaxPage`, con los datos duplicados en atributos data-* del contenedor.
Precio vigente: `span.newPriceND > strong` (el nodo entero arrastra el
"Desde"/"Da"/"Ab"; el tachado es `span.oldPriceND`). Se descarta
`div.pricePer100` (precio por 100 ml, solo aparece en la ficha).
Imagen: `picture img[src]` -> CDN i1.perfumesclub.* (absoluta, sin lazy-load).
Paginacion acumulativa por `?pagina=N` (pagina=2 devuelve pagina 1 + 2).
Moneda: EUR. El listado NO publica EAN (el gtin13 solo esta en la ficha), asi
que no se emite ninguno.
"""
import json
import re
import sys
from urllib.parse import urljoin, urlparse, urlencode, parse_qsl, urlunparse

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.perfumesclub.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Cache-Control": "no-cache",
}
MAX_PAGINAS = 3
_NUM = re.compile(r"\d[\d.\s]*,\d{2}|\d[\d,\s]*\.\d{2}|\d+")


def _txt(el):
    return el.get_text(" ", strip=True) if el else ""


def _limpia(p):
    # el asterisco del listado aleman es la nota "*Rabatt angewendet"
    # (descuento aplicado), no una advertencia de IVA: fuera.
    return re.sub(r"\s+", " ", p.replace("*", "")).strip()


def _price(item):
    """Importe vigente con su simbolo, sin convertir."""
    for sel in ("span.newPriceND strong", "div.contPrecioNuevo strong"):
        p = _txt(item.select_one(sel))
        if p and any(c.isdigit() for c in p):
            return _limpia(p)
    # fallback: el contenedor entero, quitando el prefijo "Desde/Da/Ab"
    for sel in ("span.newPriceND", "div.contPrecioNuevo"):
        el = item.select_one(sel)
        if not el:
            continue
        clon = BeautifulSoup(str(el), "lxml")
        for basura in clon.select("div.pricePer100, span.pricePer100, span.oldPriceND"):
            basura.decompose()
        p = clon.get_text(" ", strip=True)
        m = _NUM.search(_limpia(p))
        if m:
            return f"{m.group(0).strip()} €"
    dp = (item.get("data-precio") or "").strip()
    return f"{dp} €" if dp and any(c.isdigit() for c in dp) else ""


def _image(item):
    img = item.select_one("picture img") or item.select_one("img")
    src = ""
    if img:
        for at in ("src", "data-src", "data-original", "data-lazy"):
            v = (img.get(at) or "").strip()
            if v and not v.startswith("data:"):
                src = v
                break
        if not src:
            ss = (img.get("srcset") or "").strip()
            if ss:
                src = ss.split(",")[0].strip().split(" ")[0]
    if not src:
        for so in item.select("picture source[srcset]"):
            ss = (so.get("srcset") or "").strip()
            if ss:
                src = ss.split(",")[0].strip().split(" ")[0]
                break
    if src.startswith("//"):
        src = "https:" + src
    elif src and not src.startswith("http"):
        src = urljoin(BASE, src)
    return src


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    scope = soup.select_one("#ajaxPage") or soup
    out, seen = [], set()
    for item in scope.select("div.productList"):
        nombre = (item.get("data-nombre") or "").strip()
        if not nombre:
            nombre = _txt(item.select_one("div.maxLMh4 > em") or item.select_one("div.maxLM > em"))
        marca = (item.get("data-bn") or "").strip()
        if not marca:
            marca = _txt(item.select_one("a.contpInfoBrand div.maxLM"))
        if marca and marca.lower() not in nombre.lower():
            nombre = f"{marca} {nombre}".strip()

        precio = _price(item)

        a_el = (item.select_one("a.imageProductDouble[href]")
                or item.select_one("a.buyProduct[href]")
                or item.select_one("a[href*='/p_']")
                or item.select_one("a[href]"))
        url = urljoin(base_url or BASE, a_el["href"]) if a_el and a_el.get("href") else base_url

        if not (nombre and precio):
            continue
        clave = (nombre, url)
        if clave in seen:
            continue
        seen.add(clave)
        out.append({"nombre": nombre, "precio": precio, "imagen": _image(item), "url": url})
    return out


def _con_pagina(url, n):
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query) if k != "pagina"]
    q.append(("pagina", str(n)))
    return urlunparse(p._replace(query=urlencode(q)))


async def discover_listing_urls(page, cat_url):
    """`?pagina=N` es acumulativa: la ultima pagina ya trae las anteriores."""
    return [_con_pagina(cat_url, n) for n in range(2, MAX_PAGINAS + 1)]


async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
        r = c.get(url)
        r.raise_for_status()
        prods = _parse(r.text, str(r.url))
        if prods and "pagina=" not in url:
            try:
                r2 = c.get(_con_pagina(url, 2))
                if r2.status_code == 200:
                    extra = _parse(r2.text, str(r2.url))
                    if len(extra) > len(prods):
                        prods = extra
            except httpx.HTTPError:
                pass
    return prods


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(u), ensure_ascii=False))
