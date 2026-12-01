# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: manomano.de
"""Scraper de manomano.de (ManoMano, marketplace de bricolaje/jardin/hogar).

ACCESO (medido 2026-10-02 desde este servidor, misma IP, SIN proxy):
    httpx con cabeceras minimas (solo UA) ............ 403 (Cloudflare)
    httpx con cabeceras de navegador COMPLETAS ....... 200   <- via buena
Las cabeceras que hacen falta: Accept realista, Accept-Language del pais,
Upgrade-Insecure-Requests, Sec-Fetch-* y sec-ch-ua*. No hace falta navegador.
Tier 3: el dato llega en JSON embebido (`__NEXT_DATA__`, Next.js).

ESTE SITIO ES UN MARKETPLACE. Decision tomada tras verificarlo (ver abajo):
se trata como tienda normal y SE EMITE EL VENDEDOR.
  * Cada tarjeta del listado es UNA oferta de UN vendedor identificado
    (`seller.name` / `seller.id`), no un agregado tipo "desde 114 €, 35 tiendas".
  * El precio de la tarjeta es el precio final que paga el comprador en
    ManoMano: `price.currentPrice.amountWithVat`.
  * Comprobado contra la ficha del producto rebajado 82912853 (-41 %):
      listado  -> currentPrice.amountWithVat = 84.9 ; seller = "Ganeed Lighting MFX ES"
      DOM      -> "84,90 €" grande y "145,49 €" tachado
      ficha    -> JSON-LD Offer price "84.9", seller.name "Ganeed Lighting MFX ES"
    Los tres coinciden, asi que el precio del listado es atribuible a un
    vendedor y es el que se paga. No hay comision que descontar (ManoMano no la
    expone: el vendedor publica ya el precio final).
Se emiten ademas los campos `vendedor` y `tienda` (mismo valor) para poder
filtrar por vendedor mas adelante.

PRECIO QUE SE EMITE: `price.currentPrice.amountWithVat` (B2C, IVA incluido).
Se descartan a proposito:
  * `price.retailPrice`            -> PVP tachado (145,49 € frente a 84,90 € real),
  * `price.currentPrice.amountWithoutVat` -> precio sin IVA (es el que usa el
    portal /pro: `platformConfig.mainPrice.include_vat = false`),
  * `couponValue` / `proAdvantagePercentage` -> descuentos condicionados,
  * cuotas de financiacion (Alma/Klarna) -> no estan en el JSON, pero si en el DOM.

SCOPE: solo `initialReduxState.productDiscovery.listing.products`. Los carruseles
de recomendacion (`productRecommendation`) y el bloque `sponsoredProducts`
quedan fuera. Los patrocinados que SI van inyectados dentro del listado se
conservan (son ofertas reales de la misma categoria: en
/ventiladores-de-techo-187 los 56 items tienen `categoriesLastId = 187`), pero
se marcan con `patrocinado` y se deduplican entre paginas, porque se repiten en
todas (pagina 1 y 2 comparten exactamente esos 7 y ningun otro).

NOMBRE: `title` del JSON, completo (el `h2`/`a` del DOM va cortado con "...").
IMAGEN: `images.largeUrl`/`regularUrl` (absoluta de cdn.manomano.com). El DOM
solo trae la primera `img` con src y las otras 4 del carrusel vacias (lazyload).

EAN: el listado NO trae ningun GTIN (`sku` viene vacio en los 56 productos y no
hay campo `ean`/`gtin`). Solo aparece en la ficha (JSON-LD `gtin`), y pedir 56
fichas por pagina no cabe en el presupuesto de peticiones. Por eso este script
NO emite `ean`: antes nada que un numero inventado. Nunca se emite `asin`.

PAGINACION: `?page=N`, 56 productos por pagina, real (comprobada: la pagina 2 no
comparte con la 1 mas que los 7 patrocinados). `nbPages` sale del propio JSON.
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import urljoin, urlparse, urlunparse, parse_qsl, urlencode

from bs4 import BeautifulSoup

BASE = "https://www.manomano.de"
CDN = "https://cdn.manomano.com"
MAX_PAGES = 6              # 6 x 56 = 336 productos por categoria como tope
SCRAPE_PAGES = 2           # lo que recorre scrape() en modo prueba/standalone

# Idioma y zona por plataforma (el host manda; no hay dominios cableados aparte
# de BASE, que solo sirve de valor por defecto para __main__).
_LOCALES = {
    "manomano.fr": ("fr-FR,fr;q=0.9", "fr-FR", "Europe/Paris"),
    "manomano.de": ("de-DE,de;q=0.9", "de-DE", "Europe/Berlin"),
    "manomano.es": ("es-ES,es;q=0.9", "es-ES", "Europe/Madrid"),
    "manomano.it": ("it-IT,it;q=0.9", "it-IT", "Europe/Rome"),
    "manomano.co.uk": ("en-GB,en;q=0.9", "en-GB", "Europe/London"),
}
_DEFAULT_LOCALE = ("fr-FR,fr;q=0.9", "fr-FR", "Europe/Paris")

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36")

_NEXT_RE = re.compile(
    r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


def _host(url):
    """Host sin www a partir de la URL (deduce plataforma, nada cableado)."""
    try:
        h = (urlparse(url or "").netloc or "").lower()
    except Exception:
        h = ""
    if not h:
        h = urlparse(BASE).netloc.lower()
    return h[4:] if h.startswith("www.") else h


def _locale_for(url):
    return _LOCALES.get(_host(url), _DEFAULT_LOCALE)


def _headers(url):
    accept_language = _locale_for(url)[0]
    return {
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
                  "image/avif,image/webp,image/apng,*/*;q=0.8,"
                  "application/signed-exchange;v=b3;q=0.7",
        "Accept-Language": accept_language,
        "Accept-Encoding": "gzip, deflate, br",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "sec-ch-ua": '"Chromium";v="139", "Not;A=Brand";v="99", '
                     '"Google Chrome";v="139"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "Cache-Control": "max-age=0",
        "Connection": "keep-alive",
    }


# ------------------------------------------------------------------ utilidades

def _fmt_price(amount):
    """78.99 -> '78,99 €'. None / no numerico / <= 0 -> ''."""
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return f"{value:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".") + " €"


def _abs_img(raw):
    img = str(raw or "").strip()
    if not img:
        return ""
    if img.startswith("//"):
        return "https:" + img
    if img.startswith("/"):
        return CDN + img
    return img


def _next_data(html):
    """El JSON de Next.js del listado (o {})."""
    m = _NEXT_RE.search(html or "")
    if not m:
        return {}
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _listing(data):
    try:
        return (data["props"]["pageProps"]["initialReduxState"]
                    ["productDiscovery"]["listing"]) or {}
    except (KeyError, TypeError):
        return {}


# ------------------------------------------------- fuente 1: JSON embebido

def _from_next(data, base_url):
    listing = _listing(data)
    items = listing.get("products")
    if not isinstance(items, list):
        return []

    host = _host(base_url)
    site = "https://www." + host if host else BASE
    out, vistos = [], set()

    for prod in items:
        if not isinstance(prod, dict):
            continue
        if prod.get("isSellable") is False:
            continue

        nombre = re.sub(r"\s+", " ", str(prod.get("title") or "")).strip()

        # Precio: SOLO el precio corriente con IVA. retailPrice es el tachado.
        precio = ""
        price = prod.get("price")
        if isinstance(price, dict):
            cur = price.get("currentPrice")
            if isinstance(cur, dict):
                precio = _fmt_price(cur.get("amountWithVat"))
        if not nombre or not precio:
            continue

        imagen = ""
        images = prod.get("images")
        if isinstance(images, dict):
            for key in ("largeUrl", "regularUrl", "thumbnailUrl"):
                imagen = _abs_img(images.get(key))
                if imagen:
                    break
            if not imagen:
                carousel = images.get("carouselUrls")
                if isinstance(carousel, list) and carousel:
                    imagen = _abs_img(carousel[0])

        slug = str(prod.get("slug") or "").strip("/")
        article_id = str(prod.get("articleId") or "").strip()
        if slug and article_id:
            url = f"{site}/p/{slug}-{article_id}"
            # OJO: si el articulo tiene variantes, la ficha SIN `model_id`
            # abre OTRA variante con OTRO precio. Medido en manomano.de
            # 78566961 (variantsCount 3): la ficha pelada da 112 € de
            # "KRAFTWERK MF" y con ?model_id=54973303 da los 248,72 € de
            # "Maxoutil." que es lo que emite el listado. El enlace del DOM
            # lleva ese mismo parametro, asi que se reproduce.
            try:
                variantes = int(prod.get("variantsCount") or 1)
            except (TypeError, ValueError):
                variantes = 1
            model_id = str(prod.get("modelId") or "").strip()
            if variantes > 1 and model_id:
                url += "?model_id=" + model_id
        else:
            url = base_url

        clave = url or article_id
        if clave in vistos:
            continue
        vistos.add(clave)

        item = {"nombre": nombre, "precio": precio, "imagen": imagen, "url": url}

        # Marketplace: el vendedor va en el dict para poder filtrar por el.
        seller = prod.get("seller")
        if isinstance(seller, dict):
            vendedor = re.sub(r"\s+", " ", str(seller.get("name") or "")).strip()
            if vendedor:
                item["vendedor"] = vendedor
                item["tienda"] = vendedor
        if prod.get("hasSponsoredLabel"):
            item["patrocinado"] = True
        out.append(item)
    return out


# ------------------------------------------- fuente 2: DOM (ultimo recurso)

_PRICE_TXT_RE = re.compile(r"\d[\d.\s\u00a0]*,\d{2}\s*€")


def _from_dom(soup, base_url):
    """Respaldo muy conservador.

    El DOM de ManoMano pinta el precio troceado en varios `span` sin etiqueta
    (p.ej. "29" "84" "0,90" "€") y solo unas pocas tarjetas traen
    `data-testid="price-main"`. Por eso aqui solo se emite producto cuando el
    precio viene en un contenedor identificado; si no, se devuelve [] y que
    manden los datos del JSON. Antes nada que un precio inventado.
    """
    scope = (soup.select_one('[data-testid="products-layout-category"]')
             or soup.select_one('[data-testid="products-layout-search"]')
             or soup)
    out = []
    for card in scope.select('[data-testid="productCardVertical"]'):
        p_el = (card.select_one('[data-testid="price-main"]')
                or card.select_one('[data-testid="detailed-price"]'))
        if p_el is None:
            continue
        block = BeautifulSoup(str(p_el), "lxml")
        for junk in block.select('[data-testid="price-retail"]'):
            junk.decompose()                      # fuera el PVP tachado
        m = _PRICE_TXT_RE.search(block.get_text(" ", strip=True).replace("\u00a0", " "))
        if not m:
            continue
        precio = re.sub(r"\s+", "", m.group(0).replace("€", "")) + " €"

        a_el = card.select_one('a[href^="/p/"]')
        # Se conserva la query del enlace (`?model_id=` elige la variante y con
        # ella el precio: quitarlo apunta a otra oferta mas barata o mas cara).
        url = urljoin(base_url or BASE, a_el.get("href")) if a_el else (base_url or BASE)

        nombre = ""
        for cand in card.select('a[href^="/p/"] , h2, h3'):
            txt = re.sub(r"\s+", " ", cand.get_text(" ", strip=True)).strip()
            if len(txt) > len(nombre):
                nombre = txt
        nombre = nombre.rstrip("… .")

        imagen = ""
        i_el = card.select_one("img[src]")
        if i_el:
            imagen = _abs_img(i_el.get("src"))

        if nombre and precio:
            out.append({"nombre": nombre, "precio": precio,
                        "imagen": imagen, "url": url})
    return out


def _parse(html, base_url):
    items = _from_next(_next_data(html), base_url)
    if items:
        return items
    return _from_dom(BeautifulSoup(html or "", "lxml"), base_url)


# ----------------------------------------------------------------- paginacion

def _page_url(url, n):
    parts = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"]
    if n > 1:
        q.append(("page", str(n)))
    return urlunparse(parts._replace(query=urlencode(q)))


def _page_urls(html, cat_url):
    """Paginas 2..N del listado. `nbPages` viene en el propio JSON."""
    listing = _listing(_next_data(html))
    try:
        nb_pages = int(listing.get("nbPages") or 1)
    except (TypeError, ValueError):
        nb_pages = 1
    if nb_pages <= 1:
        return []
    last = min(nb_pages, MAX_PAGES)
    return [_page_url(cat_url, n) for n in range(2, last + 1)]


# ----------------------- Chrome real con pantalla (solo si httpx se cae) -----
# Hoy NO hace falta: httpx con cabeceras completas devuelve 200. Queda como
# respaldo por si Cloudflare endurece el muro. Si no hay Chrome real -> [].

_CHALLENGE_MARKS = ("just a moment", "un momento", "einen moment",
                    "attention required", "access denied",
                    "checking your browser", "verifying you are human",
                    "pardon our interruption", "cf-browser-verification")

_XVFB_DISPLAY = ":97"
_XVFB_PROC = None


def _ensure_display():
    """Chrome DEBE tener pantalla (headless lo cazan). Arranca un Xvfb si hace falta."""
    global _XVFB_PROC
    if sys.platform.startswith("win") or sys.platform == "darwin":
        return True
    disp = os.environ.get("DISPLAY")
    if disp and os.path.exists(
            "/tmp/.X11-unix/X" + disp.lstrip(":").split(".")[0]):
        return True
    if _XVFB_PROC is not None and _XVFB_PROC.poll() is None:
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return True
    if os.path.exists("/tmp/.X%s-lock" % _XVFB_DISPLAY.lstrip(":")):
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return True
    try:
        _XVFB_PROC = subprocess.Popen(
            ["Xvfb", _XVFB_DISPLAY, "-screen", "0", "1366x900x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(2)
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return _XVFB_PROC.poll() is None
    except Exception:
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _stop_display():
    """No dejar Xvfb vivo si lo arranco este script."""
    global _XVFB_PROC
    if _XVFB_PROC is not None and _XVFB_PROC.poll() is None:
        try:
            _XVFB_PROC.terminate()
            _XVFB_PROC.wait(timeout=5)
        except Exception:
            try:
                _XVFB_PROC.kill()
            except Exception:
                pass
    _XVFB_PROC = None


_CHROME_CANDIDATES = [
    "/usr/bin/google-chrome-stable", "/usr/bin/google-chrome",
    "/opt/google/chrome/chrome",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]


def _is_challenge(html):
    head = (html or "")[:8000].lower()
    return any(mark in head for mark in _CHALLENGE_MARKS)


async def _scrape_browser(url):
    """Chrome real con pantalla. Siempre cierra navegador y Xvfb."""
    if not _ensure_display():
        return []
    locale = _locale_for(url)
    args = ["--no-sandbox", "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled",
            "--no-first-run", "--no-default-browser-check",
            "--window-size=1366,900", "--lang=" + locale[1]]
    try:
        from playwright.async_api import async_playwright
    except Exception:
        _stop_display()
        return []
    pw = await async_playwright().start()
    browser = None
    try:
        try:
            browser = await pw.chromium.launch(channel="chrome", headless=False, args=args)
        except Exception:
            for exe in _CHROME_CANDIDATES:
                if not os.path.exists(exe):
                    continue
                try:
                    browser = await pw.chromium.launch(executable_path=exe,
                                                       headless=False, args=args)
                    break
                except Exception:
                    continue
        if browser is None:
            return []
        ctx = await browser.new_context(locale=locale[1], timezone_id=locale[2],
                                        viewport={"width": 1366, "height": 900},
                                        extra_http_headers={
                                            "Accept-Language": locale[0]})
        page = await ctx.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception:
            pass
        deadline = time.time() + 35
        while time.time() < deadline:
            html = await page.content()
            items = _parse(html, page.url)
            if items:
                return items
            if not _is_challenge(html):
                break
            await page.wait_for_timeout(2000)
        return _parse(await page.content(), page.url)
    finally:
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                pass
        try:
            await pw.stop()
        except Exception:
            pass
        _stop_display()


# ------------------------------------------- puntos de entrada del contrato

async def extract_products(page):
    """Lo llama el worker de KSD sobre la pagina ya cargada. NUNCA cierra `page`.

    Si la pagina es el muro de Cloudflare y no hay dato, devuelve [] -- jamas
    un precio cacheado.
    """
    try:
        html = await page.content()
    except Exception:
        return []
    try:
        url = page.url or BASE
    except Exception:
        url = BASE
    return _parse(html, url)


async def discover_listing_urls(page, cat_url):
    """URLs de las paginas siguientes (`?page=N`, 56 productos por pagina)."""
    try:
        html = await page.content()
    except Exception:
        return []
    return _page_urls(html, cat_url or (page.url if page else BASE))


def _fetch(url):
    """HTML del listado con cabeceras de navegador completas (200)."""
    import httpx
    with httpx.Client(headers=_headers(url), follow_redirects=True,
                      timeout=40) as client:
        r = client.get(url)
        if r.status_code != 200:
            return ""
        return r.text


def scrape(url):
    """Prueba / standalone: httpx con cabeceras completas, varias paginas.

    Si no hay dato fresco devuelve lista vacia (nunca cache).
    """
    url = url or BASE
    tiene_pagina = "page=" in (urlparse(url).query or "")
    paginas = [url] if tiene_pagina else [_page_url(url, n)
                                          for n in range(1, SCRAPE_PAGES + 1)]
    todos, vistos, html_primera = [], set(), ""
    for i, u in enumerate(paginas):
        if i:
            time.sleep(1.1)                 # ~1 peticion/segundo
        try:
            html = _fetch(u)
        except Exception:
            html = ""
        if not i:
            html_primera = html
        nuevos = [p for p in _parse(html, u) if p.get("url") not in vistos]
        for p in nuevos:
            vistos.add(p.get("url"))
        todos.extend(nuevos)
        if not nuevos:
            break
    if todos:
        return todos
    # httpx no ha dado nada: ¿muro anti-bot? -> Chrome real con pantalla
    if html_primera and not _is_challenge(html_primera):
        return []
    try:
        return asyncio.run(_scrape_browser(url))
    except Exception:
        return []


def listing_urls(url):
    try:
        return _page_urls(_fetch(url), url)
    except Exception:
        return []


if __name__ == "__main__":
    targets = sys.argv[1:] or [BASE + "/bohrmaschinen-1146"]
    todos = []
    for t in targets:
        todos.extend(scrape(t))
    print(json.dumps(todos, ensure_ascii=False))
