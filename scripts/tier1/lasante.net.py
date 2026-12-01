# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: lasante.net
"""LaSante.net - parafarmacia francesa (Pharmacie du Bizet). HTML estatico.

- Listado: `div.prodlist__prods div.prodlist__product` (20 por pagina). Se acota
  al contenedor para no colar los carruseles de cross-sell, que usan las MISMAS
  clases `produit__relatedprod prodlist__product` fuera de ese contenedor.
- Precio vigente: `span.related__price` (CON IVA, es una web B2C francesa).
  El tachado es `span.related__price--promo-old` (token de clase distinto, no lo
  captura `.related__price`). Verificado en ficha: Fluocaril 3,44 € de listado =
  `lowPrice`/oferta activa de la ficha, con 4,30 € tachado. Moneda: EUR.
- "a partir de" (`span.related__mess--info`): familia con varios formatos; el
  importe es el de la variante activa en la ficha (coincide con su `lowPrice`),
  asi que se publica tal cual y se marca el aviso en el nombre no, solo se deja
  el importe. ~la mitad del catalogo lo lleva.
- Nombre: el `a.related__desc` del listado viene TRUNCADO con "..."; el completo
  esta en el `alt` de la imagen y en el `data-name` de `ul.related__buttons`.
- Imagen: `img.related__image[src]` -> images.lasante.net (.webp absoluta, real;
  el lazy es nativo). Rescate por data-src/srcset/picture source por si cambian.
- EAN: NO se emite. La web solo publica su sku interno ("38702-6249526") y el
  codigo CIP7/CIP13 frances, que no son GTIN.
- Paginacion: `?p=N`.
"""
import json
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup

BASE = "https://lasante.net"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}
MAX_PAGINAS = 3


def _txt(el):
    return el.get_text(" ", strip=True) if el else ""


def _imagen(item):
    img = item.select_one("img.related__image") or item.select_one("picture img") \
        or item.select_one("img")
    src = ""
    if img:
        for at in ("src", "data-src", "data-original", "data-lazy"):
            v = (img.get(at) or "").strip()
            if v and not v.startswith("data:") and "1x1" not in v \
                    and "placeholder" not in v and "fallback" not in v:
                src = v
                break
        if not src:
            ss = (img.get("srcset") or img.get("data-srcset") or "").strip()
            if ss:
                src = ss.split(",")[0].strip().split(" ")[0]
    if not src:
        so = item.select_one("picture source[srcset]")
        if so:
            src = (so.get("srcset") or "").split(",")[0].strip().split(" ")[0]
    if not src:
        mi = item.select_one("meta[itemprop=image][content]")
        if mi:
            src = (mi.get("content") or "").strip()
    if src.startswith("//"):
        src = "https:" + src
    elif src and not src.startswith("http"):
        src = urljoin(BASE, src)
    return src


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    scopes = soup.select("div.prodlist__prods")
    items = []
    for sc in scopes:
        items.extend(sc.select("div.prodlist__product"))
    if not items:
        items = soup.select("div.prodlist__prodlist div.prodlist__product")
    out, seen = [], set()
    for item in items:
        a = item.select_one("a.related__desc[href]")
        if not a:
            a = item.select_one("a[href*='.html']")
        # el <a> del listado viene truncado con "..."; el nombre completo esta
        # en el alt de la imagen y en el data-name de ul.related__buttons.
        cands = [_txt(a)]
        img_n = item.select_one("img.related__image")
        if img_n:
            cands.append((img_n.get("alt") or "").strip())
        ul_n = item.select_one("ul.related__buttons[data-name]")
        if ul_n:
            cands.append((ul_n.get("data-name") or "").strip())
        completos = [c for c in cands if c and "..." not in c and "\u2026" not in c]
        nombre = max(completos, key=len) if completos else \
            max([c for c in cands if c], key=len, default="")
        url = ""
        if a and a.get("href"):
            url = urljoin(base_url or BASE, a["href"])
        else:
            dl = item.select_one("[data-link]")
            if dl:
                url = urljoin(base_url or BASE, dl["data-link"])
        if url.startswith("http://"):
            url = "https://" + url[7:]

        pr = item.select_one("span.related__price")
        precio = re.sub(r"\s+", " ", _txt(pr)).strip()
        if not (nombre and precio and any(c.isdigit() for c in precio)):
            continue
        clave = url or nombre
        if clave in seen:
            continue
        seen.add(clave)
        out.append({"nombre": nombre, "precio": precio,
                    "imagen": _imagen(item), "url": url or base_url})
    return out


def _pagina(url, n):
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query) if k != "p"]
    q.append(("p", str(n)))
    return urlunparse(p._replace(scheme="https", query=urlencode(q)))


async def discover_listing_urls(page, cat_url):
    return [_pagina(cat_url, n) for n in range(2, MAX_PAGINAS + 1)]


async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else \
        f"{BASE}/espace-para/parapharmacie-hygiene/bucco-dentaire/dentifrices/"
    print(json.dumps(scrape(u), ensure_ascii=False))
