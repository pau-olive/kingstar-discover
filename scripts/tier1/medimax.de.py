# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: medimax.de
"""Listados de medimax.de (SAP Commerce / plantilla ElectronicPartner).

Fallo que se corrige (medido el 2026-10-02): el precio del listado era un
CASHBACK, no el de venta. Cada tarjeta `div.cmsproductlist-desktop-layout-item`
lleva hasta cuatro numeros con pinta de precio:
  - `div.offerPrice` / `div.priceOfProduct` -> el precio de venta ("949,- EUR"),
  - `div.rrp` -> "UVP 1.999,- EUR" (PVPR tachado),
  - `div.configurable-badge` -> "100,00 EUR Direktabzug sind im Preis bereits
    enthalten" (descuento YA incluido),
  - `div.badge` de promocion -> "150 EUR Cashback nur in Kombination mit
    Aktions-Soundgerät", que es un reembolso condicionado y en 6 de 18 tarjetas
    de la categoria OLED-TV era el unico numero que quedaba si no se acotaba al
    bloque de precio.
Fuente usada: el atributo `data-et-price` de la propia tarjeta (el que la tienda
manda a su analitica), cotejado con el precio visible del
`div.cmsproductlist-price-wrapper`. El formato aleman "949,-" se reescribe como
"949,00 €".
Verificado contra ficha: LG OLED42C68LA listado 949,00 € = ficha 949,- €
(UVP 1.999,-, con 100 € Direktabzug ya incluidos); Samsung GQ55S90HAEXZG listado
1.999,00 € = ficha 1.999,- € (UVP 2.399,-, con un badge de "200 € Cashback" que
NO se emite).

EAN: el listado no lo publica (el `gtin` solo esta en el JSON-LD de la ficha; el
`data-et-code` 1515063 es el articulo interno). No se emite `ean`; `asin` nunca.
Paginacion: `&page=N` sobre la query de la categoria.
"""
import copy
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.medimax.de"
MAX_PAGES = 20

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "sec-ch-ua": '"Chromium";v="129", "Not=A?Brand";v="8", "Google Chrome";v="129"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

ITEM_SEL = (".cmsproductlist-desktop-layout-item, "
            ".cmsproductlist-mobile-layout-item, "
            "[data-et-price][data-et-code]")


def _fmt(v):
    s = f"{v:,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")
    return f"{s} €"


def _num(txt):
    t = str(txt or "").replace(" ", " ")
    # "949,-" y "1.999,-" son precios redondos en el formato de la tienda.
    t = re.sub(r"(\d),-", r"\1,00", t)
    m = re.search(r"\d[\d.\s]*,\d{1,2}|\d[\d,\s]*\.\d{1,2}|\d+", t)
    if not m:
        return None
    raw = m.group(0).replace(" ", "")
    if "," in raw and "." in raw:
        raw = raw.replace(".", "") if raw.rfind(",") > raw.rfind(".") else raw.replace(",", "")
    raw = raw.replace(",", ".")
    try:
        return float(raw)
    except ValueError:
        return None


def _abs(url, base):
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    return urljoin(base or BASE, url)


def _visible(item):
    """Precio visible del bloque de precio, sin el UVP ni los badges."""
    zona = (item.select_one(".cmsproductlist-price-wrapper")
            or item.select_one("a.carousel-offer-link"))   # layout carrusel
    if zona is None:
        return None
    node = copy.copy(zona)
    for junk in node.select(".rrp, .placeholder-rrp, .priceStar, svg, script, style"):
        junk.decompose()
    el = node.select_one(".offerPrice") or node.select_one(".priceOfProduct") or node
    return _num(el.get_text(" ", strip=True))


def _precio(item):
    bruto = item.get("data-et-price")
    val = None
    if bruto:
        try:
            val = float(str(bruto).replace(",", "."))
        except (TypeError, ValueError):
            val = None
    vis = _visible(item)
    if val is not None:
        if vis is not None and abs(vis - val) >= 0.011:
            # Discrepancia: manda el precio visible, que es el que se cobra.
            return _fmt(vis)
        return _fmt(val)
    return _fmt(vis) if vis is not None else ""


