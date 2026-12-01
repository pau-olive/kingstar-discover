# requirements: playwright, beautifulsoup4, lxml
# tier: 4
# domain: buecher.de
# sel_container: suche-produktliste li.tm-produktliste__eintrag
#
# Notas de la auditoria (2026-10-01):
#  * Cloudflare (cf-mitigated: challenge) devuelve 403 a httpx incluso con cabeceras
#    completas de Chrome -> hace falta navegador real. De ahi tier 4.
#  * El listado real vive en <suche-produktliste>; los <suche-produktslider> /
#    <slider-artikel> de la misma pagina son carruseles de bestsellers y cross-sell
#    que NO pertenecen a la categoria: hay que excluirlos.
#  * p.tm-preis-wrapper__preis CONTIENE anidado el precio tachado
#    (span.tm-preis-wrapper__alter-preis > s.tm-preis-wrapper__streichpreis + sup "*"),
#    asi que get_text() pegaba los dos numeros ("8,09 €32,00 €*"). Se emite solo el
#    precio de venta (span.tm-preis-wrapper__verkaufspreis / texto directo).
#  * Paginacion: ?seite=N se ignora (devuelve la pagina 1). La real es el XHR del boton
#    "Weitere laden": ?ajax=true&allayout=FLAT&pagesize=N&p=N, que responde un fragmento
#    HTML con los <li> sueltos (sin el wrapper <suche-produktliste>).
#  * ISBN-13: NO aparece en el listado ni en el slug de la URL (los enlaces son
#    /shop/home/artikeldetails/A<numero interno de Thalia>). El ISBN/gtin13 solo esta en
#    la ficha. No se emite el numero de articulo como ean/asin: seria un id inventado.
#    Se deja un extractor defensivo que emite "ean" solo si aparece un EAN-13 real
#    (97x + digito de control valido) en el propio item.
import asyncio
import json
import math
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

from bs4 import BeautifulSoup

BASE = "https://www.buecher.de"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

SEL_LIST = "suche-produktliste li.tm-produktliste__eintrag"   # listado de categoria
SEL_ITEM = "li.tm-produktliste__eintrag"                      # fragmento ajax
SEL_SLIDER_PARENTS = ("suche-produktslider", "slider-artikel")

PAGE_SIZE = 48      # el endpoint ajax acepta pagesize
MAX_PAGES = 15      # tope de paginas que ofrecemos al DISCOVER


# ---------------------------------------------------------------- utilidades
def _txt(el):
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""


def _ean13_ok(code):
    if not re.fullmatch(r"\d{13}", code or ""):
        return False
    s = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(code[:12]))
    return (10 - s % 10) % 10 == int(code[12])


def _find_ean(item):
    """Solo EAN-13 de verdad (ISBN-13 = 978/979...). Nunca el id interno A10xxxxxxx."""
    for attr in ("data-gtin13", "data-gtin", "data-isbn", "data-ean"):
        for el in item.select(f"[{attr}]"):
            cand = re.sub(r"[^0-9]", "", el.get(attr) or "")
            if cand.startswith(("978", "979")) and _ean13_ok(cand):
                return cand
    for cand in re.findall(r"\b(97[89]\d{10})\b", str(item)):
        if _ean13_ok(cand):
            return cand
    return ""


def _price(item):
    """Precio de VENTA. Nunca el tachado (Streichpreis), que va anidado dentro."""
    el = item.select_one("span.tm-preis-wrapper__verkaufspreis")
    if el:
        val = _txt(el)
        if val:
            return val.rstrip("*").strip()

    wrap = item.select_one("p.tm-preis-wrapper__preis") or item.select_one(
        "div.tm-preis-wrapper p")
    if wrap:
        clone = BeautifulSoup(str(wrap), "lxml")
        for junk in clone.select(
                ".tm-preis-wrapper__alter-preis, .tm-preis-wrapper__streichpreis, s, del, sup"):
            junk.decompose()
        val = _txt(clone).rstrip("*").strip()
        if val:
            return val

    # ultimo recurso: atributo de tracking (siempre el precio de venta, con punto)
    for sel, attr in (("dl-product[product-price]", "product-price"),
                      ("dl-product[price]", "price"),
                      ("a[product-price]", "product-price")):
        el = item.select_one(sel)
        if el and (el.get(attr) or "").strip():
            return el[attr].strip().replace(".", ",") + " €"
    return ""


def _image(item):
    for el in item.select("img"):
        for attr in ("src", "data-src", "data-original", "data-lazy-src"):
            val = (el.get(attr) or "").strip()
            if val and "placeholder" not in val.lower() and not val.startswith("data:"):
                return "https:" + val if val.startswith("//") else val
        srcset = (el.get("srcset") or el.get("data-srcset") or "").strip()
        if srcset:
            val = srcset.split(",")[0].strip().split(" ")[0]
            if val:
                return "https:" + val if val.startswith("//") else val
    el = item.select_one("picture source[srcset]")
    if el:
        val = el["srcset"].split(",")[0].strip().split(" ")[0]
        return "https:" + val if val.startswith("//") else val
    return ""


