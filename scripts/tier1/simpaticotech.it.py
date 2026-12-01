# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: simpaticotech.it
"""simpaticotech.it - tienda PHP propia (`lista.php` / `prodotto.php`), no
Magento: el detector la dejaba en "otra".

PRECIO: `.prezzo_lista` -> "€22 <span>,00</span>"; `precio_fix` lo recompone a
"22,00 €". Verificado en la ficha: "Prezzo Simpatico €22,00 (IVA inclusa)".
EUR, IVA incluido. En la FICHA aparece ademas "pagabile anche in 3 rate da
€7,33" (cuota de financiacion); en el listado no hay, y el selector esta
acotado al nodo del precio.

NOMBRE TRUNCADO: el listado corta el nombre en el servidor
("...Dell Latitude Series E5 - E6 P/N 0..."), y no hay `title`, `data-*` ni
JSON-LD con el nombre completo. Se recupera del `<title>` de la ficha solo
para los truncados, con una pausa de 0,4 s entre peticiones y un tope de 30
por pagina; si falla, se deja el nombre corto (nunca cache).
IMAGEN: va en `background-image: url(...)` de `.lista_prod_img`, no en un
`<img>` -> `imagen_style`.
PAGINACION: `&page=N` (enlace "lista.php?...&sort=1&page=2").
EAN: el listado no lo trae -> NO se emite. Nunca se emite "asin".
"""
import copy
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode, unquote

import httpx
from bs4 import BeautifulSoup

