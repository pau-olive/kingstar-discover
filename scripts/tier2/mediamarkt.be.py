# requirements: playwright
# tier: 2
# domain: mediamarkt.be
#
# mediamarkt.be es una SPA (PWA de MediaMarktSaturn) detras de Cloudflare: httpx
# recibe 403 ("Just a moment...") tanto en /nl/category/... como en la API interna
# /api/v1/graphql, asi que hace falta navegador (channel="chrome", --headless=new).
#
# El listado se sirve server-side y TODO el dato bueno viaja en el estado embebido
# window.__PRELOADED_STATE__ (cache normalizada de Apollo) + un JSON-LD ItemList.
# De ahi salen, sin tocar clases CSS con hash:
#   - nombre completo        -> GraphqlProduct.title / CofrCoreFeature.productName
#   - precio de venta        -> CofrPriceFeature.price.amount   (NO strikePrice)
#   - EAN real (gtin13)      -> CofrCoreFeature.ean
#   - imagen definitiva      -> CofrMediaAssetsFeature.productMainImage.link
#   - url de ficha           -> GraphqlProduct.url
#
# IDIOMA: se trabaja en NEERLANDES (/nl/). La web es bilingue (/nl/ y /fr/) y el
# mismo producto tiene el mismo id, EAN y precio en las dos; /nl/ es la version por
# defecto de mediamarkt.be y la que publica el sitemap principal.
#
# PRECIO QUE SE EMITE: price.amount = precio de venta efectivo en web, sin
# condiciones especiales. Se descartan a proposito:
#   strikePrice.amount  -> tachado (tipo LOP/RRP, el "antes" o el PVPR)
#   promoPriceApp       -> precio solo en la app
#   loyaltyPromoPrice   -> precio solo con tarjeta/club
# Verificado en ficha: TCL 65C6K (2182165) muestra "-33%  €999,-  €666,-" y el
# script emite 666,00 €.
#
# PAGINACION: ?page=N, real (pagina 1 y 2 de 4k-tv-3145 no solapan ni un id).
# pageSize=12, pageCount/maxPage vienen en el propio estado embebido.
import asyncio
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

BASE = "https://www.mediamarkt.be"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
MAX_PAGES = 20


# --------------------------------------------------------------------------- #
# estado embebido
# --------------------------------------------------------------------------- #
def _json_after(html, marker):
    """Devuelve el objeto/array JS que sigue a `marker`, por emparejado de llaves."""
    m = re.search(re.escape(marker) + r"\s*=\s*", html)
    if not m:
        return None
    start = m.end()
    if start >= len(html) or html[start] not in "{[":
        return None
    depth = 0
    in_str = False
    esc = False
    for j in range(start, len(html)):
        c = html[j]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c in "{[":
            depth += 1
        elif c in "}]":
            depth -= 1
            if depth == 0:
                raw = html[start:j + 1]
                # el estado es un literal JS: lleva `undefined` donde JSON quiere null
                raw = re.sub(r"(?<=[:\[,])\s*undefined\s*(?=[,\}\]])", "null", raw)
                try:
                    return json.loads(raw)
                except ValueError:
                    return None
    return None


def _apollo(html):
    st = _json_after(html, "window.__PRELOADED_STATE__")
    if isinstance(st, dict) and isinstance(st.get("apolloState"), dict):
        return st
    return None


def _pid(value):
    """id de producto a partir de una url o clave de Apollo (.../-2182165.html)."""
    if not value:
        return ""
    m = re.search(r"-(\d{4,})\.html", value)
    if m:
        return m.group(1)
    m = re.search(r"(\d{4,})\s*$", value)
    return m.group(1) if m else ""


def _fmt_price(amount):
    if amount is None:
        return ""
    try:
        return "€ {:.2f}".format(float(amount)).replace(".", ",")
    except (TypeError, ValueError):
        return ""


IMG_PARAMS = "x=500&y=500&format=webp&quality=70"


def _img(link):
    """Imagen definitiva (el estado nunca trae placeholder); se pide redimensionada."""
    link = (link or "").strip()
    if not link:
        return ""
    if link.startswith("//"):
        link = "https:" + link
    if "assets.mmsrg.com" in link and "format=" not in link:
        link += ("&" if "?" in link else "?") + IMG_PARAMS
    return link


def _index_apollo(apollo_state):
    """Agrupa la cache de Apollo por id de producto."""
    by_id = {}

    def slot(pid):
        return by_id.setdefault(pid, {})

    for key, val in apollo_state.items():
        if not isinstance(val, dict):
            continue
        tn = val.get("__typename")
        if tn == "GraphqlProduct":
            pid = str(val.get("id") or "")
            if pid:
                s = slot(pid)
                s["title"] = val.get("title") or s.get("title")
                s["url"] = val.get("url") or s.get("url")
                s["brand"] = val.get("manufacturer") or s.get("brand")
        elif tn == "CofrCoreFeature":
            pid = str(val.get("id") or "").split(":")[-1]
            if pid:
                s = slot(pid)
                ean = str(val.get("ean") or "")
                if re.fullmatch(r"\d{8}|\d{12,14}", ean):
                    s["ean"] = ean
                s.setdefault("title", val.get("productName"))
                s.setdefault("url", val.get("urlRelative"))
                s.setdefault("brand", val.get("manufacturerName"))
        elif tn == "CofrPriceFeature":
            pid = str(val.get("id") or "").split(":")[-1]
            price = val.get("price") or {}
            if pid and price.get("amount") is not None:
                s = slot(pid)
                s["amount"] = price.get("amount")
                strike = val.get("strikePrice") or {}
                s["strike"] = strike.get("amount")
        elif tn == "CofrMediaAssetsFeature":
            pid = str(val.get("id") or "").split(":")[-1]
            img = (val.get("productMainImage") or {}).get("link")
            if pid and img:
                slot(pid)["imagen"] = img
                slot(pid).setdefault("url", val.get("urlRelative"))
    return by_id