def _name(item):
    cand = _txt(item.select_one("strong.tm-artikeldetails__titel"))
    dl = item.select_one("dl-product[name]")
    full = re.sub(r"\s+", " ", (dl.get("name") if dl else "") or "").strip()
    # el <strong> puede venir recortado con elipsis; el atributo trae el titulo entero
    if full and len(full) >= len(cand.rstrip(" .…")):
        return full
    return cand or full


def _items(soup):
    """Acota el scope al listado real; descarta carruseles de cross-sell/bestsellers."""
    items = soup.select(SEL_LIST)
    if items:
        return items
    out = []
    for item in soup.select(SEL_ITEM):      # fragmento ajax: no hay wrapper
        classes = item.get("class") or []
        if "slider-artikel-kachel" in classes:
            continue
        if item.find_parent(SEL_SLIDER_PARENTS):
            continue
        out.append(item)
    return out


# ---------------------------------------------------------------- parseo puro
def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    productos = []
    for item in _items(soup):
        nombre = _name(item)
        precio = _price(item)
        imagen = _image(item)
        a_el = item.select_one("a.element-link-toplevel[href], a[href]")
        href = a_el.get("href") if a_el else ""
        url = urljoin(base_url or BASE, href) if href else (base_url or BASE)
        if not nombre and not precio:
            continue
        prod = {"nombre": nombre, "precio": precio, "imagen": imagen, "url": url}
        ean = _find_ean(item)
        if ean:
            prod["ean"] = ean
        productos.append(prod)
    return productos


def _ajax_url(cat_url, page, page_size=PAGE_SIZE):
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query)
         if k not in ("ajax", "p", "pagesize", "allayout", "seite")]
    q += [("ajax", "true"), ("allayout", "FLAT"),
          ("pagesize", str(page_size)), ("p", str(page))]
    return urlunsplit((parts.scheme or "https", parts.netloc or "www.buecher.de",
                       parts.path, urlencode(q), ""))


def _listing_urls(html, cat_url):
    """Listado real -> URLs de las paginas siguientes. Indice de familia -> hojas."""
    soup = BeautifulSoup(html, "lxml")
    en_pagina = soup.select(SEL_LIST)
    if en_pagina:
        el = soup.select_one("anzahl-suchtreffer[data-anzahlsuchtreffer]")
        raw = (el.get("data-anzahlsuchtreffer") if el else "") or _txt(
            soup.select_one("span.anzahl-treffer"))
        digits = re.sub(r"[^0-9]", "", raw or "")
        total = int(digits) if digits else 0
        if total:
            paginas = min(MAX_PAGES, max(1, math.ceil(total / PAGE_SIZE)))
        else:
            # algunas plantillas (SALE) no publican el contador: tanteamos unas pocas
            # paginas; pasado el final el fragmento ajax llega vacio y no cuesta nada
            paginas = 4 if len(en_pagina) >= 20 else 1
        return [_ajax_url(cat_url, p) for p in range(2, paginas + 1)]

    vistas, out = {urlsplit(cat_url).path.rstrip("/")}, []
    for a_el in soup.select('a[href*="/kategorie/"]'):
        url = urljoin(BASE, a_el["href"].split("?")[0])
        path = urlsplit(url).path.rstrip("/")
        if not re.fullmatch(r"/kategorie/[a-z0-9\-]+-\d+", path) or path in vistas:
            continue
        vistas.add(path)
        out.append(url)
        if len(out) >= 40:
            break
    return out


# ---------------------------------------------------------- contrato del worker
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _listing_urls(html, cat_url or page.url)


# -------------------------------------------------------- scrape (test/standalone)
async def _fetch(url):
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage",
                  "--disable-blink-features=AutomationControlled"],
        )
        try:
            ctx = await browser.new_context(
                user_agent=UA,
                viewport={"width": 1366, "height": 900},
                locale="de-DE",
                timezone_id="Europe/Berlin",
                extra_http_headers={"Accept-Language": "de-DE,de;q=0.9"},
            )
            await ctx.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")
            page = await ctx.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            try:
                await page.wait_for_selector(SEL_ITEM, timeout=20000)
            except Exception:
                await page.wait_for_timeout(4000)
            # el banner de consentimiento tapa el contenido y los clics
            await page.evaluate(
                "()=>{const e=document.getElementById('usercentrics-root'); if(e) e.remove();}")
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight/2)")
            await page.wait_for_timeout(1500)
            return await page.content(), page.url
        finally:
            await browser.close()


async def scrape_async(url):
    html, final_url = await _fetch(url)
    return _parse(html, final_url)


def scrape(url):
    return asyncio.run(scrape_async(url))


async def discover_async(cat_url):
    html, final_url = await _fetch(cat_url)
    return _listing_urls(html, final_url)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(json.dumps([]))
        sys.exit()
    if sys.argv[1] == "--discover":
        print(json.dumps(asyncio.run(discover_async(sys.argv[2])), ensure_ascii=False))
    else:
        print(json.dumps(scrape(sys.argv[1]), ensure_ascii=False))
