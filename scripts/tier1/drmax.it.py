# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: drmax.it
"""
Script de scraping para drmax.it (farmacia online italiana, grupo Dr. Max).

Medido el 2026-10-02 desde este servidor, misma IP, SIN proxy:

    httpx con cabeceras pobres (solo UA + Accept) ............ 403
    httpx con cabeceras de navegador COMPLETAS ............... 200  ← via buena
      (Sec-Fetch-Dest/Mode/Site/User, sec-ch-ua*, Upgrade-Insecure-Requests,
       Accept realista y Accept-Language it-IT)
    Chrome real con pantalla (Xvfb) .......................... 200 (no hace falta)

El 403 del barrido no era anti-bot de verdad: era el filtro de cabeceras. Con las
cabeceras completas la categoria llega **renderizada en servidor** (Nuxt 3 con SSR),
asi que no hace falta navegador ni tocar el payload `window.__NUXT__` (que viene en
formato devalue, con referencias cruzadas, y es fragil de parsear).

Estructura del listado (verificada 2026-10-02):
  scope  : [data-test-id="product_grid"] (= div.product-listing)   ← deja fuera
           cabecera, filtros y cualquier carrusel de cross-sell
  tarjeta: li[data-catalog-tile]        (20 por pagina)
  nombre : h3.tile__title + span.tile__subtitle (el subtitulo lleva el matiz
           "Senza Zucchero", "Gusto Limone"...). NO viene truncado.
  precio : .tile__price__value          ← precio de VENTA
           Dentro hay un <span class="sr-only">"Prezzo attuale"</span> que HAY que
           quitar antes de leer el texto.
  tachado: .tile__price__before  (sr-only "Prezzo originale") -> NO se emite
  url    : a.tile__link[href], relativa (/neoboro-golado-16pst-li-mi-s-z)
  imagen : img[src] del `figure.listing-image`; es un proxy propio
           /_i/<hash>.webp?...&path=<url real urlencoded>&... -> se extrae el
           parametro `path`, que apunta a backend.drmax.it/media/catalog/product/...

VERIFICACION DE PRECIO (2026-10-02, articulo REBAJADO -45%):
  listado/script -> 5,79 €   (tachado en la tarjeta: 10,70 €)
  ficha https://www.drmax.it/neoboro-golado-16pst-li-mi-s-z dice textualmente
      "Risparmi 45%  5,79 €  10,70 €" y debajo
      "Prezzo piu basso prima di questa promozione: 5,59 €"  <- precio OMNIBUS
  O sea en la ficha hay TRES numeros y el bueno es 5,79 €, que es el que emite el
  script. Se descartan el tachado (10,70 €) y el **Omnibus** (5,59 €, "el mas bajo
  de los ultimos 30 dias"), que es mas barato que el real y por eso enganaria mas:
  el Omnibus solo aparece en la ficha, no en la tarjeta del listado.

SIN `ean` NI `asin` A PROPOSITO: la tarjeta trae un `<meta content="035760103">` que
es el **AIC/minsan** italiano (codigo de autorizacion del medicamento), NO un EAN.
Igual que el CNP portugues o la PZN alemana, no es un GTIN y meterlo como EAN
provoca matches falsos contra Amazon — el error tipico en farmacia. Ojo: la ficha
llega a publicar ese mismo codigo en un campo llamado literalmente `gtin`
("035760103", 9 digitos), lo cual es una trampa: no tiene longitud de GTIN valida
(8/12/13/14) ni pasa el digito de control, asi que nunca se emite.

PRECIO POR UNIDAD DE MEDIDA: comprobado que la tarjeta de drmax **no** pinta
ningun €/100 ml ni €/l (0 coincidencias de `€/`, "al litro", "per 100",
"prezzo unitario" en el HTML de la categoria), asi que no hay nada que filtrar por
ese lado. Aun asi el precio se lee solo de `.tile__price__value`, nunca de un
`[class*=price]` generico.

PAGINACION REAL: `?page=N`; los enlaces ya vienen en el HTML
(`/medicinali/.../gola-infiammata?page=2`, `?page=3`, ...). Verificado que NO solapa.
"""
import json
import re
import sys
import time
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode, unquote

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.drmax.it"
MAX_PAGES = 6
SCRAPE_PAGES = 2          # en prueba/standalone: 2 paginas, para no bombardear

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"),
    "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
               "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"),
    "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "Cache-Control": "max-age=0",
    "sec-ch-ua": '"Chromium";v="140", "Not=A?Brand";v="24", "Google Chrome";v="140"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Priority": "u=0, i",
}

SEL_SCOPE = '[data-test-id="product_grid"], div.product-listing'
SEL_CARD = "[data-catalog-tile]"


