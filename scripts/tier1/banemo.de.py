# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: banemo.de
# sel_container: ff-record / .product-box  (datos reales en el JSON SSR `const searchResult = {...}`)
#
# banemo.de es Shopware 6 + FACT-Finder NG. El HTML de la categoria trae los
# .product-box como PLANTILLAS Handlebars ({{masterValues.Name}}), por eso el
# script anterior necesitaba navegador. Pero el mismo HTML incluye, en un
# <script> inline, el resultado SSR completo:
#     const searchResult = {"records":[...], "listingProducts":[...], "paging":{...}}
#   - records[i].record.Price  -> precio de VENTA ya formateado ("344,38 €")
#   - listingProducts[j].calculatedPrice.listPrice.price -> UVP tachado (NO se usa)
#   - listingProducts[j].ean   -> EAN real (se emite solo si es GTIN-13 valido)
# Verificado contra fichas: 302477 listado 206,45 € = ficha 206,45 € (UVP 319,00 €);
# 900839 listado 344,38 € = ficha 344,38 € (UVP 578,34 €).
import json
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.banemo.de"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
}
MAX_EXTRA_PAGES = 30


def _valid_gtin13(value):
    """True solo si es GTIN-13 con digito de control correcto."""
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) != 13:
        return False
    total = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(digits[:12]))
    return (10 - total % 10) % 10 == int(digits[12])


def _abs(url):
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    return urljoin(BASE, url)


def _ssr_payload(html):
    """Extrae el objeto JSON de `const searchResult = {...}` (solo paginas de listado)."""
    idx = html.find("const searchResult")
    if idx < 0:
        idx = html.find("searchResult =")
        if idx < 0:
            return None
    start = html.find("{", idx)
    if start < 0:
        return None
    try:
        return json.JSONDecoder().raw_decode(html[start:])[0]
    except Exception:
        return None


def _fmt_price(number):
    try:
        txt = f"{float(number):,.2f}"
    except Exception:
        return ""
    return txt.replace(",", "#").replace(".", ",").replace("#", ".") + " €"


def _from_ssr(data, base_url):
    """Productos del JSON SSR. Acotado al listado: ese JSON solo existe en listados."""
    out = []
    by_number = {}
    for prod in data.get("listingProducts") or []:
        if isinstance(prod, dict) and prod.get("productNumber"):
            by_number[str(prod["productNumber"])] = prod
    for rec in data.get("records") or data.get("hits") or []:
        if not isinstance(rec, dict):
            continue
        vals = rec.get("record") or {}
        master = rec.get("masterValues") or {}
        pnum = str(vals.get("ProductNumber") or master.get("ProductNumber")
                   or rec.get("id") or "").strip()
        nombre = (vals.get("Name") or master.get("Name") or "").strip()
        # Price de `record` ya viene formateado y es el precio de VENTA.
        precio = str(vals.get("Price") or "").strip()
        if not precio or not re.search(r"\d", precio):
            precio = _fmt_price(master.get("Price"))
        imagen = _abs(vals.get("ImageUrl") or master.get("ImageUrl") or "")
        deeplink = vals.get("Deeplink") or master.get("Deeplink") or ""
        url = _abs(deeplink) if deeplink else base_url
        item = {"nombre": nombre, "precio": precio, "imagen": imagen, "url": url}
        sw = by_number.get(pnum) or {}
        ean = sw.get("ean")
        if _valid_gtin13(ean):
            item["ean"] = re.sub(r"\D", "", str(ean))
        # Sin `asin`: banemo no publica ASIN; el numero de articulo interno
        # (430092, 1015336...) NO es un ASIN y provocaba matches falsos.
        if nombre or precio:
            out.append(item)
    return out


def _from_dom(html, base_url):
    """Respaldo para DOM ya renderizado (worker con navegador o cambio de SSR)."""
    soup = BeautifulSoup(html, "lxml")
    scope = (soup.select_one("ff-record-list") or soup.select_one(".cms-listing-row")
             or soup.select_one(".cms-element-product-listing") or soup)
    out = []
    for box in scope.select(".product-box"):
        n_el = box.select_one("a.product-name") or box.select_one(".product-name")
        nombre = ""
        if n_el is not None:
            nombre = (n_el.get("title") or n_el.get_text(" ", strip=True) or "").strip()
        if "{{" in nombre:          # plantilla Handlebars sin renderizar
            continue
        p_el = box.select_one(".product-price-wrapper .product-price") or \
            box.select_one(".product-price")
        precio = p_el.get_text(" ", strip=True) if p_el else ""
        precio = re.sub(r"\s*\*+\s*$", "", precio).strip()
        # Solo la imagen del producto: el primer <img> del .product-box es el
        # logo del fabricante (.product-manufacturer-logo-img).
        img = box.select_one(".product-image-wrapper img") or box.select_one("img.product-image")
        imagen = ""
        if img is not None:
            for attr in ("src", "data-image", "data-src", "data-srcset"):
                val = img.get(attr) or ""
                if val and "no-image" not in val and "{{" not in val:
                    imagen = _abs(val.split()[0].split("?")[0] if attr == "data-srcset" else val)
                    break
        a_el = box.select_one("a.product-name") or box.select_one("a.product-image-link") \
            or box.select_one("a[href]")
        url = base_url
        if a_el is not None:
            href = a_el.get("href") or a_el.get("data-anchor") or a_el.get("data-redirect") or ""
            if href and "{{" not in href:
                url = _abs(href)
        if nombre or precio:
            out.append({"nombre": nombre, "precio": precio, "imagen": imagen, "url": url})
    return out


def _parse(html, base_url):
    data = _ssr_payload(html)
    productos = _from_ssr(data, base_url) if data else []
    if not productos:
        productos = _from_dom(html, base_url)
    vistos, limpio = set(), []
    for p in productos:
        clave = p.get("url") or p.get("nombre")
        if clave in vistos:
            continue
        vistos.add(clave)
        limpio.append(p)
    return limpio


def _page_url(url, number):
    parts = urlparse(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "page"]
    query.append(("page", str(number)))
    return urlunparse(parts._replace(query=urlencode(query)))


def _page_count(html):
    data = _ssr_payload(html) or {}
    paging = data.get("paging") or {}
    try:
        return int(paging.get("pageCount") or 1)
    except Exception:
        return 1


# ----- puntos de entrada del contrato KSD -----

async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    """Paginacion real: ?page=N (verificado: page 1 y 2 no solapan ningun producto)."""
    try:
        html = await page.content()
    except Exception:
        html = ""
    total = _page_count(html) if html else 1
    urls = []
    for n in range(2, min(total, 1 + MAX_EXTRA_PAGES) + 1):
        urls.append(_page_url(cat_url, n))
    return urls


def scrape(url, paginas=1):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as client:
        resp = client.get(url)
        resp.raise_for_status()
        productos = _parse(resp.text, str(resp.url))
        total = _page_count(resp.text)
        for n in range(2, min(total, paginas) + 1):
            r = client.get(_page_url(url, n))
            if r.status_code != 200:
                break
            productos.extend(_parse(r.text, str(r.url)))
    vistos, limpio = set(), []
    for p in productos:
        if p["url"] in vistos:
            continue
        vistos.add(p["url"])
        limpio.append(p)
    return limpio


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/elektrowerkzeuge/akkugeraete/"
    print(json.dumps(scrape(target), ensure_ascii=False))
