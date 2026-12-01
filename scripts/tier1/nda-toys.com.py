# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: nda-toys.com
"""Scraper de nda-toys.com (NDA Toys — mayorista de juguetes, Reino Unido).

MAYORISTA, pero con **precios publicos**: comprobado lo primero (02/10/2026),
no hace falta cuenta ni login para ver precio. En cada tarjeta del listado hay
cuatro importes y se publica el que vale:

    Product Code: 5785
    Pack Size: 72
    RRP: £2.29                  <- PVP recomendado del fabricante: NO es su precio
    Unit Price £1.33            <- unitario NETO (sin IVA)
    Inc VAT: £1.60              <- unitario CON IVA  == el que se emite
    Pack Price: £95.76          <- el pack completo (72 uds): NO es unitario
    Inc VAT: £114.91            <- el pack con IVA:            NO es unitario

Es decir: la web publica el unitario **ya con IVA** al lado del neto, asi que
no hace falta forzar ninguna vista con IVA (como el `show_vat=1` de
candyhero.com) ni se falsea la rentabilidad con netos (el fallo por el que se
descartaron conrad.de / conrad.fr / kalatex.shop).

Moneda: **GBP (libras)**.

Aviso operativo (no afecta al precio, pero conviene saberlo): para **pedir**
hace falta cuenta de empresa ("Sign in to order") y la compra minima es un
pack entero (`Pack Size`), que se guarda en `pack_size` por si el consumidor
del dato quiere filtrarlo.

Plataforma: web propia (Bootstrap 5), no Shopify/Magento/PrestaShop/Shopware,
asi que no sirve ningun generico por plataforma.

Trampas evitadas
----------------
- **RRP** (PVP del fabricante, mas alto) y **Pack Price** (precio del pack
  completo) se descartan explicitamente: solo se lee el "Inc VAT" de la fila
  que empieza por "Unit Price".
- **Cabeceras**: la web da 403 con cabeceras minimas y 200 con cabeceras de
  navegador completas.
- **Imagen**: `img.cat-image[src]` ya es la definitiva (lazy nativo, sin
  placeholder); se descartan logos de marca de las secciones de marketing.
- **Nombre** completo de `h3.card-title` (no viene truncado).
- **EAN**: el LISTADO no publica codigo de barras (solo "Product Code", que es
  la referencia del fabricante, p.ej. "JLG41" o "5785" — NO es un GTIN). Por
  eso **no se emite `ean`** desde el listado, y **nunca se emite `asin`**: el
  numero de referencia de una jugueteria no es un ASIN.
- **Paginacion**: `?page=N` (validada con los enlaces `.pagination` reales).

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

BASE = "https://www.nda-toys.com"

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

_IMPORTE = re.compile(r"£\s*([\d,]+\.\d{2})")


def _texto(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""


def _fmt(bruto: str) -> str:
    bruto = (bruto or "").replace(",", "").strip()
    if not re.fullmatch(r"\d+(?:\.\d+)?", bruto):
        return ""
    v = float(bruto)
    return f"£{v:.2f}" if v > 0 else ""


def _precio_unitario_con_iva(card) -> tuple:
    """(precio_con_iva, precio_neto) de la fila "Unit Price ... Inc VAT: £X"."""
    for div in card.select("div"):
        t = _texto(div)
        if not t.lower().startswith("unit price"):
            continue
        # la fila "Unit Price" nunca lleva "Pack Price" ni "RRP" dentro
        if "pack price" in t.lower():
            continue
        m = re.search(r"inc\s*vat\s*:?\s*£\s*([\d,]+\.\d{2})", t, re.I)
        con_iva = _fmt(m.group(1)) if m else ""
        importes = _IMPORTE.findall(t)
        neto = _fmt(importes[0]) if importes else ""
        if con_iva:
            return con_iva, neto
    return "", ""


def _imagen(card, base_url: str) -> str:
    img = card.select_one("img.cat-image[src]") or card.select_one("img[src]")
    if img is None:
        return ""
    v = (img.get("src") or img.get("data-src") or "").strip()
    if not v or v.startswith("data:"):
        return ""
    if v.startswith("//"):
        v = "https:" + v
    return urljoin(base_url, v)


def _pack_size(card) -> str:
    for div in card.select("div"):
        t = _texto(div)
        m = re.match(r"pack size:?\s*(\d+)", t, re.I)
        if m:
            return m.group(1)
    return ""


def _parse(html: str, base_url: str) -> list:
    soup = BeautifulSoup(html or "", "lxml")
    tarjetas = soup.select("div.card.abdets") or soup.select("div.card.h-100")
    salida, vistos = [], set()
    for card in tarjetas:
        enlace = card.select_one('a[href*="/product/"]')
        if enlace is None:
            continue                                    # tarjeta de marketing/categoria
        url = urljoin(base_url, enlace["href"])

        nombre = _texto(card.select_one("h3.card-title")) or _texto(enlace)
        if not nombre:
            continue

        precio, neto = _precio_unitario_con_iva(card)
        if not precio:
            continue                                    # sin precio publico: se descarta

        if url in vistos:
            continue
        vistos.add(url)

        prod = {
            "nombre": nombre,
            "precio": precio,                           # unitario CON IVA
            "imagen": _imagen(card, base_url),
            "url": url,
        }
        if neto and neto != precio:
            prod["precio_sin_iva"] = neto
        pack = _pack_size(card)
        if pack:
            prod["pack_size"] = pack
        # sin "ean": el listado solo da "Product Code" (ref. de fabricante).
        # sin "asin": jamas.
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
    nums = set()
    for a in soup.select('a[href*="page="]'):
        m = re.search(r"[?&]page=(\d+)", a.get("href") or "")
        if m:
            try:
                nums.add(int(m.group(1)))
            except ValueError:
                continue
    nums = sorted(n for n in nums if n > 1)
    return [_con_pagina(cat_url, n) for n in nums[:maximo]]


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
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/1330/mattel-wholesale"
    print(json.dumps(scrape(target), ensure_ascii=False))
