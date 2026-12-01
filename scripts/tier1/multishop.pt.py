# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: multishop.pt
#
# multishop.pt es Shopify (tema con custom element <product-card>).
# Dos vías, mismas claves de salida:
#   1) API nativa de Shopify  /collections/<slug>/products.json?limit=250&page=N
#      → 250 productos por peticion (el DOM solo pinta 16/pagina), titulo completo,
#        precio de la variante y SKU del que sale el EAN-13 real.
#   2) DOM de respaldo: <product-card> acotado al contenedor del listado.
#        precio = .price__current span.money   (NUNCA .price__was, que es el tachado)
#        nombre = a.card-link                  (texto completo, sin truncar)
#        imagen = img.card__main-image src     (viene como //www.multishop.pt/... → https:)
import json
import re
import sys
from urllib.parse import quote, unquote, urljoin, urlparse, parse_qs

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.multishop.pt"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "pt-PT,pt;q=0.9",
}
JSON_LIMIT = 250
MAX_ITEMS = 250

# ---------------------------------------------------------------- EAN helpers
def _valid_ean13(code):
    """True solo si son 13 digitos y el digito de control cuadra."""
    if not code or len(code) != 13 or not code.isdigit():
        return False
    s = sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(code[:12]))
    return (10 - s % 10) % 10 == int(code[12])


def _find_ean(*texts):
    """Busca un EAN-13 valido en los textos dados (sku tipo MS-5600936037863,
    MS-REC-<ean>, o 'EAN: ...' en la descripcion). Si no valida, no se emite."""
    for t in texts:
        for cand in re.findall(r"\d{13}", str(t or "")):
            if _valid_ean13(cand):
                return cand
    return ""


# ------------------------------------------------------- Shopify products.json
def _collection_slug(url):
    """Slug de coleccion solo para URLs de listado (/collections/<slug>),
    no para fichas (/collections/<slug>/products/<handle>)."""
    try:
        path = urlparse(url).path.rstrip("/")
    except Exception:
        return ""
    m = re.fullmatch(r"/collections/([^/]+)", path)
    return unquote(m.group(1)) if m else ""


def _page_param(url):
    try:
        v = parse_qs(urlparse(url).query).get("page", ["1"])[0]
        return max(1, int(v))
    except Exception:
        return 1


def _pick_variant(variants):
    """Variante representativa: la mas barata de las disponibles; si ninguna
    esta disponible, la mas barata de todas."""
    def _f(v):
        try:
            return float(v.get("price") or 0)
        except Exception:
            return 0.0
    if not variants:
        return {}
    avail = [v for v in variants if v.get("available")]
    pool = avail or variants
    return min(pool, key=_f)


def _from_json(products, slug):
    out = []
    for p in products:
        nombre = (p.get("title") or "").strip()
        variants = p.get("variants") or []
        v = _pick_variant(variants)
        raw = v.get("price")
        precio = ""
        if raw not in (None, ""):
            try:
                precio = f"{float(raw):.2f} €"
            except Exception:
                precio = f"{raw} €"
        imgs = p.get("images") or []
        imagen = (imgs[0].get("src") if imgs and isinstance(imgs[0], dict) else "") or ""
        if imagen.startswith("//"):
            imagen = "https:" + imagen
        handle = p.get("handle") or ""
        if handle:
            h = quote(handle, safe="")
            u = f"{BASE}/collections/{quote(slug, safe='')}/products/{h}" if slug \
                else f"{BASE}/products/{h}"
        else:
            u = BASE
        ean = _find_ean(v.get("sku"), *[x.get("sku") for x in variants], p.get("body_html"))
        if nombre or precio:
            item = {"nombre": nombre, "precio": precio, "imagen": imagen, "url": u}
            if ean:
                item["ean"] = ean          # EAN-13 verificado; si no, no se emite
            out.append(item)
    return out[:MAX_ITEMS]


def _json_url(slug, page):
    return f"{BASE}/collections/{quote(slug, safe='')}/products.json?limit={JSON_LIMIT}&page={page}"


# ------------------------------------------------------------------ DOM parse
_SCOPES = ("[id*='collection-products']", ".product-grid", "main", "#MainContent")


