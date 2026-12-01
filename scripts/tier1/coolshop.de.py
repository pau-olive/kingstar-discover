# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: coolshop.de   (fichero IDENTICO al de coolshop.co.uk: misma tienda, dos
#          paises; el idioma y la moneda salen del host de la URL)
"""coolshop.de / coolshop.co.uk — motor GENERICO de listados por selectores CSS
(CONFIG por tienda), el mismo que ya da servicio a ibs.it / moby-dick.it /
geekdo.pt... con la paginacion adaptada a la API interna de Coolshop.

Es LA MISMA tienda en dos paises (plataforma propia "cool-*", no es Shopware ni
Magento: el detector de huella la dejaba en "otra"). Un solo parser sirve para
las dos; el idioma y la MONEDA se deducen del host:

    coolshop.de    -> de-DE, EUR (€)      "€ 85"     = 85,00 €
    coolshop.co.uk -> en-GB, GBP (£)      "£ 24.99"  = 24,99 £

PRECIO (verificado en ficha): hay TRES clases y solo una es el precio de venta.
    .product__card-price--display   precio normal            <- venta
    .product__card-price--discount  precio rebajado          <- venta
    .product__card-price--guide     PVP tachado (mas alto)   <- NO
  Leer el contenedor .product__card-card-pricing a secas, o un
  [class*='price'] cualquiera, mezcla el rebajado con el tachado
  (p.ej. "€ 22 € 45"). Comprobado: /produkt/minecraft-keepsake-box-advent-
  calendar/23R7MA/ sale "€ 22 € 45" en el listado y la ficha dice
  price 22.00 EUR -> el bueno es el --discount.

SCOPE: #SEARCH_PRODUCT_LISTING. Fuera de ahi hay carruseles de recomendados y
  el menu de categorias con precios.

PAGINACION: ?page=N la IGNORA el servidor (devuelve siempre los 20 primeros:
  comprobado, solapan al 100%). La web carga mas con POST /api/search
  {path, size<=50, offset} que responde JSON con "results" = el MISMO HTML de
  las tarjetas, "count" = total. Eso es lo que usa `scrape`. NO se emiten URLs
  ?page=N (seria paginacion muerta).

EAN: el listado no lo trae (solo el sku interno, p.ej. 23R7MA). El gtin13 esta
  en la ficha, asi que NO se emite EAN desde el listado. Nunca se emite "asin".
"""
import copy
import json
import re
import sys
import time
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

CONFIG = {
    "base": "https://www.coolshop.de",
    "idioma": "de-DE,de;q=0.9,en;q=0.8",
    "scope": ["#SEARCH_PRODUCT_LISTING", "div.product__listing"],
    "excluir": [".swiper", ".cool-slider", "nav", "footer",
                "[data-cool-element='search-category-list']"],
    "item": "div.product__card",
    # el h3 del listado ya viene entero, pero el title del enlace es la
    # referencia (identico) y aguanta mejor un cambio de maquetado.
    "nombre_attr": [("a.product__card-link[title]", "title")],
    "nombre": ["h3.product__card-title", ".product__card-title"],
    # el ORDEN manda: si hay rebaja gana --discount; si no, --display.
    # --guide (el tachado) no se lee nunca.
    "precio": ["div.product__card-price--discount",
               "div.product__card-price--display"],
    "precio_attr": [],
    "tachado": ["div.product__card-price--guide", ".product__card-price--guide"],
    "imagen": ["img.product__card-image", "figure.product__card-cover img", "img"],
    "enlace": ["a.product__card-link[href]", "a[href]"],
    "ean_attr": [],
    "ean_url": "",
    "moneda": "€",
    "pagina_param": "page",
    "pagina_patron": "",
    "pagina_desde_href": False,
    "pagina_sel": [],
    "max_paginas": 1,          # la paginacion real va por POST /api/search
}

#: idioma + moneda por host (misma tienda, distintos paises).
PAISES = {
    "coolshop.de": ("de-DE,de;q=0.9,en;q=0.8", "€"),
    "coolshop.co.uk": ("en-GB,en;q=0.9", "£"),
}
API_SIZE = 48          # el servidor rechaza size > 50
API_MAX_LLAMADAS = 4   # ~200 productos por categoria, 1 peticion/segundo


def _config_por_host(url):
    """Fija base/idioma/moneda segun el dominio de la URL que toca."""
    host = (urlsplit(url).netloc or "").lower().lstrip(".")
    host = host[4:] if host.startswith("www.") else host
    idioma, moneda = PAISES.get(host, ("en-GB,en;q=0.9", "£"))
    CONFIG["base"] = f"https://www.{host}" if host else CONFIG["base"]
    CONFIG["idioma"] = idioma
    CONFIG["moneda"] = moneda
    return CONFIG["base"]


