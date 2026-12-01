# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: bricodepot.es
#
# Brico Depot Espana (Euro Depot) corre sobre Magento 2 con el listado filtrado
# por Plumrocket. httpx con cabeceras de navegador COMPLETAS da 200 (con el set
# recortado da 403: hacen falta sec-ch-ua + Sec-Fetch-* + Priority).
#
# FUENTE DEL DATO: el endpoint interno del propio listado
#   GET <url_categoria>?ajax_listing=1&_=<timestamp>
# que devuelve {"success":true,"html":{"products_list":"<html del listado>"}}.
# Es obligatorio porque las categorias de primer nivel (p.ej.
# /calefaccion-climatizacion) sirven el HTML con un `#skeleton-loader` vacio y
# CERO productos; las de segundo nivel (p.ej. /cocinas/electrodomesticos) si
# vienen renderizadas. El endpoint funciona en las dos y da 60 productos/pagina.
# `_parse` acepta indistintamente el JSON del endpoint o el HTML de la pagina
# (lo que ve `extract_products` cuando el worker ya la ha renderizado).
#
# SCOPE: `#product-list-container .product-item`. Hay 180 nodos
# `[data-product-id]` y 247 `[data-price]` por pagina pero solo 60 productos:
# cada tarjeta repite el id en 2 enlaces + el `.price-box`, y los bloques de
# precio se duplican dentro de un `<div style="display:none"><span class="old-price">`.
# Contar nodos sueltos multiplicaria los productos por 3.
#
# PRECIO QUE SE EMITE: `data-finalpriceamt` del PRIMER
# `.price-box .cart-hide-force` de la tarjeta = importe que se cobra por la
# unidad de venta. Se descartan a proposito:
#   * `.price-was` / `.price-was-hidden` / `.old-price` -> el tachado,
#   * `.price-save` ("Ahorra 30 €")                     -> el ahorro,
#   * `.price-bottom-text`                              -> ver abajo,
#   * `.offer-min-shipping-price`                        -> gastos de envio,
#   * `data-price` del `.cart-hide-force`, que en rebaja es el PRECIO VIEJO
#     (429049: data-price 159.000000 pero data-finalpriceamt 129) y
#     `data-was_pricing`, que en marketplace repite el precio sin ser tachado.
#   * el texto renderizado `.price-wrapper`, que parte el importe en dos spans
#     (entero + `.price-top`) y al concatenar daria "595 €" por 5,95 €.
#
# PRECIO POR UNIDAD DE MEDIDA (trampa critica de bricolaje): en suelos/azulejos
# el numero grande ES el €/m² y `.price-bottom-text` dice "Caja de 1.26 m² /
# 12,54 €". `data-finalpriceamt` trae el precio de la CAJA (12,54), que es lo
# que paga el cliente, no el 9,95 €/m². Idem con los envases multiunidad, donde
# `.price-bottom-text` dice "La unidad sale a:" (429065: envase 14,95 €,
# coeficiente 2). Nunca se lee `.price-bottom-text`.
#
# VERIFICACION DE PRECIO (02/10/2026), productos rebajados:
#   https://www.bricodepot.es/vitroceramica-de-3-fuegos-5059340994338
#     listado 129,00 € <-> ficha 129,00 € (tachado 159 €, "Ahorra 30 €")
#   https://www.bricodepot.es/estufa-de-lena-teide-prensa-stove-7427254848029
#     listado 299,00 € <-> ficha 299,00 € (tachado 359 €)
#   https://www.bricodepot.es/aire-acondicionado-ferroli-giada-s-12-8028693896658
#     listado 357,90 € <-> ficha 357,90 € (tachado 925 €)
#   Precios con IVA incluido (consumidor final); no hay selector particular/pro
#   sin iniciar sesion.
#   AVISO: en /suelos-revestimientos-pared/suelos-ceramicos el listado de la
#   tienda va por detras de la ficha para algun articulo (133388: listado 7,95
#   €/m² -> 10,02 €/caja, ficha 9,95 €/m² -> 12,54 €/caja, medido en la MISMA
#   sesion). Es desfase de cache del propio Brico Depot, no del script: emitimos
#   lo que publica el listado.
#
# PAGINACION: `?p=N`, 60 productos por pagina. Comprobado que p=1 y p=2 no
# comparten NI UN producto.
# EAN: `data-id` / `data-product-sku` del enlace (= SKU de Brico Depot, que en
# la mayoria de articulos ES el EAN-13 del fabricante). Se filtra con la logica
# de backend/app/ean_utils.py: checksum GS1 + fuera prefijos restringidos. Los
# SKU que no son GTIN (p.ej. "75aa48fe") y los `data-product-id` internos
# (499465) se descartan solos.
import json
import math
import re
import sys
import time
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.bricodepot.es"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
    "Accept-Language": "es-ES,es;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "Cache-Control": "max-age=0",
    "sec-ch-ua": '"Chromium";v="140", "Not=A?Brand";v="24", "Google Chrome";v="140"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Priority": "u=0, i",
}

