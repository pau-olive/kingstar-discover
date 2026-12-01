# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: teddytoys.de
"""Listados de la plataforma VEDES (vedes.com y las tiendas socias tipo
teddytoys.de). El tema parte el precio en varios nodos
(`<div class="row ...">17<div>,99</div><div>EUR</div></div>`), asi que leer el
texto del grid devuelve "99 EUR": por eso NO se usan selectores de precio.

Cada tarjeta `div.searchResult` trae un atributo `data-ga4-product` con el
payload de analitica, y ahi esta todo correcto y sin truncar:

    {"value": 17.99,                      <- precio que se COBRA (ya rebajado)
     "items": [{"item_name": "...",       <- nombre completo
                "item_ean": "5702018056578",
                "price": 19.99,           <- PVP tachado cuando hay descuento
                "item_discounted": true,
                "item_url": "...", "item_image_url": "..."}]}

Reglas:
- Precio = `value` del payload (el de venta). `items[].price` es el PVP de
  referencia y NO se emite: en teddytoys.de un LEGO con -2 euros trae
  value=17.99 y price=19.99; emitir `price` inflaria la rentabilidad.
- EAN: `item_ean`, pero solo si pasa el digito de control GTIN y no lleva
  prefijo de circulacion restringida (02/04/20-29 = codigo interno de tienda).
- `asin` NUNCA se emite.
- Scope acotado al contenedor del grid para no colar los carruseles de
  "Zuletzt angesehen" / cross-selling de la misma pagina.
"""
import html as _html
import json
import re
import sys
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.teddytoys.de"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9",
}

SCOPE = ["#searchResults", ".searchResults", "[data-search-results]",
         ".productList", "main"]
RUIDO = re.compile(r"(slider|swiper|carousel|crossell|cross-sell|zuletzt|"
                   r"recommend|empfehl|teaser)", re.I)
_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                 "25", "26", "27", "28", "29")


def _gtin_ok(code):
    d = [int(x) for x in code]
    cuerpo = d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == d[-1]


def normalizar_ean(valor):
    """GTIN utilizable, o None. UPC-12 -> GTIN-13 con un cero delante."""
    c = re.sub(r"\D", "", str(valor or ""))
    if len(c) not in (8, 12, 13, 14) or set(c) == {"0"}:
        return None
    if not _gtin_ok(c):
        return None
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _RESTRINGIDOS:
        return None
    return c


def _fmt(v):
    s = "{:,.2f}".format(v).replace(",", "#").replace(".", ",").replace("#", ".")
    return s + " €"


def _en_ruido(el):
    p = el
    for _ in range(8):
        p = p.parent
        if p is None or getattr(p, "name", None) is None:
            break
        clases = " ".join(p.get("class") or []) + " " + (p.get("id") or "")
        if clases and RUIDO.search(clases):
            return True
    return False


def _tarjetas(soup):
    ambitos = []
    for sel in SCOPE:
        ambitos.extend(soup.select(sel))
    if not ambitos:
        ambitos = [soup]
    vistas, salida = set(), []
    for sc in ambitos:
        for t in sc.select("[data-ga4-product]"):
            if id(t) in vistas or _en_ruido(t):
                continue
            vistas.add(id(t))
            salida.append(t)
        if salida:
            break
    return salida


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    base = base_url or BASE
    out, vistos = [], set()
    for t in _tarjetas(soup):
        crudo = t.get("data-ga4-product") or ""
        try:
            data = json.loads(_html.unescape(crudo))
        except Exception:
            continue
        items = data.get("items") or []
        if not items:
            continue
        it = items[0]
        nombre = _html.unescape(str(it.get("item_name") or "")).strip()
        valor = data.get("value")
        if valor in (None, ""):
            valor = it.get("value")
        try:
            precio = _fmt(float(valor))
        except (TypeError, ValueError):
            continue
        if not nombre or float(valor) <= 0:
            continue
        url = str(it.get("item_url") or "").split("?")[0]
        url = urljoin(base, url) if url else base
        if url in vistos:
            continue
        vistos.add(url)
        prod = {"nombre": re.sub(r"\s+", " ", nombre),
                "precio": precio,
                "imagen": str(it.get("item_image_url") or ""),
                "url": url}
        ean = normalizar_ean(it.get("item_ean"))
        if ean:
            prod["ean"] = ean          # nunca `asin`: el item_id es interno
        out.append(prod)
    return out


def _page_urls(html, cat_url, tope=20):
    soup = BeautifulSoup(html, "lxml")
    urls = []
    for a in soup.select(".pagination a[href], .pager a[href], a[rel='next']"):
        u = urljoin(cat_url, a.get("href") or "")
        if u and u != cat_url and u not in urls:
            urls.append(u)
    return urls[:tope]


async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    try:
        html = await page.content()
    except Exception:
        html = ""
    if not html:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
            html = c.get(cat_url).text
    return [cat_url] + _page_urls(html, cat_url or page.url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(target), ensure_ascii=False))
