# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: kirchner24.de
"""Kirchner24 (kirchner24.de) - herramienta profesional, tienda plentyONE
(plentymarkets) con listado renderizado por Vue.

El HTML estatico NO pinta ni precio ni imagen: cada producto es un
`<category-item>` que lleva su ficha completa en JSON dentro de
`<template #item-data>{…}</template>` (con las entidades HTML escapadas).
De ahi se saca TODO, asi que basta httpx (tier 1).

- Precio: `prices.default.price.formatted` -> "495,91 €". Es el precio efectivo
  que cobra plentymarkets. `prices.default.isNet` es false y `vat.value` 19:
  precio CON IVA (la ficha lo rotula "* inkl. ges. MwSt."); si algun dia
  llegara `isNet: true` el producto se descarta en vez de publicar un neto.
  Se ignoran `prices.rrp` (PVP recomendado, tachado), `graduatedPrices`
  (escalonado por cantidad) y `basePrice` (precio por unidad de medida).
  Moneda: EUR.
- Imagen: `images.all[0].urlMiddle` (CDN cdn02.plentyone.com), con respaldo a
  `urlPreview`/`url`/`urlSecondPreview` y a la imagen de la variante.
- Nombre: `texts.name1` (completo, no truncado).
- EAN: `barcodes[]` cuando viene (hoy la tienda no lo publica en ninguna de las
  categorias medidas). Se exige 12-14 digitos, digito de control GS1 y prefijo
  de emisor real; nunca se usa el id interno (`item.id`/`variation.id`).
- Paginacion: `?page=N`.
"""
import html as _html
import json
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

import httpx

BASE = "https://www.kirchner24.de"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}
MAX_PAGINAS = 3
_ITEM = re.compile(r"<template\s+#item-data\s*>(.*?)</template>", re.S | re.I)
_RESTRINGIDOS = {"02", "04", "20", "21", "22", "23", "24", "25", "26", "27",
                 "28", "29", "98", "99"}


def _checksum(c):
    d = [int(x) for x in c]
    cuerpo = d[:-1][::-1]
    return (10 - sum(x * (3 if i % 2 == 0 else 1)
                     for i, x in enumerate(cuerpo)) % 10) % 10 == d[-1]


def _ean_valido(code, internos=()):
    c = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(c) not in (12, 13, 14) or not _checksum(c):
        return ""
    if len(c) == 12:
        c = "0" + c
    if set(c) == {"0"} or c[:2] in _RESTRINGIDOS or c.startswith("000"):
        return ""
    for r in internos:
        r = "".join(ch for ch in str(r or "") if ch.isdigit())
        if r and len(r) >= 5 and c.startswith(r) and set(c[len(r):-1]) <= {"0"}:
            return ""
    return c


def _imagen(d):
    imgs = ((d.get("images") or {}).get("all") or []) + \
           ((d.get("images") or {}).get("variation") or [])
    imgs = sorted([i for i in imgs if isinstance(i, dict)],
                  key=lambda i: i.get("position", 99))
    for i in imgs:
        for at in ("urlMiddle", "urlPreview", "url", "urlSecondPreview", "urlOriginal"):
            v = (i.get(at) or "").strip()
            if v and not v.startswith("data:"):
                return v if v.startswith("http") else urljoin(BASE, v)
    return ""


def _precio(d):
    pr = d.get("prices") or {}
    dflt = pr.get("default") or {}
    if dflt.get("isNet") is True:
        return ""      # nunca publicar un neto
    p = ((dflt.get("price") or {}).get("formatted") or "").strip()
    if not p:
        v = (dflt.get("price") or {}).get("value")
        if isinstance(v, (int, float)):
            p = f"{v:.2f}".replace(".", ",") + " €"
    return re.sub(r"\s+", " ", p.replace(" ", " ")).strip()


def _parse(html, base_url):
    out, seen = [], set()
    for bloque in _ITEM.findall(html):
        try:
            d = json.loads(_html.unescape(bloque))
        except (ValueError, TypeError):
            continue
        textos = d.get("texts") or {}
        nombre = (textos.get("name1") or textos.get("name2")
                  or textos.get("name3") or "").strip()
        precio = _precio(d)
        if not (nombre and precio):
            continue
        item_id = (d.get("item") or {}).get("id")
        var_id = (d.get("variation") or {}).get("id")
        slug = (textos.get("urlPath") or "").strip("/")
        if slug and item_id and var_id:
            url = f"{BASE}/{slug}_{item_id}_{var_id}/"
        else:
            url = base_url
        ean = ""
        for b in (d.get("barcodes") or []):
            cod = b.get("code") if isinstance(b, dict) else b
            ean = _ean_valido(cod, (item_id, var_id, (d.get("variation") or {}).get("number")))
            if ean:
                break
        if url in seen:
            continue
        seen.add(url)
        p = {"nombre": nombre, "precio": precio, "imagen": _imagen(d), "url": url}
        if ean:
            p["ean"] = ean
        out.append(p)
    return out


def _pagina(url, n):
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query) if k != "page"]
    q.append(("page", str(n)))
    return urlunparse(p._replace(query=urlencode(q)))


async def discover_listing_urls(page, cat_url):
    return [_pagina(cat_url, n) for n in range(2, MAX_PAGINAS + 1)]


async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=45) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else f"{BASE}/hersteller/festool/akkuschrauber/"
    print(json.dumps(scrape(u), ensure_ascii=False))
