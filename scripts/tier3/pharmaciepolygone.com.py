# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: pharmaciepolygone.com
"""Pharmacie du Polygone (pharmaciepolygone.com) - Sylius, NO Magento.

El listado de cada taxon se pinta entero en cliente con Algolia InstantSearch
(el HTML no trae ni un enlace `/fr/products/`), asi que se ataca su API interna,
que es la que usa la propia web y va en httpx sin navegador:

  POST https://vkqk57jw3l-dsn.algolia.net/1/indexes/<indice>/query
  filters=is_enabled:true AND taxonCodes:<codigo del taxon>

Las credenciales (app id + search key solo-lectura), el indice y el codigo del
taxon estan publicados en el propio HTML de la categoria (`#algolia-index`,
`#algolia-taxon`, `window.algoliaOptions`); el script los lee de ahi y solo cae
a los valores por defecto si no aparecen. 27.993 productos indexados y 277 solo
en "dentifrices": el veredicto de "una sola categoria con productos" venia de
leer el DOM vacio, no del catalogo.

- Precio: campo `price` del registro (precio vigente, TTC; Francia obliga a
  publicar PVP con IVA). `originalPrice` es el tachado y NO se usa. Verificado
  en ficha: Elgydium Blancheur 4,74 € (`itemprop=price content="4.74"`) con
  7,98 € tachado, igual que devuelve Algolia. Moneda: EUR.
- Imagen: `primaryImageUrl` (relativa -> absoluta), respaldo `imageUrls[0]`,
  `image_thumbnail`, `image_small_thumbnail`.
- Nombre: `name` (completo) precedido de `brand` si no lo contiene ya.
- EAN: campo `code`. Se valida longitud 12-14, digito de control GS1 y prefijo
  de emisor real (fuera 02/04/20-29/98/99 y "000…"); medido 100/100 validos y
  con prefijos de fabricante reales (8718, 3577, 5054, 8004, 7630…). Los CIP13
  franceses (3400/3401) son codigos de barras EAN-13 reales y se dejan pasar;
  no se emite nunca el `objectID` interno de Sylius.
- Paginacion: parametro `page` de la URL -> `page` de Algolia (0-based).
"""
import json
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse, quote

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.pharmaciepolygone.com"
APP_ID = "VKQK57JW3L"
SEARCH_KEY = "edc067f1642aa970f8400d05cebf37c0"  # gitleaks:allow - clave publica de solo busqueda que la web envia al navegador
INDICE = "app_prod__prod__products__default__fr__eur"
POR_PAGINA = 48
MAX_PAGINAS = 3
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}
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


def _taxon_de_url(url):
    p = [s for s in urlparse(url).path.split("/") if s]
    if "taxons" in p:
        resto = p[p.index("taxons") + 1:]
        if resto:
            return resto[-1]
    return ""


def _pagina_de_url(url):
    for k, v in parse_qsl(urlparse(url).query):
        if k in ("page", "pagina") and v.isdigit():
            return max(int(v) - 1, 0)      # la web es 1-based, Algolia 0-based
    return 0


def _config_de_html(html):
    """app id / search key / indice / taxon que publica la propia pagina."""
    cfg = {"app": APP_ID, "key": SEARCH_KEY, "indice": INDICE, "taxon": ""}
    m = re.search(r'"algoliaAppId"\s*:\s*"([^"]+)"', html)
    if m:
        cfg["app"] = m.group(1)
    m = re.search(r'"algoliaSearchKey"\s*:\s*"([^"]+)"', html)
    if m:
        cfg["key"] = m.group(1)
    soup = BeautifulSoup(html, "lxml")
    el = soup.select_one("#algolia-index[data-value]")
    if el and el.get("data-value"):
        cfg["indice"] = el["data-value"].strip()
    el = soup.select_one("#algolia-taxon[data-value]")
    if el and el.get("data-value"):
        cfg["taxon"] = el["data-value"].strip()
    return cfg


