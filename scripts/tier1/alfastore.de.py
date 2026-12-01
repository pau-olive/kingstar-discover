# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: alfastore.de
# sel_container: div.p-w
#
# JTL-Shop 5 (HTML estatico completo, httpx basta; Cloudflare no reta a 1 req/s).
# Notas de auditoria:
#  - El precio DE VENTA esta en <strong class="price">; el TACHADO esta en
#    <span class="old_price"> (p.ej. 7,79 € de venta vs 19,99 € tachado). Nunca
#    se lee div.price-row completo porque mezcla ambos + la etiqueta "jetzt nur".
#  - Variantes por tamano/tono: <span class="first-range-price">4,90 € -</span>
#    <span class="second-range-price">10,71 €</span>  -> se toma el MINIMO (4,90 €).
#  - "ab X €" (desde): el visible de strong.price es el minimo real; el
#    <meta itemprop="price"> trae el de la variante por defecto y NO coincide
#    (ab 9,34 € visible vs meta 9.63), por eso meta solo se usa de ultimo recurso.
#  - Imagen: lazyload. img[srcset] es un SVG base64 placeholder; lo bueno esta en
#    src / data-srcset (se coge la variante mas grande, md 600w).
#  - No se emite asin/ean: el sku del JSON-LD es interno de la tienda (AR19446),
#    no es GTIN.
#  - Paginacion real: sufijo de slug _s2, _s3... (no ?page=N). Sin solape.
import asyncio
import json
import re
import sys
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.alfastore.de"
SEL_CONTAINER = "div.p-w"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9",
}
# sliders que NO son de la categoria (cross-sell / vistos recientemente)
SLIDER_BLACKLIST = re.compile(
    r"(cross|xsell|x-sell|zuletzt|angesehen|viewed|similar|aehnlich|ähnlich|zubehoer|zubehör|accessor)",
    re.I)
URL_RE = re.compile(r"(https?:)?//|/[^/]")
PRICE_RE = re.compile(r"\d{1,3}(?:[.\u00a0 ]\d{3})*,\d{2}\s*€")


def _text(el):
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""


def _price(item):
    """Precio de VENTA. Jamas span.old_price (tachado)."""
    el = item.select_one("strong.price")
    if el is not None:
        el = BeautifulSoup(str(el), "lxml")  # copia: no mutamos el arbol original
        for junk in el.select("span.footnote-reference, sup, .old_price"):
            junk.decompose()
        low = el.select_one("span.first-range-price")   # rango por variante -> minimo
        txt = _text(low) or _text(el)
        m = PRICE_RE.search(txt)
        if m:
            return m.group(0).replace("\u00a0", " ").strip()
        txt = txt.strip(" -*")
        if txt:
            return txt
    meta = item.select_one("meta[itemprop='price'][content]")   # ultimo recurso
    if meta:
        try:
            return f"{float(meta['content']):.2f}".replace(".", ",") + " €"
        except (TypeError, ValueError):
            pass
    return ""


def _image(item):
    img = item.select_one("div.img-ct img") or item.select_one("img")
    if not img:
        return ""
    cands = []
    for attr in ("data-srcset", "srcset"):
        for part in (img.get(attr) or "").split(","):
            u = part.strip().split(" ")[0].strip()
            if URL_RE.match(u):          # descarta el placeholder data:image/svg+xml
                cands.append(u)          # orden xs, sm, md -> el ultimo es el mayor
    best = cands[-1] if cands else ""
    if not best:
        for attr in ("src", "data-src", "data-original", "data-full-size-image-url"):
            v = (img.get(attr) or "").strip()
            if URL_RE.match(v):
                best = v
                break
    if best.startswith("//"):
        best = "https:" + best
    return urljoin(BASE, best) if best else ""


def _scope(soup):
    """Acota al listado real; en paginas resumen de categoria cae a los sliders
    de la propia categoria, descartando cross-sell / vistos recientemente."""
    listing = soup.select_one("#p-l") or soup.select_one("#result-wrapper")
    if listing and listing.select(SEL_CONTAINER):
        return listing.select(SEL_CONTAINER)
    root = soup.select_one("#content") or soup
    out = []
    for item in root.select(SEL_CONTAINER):
        sec = item.find_parent(["section", "div"], id=True)
        bad = False
        while sec is not None:
            if SLIDER_BLACKLIST.search(sec.get("id") or ""):
                bad = True
                break
            sec = sec.find_parent(["section", "div"], id=True)
        if not bad:
            out.append(item)
    return out


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out, seen = [], set()
    for item in _scope(soup):
        a_el = item.select_one("a.title[href]") or item.select_one("a[href]")
        n_el = item.select_one("a.title")
        nombre = _text(n_el)
        if not nombre and a_el is not None:
            nombre = (a_el.get("title") or "").strip()
        if not nombre:
            img = item.select_one("img[alt]")
            nombre = (img.get("alt") or "").strip() if img else ""
        precio = _price(item)
        imagen = _image(item)
        url = urljoin(base_url or BASE, a_el["href"]) if a_el else (base_url or BASE)
        if not (nombre and precio):
            continue
        if url in seen:
            continue
        seen.add(url)
        out.append({"nombre": nombre, "precio": precio, "imagen": imagen, "url": url})
    return out


def _page_urls(html, cat_url, limit=8):
    """URLs de las paginas siguientes: slug_s2, slug_s3..."""
    soup = BeautifulSoup(html, "lxml")
    path = urlparse(cat_url).path
    stem = re.sub(r"_s\d+/?$", "", path).rstrip("/")
    out, seen = [], set()
    for a in soup.select("a[href]"):
        href = a.get("href") or ""
        full = urljoin(cat_url, href)
        p = urlparse(full)
        if p.netloc and "alfastore.de" not in p.netloc:
            continue
        m = re.match(re.escape(stem) + r"_s(\d+)/?$", p.path)
        if m and int(m.group(1)) > 1 and full not in seen:
            seen.add(full)
            out.append((int(m.group(1)), full))
    out.sort()
    return [u for _, u in out[:limit]]


# ---------- puntos de entrada del contrato KSD ----------
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return [cat_url] + _page_urls(html, cat_url)


def _fetch(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=25,
                      http2=False) as c:
        r = c.get(url)
        r.raise_for_status()
        return r.text


def _scrape_browser(url):
    """Respaldo si Cloudflare cierra el paso a httpx."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, args=[
            "--no-sandbox", "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled", "--headless=new"])
        ctx = browser.new_context(user_agent=HEADERS["User-Agent"], locale="de-DE",
                                  timezone_id="Europe/Berlin",
                                  viewport={"width": 1366, "height": 900},
                                  extra_http_headers={"Accept-Language": HEADERS["Accept-Language"]})
        pg = ctx.new_page()
        pg.goto(url, wait_until="domcontentloaded", timeout=45000)
        try:
            pg.wait_for_selector(SEL_CONTAINER, timeout=15000)
        except Exception:
            pass
        pg.evaluate("window.scrollTo(0, document.body.scrollHeight/2)")
        pg.wait_for_timeout(1200)
        html = pg.content()
        browser.close()
    return _parse(html, url)


def scrape(url):
    try:
        prods = _parse(_fetch(url), url)
    except Exception:
        prods = []
    if not prods:
        try:
            prods = _scrape_browser(url)
        except Exception:
            pass
    return prods


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(u), ensure_ascii=False))
