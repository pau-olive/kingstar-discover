# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: mxwholesale.co.uk
"""mxwholesale.co.uk — mayorista britanico sobre Shopify, con precio PUBLICO.

Dos trampas, las dos verificadas el 02/10/2026:

1. **Precio neto por defecto.** La tarjeta del listado (`.grid-product__price`)
   y `products.json` dan el precio **sin IVA** (4,75). La propia web publica al
   lado el precio con IVA en el bloque de compra rapida de cada producto:
   `<div class="product-single__tax-line">£4.75 (ex. VAT) <strong>£5.70
   (inc. VAT)</strong></div>`, y en los articulos sin IVA
   `<strong>£8.95 (VAT-free)</strong>`. Es el mismo caso de nda-toys.com: se
   publica el de dentro del `<strong>` y nunca se calcula nada.
   El bloque vive en el modal de compra rapida, que NO esta dentro de la
   tarjeta: los dos cuelgan de un `.product-section[data-product-handle]`, asi
   que se cruzan por `handle` (48 tarjetas / 48 bloques en /pound-lines).

2. **Shopify Markets.** Desde IP española la tienda sirve el mercado ES en
   EUR (`Shopify.currency.active = EUR`, rate 1,1987) aunque cobra en libras.
   `?country=GB` en la URL NO basta: hay que fijar el mercado de la sesion con
   `POST /localization` (`country_code=GB`), con reintento ante 429. Aqui el
   POST SI funciona (devuelve GB/GBP rate 1.0) y a partir de ahi las lineas de
   IVA vienen en libras.

El precio se emite con su simbolo (£) y sin convertir: la conversion la hace
`app/moneda_utils.py` al guardar.

EAN: del `textarea[id^=VariantsJson-]` de la tarjeta (campo `barcode`). Puede
traer varios separados por coma: se coge el primero que sea GTIN valido, no
restringido, con prefijo de emisor real y que no parezca id interno.
`asin` NUNCA se emite.
"""
import json
import re
import sys
import time
from urllib.parse import urljoin, urlparse, urlunparse, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.mxwholesale.co.uk"
PAIS_FIJO = "GB"
MONEDA = "£"
MAX_PAGINAS = 20
ESPERAS_429 = (2.0, 5.0)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "sec-ch-ua": '"Chromium";v="130", "Google Chrome";v="130", "Not?A_Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

# ── EAN / GTIN (criterio de backend/app/ean_utils.py + prefijo de emisor) ──
_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24", "25", "26", "27",
                 "28", "29", "98", "99")
_LONGITUDES = (8, 12, 13, 14)
# Bandas de 3 digitos que NO son prefijo de emisor GS1: distribucion
# restringida, cupones y los tramos sin asignar. Sin esto, radiopopular.pt
# (sku 1336013 -> 1336013000003) y e-stayon.com (1234567...) colaban codigos
# que pasan el digito de control.
# Bandas GS1 de 3 digitos que NO identifican un emisor: 020-029 y 200-299
# (distribucion restringida), 040-049 (uso interno), 050-059 / 980-989 /
# 990-999 (cupones y vales) y 140-199 (sin asignar).
_NO_EMISOR = ((20, 29), (40, 49), (50, 59), (140, 199), (200, 299),
              (980, 989), (990, 999))


def _solo_digitos(valor):
    return "".join(c for c in str(valor or "") if c.isdigit())


def _checksum_valido(codigo):
    c = _solo_digitos(codigo)
    if len(c) not in _LONGITUDES:
        return False
    d = [int(x) for x in c]
    cuerpo = d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == d[-1]


def _prefijo_emisor_real(c):
    if len(c) < 3:
        return False
    # OJO: las bandas ya estan en 3 digitos (020-029 son el prefijo "02").
    # Un primer intento las trataba como prefijos de 2 digitos y multiplicaba
    # por 10, lo que tumbaba Alemania (400) y Reino Unido (500-509).
    p = int(c[:3])
    return not any(lo <= p <= hi for lo, hi in _NO_EMISOR)


def _parece_id_interno(c):
    """Rachas que son ids de tienda disfrazados de EAN."""
    if len(set(c)) < 5:
        return True
    if c.endswith("0000"):
        return True
    # relleno secuencial tipo 1234567890123
    if all(int(c[i + 1]) == (int(c[i]) + 1) % 10 for i in range(min(6, len(c) - 1))):
        return True
    return False