def _txt_sin_sr(el):
    """Texto de un nodo quitando los <span class="sr-only"> ("Prezzo attuale"...)."""
    if el is None:
        return ""
    clone = BeautifulSoup(str(el), "lxml")
    for sr in clone.select(".sr-only"):
        sr.decompose()
    return re.sub(r"\s+", " ", clone.get_text(" ", strip=True)).strip()


def _imagen(img, base_url):
    if img is None:
        return ""
    src = (img.get("src") or img.get("data-src") or img.get("data-original") or "").strip()
    if not src or src.startswith("data:"):
        ss = img.get("srcset") or ""
        src = ss.split(",")[0].strip().split(" ")[0] if ss else ""
    if not src or src.startswith("data:"):
        return ""
    # El proxy de imagenes lleva la URL real en el parametro `path` (o `m2`).
    q = dict(parse_qsl(urlsplit(src).query))
    real = q.get("path") or q.get("m2") or ""
    real = unquote(real)
    if real.startswith("http"):
        return real
    if real.startswith("https%3A"):
        return unquote(real)
    return urljoin(base_url or BASE, src)


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    scope = soup.select_one(SEL_SCOPE) or soup
    out = []
    vistos = set()
    for card in scope.select(SEL_CARD):
        a = card.select_one("a.tile__link[href]") or card.select_one(".tile__name a[href]")
        h = card.select_one("h3.tile__title") or card.select_one(".tile__title")
        nombre = re.sub(r"\s+", " ", h.get_text(" ", strip=True)).strip() if h else ""
        sub = card.select_one("span.tile__subtitle")
        if sub:
            s = re.sub(r"\s+", " ", sub.get_text(" ", strip=True)).strip()
            if s and s.lower() not in nombre.lower():
                nombre = (nombre + " " + s).strip()
        if not nombre and a:
            nombre = (a.get("aria-label") or "").strip()

        # Precio de VENTA. Nunca `.tile__price__before` (tachado).
        precio = _txt_sin_sr(card.select_one(".tile__price__value"))
        if not precio or not re.search(r"\d", precio):
            continue
        if not re.search(r"\d[\d.]*,\d{2}", precio):
            continue

        url = urljoin(base_url or BASE, a["href"]) if a else (base_url or BASE)
        imagen = _imagen(card.select_one("figure.listing-image img") or card.select_one("img"),
                         base_url)

        if not nombre:
            continue
        if url in vistos:
            continue
        vistos.add(url)
        # Sin `ean`/`asin` a proposito: el meta de la tarjeta es el AIC/minsan.
        out.append({"nombre": nombre, "precio": precio, "imagen": imagen, "url": url})
    return out


def _page_url(cat_url, n):
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "page"]
    if n > 1:
        q.append(("page", str(n)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


# ------------------------------------------- puntos de entrada del contrato KSD

async def extract_products(page):
    """Lo llama el worker de KSD sobre la pagina ya cargada. NUNCA cierra `page`."""
    try:
        html = await page.content()
        url = page.url or BASE
    except Exception:
        return []
    return _parse(html, url)


async def discover_listing_urls(page, cat_url):
    """Paginacion `?page=N`. Se leen los enlaces reales del HTML y, si no hay,
    se emite solo la pagina 1 (nunca se inventa una paginacion que el servidor
    pueda estar ignorando)."""
    urls = [_page_url(cat_url, 1)]
    hrefs = []
    try:
        hrefs = await page.eval_on_selector_all(
            'a[href*="page="]', "els => els.map(e => e.getAttribute('href'))")
    except Exception:
        hrefs = []
    paginas = set()
    for h in hrefs or []:
        m = re.search(r"[?&]page=(\d+)", h or "")
        if m:
            paginas.add(int(m.group(1)))
    for n in sorted(p for p in paginas if 1 < p <= MAX_PAGES):
        urls.append(_page_url(cat_url, n))
    return urls


def scrape(url):
    """Camino de prueba / standalone: httpx con cabeceras completas."""
    todos, vistos = [], set()
    tiene_pag = "page=" in (urlsplit(url).query or "")
    paginas = [None] if tiene_pag else list(range(1, SCRAPE_PAGES + 1))
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        for i, n in enumerate(paginas):
            u = url if n is None else _page_url(url, n)
            if i:
                time.sleep(1.2)          # <= 1 peticion/segundo por dominio
            try:
                r = c.get(u)
            except Exception:
                break
            if r.status_code != 200:
                break
            lote = _parse(r.text, u)
            nuevos = [p for p in lote if p["url"] not in vistos]
            for p in nuevos:
                vistos.add(p["url"])
            todos.extend(nuevos)
            if not nuevos:
                break
    return todos


if __name__ == "__main__":
    urls = sys.argv[1:] or [BASE + "/medicinali/influenza-e-raffreddore/gola-infiammata"]
    todos = []
    for u in urls:
        todos.extend(scrape(u))
    print(json.dumps(todos, ensure_ascii=False))
