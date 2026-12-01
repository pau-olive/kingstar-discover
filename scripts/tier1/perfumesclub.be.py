# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: perfumesclub.be
"""Perfume's Club Belgica (perfumesclub.be).

HTML estatico servido completo por httpx: cada producto es un `div.productList`
con los datos tambien duplicados en atributos data-* del propio contenedor.
El precio vigente va en `span.newPriceND > strong` (el tachado es `span.oldPriceND`).
"""
import json
import sys
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.perfumesclub.be"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "fr-BE,fr;q=0.9,nl-BE;q=0.8,nl;q=0.7",
}


def _txt(el):
    return el.get_text(" ", strip=True) if el else ""


def _price(item):
    # precio vigente: el <strong> dentro de newPriceND (evita el "A partir de"
    # y el tachado oldPriceND). Fallback al atributo data-precio del contenedor.
    for sel in ("span.newPriceND strong", "div.contPrecioNuevo strong",
                "span.newPriceND", "div.contPrecioNuevo"):
        el = item.select_one(sel)
        p = _txt(el)
        if p:
            # si cae en el contenedor entero, quedarse con el trozo que lleva el importe
            if "€" in p:
                trozos = [t.strip() for t in p.split("€") if any(c.isdigit() for c in t)]
                if trozos:
                    return trozos[0].split()[-1] + " €"
            return p
    dp = (item.get("data-precio") or "").strip()
    return f"{dp} €" if dp else ""


def _image(item):
    img = item.select_one("picture img") or item.select_one("img[src]")
    src = ""
    if img:
        src = img.get("src") or img.get("data-src") or img.get("data-original") or ""
    if not src:
        srcset = item.select_one("picture source[srcset]")
        if srcset:
            src = (srcset.get("srcset") or "").split(",")[0].strip().split(" ")[0]
    if src.startswith("//"):
        src = "https:" + src
    elif src and not src.startswith("http"):
        src = urljoin(BASE, src)
    return src


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out = []
    seen = set()
    for item in soup.select("div.productList"):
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
        out.append({"nombre": nombre, "precio": precio,
                    "imagen": _image(item), "url": url})
    return out


async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


def scrape(url):
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=40)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else f"{BASE}/fr/parfum/f/"
    print(json.dumps(scrape(u), ensure_ascii=False))
