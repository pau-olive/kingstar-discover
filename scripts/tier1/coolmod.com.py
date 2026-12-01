# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: coolmod.com
"""coolmod.com — tienda espanola de informatica, CMS propio (Tailwind/Vue).

Copia del motor `tier1/_generico_tarjeta_css.py` (que NO se toca) con su
CONFIG. Medido el 2026-10-02 con httpx y cabeceras de navegador, sin proxy ni
navegador: 200 y listado servido en el HTML, 25 articulos por pagina.

La "senal debil" del barrido (3 importes) venia de haber mirado
`https://www.coolmod.com`, la **portada**. Las hojas reales son
`/tarjetas-graficas/`, `/perifericos/`, `/smartphones/`, `/sonido/`,
`/fabricante/<marca>/`, `/outlet/`...

## El importe esta en DOS nodos
`<span class="product_price int_price">1.799</span>` y
`<sup><span class="dec_price">95</span><span class="currency_symbol">€</span></sup>`.
Leido del texto corrido sale "1.79" (el regex de precio corta en el primer
separador): es el fallo de 0815.eu ("583, €") y fahrrad.de
(`€4.199<sup>00</sup>`). Por eso `precio_partes` apunta a los dos nodos y el
motor recompone **1.799,95 €**. Verificado contra la ficha del mismo articulo
(Asus TUF RTX 5080): la ficha tambien pone 1.799,95 €.

## Lo que hay al lado y NO es el precio
- `span.price-old-product` con `line-through` (2.199,95 €) -> el tachado;
- `div.badge.discount-section` ("Dto. 18 %") -> porcentaje;
- `data-itempricetaxexc="1818.14"` en el enlace, que es **mayor** que el
  precio real (1799.95): por eso los atributos de analitica no se usan ni
  como respaldo del precio.

## Cookie de entrada y paginacion
La web responde **307 a si misma** poniendo una cookie en la primera visita;
sin reenviarla se queda en bucle de redirecciones (medido con curl sin tarro
de cookies). `httpx.Client` la guarda sola, asi que el camino normal funciona.
La paginacion es `?pagina=N` — **`?page=N` lo ignora** y devuelve los mismos
25 articulos (comprobado por `data-code`: con `page=2` solapan 25 de 25, con
`pagina=2` solapan 0).

## EAN
Ni la tarjeta ni el JSON-LD `ItemList` publican GTIN (`data-code="PROD-037357"`
y `data-itemid="159199"` son referencias internas). El EAN real
(4711387856673, prefijo 471 = GS1 Taiwan) solo esta en la ficha. Desde el
listado **no se emite `ean`**. `asin` nunca.

Moneda: EUR (IVA incluido). Sin dato fresco -> lista vacia, nunca cache.
"""
import copy
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

CONFIG = {
    "base": "https://www.coolmod.com",
    "idioma": "es-ES,es;q=0.9",
    "scope": [],
    "excluir": [
        ".swiper",
        ".carousel",
        ".glide",
        ".slider",
        ".product-card-slider",
        "#app-related-products"
    ],
    "item": "article.product-card",
    "nombre": [
        "p.card-title a",
        ".card-title a"
    ],
    "nombre_attr": [
        [
            "a[data-itemname]",
            "data-itemname"
        ]
    ],
    "precio": [
        "div[data-price-type='sale']"
    ],
    "precio_attr": [],
    "tachado": [
        ".price-old-product",
        ".line-through",
        ".discount-section",
        ".badge",
        ".price-per-unit"
    ],
    "imagen": [
        "figure a img",
        "figure img",
        "img"
    ],
    "enlace": [
        "p.card-title a[href]",
        "figure a[href]",
        "a[href]"
    ],
    "ean_attr": [],
    "ean_url": "",
    "ean_imagen": False,
    "precio_partes": [
        "span.int_price",
        "span.dec_price"
    ],
    "precio_pegado": False,
    "moneda": "EUR",
    "pagina_param": "pagina",
    "pagina_patron": "",
    "pagina_desde_href": False,
    "pagina_sel": [
        ".pagination a[href]",
        "#app-pagination-category a[href]",
        "nav a[href*='pagina=']"
    ],
    "max_paginas": 5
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
# circulacion restringida (codigo interno de tienda) + prefijos de cupon
# 98/99, que tambien pasan el checksum (caso spar-toys.de)
_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                 "25", "26", "27", "28", "29", "98", "99")


# ── EAN (mismas reglas que backend/app/ean_utils.py) ────────────────────────
def _gtin_ok(code):
    d = [int(x) for x in code]
    cuerpo = d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == d[-1]


def normalizar_ean(valor):
    """GTIN utilizable, o None. UPC-12 -> GTIN-13 con un cero delante."""
    c = re.sub(r"\D", "", str(valor or ""))
    if len(c) not in (12, 13, 14) or set(c) == {"0"}:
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
    elif raw.count(".") > 1 and len(raw.rsplit(".", 1)[-1]) in (1, 2):
        # importe partido en nodos con millares: "1.299." + "00" -> 1299.00
        cab, _, cola = raw.rpartition(".")
        raw = cab.replace(".", "") + "." + cola
    elif "." in raw:
        raw = raw.replace(".", "")
    raw = raw.replace(",", ".")
    try:
        return float(raw)
    except ValueError:
        return None


