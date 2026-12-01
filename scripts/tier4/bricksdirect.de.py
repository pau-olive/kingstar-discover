# requirements: httpx, beautifulsoup4, lxml
# tier: 4
# domain: bricksdirect.de
# sel_container: #js-product-list div.product-miniature.js-product-miniature
#
# bricksdirect.de es PrestaShop 1.7 (tema Alysum/aone) con URLs de categoria
# amigables SIN id: /de/<slug>  (p.ej. /de/lego-star-wars, /de/lego-city).
#
# OJO 1 — CONTENEDOR: `article.product-miniature` (lo que usaba el script del lote)
#   NO es el listado: solo casa con los bloques de PORTADA / CARRUSEL (novedades y
#   los slick-slide, con clones duplicados "slick-cloned"). En /de/lego-city
#   devolvia 6 productos de Harry Potter / Icons y NINGUNO de LEGO City.
#   El listado real son DIV: `#js-product-list div.product-miniature.js-product-miniature`
#   (12 por pagina).
#
# OJO 2 — PRECIO: dentro de .product-price-and-shipping van juntos
#   `span.price.product-price` (precio de VENTA) y `span.regular-price` (TACHADO).
#   Verificado en la ficha de LEGO 75528 Rey: 24,58 € Bruttopreis (venta) frente a
#   29,49 € tachado (-16,67%). Hay que leer span.price, nunca el contenedor.
#
# OJO 3 — IMAGEN: lazyload propio (`img.js-lazy`): `src` es un placeholder
#   (`data:image/svg+xml,...` o `/img/p/de-default-home_default.jpg`) y la URL real
#   vive en `data-original`.
#
# OJO 4 — EAN/ASIN: el listado NO trae EAN ni GTIN y el slug tampoco lo lleva
#   (/de/lego-75528-rey). El numero que sale en el nombre (75528) es la referencia
#   de set de LEGO y `data-id-product` es el id interno de la tienda: ninguno es un
#   EAN, asi que NO se emiten. El EAN13 real (5702015868204) solo esta en la ficha.
#
# OJO 5 — ANTI-BOT: SiteGround CDN responde 202 con `sg-captcha: challenge` y un
#   proof-of-work SHA1 (/.well-known/sgcaptcha/). _sg_solve() lo resuelve y guarda
#   la cookie `_I_`; con navegador (extract_products) lo resuelve el propio Chrome.
import base64
import hashlib
import json
import re
import sys
import time
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup

BASE = "https://bricksdirect.de"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
}
MAX_PAGES = 8
PLACEHOLDER = ("de-default", "default-home_default", "placeholder")


# --------------------------------------------------------------- utilidades
def _text(el):
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""


