# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: notino.es   (mismo parser multipais para fr/es/it/nl/cz/hu)
#
# PARSER MULTIPAIS de Notino. El dominio y el idioma se DEDUCEN DE LA URL, asi que
# el mismo fichero vale para notino.fr/.es/.it/.nl/.cz/.hu (y .pt, que ya tiene el
# suyo propio y no se toca).
#
# Medido el 2026-10-02 contra las 6 webs:
#   * La URL LIMPIA de categoria viene RENDERIZADA EN SERVIDOR (React SSR): httpx
#     plano devuelve 200 con las ~25-29 tarjetas completas. NO hace falta
#     FlareSolverr ni navegador.
#   * PERO solo con CABECERAS DE NAVEGADOR COMPLETAS. Con cabeceras minimas
#     (solo User-Agent) estos 6 dominios devuelven 403. Hacen falta Sec-Fetch-*,
#     sec-ch-ua*, Accept realista, Upgrade-Insecure-Requests y el Accept-Language
#     del pais (fr-FR / es-ES / it-IT / nl-NL / cs-CZ / hu-HU).
#   * MONEDA por pais (JSON-LD priceCurrency del propio listado):
#       fr/es/it/nl -> EUR (simbolo "€")
#       cz          -> CZK (simbolo "Kc")   ej. "249 Kc"
#       hu          -> HUF (simbolo "Ft")   ej. "12 000 Ft"  (separador de miles U+00A0)
#     El precio se emite TAL CUAL se muestra, con su simbolo, para que no se
#     confunda una corona o un forinto con un euro.
#   * PRECIO: la tarjeta muestra UN SOLO precio (el de venta). Medido sobre 8
#     categorias de promocion de los 6 paises: 0 tarjetas con `originalPrice`
#     (tachado) y ningun precio por unidad/100 ml dentro de la tarjeta -> no hay
#     riesgo de coger el tachado ni el precio/ml. El `unitPrice` y el
#     `originalPrice` existen en el estado JSON pero la web no los pinta en el
#     listado. Aun asi el precio se lee acotado a [data-testid='product-price'].
#   * El prefijo "de/desde/da/vanaf/od" ([data-testid='prefix-component']) marca
#     un precio "desde" (producto con varias variantes). Se conserva el numero.
#   * EAN: el nombre de fichero de la imagen del CDN es el GTIN del producto
#     (verificado contra "gtin13" del JSON-LD de las fichas). Solo se emite si
#     pasa el digito de control GS1 y no es prefijo restringido. NUNCA se emite asin.
#   * OJO (medido): en los productos AGRUPADOS (varias variantes/tamanos) el
#     precio de la tarjeta es el de la variante MAS BARATA y la imagen es de OTRA
#     variante -> el GTIN del nombre de fichero NO corresponde a ese precio
#     (ej. notino.it Clarins Double Serum Foundation: tarjeta 41,90 EUR con imagen
#     ...2767 y la ficha es ...2675 a 42,90 EUR). Esas tarjetas llevan
#     [data-testid='prefix-component'] ("de/desde/da/vanaf/od/-tol") y en el estado
#     JSON productVariants.count > 1. En ellas NO se emite EAN: se emitiria un
#     EAN que no es el del precio y provocaria matches falsos. En las tarjetas de
#     una sola variante (sin prefijo) EAN y precio SI coinciden con la ficha.
#   * LA TARJETA NO TIENE <h2>: el nombre es product-card-brand +
#     product-card-name + product-card-variant-name.
#   * PAGINACION: ?page=N se ignora (devuelve siempre la pagina 1). La real es
#     ?f={pagina}-{orden}-{idCategoria} y esas URLs dan 403 con
#     'cf-mitigated: challenge'. discover_listing_urls las devuelve igualmente por
#     si el navegador real del worker resuelve el reto; si no, cada categoria
#     aporta su primera pagina y el sitemap
#     /export/sitemap/sitemap_rest_<pais>.xml tiene 3.000-4.500 categorias.
import json
import re
import sys
import time
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

