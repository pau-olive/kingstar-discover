# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: joguiba.com
"""joguiba.com (juguetes, Farres Intex SL) — CMS propio sobre jQuery.

POR QUE SE HABIA DESCARTADO: el barrido lo marco "listado por JS". No lo es: el
listado llega renderizado por el servidor, pero la tarjeta es un
`<li class="column productsList">` — buscar `div.productsList` devuelve 0, y de
ahi el falso negativo. Con httpx y el selector correcto salen 40 productos por
pagina en las subcategorias `/<slug>/s/<id>` y 20 en las categorias
`/<slug>/c/<id>`. Tier 1, sin navegador.

DOS TIPOS DE URL (ambas validas, los productos son SIEMPRE de la categoria):
  /<slug>/s/<id>  subcategoria -> listado completo, 40 por pagina, paginado
  /<slug>/c/<id>  categoria    -> dos bloques del servidor, "Productos
                  destacados" + "Ultimas novedades en <categoria>", 20 en total.
                  El "VER TODO" que falta es JS, pero los 20 que si vienen son
                  de la categoria (no hay carrusel de cross-sell de otras).

PRECIO: microdato `[itemprop="price"]`, que es el precio de VENTA.
  En los rebajados la tarjeta trae DOS importes y el tachado va PRIMERO:
      <div class="euros_only"><span content="29.99">29.99</span> €</div>
      <span class="dto"><span itemprop="price" content="24.99">24.99</span> €</span>
  Leer el texto del `.pricesWrapper` daria el tachado; por eso se usa el
  microdato. Verificado contra ficha (SPI6044952: listado 24.99 €, ficha
  24.99 € con 29.99 € tachado). Moneda EUR, precios con IVA (B2C espanol).

IMAGEN: `src` es `img/content/blank.jpg` (lazy-load); la buena en `data-src`.
URL: la pagina declara `<base href="https://www.joguiba.com">`; los href relativos
  se resuelven contra el DOMINIO. Resolverlos contra la URL de la categoria da
  404 (/coches-rc/s/<slug>/p/<id>).
NOMBRE: `p[itemprop="name"] a` — completo, sin truncar.
EAN: no se publica. El id (`LIT661228`, `MATJKD88`) es la referencia interna y
  el numero final del slug es la del fabricante, no un GTIN. No se emite ean
  ni `asin`.
PAGINACION: `/<slug>/s/<id>/<n>` con n = pagina-1 (el enlace "2" apunta a /1).
  Comprobado: la pagina /1 no comparte ningun producto con la /0.
"""
import json
import re
import sys
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.joguiba.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9",
}
MAX_PAGES = 8
SCRAPE_PAGES = 2
_SUB_RE = re.compile(r"^(?P<pre>/.*?/s/\d+)(?:/(?P<n>\d+))?/?$")


def _clean(t):
    return re.sub(r"\s+", " ", (t or "")).strip()


def _num(txt):
    m = re.search(r"\d[\d.,]*", str(txt or ""))
    return m.group(0) if m else ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out, vistos = [], set()
    for item in soup.select("li.productsList"):
        n_el = item.select_one('p[itemprop="name"] a') or item.select_one('p[itemprop="name"]')
        nombre = _clean(n_el.get("title") if n_el and n_el.get("title")
                        else (n_el.get_text(" ", strip=True) if n_el else ""))
        if not nombre:
            img0 = item.select_one("img[alt]")
            nombre = _clean(img0.get("alt")) if img0 else ""

        # precio de VENTA: el microdato. NO el texto del .pricesWrapper, que en
        # los rebajados empieza por el tachado (div.euros_only).
        precio = ""
        p_el = item.select_one('[itemprop="price"]')
        if p_el is not None:
            precio = _num(p_el.get("content") or p_el.get_text(strip=True))
        if precio:
            cur = item.select_one('[itemprop="priceCurrency"]')
            sym = _clean(cur.get_text(strip=True)) if cur is not None else ""
            if sym in ("", "EUR"):
                sym = "€"
            precio = f"{precio} {sym}"
        else:
            precio = ""

        imagen = ""
        i_el = item.select_one("img")
        if i_el is not None:
            imagen = (i_el.get("data-src") or i_el.get("data-original") or "")
            if not imagen:
                cand = i_el.get("src") or ""
                if cand and "blank" not in cand and not cand.startswith("data:"):
                    imagen = cand
            if imagen:
                imagen = urljoin(BASE + "/", imagen)

        a_el = (item.select_one('p[itemprop="name"] a[href]')
                or item.select_one('a[href*="/p/"]') or item.select_one("a[href]"))
        # OJO: la pagina trae <base href="https://www.joguiba.com">, asi que los
        # href relativos se resuelven contra el DOMINIO, no contra la URL de la
        # categoria (hacerlo contra la URL da /coches-rc/s/<slug>/p/<id> -> 404).
        url = urljoin(BASE + "/", a_el.get("href")) if a_el is not None else base_url

        if nombre and precio and url not in vistos:
            vistos.add(url)
            out.append({"nombre": nombre[:200], "precio": precio,
                        "imagen": imagen, "url": url})
    return out


def _page_url(cat_url, n):
    """Pagina n (1-based) de una subcategoria /<slug>/s/<id>[/<k>] -> k = n-1."""
    m = _SUB_RE.match(cat_url.replace(BASE, "") or "/")
    if not m:
        return ""
    if n <= 1:
        return BASE + m.group("pre")
    return f"{BASE}{m.group('pre')}/{n - 1}"


def _listing_urls(html, cat_url):
    ruta = cat_url.replace(BASE, "")
    if not _SUB_RE.match(ruta or "/"):
        return []                     # /c/<id> no pagina por URL
    pre = _SUB_RE.match(ruta).group("pre")
    nums = {int(x) for x in re.findall(re.escape(pre) + r"/(\d{1,3})\b", html)}
    last = (max(nums) + 1) if nums else 1
    return [_page_url(cat_url, n) for n in range(2, min(last, MAX_PAGES) + 1)]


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
                nuevos = [p for p in _parse(r2.text, str(r2.url))
                          if p["url"] not in vistos]
            except Exception:
                break
            if not nuevos:
                break
            vistos.update(p["url"] for p in nuevos)
            todos.extend(nuevos)
    return todos


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/coches-rc/s/1227"
    print(json.dumps(scrape(u), ensure_ascii=False))