def _ldjson_names(soup):
    """{url_producto: nombre_completo} del ItemList de JSON-LD (nombre sin truncar)."""
    names = {}
    for sc in soup.select('script[type="application/ld+json"]'):
        raw = (sc.string or sc.get_text() or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        for block in (data if isinstance(data, list) else [data]):
            if not isinstance(block, dict) or block.get("@type") != "ItemList":
                continue
            for it in block.get("itemListElement") or []:
                if isinstance(it, dict) and it.get("url") and it.get("name"):
                    names[it["url"].split("?")[0].rstrip("/")] = str(it["name"]).strip()
    return names


def _image(item):
    img = item.select_one("img")
    if not img:
        return ""
    cands = [img.get("data-original"), img.get("data-src"), img.get("data-full-size-image-url")]
    srcset = img.get("srcset") or img.get("data-srcset") or ""
    if srcset:
        cands.append(srcset.split(",")[0].strip().split(" ")[0])
    cands.append(img.get("src"))
    for c in cands:
        c = (c or "").strip()
        if not c or c.startswith("data:"):
            continue
        if any(p in c for p in PLACEHOLDER):
            continue
        return urljoin(BASE, c)
    return ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    ld = _ldjson_names(soup)

    # Scope: SOLO el listado de la categoria. Los carruseles de portada /
    # cross-sell son <article class="product-miniature"> y quedan fuera.
    root = soup.select_one("#js-product-list") or soup.select_one("section#products")
    items = root.select("div.product-miniature.js-product-miniature") if root else []
    if not items:
        items = [i for i in soup.select("div.product-miniature.js-product-miniature")
                 if not i.find_parent(class_="slick-track")]

    out = []
    for item in items:
        a_el = (item.select_one("a.product-cover-link[href]")
                or item.select_one("h5.product-name a[href], .product-name a[href]")
                or item.select_one("a[href]"))
        u = urljoin(base_url or BASE, a_el["href"]) if a_el and a_el.get("href") else (base_url or BASE)
        key = u.split("?")[0].rstrip("/")

        n_el = item.select_one("h5.product-name a, .product-name a") or item.select_one(".product-name")
        img_el = item.select_one("img")
        nombre = ld.get(key, "")
        if not nombre and n_el is not None:
            nombre = (n_el.get("title") or "").strip() or _text(n_el)
        if not nombre and img_el is not None:
            nombre = (img_el.get("title") or img_el.get("alt") or "").strip()

        # precio de VENTA: span.price (el tachado es span.regular-price, aparte)
        p_el = (item.select_one(".first-prices span.price")
                or item.select_one("span.price.product-price")
                or item.select_one("span.price"))
        precio = _text(p_el).replace("\xa0", " ")

        if nombre and precio:
            out.append({"nombre": nombre, "precio": precio, "imagen": _image(item), "url": u})

    seen, uniq = set(), []
    for p in out:
        if p["url"] in seen:
            continue
        seen.add(p["url"])
        uniq.append(p)
    return uniq


def _next_pages(html, cat_url):
    """URLs ?page=N (N>=2) que publica la paginacion de PrestaShop."""
    soup = BeautifulSoup(html, "lxml")
    pages = {}
    for a in soup.select("nav.pagination a[href], .pagination a[href]"):
        href = urljoin(cat_url, a["href"])
        q = parse_qs(urlparse(href).query)
        try:
            n = int((q.get("page") or ["1"])[0])
        except ValueError:
            continue
        if n >= 2:
            pages.setdefault(n, href)
    return [pages[n] for n in sorted(pages)]


def _page_url(cat_url, n):
    parts = urlparse(cat_url)
    q = parse_qs(parts.query)
    q["page"] = [str(n)]
    return urlunparse(parts._replace(query=urlencode(q, doseq=True)))


# ------------------------------------------- anti-bot SiteGround (proof-of-work)
def _sg_counter_bytes(c):
    n = 1 if c <= 0xFF else 2 if c <= 0xFFFF else 3 if c <= 0xFFFFFF else 4
    return c.to_bytes(n, "big")


def _sg_solve(challenge, limit=60_000_000):
    """sol = base64(challenge + contador) tal que los <complejidad> bits altos
    del SHA1 del mensaje sean 0 (mismo algoritmo que el worker JS de SiteGround)."""
    t = challenge.encode()
    shift = 32 - int(challenge.split(":", 1)[0])
    c = 1
    while c < limit:
        msg = t + _sg_counter_bytes(c)
        if int.from_bytes(hashlib.sha1(msg).digest()[:4], "big") >> shift == 0:
            return base64.b64encode(msg).decode(), c
        c += 1
    raise RuntimeError("sg-captcha: sin solucion")


def _sg_pass(cli, url, body):
    """Resuelve el reto y deja la cookie _I_ en el cliente. True si lo logro."""
    m = re.search(r'content="0;(/\.well-known/sgcaptcha/\?[^"]+)"', body)
    if m:
        r = cli.get(urljoin(url, m.group(1).replace("&amp;", "&")))
        body = r.text
    ch = re.search(r'const sgchallenge="([^"]+)"', body)
    sub = re.search(r'const sgsubmit_url="([^"]+)"', body)
    if not (ch and sub):
        return False
    t0 = time.time()
    sol, hashes = _sg_solve(ch.group(1))
    ms = int((time.time() - t0) * 1000)
    su = urljoin(url, sub.group(1).replace("&amp;", "&"))
    su += ("&" if "?" in su else "?") + "sol=" + quote(sol, safe="") + f"&s={ms}:{hashes}"
    r = cli.get(su)
    # el html de exito fija la cookie _I_ por JavaScript: la ponemos a mano
    ck = re.search(r'document\.cookie="(_I_=[^";]+)', r.text)
    if ck:
        name, _, value = ck.group(1).partition("=")
        cli.cookies.set(name, value, domain="bricksdirect.de")
    return bool(ck or cli.cookies.get("_I_"))


def _get(cli, url, tries=3):
    for _ in range(tries):
        r = cli.get(url)
        blocked = (r.headers.get("sg-captcha") == "challenge"
                   or "sgcaptcha" in r.text[:600] or "sgchallenge" in r.text[:4000])
        if not blocked:
            r.raise_for_status()
            return r
        if not _sg_pass(cli, url, r.text):
            break
    r.raise_for_status()
    return r


# ---------------------------------- puntos de entrada del contrato KSD
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    urls, seen = [], set()
    for u in [cat_url] + _next_pages(html, cat_url):
        if u not in seen:
            seen.add(u)
            urls.append(u)
    return urls[:MAX_PAGES]


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as cli:
        r = _get(cli, url)
        prods = _parse(r.text, url)
        seen = {p["url"] for p in prods}
        siguientes = [u for u in _next_pages(r.text, url) if u != url][:MAX_PAGES - 1]
        for pu in siguientes:
            time.sleep(1.0)
            try:
                rp = _get(cli, pu)
            except Exception:
                break
            nuevos = [p for p in _parse(rp.text, pu) if p["url"] not in seen]
            if not nuevos:          # ?page=N ignorado -> no insistir
                break
            seen.update(p["url"] for p in nuevos)
            prods.extend(nuevos)
    return prods


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/de/lego-star-wars"
    print(json.dumps(scrape(u), ensure_ascii=False))
