# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: pieper.de
"""Listados de pieper.de (Parfuemerie Pieper, Shopware 5).

Fallo que se corrige (medido el 2026-10-02): el precio del listado no era el que
cobra la ficha (29,99 contra 34,95). Causa real: la MAYORIA de las tarjetas de
perfumeria son GRUPOS DE VARIANTES y publican el precio de la variante mas
barata con la etiqueta y el tamano de OTRA variante. Ejemplo medido:
tarjeta `data-ordernumber="682143"` con `data-variant="100 ml"` y
"ab 65,95 €", pero el configurador de la ficha dice 35 ml = 65,95 €,
50 ml = 101,05 €, 100 ml = 145,74 € y 200 ml = 218,09 €; y la propia URL de la
tarjeta apunta a otro articulo (`...-100038778.html`). Cruzar ese precio con esa
variante es exactamente el error de notino.fr.
Decision: esas tarjetas NO se emiten. Solo se emiten los articulos de precio
unico (sin "ab"), donde el precio del listado es el que se cobra.

Ademas, dentro de `div.product--price` viven dos importes que no son el de venta:
  - `span.price--discount` -> "UVP* € 11,49" (PVPR de la central beauty alliance),
  - `div.price--unit`      -> "(€ 134,40 / 1 l)" (precio por litro).
El de venta es `span.price--default`.
Verificado contra ficha: ANNEMARIE BOeRLIND Tagescreme listado 22,71 € =
ficha 22,71 € (UVP 41,49); La Prairie Swiss Pristine Essence listado 153,26 € =
ficha 153,26 € (UVP 182,00); Miro Femme EdP listado 6,72 € = ficha 6,72 €
(UVP 11,49).

EAN: el nombre del fichero de la imagen lleva el GTIN
(`4011061006104_200x200.jpg`), comprobado contra el `gtin13` de la ficha en 2 de
2 casos; se valida con el digito de control y se descartan prefijos restringidos.
Cuando la imagen es un UUID no se emite nada. `asin` nunca.
Paginacion: `?p=N` (comprobado: pagina 1 y 2 no solapan ningun ordernumber).
"""
import copy
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.pieper.de"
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
_DESDE = re.compile(r"^\s*(?:ab|from|desde|vanaf)\b", re.I)
_EAN_EN_FICHERO = re.compile(r"(?:^|[_\-/])(\d{13})(?:[_\-.]|$)")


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
    if c[:2] in _RESTRINGIDOS:
        return None
    return c


def _abs(url, base):
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    return urljoin(base or BASE, url)


def _mejor_srcset(valor):
    best, best_w = "", -1
    for part in (valor or "").split(","):
        bits = part.strip().split()
        if not bits or bits[0].startswith("data:"):
            continue
        w = int(re.sub(r"\D", "", bits[-1]) or 0) if len(bits) > 1 else 0
        if w > best_w:
            best, best_w = bits[0], w
    return best


def _imagen(item, base):
    for img in item.select(".product--image img, img"):
        for attr in ("data-srcset", "srcset"):
            v = _mejor_srcset(img.get(attr))
            if v:
                return _abs(v, base)
        for attr in ("data-src", "src"):
            v = (img.get(attr) or "").strip()
            if v and not v.startswith("data:"):
                return _abs(v, base)
    return ""


def _ean(item):
    for img in item.select("img[data-srcset], img[srcset], img[data-src], img[src], source[srcset]"):
        for attr in ("data-srcset", "srcset", "data-src", "src"):
            for trozo in (img.get(attr) or "").split(","):
                nombre = trozo.strip().split(" ")[0].split("?")[0].split("/")[-1]
                for cand in _EAN_EN_FICHERO.findall(nombre):
                    ean = normalizar_ean(cand)
                    if ean:
                        return ean
    return None


def _precio(item):
    """Precio de venta de UNA unidad, o "" si la tarjeta es un grupo 'ab'."""
    zona = item.select_one(".product--price")
    if zona is None:
        return ""
    node = copy.copy(zona)
    for junk in node.select(".price--discount, .price--unit, .price--rrp, "
                            ".price--pseudo, svg, script, style"):
        junk.decompose()
    el = node.select_one(".price--default") or node
    txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True).replace(" ", " ")).strip()
    if not txt or not re.search(r"\d", txt):
        return ""
    if _DESDE.match(txt):
        # Grupo de variantes: el numero es el de la variante mas barata y la
        # tarjeta rotula otra. Se descarta el producto entero.
        return ""
    m = re.search(r"(?:€|EUR)\s*\d[\d.\s]*(?:,\d{1,2})?|\d[\d.\s]*,\d{1,2}\s*(?:€|EUR)", txt)
    return (m.group(0).strip() if m else txt).replace(" ", " ")


def _nombre(item):
    t = item.select_one("a.product--title")
    if t is None:
        return ""
    trozos = []
    for sel in (".product--manufacturer", ".product--category", ".product--name"):
        el = t.select_one(sel)
        if el is not None:
            s = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
            if s and s not in trozos:
                trozos.append(s)
    if not trozos:
        trozos = [re.sub(r"\s+", " ", t.get_text(" ", strip=True)).strip()]
    nombre = " ".join(trozos)
    var = (t.get("data-variant") or "").strip()
    if var and var.lower() not in nombre.lower():
        nombre = f"{nombre} {var}"
    return nombre.strip()


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    base = base_url or BASE
    scope = soup.select(".listing--container, .listing, .product--box")
    items = []
    for sc in scope:
        if "product--box" in (sc.get("class") or []):
            items.append(sc)
        else:
            items.extend(sc.select(".product--box"))
    if not items:
        items = soup.select(".product--box")
    out, vistos = [], set()
    for item in items:
        t = item.select_one("a.product--title[href]") or item.select_one("a.product--image[href]")
        if t is None:
            continue
        orden = (item.get("data-ordernumber") or "").strip()
        url = _abs(t.get("href") or "", base)
        if orden and "number=" not in url:
            url = f"{url}{'&' if '?' in url else '?'}number={orden}"
        nombre = _nombre(item)
        precio = _precio(item)
        if not (nombre and precio) or url in vistos:
            continue
        vistos.add(url)
        prod = {"nombre": nombre, "precio": precio,
                "imagen": _imagen(item, base), "url": url}
        ean = _ean(item)
        if ean:
            prod["ean"] = ean
        out.append(prod)
    return out


def _page_urls(html, cat_url):
    """Paginas 2..N. El total real esta en `div.listing[data-pages]`.

    El tema de pieper monta el listado con infinite scrolling
    (`data-infinite-scrolling="true"`) y no pinta paginador, asi que no hay
    enlaces `?p=N` que leer: los `?p=1` del HTML son enlaces de marca. Pero
    `data-pages` si trae el numero de paginas (65 en gesichtpflege, 85 en
    damenduefte/duefte) y `?p=N` funciona (pagina 1 y 2 no solapan ningun
    ordernumber).
    """
    soup = BeautifulSoup(html, "lxml")
    el = soup.select_one(".listing[data-pages]")
    try:
        total = int(el.get("data-pages")) if el is not None else 0
    except (TypeError, ValueError):
        total = 0
    if total < 2:
        return []
    last = min(total, MAX_PAGES)
    parts = urlsplit(cat_url)
    urls = []
    for n in range(2, last + 1):
        q = [(k, v) for k, v in parse_qsl(parts.query) if k != "p"] + [("p", str(n))]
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
    return [cat_url] + _page_urls(html, cat_url or page.url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/pflege/gesicht/gesichtpflege/"
    print(json.dumps(scrape(target), ensure_ascii=False))
