# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: fotokoch.de
"""fotokoch.de (Foto Koch, Dusseldorf) — tienda propia alemana (plantillas `dw-`,
URLs `/<slug>_<id>.html`), NO es Magento, Shopware, PrestaShop ni Shopify.
El listado viene servido en el HTML: httpx basta.

De donde sale el dato: CADA tarjeta del listado lleva su propio
`<script type="application/ld+json">` con `@type: Product` y
`offers.price` / `offers.priceCurrency`. Es la unica fuente limpia, porque el
precio visible de la tarjeta esta destrozado a proposito:

    <span class="bold price">299,<sup>99</sup> bis 399,-</span>

o sea: el numero partido en entero + `<sup>` de centimos, SIN simbolo de euro, y
encima un RANGO "X bis Y" cuando el articulo tiene variantes. Leer eso como
texto da "299,99" en el mejor caso y "299" en el peor. El JSON-LD del articulo
da 299.99 exacto, y se ha verificado contra la ficha
(`/DJI-Osmo-Pocket-3-Standard_65283.html` publica el mismo 299.99).

SCOPE `#listenseite_liste` — imprescindible. La misma pagina trae otras seis
rejillas `#bundles_liste` con 20 PACKS de cross-sell ("Bundles") que no son
articulos de la categoria, mas `#topmarken-liste` y `#listenseite_teaser`. Sin
acotar, el scraper devolvia mas bundles que productos.

Trampas de precio evitadas al ir por el JSON-LD del propio articulo:
- `.uvp-price`: "UVP * 429,- bis 439,-" -> precio recomendado del fabricante.
- `.guenstigster-preis-info`: el precio mas bajo de los ultimos 30 dias
  (Omnibus), que no es el precio de venta.
- `.preis-nach-aktionen` / "Sie zahlen": precio despues de cashback y acciones
  del fabricante, que no es lo que se cobra en caja.
- `.other-varianten-item`: los precios de las OTRAS variantes del articulo
  (549,-, 567,69...), que viven dentro de la misma tarjeta.

Moneda: EUR con IVA (B2C aleman; las fichas rematan con "inkl. MwSt.").
Se emite con su simbolo y sin convertir.

EAN: el JSON-LD trae `sku` (numero de articulo de Foto Koch) y `mpn`
(referencia del fabricante, p.ej. CP.OS.00000662.01), NINGUNO es un GTIN, asi
que no se emite `ean`. `asin` NUNCA se emite.

Paginacion: no hay. Comprobado en `/action-cams.html`: `?page=N`, `?seite=N`,
`?p=N` y `?start=N` devuelven los mismos 15 articulos de la primera pagina
(paginacion muerta); el catalogo se reparte en subcategorias enlazadas con
`#weitere`. `discover_listing_urls` solo emite lo que el DOM enlace de verdad.
"""
import json
import re
import sys
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.fotokoch.de"
SCOPE = "#listenseite_liste"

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
}


def _limpia(txt):
    return re.sub(r"\s+", " ", (txt or "").replace("\xa0", " ")).strip()


def _fmt(valor):
    s = f"{float(valor):,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")
    return f"{s} €"


def _ld(item):
    sc = item.select_one('script[type="application/ld+json"]')
    if sc is None:
        return {}
    crudo = sc.string or sc.get_text() or ""
    try:
        d = json.loads(crudo, strict=False)
    except ValueError:
        return {}
    for x in (d if isinstance(d, list) else [d]):
        if isinstance(x, dict) and x.get("@type") == "Product":
            return x
    return {}


def _imagen(ld, item, base):
    img = ld.get("image")
    if isinstance(img, list):
        img = img[0] if img else ""
    if isinstance(img, dict):
        img = img.get("url") or ""
    img = _limpia(img)
    if img:
        return urljoin(base, img)
    # el <img> real vive dentro de un <noscript> (lazyload): mejor el srcset
    for el in item.select("noscript img, img"):
        mejor, ancho = "", -1
        for parte in (el.get("srcset") or "").split(","):
            trozos = parte.strip().split()
            if not trozos:
                continue
            w = int(re.sub(r"\D", "", trozos[-1]) or 0) if len(trozos) > 1 else 0
            if w > ancho:
                mejor, ancho = trozos[0], w
        if mejor:
            return urljoin(base, mejor)
        src = _limpia(el.get("src") or "")
        if src and not src.startswith("data:"):
            return urljoin(base, src)
    return ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    base = base_url or BASE
    cajas = soup.select(SCOPE)
    out, vistos = [], set()
    for caja in cajas:
        for item in caja.select(".product-item"):
            ld = _ld(item)
            nombre = _limpia(ld.get("name"))
            ofertas = ld.get("offers") or {}
            if isinstance(ofertas, list):
                ofertas = ofertas[0] if ofertas else {}
            precio = ofertas.get("price") if isinstance(ofertas, dict) else None
            url = _limpia(ofertas.get("url") if isinstance(ofertas, dict) else "")
            if not url:
                a = item.select_one("a[href*='.html']")
                url = _limpia(a.get("href")) if a is not None else ""
            url = urljoin(base, url) if url else base
            try:
                texto = _fmt(str(precio).strip()) if precio not in (None, "") else ""
            except (TypeError, ValueError):
                texto = ""
            if not (nombre and texto) or url in vistos:
                continue
            vistos.add(url)
            out.append({"nombre": nombre, "precio": texto,
                        "imagen": _imagen(ld, item, base), "url": url})
    return out


# ── puntos de entrada del contrato KSD ──────────────────────────────────────
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    """Solo paginas enlazadas de verdad: ?page=N en fotokoch.de esta muerto."""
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
    for a in soup.select("a[rel=next][href], .pagination a[href], .blaetter a[href]"):
        u = urljoin(cat_url or BASE, a.get("href") or "")
        if u and u not in urls:
            urls.append(u)
    return urls[:20]


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(target), ensure_ascii=False))