#: cabeceras de navegador completas (Sec-Fetch-* / sec-ch-ua*).
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
    "Accept-Encoding": "gzip, deflate, br",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "sec-ch-ua": '"Chromium";v="129", "Not=A?Brand";v="8", "Google Chrome";v="129"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Cache-Control": "max-age=0",
    "Connection": "keep-alive",
}

_PRICE_RE = re.compile(
    # 1o el formato ingles con MILES por coma y decimal por punto. Sin esta
    # alternativa delante, "£1,299.99" se leia "£1,29": la coma de miles se
    # tomaba por separador decimal -> error de x1000. Medido en tiendas
    # britanicas (£12,500.00 -> 12,50) y en dolares ($2,499.00 -> 2,49).
    #
    # El (?!\d) de cada alternativa con decimales evita el mismo error al
    # reves: sin el, "1.299EUR" casaba solo "1.29" (el \d{1,2} se quedaba
    # con dos de los tres digitos de los MILES) y un articulo de 1.299 EUR
    # entraba como 1,29. Medido 2026-10-04.
    #
    # La ultima alternativa admite el entero con la moneda DETRAS y sin
    # decimales, que es como se escribe el precio fuera de la zona euro:
    # "990 Ft", "34 190 Ft", "1 995 kr", "49 zl", "1 299 Kc". Antes no
    # casaba ninguna alternativa y el producto se descartaba por no tener
    # precio (regiojatek.hu devolvia 0 productos con el listado correcto).
    r"(?:€|EUR|CHF|\$|£)\s*\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?(?!\d)"
    r"|\d{1,3}(?:,\d{3})+\.\d{1,2}(?!\d)\s*(?:€|EUR|CHF|\$|£)?"
    r"|(?:€|EUR|CHF|\$|£)\s*\d[\d.\s ']*(?:,\d{1,2})?(?!\d)"
    r"|\d[\d.\s ']*,\d{1,2}(?!\d)\s*(?:€|EUR|CHF|\$|£)?"
    r"|\d[\d,\s ']*\.\d{1,2}(?!\d)\s*(?:€|EUR|CHF|\$|£)?"
    r"|\d{1,3}(?:[.,\s ']\d{3})*\s*(?:Ft|HUF|kr|SEK|NOK|DKK|z[\u0142l]|PLN|K[\u010dc]|CZK|RON|lei|€|EUR|CHF|\$|£)(?!\w)",
    re.I)
_TRUNCADO = re.compile(r"(?:…|\.\.\.)\s*$")
_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                 "25", "26", "27", "28", "29")


# ── EAN (mismas reglas que backend/app/ean_utils.py) ────────────────────────
def _gtin_ok(code):
    d = [int(x) for x in code]
    cuerpo = d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == d[-1]


def normalizar_ean(valor):
    """GTIN utilizable, o None. UPC-12 -> GTIN-13 con un cero delante."""
    c = re.sub(r"\D", "", str(valor or ""))
    if len(c) not in (8, 12, 13, 14) or set(c) == {"0"}:
        return None
    if not _gtin_ok(c):
        return None
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _RESTRINGIDOS:
        return None
    return c


# ── utilidades ──────────────────────────────────────────────────────────────
def _abs(url, base):
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    return urljoin(base or CONFIG["base"], url)


def _num(txt):
    m = _PRICE_RE.search(txt or "")
    if not m:
        return None
    raw = re.sub(r"[^\d.,]", "", m.group(0))
    if "," in raw and "." in raw:
        raw = raw.replace(".", "") if raw.rfind(",") > raw.rfind(".") else raw.replace(",", "")
    elif raw.count(".") == 1 and len(raw.split(".")[-1]) in (1, 2):
        pass
    elif "." in raw:
        raw = raw.replace(".", "")
    raw = raw.replace(",", ".")
    try:
        return float(raw)
    except ValueError:
        return None


def _fmt(v):
    """Respaldo cuando el precio solo existe como atributo numerico. El simbolo
    sale de CONFIG["moneda"]: emitir € en la tienda britanica (o £ en la
    alemana) falsearia el calculo de rentabilidad."""
    if CONFIG["moneda"] == "£":
        return f"£{v:,.2f}"
    s = f"{v:,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")
    return f"{s} {CONFIG['moneda']}"


def _attr_val(item, pares):
    """Primer valor no vacio de [(selector|None, atributo)]."""
    for sel, attr in pares:
        nodos = [item] if sel in (None, "", "self") else item.select(sel)
        for n in nodos:
            v = n.get(attr)
            if v is not None and str(v).strip():
                return str(v).strip()
    return ""


def _primero(item, selectores):
    for sel in selectores:
        el = item.select_one(sel)
        if el is not None:
            return el
    return None


