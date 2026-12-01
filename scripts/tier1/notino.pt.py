# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: notino.pt
#
# El listado de categoria de notino.pt viene RENDERIZADO EN SERVIDOR (React SSR):
# httpx plano devuelve 200 con las ~24-28 tarjetas completas. NO hace falta
# FlareSolverr ni navegador para la primera pagina de cada categoria.
# (La nota del plan "React SPA + Cloudflare Turnstile en categorias" no se cumple
#  para la URL limpia de categoria; solo para las URLs de paginacion, ver abajo.)
#
# Tres fuentes de datos, en orden de preferencia:
#   1. DOM: [data-testid='product-container'] (marca + nombre + variante, precio
#      + moneda tal como se muestran). OJO: NO hay <h2> en la tarjeta, el plan
#      de Open Profit se equivoca en ese selector.
#   2. Estado JSON embebido: "listing":{...,"products":[...]} — mismos productos
#      con productCode, precio numerico y numberOfPages.
#   3. JSON-LD @type CollectionPage -> mainEntity[] (@type Product).
#
# PAGINACION: el parametro ?page=N del plan NO funciona (la web lo ignora y
# devuelve la pagina 1). La web pagina con ?f={pagina}-{orden}-{idCategoria},
# plantilla que viene en el propio HTML ("pageUrl"). Esas URLs responden
# HTTP 403 con 'cf-mitigated: challenge' (Cloudflare Managed Challenge /
# Turnstile) tanto con httpx como con Chromium headless, con o sin cookies de
# sesion. discover_listing_urls las devuelve igualmente (unas pocas) por si el
# navegador real del worker resuelve el reto; si no, cada categoria aporta su
# primera pagina, y el sitemap tiene miles de categorias.
import json
import re
import sys
import time
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.notino.pt"
CDN = "https://cdn.notinoimg.com/list_2k/"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "pt-PT,pt;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}
MAX_PAGINAS = 5


def _txt(el):
    return el.get_text(strip=True) if el else ""


def _img(el):
    if not el:
        return ""
    src = el.get("src") or el.get("data-src") or ""
    if not src:
        srcset = el.get("srcset") or el.get("srcSet") or ""
        if srcset:
            src = srcset.split(",")[0].strip().split(" ")[0]
    if src.startswith("//"):
        src = "https:" + src
    return src


def _from_dom(soup, base_url):
    out = []
    for item in soup.select("[data-testid='product-container']"):
        brand = _txt(item.select_one("[data-testid='product-card-brand']"))
        name = _txt(item.select_one("[data-testid='product-card-name']"))
        variant = _txt(item.select_one("[data-testid='product-card-variant-name']"))
        n = " ".join(x for x in (brand, name, variant) if x).strip()
        if not n:
            n = _txt(item.select_one("h2, h3"))
        precio = _txt(item.select_one("[data-testid='price-component']"))
        moneda = _txt(item.select_one("[data-testid='currency-component']"))
        p = (precio + " " + moneda).strip() if precio else ""
        a_el = item.select_one("a[href]")
        u = urljoin(base_url, a_el["href"]) if a_el and a_el.get("href") else base_url
        if not (n or p):
            continue
        rec = {"nombre": n, "precio": p, "imagen": _img(item.select_one("img")), "url": u}
        sku = item.get("data-product")
        if sku:
            rec["sku"] = sku
        out.append(rec)
    return out


def _json_array(html, clave):
    """Devuelve el array JSON que sigue a `"clave":[` balanceando corchetes."""
    i = html.find('"%s":[' % clave)
    if i < 0:
        return None
    i = html.index("[", i)
    prof, j, en_str, esc = 0, i, False, False
    while j < len(html):
        c = html[j]
        if en_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                en_str = False
        elif c == '"':
            en_str = True
        elif c == "[":
            prof += 1
        elif c == "]":
            prof -= 1
            if prof == 0:
                try:
                    return json.loads(html[i:j + 1])
                except Exception:
                    return None
        j += 1
    return None


