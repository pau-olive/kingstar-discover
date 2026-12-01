# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: office-partner.de
"""Office Partner (office-partner.de) - Sylius (tema propio "op-base-theme").

HTML estatico completo con httpx. Tarjeta: `div.card.listing-box`, 9 por pagina.

IVA (lo importante en esta web): tiene selector Privatkunde/Geschaeftskunde, pero
el visitante ANONIMO ve precios CON IVA. Comprobado dos veces en cada tarjeta:
`div.price-widget__price-info` rotula "inkl. MwSt." y el widget de alquiler
`x-topi-listing-rental-summary-label[data-topi-listing-item]` publica
{"gross":3665,"net":3080,"taxRate":1900} para el 36,65 € que muestra. El parser
EXIGE uno de los dos avales (texto "inkl. MwSt" o coincidencia con el `gross` del
widget) antes de publicar un precio; si algun dia la web pasara a netos, devuelve
lista vacia en vez de precios sin IVA.

- Precio vigente: `div.price` (id `product-<id>-price`). El tachado es
  `div.product-original-price del` (UVP del fabricante) y se descarta, igual que
  `div.base-price` (precio por unidad de medida). Moneda: EUR.
- Imagen: `img.listing-box__img[src]` -> cdn-media.office-partner.de (absoluta;
  se le quitan los parametros de recorte `?width=…` para traer la grande).
- Nombre: `div.listing-box__product-name` (+ `__product-subname` si existe);
  no viene truncado.
- EAN: la propia tarjeta lo publica en `div.article-numbers__item` con la
  etiqueta "EAN:". Se valida digito de control GS1, longitud 12-14 y prefijo de
  emisor real; nunca se usa "Artikelnr." (id interno) ni "Herstellernr." (MPN).
- Paginacion: `?from=N&orderBy=name&filter=` en pasos de 9 (el offset siguiente
  tambien viene en `a[data-infinity-continue]`). Se fija `orderBy=name` para que
  el recorrido sea estable (`most-popular` reordena entre peticiones).
"""
import json
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.office-partner.de"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}
POR_PAGINA = 9
MAX_PAGINAS = 3
_RESTRINGIDOS = {"02", "04", "20", "21", "22", "23", "24", "25", "26", "27",
                 "28", "29", "98", "99"}


def _checksum(c):
    d = [int(x) for x in c]
    cuerpo = d[:-1][::-1]
    return (10 - sum(x * (3 if i % 2 == 0 else 1)
                     for i, x in enumerate(cuerpo)) % 10) % 10 == d[-1]


def _ean_valido(code, internos=()):
    c = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(c) not in (12, 13, 14) or not _checksum(c):
        return ""
    if len(c) == 12:
        c = "0" + c
    if set(c) == {"0"} or c[:2] in _RESTRINGIDOS or c.startswith("000"):
        return ""
    for r in internos:
        r = "".join(ch for ch in str(r or "") if ch.isdigit())
        if r and len(r) >= 5 and c.startswith(r) and set(c[len(r):-1]) <= {"0"}:
            return ""
    return c


def _txt(el):
    return el.get_text(" ", strip=True) if el else ""


def _imagen(box):
    img = box.select_one("img.listing-box__img") or box.select_one(".listing-box__image img")
    src = ""
    if img:
        for at in ("src", "data-src", "data-original", "data-lazy"):
            v = (img.get(at) or "").strip()
            if v and not v.startswith("data:") and "placeholder" not in v:
                src = v
                break
        if not src:
            ss = (img.get("srcset") or img.get("data-srcset") or "").strip()
            if ss:
                src = ss.split(",")[0].strip().split(" ")[0]
    if not src:
        so = box.select_one("picture source[srcset]")
        if so:
            src = (so.get("srcset") or "").split(",")[0].strip().split(" ")[0]
    if not src:
        mi = box.select_one("meta[itemprop=image][content]")
        if mi:
            src = (mi.get("content") or "").strip()
    if src.startswith("//"):
        src = "https:" + src
    elif src and not src.startswith("http"):
        src = urljoin(BASE, src)
    return src.split("?")[0] if src else ""


def _centimos(txt):
    m = re.search(r"(\d{1,3}(?:\.\d{3})*|\d+),(\d{2})", txt or "")
    if not m:
        return None
    return int(m.group(1).replace(".", "")) * 100 + int(m.group(2))


def _precio_con_iva(box):
    """Devuelve el precio SOLO si consta que lleva IVA."""
    clon = BeautifulSoup(str(box), "lxml")
    for basura in clon.select(".product-original-price, .base-price, del"):
        basura.decompose()
    el = clon.select_one("div.price")
    precio = re.sub(r"\s+", " ", _txt(el)).strip()
    if not (precio and any(c.isdigit() for c in precio)):
        return ""
    info = _txt(box.select_one(".price-widget__price-info"))
    if re.search(r"inkl\.?\s*(ges\.?)?\s*MwSt", info, re.I):
        return precio
    # segundo aval: el bruto del widget de alquiler coincide con lo mostrado
    topi = box.select_one("x-topi-listing-rental-summary-label[data-topi-listing-item]")
    if topi:
        try:
            p = json.loads(topi["data-topi-listing-item"])["price"]
            if _centimos(precio) == int(p.get("gross")):
                return precio
        except (ValueError, TypeError, KeyError):
            pass
    return ""      # sin aval de IVA no se publica


def _ean(box):
    internos = []
    ean = ""
    for it in box.select("div.article-numbers__item"):
        lab = _txt(it.select_one(".article-numbers__label")).lower()
        val = _txt(it.select_one(".article-numbers__content"))
        if "ean" in lab:
            ean = val
        else:
            internos.append(val)
    return _ean_valido(ean, internos) if ean else ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out, seen = [], set()
    for box in soup.select("div.card.listing-box"):
        a = box.select_one("a.listing-box__link[href]")
        url = urljoin(base_url or BASE, a["href"]) if a else ""
        nombre = _txt(box.select_one("div.listing-box__product-name"))
        sub = _txt(box.select_one("div.listing-box__product-subname"))
        if sub and sub.lower() not in nombre.lower():
            nombre = f"{nombre} {sub}".strip()
        precio = _precio_con_iva(box)
        if not (nombre and precio):
            continue
        clave = url or nombre
        if clave in seen:
            continue
        seen.add(clave)
        p = {"nombre": nombre, "precio": precio, "imagen": _imagen(box),
             "url": url or base_url}
        e = _ean(box)
        if e:
            p["ean"] = e
        out.append(p)
    return out


def _desde(url, n):
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query) if k not in ("from", "orderBy")]
    q += [("from", str(n)), ("orderBy", "name")]
    return urlunparse(p._replace(query=urlencode(q)))


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    soup = BeautifulSoup(html, "lxml")
    urls, visto = [], set()
    a = soup.select_one("a[data-infinity-continue]")
    if a and a.get("href"):
        u = urljoin(cat_url, a["href"])
        urls.append(u)
        visto.add(u)
    for n in range(POR_PAGINA, POR_PAGINA * MAX_PAGINAS + 1, POR_PAGINA):
        u = _desde(cat_url, n)
        if u not in visto:
            urls.append(u)
            visto.add(u)
    return urls[:MAX_PAGINAS]


async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=45) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else f"{BASE}/drucker/"
    print(json.dumps(scrape(u), ensure_ascii=False))
