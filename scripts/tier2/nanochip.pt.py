# requirements: playwright, beautifulsoup4, lxml
# tier: 2
# domain: nanochip.pt
#
# nanochip.pt - WordPress + WooCommerce (tema Electro) con el listado de
# categoria pintado en cliente por Algolia InstantSearch
# (plugin propio "nanochip-algolia-search", indice "Produtos").
# El HTML que sirve el servidor trae el <ul id="algolia-results-container">
# VACIO ("Nenhum produto"), por eso hace falta navegador: tier 2.
#
# Estructura real de cada tarjeta (identica en las dos rutas que la generan,
# la plantilla JS de Algolia y el loop PHP de Electro):
#   li.product / div.product
#     a.woocommerce-loop-product__link[href][title]   <- nombre completo
#     h2.woocommerce-loop-product__title              <- nombre completo
#     img[src|data-src]                               <- foto
#     span.price > span.electro-price
#         <ins><span class="woocommerce-Price-amount">PRECIO DE VENTA</span></ins>
#         <del><span class="woocommerce-Price-amount">PVPR TACHADO</span></del>
#         <span class="onsale-discount">-15%</span>
#   => el precio bueno es el de <ins> (verificado contra la ficha:
#      ins 84,90 EUR == JSON-LD "price": "84.90", del 99,90 EUR es el PVPR).
#      Leer el texto de span.price entero devuelve "84,90 EUR 99,90 EUR -15%".
#
# NO se emite "ean"/"asin": la web no publica ningun GTIN (ni campo gtin en el
# JSON-LD); .product-sku / data-product_sku es referencia de fabricante
# (AOC24G42E, GIGABYTEGV4090AORM...) y los slugs no llevan EAN.
import asyncio, json, re, sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

from bs4 import BeautifulSoup

BASE = "https://nanochip.pt"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# contenedores del listado de verdad; los carruseles de cross-sell del tema
# (div.products.owl-carousel: "Produtos relacionados", "Vistos recentemente")
# se descartan si hay listado real en la pagina
_LIST_SEL = ("ul#algolia-results-container, ul.products, div#algolia-results-container, "
             "div.products, div.shop-products")
_CARD_SEL = "li.product, div.product.type-product, div.product-item, li.product-item"
_PRICE_RX = re.compile(r"\d[\d\s.,]*")


def _txt(el):
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""


def _is_carousel(node):
    for n in [node] + list(node.parents):
        cls = " ".join(n.get("class") or []) if getattr(n, "get", None) else ""
        if "owl-carousel" in cls or "products-carousel" in cls or "swiper" in cls:
            return True
        ident = (n.get("id") or "") if getattr(n, "get", None) else ""
        if ident in ("algolia-results-container",):
            return False
    return False


def _cards(soup):
    """Tarjetas del listado, acotadas al contenedor de resultados."""
    grids, seen = [], set()
    for box in soup.select(_LIST_SEL):
        if id(box) in seen:
            continue
        seen.add(id(box))
        cards = [c for c in box.select(_CARD_SEL) if c.find_parent(attrs={"class": "product"}) is None
                 or c.find_parent(attrs={"class": "product"}) is box]
        if cards:
            grids.append((box, cards))
    real = [(b, c) for b, c in grids if not _is_carousel(b)]
    use = real or grids          # si solo hay carruseles (home), no devolver vacio
    out, vistos = [], set()
    for _, cards in use:
        for c in cards:
            if id(c) not in vistos:
                vistos.add(id(c))
                out.append(c)
    return out


def _nombre(card):
    # el <a> lleva title="..." con el nombre completo del indice;
    # el h2 esta recortado por CSS pero su texto tambien viene completo
    a = card.select_one("a.woocommerce-loop-product__link[title], a.woocommerce-LoopProduct-link[title]")
    if a and (a.get("title") or "").strip():
        return re.sub(r"\s+", " ", a["title"]).strip()
    h = card.select_one("h2.woocommerce-loop-product__title, .woocommerce-loop-product__title, h2, h3")
    n = _txt(h)
    if n.endswith("…") or n.endswith("..."):
        img = card.select_one("img[alt]")
        alt = re.sub(r"\s+", " ", img.get("alt") or "").strip() if img else ""
        if len(alt) > len(n):
            return alt
    return n


def _precio(card):
    box = card.select_one("span.price, p.price, .price-add-to-cart .price, .price")
    if box is None:
        return ""
    # 1) el precio de venta vive en <ins> cuando hay descuento
    for sel in ("ins .woocommerce-Price-amount", "ins bdi", "ins"):
        el = box.select_one(sel)
        t = _txt(el)
        if t and any(ch.isdigit() for ch in t):
            return t
    # 2) sin descuento: primer importe marcado (nunca el texto entero del
    #    contenedor, que pegaria PVPR y porcentaje)
    el = box.select_one(".woocommerce-Price-amount")
    t = _txt(el)
    if t and any(ch.isdigit() for ch in t):
        return t
    # 3) ultimo recurso: recortar el primer importe del texto
    bruto = _txt(box)
    for trozo in bruto.replace("€", "€|").split("|"):
        m = _PRICE_RX.search(trozo)
        if m:
            return (m.group(0).strip() + (" €" if "€" in trozo else "")).strip()
    return ""


