# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: otto.de
"""otto.de — storefront propio de OTTO ("reptile", componentes Svelte y web
components `oc-*`/`ofc-*`), NO es Magento/Shopware/SFCC. El listado de
categoria SI viene servido en el HTML: httpx basta, no hace falta navegador.

De donde sale el dato: cada tarjeta de la rejilla publica su propio
`<script type="application/ld+json">` con `@type: Product`
(`name`, `url`, `image`, `offers.price`, `offers.priceCurrency`). Es la fuente
mas fiable porque el `<span class="reptile-product-title">` del DOM viene
RECORTADO (en la categoria de calefactores, "Brandson Keramikheizlufter
Heizlufter mit Fernbedienung & Thermostat, energiesparend & leise" frente al
nombre completo del JSON-LD, que ademas lleva vatios y modelo).

Trampas de otto.de que esto evita:
- UVP: la tarjeta muestra "56,90 € UVP 99,99 €". El UVP es el precio
  recomendado del fabricante y vive en
  `ofc-pricing-item-v1[suggested-retail-price]`; el de venta es
  `retail-price` (en CENTIMOS) y es el que coincide con `offers.price`
  del JSON-LD. Se contrasta uno contra otro y manda el visible.
- PATROCINADOS DUPLICADOS: las primeras tarjetas se repiten mas abajo como
  resultado organico (`data-origin="sponsored"` y luego normal), asi que el
  mismo `data-product-id` sale dos veces. Se deduplica por URL de ficha sin el
  `variationId`.
- No se emite `ean`: el JSON-LD de la rejilla no trae `gtin*`;
  `data-article-number` / `data-product-id` son referencias internas de OTTO
  (S0D1Z029BIG), no GTIN. `asin` NUNCA se emite.

Moneda: EUR, precio de venta con IVA (B2C aleman). Se emite con su simbolo y
sin convertir.

Paginacion: NO se construye. Comprobado contra
`/baumarkt/heizung/heizgeraete/heizluefter/`: `?page=2`, `?p=2`, `?o=18` y
`?l=we&o=18` devuelven exactamente los mismos productos de la pagina 1
(paginacion muerta; el resto del catalogo lo carga la rejilla por scroll).
`discover_listing_urls` devuelve solo las URLs que el propio DOM enlace.
"""
import json
import re
import sys
import time
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.otto.de"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}

_PRECIO_RE = re.compile(r"\d[\d.\s ]*,\d{2}\s*€")


def _limpia(txt):
    return re.sub(r"\s+", " ", (txt or "").replace("\xa0", " ")).strip()


def _fmt(valor):
    s = f"{float(valor):,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")
    return f"{s} €"


def _sin_variacion(url):
    """URL de ficha sin `?variationId=`: clave de deduplicacion."""
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, p.path, "", ""))


def _precio_visible(tile):
    """Precio de VENTA de la tarjeta, nunca el UVP.

    `ofc-pricing-item-v1` lleva `retail-price` en centimos y
    `suggested-retail-price` (UVP) aparte. El bloque `.reptile-pricing-item__seo`
    imprime los dos: el primero es el de venta y el segundo va prefijado con
    "UVP", asi que se descarta cualquier importe cuyo texto lleve "UVP".
    """
    nodo = tile.select_one("ofc-pricing-item-v1")
    if nodo is not None:
        bruto = nodo.get("retail-price")
        if bruto and str(bruto).strip().isdigit():
            return _fmt(int(str(bruto).strip()) / 100.0)
    for sp in tile.select(".reptile-pricing-item__seo span"):
        txt = _limpia(sp.get_text(" ", strip=True))
        if "UVP" in txt.upper():
            continue
        m = _PRECIO_RE.search(txt)
        if m:
            return _limpia(m.group(0))
    return ""


def _tarjetas_por_url(soup):
    """{url_ficha_sin_variacion: tarjeta} para contrastar el precio del JSON-LD."""
    mapa = {}
    for tile in soup.select("article.reptile-tile-item, [data-qa='reptile-product-tile']"):
        a = tile.select_one("a[href*='/p/']")
        if a is None:
            continue
        mapa.setdefault(_sin_variacion(urljoin(BASE, a.get("href") or "")), tile)
    return mapa


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    base = base_url or BASE
    tiles = _tarjetas_por_url(soup)
    out, vistos = [], set()
    for sc in soup.select('script[type="application/ld+json"]'):
        crudo = sc.string or sc.get_text() or ""
        if '"Product"' not in crudo:
            continue
        try:
            datos = json.loads(crudo, strict=False)
        except ValueError:
            continue
        for d in (datos if isinstance(datos, list) else [datos]):
            if not isinstance(d, dict) or d.get("@type") != "Product":
                continue
            nombre = _limpia(d.get("name"))
            url = urljoin(base, (d.get("url") or "").strip())
            clave = _sin_variacion(url)
            if not nombre or not url or clave in vistos:
                continue
            ofertas = d.get("offers") or {}
            if isinstance(ofertas, list):
                ofertas = ofertas[0] if ofertas else {}
            precio = ofertas.get("price") if isinstance(ofertas, dict) else None
            texto = ""
            tile = tiles.get(clave)
            if tile is not None:
                texto = _precio_visible(tile)          # manda lo que ve el cliente
            if not texto and precio is not None:
                try:
                    texto = _fmt(precio)
                except (TypeError, ValueError):
                    texto = ""
            if not texto:
                continue
            imagen = d.get("image") or ""
            if isinstance(imagen, list):
                imagen = imagen[0] if imagen else ""
            if isinstance(imagen, dict):
                imagen = imagen.get("url") or ""
            vistos.add(clave)
            out.append({"nombre": nombre, "precio": texto,
                        "imagen": urljoin(base, str(imagen)) if imagen else "",
                        "url": url})
    return out


# ── puntos de entrada del contrato KSD ──────────────────────────────────────
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    """Solo las paginas que el propio DOM enlace: ?page=N esta muerto en otto.de."""
    try:
        html = await page.content()
    except Exception:
        html = ""
    if not html:
        try:
            with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
                html = c.get(cat_url).text
        except Exception:
            return [cat_url]
    soup = BeautifulSoup(html, "lxml")
    urls = [cat_url]
    for a in soup.select("a[rel=next][href], nav[aria-label*='eite'] a[href]"):
        u = urljoin(cat_url or BASE, a.get("href") or "")
        if u and u not in urls:
            urls.append(u)
    return urls[:20]


def scrape(url):
    """Con un reintento: otto.de estrangula peticiones seguidas y devuelve de
    vez en cuando la pagina sin el bloque de tarjetas (0 productos)."""
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
        for intento in (0, 1):
            r = c.get(url)
            r.raise_for_status()
            prods = _parse(r.text, str(r.url))
            if prods or intento:
                return prods          # si no hay dato fresco: lista VACIA
            time.sleep(3)
    return []


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(target), ensure_ascii=False))