_POR_PAGINA = 60
_MAX_DISCOVER_PAGES = 10
_BASURA_PRECIO = ("price-was", "price-was-hidden", "price-save",
                  "price-bottom-text", "old-price", "offer-wrapper",
                  "offer-price-description")

_PREFIJOS_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                          "25", "26", "27", "28", "29")


# ---------------------------------------------------------------- utilidades

def _fmt(amount):
    """339 -> '339,00 €'; 5.95 -> '5,95 €'. None/no numerico/<=0 -> ''."""
    try:
        value = float(str(amount).replace(",", "."))
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return f"{value:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".") + " €"


def _valid_gtin(raw):
    """GTIN-8/12/13/14 con checksum GS1 correcto y sin prefijo restringido."""
    s = re.sub(r"\D", "", str(raw or ""))
    if len(s) not in (8, 12, 13, 14) or set(s) == {"0"}:
        return ""
    digits = [int(c) for c in s]
    body = digits[:-1][::-1]
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(body))
    if (10 - total % 10) % 10 != digits[-1]:
        return ""
    if len(s) == 12:
        s = "0" + s
    if s[:2] in _PREFIJOS_RESTRINGIDOS:
        return ""
    return s


def _limpia(texto):
    # data-name viene con doble escape ("Cooke &amp;amp; Lewis")
    t = str(texto or "").replace("&amp;amp;", "&").replace("&amp;", "&")
    return re.sub(r"\s+", " ", t).strip()


def _listing_html(texto):
    """Acepta el JSON de ?ajax_listing=1 o el HTML de la pagina y devuelve HTML."""
    t = (texto or "").lstrip()
    if t.startswith("{"):
        try:
            data = json.loads(t)
        except ValueError:
            return texto
        bloque = (data.get("html") or {}) if isinstance(data, dict) else {}
        if isinstance(bloque, dict):
            return bloque.get("products_list") or bloque.get("product_list") or ""
        return ""
    return texto


# ------------------------------------------------------------------- parser

def _precio_tarjeta(card):
    """Precio de venta de la tarjeta: data-finalpriceamt del primer
    .cart-hide-force del .price-box (no del clon oculto de .old-price)."""
    box = card.select_one(".price-box") or card
    for junk in list(box.select(",".join("." + c for c in _BASURA_PRECIO))):
        junk.decompose()
    cf = box.select_one(".cart-hide-force[data-finalpriceamt]")
    if cf is not None:
        precio = _fmt(cf.get("data-finalpriceamt"))
        if precio:
            return precio
    # respaldo 1: el importe que el propio Magento publica en el contenedor
    amt = box.select_one("[data-price-amount]")
    if amt is not None:
        precio = _fmt(amt.get("data-price-amount"))
        if precio:
            return precio
    # respaldo 2: data-price del enlace de la tarjeta (ya es el final)
    a = card.select_one("a[data-product-id][data-price]")
    if a is not None:
        return _fmt(a.get("data-price"))
    return ""


