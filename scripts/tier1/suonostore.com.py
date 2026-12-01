# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: suonostore.com
"""Scraper de suonostore.com (instrumentos musicales, Italia).

OJO con el host: el dominio raiz redirige a **https://shop.suonostore.com/**,
que es donde vive la tienda. Las categorias son `/c/<ruta>.html` y las fichas
`/p/<slug>.html`.

Plataforma: **WooCommerce** (tema "mediacenter"). No hay generico de
WooCommerce; los genericos `tarjeta_css` y `jsonld_itemlist` fallan aqui con
403 porque mandan cabeceras minimas (medido 02/10/2026): esta web solo responde
200 con cabeceras de navegador completas (`Sec-Fetch-*`, `sec-ch-ua*`,
`Accept` realista, `Accept-Language: it-IT`, `Upgrade-Insecure-Requests`).

Moneda: **EUR (euros)**. Los precios se publican **con IVA**: cada importe
lleva el sufijo `Iva Incl.` (`small.woocommerce-price-suffix`).

Trampas evitadas
----------------
- **Scope**: se lee SOLO `ul.products > li.product` del listado principal. La
  barra lateral tiene un widget "Prodotti scontati" en
  `ul.product_list_widget` (otra clase) cuyos articulos NO son de la categoria:
  si se leyera, entrarian rebajas de cualquier seccion como si fueran del
  listado. Tambien se descartan los `li.product-category` (tarjetas de
  subcategoria de las paginas "hub" como `/c/chitarre.html`).
- **Tachado**: WooCommerce pinta `<del>` (anterior) + `<ins>` (venta). Se
  `decompose()` el `<del>` y los `span.screen-reader-text` ("Il prezzo
  originale era: ...") ANTES de leer, y se prefiere el `<ins>`.
- **Rango "desde X"**: si el `span.price` trae dos importes sin `<ins>` (producto
  variable, "19,00 € – 29,00 €") no se puede resolver el unitario: el producto
  se descarta antes que emitir un precio falso.
- **Imagen lazyload**: `img[src]` es `assets/images/blank.gif`; la buena esta en
  `data-echo` (plugin Echo) o en el `srcset`.
- **Nombre completo** de `h2.woocommerce-loop-product__title`.
- **EAN**: la tienda NO publica GTIN (ni en listado ni en ficha: solo
  `data-product_sku`, que es referencia de fabricante tipo "AROAMT550B"). Por
  eso **no se emite `ean`** y **nunca `asin`**.
- **Paginacion**: `/page/N` anexado a la URL de categoria (`.../c/x.html/page/2`).

Verificado en ficha: AROMA AMT-550B, listado 19,00 € y la ficha cobra 19,00 €.

Contrato KSD: extract_products(page), discover_listing_urls(page, cat_url),
scrape(url) y bloque __main__.
"""
from __future__ import annotations

import json
import re
import sys
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

BASE = "https://shop.suonostore.com"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
    "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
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

_NUM = re.compile(r"(\d{1,3}(?:\.\d{3})*|\d+),(\d{2})")