def _nombre(item):
    link = item.select_one("a.cmsproductlist-name-link")
    trozos = []
    if link is not None:
        for sel in (".cmsproductlist-brand", ".cmsproductlist-name"):
            el = link.select_one(sel)
            if el is not None:
                s = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
                if s and s not in trozos:
                    trozos.append(s)
    if not trozos:
        # layout carrusel (/angebote): marca y nombre en `.carousel-*`
        for sel in (".carousel-brand", "h4.carousel-name", ".carousel-name"):
            el = item.select_one(sel)
            if el is not None:
                s = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
                if s and s not in trozos:
                    trozos.append(s)
    if not trozos:
        h = item.select_one("h3.cmsproductlist-name, h3, h2")
        if h is not None:
            trozos = [re.sub(r"\s+", " ", h.get_text(" ", strip=True)).strip()]
    nombre = " ".join(trozos).strip()
    if not nombre:
        nombre = (item.get("data-et-name") or "").strip()
    return nombre


# Contenedores de la FOTO DEL PRODUCTO. Se acota a estos bloques a proposito:
# dentro de la tarjeta hay tambien el sello de eficiencia energetica (EEK) y, en
# algunos layouts, el logotipo de la marca; cogerlos daria la misma imagen para
# varios productos. La marca en esta tienda es TEXTO (`.carousel-brand`), nunca
# un <img>, asi que acotando a estos dos scopes no se cuela ningun logo.
IMG_SCOPES = (".cmsproduct-list-image",      # listado de categoria (cmsproductlist)
              ".carousel__img-section")      # carrusel de /angebote y portadas


def _mejor_srcset(valor):
    """URL de mayor ancho de un srcset ("...200.webp 200w, ...400.webp 400w")."""
    mejor, mejor_w = "", -1
    for parte in (valor or "").split(","):
        bits = parte.strip().split()
        if not bits:
            continue
        url = bits[0]
        ancho = -1
        if len(bits) > 1:
            m = re.match(r"(\d+)[wx]", bits[1])
            if m:
                ancho = int(m.group(1))
        if ancho > mejor_w:
            mejor, mejor_w = url, ancho
    return mejor


def _imagen(item, base):
    zonas = [z for sel in IMG_SCOPES for z in item.select(sel)]
    if not zonas and item.select_one("picture, img"):
        # la tarjeta no usa ninguno de los dos envoltorios conocidos: se usa la
        # propia tarjeta, pero solo si no hay riesgo de logo (ver IMG_SCOPES)
        zonas = [item]
    for zona in zonas:
        for src in zona.select("picture source[srcset]"):
            v = _mejor_srcset(src.get("srcset"))
            if v and not v.startswith("data:"):
                return _abs(v, base)
        img = zona.select_one("img[srcset], img[src], img[data-src]")
        if img is not None:
            v = (_mejor_srcset(img.get("srcset"))
                 or (img.get("src") or "").strip()
                 or (img.get("data-src") or "").strip())
            if v and not v.startswith("data:"):
                return _abs(v, base)
    return ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    base = base_url or BASE
    out, vistos = [], set()
    for item in soup.select(ITEM_SEL):
        a = item.select_one('a.cmsproductlist-name-link[href]') or \
            item.select_one('a.cmsproduct-list-image-link[href]') or \
            item.select_one('a.carousel-text-link[href]') or \
            item.select_one('a[href^="/p/"]')
        if a is None:
            continue
        url = _abs((a.get("href") or "").split("?")[0], base)
        nombre = _nombre(item)
        precio = _precio(item)
        if not (nombre and precio) or url in vistos:
            continue
        vistos.add(url)
        out.append({"nombre": nombre, "precio": precio,
                    "imagen": _imagen(item, base), "url": url})
    return out


def _page_urls(html, cat_url):
    """Paginas 2..N. Se usan los href del paginador TAL CUAL.

    Reconstruirlos a mano no sirve: `?page=1` a secas devuelve la pagina 1 otra
    vez (18 de 18 productos repetidos). El paginador exige el parametro `q`
    (`?q=%3Arelevance&page=1`), y con el no solapa ninguno.
    """
    soup = BeautifulSoup(html, "lxml")
    vistos, out = set(), []
    for a in soup.select(".pagination-item-number-link[href], .pagination-items a[href], "
                         ".pagination-item-link[href]"):
        href = a.get("href") or ""
        m = re.search(r"[?&]page=(\d+)", href)
        if not m or "q=" not in href:
            continue
        n = int(m.group(1))
        if n < 1 or n > MAX_PAGES:
            continue
        u = _abs(href, cat_url)
        if u not in vistos and u != cat_url:
            vistos.add(u)
            out.append((n, u))
    return [u for _, u in sorted(out)]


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
    return [cat_url] + _page_urls(html, cat_url or page.url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/c/627/tv-audio/tv-beamer/oled-tv"
    print(json.dumps(scrape(target), ensure_ascii=False))
