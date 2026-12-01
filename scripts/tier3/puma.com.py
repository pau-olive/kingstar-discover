# requirements: httpx
# tier: 3
# domain: puma.com
"""Scraper de puma.com — fabricante **con tienda D2C real**, tier3 sin navegador.

Medido el 2026-10-02 desde este servidor, misma IP, sin proxy:

    httpx + cabeceras de navegador sobre www.puma.com   200 → redirige por GeoIP
                                                        a eu.puma.com/es/es
    PLP eu.puma.com/es/es/outlet/hombre/zapatillas      200, 1,2 MB
    Ficha /es/es/pd/<slug>/<id>?swatch=<color>          200

## ¿Vende de verdad o es un PVP orientativo?
**Vende.** No es como aeg.de (fabricante que solo publicaba PVP en la mayoría
de su catálogo): aquí cada variante del listado trae
`variantProduct.orderable: true` y, en la ficha, precio de venta + tachado +
cesta. Comprobado sobre `/es/es/pd/zapatillas-mostro-og-prime-unisex/403206`:

    listado  → price 130 · salePrice 46 · orderable true   (variante 403206_04)
    ficha    → "46,00 €" junto a "130,00 €" tachado, y el resto de colores con
               su propio salePrice (41, 44, 46, 47) y su EAN

Así que el precio comprable es **`productPrice.salePrice`**; `productPrice.price`
es el PVP y se emite **aparte** en `pvp`, solo si es mayor. Se descartan las
variantes con `orderable == False` (hay alguna: 403206_39 está a PVP y no es
pedible) para no publicar un precio que no se puede pagar.

## De dónde salen los datos
La web es un **Next.js** sobre Salesforce Commerce. El SCAPI de las canon.* no
sirve aquí (no hay credenciales SLAS en el HTML), pero no hace falta: el
servidor deja la respuesta GraphQL entera en `__NEXT_DATA__`:

    props.urqlState[*].data → {"searchProducts": {... itemsSection.items[] ...}}
    item.productSearchHit.masterProduct.name     ← nombre completo
    item.productSearchHit.variantProduct         ← productPrice, ean, orderable,
                                                   images, colorValue

Lo que NO funciona (medido): `?offset=24` y `?fh_view_size=48` los ignora
(devuelve los mismos 1.363.353 bytes), y la URL de Fredhopper que publica la
propia página responde **401 Unauthorized** al llamarla fuera. Lo que sí
pagina es el `<link rel="next">` del propio HTML: **`?page=N`**, 24 por página
(la 2 trae 24 nuevos, con 5 masterId repetidos en otro color → se deduplica
por id de variante).

Moneda y formato salen del propio dato (`"currency": "EUR"`,
`"currencyPosition": "after"`, y `priceClarification: "IVA incl."`), así que
el mercado al que redirija la IP se respeta tal cual.

`ean` del listado viene casi siempre vacío (0/24 en la categoría medida) y en
la ficha sí está (403206_04 → 4069156503243): se emite solo cuando viene y
pasa el dígito de control GS1. **Nunca se emite `asin`**: `styleNumber`
(403206_04) es la referencia de fabricante, no un ASIN ni un GTIN.
`percentageDiscountBadge`/`productDiscountPercentage` son porcentajes de
ahorro y no se tocan; "Mejor precio en 30 días" (Omnibus) tampoco se publica.

Sin dato fresco → lista vacía. Nunca caché ni fichero.
"""
import json
import re
import sys
import time
import unicodedata
from urllib.parse import urlparse, urlunparse, urlencode, parse_qsl

import httpx

DOMAIN = "puma.com"
BASE = "https://eu.puma.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA,
           "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
           "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
           "Accept-Encoding": "gzip, deflate, br",
           "Upgrade-Insecure-Requests": "1",
           "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
           "Sec-Fetch-Site": "none", "Sec-Fetch-User": "?1"}

MAX_PAGINAS = 4        # 24 por página
PAUSA = 0.8

SIMBOLO = {"EUR": "€", "GBP": "£", "USD": "$", "CHF": "CHF", "SEK": "kr",
           "DKK": "kr", "NOK": "kr", "PLN": "zł", "CZK": "Kč", "HUF": "Ft"}

_BASURA = ("/account", "/cart", "/checkout", "/articles", "/help", "/faq",
           "/customer-service", "/legal", "/privacy", "/terms", "/stores",
           "/store-locator", "/gift-card", "/giftcard", "/size-guide",
           "/sustainability", "/careers", "/about", "/press", "/returns",
           "/delivery", "/loyalty", "/wishlist", "/search", "/pd/")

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


def _fmt(valor, moneda, despues=True):
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    sim = SIMBOLO.get(moneda or "", moneda or "")
    ent = "{:,.2f}".format(v)
    if despues:
        ent = ent.replace(",", "\x00").replace(".", ",").replace("\x00", ".")
        return "%s %s" % (ent, sim)
    return "%s%s" % (sim, ent)


def _slug(texto):
    s = unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return re.sub(r"-+", "-", s).strip("-")


