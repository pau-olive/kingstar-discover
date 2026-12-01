# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: expert.es
#
# Expert Espana (tiendas Expert). OJO: **NO comparte plataforma con
# expert-technomarkt.de**, que corre Magento 2 y se sirve con el generico
# `_generico_magento.py`. expert.es es un desarrollo propio sobre jQuery+UIkit:
# otras clases, otra paginacion y otra forma de imprimir el precio. El script
# hermano no sirve. (expert.de, por cierto, se descarto por servir el listado
# solo por JS; expert.es SI lo sirve en el HTML, verificado el 02/10/2026.)
#
# TARJETA: `div.uk-card.ex-item` (20-24 por pagina). Nombre en el `h3`, enlace a
# `/producto/<slug>`, imagen en `cdn.expert.es/thumbs/...`.
#
# PRECIO: del atributo **`data-precio`** del `span.gtag-precio` de la tarjeta.
# Es obligatorio leer el atributo y NO el texto: el importe esta partido en
# `<strong>€51<small>,90</small></strong>`, asi que el texto concatenado sale
# como "€51 ,90" (con un espacio delante de la coma) y en los importes redondos
# como "€135" sin decimales. Con `data-precio` ("51.90", "135.00") se recompone
# a "51,90 €" / "135,00 €". El `data-precio` coincide con el de la ficha
# (verificado abajo).
# Precios con IVA incluido (la ficha lo rotula "135€ IVA Inc."); no hay
# selector particular/empresa ni precios netos, ni precio de socio, ni cuota de
# financiacion en el listado, ni precio por unidad de medida.
# expert.es NO publica precio tachado ni porcentaje de descuento en el listado
# (comprobado en portada, /climatizacion-calefaccion y subcategorias: cero
# nodos `del`/`s`/"antes"/"-NN%"), asi que no hay tachado del que defenderse.
#
# VERIFICACION DE PRECIO (02/10/2026):
#   /producto/deshumidific-orbegoz-dh-1045 — listado data-precio 135.00 ->
#   "135,00 €"; ficha: "135€ IVA Inc." y "EAN: 8435568406605". Coincide.
#
# MONEDA: EUROS. Se emite con su simbolo y sin convertir.
#
# EAN: `data-codigo` del `span.gtag-precio` = EAN-13 del fabricante (44 de 44
# validos en las dos categorias medidas). Se filtra igualmente con el criterio
# de backend/app/ean_utils.py (checksum GS1, fuera todo ceros y fuera prefijos
# de circulacion restringida). Nunca se emite `asin`.
#
# PAGINACION: por RUTA, `/<ruta_categoria>/pag-N` (p.ej.
# /climatizacion-calefaccion/pag-2 … /pag-14). No hay querystring de pagina.
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.expert.es"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/avif,image/webp,image/apng,*/*;q=0.8,"
              "application/signed-exchange;v=b3;q=0.7",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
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

_PREFIJOS_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                          "25", "26", "27", "28", "29")


def _checksum_ok(c):
    if len(c) not in (8, 12, 13, 14):
        return False
    d = [int(x) for x in c]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(d[:-1][::-1]))
    return (10 - suma % 10) % 10 == d[-1]


def _ean(valor):
    c = "".join(ch for ch in str(valor or "") if ch.isdigit())
    if not c or len(c) not in (8, 12, 13, 14) or set(c) == {"0"}:
        return ""
    if not _checksum_ok(c):
        return ""
    if len(c) == 12:
        c = "0" + c
    return "" if c[:2] in _PREFIJOS_RESTRINGIDOS else c


def _precio(card):
    """'51,90 €' a partir del atributo data-precio (el texto viene partido)."""
    g = card.select_one("span.gtag-precio[data-precio]")
    if g is not None:
        bruto = (g.get("data-precio") or "").strip().replace(",", ".")
        try:
            f = float(bruto)
        except ValueError:
            f = 0.0
        if f > 0:
            return f"{f:.2f}".replace(".", ",") + " €"
    # fallback: recomponer el texto partido <strong>€51<small>,90</small></strong>
    el = card.select_one(".ex-product-price")
    if el is None:
        return ""
    txt = el.get_text("", strip=True).replace("\xa0", " ")
    m = re.search(r"(\d[\d.]*)\s*(?:,\s*(\d{1,2}))?", txt.replace("€", " "))
    if not m:
        return ""
    ent = re.sub(r"[^\d]", "", m.group(1))
    if not ent:
        return ""
    return f"{ent},{(m.group(2) or '00')[:2].ljust(2, '0')} €"


def _imagen(card):
    img = card.select_one(".ex-item-image img[src]") or card.select_one("img[src]")
    src = (img.get("src") or img.get("data-src") or "").strip() if img is not None else ""
    if src.startswith("//"):
        src = "https:" + src
    elif src and not src.startswith("http"):
        src = urljoin(BASE, src)
    # el placeholder del onerror no es una imagen de producto
    if "logotipo-expert.svg" in src:
        return ""
    return src


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    base_url = base_url or BASE
    out, vistos = [], set()
    for card in soup.select("div.uk-card.ex-item"):
        g = card.select_one("span.gtag-precio")
        h3 = card.select_one("h3")
        nombre = h3.get_text(" ", strip=True) if h3 is not None else ""
        if not nombre:
            img = card.select_one(".ex-item-image img[alt]")
            nombre = (img.get("alt") or "").strip() if img is not None else ""
        precio = _precio(card)
        a = (card.select_one('a[href*="/producto/"]')
             or card.select_one("a.uk-position-cover[href]")
             or card.select_one("a[href]"))
        url = urljoin(base_url, a.get("href") or "") if a is not None else base_url
        if not (nombre and precio) or url in vistos:
            continue
        vistos.add(url)
        p = {"nombre": re.sub(r"\s+", " ", nombre), "precio": precio,
             "imagen": _imagen(card), "url": url}
        ean = _ean(g.get("data-codigo") if g is not None else "")
        if ean:
            p["ean"] = ean
        out.append(p)
    return out


def _listing_urls(html, cat_url):
    """Paginas siguientes: la paginacion va en la ruta, `/pag-N`."""
    soup = BeautifulSoup(html, "lxml")
    cat_url = cat_url or BASE
    urls, vistos = [], {cat_url.rstrip("/")}
    for a in soup.select('a[href*="/pag-"]'):
        u = urljoin(cat_url, a.get("href") or "")
        if u.rstrip("/") in vistos:
            continue
        vistos.add(u.rstrip("/"))
        urls.append(u)
    if not urls:
        p = urlsplit(cat_url)
        ruta = p.path.rstrip("/")
        if not re.search(r"/pag-\d+$", ruta):
            urls.append(urlunsplit((p.scheme or "https", p.netloc,
                                    f"{ruta}/pag-2", "", "")))
    return urls[:30]


async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _listing_urls(html, cat_url or page.url)


def scrape(url):
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=45)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else f"{BASE}/climatizacion-calefaccion"
    print(json.dumps(scrape(u), ensure_ascii=False))
