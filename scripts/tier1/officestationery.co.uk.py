# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: officestationery.co.uk
"""officestationery.co.uk - tienda propia (plantillas .NET/PHP mixtas), no
Magento: el detector la dejaba en "otra".

MONEDA: LIBRAS (£). Se emite con el simbolo y SIN convertir.

IVA - IMPORTANTE: la web sirve los DOS precios en el HTML y los conmuta por
CSS: `span.priceExVat` (sin IVA) y `span.priceIncVat` (con IVA). Se coge
SIEMPRE el `priceIncVat`: "Only £28.46 inc VAT / £23.72 exc VAT" -> 28,46 £.
No hace falta forzar ninguna vista.
TRAMPA: `span.rrp.priceIncVat` ("rrp £63.10") es el PVP tachado y tambien
lleva la clase priceIncVat; por eso el selector exige ADEMAS `.price`.

DOS maquetados de listado:
  - `ul.pictureList > li`       -> listado de categoria hoja (185 por pagina)
  - `ul.recommendedProducts > li` -> "top sellers" de las categorias madre,
     donde el precio viene partido en `<small>£</small>2<small>.65</small>`;
     `precio_fix` lo recompone a "£2.65".
NOMBRE: el primer `<p>` de la tarjeta (en pictureList lleva `<strong>`), que
viene entero. No se usa el `title` del enlace porque en recommendedProducts
es "Buy ... from Office Stationery".
PAGINACION: no hay; la categoria hoja sirve todo el listado de una vez.
EAN: solo hay codigo interno de articulo (`ProductCode`) -> NO se emite EAN.
Nunca se emite "asin".
"""
import copy
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode, unquote

import httpx
from bs4 import BeautifulSoup

CONFIG = {
    'base': 'https://www.officestationery.co.uk',
    'idioma': 'en-GB,en;q=0.9',
    'moneda': '£',
    'moneda_pre': True,
    'scope': ['ul.pictureList', 'ul.recommendedProducts'],
    'excluir': ['footer', '#mainNav'],
    'item': 'li',
    'nombre': ['p > strong', 'p'],
    'precio': ['p.price span.priceIncVat', 'span.price.priceIncVat'],
    'precio_fix': [('(?<=\\d)\\s+(?=[.,]\\d)', ''), ('£\\s+', '£'), ('\\s*(?:inc|exc)\\s*VAT.*$', '')],
    'tachado': ['.rrp', '.saving'],
    'imagen': ['img.listImage', 'img'],
    'enlace': ['a[href]'],
    'pagina_param': '',
    'pagina_sel': [],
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
    # Se conservan Kč/Ft/zł/kr, que ya estaban en produccion: el bloque
    # corregido del generico los habia perdido y "1 299 Kč"/"2 999 Ft"
    # (simbolo sin decimales) dejaban de casar -> 0 productos en esas tiendas.
    r"(?:€|EUR|CHF|\$|£)\s*\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?"
    r"|\d{1,3}(?:,\d{3})+\.\d{1,2}\s*(?:€|EUR|CHF|\$|£)?"
    r"|(?:€|EUR|CHF|\$|£|Kč|Ft|zł|kr)\s*\d[\d.\s ']*(?:,\d{1,2})?"
    r"|\d[\d.\s ']*,\d{1,2}\s*(?:€|EUR|CHF|\$|£|Kč|Ft|zł|kr)?"
    r"|\d[\d,\s ']*\.\d{1,2}\s*(?:€|EUR|CHF|\$|£|Kč|Ft|zł|kr)?"
    r"|\d[\d.\s ']*\s*(?:Kč|Ft|zł|kr)",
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
#: "Buy <producto> from Office Stationery" → el envoltorio del title del enlace
_ENVOLTORIO_NOMBRE = re.compile(r"^\s*(?:buy|shop|comprar|acheter|kaufen)\s+", re.I)
_COLA_TIENDA = re.compile(r"\s+(?:from|de|von|chez)\s+[\w'&.\-]+(?:\s+[\w'&.\-]+){0,3}\s*$", re.I)


def _desenvuelve(txt):
    return _COLA_TIENDA.sub("", _ENVOLTORIO_NOMBRE.sub("", txt or "")).strip()


def _clave_nombre(s):
    return re.sub(r"[^0-9a-z]+", "", (s or "").lower())


def _nombre_entero(item, visible):
    """Nombre sin cortar. El texto visible del listado lo recorta el servidor
    con "..."; el entero esta en el alt de la foto y en el title del enlace.
    Se exige el mismo arranque que el visible: en pixelatoy.com el alt era el
    cortado y en ondisc.pt un alt valia literalmente "2"."""
    raiz = _clave_nombre(_TRUNCADO.sub("", visible or ""))
    cands = [_limpia(i.get("alt") or "") for i in item.select("img[alt]")]
    cands += [_desenvuelve(_limpia(a.get("title") or "")) for a in item.select("a[title]")]
    cands += [_desenvuelve(_limpia(item.get("title") or ""))]
    mejor = ""
    for c in cands:
        if not c or _TRUNCADO.search(c) or len(c) < 5:
            continue
        if raiz and not _clave_nombre(c).startswith(raiz[:14]):
            continue
        if len(c) > len(mejor):
            mejor = c
    return mejor


def _nombre(item, a_el):
    n = _limpia(_attr_val(item, CONFIG["nombre_attr"]) or "")
    if n and not _TRUNCADO.search(n):
        return n
    visible = n
    cands = [item.select_one(s) if s not in (None, "", "self") else item
             for s in CONFIG["nombre"]] + [a_el]
    for el in cands:
        if el is None:
            continue
        texto = _limpia(el.get_text(" ", strip=True))
        titulo = _limpia(el.get("title") or el.get("alt") or "")
        if texto and not _TRUNCADO.search(texto):
            return texto
        if not visible:
            visible = texto or titulo
    entero = _nombre_entero(item, visible)
    if entero and len(entero) > len(visible or ""):
        return entero
    if visible:
        return visible
    for el in cands:
        if el is None:
            continue
        titulo = _desenvuelve(_limpia(el.get("title") or el.get("alt") or ""))
        if titulo:
            return titulo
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
            # OJO: el patron de placeholders NO puede llevar "blank" a secas.
            # officestationery vende papel de la marca "Blank" y la foto real es
            # .../blank-a4-white-70gsm-copier-paper-pack-of-2500-...-image-0.jpg:
            # con "blank" suelto se descartaba la foto buena y el producto salia
            # sin imagen. Solo es placeholder si el fichero se LLAMA blank.*
            # (blank.gif / blank.png), igual que en el generico (IMG_BAD "blank.").
            if (v and not v.startswith("data:")
                    and not re.search(r"no-?img|no-pic|placeholder|blank\.(?:gif|png|jpe?g|webp|svg)"
                                      r"|spacer|1x1\.", v, re.I)):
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


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else CONFIG["base"]
    print(json.dumps(scrape(target), ensure_ascii=False))