def _texto(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""


def _importes(texto: str) -> list:
    """Todos los importes it-IT del texto, normalizados a float."""
    salida = []
    for m in _NUM.finditer(texto or ""):
        try:
            salida.append(float(m.group(1).replace(".", "") + "." + m.group(2)))
        except ValueError:
            continue
    return salida


def _fmt(v) -> str:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    return f"{v:.2f}".replace(".", ",") + " €"


def _precio(card) -> tuple:
    """(precio_venta, precio_anterior). Lista vacia de importes -> ("", "")."""
    bloque = card.select_one("span.price, .mc-price-wrapper")
    if bloque is None:
        return "", ""
    bloque = bloque.__copy__()
    for basura in bloque.select("span.screen-reader-text, .woocommerce-price-suffix"):
        basura.decompose()

    ins = bloque.select_one("ins")
    dele = bloque.select_one("del")
    if ins is not None:
        venta = _importes(_texto(ins))
        anterior = _importes(_texto(dele)) if dele is not None else []
        if not venta:
            return "", ""
        return _fmt(venta[0]), (_fmt(anterior[0]) if anterior else "")

    if dele is not None:
        dele.decompose()
    vals = _importes(_texto(bloque))
    if not vals:
        return "", ""
    if len(set(vals)) > 1:
        # "19,00 € – 29,00 €": rango de variantes sin unitario resoluble
        return "", ""
    return _fmt(vals[0]), ""


#: imagenes que NO son del producto. Medido el 2026-10-04 en
#: /c/bassi/bassi-elettrici-4-corde.html: el PRIMER <img> de cada tarjeta es el
#: badge del widget de financiacion "heylight"
#: (storage.googleapis.com/heidi-public-images/heylight_assets/heylight_pill_white_on_red.svg),
#: identico en los 21 productos. La foto buena vive en /wp-content/uploads/.
BAD_IMG = ("blank.gif", "heidi-public-images", "heylight", "placeholder",
           "no-image", "noimage", "spacer.gif", "1x1.", "transparent.")


def _img_mala(v: str) -> bool:
    low = (v or "").lower()
    return not low or low.startswith("data:") or any(b in low for b in BAD_IMG)


def _imagen(card, base_url: str) -> str:
    for img in card.select("img"):
        for attr in ("data-echo", "data-src", "data-lazy-src"):
            v = (img.get(attr) or "").strip()
            if not _img_mala(v):
                return urljoin(base_url, "https:" + v if v.startswith("//") else v)
        srcset = (img.get("data-srcset") or img.get("srcset") or "").strip()
        if srcset:
            cands = [p.strip().split(" ")[0] for p in srcset.split(",") if p.strip()]
            cands = [c for c in cands if not _img_mala(c)]
            if cands:
                v = cands[0]
                return urljoin(base_url, "https:" + v if v.startswith("//") else v)
        v = (img.get("src") or "").strip()
        if not _img_mala(v):
            return urljoin(base_url, "https:" + v if v.startswith("//") else v)
    return ""


def _parse(html: str, base_url: str) -> list:
    soup = BeautifulSoup(html or "", "lxml")
    # scope: SOLO el grid del listado (ul.products), nunca ul.product_list_widget
    tarjetas = []
    for ul in soup.select("ul.products"):
        tarjetas.extend(ul.select(":scope > li.product"))
    if not tarjetas:
        tarjetas = [li for li in soup.select("li.product")
                    if "product_list_widget" not in " ".join(
                        (li.parent.get("class") or []) if li.parent else [])]

    salida, vistos = [], set()
    for card in tarjetas:
        clases = card.get("class") or []
        if "product-category" in clases:
            continue                                   # tarjeta de subcategoria
        enlace = (card.select_one("a.woocommerce-loop-product__link[href]")
                  or card.select_one('a[href*="/p/"]')
                  or card.select_one("a[href]"))
        if enlace is None:
            continue
        url = urljoin(base_url, enlace["href"])
        if "/p/" not in urlparse(url).path:
            continue

        nombre = (_texto(card.select_one("h2.woocommerce-loop-product__title"))
                  or _texto(card.select_one(".product-title")))
        if not nombre:
            img = card.select_one("img[alt]")
            nombre = (img.get("alt") or "").strip() if img else ""
        if not nombre:
            continue

        precio, anterior = _precio(card)
        if not precio:
            continue

        if url in vistos:
            continue
        vistos.add(url)

        prod = {
            "nombre": nombre,
            "precio": precio,                          # con IVA ("Iva Incl.")
            "imagen": _imagen(card, base_url),
            "url": url,
        }
        if anterior and anterior != precio:
            prod["precio_anterior"] = anterior
        # sin "ean" (la tienda no publica GTIN) ni "asin" (sku de fabricante)
        salida.append(prod)
    return salida


# ── paginacion ────────────────────────────────────────────────────────────

def _con_pagina(url: str, n: int) -> str:
    base = re.sub(r"/page/\d+/?$", "", url.rstrip("/"))
    return base if n <= 1 else f"{base}/page/{n}"


def _paginas_de_html(html: str, cat_url: str, maximo: int = 5) -> list:
    soup = BeautifulSoup(html or "", "lxml")
    nums = set()
    for a in soup.select('a[href*="/page/"]'):
        m = re.search(r"/page/(\d+)", a.get("href") or "")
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
        prods = scrape(_con_pagina(url, n))
        nuevos = [p for p in prods if p.get("url") not in vistos]
        if n > 1 and not nuevos:
            break
        vistos.update(p.get("url") for p in prods)
        salida.extend(nuevos)
    return salida


if __name__ == "__main__":
    target = (sys.argv[1] if len(sys.argv) > 1
              else BASE + "/c/chitarre/accordatori-metronomi-chitarre.html")
    print(json.dumps(scrape(target), ensure_ascii=False))
