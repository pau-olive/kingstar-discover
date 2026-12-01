# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: novoatalho.pt
#
# novoatalho.pt (nopCommerce + plugin Nop.Plugin.Misc.AjaxFilter, tema nGudgets)
#
# ---------------------------------------------------------------------------
# AUDITORIA 2026-10-01 — por que ya NO hace falta Playwright ni pelear con CF
# ---------------------------------------------------------------------------
# * La portada y las paginas de categoria responden HTTP 200 a httpx sin reto de
#   Cloudflare (el dominio estaba marcado blocked_cf desde mayo; hoy ya no lo esta).
# * PERO el HTML de la categoria trae `<div class="products-wrapper"></div>` VACIO:
#   cero `.item-box`. El listado lo pinta JS. Por eso NO sirve tier1.
# * El relleno NO lo hace `CatalogProducts.getProducts()` (ese solo se dispara al
#   cambiar orden/pagesize o al clicar el pager). En la carga inicial lo hace el
#   plugin AjaxFilter con un POST a /ajaxfilter/reloadfilters.
# * Desde un NAVEGADOR ese POST recibe 403 "Just a moment..." (CF Bot Management
#   bloquea el sub-request), asi que con Playwright la pagina se queda vacia para
#   siempre: el script viejo esperaba 20 s a que `.products-wrapper` se llenase y
#   devolvia SIEMPRE 0 productos en cualquier categoria.
# * Desde httpx, en cambio, ese mismo POST devuelve 200 con el listado completo.
#   O sea: el navegador es lo que estorba. httpx + API interna = 2 peticiones.
#
# Endpoint interno (el que usa la propia web):
#   POST https://www.novoatalho.pt/ajaxfilter/reloadfilters
#   body: model[CategoryId]=70&model[PageSize]=200&model[PageNumber]=0
#         &model[SortOption]=0&model[ViewMode]=&model[ManufacturerId]=0&typ=reload
#   -> JSON {"Success":true,"FilterSection":"<form...>","Products":"<div class=item-box>..."}
#      FilterSection trae <input id="Count" value="125"> = total de la categoria.
#      PageNumber es 0-based; PageSize se respeta (probado 36/100/200/500).
#      Sin CategoryId (solo RequestPath) devuelve el catalogo ENTERO (20.880), no la
#      categoria: el CategoryId es obligatorio y sale del HTML de la categoria
#      (`fetchUrl:"/category/products?categoryId=70"`, presente tambien en el DOM
#      renderizado por Playwright).
#   `GET /category/products?categoryId=70` responde 200 con cuerpo VACIO: no sirve.
#
# NO hace falta paginar por querystring: una sola llamada con PageSize grande trae
# la categoria completa (iPhone 125/125, DDR5 199/199). Si Count > PAGE_SIZE se
# itera PageNumber con el propio endpoint, nunca con `?page=N` del HTML.
#
# ---------------------------------------------------------------------------
# Fallos del script anterior que esto corrige
# ---------------------------------------------------------------------------
# 1. 0 productos: dependia del XHR que CF bloquea en el navegador (ver arriba).
# 2. Precio: usaba `div.prices` -> texto pegado "889,90 € PVPR 989,90 €".
#    Verificado en la ficha /smartphoneappleiphone16128gbrosa-...: venta 889,90 €,
#    PVPR (tachado, mas alto) 989,90 €. Aqui se lee SOLO `.prices .actual-price`.
# 3. asin inventado: el regex `[-/](\d{5,})` sobre la URL capturaba el propio EAN
#    y `data-productid` es el id interno de nopCommerce. Ya NO se emite `asin`.
# 4. ean: el slug lleva el GTIN-13 real (`...-0195949822254-myea3ql2fa`, coincide
#    con `gtin` del JSON-LD de la ficha). Se emite solo si pasa el digito de
#    control EAN-13 (36/36 y 199/199 validos en las dos categorias probadas).
# 5. Scope: el partial `Products` del endpoint contiene SOLO el listado, asi que
#    no cuela ningun carrusel de cross-sell (en la ficha, `.actual-price` a secas
#    si los cogeria).
# 6. CATEGORY_IDS cableado a 2 categorias: fuera. El id se extrae del HTML, asi
#    que valen las ~500 categorias del sitemap, no 2.
# 7. Nombre e imagen: el listado trae el nombre completo (0 truncados) y `src`
#    absoluto y unico por producto (0 placeholders, sin data-src). Nada que arreglar.
import json
import re
import sys
import time
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.novoatalho.pt"
FILTER_URL = BASE + "/ajaxfilter/reloadfilters"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "pt-PT,pt;q=0.9",
}
AJAX_HEADERS = dict(HEADERS, **{"X-Requested-With": "XMLHttpRequest", "Accept": "*/*"})

PAGE_SIZE = 200       # el endpoint lo respeta; 200 cubre casi toda categoria de un tiro
MAX_PAGES = 15        # tope de seguridad (3.000 productos por categoria)
PAUSE = 0.6           # <= ~1 peticion/segundo

_CID_RES = (
    re.compile(r"categoryId=(\d+)", re.I),                       # fetchUrl del CatalogProducts
    re.compile(r'"categoryid"\s*,\s*"Value"\s*:\s*"(\d+)"', re.I),
    re.compile(r'id="CategoryId"[^>]*value="?(\d+)"?', re.I),
)
_EAN_RE = re.compile(r"\d{13}")


