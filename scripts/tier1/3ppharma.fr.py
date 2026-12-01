# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: 3ppharma.fr
# tecnica: HTML estatico (httpx basta, 200 sin anti-bot) + dataLayer embebido.
#
# Notas de la web (PrestaShop 1.7/8 con el modulo cdc_googletagmanager):
#  - EL PRECIO NO ESTA EN EL HTML DE LA TARJETA. El <div class="price-and-add-to-cart">
#    de cada article.product-miniature viene VACIO y lo rellena JavaScript, asi que
#    cualquier selector CSS (incluido el generico de PrestaShop) devuelve 0 productos.
#    El precio SI viaja en la pagina, en el objeto `let cdcDatalayer = {...};`:
#      ecommerce.items[] = {item_name, item_id, price (TTC), price_tax_exc, ...}
#    Se cruza item_id con el data-id-product de la tarjeta.
#  - PRECIO CON IVA: se emite `price` (7.47), que es el precio de venta con IVA;
#    `price_tax_exc` (6.23) es el mismo importe sin IVA al 20% y NO se usa.
#    Verificado en la ficha: /nettoyants-demaquillants/35140-...html -> "price":"7.47",
#    "price_tax_exc":"6.23", "price_ht":6.225. En un producto de /promotions
#    (85733) la ficha da "price":"4.49" y no existe ningun campo de precio sin
#    rebaja (ni reduction, ni price_without_reduction, ni regular-price en el
#    HTML): el `price` del dataLayer ya es el precio final rebajado.
#  - NOMBRE completo: el h3.product-title viene entero y, por si acaso, el
#    title del enlace y el item_name del dataLayer sirven de respaldo.
#  - EAN: cada tarjeta publica <span data-info="reference" itemprop="gtin"> con el
#    EAN-13 real (3522930003212 = Caudalie Eau de Raisin). Se emite SOLO si pasa
#    el digito de control GTIN. El slug tambien lo repite al final.
#    NUNCA se emite asin: el data-id-product (35140) es el id interno de
#    PrestaShop y provocaria matches falsos contra Amazon.
#  - IMAGEN: data-full-size-image-url (el src es la version "home_default").
#  - SCOPE: se acota a #js-product-list para no colar los carruseles de la
#    portada / cross-sell que usan la misma clase de tarjeta.
#  - PAGINACION: ?page=N FUNCIONA (pagina 1 y 2 de /1000-parapharmacie devuelven
#    12 ids disjuntos) pero la web NO pinta enlaces de paginacion en el HTML
#    (los crea JS), asi que no se puede leer el numero de paginas: se itera
#    ?page=N hasta que una pagina no aporta ids nuevos, con tope MAX_PAGES.
import json
import re
import sys
import time
from urllib.parse import urljoin, urlparse, parse_qs, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.7",
}
BASE = "https://www.3ppharma.fr"
MAX_PAGES = 4

_LONGITUDES_GTIN = (8, 12, 13, 14)
_PREFIJOS_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                          "25", "26", "27", "28", "29", "98", "99")
_EAN_SLUG_RE = re.compile(r"[-_/](\d{12,14})(?:\.html?|/?)$", re.I)


def _solo_digitos(v):
    return "".join(c for c in str(v or "") if c.isdigit())


def _checksum_gtin(c):
    """Digito de control GS1 (GTIN-8/12/13/14). Igual que backend/app/ean_utils.py."""
    if len(c) not in _LONGITUDES_GTIN:
        return False
    d = [int(x) for x in c]
    control, cuerpo = d[-1], d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == control


def _normalizar_ean(valor):
    c = _solo_digitos(valor)
    if not c or len(c) not in _LONGITUDES_GTIN or set(c) == {"0"}:
        return ""
    if not _checksum_gtin(c):
        return ""
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _PREFIJOS_RESTRINGIDOS:
        return ""
    return c


def _limpia(t):
    return re.sub(r"\s+", " ", str(t or "").replace(" ", " ")).strip()


def _datalayer(html):
    """{item_id: {"precio": "7.47 €", "nombre": "..."}} desde `let cdcDatalayer`."""
    out = {}
    for m in re.finditer(r"cdcDatalayer\s*=\s*(\{.*?\})\s*;", html, re.S):
        try:
            data = json.loads(m.group(1))
        except Exception:
            continue
        eco = data.get("ecommerce") or {}
        moneda = eco.get("currency") or "EUR"
        simbolo = "€" if moneda == "EUR" else moneda
        for it in eco.get("items") or []:
            if not isinstance(it, dict):
                continue
            pid = str(it.get("item_id") or "").strip()
            precio = str(it.get("price") or "").strip()
            if not pid or not precio:
                continue
            try:
                valor = float(precio.replace(",", "."))
            except ValueError:
                continue
            if valor <= 0:
                continue
            out[pid] = {"precio": "%.2f %s" % (valor, simbolo),
                        "nombre": _limpia(it.get("item_name"))}
    return out


