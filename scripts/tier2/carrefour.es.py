# requirements: playwright, beautifulsoup4, lxml
# tier: 2
# domain: carrefour.es
"""Scraper de listados de carrefour.es.

Carrefour sirve DOS plantillas de tarjeta en el mismo dominio:

  * alimentación (/supermercado/...):  .product-card
        precio normal    -> span.product-card__price
        precio rebajado  -> span.product-card__price--strikethrough (ANTES)
                            span.product-card__price--current       (DESPUÉS)
        precio por unidad de medida -> span.product-card__price-per-unit
                                       ("2,20 €/l", "1,15 €/100ml", "5,94 €/6 uds.")
  * no-alimentación (/moviles-y-foto/..., /electrodomesticos/...): .product-card__content
        precio normal    -> span.prices__price
        precio rebajado  -> span.prices__price--strikethrough (ANTES)
                            span.prices__price--current       (DESPUÉS)

En las dos plantillas el precio TACHADO va primero en el DOM, así que cualquier
selector genérico tipo [class*=price] devuelve el precio viejo (más alto) y/o
el precio por unidad de medida. Aquí se piden los tokens exactos y se descarta
todo texto con "/" (unidad de medida).

Promociones (3x2, 2ª unidad al 70%, …) NO cambian el precio de la tarjeta: el
precio emitido es el de venta por unidad, y la promo vive en .badge-promotions.

El listado real es .product-card-list; se excluyen del scope .product-offers /
.product-grid (bloques de ofertas y cross-sell), los VueCarousel y el bloque
patrocinado .item-butterfly/.butterfly que Carrefour incrusta DENTRO del listado
con el catálogo de una marca (en /supermercado/bebidas eran 10 de las 17
tarjetas, duplicando productos del propio listado).
EAN: solo el real del formulario de añadir al carrito (?ean=<13 dígitos>).
No se emite `asin`: el id de la URL (R-520661336) es interno de Carrefour.
"""
import asyncio
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

from bs4 import BeautifulSoup

BASE = "https://www.carrefour.es"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")

SEL_LIST = ".product-card-list"
SEL_CARD = ".product-card"
# bloque de marca patrocinado incrustado dentro del listado (no son resultados
# de la categoría: son el catálogo de un fabricante y duplican productos)
SEL_EXCLUIR = ("item-butterfly", "butterfly", "product-carousel", "VueCarousel",
               "product-offers", "product-grid")
# orden: primero el precio vigente de cada plantilla, luego el precio único
SEL_PRECIO = [
    "span.product-card__price--current",   # food rebajado
    "span.prices__price--current",         # nonfood rebajado
    "span.product-card__price",            # food sin rebaja
    "span.prices__price",                  # nonfood sin rebaja
]
SEL_NOMBRE = ["a.product-card__title-link", "h2.product-card__title", ".product-card__title"]
SEL_IMG = ["img.product-card__image", "img.media__image", "img[src]", "img"]
SEL_LINK = ["a.product-card__title-link[href]", "a.product-card__media-link[href]",
            "a.media__link[href]", "a[href*='/p']", "a[href]"]
PER_PAGE = 24

_PRECIO_RE = re.compile(r"\d")


def _abs(u, base_url):
    if not u:
        return ""
    u = u.strip()
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("http"):
        return u
    return urljoin(base_url or BASE, u)


def _texto(card, sels):
    for s in sels:
        el = card.select_one(s)
        if el:
            t = el.get_text(" ", strip=True)
            t = re.sub(r"\s+", " ", t).strip()
            if t:
                return t
    return ""


def _precio(card):
    """Precio de venta. Nunca el tachado ni el precio por unidad de medida."""
    for s in SEL_PRECIO:
        el = card.select_one(s)
        if not el:
            continue
        t = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
        # "2,20 €/l", "1,15 €/100ml", "5,94 €/6 uds." -> unidad de medida, no es el PVP
        if "/" in t or not _PRECIO_RE.search(t):
            continue
        return t
    # respaldo: la tarjeta nonfood lleva el precio vigente en un atributo
    for attr in ("app_price", "data-price"):
        v = (card.get(attr) or "").strip()
        if v and _PRECIO_RE.search(v) and "/" not in v:
            return v
    return ""


def _precio_unidad(card):
    el = card.select_one("span.product-card__price-per-unit")
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)) if el else ""


def _imagen(card, base_url):
    for s in SEL_IMG:
        el = card.select_one(s)
        if not el:
            continue
        for attr in ("src", "data-src", "data-original", "data-lazy", "data-srcset", "srcset"):
            v = el.get(attr)
            if not v:
                continue
            v = v.split(",")[0].strip().split(" ")[0] if attr in ("srcset", "data-srcset") else v.strip()
            if v and "placeholder" not in v.lower() and "data:image" not in v:
                return _abs(v, base_url)
    return ""


def _url(card, base_url):
    for s in SEL_LINK:
        el = card.select_one(s)
        if el and el.get("href"):
            return _abs(el["href"], base_url)
    return base_url or BASE


def _ean(card):
    """Solo EAN real: el que la propia web manda al carrito."""
    for frm in card.select("form[action]"):
        m = re.search(r"[?&]ean=(\d{8,14})(?:&|$)", frm.get("action", ""))
        if m:
            e = m.group(1)
            if len(e) in (8, 12, 13, 14) and set(e) != {"0"}:
                return e
    return ""