def _scope(soup):
    """Acota al contenedor del listado para no colar carruseles de cross-sell
    (cart-promoted-products, product-compare, 'vistos recientemente')."""
    for sel in _SCOPES:
        node = soup.select_one(sel)
        if node and node.select("product-card"):
            return node
    return soup


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    root = _scope(soup)
    slug = _collection_slug(base_url)
    out = []
    for item in root.select("product-card"):
        a_el = item.select_one("a.card-link") or item.select_one("a.js-prod-link[href]") \
            or item.select_one("a[href]")
        nombre = a_el.get_text(strip=True) if a_el else ""
        if not nombre and a_el:
            nombre = (a_el.get("aria-label") or "").strip()

        # precio de venta: price__current. price__was es el tachado → se ignora.
        p_el = (item.select_one(".price__current span.money")
                or item.select_one(".price__sale span.money")
                or item.select_one(".price span.money"))
        if p_el is not None and p_el.find_parent(class_="price__was") is not None:
            p_el = None
        precio = p_el.get_text(strip=True) if p_el is not None else ""
        if not precio:
            el = item.select_one("strong.price__current, .price__current")
            precio = el.get_text(" ", strip=True) if el else ""

        img_el = item.select_one("img.card__main-image") or item.select_one("img")
        imagen = ""
        if img_el is not None:
            for attr in ("src", "data-src", "data-original"):
                cand = (img_el.get(attr) or "").strip()
                if cand and not cand.startswith("data:"):
                    imagen = cand
                    break
            if not imagen:
                srcset = (img_el.get("srcset") or "").strip()
                if srcset:
                    imagen = srcset.split(",")[0].strip().split(" ")[0]
        # el tema sirve las imagenes como //www.multishop.pt/cdn/... (sigue hoy)
        if imagen.startswith("//"):
            imagen = "https:" + imagen
        elif imagen:
            imagen = urljoin(BASE, imagen)

        href = (a_el.get("href") if a_el else "") or ""
        u = urljoin(base_url or BASE, href) if href else (base_url or BASE)

        if nombre or precio:
            out.append({"nombre": nombre, "precio": precio, "imagen": imagen,
                        "url": u, "_handle": unquote(href.rsplit("/products/", 1)[-1].split("?")[0])
                        if "/products/" in href else ""})
    # el listado no trae EAN: se rellena luego desde products.json, y si no
    # se puede validar el digito de control NO se emite nada inventado.
    return out, slug


def _strip_private(items):
    for it in items:
        it.pop("_handle", None)
    return items


# -------------------------------------------------------- puntos de entrada
async def extract_products(page):
    """Lo llama el worker de KSD sobre la pagina ya cargada."""
    html = await page.content()
    dom, slug = _parse(html, page.url)

    # Si es una coleccion, la API nativa da hasta 250 productos (el DOM, 16)
    # y el EAN-13 del SKU. Peticion same-origin desde la propia pagina.
    if slug:
        try:
            raw = await page.evaluate(
                """async (u) => { const r = await fetch(u, {headers: {'Accept': 'application/json'}});
                                  if (!r.ok) return null; return await r.text(); }""",
                _json_url(slug, _page_param(page.url)),
            )
            if raw:
                prods = (json.loads(raw) or {}).get("products") or []
                api = _from_json(prods, slug)
                if len(api) >= len(dom):
                    return api
                # menos que el DOM: usar el DOM pero pegarle el EAN por handle
                eans = {}
                for p in prods:
                    h = p.get("handle") or ""
                    e = _find_ean(*[v.get("sku") for v in (p.get("variants") or [])],
                                  p.get("body_html"))
                    if h and e:
                        eans[h] = e
                for it in dom:
                    e = eans.get(it.get("_handle") or "")
                    if e:
                        it["ean"] = e
        except Exception:
            pass
    return _strip_private(dom)


async def discover_listing_urls(page, cat_url):
    """Paginacion. Comprobado: ?page=2 devuelve productos distintos (no solapa
    con page=1), asi que la paginacion por querystring es real.
    extract_products() lee la coleccion por products.json (250 por pagina),
    asi que aqui se emiten tantas ?page=N como paginas de 250 hagan falta,
    estimadas a partir de la ultima pagina del paginador del DOM."""
    try:
        html = await page.content()
    except Exception:
        html = ""
    soup = BeautifulSoup(html, "lxml")
    nums = {1}
    for a in soup.select("a[href*='page=']"):
        m = re.search(r"[?&]page=(\d+)", a.get("href") or "")
        if m:
            nums.add(int(m.group(1)))
    last_dom_page = max(nums)
    per_dom_page = len(soup.select("product-card")) or 16
    total = last_dom_page * per_dom_page
    api_pages = max(1, min(20, -(-total // JSON_LIMIT)))
    base = (cat_url or page.url).split("?")[0]
    return [f"{base}?page={n}" for n in range(2, api_pages + 1)]


def scrape(url):
    """Para probar y para standalone: una sola peticion por URL."""
    slug = _collection_slug(url)
    if slug:
        try:
            r = httpx.get(_json_url(slug, _page_param(url)), headers=HEADERS,
                          follow_redirects=True, timeout=25)
            if r.status_code == 200:
                items = _from_json((r.json() or {}).get("products") or [], slug)
                if items:
                    return items
        except Exception:
            pass
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=25)
    dom, _ = _parse(r.text, url)
    return _strip_private(dom)


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/collections/informatica"
    print(json.dumps(scrape(u), ensure_ascii=False))
