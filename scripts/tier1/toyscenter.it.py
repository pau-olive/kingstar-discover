# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: toyscenter.it
"""Scraper de listados de toyscenter.it (KingStar Discover).

Plataforma REAL: **WooCommerce** (tema propio con Tailwind + Alpine.js), no
Magento como decia la huella del barrido. El listado SI viene en el HTML, pero
el precio no esta en texto plano: cada tarjeta es un componente Alpine

    <div class="tw-relative" x-data='ProductCard({ ...json... }, null)'>

y Alpine pinta `product.price` / `product.previous_price` en el DOM del
navegador. Asi que el JSON de ese atributo **es** el precio visible, y se puede
leer con httpx sin navegador (tier1).

Reglas de precio (medidas en /puzzle/puzzle-1000-pezzi y
/giochi-di-costruzione/mattoncini, 48 tarjetas, 20 rebajadas):

- `price` es el precio de VENTA ya formateado ("404,99 €").
- `previous_price` es el **tachado** (vacio si no hay rebaja) y `discounts`
  trae el "-10%". Ninguno de los dos se publica.
  Verificado en ficha: listado 404,99 € / tachado 449,99 € =
  ficha JSON-LD `"price":404.99` con el 449,99 tachado al lado.
- NO se usa `data-gtm4wp_product_price` ni `data-analytics-item.price`: son
  los importes de analitica y en los articulos rebajados pueden traer el
  precio anterior (en el primer puzzle coincidian, pero no es garantia).
- `is_variable: true` (precio "da X €") se descarta: no se puede saber de que
  variante es el importe.

EAN: el `sku` de esta tienda es su codigo interno de 9 cifras
(146616601, 160079901), **no** un GTIN — no se emite `ean`. Nunca `asin`.

Paginacion: WooCommerce, `<cat>/page/N/`.

Contrato KSD: extract_products(page), discover_listing_urls(page, cat_url),
scrape(url) y bloque __main__.
"""
import json
import re
import sys
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.toyscenter.it"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "sec-ch-ua": '"Chromium";v="129", "Not=A?Brand";v="8", "Google Chrome";v="129"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

_PRECIO_RE = re.compile(r"\d[\d.\s]*(?:,\d{1,2})?\s*€")


def _json_productcard(xdata: str):
    """Primer objeto JSON del `x-data='ProductCard({...}, null)'`.

    Se recorre contando llaves porque el JSON lleva objetos anidados
    (`backorder_data`) y un `\\{.*?\\}` no vale.
    """
    if not xdata:
        return None
    i = xdata.find("ProductCard(")
    if i < 0:
        return None
    j = xdata.find("{", i)
    if j < 0:
        return None
    depth = 0
    en_cadena = False
    escapado = False
    for k in range(j, len(xdata)):
        ch = xdata[k]
        if en_cadena:
            if escapado:
                escapado = False
            elif ch == "\\":
                escapado = True
            elif ch == '"':
                en_cadena = False
            continue
        if ch == '"':
            en_cadena = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(xdata[j:k + 1])
                except ValueError:
                    return None
    return None


def _imagen(card, base):
    img = card.select_one("img[src]")
    if img is None:
        return ""
    src = (img.get("src") or "").strip()
    if src and not src.startswith("data:"):
        return urljoin(base, src)
    return ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    base = base_url or BASE
    # SCOPE: solo el grid del listado. Fuera quedan los carruseles de
    # "ti potrebbero interessare" y los bloques de portada, que tambien
    # montan ProductCard y no son de la categoria.
    scopes = soup.select("div.products")
    if not scopes:
        return []
    out, vistos = [], set()
    for sc in scopes:
        for card in sc.select("div[x-data]"):
            d = _json_productcard(card.get("x-data") or "")
            if not d:
                continue
            if d.get("is_variable"):
                continue            # "da X €": variante desconocida
            precio = str(d.get("price") or "").strip()
            if not _PRECIO_RE.search(precio):
                continue
            nombre = re.sub(r"\s+", " ", str(d.get("name") or "")).strip()
            url = (d.get("link") or "").strip()
            if not (nombre and url) or url in vistos:
                continue
            vistos.add(url)
            out.append({
                "nombre": nombre,
                "precio": _PRECIO_RE.search(precio).group(0).strip(),
                "imagen": _imagen(card, base),
                "url": urljoin(base, url),
            })
    return out


def _urls_paginas(html, cat_url):
    """URLs de las paginas siguientes (WooCommerce: <cat>/page/N/)."""
    base = re.sub(r"/page/\d+/?$", "/", cat_url or "")
    if not base.endswith("/"):
        base += "/"
    nums = {1}
    for m in re.finditer(r"/page/(\d+)/?", html or ""):
        try:
            nums.add(int(m.group(1)))
        except ValueError:
            pass
    ultima = min(max(nums), 30)
    return [f"{base}page/{n}/" for n in range(2, ultima + 1)]


# ── contrato KSD ──────────────────────────────────────────────────────────
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    try:
        html = await page.content()
    except Exception:
        html = ""
    if not html:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
            html = c.get(cat_url).text
    return [cat_url] + _urls_paginas(html, cat_url or page.url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(target), ensure_ascii=False))
