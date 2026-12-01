# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: parfumdreams.co.uk
"""parfumdreams (parfumdreams.co.uk) — tienda propia ASP.NET (.aspx), NO es Shopware/
Magento/PrestaShop/Shopify. El MISMO parser sirve para los cinco paises
(parfumdreams.de/.es/.fr/.it/.co.uk): el markup es identico y el host, idioma y
moneda se deducen de la URL.

Datos: cada tarjeta del listado trae un JSON completo en el atributo
`data-props` del enlace (ean, marca, tamanio, imagen CDN, retailPriceTC...), asi
que no hay que adivinar nada por regex.

Trampas del sector perfumeria que este parser evita a proposito:
- `#price_premium_*` y `#price_leap_*`: precio de socio/club, mas BAJO que el de
  venta y oculto por CSS (`premium:inline`). No es el precio publico.
- `#price_rr_*` (UVP / RRP / PVP recomendado): tachado del fabricante, mas alto.
- "30-Tage Bestpreis" / Omnibus: precio mas bajo de los ultimos 30 dias, va en
  su propio <p> suelto y NO es el precio de venta.
- PRECIO POR UNIDAD DE MEDIDA: "30 ml (298,33 € / 1 l)". Ese parentesis es el
  €/l o €/100 ml y es el fallo que en bellaffair.de convirtio 5,95 € en 39,67 €.
  Aqui se esquiva leyendo SOLO `span[id^=price_retail_]`, nunca el <p> del
  precio base.
- Cross-sell: los carruseles "Das koennte dich auch interessieren" / marcas
  populares viven FUERA de `.product-box`; el scope lo deja fuera.
- `data-product-id` / `itemNumber` son ids internos de tienda: no se emiten ni
  como `ean` ni como `asin` (`asin` nunca se emite).

Moneda: .co.uk factura en LIBRAS (`£ 37.65`), los otros cuatro en euros
(`8,95 €`). El precio se emite TAL CUAL con su simbolo, sin convertir: la
conversion la hace app/moneda_utils.py y necesita el simbolo.

Paginacion: `?p=N` (comprobada: la pagina 2 no solapa con la 1).
"""
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.parfumdreams.co.uk"

IDIOMAS = {
    "parfumdreams.de": "de-DE,de;q=0.9",
    "parfumdreams.es": "es-ES,es;q=0.9",
    "parfumdreams.fr": "fr-FR,fr;q=0.9",
    "parfumdreams.it": "it-IT,it;q=0.9",
    "parfumdreams.co.uk": "en-GB,en;q=0.9",
}
# .co.uk cobra en libras; el resto de la cadena en euros.
MONEDAS = {"parfumdreams.co.uk": "£"}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Connection": "keep-alive",
}

_HOST_RE = re.compile(r"(parfumdreams\.(?:co\.uk|de|es|fr|it))", re.I)
_PRECIO_RE = re.compile(
    r"£\s*\d[\d.,\s ']*|\d[\d.,\s ']*\s*€|€\s*\d[\d.,\s ']*", re.I)
_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                 "25", "26", "27", "28", "29")


# ── EAN: mismas reglas que backend/app/ean_utils.py ─────────────────────────
def _gtin_ok(code):
    d = [int(x) for x in code]
    cuerpo = d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == d[-1]


def normalizar_ean(valor):
    """GTIN con digito de control valido, o None. UPC-12 -> GTIN-13."""
    c = re.sub(r"\D", "", str(valor or ""))
    if len(c) not in (8, 12, 13, 14) or set(c) == {"0"}:
        return None
    if not _gtin_ok(c):
        return None
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _RESTRINGIDOS:      # prefijo de circulacion restringida
        return None
    return c


# ── utilidades ──────────────────────────────────────────────────────────────
def _host(url):
    m = _HOST_RE.search(url or "")
    return m.group(1).lower() if m else _HOST_RE.search(BASE).group(1).lower()


def _headers(url=""):
    h = dict(HEADERS)
    h["Accept-Language"] = IDIOMAS.get(_host(url), "de-DE,de;q=0.9")
    return h


def _limpia(txt):
    return re.sub(r"\s+", " ", (txt or "").replace("\xa0", " ")).strip()


def _num(txt):
    """Valor numerico de un precio '8,95 €' / '£ 37.65' para contrastar."""
    m = _PRECIO_RE.search(txt or "")
    if not m:
        return None
    raw = re.sub(r"[^\d.,]", "", m.group(0))
    if "," in raw and "." in raw:
        raw = raw.replace(".", "") if raw.rfind(",") > raw.rfind(".") else raw.replace(",", "")
    elif raw.count(",") == 1 and len(raw.split(",")[-1]) in (1, 2):
        raw = raw.replace(",", ".")
    elif "," in raw:
        raw = raw.replace(",", "")
    elif raw.count(".") > 1:
        raw = raw.replace(".", "")
    try:
        return float(raw)
    except ValueError:
        return None


def _fmt(valor, host):
    """Respaldo numerico: formatea CON el simbolo del pais, sin convertir."""
    if MONEDAS.get(host) == "£":
        return f"£ {valor:,.2f}"
    s = f"{valor:,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")
    return f"{s} €"


