# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: schuettewelt.de
"""Scraper GENERICO de listados por selectores CSS, para tiendas sin plataforma
conocida (ni Shopware, ni WooCommerce, ni PrestaShop estandar).

La idea: TODO lo que cambia entre tiendas esta en `CONFIG`; el motor (_parse,
precio, imagen, EAN, paginacion) es el mismo para todas. Cada copia por dominio
solo cambia ese diccionario.

Reglas del motor, todas sacadas de fallos reales de la auditoria:

- SCOPE: los productos se buscan SOLO dentro de `scope`. En ibs.it la pagina de
  categoria trae 66 productos del megamenu y 4 carruseles `.cc-slider` que no
  son del catalogo; sin acotar, el scraper devolvia promociones de la portada.
- PRECIO: gana el TEXTO VISIBLE del precio de venta, no el atributo numerico.
  Los atributos (`data-price`, `data-productprice`, `content`,
  `data-tracking-price`) se usan para CONTRASTAR y como respaldo si no hay
  texto: en 0815.eu el JSON del atributo decia 40,81 cuando la web cobraba
  45,67. Cuando texto y atributo discrepan se emite el texto y manda la web.
- TACHADO: se hace `decompose()` de los selectores de `tachado` ANTES de leer el
  texto, porque en moby-dick.it el precio rebajado y el PVP viven en el MISMO
  nodo (`<div class="prezzo sconto">106.89 € <span>147.56 €</span></div>`).
- NOMBRE: el texto del enlace; si viene cortado con '...' se usa el `title`.
- IMAGEN: `data-src`/`srcset` antes que `src`, que suele ser un placeholder
  (geekdo.pt sirve `no-img.png` en `src` y la buena en `data-src`).
- EAN: solo si pasa el digito de control GTIN y no es prefijo de circulacion
  restringida (02/04/20-29: codigo interno de tienda). `asin` NUNCA se emite.
- PAGINACION: `?<pagina_param>=N` o plantilla `pagina_patron`. Siempre hay que
  comprobar que la pagina 2 no solapa con la 1.

schuettewelt.de (ajuste 02/10/2026) — Spielzeug Schuette, CMS propio **Y42
(yanis42)**; el barrido la marco "otra" y acerto. Es tier 1: el HTML del listado
lo sirve el servidor.

La senal debil era la URL, y aqui hay **TRES niveles de hub** antes del listado:
/spielzeug/ (23 KB, solo `menu-button`), /spielzeug/schleich-cr/ (28 KB, solo
`kachel-img` = azulejos de subcategoria) y solo el TERCERO,
/spielzeug/schleich-dinosaurier-ct/ (57 KB), trae los 24 articulos. Lo mismo con
/spielzeug/puzzle-o/. Darla por "sin precios" mirando la portada o el primer
nivel es el fallo tipico.

- Listado en `#artikel_uebersicht`, tarjeta `.product-list-img`.
- PRECIO: el importe vive en un `<div>` **sin ninguna clase**, solo con estilos
  en linea (`color:#e94428;font-weight:bold`), asi que no hay selector CSS que
  valga: `_precio` se redefine abajo recorriendo los textos de la tarjeta de
  atras hacia delante y quedandose con el primero que sea un importe. Se
  descartan los que hablan de envio ("zzgl. 5,95 € Versandkosten"). El importe
  viene como `8,49&nbsp;&euro;` (espacio duro), que el regex del motor si casa.
- Precios BRUTOS: la ficha dice "inkl. gesetzl. MwSt." y aparte "zzgl. 5,95 €
  Versandkosten". Moneda EUR. Verificado en
  /spielzeug/schleich-dinosaurier-ct/schleich-15029-amargasaurus-146d.html:
  listado 8,49 € = ficha 8,49 €.
- No hay precio tachado en ninguna de las categorias probadas, ni en
  /spielzeug/angebote-37w/ (la de ofertas): un solo importe por tarjeta.
- Paginacion por RUTA: `.../page-2.html`. El motor generico NO la detecta
  (los enlaces del paginador son imagenes sin texto y el numero va en la ruta),
  asi que `_page_urls` se reescribe abajo leyendo la ruta "page-N.html".
- Sin EAN en el listado: la tarjeta solo pone la referencia del fabricante
  ("Schleich 15029"), que NO es un GTIN (aviso del coordinador para jugueterias).
  El EAN real (4059433363899) solo esta en la ficha.
"""
import copy
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