DOMINIO_DEF = "notino.es"
CDN = "https://cdn.notinoimg.com/list_2k/"
MAX_PAGINAS = 5

IDIOMAS = {
    "fr": "fr-FR,fr;q=0.9,en;q=0.8",
    "es": "es-ES,es;q=0.9,en;q=0.8",
    "it": "it-IT,it;q=0.9,en;q=0.8",
    "nl": "nl-NL,nl;q=0.9,en;q=0.8",
    "cz": "cs-CZ,cs;q=0.9,en;q=0.8",
    "hu": "hu-HU,hu;q=0.9,en;q=0.8",
    "pt": "pt-PT,pt;q=0.9,en;q=0.8",
    "de": "de-DE,de;q=0.9,en;q=0.8",
}
# Simbolo con el que la web muestra el precio en cada pais (para las fuentes
# JSON, donde el precio llega sin moneda).
MONEDAS = {
    "fr": "\u20ac", "es": "\u20ac", "it": "\u20ac", "nl": "\u20ac", "pt": "\u20ac",
    "cz": "K\u010d", "hu": "Ft",
}


# ------------------------------------------------------------------ utilidades
def _pais(url):
    host = (urlparse(url or "").netloc or "").lower()
    m = re.search(r"notino\.([a-z]{2,3})$", host)
    return m.group(1) if m else "fr"


def _base(url):
    p = urlparse(url or "")
    if p.scheme and p.netloc:
        return "%s://%s" % (p.scheme, p.netloc)
    return "https://www." + DOMINIO_DEF


def _headers(url):
    return {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
                  "image/webp,*/*;q=0.8",
        "Accept-Language": IDIOMAS.get(_pais(url), "en-US,en;q=0.9"),
        "Accept-Encoding": "gzip, deflate",
        "Upgrade-Insecure-Requests": "1",
        "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
    }


def _limpia(texto):
    return re.sub(r"\s+", " ", (texto or "").replace("\u00a0", " ")).strip()


def _txt(el):
    return _limpia(el.get_text(" ", strip=True)) if el else ""


# ------------------------------------------------------------------ EAN (GTIN)
_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24", "25", "26", "27", "28", "29")


def _gtin(valor):
    """Devuelve el GTIN utilizable o None. Misma regla que backend/app/ean_utils.py:
    digito de control GS1, UPC-12 -> GTIN-13, fuera prefijos restringidos."""
    c = "".join(ch for ch in str(valor or "") if ch.isdigit())
    if len(c) not in (8, 12, 13, 14) or set(c) == {"0"}:
        return None
    cuerpo = [int(x) for x in c[:-1]][::-1]
    suma = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(cuerpo))
    if (10 - suma % 10) % 10 != int(c[-1]):
        return None
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _RESTRINGIDOS:
        return None
    return c


def _ean_de_imagen(src):
    """El CDN de Notino nombra la imagen con el GTIN:
    /uriage/3661434005503_01-o__250103.jpg -> 3661434005503 (= gtin13 de la ficha)."""
    nombre = (src or "").split("?")[0].rsplit("/", 1)[-1]
    m = re.match(r"(\d{8,14})[_\-.]", nombre)
    return _gtin(m.group(1)) if m else None


def _img(el):
    if not el:
        return ""
    src = el.get("src") or el.get("data-src") or ""
    if not src:
        srcset = el.get("srcset") or el.get("srcSet") or ""
        if srcset:
            src = srcset.split(",")[-1].strip().split(" ")[0]
    if src.startswith("//"):
        src = "https:" + src
    return src