def _props(a_el):
    try:
        return json.loads(a_el.get("data-props") or "{}")
    except Exception:
        return {}


def _nombre(props, item):
    """Nombre completo desde el JSON (el visible del listado puede venir corto)."""
    trozos = []
    for clave in ("brandLine1", "brandLine3", "articleDescription"):
        v = _limpia(props.get(clave) or "")
        if v and v.lower() not in [t.lower() for t in trozos]:
            trozos.append(v)
    nombre = " ".join(trozos)
    size, unit = props.get("size"), _limpia(props.get("unit") or "")
    if size and unit:
        try:
            s = int(size) if float(size) == int(float(size)) else size
        except (TypeError, ValueError):
            s = size
        nombre = f"{nombre} {s} {unit}".strip()
    if nombre:
        return _limpia(nombre)
    # respaldo: los <p> de la tarjeta (sin la linea del precio ni la unitaria)
    ps = [_limpia(p.get_text(" ", strip=True)) for p in item.select("p")]
    ps = [p for p in ps if p and not _PRECIO_RE.search(p)]
    return _limpia(" ".join(ps[:3]))


def _precio(item, props, host):
    """Precio de VENTA publico: solo `span[id^=price_retail_]`.

    Nunca el de socio (`price_premium_`/`price_leap_`), ni el UVP/RRP
    (`price_rr_`), ni el Omnibus de 30 dias, ni el precio por litro.
    """
    el = item.select_one('span[id^="price_retail_"]')
    visible = ""
    if el is not None:
        m = _PRECIO_RE.search(_limpia(el.get_text(" ", strip=True)))
        if m:
            visible = _limpia(m.group(0))
    if visible:
        return visible
    # respaldo: el precio de venta del JSON de la tarjeta
    try:
        v = float(props.get("retailPriceTC"))
    except (TypeError, ValueError):
        return ""
    return _fmt(v, host) if v > 0 else ""


def _imagen(props, item, base):
    img = props.get("image") or {}
    u = _limpia(img.get("url") or "")
    if u:
        return u
    el = item.select_one("img[src]")
    if el is None:
        return ""
    for attr in ("data-src", "src"):
        v = _limpia(el.get(attr) or "")
        if v and not v.startswith("data:"):
            return urljoin(base, v)
    return ""


# ── parseo ──────────────────────────────────────────────────────────────────
def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    base = base_url or BASE
    host = _host(base_url or BASE)
    out, vistos = [], set()
    # SCOPE: solo el listado. Los carruseles de cross-sell y el megamenu
    # tambien llevan `data-props`, pero viven fuera de `.product-box`.
    for caja in soup.select(".product-box"):
        for item in caja.select("[data-product-id]"):
            a_el = item.select_one("a[data-props]") or item.select_one("a[href]")
            if a_el is None:
                continue
            props = _props(a_el)
            nombre = _nombre(props, item)
            precio = _precio(item, props, host)
            if not (nombre and precio):
                continue
            url = urljoin(base, a_el.get("href") or "")
            clave = url or nombre
            if clave in vistos:
                continue
            vistos.add(clave)
            prod = {"nombre": nombre, "precio": precio,
                    "imagen": _imagen(props, item, base), "url": url or base}
            ean = normalizar_ean(props.get("ean"))
            if ean:
                prod["ean"] = ean      # `asin` NUNCA se emite
            out.append(prod)
    return out


# ── paginacion: ?p=N ────────────────────────────────────────────────────────
def _page_url(cat_url, n):
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "p"]
    if n > 1:
        q.append(("p", str(n)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def _total_paginas(html):
    soup = BeautifulSoup(html, "lxml")
    el = soup.select_one("#currentPage")
    if el is not None:
        nums = re.findall(r"\d+", el.get_text(" ", strip=True))
        if len(nums) >= 2:
            return max(1, int(nums[-1]))
    return 2 if soup.select_one("#nextPage, a[rel=next]") else 1


def _page_urls(html, cat_url, tope=20):
    total = min(_total_paginas(html), tope)
    return [_page_url(cat_url, n) for n in range(2, total + 1)]


# ── puntos de entrada del contrato KSD ──────────────────────────────────────
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = ""
    try:
        html = await page.content()
    except Exception:
        html = ""
    if not html or ".product-box" not in html and "product-box" not in html:
        try:
            with httpx.Client(headers=_headers(cat_url), follow_redirects=True,
                              timeout=30) as c:
                html = c.get(cat_url).text
        except Exception:
            return [cat_url]
    return [cat_url] + _page_urls(html, cat_url or page.url)


def scrape(url):
    with httpx.Client(headers=_headers(url), follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


def scrape_all(url, max_paginas=5):
    with httpx.Client(headers=_headers(url), follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        out = _parse(r.text, str(r.url))
        vistos = {p["url"] for p in out}
        for u in _page_urls(r.text, str(r.url), max_paginas):
            rr = c.get(u)
            if rr.status_code != 200:
                break
            for p in _parse(rr.text, str(rr.url)):
                if p["url"] not in vistos:
                    vistos.add(p["url"])
                    out.append(p)
    return out


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(target), ensure_ascii=False))