def _parse(html, base_url=BASE):
    soup = BeautifulSoup(html, "lxml")
    def _limpio(card, root):
        for anc in card.parents:
            if anc is root:
                return True
            if set(anc.get("class") or []) & set(SEL_EXCLUIR):
                return False
        return True

    cards = []
    for root in soup.select(SEL_LIST):          # scope: solo el listado de la categoría
        cards.extend(c for c in root.select(SEL_CARD) if _limpio(c, root))
    if not cards:                               # alguna plantilla sin product-card-list
        cards = [c for c in soup.select(SEL_CARD) if _limpio(c, soup)]

    out, vistos = [], set()
    for card in cards:
        nombre = _texto(card, SEL_NOMBRE)
        img_el = card.select_one("img[alt]")
        alt = (img_el.get("alt") or "").strip() if img_el else ""
        if (not nombre or nombre.rstrip(". ").endswith("…") or nombre.endswith("...")) and len(alt) > len(nombre):
            nombre = alt
        precio = _precio(card)
        if not nombre and not precio:
            continue
        url = _url(card, base_url)
        if url in vistos:
            continue
        vistos.add(url)
        prod = {
            "nombre": nombre,
            "precio": precio,
            "imagen": _imagen(card, base_url),
            "url": url,
        }
        ean = _ean(card)
        if ean:
            prod["ean"] = ean
        pu = _precio_unidad(card)
        if pu:
            prod["precio_unidad"] = pu
        out.append(prod)
    return out


# ── Playwright ─────────────────────────────────────────────────────────────

async def _cookies(page):
    for label in ("Rechazar todo", "Rechazar", "Aceptar todo", "Aceptar",
                  "Solo necesarias", "Rechazar cookies"):
        try:
            btn = page.get_by_role("button", name=label)
            if await btn.count() > 0:
                await btn.first.click(timeout=3000)
                await page.wait_for_timeout(1200)
                return
        except Exception:
            continue


async def _esperados(page):
    """«1 - 24 de 1008 productos» -> 24 tarjetas en esta página."""
    try:
        loc = page.locator(".pagination__results")
        if await loc.count() > 0:
            t = (await loc.first.inner_text(timeout=3000)).replace(".", "")
            m = re.search(r"(\d+)\s*-\s*(\d+)\s+de\s+(\d+)", t)
            if m:
                return int(m.group(2)) - int(m.group(1)) + 1
    except Exception:
        pass
    return 0


async def _cargar_todo(page):
    """Carrefour renderiza las tarjetas por lotes (.product-card-list__lazy-card
    vacío hasta que entra en viewport). Hay que barrer la página entera."""
    try:
        await page.wait_for_selector(SEL_CARD, timeout=25000)
    except Exception:
        pass
    objetivo = await _esperados(page)
    previo = -1
    for _ in range(4):
        y, paso = 0, 500
        for _ in range(80):
            alto = await page.evaluate("document.body.scrollHeight")
            if y > alto + 1500:
                break
            await page.evaluate(f"window.scrollTo(0,{y})")
            await page.wait_for_timeout(320)
            y += paso
        await page.evaluate("window.scrollTo(0,0)")
        await page.wait_for_timeout(600)
        n = await page.locator(
            f"{SEL_LIST} .product-card-list__item:not(.item-butterfly) {SEL_CARD}").count()
        if objetivo and n >= objetivo:
            break
        if n == previo:
            break
        previo = n


async def extract_products(page):          # ← lo llama el worker de KSD
    await _cargar_todo(page)
    return _parse(await page.content(), page.url)


async def discover_listing_urls(page, cat_url):
    """Paginación real por ?offset=N (verificado: offset=24 devuelve la página 2
    sin solape con la 1)."""
    urls = [cat_url]
    total = 0
    try:
        loc = page.locator(".pagination__results")
        if await loc.count() > 0:
            t = (await loc.first.inner_text(timeout=3000)).replace(".", "")
            m = re.search(r"de\s+(\d+)", t)
            if m:
                total = int(m.group(1))
    except Exception:
        pass
    if not total:
        return urls
    paginas = min((total + PER_PAGE - 1) // PER_PAGE, 20)
    partes = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(partes.query) if k != "offset"]
    for i in range(1, paginas):
        nq = urlencode(q + [("offset", i * PER_PAGE)])
        urls.append(urlunsplit((partes.scheme, partes.netloc, partes.path, nq, "")))
    return urls


async def _scrape(url):
    from playwright.async_api import async_playwright
    args = ["--no-sandbox", "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled"]
    async with async_playwright() as pw:
        browser = None
        for kw in ({"channel": "chrome"}, {}):
            try:
                browser = await pw.chromium.launch(headless=True, args=args, **kw)
                break
            except Exception:
                browser = None
        if browser is None:
            return []
        ctx = await browser.new_context(locale="es-ES", user_agent=UA,
                                        viewport={"width": 1440, "height": 900})
        page = await ctx.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(3500)
            await _cookies(page)
            await _cargar_todo(page)
            return _parse(await page.content(), page.url)
        finally:
            await browser.close()


def scrape(url):                           # ← para probar y para standalone
    return asyncio.run(_scrape(url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/supermercado/bebidas/cat20003/c"
    print(json.dumps(scrape(u), ensure_ascii=False))
