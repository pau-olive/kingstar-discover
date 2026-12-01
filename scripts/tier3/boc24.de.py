# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: boc24.de
# sel_container: li.klevuProduct  (solo fallback; los datos salen de /products.json)
"""boc24.de — Shopify + buscador Klevu.

El listado de /collections/<handle> lo pinta Klevu por JavaScript, asi que el HTML
servido por httpx trae la rejilla vacia. En vez de depender del DOM se usa el
endpoint nativo de Shopify  /collections/<handle>/products.json?limit=250&page=N
que devuelve titulo completo, imagen grande y precio de venta (variants[].price)
junto al PVP tachado (variants[].compare_at_price).  Si la URL no es una coleccion
se cae al parseo del DOM ya renderizado por Klevu.

No se emite `ean`/`asin`: products.json no expone `barcode`; el `sku` (p.ej.
"235614-1") es el codigo interno de la tienda, no un GTIN.
"""
import asyncio, json, re, sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qs

import httpx
from bs4 import BeautifulSoup

BASE = "https://boc24.de"
SEL_CONTAINER = "li.klevuProduct"
LIMIT = 250
MAX_DISCOVER_PAGES = 6
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.6",
}

_COLL = re.compile(r"/collections/([^/?#]+)")


# ── helpers ───────────────────────────────────────────────────────────────────
def _collection_handle(url):
    m = _COLL.search(url or "")
    if not m:
        return None
    return m.group(1)


def _page_no(url):
    try:
        v = parse_qs(urlsplit(url).query).get("page", ["1"])[0]
        n = int(v)
        return n if n > 0 else 1
    except Exception:
        return 1


def _json_url(url, page=None):
    """URL del products.json de la coleccion de `url` (misma pagina salvo override)."""
    h = _collection_handle(url)
    if not h:
        return None
    p = page or _page_no(url)
    return f"{BASE}/collections/{h}/products.json?limit={LIMIT}&page={p}"


def _fmt_price(v):
    """719.99 -> '719,99 €' (formato aleman, como lo pinta la web)."""
    try:
        return f"{float(v):,.2f}".replace(",", " ").replace(".", ",").replace(" ", ".") + " €"
    except Exception:
        return ""


def _abs(u):
    if not u:
        return ""
    if u.startswith("//"):
        return "https:" + u
    return u if u.startswith("http") else urljoin(BASE, u)


# ── parseo de products.json (via principal) ──────────────────────────────────
def _from_products_json(items, base_url):
    out = []
    for p in items or []:
        if not isinstance(p, dict):
            continue
        variants = [v for v in (p.get("variants") or []) if isinstance(v, dict)]
        pool = [v for v in variants if v.get("available")] or variants
        cand = []
        for v in pool:
            try:
                cand.append((float(v.get("price")), v))
            except (TypeError, ValueError):
                continue
        if not cand:
            continue
        cand.sort(key=lambda t: t[0])
        precio_num, v0 = cand[0]          # precio de VENTA mas bajo disponible ("ab X €")
        nombre = (p.get("title") or "").strip()
        imgs = p.get("images") or []
        imagen = ""
        if imgs and isinstance(imgs[0], dict):
            imagen = imgs[0].get("src") or ""
        if not imagen:
            fi = v0.get("featured_image") or {}
            imagen = (fi.get("src") or "") if isinstance(fi, dict) else ""
        handle = p.get("handle") or ""
        url = f"{BASE}/products/{handle}" if handle else base_url
        if nombre and precio_num:
            out.append({
                "nombre": nombre,
                "precio": _fmt_price(precio_num),
                "imagen": _abs(imagen),
                "url": url,
            })
    return out


