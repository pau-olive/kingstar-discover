# requirements: httpx, beautifulsoup4, lxml, playwright
# tier: 3
# domain: aeg.de
# sel_container: div.plp-product-card
#
# AEG.de es tienda D2C real (Electrolux): los productos con d2cSellable=true se
# compran en la propia web ("In den Warenkorb", inkl. MwSt.). Los que NO son
# d2cSellable solo muestran UVP (PVP orientativo) y no se pueden comprar: se
# descartan porque su precio no es comparable.
#
# Fuente primaria: la misma API OCC que usa el PLP del sitio
#   /products/search/?query=:relevance:category:<path>:d2cSellable:true
# Campos de precio (verificado en ficha BPE53516AB: venta 400 €, tachado 519 €, UVP 999 €):
#   offerPrice / adjustedUnitPrice -> PRECIO DE VENTA   (400 €)  <- el bueno
#   price                          -> precio tachado    (519 €)
#   rrp                            -> UVP del fabricante(999 €)
# `ean` es GTIN-13 real (prefijo GS1 7333394 Electrolux); se valida el dígito de
# control antes de emitirlo. NO se emite `asin`: `code`/`pnc` es un id interno.
import asyncio, json, re, sys, time
import httpx
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse, urlencode

BASE = "https://www.aeg.de"
SEL_CONTAINER = "div.plp-product-card"
SEL_GRID = "#product-grid-products, div.plp-product-grid, [data-webid='plp-product-listing']"
API = "https://api-eu-prod.electrolux.com/external/commerce/ccv2/occ/DEU-AEG/products/search/"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept": "application/json", "Accept-Language": "de-DE,de;q=0.9"}
PAGE_SIZE = 48
MAX_PAGES = 10
IMG_FORMATS = ("ZO", "WS_ZO", "PV", "WS_PV", "TN", "WS_TN")
FIELDS = ("products(code,name,modelId,ean,d2cSellable,productURL,stock(stockLevelStatus),"
          "offerPrice(formattedValue,value),adjustedUnitPrice(formattedValue,value),"
          "rrp(formattedValue,value),mediaFiles(url,mediaFormat,mediaClassification)),pagination")


def _gtin13_ok(ean):
    """GTIN-13 con dígito de control válido (si no, no se emite)."""
    if not ean or not str(ean).isdigit() or len(str(ean)) != 13:
        return False
    e = str(ean)
    s = sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(e[:12]))
    return (10 - s % 10) % 10 == int(e[12])


def _cat_code(url):
    """De https://www.aeg.de/kitchen/cooking/ovens/?x=1 -> kitchen/cooking/ovens"""
    path = urlparse(url).path.strip("/")
    return path or ""


def _api_url(cat, page):
    q = {"query": ":relevance:category:%s:d2cSellable:true" % cat if cat
         else ":relevance:d2cSellable:true",
         "currentPage": page, "pageSize": PAGE_SIZE, "sort": "relevance", "fields": FIELDS}
    return API + "?" + urlencode(q)


def _pick_image(media):
    best = {}
    for m in media or []:
        if m.get("mediaClassification") not in (None, "Picture"):
            continue
        u = m.get("url") or ""
        f = m.get("mediaFormat") or ""
        if u and f in IMG_FORMATS and f not in best:
            best[f] = u
    for f in IMG_FORMATS:
        if best.get(f):
            return best[f]
    for m in media or []:
        if m.get("url"):
            return m["url"]
    return ""


def _parse_api(data, base_url):
    """Convierte la respuesta OCC en productos. Solo d2cSellable (comprables)."""
    out = []
    for p in (data or {}).get("products") or []:
        if not p.get("d2cSellable"):
            continue                        # solo UVP, no comprable -> fuera
        name = (p.get("name") or "").strip()
        model = (p.get("modelId") or "").strip()
        nombre = name if (not model or model.lower() in name.lower()) else (name + " " + model).strip()
        if not nombre:
            nombre = model
        # precio de venta real: offerPrice (== adjustedUnitPrice). NUNCA price ni rrp.
        precio = ""
        for key in ("offerPrice", "adjustedUnitPrice"):
            v = p.get(key) or {}
            fv = str(v.get("formattedValue") or "").strip()
            if fv:
                precio = fv
                break
        imagen = _pick_image(p.get("mediaFiles"))
        u = (p.get("productURL") or "").strip()
        if u and not u.startswith("http"):
            u = urljoin(BASE, u)
        if not u:
            code = p.get("code") or ""
            u = urljoin(BASE, "/p/%s/" % code) if code else base_url
        ean = str(p.get("ean") or "").strip()
        prod = {"nombre": nombre[:200], "precio": precio[:40], "imagen": imagen, "url": u}
        if _gtin13_ok(ean):
            prod["ean"] = ean          # GTIN-13 real, sirve para cruzar con Amazon
        rrp = (p.get("rrp") or {}).get("formattedValue")
        if rrp:
            prod["precio_uvp"] = str(rrp).strip()[:40]
        st = (p.get("stock") or {}).get("stockLevelStatus")
        if st:
            prod["stock"] = st
        if prod["nombre"] and prod["precio"]:
            out.append(prod)
    return out


def _fetch_api(url, client=None):
    cat = _cat_code(url)
    own = client is None
    if own:
        client = httpx.Client(headers=HEADERS, follow_redirects=True, timeout=25)
    productos, seen = [], set()
    try:
        page = 0
        while page < MAX_PAGES:
            try:
                r = client.get(_api_url(cat, page))
                if r.status_code != 200:
                    break
                data = r.json()
            except Exception:
                break
            batch = _parse_api(data, url)
            nuevos = 0
            for p in batch:
                k = p.get("ean") or p["url"]
                if k in seen:
                    continue
                seen.add(k)
                productos.append(p)
                nuevos += 1
            pag = data.get("pagination") or {}
            total = int(pag.get("totalPages") or 1)
            if nuevos == 0 or page + 1 >= total:
                break
            page += 1
            time.sleep(1.0)             # <= 1 peticion/segundo
    finally:
        if own:
            client.close()
    return productos


