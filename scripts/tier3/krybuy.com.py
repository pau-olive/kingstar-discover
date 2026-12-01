# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: krybuy.com
#
# krybuy.com es PrestaShop 1.7 (URLs de categoria /pt/<id>-<slug>).
#
# Tecnica: API interna del propio tema. Anadiendo `from-xhr=1&ajax=1` a la URL de
# categoria, el servidor devuelve JSON con:
#   - "products": lista estructurada (name, price, price_amount, url, cover, reference)
#   - "pagination": total_items, pages_count, current_page
# No requiere cabecera X-Requested-With, asi que tambien funciona por navegacion
# directa (Playwright).
#
# OJO: `?page=N` en la URL HTML normal es IGNORADO por el servidor (devuelve
# siempre la pagina 1). La paginacion SOLO funciona por la via ajax; por eso
# discover_listing_urls() devuelve URLs con from-xhr=1&ajax=1 y extract_products()
# sabe leer tanto HTML de categoria como esa respuesta JSON.
#
# Respaldo: si el JSON falla, se parsea el HTML. Los productos de la categoria
# viven en #js-product-list; los carruseles swiper son cross-sell y se descartan.
# La imagen real esta en img[data-src] (el src es un placeholder).
# El EAN13 va al final de la URL del producto: ...-<13 digitos>.html
import json
import re
import sys
from urllib.parse import urlencode, urljoin, urlparse, urlunparse, parse_qsl

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.krybuy.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-PT,pt;q=0.9,es;q=0.8,en;q=0.7",
}
PLACEHOLDER = "placeholder.jpg"
MAX_PAGES = 8


# ---------------------------------------------------------------- utilidades
def _with_params(url, **extra):
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query) if k not in extra]
    q += [(k, str(v)) for k, v in extra.items() if v is not None]
    return urlunparse(p._replace(query=urlencode(q)))


def _ajax_url(url, page=None):
    return _with_params(url, **{"from-xhr": 1, "ajax": 1, "page": page})


def _ean_from_url(url):
    m = re.search(r"-(\d{13})\.html", url or "")
    return m.group(1) if m else ""


# ------------------------------------------------------- 1) JSON interno
def _cover_url(cover):
    if not isinstance(cover, dict):
        return ""
    by = cover.get("bySize") or {}
    for size in ("large_default", "home_default", "medium_default", "small_default"):
        u = (by.get(size) or {}).get("url")
        if u:
            return u
    return cover.get("large") or cover.get("url") or ""


def _parse_json(data, base_url):
    out = []
    for p in data.get("products") or []:
        if not isinstance(p, dict):
            continue
        name = re.sub(r"\s+", " ", str(p.get("name") or "")).strip()
        price = str(p.get("price") or p.get("price_amount") or "").strip()
        if not (name and price):
            continue
        url = p.get("url") or p.get("canonical_url") or p.get("link") or base_url
        ean = str(p.get("ean13") or "") or _ean_from_url(url)
        out.append({
            "nombre": name,
            "precio": price,
            "imagen": _cover_url(p.get("cover")),
            "url": url,
            "ean": ean,
            "asin": str(p.get("id_product") or ""),
            "referencia": str(p.get("reference") or ""),
        })
    return out


# ------------------------------------------------------- 2) HTML (respaldo)
def _img(item):
    for img in item.select("img"):
        src = img.get("data-src") or img.get("data-original") or img.get("data-lazy") or ""
        if not src:
            cand = img.get("src") or ""
            if cand and PLACEHOLDER not in cand:
                src = cand
        if src:
            if src.startswith("//"):
                src = "https:" + src
            return urljoin(BASE, src)
    return ""


def _price(item):
    for sel in ("span.price", ".product-price-and-shipping .price", ".product-price",
                ".current-price"):
        el = item.select_one(sel)
        if el:
            txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True))
            if txt:
                return txt
    return ""