# ------------------------------------------------------------------- fuente 1: DOM
def _from_dom(soup, base_url):
    raiz = soup.select_one("#productListWrapper") or soup
    out = []
    for item in raiz.select("[data-testid='product-container']"):
        brand = _txt(item.select_one("[data-testid='product-card-brand']"))
        name = _txt(item.select_one("[data-testid='product-card-name']"))
        variant = _txt(item.select_one("[data-testid='product-card-variant-name']"))
        n = " ".join(x for x in (brand, name, variant) if x).strip()
        if not n:
            n = _txt(item.select_one("h2, h3"))
        # Precio acotado al bloque de precio (fuera promos tipo "-10% desde 10,00 €").
        zona = item.select_one("[data-testid='product-price']") or item
        precio = _txt(zona.select_one("[data-testid='price-component']"))
        moneda = _txt(zona.select_one("[data-testid='currency-component']")) \
            or MONEDAS.get(_pais(base_url), "")
        p = _limpia(precio + " " + moneda) if precio else ""
        a_el = item.select_one("a[href]")
        u = urljoin(base_url, a_el["href"]) if a_el and a_el.get("href") else base_url
        if not (n or p):
            continue
        imagen = _img(item.select_one("img"))
        rec = {"nombre": n, "precio": p, "imagen": imagen, "url": u}
        sku = item.get("data-product")
        if sku:
            rec["sku"] = sku
        # Precio "desde" -> producto agrupado: el EAN de la imagen es de otra
        # variante distinta a la del precio. No se emite.
        agrupado = item.select_one("[data-testid='prefix-component']") is not None
        ean = None if agrupado else _ean_de_imagen(imagen)
        if ean:
            rec["ean"] = ean
        out.append(rec)
    return out


# -------------------------------------------------- fuente 2: estado JSON embebido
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
    simbolo = MONEDAS.get(_pais(base_url), "")
    out = []
    for it in arr:
        if not isinstance(it, dict) or "name" not in it:
            continue
        n = " ".join(x for x in (it.get("brandName") or "", it.get("name") or "",
                                 it.get("subName") or "", it.get("annotation") or "") if x)
        pi = it.get("priceInformation") or {}
        precio = pi.get("price")          # precio de VENTA (originalPrice = tachado)
        img = it.get("imageUrl") or ""
        imagen = (CDN + img.lstrip("/")) if img else ""
        rec = {
            "nombre": _limpia(n),
            "precio": _limpia("%s %s" % (precio, simbolo)) if precio not in (None, "") else "",
            "imagen": imagen,
            "url": urljoin(base_url, it.get("url") or ""),
        }
        if it.get("productCode"):
            rec["sku"] = it["productCode"]
        nvar = (it.get("productVariants") or {}).get("count") or len(it.get("variants") or [])
        ean = _ean_de_imagen(imagen) if (nvar or 1) <= 1 else None
        if ean:
            rec["ean"] = ean
        if rec["nombre"] or rec["precio"]:
            out.append(rec)
    return out


# ------------------------------------------------------- fuente 3: JSON-LD del listado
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
                rec = {
                    "nombre": _limpia(n),
                    "precio": _limpia("%s %s" % (precio, offers.get("priceCurrency", "")))
                              if precio != "" else "",
                    "imagen": img,
                    "url": urljoin(base_url, offers.get("url") or prod.get("url") or ""),
                }
                # En el JSON-LD del listado no hay variantes, asi que solo se
                # acepta un gtin declarado explicitamente (nunca el de la imagen).
                ean = _gtin(prod.get("gtin13") or prod.get("gtin") or "")
                if ean:
                    rec["ean"] = ean
                out.append(rec)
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
    """Plantilla de la propia web: "pageUrl":"/perfumes/?f={pageNumber}-{sortOption}-55544"."""
    base = _base(cat_url)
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
            urls.append(urljoin(base, plantilla.replace("{pageNumber}", str(n))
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
            with httpx.Client(headers=_headers(url), follow_redirects=True,
                              timeout=30) as cli:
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
    url = sys.argv[1] if len(sys.argv) > 1 else "https://www." + DOMINIO_DEF + "/"
    print(json.dumps(scrape(url), ensure_ascii=False))
