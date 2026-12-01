# requirements: httpx, beautifulsoup4, lxml, playwright
# tier: 2
# domain: mediamarkt.hu
"""Scraper de mediamarkt.hu (MediaMarktSaturn, Hungria).

ACCESO (medido 2026-10-02 desde este servidor, misma IP, SIN proxy):
    httpx con cabeceras minimas (solo UA) ............ 403
    httpx con cabeceras de navegador COMPLETAS ....... 200   <- via buena
Las cabeceras que hacen falta: Accept realista, Accept-Language hu-HU,
Upgrade-Insecure-Requests, Sec-Fetch-* y sec-ch-ua*. No hace falta navegador,
asi que la via primaria es httpx; el navegador queda como respaldo (tier 2,
igual que mediamarkt.es / mediamarkt.be).

MISMA PLATAFORMA que mediamarkt.es, mediamarkt.be y saturn.de (los tres ya en
produccion): el listado llega resuelto en el HTML servido dentro de
`window.__PRELOADED_STATE__` (cache normalizada de Apollo). De ahi salen nombre
completo, precio de venta, imagen canonica, URL y EAN indexados por
`productId`, sin depender de las clases hash de emotion/styled-components, que
rotan en cada despliegue. Comprobado en /hu/category/...-504682.html: 205
claves de estado, 12 `GraphqlProduct` y 12 `CofrPriceFeature`.

MONEDA: HUNGRIA FACTURA EN FORINTOS (HUF), no en euros. `CofrPriceFeature`
dice `"currency": "HUF"` y `"locale": "hu-HU"`, y el JSON-LD de la misma pagina
`"priceCurrency": "HUF"`. Son importes de 5-7 cifras SIN decimales
(52999 Ft, no 52,999 €). Se emiten con el formato hungaro, separador de miles
con espacio y sufijo " Ft": `52 999 Ft`. Va con `normalize_json`
(`take_first_price`) que lo deja en `52999`; sin ese formato un `52.999` se
leeria como 52,999 euros. El IVA hungaro es del 27 % (`vatRate: 0.27`) y los
precios del listado ya lo incluyen (B2C).

PRECIO QUE SE EMITE: `CofrPriceFeature.price.amount`, el numero grande de la
tarjeta. Comprobado producto a producto contra el JSON-LD `ItemList` de la misma
pagina. Se descartan a proposito:
  * `strikePrice.amount` (type LOP/RRP)  -> tachado: "precio mas bajo de los
    ultimos 30 dias" (Omnibus) o PVP. En 1193369 vale 18999 cuando el real es
    18399; en 1495442 vale 68799 frente a 64999. Puede quedar por encima o por
    debajo del real: se descarta por lo que es, no por ser mas alto.
  * `price.installment.monthlyRate`      -> CUOTA DE FINANCIACION (1698 Ft/mes
    a 36 meses para un articulo de 52999 Ft). Es la trampa gorda de esta web:
    el importe mas visible despues del precio.
  * `price.installment.totalAmount`      -> total financiado con intereses.
  * `promoPriceApp` / `loyaltyPromoPrice(App)` -> condicionados a app o club.
  * `price.shippingCost`                 -> portes (1499 Ft), no es precio.
  * `price.discount` / `discountPercentage` -> importes de ahorro.

SCOPE: solo los `ProductListPage:` del estado (el listado de la categoria). Los
carruseles y el cross-sell viven en otras claves y quedan fuera.

MARKETPLACE: mediamarkt.hu tiene tambien ofertas de terceros
(`isProductOfTypeMarketplace` / `marketplaceSeller`). Cuando el producto es de
un vendedor tercero se emite `vendedor`/`tienda` con su nombre; el precio sigue
siendo el que paga el comprador en mediamarkt.hu. Si es de MediaMarkt, no hay
campo de vendedor.

EAN: `CofrCoreFeature.ean`, validado con el digito de control GS1 y descartando
prefijos de circulacion restringida (mismo criterio que
backend/app/ean_utils.py). Nunca se emite `asin`.

PAGINACION: `?page=N`, 12 productos por pagina; `ProductList.maxPage` dice
cuantas hay (17 en la categoria de prueba, 203 productos).

Si no hay dato fresco se devuelve lista vacia, nunca cache.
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

BASE = "https://www.mediamarkt.hu"
LOCALE = "hu-HU"
ACCEPT_LANGUAGE = "hu-HU,hu;q=0.9,en;q=0.8"
TIMEZONE = "Europe/Budapest"
CURRENCY_SUFFIX = " Ft"
MAX_PAGES = 8
SCRAPE_PAGES = 2

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36")

HEADERS = {
    "User-Agent": _UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/avif,image/webp,image/apng,*/*;q=0.8,"
              "application/signed-exchange;v=b3;q=0.7",
    "Accept-Language": ACCEPT_LANGUAGE,
    "Accept-Encoding": "gzip, deflate, br",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "sec-ch-ua": '"Chromium";v="139", "Not;A=Brand";v="99", "Google Chrome";v="139"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Cache-Control": "max-age=0",
    "Connection": "keep-alive",
}

_STATE_MARK = "window.__PRELOADED_STATE__"
_PAGED_RE = re.compile(r"paged(\d+)")
_ASSET_BASE = "https://assets.mmsrg.com/isr/166325/c1/-/"
# Prefijos GS1 de circulacion restringida (codigos internos de tienda).
_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                 "25", "26", "27", "28", "29")


# ------------------------------------------------------------------ utilidades

def _fmt_price(amount):
    """52999 -> '52 999 Ft'. Forintos: enteros, miles con espacio.

    Si por lo que sea llega un importe con decimales, se emite con coma
    decimal ('52 999,50 Ft'), que es como lo escribe Hungria y como lo lee
    `take_first_price`.
    """
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    if abs(value - round(value)) < 0.005:
        entero = f"{int(round(value)):,}".replace(",", " ")
        return entero + CURRENCY_SUFFIX
    texto = f"{value:,.2f}".replace(",", " ").replace(".", ",")
    return texto + CURRENCY_SUFFIX


def _valid_gtin(raw):
    """Solo EAN/UPC/GTIN de verdad. Mismo criterio que backend/app/ean_utils.py."""
    s = re.sub(r"\D", "", str(raw or ""))
    if len(s) not in (8, 12, 13, 14) or set(s) == {"0"}:
        return ""
    digits = [int(c) for c in s]
    body = digits[:-1][::-1]
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(body))
    if (10 - total % 10) % 10 != digits[-1]:
        return ""
    if len(s) == 12:
        s = "0" + s
    if s[:2] in _RESTRINGIDOS:
        return ""
    return s


def _load_state(html):
    """Devuelve el apolloState de window.__PRELOADED_STATE__ (o {})."""
    i = (html or "").find(_STATE_MARK)
    if i < 0:
        return {}
    j = html.find("=", i)
    if j < 0:
        return {}
    blob = html[j + 1:].lstrip()
    try:
        obj, _ = json.JSONDecoder().raw_decode(blob.replace(":undefined", ":null"))
    except ValueError:
        try:
            obj, _ = json.JSONDecoder().raw_decode(blob)
        except ValueError:
            return {}
    if isinstance(obj, dict):
        state = obj.get("apolloState")
        if isinstance(state, dict):
            return state
    return {}


def _itemlist_ld(html):
    """JSON-LD ItemList del listado -> {product_id: {...}} (respaldo y control)."""
    out = {}
    for m in re.finditer(
            r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>',
            html or "", re.S):
        try:
            data = json.loads(m.group(1))
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("@type") != "ItemList":
            continue
        for el in data.get("itemListElement") or []:
            item = (el or {}).get("item") or {}
            url = item.get("url") or ""
            mm = re.search(r"-(\d{5,})\.html", url)
            pid = mm.group(1) if mm else ""
            offers = item.get("offers") or {}
            # Solo HUF: si la pagina cambiase de moneda, mejor no inventar.
            moneda = str(offers.get("priceCurrency") or "HUF").upper()
            rec = {
                "nombre": (item.get("name") or "").strip(),
                "precio": _fmt_price(offers.get("price")) if moneda == "HUF" else "",
                "imagen": item.get("image") or "",
                "url": urljoin(BASE, url) if url else "",
            }
            out[pid or rec["url"]] = rec
    return out


# ------------------------------------------- fuente 1: estado embebido (Apollo)

def _from_state(state, ld):
    products, prices, cores, media = {}, {}, {}, {}
    pages = []

    for key, val in (state or {}).items():
        if not isinstance(val, dict):
            continue
        if key.startswith("GraphqlProduct:"):
            pid = str(val.get("id") or "")
            if pid:
                products[pid] = val
        elif key.startswith("CofrPriceFeature:"):
            pid = str(val.get("id") or "").split(":")[-1]
            if pid:
                prices[pid] = val
        elif key.startswith("CofrCoreFeature:"):
            pid = str(val.get("id") or "").split(":")[-1]
            if pid:
                cores[pid] = val
        elif key.startswith("CofrMediaAssetsFeature:"):
            pid = str(val.get("id") or "").split(":")[-1]
            if pid:
                media[pid] = val
        elif key.startswith("ProductListPage:"):
            mm = _PAGED_RE.search(key)
            n = int(mm.group(1)) if mm else 1
            ids = [str(p.get("productId")) for p in (val.get("products") or [])
                   if isinstance(p, dict) and p.get("productId")]
            if ids:
                pages.append((n, ids))

    # Scope: SOLO el listado de la categoria. Carruseles fuera.
    ordered, seen = [], set()
    for _, ids in sorted(pages, key=lambda t: t[0]):
        for pid in ids:
            if pid not in seen:
                seen.add(pid)
                ordered.append(pid)
    if not ordered:
        return []

    out = []
    for pid in ordered:
        prod = products.get(pid) or {}
        pf = prices.get(pid) or {}
        core = cores.get(pid) or {}
        fallback = ld.get(pid) or {}

        nombre = (prod.get("title") or core.get("productName")
                  or fallback.get("nombre") or "").strip()

        # Moneda: si el estado dice algo que no es HUF, no se inventa formato.
        moneda = str(pf.get("currency") or "HUF").upper()
        precio = ""
        if moneda == "HUF":
            for block in (pf.get("price"), pf.get("promoPrice")):
                if isinstance(block, dict):
                    precio = _fmt_price(block.get("amount"))
                    if precio:
                        break
        if not precio:
            precio = fallback.get("precio") or ""

        imagen = ""
        main = (media.get(pid) or {}).get("productMainImage")
        if isinstance(main, dict):
            imagen = main.get("link") or ""
        if not imagen:
            asset = prod.get("titleImageId") or prod.get("featureImageId")
            if asset:
                imagen = _ASSET_BASE + str(asset)
        if not imagen:
            imagen = fallback.get("imagen") or ""

        rel = prod.get("url") or (media.get(pid) or {}).get("urlRelative") or ""
        url = urljoin(BASE, rel) if rel else (fallback.get("url") or "")

        if not nombre or not precio:
            continue
        item = {"nombre": re.sub(r"\s+", " ", nombre), "precio": precio,
                "imagen": imagen, "url": url}

        ean = _valid_gtin(core.get("ean"))
        if ean:
            item["ean"] = ean

        # Marketplace: si lo vende un tercero, se dice quien.
        seller = pf.get("marketplaceSeller")
        nombre_vendedor = ""
        if isinstance(seller, dict):
            nombre_vendedor = str(seller.get("name") or "").strip()
        elif isinstance(seller, str):
            nombre_vendedor = seller.strip()
        if nombre_vendedor:
            item["vendedor"] = nombre_vendedor
            item["tienda"] = nombre_vendedor
        out.append(item)
    return out


# ------------------------------------------- fuente 3: DOM (ultimo recurso)

_PRICE_TXT_RE = re.compile(r"\d[\d.\s\u00a0]*(?:,\d+)?\s*Ft")


def _from_dom(soup, base_url):
    """DOM acotado al listado (nunca carruseles). Solo si falla el estado."""
    scope = (soup.select_one('[data-test="mms-search-srp-productlist"]')
             or soup.select_one('[data-test="mms-product-list"]')
             or soup)
    out = []
    for card in scope.select('[data-test="mms-product-card"]'):
        t_el = card.select_one('[data-test="product-title"]')
        nombre = ""
        if t_el:
            holder = t_el.find_parent(attrs={"title": True})
            nombre = (holder.get("title") if holder else "") or t_el.get_text(" ", strip=True)
        nombre = re.sub(r"\s+", " ", nombre).strip()

        precio = ""
        p_el = card.select_one('[data-test="mms-price"]')
        if p_el:
            block = BeautifulSoup(str(p_el), "lxml")
            for junk in block.select('[data-test^="mms-strike-price"]'):
                junk.decompose()                      # fuera el tachado
            txt = block.get_text(" ", strip=True).replace("\u00a0", " ")
            txt = re.sub(r"-\d+\s*%", " ", txt)
            # Fuera la cuota de financiacion ("1 698 Ft/ho", "x 36")
            txt = re.sub(r"\d[\d.\s]*Ft\s*/\s*\w+", " ", txt)
            mm = _PRICE_TXT_RE.search(txt)
            if mm:
                precio = re.sub(r"\s+", " ", mm.group(0)).strip()

        imagen = ""
        i_el = card.select_one('[data-test="product-image"] img') or card.select_one("img")
        if i_el:
            imagen = (i_el.get("src") or i_el.get("data-src")
                      or (i_el.get("srcset") or "").split(" ")[0] or "")
            imagen = imagen.split("?")[0]
        if imagen.startswith("//"):
            imagen = "https:" + imagen

        a_el = (card.select_one('a[data-test^="mms-router-link-product-list-item-link"]')
                or card.select_one("a[href]"))
        url = urljoin(BASE, a_el.get("href")) if a_el and a_el.get("href") else base_url

        if nombre and precio:
            out.append({"nombre": nombre, "precio": precio,
                        "imagen": imagen, "url": url})
    return out


def _parse(html, base_url):
    ld = _itemlist_ld(html)
    items = _from_state(_load_state(html), ld)
    if items:
        return items
    items = [v for v in ld.values() if v.get("nombre") and v.get("precio")]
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
    """Paginas siguientes. `ProductList.maxPage` lo dice el propio estado."""
    max_page = 0
    for key, val in (_load_state(html) or {}).items():
        if key.startswith("ProductList:") and isinstance(val, dict):
            try:
                max_page = max(max_page, int(val.get("maxPage") or 0))
            except (TypeError, ValueError):
                pass
    if max_page <= 1:
        return []
    last = min(max_page, MAX_PAGES)
    return [_page_url(cat_url, n) for n in range(2, last + 1)]


# ------------------- Chrome real con pantalla (solo si httpx se cae) ---------
# Hoy httpx con cabeceras completas devuelve 200. Este camino queda de respaldo
# por si endurecen el muro (en saturn.de el discriminante fue tener pantalla:
# --headless=new daba 403 y Chrome con Xvfb daba 200). Sin Chrome real -> [].

_CHALLENGE_MARKS = ("just a moment", "egy pillanat", "un momento",
                    "attention required", "access denied",
                    "checking your browser", "verifying you are human",
                    "pardon our interruption", "cf-browser-verification")

_XVFB_DISPLAY = ":96"
_XVFB_PROC = None


def _ensure_display():
    global _XVFB_PROC
    if sys.platform.startswith("win") or sys.platform == "darwin":
        return True
    disp = os.environ.get("DISPLAY")
    if disp and os.path.exists("/tmp/.X11-unix/X" + disp.lstrip(":").split(".")[0]):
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

_LAUNCH_ARGS = [
    "--no-sandbox", "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
    "--no-first-run", "--no-default-browser-check",
    "--window-size=1366,900", "--lang=" + LOCALE,
]


def _is_challenge(html):
    head = (html or "")[:8000].lower()
    return any(mark in head for mark in _CHALLENGE_MARKS)


async def _scrape_browser(url):
    """Chrome real con pantalla. Siempre cierra navegador y Xvfb."""
    if not _ensure_display():
        return []
    try:
        from playwright.async_api import async_playwright
    except Exception:
        _stop_display()
        return []
    pw = await async_playwright().start()
    browser = None
    try:
        try:
            browser = await pw.chromium.launch(channel="chrome", headless=False,
                                               args=_LAUNCH_ARGS)
        except Exception:
            for exe in _CHROME_CANDIDATES:
                if not os.path.exists(exe):
                    continue
                try:
                    browser = await pw.chromium.launch(executable_path=exe,
                                                       headless=False,
                                                       args=_LAUNCH_ARGS)
                    break
                except Exception:
                    continue
        if browser is None:
            return []
        ctx = await browser.new_context(locale=LOCALE, timezone_id=TIMEZONE,
                                        viewport={"width": 1366, "height": 900},
                                        extra_http_headers={
                                            "Accept-Language": ACCEPT_LANGUAGE})
        page = await ctx.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception:
            pass
        try:
            btn = page.get_by_role("button", name=re.compile("elfogad", re.I))
            if await btn.count() > 0:
                await btn.first.click()
                await page.wait_for_timeout(1500)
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

    Sin dato fresco -> lista vacia, jamas un precio cacheado.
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
    """Paginacion `?page=N` (12 productos por pagina)."""
    try:
        html = await page.content()
    except Exception:
        return []
    return _page_urls(html, cat_url or (page.url if page else BASE))


def _fetch(url):
    import httpx
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as client:
        r = client.get(url)
        if r.status_code != 200:
            return ""
        return r.text


def scrape(url):
    """Prueba / standalone: httpx con cabeceras completas (200), varias paginas."""
    url = url or BASE
    tiene_pagina = "page=" in (urlparse(url).query or "")
    paginas = [url] if tiene_pagina else [_page_url(url, n)
                                          for n in range(1, SCRAPE_PAGES + 1)]
    todos, vistos, html_primera = [], set(), ""
    for i, u in enumerate(paginas):
        if i:
            time.sleep(1.1)                  # ~1 peticion/segundo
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
    targets = sys.argv[1:] or [
        BASE + "/hu/category/airfryer-fritozok-es-olajsutok-504682.html"]
    todos = []
    for t in targets:
        todos.extend(scrape(t))
    print(json.dumps(todos, ensure_ascii=False))
