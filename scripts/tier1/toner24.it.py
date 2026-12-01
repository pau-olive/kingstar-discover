# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: toner24.it
"""Toner24 Italia (toner24.it) - consumibles de impresion (motor media-concept).

HTML estatico completo con httpx. La tienda tiene DOS formas de listado y el
parser cubre las dos, porque su arbol de categorias (82 nodos) esta casi vacio y
el catalogo de verdad cuelga de las 9.949 paginas de "dispositivo" y de las 224
de serie (`/sitemap/devices.xml`, `/sitemap/series.xml`):

1. Categoria: `div.article-list > div[data-mc-shoparticle="container"]`, 24 por
   pagina, paginacion `?p=N`.
2. Dispositivo/serie: grupos Vue `div[data-mc-ssr][data-json]`, cuyo atributo
   `data-json` trae `articles[]` con titulo, href, imagen y precio ya montados
   (el mismo grupo se repite para movil y escritorio: se deduplica por href).

- Precio: el bloque `pricedelivery` -> "84,03 €" seguido de "incl. IVA"
  (verificado en ficha: /hp-cn598-67004-unita-duplex-31303/ publica
  `offers.price = 84.03` en su JSON-LD). Se EXIGE el rotulo "incl. IVA"/"IVA
  incl" para publicar; si falta, el producto se descarta en vez de arriesgar un
  neto. Se descarta tambien el "Prezzo della pagina" (coste por pagina, en ct) y
  cualquier importe tachado. Moneda: EUR.
- Imagen: TRAMPA. El `src` es siempre `cdn.media-concept.com/gfx/blank.gif`; la
  buena esta en `data-src`, en el `srcset` (se coge el ancho mayor) o en el
  `<noscript><img src>`. En los grupos Vue la imagen viene como HTML escapado
  dentro de `data-json.articles[].image` y se parsea igual.
- EAN: NO se emite. El listado no lo publica; el `gtin12` solo esta en la ficha
  (y el `articlenumber` del listado es el MPN del fabricante, no un GTIN).
- Paginacion: `?p=N`.
"""
import html as _html
import json
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.toner24.it"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}
MAX_PAGINAS = 3
_PRECIO = re.compile(r"(\d{1,3}(?:\.\d{3})*|\d+),(\d{2})\s*€")
_CON_IVA = re.compile(r"incl\.?\s*IVA|IVA\s*incl", re.I)
_BLANK = ("blank.gif", "placeholder", "1x1", "data:")


def _mejor_srcset(valor):
    mejor, ancho = "", -1
    for trozo in (valor or "").split(","):
        partes = trozo.strip().split()
        if not partes:
            continue
        u = partes[0]
        w = 0
        if len(partes) > 1 and partes[1].endswith("w"):
            try:
                w = int(partes[1][:-1])
            except ValueError:
                w = 0
        if w >= ancho:
            mejor, ancho = u, w
    return mejor


def _imagen_de(nodo):
    """nodo: Tag que contiene el <img> (o el <noscript>) del producto."""
    cands = []
    for img in nodo.select("img"):
        for at in ("data-src", "data-original", "data-lazy"):
            cands.append((img.get(at) or "").strip())
        cands.append(_mejor_srcset(img.get("srcset") or img.get("data-srcset") or ""))
        cands.append((img.get("src") or "").strip())
    ns = nodo.select_one("noscript")
    if ns:
        m = re.search(r'<img[^>]+src="([^"]+)"', _html.unescape(str(ns)))
        if m:
            cands.insert(0, m.group(1))
    mi = nodo.select_one("meta[itemprop=image][content]")
    if mi:
        cands.append((mi.get("content") or "").strip())
    for c in cands:
        if c and not any(b in c for b in _BLANK):
            if c.startswith("//"):
                return "https:" + c
            return c if c.startswith("http") else urljoin(BASE, c)
    return ""


def _precio_de(nodo_o_html):
    """Importe vigente, solo si consta 'incl. IVA'."""
    if isinstance(nodo_o_html, str):
        texto_html = nodo_o_html
        soup = BeautifulSoup(texto_html, "lxml")
    else:
        soup = BeautifulSoup(str(nodo_o_html), "lxml")
    for basura in soup.select("del, s, strike, .text-decoration-line-through"):
        basura.decompose()
    texto = soup.get_text(" ", strip=True)
    if not _CON_IVA.search(texto):
        return ""
    # el primer importe en euros es el de venta; "ct / pagina" no lleva €
    m = _PRECIO.search(texto)
    return f"{m.group(1)},{m.group(2)} €" if m else ""


def _de_tarjetas(soup, base_url):
    out = []
    for card in soup.select('div.article-list div[data-mc-shoparticle="container"]'):
        a = (card.select_one('a[data-mc-shoparticle="href"][href]')
             or card.select_one('a[data-mc-shoparticle="imagehref"][href]')
             or card.select_one("a.mcArticleListImageWrap[href]"))
        if not a:
            continue
        url = urljoin(base_url or BASE, a["href"])
        nm = card.select_one('[data-mc-shoparticle="plstitle"]')
        nombre = nm.get_text(" ", strip=True) if nm else ""
        if len(nombre) < 4:
            alt = card.select_one("a.mcArticleListImageWrap img[alt]")
            nombre = (a.get("title") or "").strip() or \
                     ((alt.get("alt") or "").strip() if alt else nombre)
        pd = card.select_one('[data-mc-shoparticle="pricedelivery"]')
        precio = _precio_de(pd) if pd else ""
        if not (nombre and precio):
            continue
        wrap = card.select_one("a.mcArticleListImageWrap") or card
        out.append({"nombre": nombre.strip(), "precio": precio,
                    "imagen": _imagen_de(wrap), "url": url})
    return out


def _de_grupos(soup, base_url):
    out = []
    for g in soup.select("div[data-mc-ssr][data-json]"):
        try:
            d = json.loads(g["data-json"])
        except (ValueError, TypeError):
            continue
        for art in (d.get("articles") or []):
            nombre = (art.get("title_plain") or "").strip()
            if not nombre:
                nombre = re.sub(r"<[^>]+>", "", art.get("plstitle") or "").strip()
            precio = _precio_de(_html.unescape(art.get("pricedelivery") or ""))
            href = (art.get("href") or "").strip()
            if not (nombre and precio and href):
                continue
            imagen = _imagen_de(BeautifulSoup(_html.unescape(art.get("image") or ""), "lxml"))
            out.append({"nombre": nombre, "precio": precio, "imagen": imagen,
                        "url": urljoin(base_url or BASE, href)})
    return out


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    prods = _de_tarjetas(soup, base_url) + _de_grupos(soup, base_url)
    out, seen = [], set()
    for p in prods:
        if p["url"] in seen:
            continue
        seen.add(p["url"])
        out.append(p)
    return out


def _pagina(url, n):
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query) if k != "p"]
    q.append(("p", str(n)))
    return urlunparse(p._replace(query=urlencode(q)))


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    enlaces = sorted(set(re.findall(r'href="([^"]*\?p=\d+)"', html)))
    urls = [urljoin(cat_url, h) for h in enlaces
            if not h.endswith("?p=1")][:MAX_PAGINAS - 1]
    if not urls:
        urls = [_pagina(cat_url, n) for n in range(2, MAX_PAGINAS + 1)]
    return urls


async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=45) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else f"{BASE}/stampante/accessori-per-la-stampa/"
    print(json.dumps(scrape(u), ensure_ascii=False))
