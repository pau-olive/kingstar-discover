# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: direct-powertools.co.uk
# tecnica: HTML estatico (plataforma Oxatis / PlatinumBuilder, ASP clasico).
"""[direct-powertools.co.uk] Tienda Ryobi de CBS Power Tools (UK) sobre
**Oxatis / PlatinumBuilder** (`<meta name="generator" content="Oxatis">`,
rutas `PBSCCatalog.asp`, clases `PB*`). Ni Shopify, ni Magento, ni PrestaShop.
El listado llega entero en el HTML, sin XHR (el angular `oxApps` que carga la
pagina es solo el carrito y el chat).

Estructura medida el 2026-10-04
-------------------------------
- Listado: **`tr.viewItemList`** y, dentro, una celda `td.oxcell` por producto
  con `data-pdt-id` / `data-pdt-sku`. Acotar a `tr.viewItemList` es lo que
  separa el listado del cross-sell: en la ficha hay 3 celdas `data-pdt-id` de
  "productos relacionados" y **ninguna** dentro de `tr.viewItemList` (medido),
  asi que con el scope no se cuela ni una.
- Nombre completo: el `title` del enlace de `div.PBItemName` (el `h3.PBMainTxt`
  coincide, pero el atributo es el que no se trunca nunca).
- **Precio de venta: `meta[itemprop="price"]` de la propia tarjeta.** En rebaja
  la tarjeta pinta
    <div class="PBStrike">£ 21.95</div><span class="PBSalesPrice">£ 15.95</span>
    <meta itemprop="price" content="15.95"/>
  → el tachado vive en `div.PBStrike` (clase propia, no `<s>`/`<strike>`) y se
  emite aparte como `precio_anterior`. Verificado en la ficha de RAC125:
  15,95 £ de venta y 21,95 £ tachado, el mismo par que el listado.
- **Trampa de la codificacion/entidad**: la pagina es `ISO-8859-1` y escribe la
  libra como `&pound;`, asi que contar "£" sobre el HTML crudo da 0 y la web
  parece "sin precios". Se decodifica con el charset de la cabecera y se parsea
  siempre con BeautifulSoup, que desescapa la entidad.
- Imagen: `img.imgthumbnail` con ruta **relativa sin barra inicial**
  ("Files/103701/Img/05/R18DDP2-0-100.jpg").
- **Moneda GBP, precios con IVA**: la ficha dice literalmente "All prices
  include VAT @ 20%".
- **Sin `ean`**: el `data-pdt-sku` es la referencia del fabricante
  ("R18DDP2-0", "RAC125") y no un GTIN. El `gtin13` solo existe en el JSON-LD
  de la ficha, no en el listado, y sacarlo costaria una peticion por producto.
  **Nunca `asin`**: el `data-pdt-id` es el id interno de Oxatis.
- **Sin paginacion que resolver**: medido en 9 categorias (7-60 productos), el
  listado entra siempre en una pagina y no aparece ningun `PBCATGoToPage(N)`.
  Cuando lo hubiera, Oxatis pagina por POST del formulario `MForm`
  (`ActionID=67174656`, `PBCATPgIdx=N`), no por querystring.

Contrato KSD: `extract_products(page)`, `discover_listing_urls(page, cat_url)`,
`scrape(url)` y bloque `__main__`.
"""
import json
import re
import sys
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.direct-powertools.co.uk"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
}

_NUM_RE = re.compile(r"\d{1,3}(?:,\d{3})*(?:\.\d{2})?|\d+(?:\.\d{2})?")


def _texto(el):
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""


def _fmt_gbp(valor):
    """'15.95' -> '£15.95'. Sin separador de miles, para que el normalizador
    de KSD no pueda confundir 1.234 con 1,234."""
    txt = str(valor or "").strip()
    m = _NUM_RE.search(txt.replace(" ", " "))
    if not m:
        return ""
    num = m.group(0).replace(",", "")
    try:
        return f"£{float(num):.2f}"
    except ValueError:
        return ""


def _precio_de_meta(card):
    meta = card.select_one('meta[itemprop="price"]')
    if meta is not None and (meta.get("content") or "").strip():
        return _fmt_gbp(meta.get("content"))
    return _fmt_gbp(_texto(card.select_one("span.PBSalesPrice")))


def _scope(soup):
    """Filas del listado. Sin esto entrarian las celdas de cross-sell de la
    ficha (3 medidas), que no son productos de la categoria."""
    filas = soup.select("tr.viewItemList")
    return filas if filas else []


def _parse(html, base_url=BASE):
    soup = BeautifulSoup(html or "", "lxml")
    out, vistos = [], set()
    for fila in _scope(soup):
        for card in fila.select("[data-pdt-id]"):
            a = card.select_one("div.PBItemName a[href]") or card.select_one("a[href]")
            if a is None:
                continue
            href = (a.get("href") or "").split("#")[0].strip()
            if not href:
                continue
            url = urljoin(base_url, href)
            if url in vistos:
                continue
            nombre = re.sub(r"\s+", " ", (a.get("title") or "")).strip()
            if not nombre:
                nombre = _texto(card.select_one("h3.PBMainTxt")) or _texto(a)
            precio = _precio_de_meta(card)
            if not (nombre and precio):
                continue

            img = card.select_one("img.imgthumbnail") or card.select_one("img")
            imagen = ""
            if img is not None:
                imagen = (img.get("src") or img.get("data-src") or "").strip()
                if imagen:
                    imagen = urljoin(base_url, imagen)

            prod = {"nombre": nombre, "precio": precio,
                    "imagen": imagen, "url": url}
            anterior = _fmt_gbp(_texto(card.select_one("div.PBStrike")))
            if anterior and anterior != precio:
                prod["precio_anterior"] = anterior
            # sin `ean` (el SKU es referencia de fabricante) y nunca `asin`
            vistos.add(url)
            out.append(prod)
    return out


# ── HTTP ──────────────────────────────────────────────────────────────────

def _texto_de(resp):
    """Fuerza el charset de la cabecera (ISO-8859-1 aqui)."""
    ct = resp.headers.get("content-type", "")
    m = re.search(r"charset=([\w-]+)", ct, re.I)
    enc = m.group(1) if m else "iso-8859-1"
    try:
        return resp.content.decode(enc, errors="replace")
    except LookupError:
        return resp.content.decode("iso-8859-1", errors="replace")


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        if r.status_code != 200:
            return []
        return _parse(_texto_de(r), str(r.url))


# ── contrato KSD ───────────────────────────────────────────────────────────
async def extract_products(page):
    try:
        html = await page.content()
        url = page.url
    except Exception:
        return []
    return _parse(html, url)


async def discover_listing_urls(page, cat_url):
    # Oxatis pagina por POST del formulario; aqui ninguna categoria pagina.
    return [cat_url]


if __name__ == "__main__":
    target = (sys.argv[1] if len(sys.argv) > 1
              else BASE + "/drill-drivers-c102x2256560")
    print(json.dumps(scrape(target), ensure_ascii=False))