def _next_data(html):
    m = re.search(r'id="__NEXT_DATA__"[^>]*>(.*?)</script>', html or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except Exception:
        return None


def _moneda(datos, html):
    s = json.dumps(datos) if datos else (html or "")
    m = re.search(r'"currency"\s*:\s*"([A-Z]{3})"', s)
    cod = m.group(1) if m else "EUR"
    pos = re.search(r'"currencyPosition"\s*:\s*"(\w+)"', s)
    return cod, (not pos or pos.group(1) == "after")


def _hits(datos):
    for v in ((datos or {}).get("props", {}).get("urqlState") or {}).values():
        s = v.get("data") if isinstance(v, dict) else None
        if not isinstance(s, str) or "searchProducts" not in s:
            continue
        try:
            d = json.loads(s)
        except Exception:
            continue
        sec = ((d.get("searchProducts") or {}).get("itemsSection") or {})
        for it in sec.get("items") or []:
            hit = it.get("productSearchHit") if isinstance(it, dict) else None
            if isinstance(hit, dict):
                yield hit


def _mapa_fichas(html, prefijo):
    """masterId+color → URL real de ficha, leída del propio HTML."""
    mapa = {}
    pat = r'"(%s/pd/[a-z0-9\-]+/(\d+)\?swatch=(\d+))"' % re.escape(prefijo)
    for ruta, mid, color in re.findall(pat, html or ""):
        mapa[(mid, color)] = BASE + ruta
        mapa.setdefault((mid, ""), BASE + ruta)
    return mapa


def _parse(html, base_url):
    datos = _next_data(html)
    if not datos:
        return []
    cod, despues = _moneda(datos, html)
    p = urlparse(base_url or BASE)
    trozos = [t for t in p.path.split("/") if t]
    prefijo = "/" + "/".join(trozos[:2]) if len(trozos) >= 2 else "/es/es"
    mapa = _mapa_fichas(html, prefijo)
    out, vistos = [], set()
    for hit in _hits(datos):
        var = hit.get("variantProduct") or {}
        mas = hit.get("masterProduct") or {}
        vid = str(var.get("id") or hit.get("id") or "")
        if not vid or vid in vistos:
            continue
        # sin `orderable` no se publica: el precio no sería comprable
        if var.get("orderable") is False:
            continue
        nombre = str(mas.get("name") or var.get("name") or var.get("header") or "").strip()
        pp = var.get("productPrice") or {}
        venta = pp.get("salePrice")
        if venta in (None, "") :
            venta = pp.get("price")
        precio = _fmt(venta, cod, despues)
        if not nombre or not precio:
            continue
        vistos.add(vid)
        mid = str(hit.get("masterId") or mas.get("id") or "")
        color = str(var.get("colorValue") or hit.get("color") or "")
        url = mapa.get((mid, color)) or mapa.get((mid, ""))
        if not url and mid:
            url = "%s%s/pd/%s/%s%s" % (BASE, prefijo, _slug(nombre), mid,
                                       "?swatch=" + color if color else "")
        imgs = var.get("images") or []
        imagen = ""
        for im in imgs:
            if isinstance(im, dict) and im.get("href"):
                imagen = im["href"]
                break
        if not imagen:
            im = mas.get("image") or {}
            imagen = im.get("href") or ""
        reg = {"nombre": nombre, "precio": precio, "imagen": imagen,
               "url": url or base_url, "moneda": cod}
        # PVP del fabricante APARTE, solo si es mayor que el precio de venta
        try:
            pvp, pv = float(pp.get("price") or 0), float(venta or 0)
        except (TypeError, ValueError):
            pvp = pv = 0
        if pvp > pv > 0:
            reg["pvp"] = _fmt(pvp, cod, despues)
        ean = _ean_valido(var.get("ean") or var.get("upc"))
        if ean:
            reg["ean"] = ean
        # `styleNumber` NO es GTIN ni ASIN: no se emite.
        out.append(reg)
    return out


def _con_pagina(url, pagina):
    p = urlparse(url)
    q = dict(parse_qsl(p.query))
    if pagina > 1:
        q["page"] = str(pagina)
    else:
        q.pop("page", None)
    return urlunparse((p.scheme or "https", p.netloc or "eu.puma.com", p.path,
                       "", urlencode(q), ""))


def _productos(url):
    if not url or "/pd/" in url:
        return []
    salida, vistos = [], set()
    with httpx.Client(timeout=50, headers=HEADERS, follow_redirects=True) as cli:
        for pagina in range(1, MAX_PAGINAS + 1):
            try:
                r = cli.get(_con_pagina(url, pagina))
            except Exception:
                break
            if r.status_code != 200:
                break
            lote = _parse(r.text, str(r.url))
            nuevos = [p for p in lote if p["url"] not in vistos]
            for p in nuevos:
                vistos.add(p["url"])
            salida.extend(nuevos)
            if not lote or not nuevos:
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
        url = page.url or cat_url
    except Exception:
        html, url = "", cat_url
    if not html:
        with httpx.Client(timeout=45, headers=HEADERS, follow_redirects=True) as cli:
            try:
                r = cli.get(cat_url or BASE)
                html, url = r.text, str(r.url)
            except Exception:
                return [cat_url] if cat_url else [BASE]
    return _categorias(html, url, cat_url)


def _categorias(html, url, cat_url):
    p = urlparse(url or BASE)
    trozos = [t for t in p.path.split("/") if t]
    prefijo = "/" + "/".join(trozos[:2]) if len(trozos) >= 2 else "/es/es"
    urls, vistos = [], set()
    for ruta in re.findall(r'"(%s/[a-z0-9/_\-]+)"' % re.escape(prefijo), html or ""):
        if any(b in ruta for b in _BASURA):
            continue
        seg = [t for t in ruta.split("/") if t]
        if not (3 <= len(seg) <= 5):
            continue
        u = BASE + ruta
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
    for u in sys.argv[1:] or [BASE + "/es/es/outlet/hombre/zapatillas"]:
        todos.extend(scrape(u))
    print(json.dumps(todos, ensure_ascii=False))
