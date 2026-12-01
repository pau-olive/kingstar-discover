# requirements: httpx, beautifulsoup4, lxml, playwright
# tier: 2
# domain: mediamarkt.es
#
# mediamarkt.es es una SPA (React/styled-components) cuyo listado de categoria
# llega ya resuelto en el HTML dentro de `window.__PRELOADED_STATE__`
# (cache normalizada de Apollo). De ahi salen nombre completo, precio de venta,
# imagen canonica, URL y EAN, todo indexado por `productId`, asi que no hay que
# depender de las clases hash de emotion/styled-components (`mms-ui-xxxxxx`,
# `sc-xxxxxxxx`), que rotan en cada despliegue.
#
# PRECIO QUE SE EMITE: `CofrPriceFeature.price.amount` (= `promoPrice.amount`),
# que es el precio de venta efectivo en web, el mismo numero grande que pinta la
# tarjeta y la ficha. Se descartan a proposito:
#   * `strikePrice.amount` (tipo RRP/XOP) -> el tachado / PVP recomendado,
#   * `promoPriceApp.amount`             -> "-15% solo APP", condicionado,
#   * `loyaltyPromoPrice`                -> precio con tarjeta/club, condicionado.
# Verificado contra la ficha del producto 1622783 (listado 149,00 EUR, tachado
# 219,99 EUR, app 126,65 EUR; la ficha muestra 149,00 EUR).
#
# Algunas categorias "landing" (p.ej. movilidad-urbana-810) no traen ninguna
# tarjeta en el DOM servido y tampoco la hidratan rapido, pero SI traen los 12
# productos en el estado embebido: por eso el estado es la fuente primaria y el
# DOM solo un ultimo recurso.
import asyncio
import json
import re
import sys
from urllib.parse import urljoin, urlparse, urlunparse, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.mediamarkt.es"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9",
}

_STATE_MARK = "window.__PRELOADED_STATE__"
_PAGED_RE = re.compile(r"paged(\d+)")
_MAX_DISCOVER_PAGES = 8          # paginas 2..8 -> ~96 productos por categoria


# ---------------------------------------------------------------- utilidades

def _fmt_price(amount):
    """149 -> '149,00 €'; 49.9 -> '49,90 €'. None/no numerico -> ''."""
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return f"{value:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".") + " €"


def _valid_gtin(raw):
    """Solo EAN/UPC/GTIN de verdad: 8/12/13/14 digitos con digito de control ok."""
    s = re.sub(r"\D", "", str(raw or ""))
    if len(s) not in (8, 12, 13, 14):
        return ""
    digits = [int(c) for c in s]
    body = digits[:-1][::-1]
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(body))
    return s if (-total) % 10 == digits[-1] else ""


