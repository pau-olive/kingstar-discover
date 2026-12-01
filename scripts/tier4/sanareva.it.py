# requirements: beautifulsoup4, lxml, playwright
# tier: 4
# domain: sanareva.it
"""Scraper de listado de sanareva.it (grupo Atida, Magento 2 + tema Tailwind).

Plantilla compartida por atida.fr / sanareva.es / sanareva.it / efarma.com.

Anti-bot: Imperva/Incapsula. httpx da 403 incluso con cabeceras completas de
navegador, por eso es tier4: Chrome REAL con pantalla (headless=False sobre Xvfb).

Estructura del listado (24 productos/pagina):
  scope   .products-grid
  tarjeta form.product-item          (es un <form> de add-to-cart, no un <li>)
  nombre  a.product__name h2         (line-clamp-3 es solo CSS: el texto NO viene
                                      truncado); respaldo: aria-label de a.product__link
  precio  [data-price-type="finalPrice"] -> atributo data-price-amount
  tachado [data-price-type="oldPrice"] dentro de span.old-price -> NO se emite
  imagen  img[data-image] (URL limpia de assets.atida.com); respaldo src/srcset
  url     href de a.product__name
  pagina  ?p=N  (verificado en .pages a[href])

NO se emite `ean` ni `asin`: el listado no trae GTIN y data-id / data-product-id
es el entity_id de Magento, no un codigo de barras.

No hay precio por unidad de medida (prix au litre / prezzo al litro / precio por
100 ml) en la tarjeta de ninguno de los cuatro dominios: verificado buscando
"au litre", "al litro", "por 100", "/100 ml" en el HTML renderizado de categorias
de geles/aceites esenciales. El selector data-price-type="finalPrice" solo puede
coger el precio de venta. (En efarma.com la cadena "/100 ml" aparece solo dentro
del NOMBRE de algun farmaco -- "Tantum Verde Naso Chiuso 100 mg/100 ml Spray
Nasale" -- nunca como precio por unidad.)

Verificacion de precio (producto REBAJADO, ficha abierta con Chrome real):
  listado 6,59 € ficha 6,59 € (tachado 9,42 €, -30%)
    https://www.sanareva.it/propos-nature-olio-essenziale-bio-menta-piperita-10ml.html
"""
import asyncio, json, re, sys
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

from bs4 import BeautifulSoup

BASE = "https://www.sanareva.it"
LOCALE = "it-IT"
TZ = "Europe/Rome"
CHROME_ARGS = [
    "--no-sandbox", "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
    "--no-first-run", "--window-size=1366,900",
]
_MAX_PAGES = 5


def _fmt_price(amount):
    """3.89 -> '3,89 EUR' con coma decimal y simbolo de euro."""
    try:
        v = float(amount)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    return ("%.2f" % v).replace(".", ",") + " €"


def _price_text(el):
    """Respaldo: texto del nodo de precio sin la etiqueta 'Prezzo speciale' etc."""
    for lab in el.select(".price-label"):
        lab.decompose()
    t = el.get_text("", strip=True).replace(" ", " ")
    t = re.sub(r"\s+", " ", t).strip()
    return t if re.search(r"\d", t) else ""


def _img(item):
    img = item.select_one("img[data-image]") or item.select_one("img")
    if img is None:
        return ""
    u = (img.get("data-image") or "").strip()
    if not u:
        u = (img.get("src") or "").strip()
        if u.startswith("data:") or not u:
            ss = (img.get("srcset") or img.get("data-srcset") or "").strip()
            u = ss.split(",")[0].strip().split(" ")[0] if ss else ""
    if u.startswith("//"):
        u = "https:" + u
    return urljoin(BASE, u) if u else ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    scope = soup.select_one(".products-grid") or soup
    out = []
    for item in scope.select("form.product-item"):
        # --- nombre (completo) ---
        nombre = ""
        h = item.select_one("a.product__name h2") or item.select_one("a.product__name h3")
        if h is not None:
            nombre = h.get_text(" ", strip=True)
        if not nombre:
            a_lbl = item.select_one("a.product__link[aria-label], a[aria-label]")
            if a_lbl is not None:
                nombre = (a_lbl.get("aria-label") or "").strip()
        nombre = re.sub(r"\s+", " ", nombre).strip()

        # --- precio de venta: SOLO finalPrice (nunca oldPrice / tachado) ---
        precio = ""
        p_el = item.select_one('[data-price-type="finalPrice"]')
        if p_el is not None:
            precio = _fmt_price(p_el.get("data-price-amount")) or _price_text(p_el)

        if not nombre or not precio:
            continue

        a_url = item.select_one("a.product__name[href]") or item.select_one("a.product__link[href]")
        url = urljoin(BASE, a_url["href"]) if a_url is not None else base_url

        out.append({
            "nombre": nombre,
            "precio": precio,
            "imagen": _img(item),
            "url": url,
        })
    return out


def _page_url(cat_url, n):
    pr = urlparse(cat_url)
    q = [(k, v) for k, v in parse_qsl(pr.query) if k != "p"]
    q.append(("p", str(n)))
    return urlunparse(pr._replace(query=urlencode(q)))


# ---------------------------------------------------------------- worker (KSD)
async def extract_products(page):
    try:
        await page.wait_for_selector(".products-grid form.product-item", timeout=25000)
    except Exception:
        pass
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    urls = [cat_url]
    try:
        html = await page.content()
    except Exception:
        html = ""
    soup = BeautifulSoup(html, "lxml")
    path = urlparse(cat_url).path
    for a in soup.select(".pages a[href]"):
        u = urljoin(cat_url, a["href"])
        if urlparse(u).path != path:
            continue
        if u not in urls:
            urls.append(u)
    if len(urls) == 1:
        urls += [_page_url(cat_url, n) for n in range(2, _MAX_PAGES + 1)]
    return urls[:_MAX_PAGES]


# ------------------------------------------------- standalone / camino de prueba
async def _scrape_async(url):
    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    browser = None
    try:
        browser = await pw.chromium.launch(channel="chrome", headless=False,
                                           args=CHROME_ARGS + ["--lang=" + LOCALE])
        ctx = await browser.new_context(locale=LOCALE, timezone_id=TZ,
                                        viewport={"width": 1366, "height": 900})
        page = await ctx.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        for _ in range(30):
            t = (await page.title() or "").lower()
            if not any(m in t for m in ("just a moment", "un momento", "attention",
                                        "verifica", "checking", "pardon")):
                break
            await page.wait_for_timeout(1000)
        try:
            await page.wait_for_selector(".products-grid form.product-item", timeout=25000)
        except Exception:
            pass
        await page.wait_for_timeout(1500)
        try:
            await page.mouse.wheel(0, 3000)
            await page.wait_for_timeout(1500)
        except Exception:
            pass
        html = await page.content()
        return _parse(html, page.url)
    finally:
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                pass
        await pw.stop()


def scrape(url):
    """Camino de prueba/standalone. Reintenta una vez: con Chrome real en Xvfb
    un arranque puede morir por memoria (TargetClosedError) y no es la web."""
    last = None
    for intento in range(2):
        try:
            return asyncio.run(_scrape_async(url))
        except Exception as exc:
            last = exc
            if intento == 0:
                import time
                time.sleep(5)
    raise last


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(u), ensure_ascii=False))