# ── nombre / precio / imagen / ean ──────────────────────────────────────────
def _nombre(item, a_el):
    n = _attr_val(item, [(s, a) for s, a in CONFIG["nombre_attr"]])
    if n:
        return re.sub(r"\s+", " ", n).strip()
    cands = [item.select_one(s) for s in CONFIG["nombre"]] + [a_el]
    for el in cands:
        if el is None:
            continue
        texto = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
        titulo = re.sub(r"\s+", " ", (el.get("title") or el.get("alt") or "")).strip()
        if texto and not _TRUNCADO.search(texto):
            return texto
        if titulo:
            return titulo
        if texto:
            return texto
    return ""


def _precio_texto(item):
    """Texto del precio de VENTA, con el tachado eliminado antes de leerlo."""
    for sel in CONFIG["precio"]:
        el = item.select_one(sel)
        if el is None:
            continue
        node = copy.copy(el)
        for s in CONFIG["tachado"] + ["script", "style", "svg"]:
            for junk in node.select(s):
                junk.decompose()
        txt = node.get_text(" ", strip=True).replace(" ", " ")
        txt = re.sub(r"\s+", " ", txt).strip()
        m = _PRICE_RE.search(txt)
        if m:
            return re.sub(r"\s+", " ", m.group(0)).strip()
    return ""


def _precio(item):
    """Texto visible primero; el atributo numerico solo como respaldo."""
    visible = _precio_texto(item)
    attr = _attr_val(item, CONFIG["precio_attr"])
    attr_val = _num(attr) if attr else None
    if visible:
        return visible
    if attr_val is not None:
        return _fmt(attr_val)
    return ""


def _imagen(item, base):
    for sel in CONFIG["imagen"]:
        for img in item.select(sel):
            for attr in ("data-src", "data-original", "data-lazy",
                         "data-full-size-image-url", "data-image"):
                v = (img.get(attr) or "").strip()
                if v and not v.startswith("data:"):
                    return _abs(v, base)
            for attr in ("data-srcset", "srcset"):
                best, best_w = "", -1
                for part in (img.get(attr) or "").split(","):
                    bits = part.strip().split()
                    if not bits or bits[0].startswith("data:"):
                        continue
                    w = int(re.sub(r"\D", "", bits[-1]) or 0) if len(bits) > 1 else 0
                    if w > best_w:
                        best, best_w = bits[0], w
                if best:
                    return _abs(best, base)
            v = (img.get("src") or "").strip()
            if (v and not v.startswith("data:")
                    and not re.search(r"no-?img|placeholder|blank|spacer", v, re.I)):
                return _abs(v, base)
    return ""


def _ean(item, url):
    v = _attr_val(item, CONFIG["ean_attr"])
    ean = normalizar_ean(v) if v else None
    if ean:
        return ean
    if CONFIG["ean_url"]:
        m = re.search(CONFIG["ean_url"], url or "")
        if m:
            return normalizar_ean(m.group(1))
    return None


# ── parseo ──────────────────────────────────────────────────────────────────
def _items(soup):
    scopes = []
    for sel in CONFIG["scope"]:
        scopes.extend(soup.select(sel))
    if not scopes:
        scopes = [soup]
    fuera = set()
    for sel in CONFIG["excluir"]:
        for ex in soup.select(sel):
            fuera.update(id(x) for x in ex.select(CONFIG["item"]))
            fuera.add(id(ex))
    vistos, items = set(), []
    for sc in scopes:
        for it in sc.select(CONFIG["item"]):
            if id(it) in fuera or id(it) in vistos:
                continue
            vistos.add(id(it))
            items.append(it)
    return items


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    base = base_url or CONFIG["base"]
    out, claves = [], set()
    for item in _items(soup):
        a_el = _primero(item, CONFIG["enlace"])
        nombre = _nombre(item, a_el)
        precio = _precio(item)
        if not (nombre and precio):
            continue
        url = _abs(a_el.get("href") or "", base) if a_el is not None else base
        clave = url if url and url != base else nombre
        if clave in claves:
            continue
        claves.add(clave)
        prod = {"nombre": nombre, "precio": precio,
                "imagen": _imagen(item, base), "url": url or base}
        ean = _ean(item, url)
        if ean:
            prod["ean"] = ean          # sin `asin`: nunca se inventa
        out.append(prod)
    return out