def _parse_html(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    grid = (soup.select_one("#js-product-list") or soup.select_one("#products")
            or soup.select_one("#box-product-grid"))
    sel = "div.js-product-miniature, article.js-product-miniature"
    items = grid.select(sel) if grid else []
    if not items:
        items = [it for it in soup.select(sel) if not it.find_parent(class_="swiper-wrapper")]
    out, vistos = [], set()
    for item in items:
        n_el = (item.select_one("div.product_name a") or item.select_one("h2.product-title a")
                or item.select_one("a.product-name"))
        a = n_el or item.select_one("a[href]")
        url = urljoin(BASE, a["href"]) if a and a.get("href") else base_url
        name = n_el.get_text(" ", strip=True) if n_el else ""
        if not name and a:
            name = (a.get("title") or "").strip()
        name = re.sub(r"\s+", " ", name)
        price = _price(item)
        if not (name and price):
            continue
        if url in vistos:
            continue
        vistos.add(url)
        sku = str(item.get("data-id-product") or "")
        if not sku:
            m = re.search(r"/(\d+)-", urlparse(url).path)
            sku = m.group(1) if m else ""
        out.append({"nombre": name, "precio": price, "imagen": _img(item), "url": url,
                    "ean": _ean_from_url(url), "asin": sku, "referencia": ""})
    return out


# ------------------------------------------------- despachador HTML/JSON
def _as_json(text):
    """Devuelve el dict del ajax si `text` lo contiene (crudo o dentro de <pre>)."""
    t = (text or "").strip()
    if not t.startswith("{"):
        m = re.search(r"<pre[^>]*>(.*?)</pre>", t, re.S)
        if not m:
            return None
        t = re.sub(r"<[^>]+>", "", m.group(1))
        t = (t.replace("&quot;", '"').replace("&amp;", "&")
              .replace("&lt;", "<").replace("&gt;", ">").strip())
    if not t.startswith("{"):
        return None
    try:
        d = json.loads(t)
    except Exception:
        return None
    return d if isinstance(d, dict) and ("products" in d or "rendered_products" in d) else None


def _parse(text, base_url):
    data = _as_json(text)
    if data is not None:
        prods = _parse_json(data, base_url)
        if prods:
            return prods
        rendered = data.get("rendered_products")
        if isinstance(rendered, str) and rendered:
            return _parse_html(rendered, base_url)
        return []
    return _parse_html(text, base_url)


# --------------------------------------------------------------- contrato
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


def _pages_count(cat_url):
    """Numero de paginas segun la API interna (el HTML solo expone page=2)."""
    try:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=20) as c:
            d = c.get(_ajax_url(cat_url)).json()
        return int((d.get("pagination") or {}).get("pages_count") or 0)
    except Exception:
        return 0


async def discover_listing_urls(page, cat_url):
    """Paginacion: solo funciona por la via ajax (?page=N en HTML se ignora)."""
    urls = [cat_url]
    try:
        pages = 0
        data = _as_json(await page.content())
        if data:
            pages = int((data.get("pagination") or {}).get("pages_count") or 0)
        if not pages:
            pages = _pages_count(cat_url)
        if not pages:
            nums = {int(m) for m in re.findall(r"[?&]page=(\d+)", await page.content())}
            pages = max(nums) if nums else 1
        for n in range(2, min(pages, MAX_PAGES) + 1):
            urls.append(_ajax_url(cat_url, n))
    except Exception:
        pass
    return urls


def scrape(url):
    """Productos de la pagina indicada. Usa la API interna; respaldo a HTML."""
    page_n = dict(parse_qsl(urlparse(url).query)).get("page")
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        try:
            r = c.get(_ajax_url(url, page_n))
            r.raise_for_status()
            prods = _parse(r.text, str(r.url))
            if prods:
                return prods
        except Exception:
            pass
        r = c.get(url)
        r.raise_for_status()
        return _parse_html(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/pt/17-maquinas-de-lavar"
    print(json.dumps(scrape(u), ensure_ascii=False))