def _imagen(card, base_url):
    img = card.select_one("img")
    if img is None:
        return ""
    for attr in ("data-src", "data-lazy-src", "data-original", "data-full-size-image-url", "src"):
        v = (img.get(attr) or "").strip()
        if v and not v.startswith("data:") and "placeholder" not in v.lower():
            return urljoin(base_url or BASE, v)
    ss = (img.get("data-srcset") or img.get("srcset") or "").strip()
    if ss:
        cand = ss.split(",")[0].strip().split(" ")[0]
        if cand and not cand.startswith("data:"):
            return urljoin(base_url or BASE, cand)
    return ""


def _gtin13(valor):
    d = re.sub(r"\D", "", valor or "")
    if len(d) != 13:
        return ""
    s = sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(d[:12]))
    return d if (10 - s % 10) % 10 == int(d[12]) else ""


def _ean(card):
    """Solo EAN de verdad. La web no publica GTIN, asi que esto casi siempre
    devuelve "" -> el campo no se emite (nada de ids internos ni numeros del slug)."""
    for sel, attr in (("[itemprop=gtin13]", "content"), ("[data-gtin]", "data-gtin"),
                      ("[data-ean]", "data-ean")):
        el = card.select_one(sel)
        if el is not None:
            g = _gtin13(el.get(attr) or el.get_text(strip=True))
            if g:
                return g
    for sel in (".product-sku", "[data-product_sku]"):
        el = card.select_one(sel)
        if el is not None:
            g = _gtin13(el.get("data-product_sku") or el.get_text(strip=True))
            if g:
                return g
    return ""


def _parse(html, base_url=BASE):
    soup = BeautifulSoup(html, "lxml")
    productos, vistas = [], set()
    for card in _cards(soup):
        nombre = _nombre(card)
        precio = _precio(card)
        a = card.select_one("a.woocommerce-loop-product__link[href], a.woocommerce-LoopProduct-link[href], "
                            "a[href*='/produto/']")
        url = urljoin(base_url or BASE, a["href"]) if a and a.get("href") else (base_url or BASE)
        url = url.split("?add-to-cart=")[0]
        if not nombre or not precio:
            continue
        if url in vistas:
            continue
        vistas.add(url)
        prod = {"nombre": nombre, "precio": precio, "imagen": _imagen(card, base_url), "url": url}
        ean = _ean(card)
        if ean:
            prod["ean"] = ean
        productos.append(prod)
    return productos


def _pag_urls(html, cat_url, limite=8):
    """Paginas siguientes. El grid lo pagina Algolia InstantSearch por
    querystring (?page=N) y escribe los enlaces en .shop-pagination; las rutas
    /page/N/ de WordPress responden 200 pero el widget vuelve a pintar la
    pagina 1, asi que no se usan."""
    soup = BeautifulSoup(html, "lxml")
    urls, vistas = [], set()
    for a in soup.select(".shop-pagination a[href], .ais-Pagination-link[href]"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith("#"):
            continue
        u = urljoin(cat_url, href)
        p = urlsplit(u)
        q = dict(parse_qsl(p.query))
        if q.get("page") in (None, "", "1"):
            continue
        u = urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), ""))
        if u not in vistas and u != cat_url:
            vistas.add(u)
            urls.append(u)
    return urls[:limite]


async def _esperar_grid(page):
    for _ in range(40):                      # hasta ~20 s
        n = await page.evaluate(
            "() => document.querySelectorAll("
            "'#algolia-results-container li.product, #algolia-results-container div.product,"
            " ul.products li.product, div.products div.product.type-product').length")
        if n:
            return n
        if await page.query_selector(".algolia-no-results-message"):
            return 0
        await page.wait_for_timeout(500)
    return 0


async def extract_products(page):
    """Punto de entrada del worker de KSD. page ya esta en la categoria."""
    await _esperar_grid(page)
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    try:
        if page.url.rstrip("/") != cat_url.rstrip("/"):
            await page.goto(cat_url, wait_until="domcontentloaded", timeout=45000)
        await _esperar_grid(page)
        html = await page.content()
    except Exception:
        return [cat_url]
    return [cat_url] + _pag_urls(html, cat_url)


async def _scrape_async(url):
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage",
                  "--disable-blink-features=AutomationControlled"])
        try:
            ctx = await browser.new_context(user_agent=UA, locale="pt-PT",
                                            viewport={"width": 1366, "height": 900})
            page = await ctx.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await _esperar_grid(page)
            html = await page.content()
            return _parse(html, page.url)
        finally:
            await browser.close()


def scrape(url):
    return asyncio.run(_scrape_async(url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/categoria/componentes/coolers-cpu/"
    print(json.dumps(scrape(u), ensure_ascii=False))