def _parse_html(html, base_url, ean_por_pnc=None):
    """Fallback: DOM del PLP ya renderizado. Scope acotado al grid de resultados."""
    ean_por_pnc = ean_por_pnc or {}
    soup = BeautifulSoup(html, "lxml")
    scope = None
    for sel in SEL_GRID.split(", "):
        scope = soup.select_one(sel)
        if scope:
            break
    root = scope or soup
    out = []
    for item in root.select(SEL_CONTAINER):
        t = item.select_one("[data-webid='plp-product-card-title']")
        nombre = t.get_text(" ", strip=True) if t else ""
        if not nombre:
            nombre = re.sub(r",\s*[A-Z0-9]{5,}\s*$", "", item.get("aria-label") or "").strip()
        m = item.select_one("[data-webid='plp-product-card-model-id']")
        model = m.get_text(strip=True) if m else ""
        if model and model.lower() not in nombre.lower():
            nombre = (nombre + " " + model).strip()

        # precio de venta = final-price; el tachado es original-price (NO usarlo)
        precio = ""
        fp = item.select_one("[data-webid='final-price']")
        if fp:
            precio = fp.get_text(" ", strip=True)
        if not precio:
            box = item.select_one(".plp-product-card__transactional-price")
            if box:
                mm = re.search(r"€\s*[\d.]+(?:,\d+)?", box.get_text(" ", strip=True))
                if mm:
                    precio = mm.group(0)
        precio = re.sub(r"\s+", " ", precio).strip()

        # imagen: lazy-load -> srcset/data-src antes que src
        imagen = ""
        src = item.select_one("picture source[srcset]")
        if src:
            imagen = (src.get("srcset") or "").split(",")[0].strip().split(" ")[0]
        if not imagen:
            img = item.select_one("img")
            if img:
                imagen = (img.get("src") or img.get("data-src")
                          or img.get("data-original") or "")
        if imagen.startswith("//"):
            imagen = "https:" + imagen
        elif imagen and not imagen.startswith("http"):
            imagen = urljoin(BASE, imagen)

        a = item.select_one("a.plp-product-card__image-link[href]") or item.select_one("a[href]")
        href = a.get("href") if a else ""
        u = urljoin(BASE, href) if href else base_url

        prod = {"nombre": nombre[:200], "precio": precio[:40], "imagen": imagen, "url": u}
        ean = ean_por_pnc.get(item.get("data-pnc") or "")
        if _gtin13_ok(ean):
            prod["ean"] = ean
        op = item.select_one("[data-webid='original-price']")
        if op:
            prod["precio_tachado"] = op.get_text(" ", strip=True)[:40]
        if prod["nombre"] and prod["precio"]:
            out.append(prod)
    return out


async def extract_products(page):
    """Lo llama el worker de KSD sobre la pagina ya cargada. Nunca cierra page."""
    cat = _cat_code(page.url)
    # 1) API OCC a traves del contexto del navegador (misma llamada que hace el PLP)
    productos, ean_por_pnc, seen = [], {}, set()
    try:
        p = 0
        while p < MAX_PAGES:
            r = await page.request.get(_api_url(cat, p), headers={"Accept": "application/json"})
            if not r.ok:
                break
            data = await r.json()
            for raw in (data.get("products") or []):
                if raw.get("code") and raw.get("ean"):
                    ean_por_pnc[str(raw["code"])] = str(raw["ean"])
            nuevos = 0
            for prod in _parse_api(data, page.url):
                k = prod.get("ean") or prod["url"]
                if k in seen:
                    continue
                seen.add(k)
                productos.append(prod)
                nuevos += 1
            pag = data.get("pagination") or {}
            if nuevos == 0 or p + 1 >= int(pag.get("totalPages") or 1):
                break
            p += 1
            await page.wait_for_timeout(1000)
    except Exception:
        pass
    if productos:
        return productos
    # 2) Fallback: DOM renderizado
    html = await page.content()
    return _parse_html(html, page.url, ean_por_pnc)


async def _scrape_browser(url):
    from playwright.async_api import async_playwright
    ean_por_pnc = {}
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            args=["--no-sandbox", "--disable-dev-shm-usage",
                  "--disable-blink-features=AutomationControlled"])
        ctx = await browser.new_context(user_agent=UA, locale="de-DE",
                                        timezone_id="Europe/Berlin",
                                        viewport={"width": 1366, "height": 900})
        await ctx.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")
        page = await ctx.new_page()

        async def cap(resp):
            if "electrolux.com" in resp.url and "/products/search" in resp.url:
                try:
                    for raw in (await resp.json()).get("products") or []:
                        if raw.get("code") and raw.get("ean"):
                            ean_por_pnc[str(raw["code"])] = str(raw["ean"])
                except Exception:
                    pass
        page.on("response", cap)
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        try:
            await page.wait_for_selector(SEL_CONTAINER, timeout=25000)
        except Exception:
            await page.wait_for_timeout(5000)
        html = await page.content()
        await browser.close()
    return _parse_html(html, url, ean_por_pnc)


async def scrape(url):
    """Para probar y para standalone: API primero, navegador solo si falla."""
    productos = _fetch_api(url)
    if productos:
        return productos
    try:
        return await _scrape_browser(url)
    except Exception:
        return []


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/kitchen/cooking/ovens/"
    print(json.dumps(asyncio.run(scrape(u)), ensure_ascii=False))