# --------------------------------------------------------------------------- #
# alcance del listado (nada de carruseles de cross-sell)
# --------------------------------------------------------------------------- #
def _itemlist(html):
    """JSON-LD ItemList del listado: urls de producto en orden, y precio de respaldo."""
    out = []
    for block in re.findall(
            r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
            html, re.S | re.I):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        for node in (data if isinstance(data, list) else [data]):
            if not isinstance(node, dict) or node.get("@type") != "ItemList":
                continue
            for li in node.get("itemListElement") or []:
                item = li.get("item") if isinstance(li, dict) else None
                if not isinstance(item, dict):
                    continue
                offers = item.get("offers") or {}
                if isinstance(offers, list):
                    offers = offers[0] if offers else {}
                out.append({
                    "url": item.get("url") or offers.get("url") or "",
                    "nombre": item.get("name") or "",
                    "imagen": item.get("image") or "",
                    "amount": offers.get("price"),
                })
    return out


def _listing_order(html):
    """Ids de producto del listado, en orden. Solo tarjetas del grid, no carruseles."""
    ids = []
    seen = set()
    for it in _itemlist(html):
        pid = _pid(it["url"])
        if pid and pid not in seen:
            seen.add(pid)
            ids.append(pid)
    if ids:
        return ids
    # respaldo: anclas de ficha dentro de los <article> del grid
    for art in re.findall(r"<article\b.*?</article>", html, re.S | re.I):
        m = re.search(r'href="(/(?:nl|fr)/product/[^"]+)"', art)
        pid = _pid(m.group(1)) if m else ""
        if pid and pid not in seen:
            seen.add(pid)
            ids.append(pid)
    return ids


# --------------------------------------------------------------------------- #
# parser
# --------------------------------------------------------------------------- #
def _parse(html, base_url):
    base_url = base_url or BASE
    state = _apollo(html)
    by_id = _index_apollo(state["apolloState"]) if state else {}
    order = _listing_order(html)
    ld = {}
    for it in _itemlist(html):
        pid = _pid(it["url"])
        if pid:
            ld.setdefault(pid, it)
    if not order:
        order = [p for p in by_id if by_id[p].get("amount") is not None]

    out = []
    for pid in order:
        d = by_id.get(pid) or {}
        f = ld.get(pid) or {}
        nombre = (d.get("title") or f.get("nombre") or "").strip()
        amount = d.get("amount")
        if amount is None:
            amount = f.get("amount")
        precio = _fmt_price(amount)
        imagen = _img(d.get("imagen") or f.get("imagen") or "")
        href = d.get("url") or f.get("url") or ""
        url = urljoin(BASE, href) if href else base_url
        ean = d.get("ean") or ""
        if not (nombre and precio):
            continue
        prod = {"nombre": nombre, "precio": precio, "imagen": imagen, "url": url}
        if ean:
            prod["ean"] = ean          # gtin13 real; nunca el id interno de tienda
        out.append(prod)
    return out


def _page_urls(html, cat_url):
    """Urls de las paginas siguientes del listado (?page=N). Paginacion real."""
    state = _apollo(html)
    pages = 1
    if state:
        root = state["apolloState"].get("ROOT_QUERY") or {}
        for key, val in root.items():
            if key.startswith("categoryV4") and isinstance(val, dict):
                paging = val.get("paging") or {}
                pages = min(int(paging.get("pageCount") or 1),
                            int(paging.get("maxPage") or 10 ** 6))
                break
    if pages <= 1:
        return []
    parts = urlsplit(cat_url or BASE)
    qs = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"]
    urls = []
    for n in range(2, min(pages, MAX_PAGES) + 1):
        urls.append(urlunsplit((parts.scheme, parts.netloc, parts.path,
                                urlencode(qs + [("page", str(n))]), "")))
    return urls


# --------------------------------------------------------------------------- #
# puntos de entrada
# --------------------------------------------------------------------------- #
async def _ready(page):
    try:
        await page.wait_for_function(
            "() => !!(window.__PRELOADED_STATE__ && window.__PRELOADED_STATE__.apolloState)"
            " || document.querySelectorAll('article').length > 0",
            timeout=25000)
    except Exception:
        pass
    await page.wait_for_timeout(1200)


async def extract_products(page):
    await _ready(page)
    return _parse(await page.content(), page.url)


async def discover_listing_urls(page, cat_url):
    await _ready(page)
    return _page_urls(await page.content(), cat_url or page.url)


async def _fetch(url):
    from playwright.async_api import async_playwright
    args = ["--no-sandbox", "--disable-dev-shm-usage", "--headless=new",
            "--disable-blink-features=AutomationControlled"]
    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(channel="chrome", args=args)
        except Exception:
            browser = await pw.chromium.launch(args=args)
        try:
            ctx = await browser.new_context(user_agent=UA, locale="nl-BE",
                                            viewport={"width": 1440, "height": 900})
            page = await ctx.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            await _ready(page)
            return await page.content(), page.url
        finally:
            await browser.close()


async def _scrape(url):
    html, final = await _fetch(url)
    return _parse(html, final)


def scrape(url):
    return asyncio.run(_scrape(url))


def listing_urls(url):
    async def go():
        html, final = await _fetch(url)
        return _page_urls(html, final)
    return asyncio.run(go())


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/nl/category/4k-tv-3145.html"
    print(json.dumps(scrape(target), ensure_ascii=False))
