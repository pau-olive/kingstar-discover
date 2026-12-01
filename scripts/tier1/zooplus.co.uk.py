# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: zooplus.co.uk
#
# Grupo zooplus (zooplus.* y su marca de descuento bitiba.*). Misma aplicacion
# Next.js SSR en todos los paises: httpx con cabeceras de navegador completas
# devuelve el listado YA renderizado (48 productos/pagina). No hace falta
# navegador. El fichero no cablea dominio: host, idioma y pais se deducen de la
# URL que llega, asi que la misma receta sirve para zooplus.nl, bitiba.co.uk y
# bitiba.be.
#
# DOS FUENTES QUE SE FUSIONAN (clave = URL del producto con su activeVariant):
#   1) DOM: `[data-zta="product-card"]`. Manda en nombre y precio porque el
#      `title` del `[data-zta="product-info"]` trae el nombre CON la variante
#      ("Rocco Mealtime - Rund Hondenvoer Dubbelpak: 2 x 12 kg"), que es la
#      unidad que realmente se compra. El precio vigente es
#      `[data-zta="reducedPriceAmount"]` (lleva el simbolo: "€ 106,99" / "£42.49").
#   2) JSON-LD `@graph` con un nodo `Product` por tarjeta: de ahi sale el
#      `gtin13` (unica fuente de EAN; aparece en ~la mitad de los articulos) y
#      sirve de contraste del precio (`offers.priceSpecification` con
#      `priceType: SalePrice`).
#
# PRECIOS QUE SE DESCARTAN A PROPOSITO (trampas medidas en estas webs):
#   * `[data-zta="reducedPriceSuffix"]` -> PRECIO POR UNIDAD DE MEDIDA
#     ("€ 4,46 / kg"). Esta en TODOS los productos de zooplus/bitiba, asi que
#     leerlo por error falsearia el catalogo entero.
#   * `[data-zta="reducedPriceAutoshipmentPrice"]` -> precio de SOCIO
#     (suscripcion "autoship", € 101,64 frente a € 106,99). No es el precio al
#     que se vende sin alta.
#   * `[data-zta="reducedPriceRefPriceAmount"]` -> importe de referencia
#     ("individueel": lo que costarian las unidades por separado). Es el
#     tachado/comparativo, no el precio.
#   Contrastado DOM vs JSON-LD `SalePrice` en las categorias de prueba: los 48
#   importes coinciden al centimo, asi que se publica el del DOM (que es el que
#   ve el cliente, con su simbolo) y del JSON solo se toma el EAN.
#
# MONEDA: se emite TAL CUAL con su simbolo, sin convertir (zooplus.nl y
# bitiba.be en EUR, bitiba.co.uk en GBP). La conversion la hace
# app/moneda_utils.py al guardar.
#
# EAN: solo `gtin13` del JSON-LD y solo si pasa el filtro de
# backend/app/ean_utils.py (checksum GS1 + fuera prefijos restringidos). El
# `sku` ("799347.0") es un id interno de zooplus, NO es GTIN: nunca se emite.
# Nunca se emite `asin`.
#
# PAGINACION: `?p=N` (`<link rel="next">` / `[data-zta="paginationList"]`).
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")

# idioma por TLD: la tienda sirve textos y moneda segun el host, pero mandar el
# Accept-Language del pais evita redirecciones al selector de pais.
_LANG = {
    "nl": "nl-NL,nl;q=0.9,en;q=0.8",
    "be": "fr-BE,fr;q=0.9,nl-BE;q=0.8,nl;q=0.7",
    "co.uk": "en-GB,en;q=0.9",
    "uk": "en-GB,en;q=0.9",
    "de": "de-DE,de;q=0.9,en;q=0.8",
    "fr": "fr-FR,fr;q=0.9,en;q=0.8",
    "es": "es-ES,es;q=0.9,en;q=0.8",
    "it": "it-IT,it;q=0.9,en;q=0.8",
    "pl": "pl-PL,pl;q=0.9,en;q=0.8",
}


def _host(url):
    return urlsplit(url).netloc or "www.zooplus.nl"


def _base(url):
    p = urlsplit(url)
    return f"{p.scheme or 'https'}://{_host(url)}"


def _lang_for(url):
    h = _host(url).lower()
    for tld, lang in sorted(_LANG.items(), key=lambda kv: -len(kv[0])):
        if h.endswith("." + tld):
            return lang
    return "en-GB,en;q=0.9"