_SIMBOLO = {"EUR": "€", "GBP": "£", "PLN": "zł", "CHF": "CHF", "USD": "$",
            "SEK": "kr", "DKK": "kr", "NOK": "kr", "CZK": "Kč"}


def _fmt(v):
    """Importe con el simbolo de la tienda. NUNCA se convierte de divisa:
    eso lo hace `app/moneda_utils.py` al guardar."""
    mon = CONFIG.get("moneda") or "EUR"
    sim = _SIMBOLO.get(mon, "€")
    if mon in ("GBP", "USD"):
        return f"{sim}{v:,.2f}"
    s = f"{v:,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")
    return f"{s} {sim}"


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
        pegado = bool(CONFIG.get("precio_pegado"))
        txt = node.get_text("" if pegado else " ", strip=True).replace("\xa0", " ")
        txt = re.sub(r"\s+", "" if pegado else " ", txt).strip()
        m = _PRICE_RE.search(txt)
        if m:
            bruto = re.sub(r"\s+", " ", m.group(0)).strip()
            if pegado:
                v = _num(bruto)
                return _fmt(v) if v is not None else ""
            return bruto
    return ""


def _precio_de_partes(item):
    """Importe repartido en dos nodos: entero y decimales.

    coolmod.com escribe `<span class="int_price">1.799</span>` y
    `<sup><span class="dec_price">95</span><span>€</span></sup>`. Leerlo del
    texto corrido daria "1.79" (el regex corta en el primer separador), que es
    el fallo de 0815.eu ("583, €") y fahrrad.de.
    """
    partes = CONFIG.get("precio_partes") or []
    if not partes:
        return ""
    ent = item.select_one(partes[0])
    if ent is None:
        return ""
    e = re.sub(r"\D", "", ent.get_text("", strip=True))
    if not e:
        return ""
    d = ""
    if len(partes) > 1 and partes[1]:
        dec = item.select_one(partes[1])
        if dec is not None:
            d = re.sub(r"\D", "", dec.get_text("", strip=True))[:2]
    try:
        return _fmt(float("%s.%s" % (e, (d or "0").ljust(2, "0"))))
    except ValueError:
        return ""


def _precio(item):
    """Texto visible primero; el atributo numerico solo como respaldo."""
    partido = _precio_de_partes(item)
    if partido:
        return partido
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
                    if re.search(r"no-?img|placeholder|blank|spacer", bits[0], re.I):
                        continue      # el srcset tambien sirve placeholders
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


def _ean_de_imagen(item):
    """EAN tomado del nombre del fichero de imagen del propio tile.

    Riesgo conocido (carethy): con variantes, el fichero puede ser el de OTRA
    variante. Solo se usa en tiendas donde cada articulo del listado es una
    referencia unica y se ha comprobado contra la ficha.
    """
    for sel in CONFIG["imagen"] + ["img"]:
        for img in item.select(sel):
            fuentes = [img.get("src") or "", img.get("data-src") or "",
                       img.get("srcset") or "", img.get("data-srcset") or ""]
            for f in fuentes:
                for trozo in re.split(r"[,\s]+", f):
                    nombre = trozo.rsplit("/", 1)[-1]
                    m = re.match(r"^(\d{8,14})(?:_|\.)", nombre)
                    if m:
                        ean = normalizar_ean(m.group(1))
                        if ean:
                            return ean
    return None


def _ean(item, url):
    if CONFIG.get("ean_imagen"):
        ean = _ean_de_imagen(item)
        if ean:
            return ean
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
            m = re.search(r"/page/(\d+)/?", href)     # WooCommerce: /page/2/
            if m:
                nums.add(int(m.group(1)))
            txt = a.get_text(strip=True)
            if txt.isdigit():
                nums.add(int(txt))
    # WooCommerce con scroll infinito esconde el paginador y solo deja
    # <link rel="next">: eso solo da la pagina 2. Si ademas hay un contador de
    # resultados ("Mostrando 1-36 de 7799"), se sabe que hay mas y se llega
    # hasta max_paginas.
    if soup.select_one("link[rel='next'], link[rel=next]") is not None:
        texto = soup.get_text(" ", strip=True)
        m = re.search(r"\b(?:de|of|von|di|sur)\s+([\d.,\s]{2,12})\s*"
                      r"(?:resultados?|results?|Ergebnisse|risultati|r.sultats|produtos?|productos?)",
                      texto, re.I)
        if m and int(re.sub(r"\D", "", m.group(1)) or 0) > len(soup.select(CONFIG["item"])):
            nums.add(CONFIG["max_paginas"])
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


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else CONFIG["base"]
    print(json.dumps(scrape(target), ensure_ascii=False))