def _parse(texto, base_url):
    html = _listing_html(texto)
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    scope = soup.select_one("#product-list-container")
    if scope is None or not scope.select(".product-item"):
        scope = soup
    out, vistos = [], set()
    for card in scope.select(".product-item"):
        a = card.select_one("a[data-product-id][href]")
        if a is None:
            continue
        url = urljoin(BASE, a.get("href") or "")
        if not url or url in vistos:
            continue

        h3 = card.select_one("h3.product-name") or card.select_one("h3")
        nombre = _limpia(h3.get_text(" ", strip=True)) if h3 else ""
        if not nombre:
            nombre = _limpia(a.get("data-name") or a.get("title"))

        precio = _precio_tarjeta(card)

        imagen = ""
        img = card.select_one(".product-image img") or card.select_one("img")
        if img is not None:
            imagen = (img.get("src") or img.get("data-src")
                      or img.get("data-original") or "")
            if not imagen:
                imagen = (img.get("srcset") or "").split(" ")[0]
        if imagen.startswith("//"):
            imagen = "https:" + imagen
        elif imagen:
            imagen = urljoin(BASE, imagen)

        if not (nombre and precio):
            continue
        vistos.add(url)
        item = {"nombre": nombre, "precio": precio, "imagen": imagen, "url": url}
        for clave in ("data-id", "data-product-sku"):
            ean = _valid_gtin(a.get(clave))
            if not ean:
                form = card.select_one("form[data-product-sku]")
                if form is not None and clave == "data-product-sku":
                    ean = _valid_gtin(form.get("data-product-sku"))
            if ean:
                item["ean"] = ean
                break
        out.append(item)
    return out


# --------------------------------------------------------------- paginacion

def _url_listado(cat_url, pagina=None):
    """URL del endpoint interno. Conserva el `?p=N` que ya traiga la URL
    (si no, scrape('...?p=2') devolveria la pagina 1 y la paginacion solaparia)."""
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k not in ("ajax_listing", "_")]
    if pagina is not None:
        q = [(k, v) for k, v in q if k != "p"]
        if int(pagina) > 1:
            q.append(("p", str(int(pagina))))
    q.append(("ajax_listing", "1"))
    q.append(("_", str(int(time.time() * 1000))))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def _url_pagina(cat_url, pagina):
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k not in ("p", "_", "ajax_listing")]
    q.append(("p", str(pagina)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def _total_productos(texto):
    html = _listing_html(texto)
    soup = BeautifulSoup(html or "", "lxml")
    el = soup.select_one("#toolbar-amount .toolbar-number") or soup.select_one("#toolbar-amount")
    if el is None:
        return 0
    m = re.search(r"\d[\d.\s]*", el.get_text(" ", strip=True))
    if not m:
        return 0
    try:
        return int(re.sub(r"\D", "", m.group(0)))
    except ValueError:
        return 0


def _page_urls(texto, cat_url):
    """`?p=N`. Comprobado que p=1 y p=2 no solapan."""
    total = _total_productos(texto)
    if total <= _POR_PAGINA:
        # respaldo: los enlaces de .pages
        soup = BeautifulSoup(_listing_html(texto) or "", "lxml")
        nums = {1}
        for a in soup.select(".pages a[href]"):
            for m in re.finditer(r"[?&]p=(\d+)", a.get("href") or ""):
                nums.add(int(m.group(1)))
        ultima = min(max(nums), _MAX_DISCOVER_PAGES)
    else:
        ultima = min(math.ceil(total / _POR_PAGINA), _MAX_DISCOVER_PAGES)
    return [_url_pagina(cat_url, n) for n in range(2, ultima + 1)]


# ------------------------------------------ puntos de entrada del contrato

async def extract_products(page):
    """Worker de KingStar: la pagina ya esta cargada (el skeleton ya relleno).
    NO cerrarla. Si el DOM sigue vacio se cae al endpoint interno."""
    html = await page.content()
    items = _parse(html, page.url)
    if items:
        return items
    try:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
            r = c.get(_url_listado(page.url))
            if r.status_code == 200:
                return _parse(r.text, page.url)
    except Exception:
        pass
    return []


async def discover_listing_urls(page, cat_url):
    url = cat_url or page.url
    try:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
            r = c.get(_url_listado(url))
            if r.status_code != 200:
                return []
            return _page_urls(r.text, url)
    except Exception:
        return []


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
        r = c.get(_url_listado(url))
        if r.status_code == 200:
            items = _parse(r.text, str(r.url))
            if items:
                return items
        r = c.get(url)
        if r.status_code != 200:
            return []
        return _parse(r.text, str(r.url))


def listing_urls(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
        r = c.get(_url_listado(url))
        r.raise_for_status()
        return _page_urls(r.text, url)


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/cocinas/electrodomesticos"
    print(json.dumps(scrape(target), ensure_ascii=False))
