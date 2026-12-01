# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: ollo.it
"""ollo.it (Ollo Store, elettronica) — CMS propio (ColdFusion, URLs /c_NNN).

POR QUE SE HABIA DESCARTADO: el barrido lo marco "listados por JS". No lo es.
Lo que pasa es que la URL de categoria `/<slug>/c_<id>` es una LANDING que solo
trae carruseles; el LISTADO de verdad esta en `/<slug>/c_<id>?page=N`, con otra
plantilla de tarjeta (`div.layout-container.box-product-catalog`). Con httpx y
`?page=1` salen 12 productos por pagina, 1.316 en la categoria SSD. Tier 1.

SCOPE
  * `?page=N` (LISTADO)  -> `div.box-product-catalog`, 12 por pagina.
  * sin `?page` (LANDING) -> respaldo con las tarjetas `div.product-item` de los
    carruseles, EXCLUYENDO la lista `category-purchased-together-*`
    ("Acquistati insieme a ..."): son 40 productos de OTRAS categorias
    (Monitor, Cuffie, Alimentatori...). Medido en /ssd/c_1093: 79 tarjetas, 39
    de SSD (20 "piu venduti" + 15 "in offerta" + 4 "migliori offerte") y 40 de
    cross-sell. Sin ese filtro se colarian las 40.

PRECIO: `span.itemPrice.redB1` = precio de VENTA. El `span.itemPrice` SIN
  modificador (o con `line-through` en los carruseles) es el precio ANTERIOR,
  mas alto (OWC Aura Pro IV: 403,10 € de venta y 443,40 € tachado; el
  `data-item` del enlace confirma price=403.1 / discount=40.3).
  Se descarta `span.itemPrice.custom-format`, que parte los decimales y da
  textos como "403 ' 10 €". Verificado contra la ficha: JSON-LD offers.price
  403.10 = el que emitimos. Precios IVA INCLUIDA ("i prezzi devono intendersi
  IVA inclusa" en el pie). Moneda EUR.

NOMBRE: `h3.product-name a`; cuando el texto viene cortado con "..." se
  reconstruye con `item_brand` + `item_name` del `data-item` del enlace.
EAN: no se publica ni en listado ni en ficha (el JSON-LD solo trae `sku` interno
  909282 y el `mpn` del fabricante). Los numeros de 13 cifras del HTML son
  cache-busters de los assets. No se emite `ean` ni `asin`.
PAGINACION: `?page=N` (comprobado: 0 productos solapados entre page=1 y page=2).
"""
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.ollo.it"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "it-IT,it;q=0.9",
}
MAX_PAGES = 8
SCRAPE_PAGES = 2
_EXCLUIR_LISTA = re.compile(r"purchased-together", re.I)


def _clean(t):
    return re.sub(r"\s+", " ", (t or "").replace(" ", " ")).strip()


def _lista_id(card):
    for a in card.select("[data-item]"):
        try:
            d = json.loads(a.get("data-item"))[0]
        except Exception:
            continue
        return str(d.get("item_list_id") or "")
    return ""


def _precio(card):
    """Precio de VENTA. `.redB1` es el grande; el itemPrice pelado es el anterior."""
    el = card.select_one("span.itemPrice.redB1")
    if el is None:
        for cand in card.select("span.itemPrice"):
            cls = cand.get("class") or []
            if "custom-format" in cls or "line-through" in cls:
                continue
            el = cand
            break
    if el is None:
        return ""
    txt = _clean(el.get_text(" ", strip=True))
    m = re.search(r"\d[\d.\s]*(?:,\d{1,2})?\s*€", txt)
    return _clean(m.group(0)) if m else ""


def _imagen(card):
    img = (card.select_one("a.product-img img") or card.select_one(".item-image img")
           or card.select_one("img"))
    if img is None:
        return ""
    for attr in ("data-src", "data-original", "src"):
        v = (img.get(attr) or "").strip()
        if v and not v.startswith("data:") and "placeholder" not in v:
            return urljoin(BASE, v)
    return ""


def _nombre(card):
    """Nombre completo. El texto del h3 viene TRUNCADO con "..." en los nombres
    largos (Asus ROG Strix IMPACT III ... Ottico 12000...), asi que en ese caso
    se reconstruye con `item_brand` + `item_name` del `data-item`."""
    a = card.select_one("h3.product-name a") or card.select_one("div.product-name a")
    texto = _clean(a.get_text(" ", strip=True)) if a is not None else ""
    if texto and not re.search(r"(?:\.\.\.|…)$", texto):
        return texto
    for x in card.select("[data-item]"):
        try:
            d = json.loads(x.get("data-item"))[0]
        except Exception:
            continue
        marca = _clean(d.get("item_brand"))
        nom = _clean(d.get("item_name"))
        if nom:
            return _clean(marca + " " + nom) if marca and not nom.startswith(marca) else nom
    if texto:
        return texto
    img = card.select_one("img[alt]")
    return _clean(img.get("alt")) if img is not None else ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    cards = soup.select("div.box-product-catalog")
    if not cards:
        # LANDING: solo carruseles. Se excluye el de "Acquistati insieme a ...",
        # que son productos de otras categorias.
        cards = [c for c in soup.select("div.product-item")
                 if not _EXCLUIR_LISTA.search(_lista_id(c))]
    out, vistos = [], set()
    for card in cards:
        nombre = _nombre(card)
        precio = _precio(card)
        a = (card.select_one("h3.product-name a[href]")
             or card.select_one("a.product-link[href]")
             or card.select_one('a[href*="/p_"]') or card.select_one("a[href]"))
        url = urljoin(base_url or BASE, a.get("href")) if a is not None else (base_url or BASE)
        if not (nombre and precio) or url in vistos:
            continue
        vistos.add(url)
        out.append({"nombre": nombre[:200], "precio": precio,
                    "imagen": _imagen(card), "url": url})
    return out


def _page_url(cat_url, n):
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"]
    q.append(("page", str(n)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def _listing_urls(html, cat_url):
    nums = {int(x) for x in re.findall(r"[?&]page=(\d{1,4})", html or "")}
    last = min(max(nums) if nums else 1, MAX_PAGES)
    return [_page_url(cat_url, n) for n in range(1, max(last, 1) + 1)]


async def extract_products(page):           # <- lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    """La landing /c_<id> no es listado: se emiten siempre las `?page=N`."""
    try:
        html = await page.content()
    except Exception:
        html = ""
    return _listing_urls(html, cat_url or page.url)


def scrape(url):                            # <- para probar y para standalone
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as cli:
        objetivo = url if "page=" in (urlsplit(url).query or "") else _page_url(url, 1)
        todos, vistos = [], set()
        for n in range(SCRAPE_PAGES):
            u = objetivo if n == 0 else _page_url(objetivo, n + 1)
            try:
                r = cli.get(u)
                if r.status_code != 200:
                    break
                nuevos = [p for p in _parse(r.text, str(r.url)) if p["url"] not in vistos]
            except Exception:
                break
            if not nuevos:
                break
            vistos.update(p["url"] for p in nuevos)
            todos.extend(nuevos)
            if "page=" in (urlsplit(url).query or ""):
                break
    return todos


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/ssd/c_1093"
    print(json.dumps(scrape(u), ensure_ascii=False))
