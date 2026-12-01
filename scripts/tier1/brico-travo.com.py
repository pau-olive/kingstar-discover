# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: brico-travo.com
"""brico-travo.com (bricolaje / material de obra, FR) — PrestaShop con tema
propio "prestaexpert".

POR QUE SE HABIA DESCARTADO: "PrestaShop pero categorias sin tarjetas sin JS".
El falso negativo viene del SELECTOR: este tema NO usa
`article.product-miniature` ni `div.thumbnail-container`, usa
`article.product-list` dentro de `section.row.g-2`. El HTML servido por httpx
(44 KB) YA trae las 12 tarjetas con nombre, imagen y precio — comprobado contra
el DOM renderizado con Chrome real, que da exactamente las mismas 12. Tier 1.

PRECIO: `strong.price` — unico importe de la tarjeta, no hay tachado (medido:
  1 solo `.price` en las 12 tarjetas, ningun `.regular-price`/`del`/`s`).
  Es TTC: la ficha pone "117,93 € TTC" y el JSON-LD `offers.price` dice 117.93,
  el mismo numero del listado. Ojo con la eco-participacion ("Dont 0,85 €
  d'eco-participation"), que es un desglose dentro del precio y vive FUERA de
  `strong.price`. Moneda EUR.

NOMBRE: `a.name` (atributo `title`, completo).
IMAGEN: `data-src` o `src` (ambos ya absolutos, webp).
EAN: el slug acaba en el GTIN
  (`...-en-coffret---metabo-4061792196483.html`); se valida con el digito de
  control GS1 y se descartan prefijos de circulacion restringida. Confirmado
  contra `gtin13` del JSON-LD de la ficha. `asin` NUNCA se emite.
SCOPE: `section.row` que contiene las tarjetas (no hay carruseles de cross-sell
  en el listado, pero se acota por si acaso).
PAGINACION: `?page=N` (comprobado: 0 productos solapados entre la 1 y la 2;
  la propia pagina dice "Affichage 1/12 de 34 pages").
"""
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.brico-travo.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "fr-FR,fr;q=0.9",
}
MAX_PAGES = 6
SCRAPE_PAGES = 2
_PRECIO_RE = re.compile(r"\d{1,3}(?:[ . ]\d{3})*(?:,\d{1,2})?\s*€")
_EAN_SLUG_RE = re.compile(r"(?<!\d)(\d{12,14})(?!\d)\.html?$", re.I)
_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                 "25", "26", "27", "28", "29")


def _clean(t):
    return re.sub(r"\s+", " ", (t or "").replace(" ", " ")).strip()


def _gtin(valor):
    """GTIN utilizable o "". Mismo criterio que backend/app/ean_utils.py."""
    c = re.sub(r"\D", "", str(valor or ""))
    if len(c) not in (8, 12, 13, 14) or set(c) == {"0"}:
        return ""
    d = [int(x) for x in c]
    cuerpo = d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    if (10 - suma % 10) % 10 != d[-1]:
        return ""
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _RESTRINGIDOS:
        return ""
    return c


def _cards(soup):
    arts = [e for e in soup.find_all("article")
            if e.get("class") and "product-list" in e.get("class")]
    if arts:
        return arts
    return soup.select("article.product-list")


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out, vistos = [], set()
    for card in _cards(soup):
        a = card.select_one("a.name[href]") or card.select_one("a[href]")
        nombre = ""
        if a is not None:
            nombre = _clean(a.get("title") or a.get_text(" ", strip=True))
        if not nombre:
            img0 = card.select_one("img[alt]")
            nombre = _clean(img0.get("alt")) if img0 is not None else ""

        p_el = card.select_one("strong.price") or card.select_one(".price")
        precio = ""
        if p_el is not None:
            m = _PRECIO_RE.search(_clean(p_el.get_text(" ", strip=True)))
            precio = _clean(m.group(0)) if m else ""

        imagen = ""
        img = card.select_one("img")
        if img is not None:
            for attr in ("data-src", "src", "data-original"):
                v = (img.get(attr) or "").strip()
                if v and not v.startswith("data:"):
                    imagen = urljoin(BASE, v)
                    break

        href = (a.get("href") if a is not None else "") or ""
        url = urljoin(base_url or BASE, href) if href else (base_url or BASE)

        if not (nombre and precio) or url in vistos:
            continue
        vistos.add(url)
        prod = {"nombre": nombre[:200], "precio": precio, "imagen": imagen, "url": url}
        m = _EAN_SLUG_RE.search(urlsplit(url).path)
        ean = _gtin(m.group(1)) if m else ""
        if ean:
            prod["ean"] = ean          # sin `asin`: nunca se inventa
        out.append(prod)
    return out


def _page_url(cat_url, n):
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"]
    if n > 1:
        q.append(("page", str(n)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def _listing_urls(html, cat_url):
    nums = {int(x) for x in re.findall(r"[?&]page=(\d{1,4})", html or "")}
    last = min(max(nums) if nums else 1, MAX_PAGES)
    return [_page_url(cat_url, n) for n in range(2, last + 1)]


async def extract_products(page):           # <- lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _listing_urls(html, cat_url or page.url)


def scrape(url):                            # <- para probar y para standalone
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as cli:
        r = cli.get(url)
        r.raise_for_status()
        todos = _parse(r.text, str(r.url))
        vistos = {p["url"] for p in todos}
        for extra in _listing_urls(r.text, str(r.url))[:SCRAPE_PAGES - 1]:
            try:
                r2 = cli.get(extra)
                if r2.status_code != 200:
                    break
                nuevos = [p for p in _parse(r2.text, str(r2.url)) if p["url"] not in vistos]
            except Exception:
                break
            if not nuevos:
                break
            vistos.update(p["url"] for p in nuevos)
            todos.extend(nuevos)
    return todos


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/186-visseuse"
    print(json.dumps(scrape(u), ensure_ascii=False))
