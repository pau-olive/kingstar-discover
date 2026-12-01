# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: mielectro.es
"""mielectro.es — CMS propio (plataforma eldisser), NO es WooCommerce.

Copia por dominio del motor `_generico_tarjeta_css.py` (el generico no se toca).
Comprobado el 02/10/2026 en /lavadoras-5390076/ y /secadoras-5392076/:

- SCOPE `.enumProductosResult`: el megamenu de categorias trae tarjetas
  `.itemProducto` completas (con nombre e imagen) que NO son de la categoria;
  sin acotar se publicaban productos del menu.
- TARJETA `.itemProducto`.
- PRECIO `.mod-precio-mielectro` ("295" + `<span class="mod-superindice">€`).
  El tachado es `.mod-precio-anterior` (389 €) y el atributo
  `data-pvpanterior` del mismo bloque: ninguno de los dos se emite.
  `data-precio` SI coincide con el precio de venta, pero manda el texto
  visible (el atributo solo entra como respaldo).
- REGEX DE IMPORTE AMPLIADA respecto al generico: aqui los precios son
  ENTEROS con el simbolo detras ("295 €") y el `_PRICE_RE` del motor exige
  decimales o simbolo delante, asi que devolvia precio vacio. Es el unico
  cambio de motor de esta copia (y va en la copia, no en el generico).
- NOMBRE del atributo `data-nombre` (nombre completo con especificaciones);
  el `h3.nombre` solo trae "Lavadora Candy GD4105S".
- EAN del atributo `data-eandatalayer`, filtrado por digito de control GTIN,
  prefijo no restringido y prefijo de emisor real. `asin` NUNCA se emite.
- IMAGEN en `data-src` (lazyload); el primer `<img>` de la tarjeta es el logo
  de la marca, por eso la imagen se busca en `.imgInner img`.
- PAGINACION MUERTA: `?pagina=2`, `?p=2` y `?page=2` devuelven exactamente los
  mismos 12 productos que la pagina 1 (comprobado comparando las referencias),
  y `/2/` da 404. El "VER MAS PRODUCTOS" es AJAX sin URL navegable, asi que
  `discover_listing_urls` devuelve solo la categoria.
- Sin cuota de financiacion en el listado (el "/mes" solo aparece en el pie).
"""
import copy
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

CONFIG = {
    "base": "https://www.mielectro.es",
    "idioma": "es-ES,es;q=0.9",
    "scope": [
        ".enumProductosResult",
        ".enumProductos"
    ],
    "excluir": [
        ".subMenu",
        ".nav-p-li",
        ".modHtml"
    ],
    "item": ".itemProducto",
    "nombre": [
        "h3.nombre",
        ".nombre a"
    ],
    "nombre_attr": [
        [
            ".mod-precios-producto",
            "data-nombre"
        ]
    ],
    "precio": [
        ".mod-precio-mielectro",
        ".mod-precios-producto-centrar"
    ],
    "precio_attr": [
        [
            ".mod-precios-producto",
            "data-precio"
        ]
    ],
    "tachado": [
        ".mod-precio-anterior"
    ],
    "imagen": [
        ".imgInner img",
        ".colImg a.img img"
    ],
    "enlace": [
        ".nombre a[href]",
        ".colImg a[href]"
    ],
    "ean_attr": [
        [
            ".mod-precios-producto",
            "data-eandatalayer"
        ]
    ],
    "ean_url": "",
    "pagina_param": "pagina",
    "pagina_patron": "",
    "pagina_desde_href": False,
    "pagina_sel": [],
    "max_paginas": 1
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

# CAMBIO DE ESTA COPIA frente al generico (va en la copia, no en el generico):
# mielectro.es escribe el importe ENTERO con el simbolo DETRAS
# ("295" + <span class="mod-superindice">€</span> -> "295 €"), forma que el
# _PRICE_RE del motor no reconoce (exige decimales o el simbolo delante) y que
# dejaba el precio vacio en las 12 tarjetas de cada categoria. Y el punto es
# separador de MILES, no decimal: con la alternativa de decimal ingles del
# generico, "1.129 €" se leia como "1.12". Asi que el patron se reescribe
# exigiendo grupos de miles de 3 cifras y decimales solo con coma.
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
    if len(c) >= 13 and not _prefijo_emisor_real(c):
        return None
    if _parece_id_interno(c):
        return None
    return c


# Bandas de 3 digitos que NO son prefijo de emisor GS1 (distribucion
# restringida, cupones y tramos sin asignar) mas los rellenos secuenciales.
# Sin esto, radiopopular.pt (sku 1336013 -> 1336013000003) y e-stayon.com
# (1234567...) colaban codigos que SI pasan el digito de control.
# Bandas GS1 de 3 digitos que NO identifican un emisor: 020-029 y 200-299
# (distribucion restringida), 040-049 (uso interno), 050-059 / 980-989 /
# 990-999 (cupones y vales) y 140-199 (sin asignar).
_NO_EMISOR = ((20, 29), (40, 49), (50, 59), (140, 199), (200, 299),
              (980, 989), (990, 999))


def _prefijo_emisor_real(c):
    # OJO: las bandas ya estan en 3 digitos (020-029 son el prefijo "02").
    # Un primer intento las trataba como prefijos de 2 digitos y multiplicaba
    # por 10, lo que tumbaba Alemania (400) y Reino Unido (500-509).
    p = int(c[:3])
    return not any(lo <= p <= hi for lo, hi in _NO_EMISOR)


def _parece_id_interno(c):
    if len(set(c)) < 5:
        return True
    if c.endswith("0000"):
        return True
    if all(int(c[i + 1]) == (int(c[i]) + 1) % 10 for i in range(min(6, len(c) - 1))):
        return True
    return False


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


# ── OVERRIDE DE ESTA COPIA: el importe viene PARTIDO EN DOS ──────────────
# mielectro.es escribe el precio como entero + superindice, y el superindice
# unas veces lleva solo el simbolo ("295" + "€") y otras los CENTIMOS pegados
# al simbolo ("35" + "60€", el secador Remington a 35,60 €). Leyendo el texto
# plano salia "60 €" (mismo bug que el "583, €" de 0815.eu), asi que el
# importe se reconstruye juntando los dos trozos.
_CENT_RE = re.compile(r"^\s*(\d{1,2})\s*(?:€|EUR)?\s*$", re.I)
_ENTERO_RE = re.compile(r"\d{1,3}(?:[.\s\u00a0]\d{3})*")


def _precio_texto(item):                               # noqa: F811
    for sel in CONFIG["precio"]:
        el = item.select_one(sel)
        if el is None:
            continue
        node = copy.copy(el)
        for s in CONFIG["tachado"] + ["script", "style", "svg"]:
            for junk in node.select(s):
                junk.decompose()
        sup = node.select_one(".mod-superindice")
        centimos = ""
        if sup is not None:
            m = _CENT_RE.match(sup.get_text(" ", strip=True).replace("\u00a0", " "))
            if m:
                centimos = m.group(1)
            sup.decompose()
        txt = re.sub(r"\s+", " ",
                     node.get_text(" ", strip=True).replace("\u00a0", " ")).strip()
        # el simbolo se ha ido con el superindice, asi que aqui solo queda el
        # entero (con punto de miles): se lee tal cual, no con _PRICE_RE.
        m = _ENTERO_RE.search(txt)
        entero = m.group(0).replace(" ", "").replace("\u00a0", "") if m else ""
        if not entero:
            continue
        return f"{entero},{centimos} €" if centimos else f"{entero} €"
    return ""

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


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else CONFIG["base"]
    print(json.dumps(scrape(target), ensure_ascii=False))
