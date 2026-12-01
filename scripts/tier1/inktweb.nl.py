# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: inktweb.nl
"""Listados de inktweb.nl (Laravel + Vue, con los listados renderizados en el HTML).

Fallo que se corrige (medido el 2026-10-02): el precio del listado (87,50) no era
el de la ficha (98,00) porque no se emitia el precio del ARTICULO sino un importe
por unidad. En cada tarjeta del grupo de producto conviven:
  - el precio de venta, en `div.color-inktweb-primary.h4` ("€ 23,00"),
  - "Prijs / 100 pagina's" ("€ 0,37"), que es el coste por 100 paginas y en los
    multipacks queda muy por debajo del precio del pack,
  - y, en la pagina de grupo, un JSON-LD `Product` cuyo `price` es el del
    articulo MAS BARATO del grupo (23 para el grupo HP 364, con el texto
    "Al vanaf EUR 7,50 per stuk" en la meta description).
Aqui se emite el precio del articulo tal como esta en la tarjeta, igual que en el
resto de tiendas: el del pack cuando la tarjeta es el pack.
Verificado contra ficha: FLWR HP 364XL Multi 5-pack listado 23,00 € = ficha
23,00 €; FLWR HP 364XL zwart listado 6,00 € = ficha 6,00 €.

Las paginas `/<categoria>/` y `/<marca>/` son indices montados por Vue y NO
traen productos: devuelven lista vacia (nunca cache). Los productos viven en las
paginas de grupo `/<categoria>/<marca>/<serie>/`, que `discover_listing_urls`
saca de los enlaces del indice. No hay paginacion: el grupo entero va en el HTML.

EAN: inktweb no lo publica ni en el listado ni en la ficha (solo la referencia
del fabricante, p.ej. `ce401a`). No se emite `ean`; `asin` nunca.
"""
import json
import re
import sys
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.inktweb.nl"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "nl-NL,nl;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "sec-ch-ua": '"Chromium";v="129", "Not=A?Brand";v="8", "Google Chrome";v="129"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

# Prefijos de catalogo: una URL con TRES segmentos bajo uno de estos es una
# pagina de grupo con productos.
SECCIONES = ("cartridges", "toners", "labels", "papier", "printers",
             "batterijen", "kantoorartikelen", "led")


def _abs(url, base):
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    return urljoin(base or BASE, url)


def _fmt(v):
    s = f"{v:,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")
    return f"€ {s}"


def _num(txt):
    m = re.search(r"\d[\d.\s]*,\d{1,2}|\d[\d,\s]*\.\d{1,2}|\d+", str(txt or ""))
    if not m:
        return None
    raw = m.group(0).replace(" ", "").replace(" ", "")
    if "," in raw and "." in raw:
        raw = raw.replace(".", "") if raw.rfind(",") > raw.rfind(".") else raw.replace(",", "")
    raw = raw.replace(",", ".")
    try:
        return float(raw)
    except ValueError:
        return None


def _precio(card):
    """Precio de venta del articulo. Nunca el 'Prijs / 100 pagina's'."""
    el = card.select_one("div.color-inktweb-primary.h4") or \
        card.select_one(".color-inktweb-primary.font-weight-bold.h4")
    if el is None:
        for cand in card.select("div.h4, div.h3"):
            if "€" in cand.get_text():
                el = cand
                break
    if el is None:
        return ""
    txt = el.get_text(" ", strip=True).replace(" ", " ")
    v = _num(txt)
    return _fmt(v) if v is not None else ""


def _imagen(card, base):
    for img in card.select("img.vertical-image, img.horizontal-image, img"):
        v = (img.get("src") or img.get("data-src") or "").strip()
        if not v or v.startswith("data:"):
            continue
        if "/uploads/colors/" in v:
            continue          # muestra de color, no el producto
        return _abs(v, base)
    return ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    base = base_url or BASE
    root = soup.select_one("product-results-items") or soup.select_one("product-results")
    if root is None:
        return []
    out, vistos = [], set()
    for card in root.select("div.px-1.mb-3"):
        a = card.select_one("h5 a[href]")
        if a is None:
            continue
        url = _abs(a.get("href") or "", base)
        nombre = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
        precio = _precio(card)
        if not (nombre and precio) or url in vistos:
            continue
        vistos.add(url)
        out.append({"nombre": nombre, "precio": precio,
                    "imagen": _imagen(card, base), "url": url})
    return out


def _es_grupo(url):
    p = [x for x in urlsplit(url).path.split("/") if x]
    return len(p) >= 3 and p[0] in SECCIONES


def _grupos(html, cat_url):
    soup = BeautifulSoup(html, "lxml")
    vistos, out = set(), []
    for a in soup.select("a[href]"):
        h = _abs(a.get("href") or "", cat_url).split("?")[0]
        p = urlsplit(h)
        if not p.netloc.endswith("inktweb.nl") or not _es_grupo(h):
            continue
        # Las fichas tienen 4 segmentos (categoria/marca/slug/referencia).
        if len([x for x in p.path.split("/") if x]) != 3:
            continue
        if h not in vistos:
            vistos.add(h)
            out.append(h)
    return out[:60]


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
    urls = [cat_url]
    if not _parse(html, cat_url):
        urls += _grupos(html, cat_url or page.url)
    return urls


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/cartridges/hp/364/"
    print(json.dumps(scrape(target), ensure_ascii=False))