def _headers(url):
    return {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
                  "image/avif,image/webp,image/apng,*/*;q=0.8,"
                  "application/signed-exchange;v=b3;q=0.7",
        "Accept-Language": _lang_for(url),
        "Accept-Encoding": "gzip, deflate, br",
        "sec-ch-ua": '"Chromium";v="140", "Not=A?Brand";v="24", "Google Chrome";v="140"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
        "Priority": "u=0, i",
    }


# ── EAN (mismo criterio que backend/app/ean_utils.py) ─────────────────────

_PREFIJOS_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                          "25", "26", "27", "28", "29")


def _checksum_ok(c):
    if len(c) not in (8, 12, 13, 14):
        return False
    d = [int(x) for x in c]
    cuerpo = d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == d[-1]


def _ean(valor):
    c = "".join(ch for ch in str(valor or "") if ch.isdigit())
    if not c or len(c) not in (8, 12, 13, 14) or set(c) == {"0"}:
        return ""
    if not _checksum_ok(c):
        return ""
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _PREFIJOS_RESTRINGIDOS:
        return ""
    return c


# ── utilidades ────────────────────────────────────────────────────────────

_NUM = re.compile(r"\d[\d.\s ']*(?:[.,]\d{1,2})?")


def _txt(el):
    return el.get_text(" ", strip=True).replace(" ", " ").strip() if el else ""


def _num(texto):
    """Importe como float a partir del texto del precio ('€ 1.234,56' -> 1234.56)."""
    m = _NUM.search((texto or "").replace(" ", " "))
    if not m:
        return None
    s = m.group(0).strip().replace(" ", "").replace("'", "")
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") \
            else s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".") if len(s.split(",")[-1]) <= 2 else s.replace(",", "")
    else:
        partes = s.split(".")
        if len(partes) > 1 and len(partes[-1]) == 3:
            s = "".join(partes)
    try:
        return float(s)
    except ValueError:
        return None


def _clean_url(u):
    """Normaliza la URL para cruzar DOM y JSON-LD (mismo producto+variante)."""
    p = urlsplit(u)
    q = [(k, v) for k, v in parse_qsl(p.query) if k == "activeVariant"]
    return urlunsplit(("https", p.netloc.lower(), p.path.rstrip("/"),
                       urlencode(q), ""))


# ── JSON-LD: nodos Product del @graph ─────────────────────────────────────

def _jsonld_products(soup):
    """{url_normalizada: {'ean':…, 'precio':float|None, 'nombre':…, 'imagen':…}}"""
    fuera = {}
    for sc in soup.select('script[type="application/ld+json"]'):
        raw = sc.string or sc.get_text() or ""
        if "Product" not in raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        nodos = []
        if isinstance(data, dict):
            nodos = data.get("@graph") or [data]
        elif isinstance(data, list):
            nodos = data
        for n in nodos:
            if not isinstance(n, dict) or n.get("@type") != "Product":
                continue
            of = n.get("offers") or {}
            if isinstance(of, list):
                of = of[0] if of else {}
            url = of.get("url") or (n.get("@id") or "").split("#")[0]
            if not url:
                continue
            # SalePrice explicito; si no, offers.price. Nunca UnitPrice (€/kg).
            precio = None
            specs = of.get("priceSpecification") or []
            if isinstance(specs, dict):
                specs = [specs]
            for s in specs:
                if not isinstance(s, dict):
                    continue
                if str(s.get("priceType", "")).endswith("SalePrice"):
                    precio = _num(str(s.get("price")))
                    break
            if precio is None:
                precio = _num(str(of.get("price")))
            fuera[_clean_url(url)] = {
                "ean": _ean(n.get("gtin13") or n.get("gtin14") or n.get("gtin")),
                "precio": precio,
                "nombre": (n.get("name") or "").strip(),
                "imagen": n.get("image") if isinstance(n.get("image"), str) else "",
            }
    return fuera


# ── DOM: tarjetas del listado ─────────────────────────────────────────────

def _card_url(card, base_url):
    a = (card.select_one('[data-zta="product-info"][href]')
         or card.select_one('[data-zta="product-image-anchor"][href]')
         or card.select_one('[data-zta="variant-count-link"][href]')
         or card.select_one("a[href]"))
    if not a:
        return ""
    return urljoin(base_url, a.get("href") or "")