CONFIG = {
    "base": "https://www.schuettewelt.de",
    "idioma": "de-DE,de;q=0.9,en;q=0.8",
    "scope": [
        "#artikel_uebersicht"
    ],
    "excluir": [
        ".kachel-img",
        ".owl-carousel"
    ],
    "item": ".product-list-img",
    "nombre": [
        "p.product-title a",
        "p.product-title"
    ],
    "nombre_attr": [],
    "precio": [],
    "precio_attr": [],
    "tachado": [],
    "imagen": [
        "img"
    ],
    "enlace": [
        "p.product-title a[href]",
        "a[href]"
    ],
    "ean_attr": [],
    "ean_url": "",
    "pagina_param": "page",
    "pagina_patron": "{base}page-{n}.html",
    "pagina_desde_href": False,
    "pagina_sel": [
        "#y42_nav_nav a[href]"
    ],
    "max_paginas": 20
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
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
    s = f"{v:,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")
    return f"{s} €"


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


# ── puntos de entrada del contrato KSD ──────────────────────────────────────
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    try:
        html = await page.content()
    except Exception:
        html = ""
    if not html:
        with httpx.Client(headers=_headers(), follow_redirects=True, timeout=30) as c:
            html = c.get(cat_url).text
    return [cat_url] + _page_urls(html, cat_url or page.url)


def _headers():
    h = dict(HEADERS)
    h["Accept-Language"] = CONFIG["idioma"]
    return h


def scrape(url):
    with httpx.Client(headers=_headers(), follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


def scrape_all(url, max_paginas=None):
    tope = max_paginas or CONFIG["max_paginas"]
    with httpx.Client(headers=_headers(), follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        out = _parse(r.text, str(r.url))
        vistos = {p["url"] for p in out}
        for u in _page_urls(r.text, str(r.url))[: tope - 1]:
            rr = c.get(u)
            if rr.status_code != 200:
                break
            for p in _parse(rr.text, str(rr.url)):
                if p["url"] not in vistos:
                    vistos.add(p["url"])
                    out.append(p)
    return out



# ── ajuste schuettewelt: el precio no tiene clase, solo estilos en linea ────
_ENVIO = re.compile(r"versand|lieferkosten", re.I)


def _precio(item):
    """Importe de la tarjeta leyendo sus textos de atras hacia delante.

    El div del precio no tiene clase (`style="color:#e94428;..."`), asi que no
    hay selector posible. El ultimo texto con simbolo de moneda es el precio;
    se saltan los de gastos de envio por si el tema los metiera dentro.
    """
    for txt in reversed([t for t in item.stripped_strings]):
        if _ENVIO.search(txt):
            continue
        if not re.search(r"[€$£]|EUR", txt):
            continue
        m = _PRICE_RE.search(txt.replace("\xa0", " "))
        if m:
            return re.sub(r"\s+", " ", m.group(0)).strip()
    return ""



def _page_urls(html, cat_url):
    """Paginas 2..N del paginador Y42: `.../page-N.html`.

    El motor generico no las ve: los enlaces del paginador son IMAGENES
    (first.gif / next.gif) sin texto, y el numero va en la ruta, no en un
    `?page=`. Sin esto el scraper se queda siempre en la pagina 1 (fallo 5 de
    la auditoria). Comprobado en /spielzeug/schleich-dinosaurier-ct/: 2 paginas.
    """
    soup = BeautifulSoup(html, "lxml")
    nums = {1}
    for a in soup.select('#y42_nav_nav a[href], a[href*="page-"]'):
        m = re.search(r"/page-(\d+)\.html", a.get("href") or "")
        if m:
            nums.add(int(m.group(1)))
    last = min(max(nums), CONFIG["max_paginas"])
    base = re.sub(r"page-\d+\.html$", "", cat_url)
    if not base.endswith("/"):
        base += "/"
    return [f"{base}page-{n}.html" for n in range(2, last + 1)]


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else CONFIG["base"]
    print(json.dumps(scrape(target), ensure_ascii=False))
