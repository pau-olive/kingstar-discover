# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: spar-toys.de
"""Listados de spar-toys.de (tienda propia con microdatos schema.org).

Fallo que se corrige (medido el 2026-10-02): el precio del listado no cuadraba
con la ficha. Cada tarjeta `article.list_item_2` lleva DOS importes visibles:
  - `div.item_price_old` -> "statt 199,99 EUR" (PVP anterior, NO se cobra),
  - `div.item_price`     -> "nur 149,99 EUR" (precio de venta),
y ademas el porcentaje de ahorro (`span.saving`) suelto en la tarjeta. Leyendo
cualquier "precio" sin acotar al nodo correcto se mezclan tarjetas y se emite el
numero de otra. Aqui el precio se toma del microdato
`span[itemprop=offers] meta[itemprop=price]`, que es exactamente el "nur", y se
coteja con el texto visible.
Verificado contra ficha: TREFL Spider-Man 30 Teile listado 1,99 EUR = ficha 1,99 EUR
(statt 4,99); Schmidt Labyrinth listado 5,00 EUR = ficha 5,00 EUR (statt 10,99);
LEGO City Arktis-Polarexpress 60470 listado 149,99 EUR = ficha 149,99 EUR
(statt 199,99).

EAN: la tarjeta publica `meta[itemprop=gtin13]` y el mismo numero cierra el slug.
Se valida con el digito de control GTIN y se descartan prefijos de circulacion
restringida. `asin` nunca se emite.
Paginacion: `?page=N`. Las paginas de marca sin productos (indices de
subcategorias) devuelven lista vacia, que es lo correcto.
"""
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.spar-toys.de"
MAX_PAGES = 20

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "sec-ch-ua": '"Chromium";v="129", "Not=A?Brand";v="8", "Google Chrome";v="129"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24", "25", "26", "27", "28", "29")
# Extra sobre ean_utils: el prefijo 99 es rango de cupon GS1 y spar-toys lo usa
# como codigo propio en los articulos sin envase de venta ("ohne
# Verkaufsverpackung", p.ej. 9999902222706). Pasa el checksum pero no identifica
# nada en Amazon, asi que se descarta.
_PREFIJO_CUPON = ("99",)


def _gtin_ok(code):
    d = [int(x) for x in code]
    cuerpo = d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == d[-1]


def normalizar_ean(valor):
    c = re.sub(r"\D", "", str(valor or ""))
    if len(c) not in (8, 12, 13, 14) or set(c) == {"0"}:
        return None
    if not _gtin_ok(c):
        return None
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _RESTRINGIDOS or c[:2] in _PREFIJO_CUPON:
        return None
    return c


def _fmt(v):
    s = f"{v:,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")
    return f"{s} €"


def _num(txt):
    m = re.search(r"\d[\d.\s]*,\d{1,2}|\d[\d,\s]*\.\d{1,2}|\d+", txt or "")
    if not m:
        return None
    raw = m.group(0).replace(" ", "").replace(" ", "")
    if "," in raw and "." in raw:
        raw = raw.replace(".", "") if raw.rfind(",") > raw.rfind(".") else raw.replace(",", "")
    raw = raw.replace(",", ".")
    try:
        return float(raw)
    except ValueError:
        return None


def _abs(url, base):
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    return urljoin(base or BASE, url)


def _precio(item):
    """Precio de venta: microdato `offers/price`, cotejado con el 'nur' visible."""
    meta = item.select_one('[itemprop="offers"] [itemprop="price"][content]')
    if meta is None:
        meta = item.select_one('[itemprop="price"][content]')
    val = None
    if meta is not None:
        try:
            val = float(str(meta.get("content")).replace(",", "."))
        except (TypeError, ValueError):
            val = None
    vis_el = item.select_one(".item_price")
    visible = ""
    if vis_el is not None:
        visible = re.sub(r"\s+", " ", vis_el.get_text(" ", strip=True)).strip()
        visible = re.sub(r"^(?:nur|ab)\s+", "", visible, flags=re.I)
    if val is not None:
        v = _num(visible)
        if v is not None and abs(v - val) < 0.011:
            return visible or _fmt(val)
        return _fmt(val)
    # Sin microdato: solo el "nur", nunca el "statt".
    if visible and re.search(r"\d", visible):
        return visible
    return ""


def _imagen(item, base):
    for img in item.select(".item-img img, img"):
        for attr in ("data-src", "data-original", "src"):
            v = (img.get(attr) or "").strip()
            if not v or v.startswith("data:"):
                continue
            if "/img/shop/" in v or "placeholder" in v.lower():
                continue          # button-saving.png y demas adornos
            return _abs(v, base)
    meta = item.select_one('meta[itemprop="image"][content]')
    if meta is not None:
        return _abs(meta["content"], base)
    return ""


def _nombre(item):
    meta = item.select_one('meta[itemprop="name"][content]')
    if meta is not None and meta.get("content", "").strip():
        return re.sub(r"\s+", " ", meta["content"]).strip()
    h = item.select_one("h2 a") or item.select_one("h2")
    return re.sub(r"\s+", " ", h.get_text(" ", strip=True)).strip() if h else ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    base = base_url or BASE
    out, vistos = [], set()
    for item in soup.select('article.list_item_2, article[itemtype*="schema.org/Product"]'):
        a = item.select_one("h2 a[href]") or item.select_one("a[href]")
        if a is None:
            continue
        url = _abs(a.get("href") or "", base)
        nombre = _nombre(item)
        precio = _precio(item)
        if not (nombre and precio) or url in vistos:
            continue
        vistos.add(url)
        prod = {"nombre": nombre, "precio": precio,
                "imagen": _imagen(item, base), "url": url}
        g = item.select_one('meta[itemprop="gtin13"][content], meta[itemprop="gtin14"][content], '
                            'meta[itemprop="gtin"][content]')
        ean = normalizar_ean(g["content"]) if g is not None else None
        if not ean:
            m = re.search(r"(\d{12,14})\.html?$", url)
            if m:
                ean = normalizar_ean(m.group(1))
        if ean:
            prod["ean"] = ean
        out.append(prod)
    return out


def _page_urls(html, cat_url):
    soup = BeautifulSoup(html, "lxml")
    nums = set()
    for a in soup.select("a[href]"):
        m = re.search(r"[?&]page=(\d+)", a.get("href") or "")
        if m:
            nums.add(int(m.group(1)))
    if not nums:
        return []
    last = min(max(nums), MAX_PAGES)
    parts = urlsplit(cat_url)
    urls = []
    for n in range(2, last + 1):
        q = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"] + [("page", str(n))]
        urls.append(urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), "")))
    return urls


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
    urls = [cat_url] + _page_urls(html, cat_url or page.url)
    # Paginas de marca/categoria que son indices: ofrecer sus subcategorias.
    if not _parse(html, cat_url):
        soup = BeautifulSoup(html, "lxml")
        base_path = urlsplit(cat_url).path.rstrip("/")
        subs = []
        for a in soup.select("a[href]"):
            h = _abs(a.get("href") or "", cat_url)
            p = urlsplit(h)
            if p.netloc.endswith("spar-toys.de") and p.path.rstrip("/").startswith(base_path) \
                    and p.path.rstrip("/") != base_path and not p.path.endswith(".html"):
                if h not in subs:
                    subs.append(h)
        urls += subs[:40]
    return urls


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/spielwaren/kategorien/puzzle/"
    print(json.dumps(scrape(target), ensure_ascii=False))
