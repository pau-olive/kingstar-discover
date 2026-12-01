# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: therange.co.uk
"""Scraper de therange.co.uk (The Range — hogar, jardin, juguetes, UK).

Plataforma: web propia (no Shopify/Magento/PrestaShop/Shopware), asi que los
genericos por plataforma no sirven. El listado se pinta en cliente, pero el
HTML trae **todo el lote de productos en un JSON embebido**:
`<div id="root" data-products="[...]">`, que es la fuente que usa este script
(de ahi el tier 3). Campos utiles: `name`, `price` (en PENIQUES, entero),
`originalPrice`, `formattedPrice`, `imageUrl`, `productPath`, `sku`, `inStock`.

Moneda: **GBP (libras)**.

Trampas evitadas
----------------
- **Tachado**: el precio de venta es `price`; `originalPrice` es el anterior
  (verificado en la ficha de un rebajado: LEGO Harry Potter Diagon Alley 75978,
  listado price=45900 / originalPrice=49900, y la ficha cobra £459.00).
  `originalPrice` solo se publica como `precio_anterior` si es MAYOR que
  `price` (hay articulos con los dos iguales, que no son rebaja).
- **Scope**: el JSON de `#root` es solo el listado de la categoria. No se leen
  los `<article>` SEO sueltos del HTML porque en las paginas "hub" de seccion
  son carruseles de destacados de OTRAS categorias.
- **Precio por unidad / cuotas**: no se derivan de texto, se leen del JSON, con
  lo que no hay riesgo de colar €/kg ni cuotas de financiacion.
- **Imagen**: `imageUrl` ya es la definitiva (el `<img>` del HTML sirve
  `loading_spinner_600x600.gif` por lazyload).
- **Nombre completo** del JSON (el `<p>` del HTML a veces se recorta en CSS).
- **EAN**: The Range NO publica GTIN; `sku`/`productCode` son ids internos
  ("508999", "P508999"). Por eso **no se emite `ean`** y **nunca `asin`**.
- **Paginacion medida**: `?page=N` devuelve una ventana de 24 articulos que
  empieza en (N-1)*24, pero **la pagina 1 renderiza 120 de golpe**. Es decir,
  `?page=2..5` SOLAPAN con la 1 (medido: 24/24 repetidos). Por eso
  `discover_listing_urls` empieza en `?page=6`.

Contrato KSD: extract_products(page), discover_listing_urls(page, cat_url),
scrape(url) y bloque __main__.
"""
from __future__ import annotations

import json
import math
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.therange.co.uk"
MONEDA = "GBP"
SIMBOLO = "£"
POR_PAGINA = 24          # tamanio de ventana de ?page=N
PRIMERA_TANDA = 120      # lo que ya trae la pagina 1 sin parametro

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
    "Accept-Language": "en-GB,en;q=0.9",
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


def _fmt(peniques, formateado=None) -> str:
    if formateado:
        t = str(formateado).strip().replace(",", "")
        if re.fullmatch(r"\d+(?:\.\d+)?", t):
            return f"{SIMBOLO}{float(t):.2f}"
    try:
        v = int(peniques)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    return f"{SIMBOLO}{v / 100:.2f}"


def _url_producto(prod, base_url: str) -> str:
    camino = (prod.get("productPath") or prod.get("variantPath") or "").lstrip("/")
    if not camino:
        return base_url
    return urljoin(BASE + "/", camino)


def _raiz(soup):
    el = soup.select_one("#root[data-products]")
    if el is not None:
        return el
    for cand in soup.select("[data-products]"):
        return cand
    return None


def _parse(html: str, base_url: str) -> list:
    soup = BeautifulSoup(html or "", "lxml")
    raiz = _raiz(soup)
    if raiz is None:
        return []
    try:
        datos = json.loads(raiz.get("data-products") or "[]")
    except (ValueError, TypeError):
        return []
    if not isinstance(datos, list):
        return []

    salida, vistos = [], set()
    for p in datos:
        if not isinstance(p, dict):
            continue
        nombre = (p.get("name") or p.get("variantName") or "").strip()
        precio = _fmt(p.get("price"), p.get("formattedPrice"))
        if not nombre or not precio:
            continue
        url = _url_producto(p, base_url)
        if url in vistos:
            continue
        vistos.add(url)
        prod = {
            "nombre": nombre,
            "precio": precio,
            "imagen": (p.get("imageUrl") or p.get("variantImageUrl") or "").strip(),
            "url": url,
        }
        # tachado: solo si originalPrice es MAYOR que price (si no, no es rebaja)
        try:
            if int(p.get("originalPrice") or 0) > int(p.get("price") or 0):
                prod["precio_anterior"] = _fmt(p.get("originalPrice"))
        except (TypeError, ValueError):
            pass
        # sin "ean" (The Range no publica GTIN) ni "asin" (sku interno)
        salida.append(prod)
    return salida


# ── paginacion ────────────────────────────────────────────────────────────

def _con_pagina(url: str, n: int) -> str:
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k != "page"]
    if n > 1:
        q.append(("page", str(n)))
    return urlunparse(p._replace(query=urlencode(q)))


def _paginas_de_html(html: str, cat_url: str, maximo: int = 6) -> list:
    soup = BeautifulSoup(html or "", "lxml")
    raiz = _raiz(soup)
    if raiz is None:
        return []
    try:
        total = int(raiz.get("data-total-results") or 0)
    except ValueError:
        total = 0
    if total <= PRIMERA_TANDA:
        return []
    primera = PRIMERA_TANDA // POR_PAGINA + 1          # = 6
    ultima = math.ceil(total / POR_PAGINA)
    return [_con_pagina(cat_url, n)
            for n in range(primera, min(ultima, primera + maximo - 1) + 1)]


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
    objetivos = [url]
    try:
        objetivos += _paginas_de_html(_get(url), url, maximo=max_pages - 1)
    except Exception:
        pass
    for target in objetivos[:max_pages]:
        for p in scrape(target):
            if p.get("url") in vistos:
                continue
            vistos.add(p.get("url"))
            salida.append(p)
    return salida


if __name__ == "__main__":
    target = (sys.argv[1] if len(sys.argv) > 1
              else BASE + "/toys/playsets-and-toy-figures/building-blocks-and-buildable-toys/")
    print(json.dumps(scrape(target), ensure_ascii=False))