def _consulta(cfg, taxon, pagina):
    filtros = "is_enabled:true"
    if taxon:
        filtros += f" AND taxonCodes:{taxon}"
    params = (f"hitsPerPage={POR_PAGINA}&page={pagina}"
              f"&filters={quote(filtros, safe='')}")
    url = f"https://{cfg['app'].lower()}-dsn.algolia.net/1/indexes/{cfg['indice']}/query"
    cab = {"X-Algolia-Application-Id": cfg["app"],
           "X-Algolia-API-Key": cfg["key"],
           "Content-Type": "application/json",
           "User-Agent": HEADERS["User-Agent"]}
    r = httpx.post(url, headers=cab, json={"params": params}, timeout=30)
    r.raise_for_status()
    return r.json().get("hits") or []


def _de_hits(hits):
    out, seen = [], set()
    for x in hits:
        nombre = (x.get("name") or "").strip()
        marca = (x.get("brand") or "").strip()
        if marca and marca.lower() not in nombre.lower():
            nombre = f"{marca} {nombre}".strip()
        precio = x.get("price")
        if nombre == "" or not isinstance(precio, (int, float)):
            continue
        precio = f"{float(precio):.2f}".replace(".", ",") + " €"
        img = ""
        for k in ("primaryImageUrl", "image_thumbnail", "image_small_thumbnail"):
            v = (x.get(k) or "").strip()
            if v:
                img = v
                break
        if not img:
            lst = x.get("imageUrls") or []
            if lst:
                img = str(lst[0]).strip()
        if img and not img.startswith("http"):
            img = urljoin(BASE, img)
        url = urljoin(BASE, (x.get("url") or "").strip()) if x.get("url") else BASE
        if url in seen:
            continue
        seen.add(url)
        p = {"nombre": nombre, "precio": precio, "imagen": img, "url": url}
        e = _ean_valido(x.get("code"), (x.get("objectID"),))
        if e:
            p["ean"] = e
        out.append(p)
    return out


def _del_dom(html, base_url):
    """Respaldo: tarjetas ya pintadas por InstantSearch en el navegador."""
    soup = BeautifulSoup(html, "lxml")
    out, seen = [], set()
    for box in soup.select("div.product-box"):
        a = box.select_one("a.sylius-product-name[href]") or box.select_one("a[href*='/products/']")
        nombre = a.get_text(" ", strip=True) if a else ""
        pr = box.select_one("div.sylius-product-price")
        precio = re.sub(r"\s+", " ", pr.get_text(" ", strip=True)) if pr else ""
        img = box.select_one("picture img") or box.select_one("img")
        src = ""
        if img:
            for at in ("src", "data-src", "srcset"):
                v = (img.get(at) or "").strip()
                if v and not v.startswith("data:"):
                    src = v.split(",")[0].split(" ")[0]
                    break
        if src and not src.startswith("http"):
            src = urljoin(BASE, src)
        url = urljoin(base_url or BASE, a["href"]) if a and a.get("href") else base_url
        if not (nombre and precio and any(c.isdigit() for c in precio)):
            continue
        if url in seen:
            continue
        seen.add(url)
        out.append({"nombre": nombre, "precio": precio, "imagen": src, "url": url})
    return out


async def discover_listing_urls(page, cat_url):
    p = urlparse(cat_url)
    urls = []
    for n in range(2, MAX_PAGINAS + 1):
        q = [(k, v) for k, v in parse_qsl(p.query) if k != "page"]
        q.append(("page", str(n)))
        urls.append(urlunparse(p._replace(query=urlencode(q))))
    return urls


async def extract_products(page):
    html = await page.content()
    cfg = _config_de_html(html)
    taxon = cfg["taxon"] or _taxon_de_url(page.url)
    try:
        hits = _consulta(cfg, taxon, _pagina_de_url(page.url))
        prods = _de_hits(hits)
    except (httpx.HTTPError, ValueError, KeyError):
        prods = []
    return prods or _del_dom(html, page.url)


def scrape(url):
    cfg = {"app": APP_ID, "key": SEARCH_KEY, "indice": INDICE, "taxon": ""}
    try:
        r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=30)
        if r.status_code == 200:
            cfg = _config_de_html(r.text)
    except httpx.HTTPError:
        pass
    taxon = cfg["taxon"] or _taxon_de_url(url)
    return _de_hits(_consulta(cfg, taxon, _pagina_de_url(url)))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else f"{BASE}/fr/taxons/dentifrices"
    print(json.dumps(scrape(u), ensure_ascii=False))