def _cards(soup):
    """Tarjetas del listado, acotadas al contenedor de la categoria."""
    for sel in ("#js-product-list", "#js-product-list-wrapper", "section#products"):
        for scope in soup.select(sel):
            found = scope.select("article.product-miniature")
            if len(found) >= 2:
                return found
    return soup.select("article.product-miniature")


def _url(card, base_url):
    for sel in ("h3.product-title a[href]", "a.product-thumbnail[href]", "a[href]"):
        for a in card.select(sel):
            href = (a.get("href") or "").strip()
            if href and not href.startswith(("#", "javascript:")) and "/panier" not in href:
                return href if href.startswith("http") else urljoin(BASE + "/", href)
    return base_url


def _nombre(card, ld_nombre):
    el = card.select_one("h3.product-title a") or card.select_one("h3.product-title")
    nombre = _limpia(el.get_text(" ", strip=True)) if el else ""
    if not nombre or nombre.endswith(("...", "…")):
        a = card.select_one("h3.product-title a[title], a[title]")
        titulo = _limpia(a.get("title")) if a else ""
        for cand in (ld_nombre, titulo):
            if cand and len(cand) > len(nombre.rstrip("…. ")):
                nombre = cand
    return nombre


def _imagen(card):
    img = card.select_one("a.product-thumbnail img") or card.select_one("img")
    if img is None:
        return ""
    for attr in ("data-full-size-image-url", "data-src", "src"):
        v = (img.get(attr) or "").strip()
        if v and not v.startswith("data:"):
            return urljoin(BASE + "/", v)
    return ""


def _ean(card, url):
    for el in card.select("[itemprop='gtin'], [itemprop='gtin13'], [data-info='reference']"):
        e = _normalizar_ean(el.get("content") or el.get_text(strip=True))
        if e:
            return e
    m = _EAN_SLUG_RE.search(urlparse(url or "").path.lower())
    return _normalizar_ean(m.group(1)) if m else ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    precios = _datalayer(html)
    out, seen = [], set()
    for card in _cards(soup):
        pid = str(card.get("data-id-product") or "").strip()
        info = precios.get(pid) or {}
        precio = info.get("precio", "")
        u = _url(card, base_url)
        nombre = _nombre(card, info.get("nombre", ""))
        if not nombre or not precio or u in seen:
            continue
        seen.add(u)
        p = {"nombre": nombre, "precio": precio, "imagen": _imagen(card), "url": u}
        ean = _ean(card, u)
        if ean:
            p["ean"] = ean
        out.append(p)
    return out


def _page_url(cat_url, n):
    parts = urlparse(cat_url)
    q = parse_qs(parts.query)
    q["page"] = [str(n)]
    return urlunparse(parts._replace(query=urlencode(q, doseq=True)))


# ------------------------------------------- puntos de entrada del contrato KSD

async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url or BASE)


async def discover_listing_urls(page, cat_url):
    """La web no pinta la paginacion en el HTML; se comprueba viva pidiendo la 2."""
    html = await page.content()
    p1 = _parse(html, cat_url)
    if len(p1) < 2:
        return [cat_url]
    vistos = {p["url"] for p in p1}
    urls = [cat_url]
    try:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=25) as cli:
            for n in range(2, MAX_PAGES + 1):
                time.sleep(1.1)
                r = cli.get(_page_url(cat_url, n))
                if r.status_code != 200:
                    break
                got = _parse(r.text, cat_url)
                nuevos = [p for p in got if p["url"] not in vistos]
                if not nuevos:
                    break
                vistos.update(p["url"] for p in nuevos)
                urls.append(_page_url(cat_url, n))
    except Exception:
        pass
    return urls


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as cli:
        r = cli.get(url)
        r.raise_for_status()
        prods = _parse(r.text, str(r.url))
        if len(prods) < 2:
            return prods
        seen = {p["url"] for p in prods}
        for n in range(2, MAX_PAGES + 1):
            try:
                time.sleep(1.1)
                rp = cli.get(_page_url(url, n))
                rp.raise_for_status()
            except Exception:
                break
            nuevos = [p for p in _parse(rp.text, str(r.url)) if p["url"] not in seen]
            if not nuevos:
                break
            seen.update(p["url"] for p in nuevos)
            prods.extend(nuevos)
    return prods


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(u), ensure_ascii=False))