def _page_url(cat_url, n):
    if CONFIG["pagina_patron"]:
        base = re.sub(r"-pag\d+(?=\.|$)", "", cat_url)
        base = re.sub(r"\.htm$", "", base)
        return CONFIG["pagina_patron"].format(base=base, n=n, url=cat_url)
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != CONFIG["pagina_param"]]
    q.append((CONFIG["pagina_param"], str(n)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def _page_urls(html, cat_url):
    soup = BeautifulSoup(html, "lxml")
    if CONFIG.get("pagina_desde_href"):
        urls = []
        for sel in CONFIG["pagina_sel"]:
            for a in soup.select(sel):
                href = (a.get("href") or "").strip()
                if not href or href.startswith("#"):
                    continue
                u = _abs(href, cat_url)
                if u != cat_url and u not in urls:
                    urls.append(u)
        return urls[: CONFIG["max_paginas"] - 1]
    nums = {1}
    param = CONFIG["pagina_param"] or "page"
    for sel in CONFIG["pagina_sel"]:
        for a in soup.select(sel):
            href = a.get("href") or ""
            for m in re.finditer(r"[?&]" + re.escape(param) + r"=(\d+)", href):
                nums.add(int(m.group(1)))
            m = re.search(r"-pag(\d+)(?:\.|$)", href)
            if m:
                nums.add(int(m.group(1)))
            txt = a.get_text(strip=True)
            if txt.isdigit():
                nums.add(int(txt))
    last = min(max(nums), CONFIG["max_paginas"])
    return [_page_url(cat_url, n) for n in range(2, last + 1)]


# ── API interna de Coolshop (lo que usa el boton "Mehr anzeigen") ───────────
def _headers(url=None, api=False):
    h = dict(HEADERS)
    h["Accept-Language"] = CONFIG["idioma"]
    if api:
        h["Accept"] = "*/*"
        h["X-Requested-With"] = "XMLHttpRequest"
        h["Sec-Fetch-Dest"] = "empty"
        h["Sec-Fetch-Mode"] = "cors"
        h["Sec-Fetch-Site"] = "same-origin"
        if url:
            h["Referer"] = url
    return h


def _api_path(cat_url):
    """"computer/bildschirme" a partir de /computer/bildschirme/."""
    ruta = (urlsplit(cat_url).path or "").strip("/")
    if not ruta or ruta.startswith(("produkt/", "product/", "s/", "_/")):
        return ""
    return ruta


def _api_page(cliente, cat_url, ruta, offset):
    """Una tanda de la API interna -> (productos, total). Lista vacia si falla:
    nunca se devuelve nada cacheado."""
    try:
        r = cliente.post(f"{CONFIG['base']}/api/search",
                         data={"path": ruta, "size": API_SIZE, "offset": offset},
                         headers=_headers(cat_url, api=True))
        if r.status_code != 200:
            return [], 0
        d = r.json()
    except Exception:
        return [], 0
    if not isinstance(d, dict):
        return [], 0
    return _parse(d.get("results") or "", cat_url), int(d.get("count") or 0)


def _subcategorias(html, cat_url):
    """URLs de listado que cuelgan de la categoria actual (el arbol lateral).
    Solo descendientes: ni padres ni hermanas."""
    soup = BeautifulSoup(html, "lxml")
    base_path = (urlsplit(cat_url).path or "/")
    urls = []
    for a in soup.select("a.cool-tree-view-item[href], "
                         "[data-cool-element='search-category-list'] a[href]"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith("#"):
            continue
        u = _abs(href, cat_url)
        path = urlsplit(u).path or "/"
        if path != base_path and path.startswith(base_path) and u not in urls:
            urls.append(u)
    return urls[:20]


# ── puntos de entrada del contrato KSD ──────────────────────────────────────
async def extract_products(page):
    _config_por_host(page.url)
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    """Coolshop IGNORA ?page=N (devuelve siempre la pagina 1), asi que no se
    emite ninguna: se amplia a lo ancho con las subcategorias del arbol."""
    cat_url = cat_url or page.url
    _config_por_host(cat_url)
    try:
        html = await page.content()
    except Exception:
        html = ""
    if not html:
        try:
            with httpx.Client(headers=_headers(cat_url), follow_redirects=True,
                              timeout=30) as c:
                html = c.get(cat_url).text
        except Exception:
            html = ""
    return [cat_url] + _subcategorias(html, cat_url)


def scrape(url):
    """Primera pagina del HTML del servidor (20 productos) + el resto por la
    API interna. Si algo falla se devuelve lo que haya, nunca cache."""
    _config_por_host(url)
    with httpx.Client(headers=_headers(url), follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        out = _parse(r.text, str(r.url))
        vistos = {p["url"] for p in out}
        ruta = _api_path(str(r.url))
        if not ruta:
            return out
        offset, total, llamadas = len(out), None, 0
        while llamadas < API_MAX_LLAMADAS:
            time.sleep(1.1)
            lote, count = _api_page(c, str(r.url), ruta, offset)
            llamadas += 1
            if total is None and count:
                total = count
            nuevos = [p for p in lote if p["url"] not in vistos]
            if not nuevos:
                break
            vistos.update(p["url"] for p in nuevos)
            out.extend(nuevos)
            offset += API_SIZE
            if total and offset >= total:
                break
    return out


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else CONFIG["base"]
    print(json.dumps(scrape(target), ensure_ascii=False))
