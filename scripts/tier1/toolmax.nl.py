# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: toolmax.nl
"""Scraper de toolmax.nl (herramienta profesional, Paises Bajos).

Plataforma: **Logic4 "Next PRO"** (ASP.NET, `logic4cdn.azureedge.net`), no es
Shopify/Magento/PrestaShop/Shopware — ninguno de los genericos sirve (los tres
probados devolvieron 0 productos). El listado SI viene en el HTML.

Moneda: **EUR (euros)** — `CurrencyIsoCode = 'EUR'` en la propia pagina.

IVA: la tienda es B2B-ish y muestra los DOS importes. El precio que se emite es
el **CON IVA (incl. BTW)**:

    <span class="productlist-price">      € 300,14            <- CON IVA  (se emite)
    <span class="productlist-vatcode"...> € 248,05 Excl. BTW  <- neto
    data-productprice="248.05"                                <- NETO: NO usar

Verificado en ficha (DeWalt DCD796P2): la ficha muestra
`product-price` = 300,14 y `product-vatprice` = 248,05 Excl. BTW, igual que el
listado. Usar `data-productprice` habria falseado la rentabilidad un 21%.

Trampas evitadas
----------------
- **`data-productprice` es el NETO** (sin IVA): se ignora a proposito.
- **Tachado**: va en `span.productlist-oldprice`, que se `decompose()` antes de
  leer el precio para que no se cuele.
- **Scope**: `div.innerproductlist` sin `data-productcode` son **tarjetas de
  subcategoria** (las paginas "hub" como `/accu-gereedschap.html` solo tienen
  esas): se descartan exigiendo `data-productcode`/`data-productname`.
- **Nombre completo** de `data-productname` (el `h2`/`div` del listado puede
  recortarse por CSS).
- **Imagen**: el `<picture>` sirve WebP + JPG; se coge la del `<img>` y se
  descarta el `no-img.svg` del `onerror`.
- **EAN**: de `data-productbarcode`, validado con el criterio de
  `backend/app/ean_utils.py` (checksum GTIN-8/12/13/14, UPC-12 -> GTIN-13, fuera
  todo-ceros y prefijos restringidos 02/04/20-29).
- **`asin` NUNCA**: `data-productcode` es la referencia del fabricante
  (DCD796P2-QW), no un ASIN.
- **Paginacion**: `?page=N` (medido: pagina 1 y 2 sin ningun id repetido).
- **Cabeceras**: la web da 403 con cabeceras minimas y 200 con cabeceras de
  navegador completas + `Accept-Language: nl-NL`.

Contrato KSD: extract_products(page), discover_listing_urls(page, cat_url),
scrape(url) y bloque __main__.
"""
from __future__ import annotations

import json
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.toolmax.nl"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
    "Accept-Language": "nl-NL,nl;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "Cache-Control": "max-age=0",
    "DNT": "1",
}

# ── EAN / GTIN (criterio exacto de backend/app/ean_utils.py) ──────────────

_PREFIJOS_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                          "25", "26", "27", "28", "29")
_LONGITUDES_VALIDAS = (8, 12, 13, 14)


def _solo_digitos(valor) -> str:
    return "".join(c for c in str(valor or "") if c.isdigit())


def _checksum_valido(codigo: str) -> bool:
    c = _solo_digitos(codigo)
    if len(c) not in _LONGITUDES_VALIDAS:
        return False
    digitos = [int(x) for x in c]
    control = digitos[-1]
    cuerpo = digitos[:-1][::-1]
    suma = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == control


def normalizar_ean(valor) -> str:
    c = _solo_digitos(valor)
    if not c or len(c) not in _LONGITUDES_VALIDAS:
        return ""
    if set(c) == {"0"}:
        return ""
    if not _checksum_valido(c):
        return ""
    if len(c) == 12:
        c = "0" + c
    if len(c) >= 2 and c[:2] in _PREFIJOS_RESTRINGIDOS:
        return ""
    return c


# ── parseo ────────────────────────────────────────────────────────────────

_NUM = re.compile(r"(\d{1,3}(?:\.\d{3})*|\d+),(\d{2})")