# ── parseo del DOM renderizado por Klevu (fallback) ──────────────────────────
def _parse_dom(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    scope = soup.select_one("#klevu-landing-page, .klevuLandingPage, #klevu-landing") or soup
    out = []
    for item in scope.select(SEL_CONTAINER):
        n_el = item.select_one(".kuName [title]") or item.select_one(".kuName")
        nombre = ""
        if n_el is not None:
            nombre = (n_el.get("title") or n_el.get_text(" ", strip=True) or "").strip()
        if not nombre:
            img_alt = item.select_one("img.kuProdImg")
            nombre = (img_alt.get("alt") or "").strip() if img_alt else ""
        # precio de VENTA: ultimo <span> de .kuSalePrice (el primero es el "ab")
        precio = ""
        p_box = item.select_one(".kuSalePrice") or item.select_one(".kuPrice")
        if p_box is not None:
            spans = [s.get_text(strip=True) for s in p_box.select("span")
                     if "klevuQuickPriceGreyText" not in (s.get("class") or [])]
            cands = [s for s in spans if re.search(r"\d", s)]
            precio = cands[-1] if cands else ""
            if not precio:
                m = re.search(r"[\d.]+,\d{2}\s*€", p_box.get_text(" ", strip=True))
                precio = m.group(0) if m else ""
        img = item.select_one("img.kuProdImg") or item.select_one("img:not([alt='Swatch Image'])")
        imagen = ""
        if img is not None:
            imagen = img.get("origin") or img.get("data-src") or img.get("src") or ""
        a_el = item.select_one("a.klevuProductClick[href]")
        href = a_el.get("href") if a_el else ""
        if not href:
            h = item.get("data-handle")
            href = f"/products/{h}" if h else ""
        if nombre and precio:
            out.append({"nombre": nombre, "precio": precio,
                        "imagen": _abs(imagen), "url": _abs(href) or base_url})
    return out


# ── puntos de entrada del worker KSD ─────────────────────────────────────────
_FETCH_JS = """
async (u) => {
  try {
    const r = await fetch(u, {headers: {'Accept': 'application/json'}, credentials: 'same-origin'});
    if (!r.ok) return null;
    return await r.json();
  } catch (e) { return null; }
}
"""


async def extract_products(page):
    """Lo llama el worker de KSD con la pagina ya cargada. Nunca cierra `page`."""
    url = page.url
    ju = _json_url(url)
    if ju:
        try:
            data = await page.evaluate(_FETCH_JS, ju)
        except Exception:
            data = None
        if isinstance(data, dict) and data.get("products"):
            prods = _from_products_json(data["products"], url)
            if prods:
                return prods
    try:
        await page.wait_for_selector(SEL_CONTAINER, timeout=12000)
    except Exception:
        pass
    try:
        html = await page.content()
    except Exception:
        return []
    return _parse_dom(html, url)


async def discover_listing_urls(page, cat_url):
    """Paginacion: ?page=N sobre la coleccion mientras products.json siga dando items."""
    h = _collection_handle(cat_url)
    if not h:
        return [cat_url]
    urls = [cat_url]
    sp = urlsplit(cat_url)
    for n in range(2, MAX_DISCOVER_PAGES + 1):
        try:
            data = await page.evaluate(_FETCH_JS, _json_url(cat_url, n))
        except Exception:
            break
        items = (data or {}).get("products") if isinstance(data, dict) else None
        if not items:
            break
        q = "&".join([p for p in sp.query.split("&") if p and not p.startswith("page=")] + [f"page={n}"])
        urls.append(urlunsplit((sp.scheme, sp.netloc, sp.path, q, "")))
        if len(items) < LIMIT:
            break
    return urls


# ── para probar / standalone ─────────────────────────────────────────────────
def scrape(url):
    ju = _json_url(url)
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
        if ju:
            try:
                r = c.get(ju)
                if r.status_code == 200 and "json" in (r.headers.get("content-type") or ""):
                    prods = _from_products_json(r.json().get("products"), url)
                    if prods:
                        return prods
            except Exception:
                pass
        try:
            r = c.get(url)
            if r.status_code == 200:
                dom = _parse_dom(r.text, url)
                if dom:
                    return dom
        except Exception:
            pass
    return _scrape_browser(url)


def _scrape_browser(url):
    try:
        from playwright.async_api import async_playwright
    except Exception:
        return []

    async def go():
        async with async_playwright() as pw:
            b = await pw.chromium.launch(headless=True, args=[
                "--no-sandbox", "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled"])
            ctx = await b.new_context(locale="de-DE", viewport={"width": 1366, "height": 900},
                                      user_agent=HEADERS["User-Agent"])
            pg = await ctx.new_page()
            try:
                await pg.goto(url, wait_until="domcontentloaded", timeout=60000)
                try:
                    await pg.wait_for_selector(SEL_CONTAINER, timeout=20000)
                except Exception:
                    await pg.wait_for_timeout(4000)
                return await extract_products(pg)
            finally:
                await b.close()

    try:
        return asyncio.run(go())
    except Exception:
        return []


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/collections/citybikes"
    print(json.dumps(scrape(u), ensure_ascii=False))
