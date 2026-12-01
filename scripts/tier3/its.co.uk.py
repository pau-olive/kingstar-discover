# requirements: httpx
# tier: 3
# domain: its.co.uk
"""Scraper de its.co.uk (ITS, herramienta y ropa de trabajo) — **BigCommerce
Stencil**, tier3 por JSON-LD `ItemList`.

Medido el 2026-10-02 desde este servidor, misma IP, sin proxy, sin navegador:

    httpx + cabeceras de navegador sobre its.co.uk                200
    /power-tool-accessories/?limit=100&page=1                     100 productos
    /power-tool-accessories/?limit=100&page=2                     100 más, 0 solapados
    /power-tools/drills-and-drivers/combi-drills/?limit=100       95 (la categoría
                                                                  entera) y page=2 → 0

El **grid de productos lo monta JavaScript** (en el HTML solo hay 1
`product-item` y 4 `card-title`), así que los selectores CSS no sirven. Lo que
sí viene completo en el HTML es el **JSON-LD `@graph` → `ItemList`** con 100
`ListItem`, cada uno con `name`, `url`, `sku`, `image` y `offers`. De ahí sale
todo. `limit` y `page` los respeta el servidor (comprobado: sin solape).

## El precio: OJO, la tienda enseña el de SIN IVA
ITS es tienda de gremio y en la ficha el número grande es el **EX VAT**:

    <p data-testid="product-price-ex-vat" class="product-price main-price">£54.99</p>
    (<span data-testid="product-price-inc-vat">£65.99</span> INC VAT)

Lo que se cobra es **£65.99**, y es justo lo que trae el JSON-LD:
`offers.price = 65.99` y la `UnitPriceSpecification` con
`disambiguatingDescription: "price with tax, unit price 65.99"` y
`valueAddedTaxIncluded: "True"`. Por eso se emite **ese** (inc. IVA) y el
precio "principal" de la ficha se ignora a propósito.

La segunda `UnitPriceSpecification` lleva `priceType: StrikethroughPrice`
("list price with tax, unit price before discounts 83.99") → es el **tachado**
y se emite aparte en `pvp`, solo si es mayor. En la ficha ese mismo producto
muestra "YOU SAVE £15.00 (21%)": es un **importe de ahorro**, nunca un precio,
y aquí no se lee porque no está en el JSON-LD de la oferta.

**Moneda GBP**: el precio se emite con el símbolo `£` y SIN convertir (la
conversión a euros la hace `app/moneda_utils.py` al guardar y necesita el
símbolo).

**EAN**: el JSON-LD de ITS **no trae ningún `gtin`** (comprobado sobre las 95
fichas de combi-drills: 0 campos gtin/mpn) y el `sku` es la referencia interna
(`DEWDCD796N`): no se emite EAN. Tampoco `asin`.

Sin dato fresco → lista vacía. Nunca caché ni fichero.
"""
import json
import re
import sys
import time
from urllib.parse import urlparse, urlunparse, urlencode, parse_qsl, urljoin

import httpx

DOMAIN = "its.co.uk"
HOST = "its.co.uk"
BASE = "https://its.co.uk"
MONEDA = "GBP"
SIMBOLO = "£"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA,
           "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
           "Accept-Language": "en-GB,en;q=0.9",
           "Accept-Encoding": "gzip, deflate, br",
           "Upgrade-Insecure-Requests": "1",
           "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
           "Sec-Fetch-Site": "none", "Sec-Fetch-User": "?1",
           "Referer": BASE + "/"}

LIMITE = 100          # tope por página que respeta el servidor
MAX_PAGINAS = 3
PAUSA = 0.5

_BASURA = ("/footer-links", "/header-top-bar", "/delivery", "/returns",
           "/terms", "/privacy", "/cookie", "/contact", "/about", "/careers",
           "/my-account", "/track-order", "/warranty", "/price-promise",
           "/store-locations", "/find-a-store", "/compare", "/hub", "/blog",
           "/kit-builder", "/payment-options", "/paypal-credit", "/our-history",
           "/our-partners", "/facebook", "/instagram", "/tiktok", "/twitter",
           "/youtube", "/its-community", "/redemption", "/free-stuff")

# ── EAN: solo con dígito de control GS1 válido ───────────────────────────────
_PREFIJOS_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                          "25", "26", "27", "28", "29")


def _ean_valido(valor):
    c = "".join(ch for ch in str(valor or "") if ch.isdigit())
    if len(c) not in (12, 13, 14) or set(c) == {"0"}:
        return ""
    if c[:2] in _PREFIJOS_RESTRINGIDOS:
        return ""
    cuerpo = [int(x) for x in c[:-1]][::-1]
    suma = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(cuerpo))
    if (10 - suma % 10) % 10 != int(c[-1]):
        return ""
    return "0" + c if len(c) == 12 else c


def _fmt(valor):
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return ""
    return "" if v <= 0 else "%s%.2f" % (SIMBOLO, v)


def _bloques_ld(html):
    for raw in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>',
                          html or "", re.S):
        try:
            yield json.loads(raw)
        except Exception:
            continue


def _itemlists(html):
    for d in _bloques_ld(html):
        nodos = d.get("@graph") if isinstance(d, dict) else None
        if not nodos:
            nodos = [d] if isinstance(d, dict) else (d if isinstance(d, list) else [])
        for n in nodos:
            if isinstance(n, dict) and n.get("@type") == "ItemList" and n.get("itemListElement"):
                yield n