def _texto(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""


def _importe(texto: str) -> str:
    """'300,14' -> '300.14' (formato nl-NL: punto de miles, coma decimal)."""
    m = _NUM.search(texto or "")
    if not m:
        return ""
    entero = m.group(1).replace(".", "")
    return f"{entero}.{m.group(2)}"


def _fmt(valor: str) -> str:
    if not valor:
        return ""
    try:
        v = float(valor)
    except ValueError:
        return ""
    if v <= 0:
        return ""
    return f"{v:.2f}".replace(".", ",") + " €"      # formato nl-NL: 300,14 €


def _precio_con_iva(card) -> tuple:
    """(con_iva, neto) leidos del DOM. Nunca de data-productprice (es neto)."""
    holder = card.select_one("div.productlist-priceholder") or card
    # el tachado va en un span propio: fuera antes de leer
    for old in holder.select("span.productlist-oldprice, .productlist-oldprice"):
        old.decompose()
    con_iva = neto = ""
    venta = holder.select_one("span.productlist-price")
    if venta is not None:
        # el span de "Excl. BTW" es HERMANO, no hijo, pero se limpia por si acaso
        v = venta.__copy__()
        for sub in v.select("span.productlist-vatcode, .product-vatprice"):
            sub.decompose()
        con_iva = _fmt(_importe(_texto(v)))
    vat = holder.select_one("span.productlist-vatcode, span.product-vatprice")
    if vat is not None:
        neto = _fmt(vat.get("content") or "") or _fmt(_importe(_texto(vat)))
    return con_iva, neto


def _precio_anterior(card) -> str:
    holder = card.select_one("div.productlist-bottomfx") or card
    old = holder.select_one("span.productlist-oldprice")
    return _fmt(_importe(_texto(old))) if old is not None else ""


def _imagen(card, base_url: str) -> str:
    for img in card.select("a.productlist-imgholder img, img"):
        clases = " ".join(img.get("class") or []).lower()
        if "hover-image" in clases:
            continue
        v = (img.get("src") or img.get("data-src") or "").strip()
        if not v or "no-img" in v or v.startswith("data:"):
            continue
        if v.startswith("//"):
            v = "https:" + v
        return urljoin(base_url, v)
    fuente = card.select_one("picture source[srcset]")
    if fuente is not None:
        v = (fuente["srcset"].split(",")[0] or "").strip().split(" ")[0]
        if v and "no-img" not in v:
            return urljoin(base_url, v)
    return ""


def _parse(html: str, base_url: str) -> list:
    soup = BeautifulSoup(html or "", "lxml")
    tarjetas = [c for c in soup.select("div.innerproductlist")
                if (c.get("data-productcode") or c.get("data-productname"))]
    salida, vistos = [], set()
    for card in tarjetas:
        enlace = (card.select_one("a.productlist-imgholder[href]")
                  or card.select_one(".productlist-title a[href]")
                  or card.select_one("a[href]"))
        if enlace is None:
            continue
        url = urljoin(base_url, enlace["href"])

        nombre = (card.get("data-productname") or "").strip()
        if not nombre:
            nombre = _texto(card.select_one(".productlist-title")) or _texto(enlace)
        if not nombre:
            continue

        anterior = _precio_anterior(card)
        precio, neto = _precio_con_iva(card)
        if not precio:
            continue

        if url in vistos:
            continue
        vistos.add(url)

        prod = {
            "nombre": nombre,
            "precio": precio,                  # CON IVA (incl. BTW)
            "imagen": _imagen(card, base_url),
            "url": url,
        }
        if neto and neto != precio:
            prod["precio_sin_iva"] = neto
        if anterior and anterior != precio:
            prod["precio_anterior"] = anterior
        ean = normalizar_ean(card.get("data-productbarcode"))
        if ean:
            prod["ean"] = ean
        # sin "asin": data-productcode es referencia de fabricante.
        salida.append(prod)
    return salida


# ── paginacion ────────────────────────────────────────────────────────────

def _con_pagina(url: str, n: int) -> str:
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k != "page"]
    if n > 1:
        q.append(("page", str(n)))
    return urlunparse(p._replace(query=urlencode(q)))


def _paginas_de_html(html: str, cat_url: str, maximo: int = 5) -> list:
    soup = BeautifulSoup(html or "", "lxml")
    total = 0
    etiqueta = soup.select_one(".paginavan")
    if etiqueta is not None:
        m = re.search(r"van\s*<?b?>?\s*(\d+)", _texto(etiqueta), re.I)
        if m:
            total = int(m.group(1))
    if not total:
        nums = []
        for li in soup.select("li.page[onclick]"):
            m = re.search(r"ActivateOnIndex\((\d+)", li.get("onclick") or "")
            if m:
                nums.append(int(m.group(1)))
        total = max(nums) if nums else 0
    if total <= 1:
        return []
    return [_con_pagina(cat_url, n) for n in range(2, min(total, maximo) + 1)]


def _get(url: str) -> str:
    with httpx.Client(timeout=40, follow_redirects=True, headers=HEADERS) as c:
        r = c.get(url)
        r.raise_for_status()
        r.encoding = r.encoding or "utf-8"
        return r.text


# ── contrato KSD ──────────────────────────────────────────────────────────

async def extract_products(page):
    """Productos de la pagina ya cargada. Sin dato fresco, lista vacia."""
    try:
        html = await page.content()
    except Exception:
        return []
    try:
        return _parse(html, page.url)
    except Exception:
        return []


async def discover_listing_urls(page, cat_url):
    try:
        html = await page.content()
    except Exception:
        html = ""
    if not html:
        try:
            html = _get(cat_url)
        except Exception:
            return []
    try:
        return _paginas_de_html(html, cat_url)
    except Exception:
        return []


def scrape(url: str) -> list:
    try:
        return _parse(_get(url), url)
    except Exception:
        return []


def scrape_paginas(url: str, max_pages: int = 3) -> list:
    vistos, salida = set(), []
    for n in range(1, max_pages + 1):
        prods = scrape(url if n == 1 else _con_pagina(url, n))
        nuevos = [p for p in prods if p.get("url") not in vistos]
        if n > 1 and not nuevos:
            break
        vistos.update(p.get("url") for p in prods)
        salida.extend(nuevos)
    return salida


if __name__ == "__main__":
    target = (sys.argv[1] if len(sys.argv) > 1
              else BASE + "/categorie/3595/boor-schroefmachines.html")
    print(json.dumps(scrape(target), ensure_ascii=False))
