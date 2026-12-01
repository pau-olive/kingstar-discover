# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: joueclub.fr
"""JouéClub (joueclub.fr) - juguetería francesa sobre Proximis/RBS Change.

Listado en HTML estatico (httpx): cada producto es `div.product > div.product__content`.
- Precio vigente: `li.price.price-with-taxes span.price-value` (CON IVA, el propio
  marcador de clase lo dice). El tachado es `del.price-old-value` y NO se usa.
  Moneda: EUR.
- Imagen: `a.product__imageLink img[src]` -> CDN omn.proximis.com, URL absoluta y
  real (no hay placeholder; el `loading="lazy"` es nativo del navegador).
  Rescate adicional por `data-src`/`srcset`/JSON-LD por si cambian a lazy JS.
- EAN: el slug de la ficha termina en el GTIN (…-4001504586393.html) y coincide
  con el `sku` del JSON-LD de la ficha. Se exige 12-14 digitos, digito de control
  GS1 correcto, prefijo de emisor real (no restringido 02/04/20-29/98/99, no
  "000"+relleno) y que NO sea la referencia interna de la tienda rellena de ceros.
- Paginacion: `?pageNumber-<id>=N`, donde <id> es el id del bloque de listado; se
  lee de los propios enlaces de paginacion de la pagina.
"""
import json
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.joueclub.fr"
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
_RESTRINGIDOS = {"02", "04", "20", "21", "22", "23", "24", "25", "26", "27",
                 "28", "29", "98", "99"}
_SLUG_EAN = re.compile(r"(\d{12,14})(?:\.html)?$")


def _checksum(c):
    d = [int(x) for x in c]
    cuerpo = d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == d[-1]


def _ean_valido(code, ref=""):
    c = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(c) not in (12, 13, 14) or not _checksum(c):
        return ""
    if len(c) == 12:
        c = "0" + c
    if set(c) == {"0"}:
        return ""
    # prefijo de emisor real: nada de rangos restringidos ni de "000" + relleno
    if c[:2] in _RESTRINGIDOS:
        return ""
    if c.startswith("000"):
        return ""
    # un sku interno inflado con ceros no es un EAN (caso radiopopular.pt)
    r = "".join(ch for ch in str(ref or "") if ch.isdigit())
    if r and len(r) >= 5 and c.startswith(r) and set(c[len(r):-1]) <= {"0"}:
        return ""
    return c


def _txt(el):
    return el.get_text(" ", strip=True) if el else ""


def _imagen(item):
    img = item.select_one("a.product__imageLink img") or item.select_one("img")
    src = ""
    if img:
        for at in ("src", "data-src", "data-original", "data-lazy", "data-echo"):
            v = (img.get(at) or "").strip()
            if v and not v.startswith("data:") and "1x1" not in v and "placeholder" not in v:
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
            src = mi["content"].strip()
    if src.startswith("//"):
        src = "https:" + src
    elif src and not src.startswith("http"):
        src = urljoin(BASE, src)
    return src


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out, seen = [], set()
    for item in soup.select("div.product > div.product__content"):
        a = item.select_one("a.product__title-card[href]") or item.select_one("a.product__imageLink[href]")
        if not a:
            continue
        url = urljoin(base_url or BASE, a["href"])
        marca_el = item.select_one("span.product__brand-card")
        ref_el = item.select_one("span.product__ref-card")
        marca = _txt(marca_el)
        ref = re.sub(r"\D", "", _txt(ref_el))
        nombre = (a.get("title") or "").strip()
        if not nombre:
            clon = BeautifulSoup(str(a), "lxml")
            for b in clon.select("span.product__brand-card, span.product__ref-card"):
                b.decompose()
            nombre = clon.get_text(" ", strip=True)
        if marca and marca.lower() not in nombre.lower():
            nombre = f"{marca} {nombre}".strip()

        # precio vigente: span.price-value del li "price-with-taxes" (nunca el <del>)
        precio = ""
        li = item.select_one("li.price.price-with-taxes") or item.select_one("li.price")
        if li:
            clon = BeautifulSoup(str(li), "lxml")
            for b in clon.select("del, .price-old-value, .promotion-badge"):
                b.decompose()
            pv = clon.select_one("span.price-value")
            precio = _txt(pv) or ""
        if not precio:
            pv = item.select_one("span.price-value")
            precio = _txt(pv) if pv and pv.name and not pv.find_parent("del") else ""
        precio = re.sub(r"\s+", " ", precio).strip()
        if not (nombre and precio and any(c.isdigit() for c in precio)):
            continue

        m = _SLUG_EAN.search(urlparse(url).path)
        ean = _ean_valido(m.group(1), ref) if m else ""

        if url in seen:
            continue
        seen.add(url)
        p = {"nombre": nombre, "precio": precio, "imagen": _imagen(item), "url": url}
        if ean:
            p["ean"] = ean
        out.append(p)
    return out


def _paginas(html, cat_url, limite=3):
    """URLs de las paginas siguientes, leyendo el parametro real del bloque."""
    soup = BeautifulSoup(html, "lxml")
    param = None
    for a in soup.select("a[href]"):
        for k, _v in parse_qsl(urlparse(a["href"]).query):
            if k.startswith("pageNumber"):
                param = k
                break
        if param:
            break
    if not param:
        return []
    p = urlparse(cat_url)
    base_q = [(k, v) for k, v in parse_qsl(p.query) if not k.startswith("pageNumber")]
    return [urlunparse(p._replace(query=urlencode(base_q + [(param, str(n))])))
            for n in range(2, limite + 1)]


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _paginas(html, cat_url)


async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else f"{BASE}/nos-univers/puzzle.html"
    print(json.dumps(scrape(u), ensure_ascii=False))
