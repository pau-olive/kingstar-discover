# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: pharmashopdiscount.com
# tecnica: HTML estatico (CMS Medialibs "mbCore"), tarjeta div.product-card.
"""[pharmashopdiscount.com] Parafarmacia francesa de descuento sobre el CMS
propietario **Medialibs / mbCore** (`/mbCore/`, `/mbThemes/`, `/mbFiles/`),
ni Shopify, ni PrestaShop, ni Magento. El listado llega entero en el HTML.

Estructura medida el 2026-10-04
-------------------------------
- La raiz `/` es solo un redirector por `navigator.language`; los listados
  viven bajo `/fr/` (tambien hay `/es/`, `/en/`, `/ru/`). Se usa `/fr/`, que es
  el mercado real de la tienda (precios en EUR, TTC).
- Listado: `div.product-list` con tarjetas `div.product-card.card`,
  **28 por pagina**. Se acota al contenedor: el tema monta un megamenu de 1675
  nodos y la ficha trae carruseles de productos relacionados con la MISMA
  tarjeta, que sin acotar entran como productos de la categoria.
- Nombre completo y en una sola pieza en `p.card-wording`
  ("BIODERMA ATODERM CREME ULTRA NOURRISSANTE LOT DE 2X500ML"); ya incluye la
  marca, asi que no hace falta pegarle `span.card-brand`.
- Precio de venta: `span.price`. El tachado va en un `<s>` hermano y se emite
  aparte como `precio_anterior` (verificado en la ficha de
  `bioderma-atoderm-creme-ultra-nourrissante-lot-de-2x500ml`: 19,88 € de venta
  frente a 23,95 € tachado, el mismo par que pinta el listado).
- **EAN**: el nombre del fichero de la imagen ES el GTIN-13
  (`/mbFiles/images/.../thumbs/198x198/3701129805824.png`) y la ficha lo
  confirma en `<span itemprop="gtin13">3701129805824</span>`. Medido: 13 de 27
  tarjetas en Bioderma/Atoderm y 29 de 44 en Avene/Solaire traen EAN en la
  imagen, y todas las comprobadas coinciden con el `gtin13` de la ficha. Solo se emite si pasa el checksum
  GTIN-8/12/13/14, no es todo ceros, no lleva prefijo de circulacion
  restringida y no huele a id interno. Las demas se publican sin `ean`.
  **Nunca `asin`**: el `productsId` del formulario es el id interno.
- Precios TTC en EUR (parafarmacia francesa; no hay ningun "HT" en la ficha).
- Paginacion: `<ul class="pagination">` con `.../index,N.html` (NO `?page=N`).

Contrato KSD: `extract_products(page)`, `discover_listing_urls(page, cat_url)`,
`scrape(url)` y bloque `__main__`.
"""
import json
import re
import sys
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.pharmashopdiscount.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.7",
}
MAX_PAGINAS = 6

_PRECIO_RE = re.compile(r"\d{1,3}(?:[.\s  ]\d{3})*,\d{2}|\d+,\d{2}")

# ── EAN / GTIN (mismo criterio que backend/app/ean_utils.py) ───────────────
_PREFIJOS_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                          "25", "26", "27", "28", "29")
_LONGITUDES_VALIDAS = (8, 12, 13, 14)


def _solo_digitos(valor):
    return "".join(c for c in str(valor or "") if c.isdigit())


def _checksum_gtin(codigo):
    c = _solo_digitos(codigo)
    if len(c) not in _LONGITUDES_VALIDAS:
        return False
    digitos = [int(x) for x in c]
    control = digitos[-1]
    cuerpo = digitos[:-1][::-1]
    suma = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == control


def _parece_id_interno(codigo):
    """Un GTIN real reparte los digitos; los ids de tienda acaban en ceros o
    repiten muy pocos digitos distintos."""
    c = _solo_digitos(codigo)
    return len(c) < 8 or len(set(c)) < 5 or c.endswith("0000")


def _normalizar_ean(valor):
    c = _solo_digitos(valor)
    if not c or len(c) not in _LONGITUDES_VALIDAS:
        return ""
    if set(c) == {"0"} or _parece_id_interno(c) or not _checksum_gtin(c):
        return ""
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _PREFIJOS_RESTRINGIDOS:
        return ""
    return c