CONFIG = {
    'base': 'https://www.simpaticotech.it',
    'idioma': 'it-IT,it;q=0.9,en;q=0.8',
    'scope': [],
    'excluir': ['footer', 'nav', '.megamenu'],
    'item': 'div.prod-box',
    'nombre': ['.titolo_prod_lista a', '.titolo_prod_lista'],
    'precio': ['.prezzo_lista'],
    'precio_fix': [('^€\\s*(\\d[\\d.]*),(\\d{2})$', '\\1,\\2 €'), ('^€\\s*(\\d[\\d.]*)$', '\\1,00 €')],
    'tachado': [],
    'imagen': ['img'],
    'imagen_style': ['.lista_prod_img'],
    'enlace': ['.titolo_prod_lista a', 'a[href]'],
    'pagina_param': 'page',
    'pagina_sel': ["a[href*='page=']", '.pagination a[href]'],
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/avif,image/webp,*/*;q=0.8",
    "Accept-Encoding": "gzip, deflate",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none", "Sec-Fetch-User": "?1",
    "Sec-Ch-Ua": '"Chromium";v="129", "Not=A?Brand";v="8"',
    "Sec-Ch-Ua-Mobile": "?0", "Sec-Ch-Ua-Platform": '"Windows"',
}

_DEFAULTS = {
    "base": "", "idioma": "en-US,en;q=0.9", "moneda": "€", "moneda_pre": False,
    "scope": [], "excluir": [], "item": ".product",
    "nombre": [], "nombre_attr": [], "nombre_max": 0,
    "precio": [], "precio_attr": [], "precio_fix": [], "tachado": [],
    "precio_descarta_si": [],
    "imagen": ["img"], "imagen_attr": [], "imagen_style": [], "imagen_fix": [],
    "imagen_unwrap_param": "",
    "enlace": ["a[href]"], "enlace_attr": [],
    "ean_attr": [], "ean_url": "", "ean_no_prefijo_attr": [],
    "pagina_param": "page", "pagina_patron": "", "pagina_strip_re": r"-pag\d+(?=\.|$)",
    "pagina_desde_href": False,
    "pagina_sel": [".pagination a[href]", ".pager a[href]"],
    "max_paginas": 20,
}
for _k, _v in _DEFAULTS.items():
    CONFIG.setdefault(_k, copy.deepcopy(_v))

# Monedas: se acepta el simbolo tal cual aparece en la web y NO se convierte
# (app/moneda_utils.py hace la conversion a euros y necesita el simbolo).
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


# -- EAN (mismas reglas que backend/app/ean_utils.py) -----------------------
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
    if len(c) == 14 and c.startswith("0"):
        c = c[1:]
    if c[:2] in _RESTRINGIDOS:
        return None
    return c


# -- utilidades -------------------------------------------------------------
def _abs(url, base):
    if not url:
        return ""
    url = url.strip()
    if url.startswith("//"):
        return "https:" + url
    out = urljoin(base or CONFIG["base"], url)
    p = CONFIG["imagen_unwrap_param"]
    if p:
        q = dict(parse_qsl(urlsplit(out).query))
        if q.get(p, "").startswith(("http", "//")):
            out = unquote(q[p])
            if out.startswith("//"):
                out = "https:" + out
    return out


def _limpia(txt):
    return re.sub(r"\s+", " ", (txt or "").replace(" ", " ")).strip()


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
    raw = raw.replace(",", "") if raw.count(",") > 1 else raw.replace(",", ".")
    try:
        return float(raw)
    except ValueError:
        return None


def _fmt(v):
    s = f"{v:,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")
    return f"{CONFIG['moneda']}{s}" if CONFIG["moneda_pre"] else f"{s} {CONFIG['moneda']}"


def _attr_val(item, pares):
    """Primer valor no vacio de [(selector|None|'self', atributo)]."""
    for sel, attr in pares:
        nodos = [item] if sel in (None, "", "self") else item.select(sel)
        for n in nodos:
            v = n.get(attr)
            if v is not None and str(v).strip():
                return str(v).strip()
    return ""


def _primero(item, selectores):
    for sel in selectores:
        if sel in (None, "", "self"):
            return item
        el = item.select_one(sel)
        if el is not None:
            return el
    return None


# -- nombre / precio / imagen / ean -----------------------------------------
def _nombre(item, a_el):
    n = _attr_val(item, CONFIG["nombre_attr"])
    if n:
        return _limpia(n)
    cands = [item.select_one(s) if s not in (None, "", "self") else item
             for s in CONFIG["nombre"]] + [a_el]
    for el in cands:
        if el is None:
            continue
        texto = _limpia(el.get_text(" ", strip=True))
        titulo = _limpia(el.get("title") or el.get("alt") or "")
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
        el = item if sel in (None, "", "self") else item.select_one(sel)
        if el is None:
            continue
        node = copy.copy(el)
        for s in CONFIG["tachado"] + ["script", "style", "svg", "del", "s"]:
            for junk in node.select(s):
                junk.decompose()
        txt = _limpia(node.get_text(" ", strip=True))
        # "81 ,70 €" / "289 <sup>,99</sup>": el decimal llega separado del
        # entero porque van en nodos distintos. Se pegan ANTES de los fix.
        # "v.a. 6,99" / "Ab 9 €": precio escalonado o de la variante mas
        # barata. Si no se puede resolver el unitario se DESCARTA el producto
        # antes que emitir un precio falso.
        if any(re.search(pat, txt, re.I) for pat in CONFIG["precio_descarta_si"]):
            return ""
        txt = re.sub(r"(?<=\d)\s*([.,])\s*(?=\d)", r"\1", txt)
        for pat, repl in CONFIG["precio_fix"]:
            txt = re.sub(pat, repl, txt)
        m = _PRICE_RE.search(txt)
        if m:
            return _limpia(m.group(0))
    return ""


def _precio(item):
    """Texto visible primero; el atributo numerico solo como respaldo."""
    visible = _precio_texto(item)
    if visible:
        return visible
    attr = _attr_val(item, CONFIG["precio_attr"])
    attr_val = _num(attr) if attr else None
    if attr_val is not None:
        return _fmt(attr_val)
    return ""


def _img_fix(v):
    for pat, repl in CONFIG["imagen_fix"]:
        v = re.sub(pat, repl, v)
    return v


def _imagen(item, base):
    v = _attr_val(item, CONFIG["imagen_attr"])
    if v:
        return _abs(_img_fix(v), base)
    for sel in CONFIG["imagen_style"]:
        for n in item.select(sel):
            m = re.search(r"url\(['\"]?([^'\")]+)", n.get("style") or "")
            if m:
                return _abs(m.group(1), base)
    for sel in CONFIG["imagen"]:
        for img in item.select(sel):
            for attr in ("data-src", "data-original", "data-lazy",
                         "data-full-size-image-url", "data-image"):
                v = (img.get(attr) or "").strip()
                if v and not v.startswith("data:"):
                    return _abs(_img_fix(v), base)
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
                    return _abs(_img_fix(best), base)
            v = (img.get("src") or "").strip()
            if (v and not v.startswith("data:")
                    and not re.search(r"no-?img|no-pic|placeholder|blank|spacer|1x1\.", v, re.I)):
                return _abs(_img_fix(v), base)
    return ""


def _ean(item, url):
    # Rechaza los "EAN" fabricados a partir del id interno de la tienda
    # (radiopopular.pt: sku 1336013 -> gtin13 1336013000003, pasa el checksum).
    malos = [re.sub(r"\D", "", _attr_val(item, [p]))
             for p in CONFIG["ean_no_prefijo_attr"]]
    malos = [m for m in malos if m and len(m) >= 5]
    v = _attr_val(item, CONFIG["ean_attr"])
    if v:
        c = re.sub(r"\D", "", v)
        if any(c.startswith(m) and set(c[len(m):-1]) <= {"0"} for m in malos):
            v = ""
    ean = normalizar_ean(v) if v else None
    if ean:
        return ean
    if CONFIG["ean_url"]:
        m = re.search(CONFIG["ean_url"], url or "")
        if m:
            return normalizar_ean(m.group(1))
    return None


def _url_producto(item, a_el, base):
    v = _attr_val(item, CONFIG["enlace_attr"])
    if v:
        return _abs(v, base)
    if a_el is not None and a_el.get("href"):
        return _abs(a_el.get("href"), base)
    return ""


# -- parseo -----------------------------------------------------------------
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
        url = _url_producto(item, a_el, base) or base
        clave = url if url and url != base else nombre
        if clave in claves:
            continue
        claves.add(clave)
        prod = {"nombre": nombre, "precio": precio,
                "imagen": _imagen(item, base), "url": url}
        ean = _ean(item, url)
        if ean:
            prod["ean"] = ean          # sin `asin`: nunca se inventa
        out.append(prod)
    return out


def _page_url(cat_url, n):
    if CONFIG["pagina_patron"]:
        base = re.sub(CONFIG["pagina_strip_re"], "", cat_url)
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
    if not CONFIG["pagina_param"] and not CONFIG["pagina_patron"]:
        return []
    nums = {1}
    param = CONFIG["pagina_param"] or "page"
    for sel in CONFIG["pagina_sel"]:
        for a in soup.select(sel):
            href = a.get("href") or ""
            for m in re.finditer(r"[?&]" + re.escape(param) + r"=(\d+)", href):
                nums.add(int(m.group(1)))
            m = re.search(r"/(?:pg|pag|page|seite|strana)?-?(\d+)/?$", href)
            if m:
                nums.add(int(m.group(1)))
            d = a.get("data-page") or ""
            if str(d).isdigit():
                nums.add(int(d))
            txt = a.get_text(strip=True)
            if txt.isdigit():
                nums.add(int(txt))
    last = min(max(nums), CONFIG["max_paginas"])
    return [_page_url(cat_url, n) for n in range(2, last + 1)]


def _headers():
    h = dict(HEADERS)
    h["Accept-Language"] = CONFIG["idioma"]
    return h


# -- puntos de entrada del contrato KSD -------------------------------------
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = ""
    try:
        html = await page.content()
    except Exception:
        html = ""
    if not html:
        try:
            with httpx.Client(headers=_headers(), follow_redirects=True, timeout=30) as c:
                html = c.get(cat_url).text
        except Exception:
            return [cat_url]
    return [cat_url] + _page_urls(html, cat_url or page.url)


def scrape(url):
    with httpx.Client(headers=_headers(), follow_redirects=True, timeout=40) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


def scrape_all(url, max_paginas=None):
    tope = max_paginas or CONFIG["max_paginas"]
    with httpx.Client(headers=_headers(), follow_redirects=True, timeout=40) as c:
        r = c.get(url)
        r.raise_for_status()
        out = _parse(r.text, str(r.url))
        vistos = {p["url"] for p in out}
        for u in _page_urls(r.text, str(r.url))[: tope - 1]:
            rr = c.get(u)
            if rr.status_code != 200:
                break
            nuevos = 0
            for p in _parse(rr.text, str(rr.url)):
                if p["url"] not in vistos:
                    vistos.add(p["url"])
                    out.append(p)
                    nuevos += 1
            if not nuevos:
                break
    return out


_TOPE_FICHAS = 30
_EAN_TITULO = re.compile(r"[\[(](\d{12,14})[\])]")


def _titulo_ficha(texto):
    """Nombre entero + EAN a partir del <title> de la ficha."""
    import html as _html
    m = re.search(r"<title>(.*?)</title>", texto, re.S | re.I)
    if not m:
        return "", None
    t = _limpia(_html.unescape(m.group(1)))
    t = re.sub(r"\s*\|.*$", "", t)                  # "... | 14 giorni di prova"
    t = re.sub(r"^[^0-9A-Za-z\u00c0-\u024f]+", "", t)   # el "\u221a " de cabecera
    ean = None
    me = _EAN_TITULO.search(t)
    if me:
        ean = normalizar_ean(me.group(1))
        if ean:
            t = _limpia(_EAN_TITULO.sub("", t))
    return _limpia(t), ean


def _aplica_ficha(p, texto):
    t, ean = _titulo_ficha(texto)
    if t:
        p["nombre"] = t
    if ean:
        p["ean"] = ean


def scrape(url):                              # noqa: F811  (override del motor)
    import time
    with httpx.Client(headers=_headers(), follow_redirects=True, timeout=40) as c:
        r = c.get(url)
        r.raise_for_status()
        prods = _parse(r.text, str(r.url))
        for p in [x for x in prods if _TRUNCADO.search(x["nombre"])][:_TOPE_FICHAS]:
            try:
                rr = c.get(p["url"])
                if rr.status_code == 200:
                    _aplica_ficha(p, rr.text)
            except Exception:
                pass
            time.sleep(0.4)
    return prods


async def extract_products(page):             # noqa: F811  (override del motor)
    import asyncio
    html_doc = await page.content()
    prods = _parse(html_doc, page.url)
    pend = [p for p in prods if _TRUNCADO.search(p["nombre"])][:_TOPE_FICHAS]
    if pend:
        async with httpx.AsyncClient(headers=_headers(), follow_redirects=True,
                                     timeout=25) as c:
            for p in pend:
                try:
                    r = await c.get(p["url"])
                    if r.status_code == 200:
                        _aplica_ficha(p, r.text)
                except Exception:
                    pass
                await asyncio.sleep(0.4)
    return prods


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else CONFIG["base"]
    print(json.dumps(scrape(target), ensure_ascii=False))