def _load_state(html):
    """Devuelve el apolloState de window.__PRELOADED_STATE__ (o {})."""
    i = html.find(_STATE_MARK)
    if i < 0:
        return {}
    j = html.find("=", i)
    if j < 0:
        return {}
    blob = html[j + 1:].lstrip()
    try:
        # es un literal JS: puede traer `undefined` como valor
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
    """JSON-LD ItemList del listado -> {product_id: {...}} (respaldo)."""
    out = {}
    for m in re.finditer(
            r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>', html, re.S):
        try:
            data = json.loads(m.group(1))
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("@type") != "ItemList":
            continue
        for el in data.get("itemListElement") or []:
            item = (el or {}).get("item") or {}
            url = item.get("url") or ""
            pid = ""
            mm = re.search(r"-(\d{5,})\.html", url)
            if mm:
                pid = mm.group(1)
            rec = {
                "nombre": (item.get("name") or "").strip(),
                "precio": _fmt_price(((item.get("offers") or {}).get("price"))),
                "imagen": item.get("image") or "",
                "url": urljoin(BASE, url) if url else "",
            }
            out[pid or rec["url"]] = rec
    return out


# ------------------------------------------------- fuente 1: estado embebido

def _from_state(state, ld):
    products, prices, cores, media = {}, {}, {}, {}
    pages = []          # (n_pagina, [product_id, ...])

    for key, val in state.items():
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

    # El scope son solo los ProductListPage (el listado de la categoria);
    # carruseles y cross-sell viven en otras claves y quedan fuera.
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
        fallback = ld.get(pid) or {}

        nombre = (prod.get("title") or fallback.get("nombre") or "").strip()

        precio = ""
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
                imagen = f"https://assets.mmsrg.com/isr/166325/c1/-/{asset}"
        if not imagen:
            imagen = fallback.get("imagen") or ""

        rel = prod.get("url") or (media.get(pid) or {}).get("urlRelative") or ""
        url = urljoin(BASE, rel) if rel else (fallback.get("url") or "")

        item = {"nombre": nombre, "precio": precio, "imagen": imagen, "url": url}
        ean = _valid_gtin((cores.get(pid) or {}).get("ean"))
        if ean:
            item["ean"] = ean
        if nombre and precio:
            out.append(item)
    return out


# --------------------------------------------------- fuente 3: DOM (ultimo recurso)

_PRICE_TXT_RE = re.compile(r"\d[\d.]*(?:,(?:\d+|–|-))?\s*€")


def _from_dom(soup, base_url):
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
                junk.decompose()                      # fuera el tachado / PVP
            txt = re.sub(r"-\d+\s*%", " ", block.get_text(" ", strip=True))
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
            out.append({"nombre": nombre, "precio": precio, "imagen": imagen, "url": url})
    return out


# ------------------------------------------------------------------- parser

def _parse(html, base_url):
    ld = _itemlist_ld(html)
    items = _from_state(_load_state(html), ld)
    if items:
        return items
    # respaldo 2: JSON-LD ItemList tal cual
    items = [v for v in ld.values() if v.get("nombre") and v.get("precio")]
    if items:
        return items
    # respaldo 3: DOM acotado al listado
    return _from_dom(BeautifulSoup(html, "lxml"), base_url)


# --------------------------------------------------------------- paginacion

def _page_url(url, n):
    parts = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"]
    q.append(("page", str(n)))
    return urlunparse(parts._replace(query=urlencode(q)))


def _page_urls(html, cat_url):
    """URLs de las paginas siguientes. ?page=N funciona de verdad:
    comprobado que page=1 y page=2 no comparten ni un producto."""
    state = _load_state(html)
    max_page = 1
    for key, val in state.items():
        if key.startswith("ProductList:") and isinstance(val, dict):
            try:
                max_page = max(max_page, int(val.get("maxPage") or 1))
            except (TypeError, ValueError):
                pass
    if max_page <= 1:
        return []
    last = min(max_page, _MAX_DISCOVER_PAGES)
    return [_page_url(cat_url, n) for n in range(2, last + 1)]


# ------------------------------------------------- puntos de entrada del contrato

async def extract_products(page):
    """Worker de KingStar: la pagina ya esta cargada. No cerrarla."""
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    try:
        html = await page.content()
    except Exception:
        return []
    return _page_urls(html, cat_url or page.url)


async def _scrape_browser(url):
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage",
                  "--disable-blink-features=AutomationControlled"])
        try:
            ctx = await browser.new_context(user_agent=HEADERS["User-Agent"],
                                            locale="es-ES",
                                            timezone_id="Europe/Madrid",
                                            viewport={"width": 1366, "height": 900},
                                            extra_http_headers={
                                                "Accept-Language": HEADERS["Accept-Language"]})
            page = await ctx.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            try:
                btn = page.get_by_text("Aceptar todo", exact=True)
                if await btn.count() > 0:
                    await btn.first.click()
                    await page.wait_for_timeout(1500)
            except Exception:
                pass
            await page.wait_for_timeout(2500)
            return _parse(await page.content(), page.url)
        finally:
            await browser.close()


def scrape(url):
    """httpx basta: el estado embebido viene en el HTML servido.
    Si la respuesta no lo trae (muro anti-bot), se reintenta con navegador."""
    try:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
            r = c.get(url)
            if r.status_code == 200:
                items = _parse(r.text, str(r.url))
                if items:
                    return items
    except Exception:
        pass
    return asyncio.run(_scrape_browser(url))


def listing_urls(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        return _page_urls(r.text, str(r.url))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/es/category/freidoras-de-aire-6334.html"
    print(json.dumps(scrape(target), ensure_ascii=False))