def normalizar_ean(valor):
    c = _solo_digitos(valor)
    if not c or len(c) not in _LONGITUDES or set(c) == {"0"}:
        return ""
    if not _checksum_valido(c):
        return ""
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _RESTRINGIDOS:
        return ""
    if len(c) >= 13 and not _prefijo_emisor_real(c):
        return ""
    if _parece_id_interno(c):
        return ""
    return c


def _ean_de_lista(valor):
    """El campo `barcode` trae a veces varios codigos separados por coma."""
    for trozo in re.split(r"[,;/\s]+", str(valor or "")):
        ean = normalizar_ean(trozo)
        if ean:
            return ean
    return ""


# ── precio ────────────────────────────────────────────────────────────────
_IMPORTE_RE = re.compile(r"(?:£|€|\$)\s*\d[\d.,]*|\d[\d.,]*\s*(?:£|€|\$)")


def _importe(texto):
    m = _IMPORTE_RE.search(re.sub(r"\s+", " ", texto or ""))
    return re.sub(r"\s+", "", m.group(0)) if m else ""


def _precio_con_iva(modal):
    """El importe CON IVA que publica la propia web.

    `<div class="product-single__tax-line">£4.75 (ex. VAT)
       <strong>£5.70 (inc. VAT)</strong></div>`
    y en los exentos `<strong>£8.95 (VAT-free)</strong>`.
    Si no hay linea de IVA no se emite nada: el precio de la tarjeta es NETO y
    publicarlo seria publicar un precio que la tienda no cobra.
    """
    linea = modal.select_one(".product-single__tax-line")
    if linea is None:
        return ""
    fuerte = linea.select_one("strong")
    if fuerte is not None:
        txt = fuerte.get_text(" ", strip=True)
        if re.search(r"inc\.?\s*VAT|VAT[-\s]*free", txt, re.I):
            return _importe(txt)
    # tema sin <strong>: se busca el trozo etiquetado "inc. VAT"
    txt = linea.get_text(" ", strip=True)
    m = re.search(r"((?:£|€|\$)\s*\d[\d.,]*)\s*\(\s*(?:inc\.?\s*VAT|VAT[-\s]*free)",
                  txt, re.I)
    return re.sub(r"\s+", "", m.group(1)) if m else ""


def _imagen(card):
    for img in card.select("img"):
        for attr in ("data-src", "data-srcset", "srcset", "src"):
            v = (img.get(attr) or "").strip()
            if not v or v.startswith("data:"):
                continue
            if attr in ("data-srcset", "srcset"):
                best, best_w = "", -1
                for part in v.split(","):
                    bits = part.strip().split()
                    if not bits:
                        continue
                    w = int(re.sub(r"\D", "", bits[-1]) or 0) if len(bits) > 1 else 0
                    if w > best_w:
                        best, best_w = bits[0], w
                v = best
            v = v.replace("{width}x", "1024x")
            if not v or re.search(r"no-image|placeholder|blank", v, re.I):
                continue
            return "https:" + v if v.startswith("//") else urljoin(BASE, v)
    return ""


def _ean_de_card(card):
    ta = card.select_one("textarea[id^=VariantsJson-]")
    if ta is None:
        return ""
    try:
        variantes = json.loads(ta.get_text() or "[]")
    except Exception:
        return ""
    for v in variantes if isinstance(variantes, list) else []:
        if isinstance(v, dict):
            ean = _ean_de_lista(v.get("barcode"))
            if ean:
                return ean
    return ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    secciones = soup.select(".product-section[data-product-handle]")
    tarjetas, modales = [], {}
    for sec in secciones:
        clases = sec.get("class") or []
        if "grid-product" in clases:
            tarjetas.append(sec)
        else:
            modales.setdefault(sec.get("data-product-handle"), sec)
    out, vistos = [], set()
    for card in tarjetas:
        handle = card.get("data-product-handle") or ""
        modal = modales.get(handle)
        if modal is None or handle in vistos:
            continue
        precio = _precio_con_iva(modal)
        t_el = card.select_one(".grid-product__title")
        nombre = re.sub(r"\s+", " ", t_el.get_text(" ", strip=True)) if t_el else ""
        if not nombre:
            a = card.select_one("a[href]")
            nombre = re.sub(r"\s+", " ", (a.get("title") or "")) if a else ""
        if not (nombre and precio):
            continue
        vistos.add(handle)
        url = urljoin(BASE, card.get("data-product-url") or ("/products/" + handle))
        prod = {"nombre": nombre, "precio": precio,
                "imagen": _imagen(card), "url": url}
        ean = _ean_de_card(card)
        if ean:
            prod["ean"] = ean
        out.append(prod)
    return out


