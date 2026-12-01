# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: hmv.com
"""Scraper de hmv.com (musica, peliculas, libros, tech — Reino Unido).

Plataforma: web propia sobre Kentico (.NET), NO es Shopify/Magento/PrestaShop,
asi que ninguno de los genericos por plataforma sirve. El listado SI viene
renderizado en el HTML, con microdatos schema.org/Product por tarjeta.

Moneda: **GBP (libras)**. La ficha declara `meta[itemprop=priceCurrency]`
(content="GBP") en cada tarjeta y de ahi se lee; hmv tiene selector de divisa
en la cabecera, asi que el simbolo se deriva de lo que declare la pagina y
nunca se cablea un "£" a ciegas.

Cabeceras: hmv devuelve **403 con cabeceras minimas** y 200 con cabeceras de
navegador completas (`Sec-Fetch-*`, `sec-ch-ua*`, `Accept` realista,
`Accept-Language: en-GB`, `Upgrade-Insecure-Requests`). Medido 02/10/2026.

Trampas evitadas
----------------
- **Scope**: se acota a `.js-product-list` / `.prod-listing__prods__body`. Fuera
  de ese contenedor hay carruseles de campania (`.cta-event-item`) cuyos
  `alt` de imagen llevan textos como "Was £159.99 Now £119.99": si se leyera la
  pagina entera entrarian como productos con precio falso.
- **Tachado**: el precio de venta es `p.prod__meta` / `meta[itemprop=price]`.
  El anterior va en un `<p class="prod__was">was £X</p>` **hermano**, que no se
  lee nunca (se emite aparte como `precio_anterior`).
- **Imagen lazyload**: `img[src]` es un placeholder; la buena esta en
  `data-src` (cdn.hmv.com). Tambien se acepta el `srcset` del `<noscript>`.
- **Nombre**: `h2.prod__heading a` viene completo (no truncado).
- **EAN**: el listado NO publica GTIN (solo un `data-sku` interno de hmv). Por
  eso **no se emite `ean`** y **nunca se emite `asin`**: el sku de hmv no es
  ninguno de los dos y provocaria matches falsos contra Amazon.
- **Paginacion**: `?page=N`, validada (pagina 1 y 3 no solapan).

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

BASE = "https://hmv.com"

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

_SIMBOLO = {"GBP": "£", "EUR": "€", "USD": "$"}

_GRID_SELECTORES = (".js-product-list", ".prod-listing__prods__body",
                    ".prod-listing__prods", ".prod-listing")


# ── utilidades ────────────────────────────────────────────────────────────

def _texto(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""


def _fmt_precio(valor: str, moneda: str) -> str:
    valor = (valor or "").strip().replace(",", "")
    if not re.fullmatch(r"\d+(?:\.\d+)?", valor):
        return ""
    sim = _SIMBOLO.get(moneda.upper(), "")
    num = f"{float(valor):.2f}"
    return f"{sim}{num}" if sim else f"{num} {moneda.upper()}"


def _precio_de_texto(texto: str) -> str:
    """Primer importe con simbolo del texto de la tarjeta (fallback)."""
    m = re.search(r"([£€$])\s*([\d,]+(?:\.\d{2})?)", texto or "")
    if not m:
        return ""
    return f"{m.group(1)}{m.group(2).replace(',', '')}"


def _imagen(card, base_url: str) -> str:
    for img in card.select("img"):
        clases = " ".join(img.get("class") or [])
        if "placeholder" in clases.lower():
            continue
        for attr in ("data-src", "data-original", "src"):
            v = (img.get(attr) or "").strip()
            if v and "loading_spinner" not in v and not v.startswith("data:"):
                if v.startswith("//"):
                    v = "https:" + v
                return urljoin(base_url, v)
        srcset = (img.get("data-srcset") or img.get("srcset") or "").strip()
        if srcset:
            cands = [p.strip().split(" ")[0] for p in srcset.split(",") if p.strip()]
            if cands:
                v = cands[-1]
                if v.startswith("//"):
                    v = "https:" + v
                return urljoin(base_url, v)
    meta = card.select_one('meta[itemprop="image"][content]')
    if meta:
        v = meta["content"].strip()
        if v.startswith("//"):
            v = "https:" + v
        return v
    return ""


def _grid(soup):
    for sel in _GRID_SELECTORES:
        root = soup.select_one(sel)
        if root and root.select("div.prod-listing__prod, article.prod"):
            return root
    return None


# ── parseo ────────────────────────────────────────────────────────────────

def _parse(html: str, base_url: str) -> list:
    soup = BeautifulSoup(html or "", "lxml")
    root = _grid(soup)
    if root is None:
        return []

    tarjetas = root.select("div.prod-listing__prod") or root.select("article.prod")
    salida, vistos = [], set()
    for card in tarjetas:
        enlace = (card.select_one("h2.prod__heading a[href]")
                  or card.select_one("a.js-prod-link[href]")
                  or card.select_one("a[href]"))
        if not enlace:
            continue
        url = urljoin(base_url, enlace["href"])

        nombre = _texto(card.select_one('[itemprop="name"]')) or _texto(enlace)
        if not nombre:
            continue

        # precio de VENTA: meta[itemprop=price] dentro del bloque Offer
        moneda = ""
        mc = card.select_one('meta[itemprop="priceCurrency"][content]')
        if mc:
            moneda = mc["content"].strip().upper()
        precio = ""
        mp = card.select_one('[itemprop="offers"] meta[itemprop="price"][content]')
        if mp is None:
            mp = card.select_one('meta[itemprop="price"][content]')
        if mp is not None:
            precio = _fmt_precio(mp["content"], moneda or "GBP")
        if not precio:
            # fallback: el <p class="prod__meta"> (NUNCA prod__was, que es hermano)
            precio = _precio_de_texto(_texto(card.select_one("p.prod__meta")))
        if not precio:
            continue

        anterior = ""
        w = card.select_one("p.prod__was")
        if w:
            anterior = _precio_de_texto(_texto(w))

        prod = {
            "nombre": nombre,
            "precio": precio,
            "imagen": _imagen(card, base_url),
            "url": url,
        }
        if anterior and anterior != precio:
            prod["precio_anterior"] = anterior
        # sin "ean": hmv no publica GTIN en el listado.
        # sin "asin": el data-sku de hmv no es un ASIN.
        if url in vistos:
            continue
        vistos.add(url)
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
    nav = soup.select_one("nav.pagination, nav.js-pagination")
    total_pag = 0
    if nav is not None:
        try:
            total = int(nav.get("data-total-records") or 0)
            por_pag = int(nav.get("data-records-per-page") or 0)
            if total and por_pag:
                total_pag = -(-total // por_pag)
        except ValueError:
            total_pag = 0
        if not total_pag:
            nums = []
            for a in nav.select("a[data-page]"):
                try:
                    nums.append(int(a["data-page"]))
                except (ValueError, KeyError):
                    continue
            total_pag = max(nums) if nums else 0
    if total_pag <= 1:
        return []
    return [_con_pagina(cat_url, n) for n in range(2, min(total_pag, maximo) + 1)]


# ── HTTP ──────────────────────────────────────────────────────────────────

def _get(url: str) -> str:
    with httpx.Client(timeout=40, follow_redirects=True, headers=HEADERS) as c:
        r = c.get(url)
        r.raise_for_status()
        r.encoding = r.encoding or "utf-8"
        return r.text


# ── contrato KSD ──────────────────────────────────────────────────────────

async def extract_products(page):
    """Productos de la pagina ya cargada por el worker. Sin dato fresco, []."""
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
    """Listado + ?page=N siguientes, comprobando que no solapan."""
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
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/store/music/vinyl"
    print(json.dumps(scrape(target), ensure_ascii=False))