def _card_name(card):
    a = card.select_one('[data-zta="product-info"][title]')
    nombre = (a.get("title") or "").strip() if a else ""
    if nombre:
        return re.sub(r"\s+", " ", nombre)
    base = _txt(card.select_one('[data-zta="product-link"]')
                or card.select_one('[data-zta="product-title"]'))
    var = _txt(card.select_one('[data-zta="variant-desc"]'))
    return re.sub(r"\s+", " ", f"{base} {var}".strip())


def _card_price(card):
    """Precio vigente con su simbolo. Descarta €/kg, precio socio y referencia."""
    el = (card.select_one('[data-zta="reducedPriceAmount"]')
          or card.select_one(".z-product-price__amount"))
    if el is not None:
        p = _txt(el)
        if p and any(c.isdigit() for c in p):
            return re.sub(r"\s+", " ", p)
    # ultimo recurso: el price-wrap sin la nota del unitario ni el autoship
    wrap = card.select_one(".z-product-price__price-wrap")
    if wrap is not None:
        p = _txt(wrap)
        if p and any(c.isdigit() for c in p):
            return re.sub(r"\s+", " ", p)
    return ""


def _card_image(card):
    img = (card.select_one('[data-zta="product-slider-image"][src]')
           or card.select_one("img[src]"))
    src = ""
    if img is not None:
        src = (img.get("src") or img.get("data-src") or "").strip()
        if not src:
            ss = img.get("srcset") or ""
            if ss:
                src = ss.split(",")[0].strip().split(" ")[0]
    if src.startswith("//"):
        src = "https:" + src
    return src


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    base_url = base_url or ""
    ld = _jsonld_products(soup)
    out, vistos = [], set()

    cards = soup.select('[data-zta="product-card"]')
    for card in cards:
        url = _card_url(card, base_url)
        nombre = _card_name(card)
        precio = _card_price(card)
        if not (nombre and precio):
            continue
        clave = _clean_url(url) if url else nombre
        if clave in vistos:
            continue
        vistos.add(clave)
        extra = ld.get(_clean_url(url)) if url else None
        ean = ""
        if extra:
            ean = extra.get("ean") or ""
        prod = {"nombre": nombre, "precio": precio,
                "imagen": _card_image(card) or (extra or {}).get("imagen", ""),
                "url": url or base_url}
        if ean:
            prod["ean"] = ean
        out.append(prod)

    # Red de seguridad: si el DOM no trajo tarjetas (maquetacion nueva) pero el
    # JSON-LD si tiene Products, se publican desde el JSON-LD.
    if not out and ld:
        simbolo = "£" if ".co.uk" in _host(base_url) else "€"
        for url, d in ld.items():
            if not d.get("nombre") or d.get("precio") is None:
                continue
            p = {"nombre": d["nombre"],
                 "precio": f"{simbolo}{d['precio']:.2f}" if simbolo == "£"
                           else f"{d['precio']:.2f} €".replace(".", ","),
                 "imagen": d.get("imagen", ""), "url": url}
            if d.get("ean"):
                p["ean"] = d["ean"]
            out.append(p)
    return out


# ── contrato KSD ──────────────────────────────────────────────────────────

async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _listing_urls(html, cat_url or page.url)


def _listing_urls(html, cat_url):
    soup = BeautifulSoup(html, "lxml")
    urls, vistos = [], {cat_url.rstrip("/")}
    nxt = soup.select_one('link[rel="next"][href]')
    if nxt:
        u = urljoin(cat_url, nxt["href"])
        if u.rstrip("/") not in vistos:
            vistos.add(u.rstrip("/"))
            urls.append(u)
    for a in soup.select('[data-zta="paginationList"] a[href], '
                         '[data-zta="paginationListAnchor"][href], '
                         '[data-zta="paginationNext"][href]'):
        u = urljoin(cat_url, a.get("href") or "")
        if "p=" not in u:
            continue
        if u.rstrip("/") in vistos:
            continue
        vistos.add(u.rstrip("/"))
        urls.append(u)
    if not urls:
        p = urlsplit(cat_url)
        q = dict(parse_qsl(p.query))
        if "p" not in q:
            q["p"] = "2"
            urls.append(urlunsplit((p.scheme, p.netloc, p.path,
                                    urlencode(q), "")))
    return urls[:20]


def scrape(url):
    r = httpx.get(url, headers=_headers(url), follow_redirects=True, timeout=45)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "https://www.zooplus.nl/shop/honden/hondenvoer_droog/rocco"
    print(json.dumps(scrape(target), ensure_ascii=False))