#: el fichero de la imagen es el GTIN: ".../198x198/3701129805824.png", a
#: veces con el indice de la foto pegado ("3282770149524-01.jpg"). Verificado
#: contra el `itemprop="gtin13"` de la ficha en los dos formatos.
_EAN_IMG_RE = re.compile(
    r"/(\d{8,14})(?:-\d{1,2})?\.(?:png|jpe?g|webp|gif)(?:\?|$)", re.I)


def _ean_de_imagen(src):
    m = _EAN_IMG_RE.search(src or "")
    return _normalizar_ean(m.group(1)) if m else ""


# ── parseo ────────────────────────────────────────────────────────────────

def _texto(el):
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""


def _precio_de(el):
    m = _PRECIO_RE.search(_texto(el).replace(" ", " "))
    return (m.group(0).strip() + " €") if m else ""


def _scope(soup):
    for sel in ("div.product-list", "#product-list", "main"):
        el = soup.select_one(sel)
        if el is not None and el.select("div.product-card"):
            return el
    return soup


def _parse(html, base_url=BASE):
    soup = BeautifulSoup(html or "", "lxml")
    raiz = _scope(soup)
    out, vistos = [], set()
    for card in raiz.select("div.product-card"):
        a = card.select_one("a[href]")
        if a is None:
            continue
        url = urljoin(base_url, (a.get("href") or "").split("#")[0])
        if not url.endswith(".html") or url in vistos:
            continue
        nombre = _texto(card.select_one("p.card-wording"))
        if not nombre:
            nombre = _texto(card.select_one("[class*=card-wording]"))
        # precio de venta: span.price (el tachado vive en un <s>, no aqui)
        precio = _precio_de(card.select_one("span.price"))
        if not (nombre and precio):
            continue

        img = card.select_one(".card-image-container img") or card.select_one("img")
        imagen = ""
        if img is not None:
            imagen = (img.get("src") or img.get("data-src") or "").strip()
            if imagen:
                imagen = urljoin(BASE, imagen)

        prod = {"nombre": nombre, "precio": precio, "imagen": imagen, "url": url}
        anterior = _precio_de(card.select_one("p.card-prices s") or card.select_one("s"))
        if anterior and anterior != precio:
            prod["precio_anterior"] = anterior
        ean = _ean_de_imagen(imagen)
        if ean:
            prod["ean"] = ean
        vistos.add(url)
        out.append(prod)
    return out


def _paginas(html, base_url=BASE):
    """URLs `.../index,N.html` que publica la propia paginacion, en orden."""
    soup = BeautifulSoup(html or "", "lxml")
    vistas, orden = set(), []
    for a in soup.select("ul.pagination a.page-link, nav.pagination a"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith("#"):
            continue
        u = urljoin(base_url, href)
        if u != base_url and u not in vistas:
            vistas.add(u)
            orden.append(u)
    return orden


# ── HTTP ──────────────────────────────────────────────────────────────────

def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        if r.status_code != 200:
            return []
        html = r.text
        out = _parse(html, url)
        vistos = {p["url"] for p in out}
        for pag in _paginas(html, url)[:MAX_PAGINAS - 1]:
            r2 = c.get(pag)
            if r2.status_code != 200:
                continue
            nuevos = 0
            for p in _parse(r2.text, pag):
                if p["url"] not in vistos:
                    vistos.add(p["url"])
                    out.append(p)
                    nuevos += 1
            if not nuevos:          # paginacion que el servidor ignora
                break
    return out


# ── contrato KSD ───────────────────────────────────────────────────────────
async def extract_products(page):
    try:
        html = await page.content()
        url = page.url
    except Exception:
        return []
    return _parse(html, url)


async def discover_listing_urls(page, cat_url):
    try:
        html = await page.content()
    except Exception:
        return [cat_url]
    urls = [cat_url] + [u for u in _paginas(html, cat_url) if u != cat_url]
    return urls[:MAX_PAGINAS]


if __name__ == "__main__":
    target = (sys.argv[1] if len(sys.argv) > 1
              else BASE + "/fr/beaute/bioderma/atoderm/")
    print(json.dumps(scrape(target), ensure_ascii=False))