def _valid_ean13(code):
    if len(code) != 13 or not code.isdigit():
        return False
    chk = sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(code[:12]))
    return (10 - chk % 10) % 10 == int(code[12])


def _ean_from_url(url):
    """El slug de nopCommerce lleva el GTIN-13: ...-0195949822254-myea3ql2fa"""
    for cand in _EAN_RE.findall(urlsplit(url).path):
        if _valid_ean13(cand):
            return cand
    return ""


def _clean(text):
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()


def _category_id(html):
    for rx in _CID_RES:
        m = rx.search(html or "")
        if m:
            return m.group(1)
    return ""


def _parse(html, base_url=BASE):
    """Parsea el partial `Products` (o cualquier HTML con .item-box)."""
    soup = BeautifulSoup(html or "", "lxml")
    out = []
    for item in soup.select("div.item-box"):
        a_el = item.select_one("h3.product-title a[href]") or item.select_one("a.picture_link[href]")
        n_el = item.select_one("h3.product-title a") or item.select_one(".product-title")
        # SOLO el precio de venta: `.old-price` es el PVPR (mas alto) y `div.prices`
        # entero devolveria "889,90 € PVPR 989,90 €".
        p_el = item.select_one(".prices .actual-price") or item.select_one(".prices .price:not(.old-price)")
        img_el = item.select_one("a.picture_link img") or item.select_one(".picture img")

        nombre = _clean(n_el.get_text(" ", strip=True)) if n_el else ""
        if not nombre and a_el:
            nombre = _clean(a_el.get("title", "")).replace("Mostrar detalhes para ", "")
        precio = _clean(p_el.get_text(" ", strip=True)) if p_el else ""
        url = urljoin(base_url or BASE, a_el["href"]) if a_el else (base_url or BASE)

        imagen = ""
        if img_el:
            raw = (img_el.get("src") or img_el.get("data-src")
                   or img_el.get("data-original") or "")
            if raw.startswith("//"):
                raw = "https:" + raw
            imagen = urljoin(BASE, raw) if raw else ""

        if not (nombre or precio):
            continue
        prod = {"nombre": nombre, "precio": precio, "imagen": imagen, "url": url}
        ean = _ean_from_url(url)
        if ean:
            prod["ean"] = ean       # `asin` NO se emite: el id interno no es un ASIN
        out.append(prod)
    return out


def _fetch_filter(client, cid, pagenumber):
    model = {
        "CategoryId": str(cid),
        "ManufacturerId": "0",
        "PageSize": str(PAGE_SIZE),
        "PageNumber": str(pagenumber),
        "SortOption": "0",
        "ViewMode": "",
        "EnableCategoriesFilter": "False",
    }
    data = {"model[%s]" % k: v for k, v in model.items()}
    data["typ"] = "reload"
    r = client.post(FILTER_URL, data=data, headers=AJAX_HEADERS, timeout=60)
    r.raise_for_status()
    try:
        payload = r.json()
    except Exception:
        return "", 0
    products = payload.get("Products") or ""
    count = 0
    m = re.search(r'id="Count"[^>]*value="(\d+)"', payload.get("FilterSection") or "")
    if m:
        count = int(m.group(1))
    return products, count


def _collect(cid, only_page=None):
    """Productos de la categoria `cid`. only_page=N -> solo esa pagina (0-based)."""
    out, seen = [], set()
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=60) as client:
        first = 0 if only_page is None else max(0, int(only_page))
        html, count = _fetch_filter(client, cid, first)
        for p in _parse(html):
            if p["url"] not in seen:
                seen.add(p["url"])
                out.append(p)
        if only_page is not None:
            return out
        total = count or len(out)
        pages = min(MAX_PAGES, -(-total // PAGE_SIZE) if PAGE_SIZE else 1)
        for pn in range(1, pages):
            time.sleep(PAUSE)
            html, _ = _fetch_filter(client, cid, pn)
            batch = _parse(html)
            if not batch:
                break
            for p in batch:
                if p["url"] not in seen:
                    seen.add(p["url"])
                    out.append(p)
    return out


def _page_param(url):
    """`?pagenumber=N` del propio sitio (1-based en la URL, 0-based en la API)."""
    q = parse_qs(urlsplit(url or "").query)
    for key in ("pagenumber", "pagenumer", "page"):
        if key in q and q[key]:
            try:
                n = int(q[key][0])
            except (TypeError, ValueError):
                return None
            return max(0, n - 1) if n > 0 else 0
    return None


def _from_html(html, url):
    """Camino comun: saca el CategoryId del HTML y tira de la API interna."""
    cid = _category_id(html)
    if cid:
        prods = _collect(cid, only_page=_page_param(url))
        if prods:
            return prods
    # Fallback: por si algun dia el servidor pinta el listado en el HTML.
    return _parse(html, url or BASE)


async def extract_products(page):
    """Lo llama el worker de KSD con la pagina ya cargada. Nunca cierra `page`.

    `.products-wrapper` estara VACIO (CF bloquea el XHR del navegador con 403),
    asi que el listado se trae por httpx con el CategoryId que si esta en el DOM.
    """
    html = await page.content()
    return _from_html(html, page.url)


def scrape(url):
    url = url or BASE
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=60)
    return _from_html(r.text, str(r.url))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(target), ensure_ascii=False))