def _from_state(html, base_url):
    arr = _json_array(html, "products")
    if not isinstance(arr, list):
        return []
    out = []
    for it in arr:
        if not isinstance(it, dict) or "name" not in it:
            continue
        n = " ".join(x for x in (it.get("brandName") or "", it.get("name") or "",
                                 it.get("subName") or "", it.get("annotation") or "") if x)
        pi = it.get("priceInformation") or {}
        precio = pi.get("price")
        img = it.get("imageUrl") or ""
        rec = {
            "nombre": n.strip(),
            "precio": ("%s €" % precio) if precio not in (None, "") else "",
            "imagen": (CDN + img.lstrip("/")) if img else "",
            "url": urljoin(base_url, it.get("url") or ""),
        }
        if it.get("productCode"):
            rec["sku"] = it["productCode"]
        if rec["nombre"] or rec["precio"]:
            out.append(rec)
    return out


def _from_jsonld(soup, base_url):
    out = []
    for sc in soup.select("script[type='application/ld+json']"):
        raw = sc.string or sc.get_text() or ""
        try:
            data = json.loads(raw)
        except Exception:
            continue
        for block in (data if isinstance(data, list) else [data]):
            if not isinstance(block, dict):
                continue
            items = block.get("mainEntity") or block.get("itemListElement") or []
            if isinstance(items, dict):
                items = [items]
            for it in items:
                if not isinstance(it, dict):
                    continue
                prod = it.get("item") if it.get("@type") == "ListItem" else it
                if not isinstance(prod, dict) or prod.get("@type") != "Product":
                    continue
                offers = prod.get("offers") or {}
                if isinstance(offers, list):
                    offers = offers[0] if offers else {}
                precio = offers.get("price", "")
                img = prod.get("image") or ""
                if isinstance(img, list):
                    img = img[0] if img else ""
                n = " ".join(x for x in (prod.get("name") or "",
                                         prod.get("description") or "") if x)
                out.append({
                    "nombre": n.strip(),
                    "precio": ("%s %s" % (precio, offers.get("priceCurrency", ""))).strip()
                              if precio != "" else "",
                    "imagen": img,
                    "url": urljoin(base_url, offers.get("url") or prod.get("url") or ""),
                })
    return out


def _validos(lista):
    return [p for p in lista if p.get("nombre") and p.get("precio")]


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    mejor = _from_dom(soup, base_url)
    if len(_validos(mejor)) >= 3:
        return mejor
    for alt in (_from_state(html, base_url), _from_jsonld(soup, base_url)):
        if len(_validos(alt)) > len(_validos(mejor)):
            mejor = alt
    return mejor


def _urls_paginacion(html, cat_url):
    """Plantilla propia de la web: "pageUrl":"/perfumes/?f={pageNumber}-{sortOption}-55544"."""
    urls = []
    m = re.search(r'"pageUrl"\s*:\s*"([^"]*\{pageNumber\}[^"]*)"', html)
    if m:
        plantilla = m.group(1).replace("\\u002F", "/").replace("\\/", "/")
        orden = "1"
        mo = re.search(r'<link rel="next" href="[^"]*\?f=\d+-(\d+)-', html)
        if mo:
            orden = mo.group(1)
        total = 1
        mt = re.search(r'"numberOfPages"\s*:\s*(\d+)', html)
        if mt:
            total = int(mt.group(1))
        for n in range(2, min(total, MAX_PAGINAS) + 1):
            urls.append(urljoin(BASE, plantilla.replace("{pageNumber}", str(n))
                                               .replace("{sortOption}", orden)))
    if not urls:
        mn = re.search(r'<link rel="next" href="([^"]+)"', html)
        if mn:
            urls.append(urljoin(cat_url, mn.group(1)))
    return urls


# ---------------------------------------------------------------- contrato KSD
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _urls_paginacion(html, cat_url or page.url)


def _get(url, intentos=4):
    """Cloudflare suelta 403 (challenge) de forma esporadica; reintentar."""
    ultimo = None
    for i in range(intentos):
        try:
            with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as cli:
                r = cli.get(url)
            if r.status_code == 200:
                return r
            ultimo = httpx.HTTPStatusError(
                "HTTP %s (cf-mitigated=%s) en %s"
                % (r.status_code, r.headers.get("cf-mitigated"), url),
                request=r.request, response=r)
        except Exception as exc:
            ultimo = exc
        if i < intentos - 1:
            time.sleep(2.0 * (i + 1))
    raise ultimo


def scrape(url):
    r = _get(url)
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else BASE + "/perfumes/"
    print(json.dumps(scrape(url), ensure_ascii=False))