def _precios(oferta):
    """(venta inc. IVA, tachado). El `StrikethroughPrice` es el tachado."""
    venta = tachado = None
    specs = oferta.get("priceSpecification") or []
    if isinstance(specs, dict):
        specs = [specs]
    for sp in specs:
        if not isinstance(sp, dict):
            continue
        try:
            val = float(sp.get("price"))
        except (TypeError, ValueError):
            continue
        tipo = str(sp.get("priceType") or "")
        desc = str(sp.get("disambiguatingDescription") or "").lower()
        if "strikethrough" in tipo.lower() or "before discounts" in desc or "list price" in desc:
            tachado = val if tachado is None else max(tachado, val)
        elif "with tax" in desc or str(sp.get("valueAddedTaxIncluded")).lower() == "true":
            venta = val if venta is None else min(venta, val)
    if venta is None:
        try:
            venta = float(oferta.get("price"))
        except (TypeError, ValueError):
            venta = None
    return venta, tachado


def _parse(html, base_url=BASE):
    out, vistos = [], set()
    for lista in _itemlists(html):
        for el in lista["itemListElement"]:
            item = el.get("item") if isinstance(el, dict) else None
            if not isinstance(item, dict) or item.get("@type") != "Product":
                continue
            nombre = str(item.get("name") or "").strip()
            oferta = item.get("offers") or {}
            if isinstance(oferta, list):
                oferta = oferta[0] if oferta else {}
            if not isinstance(oferta, dict):
                continue
            venta, tachado = _precios(oferta)
            precio = _fmt(venta)
            url = str(item.get("url") or oferta.get("url") or "").strip()
            if not nombre or not precio or url in vistos:
                continue
            vistos.add(url)
            reg = {"nombre": nombre, "precio": precio,
                   "imagen": urljoin(base_url, str(item.get("image") or "")),
                   "url": urljoin(base_url, url) if url else base_url,
                   "moneda": str(oferta.get("priceCurrency") or MONEDA)}
            if tachado and venta and tachado > venta:
                reg["pvp"] = _fmt(tachado)
            for clave in ("gtin13", "gtin14", "gtin12", "gtin", "gtin8"):
                ean = _ean_valido(item.get(clave))
                if ean:
                    reg["ean"] = ean
                    break
            # `sku` es la referencia interna de ITS: no se emite como ean/asin.
            out.append(reg)
    return out


def _con_params(url, pagina):
    p = urlparse(url)
    q = dict(parse_qsl(p.query))
    q["limit"] = str(LIMITE)
    q["page"] = str(pagina)
    ruta = p.path if p.path.endswith("/") else p.path + "/"
    return urlunparse((p.scheme or "https", p.netloc or HOST, ruta, "",
                       urlencode(q), ""))


def _productos(url):
    if not url or "/pd/" in url:          # /pd/... es ficha, no listado
        return []
    salida, vistos = [], set()
    with httpx.Client(timeout=60, headers=HEADERS, follow_redirects=True) as cli:
        for pagina in range(1, MAX_PAGINAS + 1):
            try:
                r = cli.get(_con_params(url, pagina))
            except Exception:
                break
            if r.status_code != 200:
                break
            lote = _parse(r.text, url)
            nuevos = [p for p in lote if p["url"] not in vistos]
            for p in nuevos:
                vistos.add(p["url"])
            salida.extend(nuevos)
            if len(lote) < LIMITE or not nuevos:
                break
            time.sleep(PAUSA)
    return salida


# ── Puntos de entrada del contrato KSD ──────────────────────────────────────
async def extract_products(page):
    import asyncio
    try:
        url = page.url or ""
        html = await page.content()
    except Exception:
        url, html = "", ""
    if not url.startswith("http"):
        return []
    api = await asyncio.to_thread(_productos, url)
    dom = _parse(html, url)
    return api if len(api) >= len(dom) else dom


async def discover_listing_urls(page, cat_url):
    try:
        html = await page.content()
    except Exception:
        html = ""
    if not html:
        with httpx.Client(timeout=45, headers=HEADERS, follow_redirects=True) as cli:
            try:
                html = cli.get(cat_url or BASE).text
            except Exception:
                return [cat_url] if cat_url else [BASE]
    return _categorias(html, cat_url)


def _categorias(html, cat_url):
    urls, vistos = [], set()
    for href in re.findall(r'href="([^"#]+)"', html or ""):
        if href.startswith("http"):
            if urlparse(href).netloc.replace("www.", "") != HOST:
                continue
            ruta = urlparse(href).path
        elif href.startswith("/"):
            ruta = href.split("?")[0]
        else:
            continue
        if "/pd/" in ruta or ruta.endswith((".htm", ".html", ".xml", ".js", ".css")):
            continue
        trozos = [t for t in ruta.split("/") if t]
        if not (1 <= len(trozos) <= 3):
            continue
        if any(b in ruta.lower() for b in _BASURA):
            continue
        if not re.fullmatch(r"[a-z0-9/_\-]+", ruta.lower()):
            continue
        u = BASE + (ruta if ruta.endswith("/") else ruta + "/")
        if u in vistos:
            continue
        vistos.add(u)
        urls.append(u)
    if cat_url and cat_url not in urls:
        urls.insert(0, cat_url)
    return urls[:60]


def scrape(url):
    """Camino de prueba / standalone: httpx puro, sin navegador."""
    return _productos(url)


if __name__ == "__main__":
    todos = []
    for u in sys.argv[1:] or [BASE + "/power-tools/drills-and-drivers/combi-drills/"]:
        todos.extend(scrape(u))
    print(json.dumps(todos, ensure_ascii=False))
