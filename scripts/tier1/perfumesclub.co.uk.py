# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: perfumesclub.co.uk
#
# Perfume's Club UK (perfumesclub.co.uk) — misma plataforma propia que
# perfumesclub.be, que ya esta en produccion. HTML estatico servido completo por
# httpx: cada producto es un `div.productList` con los datos duplicados en
# atributos data-* del propio contenedor.
#
# MONEDA: LIBRAS (GBP). Se emite el precio TAL CUAL con su simbolo ("£ 51.21"),
# sin convertir — la conversion la hace app/moneda_utils.py al guardar. Ojo con
# el separador: aqui los decimales van con PUNTO (51.21), al contrario que en el
# hermano belga (51,21). Por eso el simbolo se deduce del texto/host y no se
# cablea " €" en ningun sitio.
#
# PRECIO: `span.newPriceND > strong`. El `strong` es imprescindible porque el
# nodo `span.newPriceND` entero arrastra el "From" (el "À partir de" del
# hermano belga) y daria "From £ 51.21". Se descartan:
#   * `span.oldPriceND.perc`  -> precio tachado (£ 79.22),
#   * `span.oldPriceND.dto`   -> el porcentaje de descuento (-35%),
#   * `div.pricePer100`       -> PRECIO POR 100 ml (unidad de medida).
# El "From" sale cuando el articulo tiene varias capacidades: el importe es el
# de la variante mas barata, que es un precio real de compra.
#
# VERIFICACION DE PRECIO (02/10/2026), producto rebajado:
#   /en/elie-saab/lhomme-intense-eau-de-parfum-spray/p_74433/
#   listado "£ 51.21" (tachado £ 79.22, -35%) <-> ficha: variante 50 ml
#   -35% £ 79.22 -> £ 51.21. Coincide. La ficha declara priceCurrency "GBP".
#
# EAN: el listado NO lo publica (ni gtin ni ean en el HTML de categoria; el
# `data-id` es el id interno de Perfume's Club y el `sku` de la ficha es su
# codigo de media). Solo la ficha trae `gtin13`, fuera del alcance del listado,
# asi que este script NO emite `ean`. Nunca emite `asin`.
#
# PAGINACION: `?pagina=N`. El servidor responde de forma ACUMULATIVA (pagina=2
# devuelve las 56 de la 1 mas las 56 siguientes), asi que las paginas se
# solapan a proposito; el deduplicado por URL lo resuelve arriba.
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.perfumesclub.co.uk"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/avif,image/webp,image/apng,*/*;q=0.8,"
              "application/signed-exchange;v=b3;q=0.7",
    "Accept-Language": "en-GB,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "sec-ch-ua": '"Chromium";v="140", "Not=A?Brand";v="24", "Google Chrome";v="140"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "Priority": "u=0, i",
}

_IMPORTE = re.compile(r"[£€$]?\s?\d[\d.,\s]*\d|\d")


def _txt(el):
    return el.get_text(" ", strip=True).replace("\xa0", " ").strip() if el else ""


def _price(item):
    """Precio vigente con su simbolo. El `strong` evita el prefijo 'From'."""
    for sel in ("span.newPriceND strong", "div.contPrecioNuevo strong"):
        el = item.select_one(sel)
        p = _txt(el)
        if p and any(c.isdigit() for c in p):
            return re.sub(r"\s+", " ", p)
    # Contenedor entero: hay que quitar el "From" y quedarse con el importe.
    for sel in ("span.newPriceND", "div.contPrecioNuevo"):
        el = item.select_one(sel)
        p = _txt(el)
        if p and any(c.isdigit() for c in p):
            m = _IMPORTE.search(p)
            if m:
                return m.group(0).strip()
    # Ultimo recurso: el atributo del contenedor, con el simbolo del DOM.
    dp = (item.get("data-precio") or "").strip()
    if dp:
        return f"£ {dp}"
    return ""


def _image(item):
    img = item.select_one("picture img") or item.select_one("img[src]")
    src = ""
    if img is not None:
        src = img.get("src") or img.get("data-src") or img.get("data-original") or ""
    if not src:
        srcset = item.select_one("picture source[srcset]")
        if srcset is not None:
            src = (srcset.get("srcset") or "").split(",")[0].strip().split(" ")[0]
    if src.startswith("//"):
        src = "https:" + src
    elif src and not src.startswith("http"):
        src = urljoin(BASE, src)
    return src


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    base_url = base_url or BASE
    out, seen = [], set()
    for item in soup.select("div.productList"):
        nombre = (item.get("data-nombre") or "").strip()
        if not nombre:
            nombre = _txt(item.select_one("div.maxLMh4 > em")
                          or item.select_one("div.maxLM > em"))
        marca = (item.get("data-bn") or "").strip()
        if not marca:
            marca = _txt(item.select_one("a.contpInfoBrand div.maxLM"))
        if marca and marca.lower() not in nombre.lower():
            nombre = f"{marca} {nombre}".strip()
        # la descripcion de la variante (formato/concentracion) distingue fichas
        desc = _txt(item.select_one("div.maxLMh4 > span") or item.select_one("div.maxLM > span"))
        if desc and desc.lower() not in nombre.lower():
            nombre = f"{nombre} {desc}".strip()

        precio = _price(item)

        a_el = (item.select_one("a.imageProductDouble[href]")
                or item.select_one("a.contpInfoProduct[href]")
                or item.select_one("a.buyProduct[href]")
                or item.select_one("a[href*='/p_']")
                or item.select_one("a[href]"))
        url = urljoin(base_url, a_el["href"]) if a_el and a_el.get("href") else base_url

        if not (nombre and precio):
            continue
        clave = (nombre, url)
        if clave in seen:
            continue
        seen.add(clave)
        out.append({"nombre": re.sub(r"\s+", " ", nombre), "precio": precio,
                    "imagen": _image(item), "url": url})
    return out


def _listing_urls(html, cat_url):
    """Paginas siguientes del listado (`?pagina=N`)."""
    soup = BeautifulSoup(html, "lxml")
    cat_url = cat_url or BASE
    urls, vistos = [], set()
    for a in soup.select('a[href*="pagina="]'):
        u = urljoin(cat_url, a.get("href") or "")
        if u in vistos or u.rstrip("/") == cat_url.rstrip("/"):
            continue
        vistos.add(u)
        urls.append(u)
    if not urls:
        # cuantas paginas: 56 productos por pagina; se piden como maximo 5
        paginas = max(len(soup.select("div.productList")) // 56, 1)
        p = urlsplit(cat_url)
        q = dict(parse_qsl(p.query))
        if "pagina" not in q:
            for n in range(2, min(paginas, 4) + 2):
                q["pagina"] = str(n)
                urls.append(urlunsplit((p.scheme or "https", p.netloc, p.path,
                                        urlencode(q), "")))
    return urls[:20]


async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _listing_urls(html, cat_url or page.url)


def scrape(url):
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=45)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else f"{BASE}/en/perfume/f/"
    print(json.dumps(scrape(u), ensure_ascii=False))
