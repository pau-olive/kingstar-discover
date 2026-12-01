# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: beautywelt.de
# sel_container: a[itemprop="itemListElement"] (li.bwgq dentro de ul.bwoj)
#
# Notas de auditoria (2026-10-01):
#   * JTL-Shop con clases CSS ofuscadas y volatiles (bwgy/bwgv/bwh9/bwv...). Se usa
#     microdata (itemprop) para nombre/imagen/url, que es estable, y deteccion del
#     precio por patron de importe en nodos hoja.
#   * La pagina se sirve en charset=iso-8859-1 (cabecera + meta). httpx respeta la
#     cabecera; en Playwright el texto ya llega decodificado.
#   * El precio por litro ("2.280,00 € / 1 L") va en un div hermano del precio de
#     venta: se descarta por contener "/". El PVP tachado ("UVP* 59,95 €") solo
#     aparece en la ficha, pero tambien se filtra por si aparece en listados.
#   * El listado NO trae EAN/GTIN (esta solo en la ficha, itemprop gtin12/gtin13):
#     no se emite ni ean ni asin para no inventar identificadores.
import json
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qs, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.beautywelt.de"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
}

PRICE_RE = re.compile(r"\d{1,3}(?:\.\d{3})*,\d{2}\s*(?:€|EUR)")
LEAF_TAGS = ["span", "div", "strong", "b", "ins", "p", "del", "s", "bdi", "em"]
MAX_PAGES = 40


def _abs(u):
    if not u:
        return ""
    u = u.strip()
    if u.startswith("//"):
        return "https:" + u
    return urljoin(BASE + "/", u)


def _precio(item):
    """Precio de venta. Descarta el precio por litro/100 ml (lleva '/') y el PVP
    tachado (UVP / statt / <del> / <s>)."""
    cands = []
    for el in item.find_all(LEAF_TAGS):
        if el.find(LEAF_TAGS):          # solo nodos hoja: evita pillar el bloque entero
            continue
        if el.name in ("del", "s", "strike"):
            continue
        if el.find_parent(["del", "s", "strike"]):
            continue
        txt = el.get_text(" ", strip=True)
        if not txt or len(txt) > 40:
            continue
        if "/" in txt:                  # "2.280,00 € / 1 L" -> precio por unidad
            continue
        low = txt.lower()
        if "uvp" in low or "statt" in low or "empf" in low:
            continue
        m = PRICE_RE.search(txt)
        if m:
            cands.append(m.group(0))
    return cands[-1] if cands else ""   # el de venta va despues del tachado


def _nombre(a, item):
    # el title del enlace trae el nombre completo con el tamano, sin truncar
    n = (a.get("title") or "").strip()
    if not n:
        el = item.select_one('[itemprop="name"]')
        if el:
            n = el.get_text(" ", strip=True)
            sz = item.select_one("div.bwgt")
            if sz:
                n = (n + " " + sz.get_text(" ", strip=True)).strip()
    if not n:
        img = item.select_one("img[alt]")
        n = (img.get("alt") or "").strip() if img else ""
    return re.sub(r"\s+", " ", n)[:200]


def _imagen(item):
    m = item.select_one('meta[itemprop="image"][content]')
    if m and m.get("content"):
        return _abs(m["content"])
    img = item.select_one("img")
    if not img:
        return ""
    for at in ("data-src", "data-original", "data-lazy", "src"):
        v = img.get(at)
        if v and "placeholder" not in v and "transparent" not in v:
            return _abs(v)
    ss = img.get("srcset") or img.get("data-srcset") or ""
    if ss:
        return _abs(ss.split(",")[0].strip().split(" ")[0])
    return ""


def _url(a, item, base_url):
    m = item.select_one('meta[itemprop="url"][content]')
    if m and m.get("content"):
        return _abs(m["content"])
    return _abs(a.get("href")) if a.get("href") else base_url


def _contenedor(soup):
    """Devuelve la lista de <a itemprop=itemListElement> del listado principal.
    Agrupa por <ul> padre y se queda con el grupo mas grande: asi se descartan los
    carruseles de cross-sell ('Kunden kauften auch') y cualquier col-xs-6 de rejilla
    que no sea producto."""
    anchors = soup.select('a[itemprop="itemListElement"]')
    if anchors:
        grupos = {}
        for a in anchors:
            ul = a.find_parent("ul")
            grupos.setdefault(id(ul), []).append(a)
        return max(grupos.values(), key=len)
    # respaldo si quitan la microdata
    out = []
    for li in soup.select("li[class*='col-xs-']"):
        a = li.select_one('a[href*="/a/"]')
        if a and PRICE_RE.search(li.get_text(" ", strip=True)):
            out.append(a)
    return out


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    productos, vistos = [], set()
    for a in _contenedor(soup):
        item = a.find_parent("li") or a
        nombre = _nombre(a, item)
        precio = _precio(item)
        if not (nombre and precio):
            continue
        url = _url(a, item, base_url)
        if url in vistos:
            continue
        vistos.add(url)
        productos.append({
            "nombre": nombre,
            "precio": precio,
            "imagen": _imagen(item),
            "url": url,
        })
    return productos


def _pagina(url, n):
    p = urlparse(url)
    q = parse_qs(p.query)
    q["page"] = [str(n)]
    return urlunparse(p._replace(query=urlencode(q, doseq=True)))


def _total_paginas(html):
    m = re.search(r"Seite\s+\d+\s+von\s+(\d+)", html)
    return int(m.group(1)) if m else 1


# ---------------------------------------------------------------- contrato KSD
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    total = min(_total_paginas(html), MAX_PAGES)
    urls = [cat_url]
    urls += [_pagina(cat_url, n) for n in range(2, total + 1)]
    return urls


def scrape(url):
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=25)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(json.dumps([]))
        sys.exit()
    print(json.dumps(scrape(sys.argv[1]), ensure_ascii=False))