# ── mercado GB fijado en la sesion ────────────────────────────────────────
def _con_pagina(url, n):
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query) if k != "page"]
    if n > 1:
        q.append(("page", str(n)))
    return urlunparse(p._replace(query=urlencode(q)))


def _fijar_mercado(cli, url):
    """(html, url_final) del listado servido en GB, o ("", "")."""
    destino = urlparse(url).path or "/"
    if urlparse(url).query:
        destino += "?" + urlparse(url).query
    r = None
    for intento in range(len(ESPERAS_429) + 1):
        try:
            r = cli.post(BASE + "/localization",
                         data={"_method": "put", "country_code": PAIS_FIJO,
                               "return_to": destino},
                         headers={**HEADERS,
                                  "Content-Type": "application/x-www-form-urlencoded",
                                  "Origin": BASE, "Referer": url})
        except Exception:
            return "", ""
        if r.status_code != 429:
            break
        if intento < len(ESPERAS_429):
            time.sleep(ESPERAS_429[intento])
    if r is None or r.status_code != 200:
        return "", ""
    if not re.search(r'Shopify\.country\s*=\s*"%s"' % PAIS_FIJO, r.text):
        return "", ""
    return r.text, str(r.url)


def _html_gb(cli, url):
    html, _final = _fijar_mercado(cli, url)
    if html:
        return html
    for intento in range(len(ESPERAS_429) + 1):
        r = cli.get(url, headers=HEADERS)
        if r.status_code != 429:
            break
        if intento < len(ESPERAS_429):
            time.sleep(ESPERAS_429[intento])
    if r.status_code != 200:
        return ""
    # sin mercado GB no se publica nada: seria EUR donde se cobran libras
    return r.text if re.search(r'Shopify\.country\s*=\s*"%s"' % PAIS_FIJO, r.text) else ""


# ── puntos de entrada del contrato KSD ────────────────────────────────────
async def extract_products(page):
    """Fase VERIFY/scrape. Se vuelve a pedir el listado con el mercado GB
    fijado desde la sesion del navegador; si no se consigue, lista vacia."""
    url = page.url
    html = ""
    try:
        destino = urlparse(url).path or "/"
        await page.context.request.post(
            BASE + "/localization",
            form={"_method": "put", "country_code": PAIS_FIJO,
                  "return_to": destino},
            headers={"Origin": BASE, "Referer": url})
        resp = await page.context.request.get(url, timeout=30000)
        if resp.status == 200:
            html = await resp.text()
    except Exception:
        html = ""
    if not html or not re.search(r'Shopify\.country\s*=\s*"%s"' % PAIS_FIJO, html):
        try:
            html = await page.content()
        except Exception:
            return []
        if not re.search(r'Shopify\.country\s*=\s*"%s"' % PAIS_FIJO, html):
            return []
    return _parse(html, url)


async def discover_listing_urls(page, cat_url):
    """Paginas del listado (?page=N). Se comprueba de verdad que la siguiente
    trae productos nuevos: hay temas que ignoran ?page= y repiten la 1."""
    urls = [cat_url]
    vistos = set()
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as cli:
        html = _html_gb(cli, _con_pagina(cat_url, 1))
        if not html:
            return urls
        vistos = {p["url"] for p in _parse(html, cat_url)}
        for n in range(2, MAX_PAGINAS + 1):
            u = _con_pagina(cat_url, n)
            time.sleep(1.0)
            r = cli.get(u, headers=HEADERS)
            if r.status_code != 200:
                break
            nuevos = {p["url"] for p in _parse(r.text, u)}
            if not nuevos or nuevos <= vistos:
                break
            vistos |= nuevos
            urls.append(u)
    return urls


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as cli:
        html = _html_gb(cli, url)
        return _parse(html, url) if html else []


def scrape_all(url, max_paginas=MAX_PAGINAS):
    out, vistos = [], set()
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as cli:
        html = _html_gb(cli, _con_pagina(url, 1))
        if not html:
            return []
        for p in _parse(html, url):
            if p["url"] not in vistos:
                vistos.add(p["url"])
                out.append(p)
        for n in range(2, max_paginas + 1):
            time.sleep(1.0)
            r = cli.get(_con_pagina(url, n), headers=HEADERS)
            if r.status_code != 200:
                break
            nuevos = [p for p in _parse(r.text, url) if p["url"] not in vistos]
            if not nuevos:
                break
            for p in nuevos:
                vistos.add(p["url"])
                out.append(p)
    return out


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/collections/pound-lines"
    print(json.dumps(scrape(target), ensure_ascii=False))
