# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: unieuro.it
"""Listados de unieuro.it (Angular con SSR + estado de hidratacion).

Fallo que se corrige (medido el 2026-10-02): el precio del listado salia
troceado (114,0 cuando la ficha cobra 1.149,00). El tema de Angular escribe el
importe del listado SIN separador de millares (`span.current-price` = "€ 1149,00")
mientras la ficha lo escribe con el punto ("€ 1.149,00"), y la tarjeta publica
ademas dos numeros que NO se cobran:
  - `span.suggested-price` -> "Prezzo consigliato 1.399,00" (PVPR),
  - `span.previous-price`  -> "Prezzo precedente 575,00" (precio Omnibus de 30
    dias; puede ser mayor o menor que el de venta, se descarta por lo que es).

Fuente de verdad usada: el estado de hidratacion `<script id="ng-state">`, que
trae la respuesta Algolia del listado con el precio ya formateado
(`formattedDiscountedPrice`), el nombre COMPLETO (`name`, el del DOM viene
cortado con "...") y el `ean`. Si ese estado no estuviera, se cae al DOM
(`span.current-price`, reformateado con separador de millares).
Verificado contra ficha: MSI Cyborg 15 B2RWFKG-076IT listado 1.149,00 € = ficha
1.149,00 € (consigliato 1.399,00); HP 15-fd1009nlx listado 629,90 € = ficha
629,90 € (consigliato 799,90).

EAN: del campo `ean` de Algolia, con digito de control GTIN validado y prefijos
restringidos descartados. `asin` nunca se emite.
Paginacion: NO existe por URL. `?page=N`, `?p=N`, `?currentPage=N` y `?pagina=N`
devuelven los MISMOS 20 productos (comprobado: page=0 en las cuatro). El listado
crece por XHR, asi que `discover_listing_urls` ofrece la categoria y sus
subcategorias en vez de paginas falsas.
"""
import json
import re
import sys
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.unieuro.it"
MEDIA = "https://mediasgcp.unieuro.it"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "sec-ch-ua": '"Chromium";v="129", "Not=A?Brand";v="8", "Google Chrome";v="129"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24", "25", "26", "27", "28", "29")


def _gtin_ok(code):
    d = [int(x) for x in code]
    cuerpo = d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == d[-1]


def normalizar_ean(valor):
    c = re.sub(r"\D", "", str(valor or ""))
    if len(c) not in (8, 12, 13, 14) or set(c) == {"0"}:
        return None
    if not _gtin_ok(c):
        return None
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _RESTRINGIDOS:
        return None
    return c


def _fmt(v):
    s = f"{v:,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")
    return f"€ {s}"


def _num(txt):
    m = re.search(r"\d[\d.\s]*,\d{1,2}|\d[\d,\s]*\.\d{1,2}|\d+", str(txt or ""))
    if not m:
        return None
    raw = m.group(0).replace(" ", "").replace(" ", "")
    if "," in raw and "." in raw:
        raw = raw.replace(".", "") if raw.rfind(",") > raw.rfind(".") else raw.replace(",", "")
    raw = raw.replace(",", ".")
    try:
        return float(raw)
    except ValueError:
        return None


def _abs(url, base):
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("http"):
        return url
    if url.startswith("/medias/"):
        return MEDIA + url
    return urljoin(base or BASE, url)


def _hits(html):
    """Productos del estado de hidratacion (respuesta Algolia del listado)."""
    m = re.search(r'<script id="ng-state" type="application/json">([\s\S]*?)</script>', html)
    if not m:
        return []
    try:
        estado = json.loads(m.group(1))
    except ValueError:
        return []
    hits = []
    for clave, valor in estado.items():
        if not clave.startswith("algolia_") or not isinstance(valor, dict):
            continue
        for res in (valor.get("results") or []):
            if isinstance(res, dict) and isinstance(res.get("hits"), list):
                hits.extend(res["hits"])
    return hits


def _de_hits(hits, base_url):
    out, vistos = [], set()
    for h in hits:
        if not isinstance(h, dict):
            continue
        nombre = (h.get("name") or h.get("title_it") or "").strip()
        url = h.get("productUrl_it") or ""
        if url and not url.startswith("http"):
            url = BASE + "/online" + ("" if url.startswith("/") else "/") + url
        if not url:
            url = base_url
        # Precio de venta: el formateado que pinta la tarjeta; si falta, el
        # numerico. NUNCA originalPrice/suggestedPrice (PVPR), crossedOutPrice
        # ni priorPrice (Omnibus 30 dias) ni unieuroClubDedicatedPrice (socios).
        bruto = (h.get("formattedDiscountedPrice") or "").strip()
        v = _num(bruto)
        if v is None:
            v = h.get("discountedPrice")
            if v is None:
                v = h.get("originalPrice")
        # Se reformatea a italiano con separador de millares: el listado escribe
        # "€ 1149,00" y la ficha "€ 1.149,00" (mismo importe, otro formato).
        precio = _fmt(float(v)) if v is not None else bruto
        if not (nombre and precio):
            continue
        if url in vistos:
            continue
        vistos.add(url)
        prod = {"nombre": re.sub(r"\s+", " ", nombre),
                "precio": precio,
                "imagen": _abs(h.get("imageUrl") or "", base_url),
                "url": url}
        ean = normalizar_ean(h.get("ean"))
        if ean:
            prod["ean"] = ean
        out.append(prod)
    return out


def _de_dom(soup, base_url):
    """Respaldo si no hay estado de hidratacion. Nombre posiblemente cortado."""
    out, vistos = [], set()
    for art in soup.select("app-product"):
        cp = art.select_one(".current-price")
        if cp is None:
            continue
        txt = re.sub(r"\s+", " ", cp.get_text(" ", strip=True).replace(" ", " ")).strip()
        v = _num(txt)
        precio = _fmt(v) if v is not None else txt
        a = art.select_one("a[href]")
        url = _abs(a.get("href") or "", base_url) if a is not None else base_url
        d = art.select_one(".product-description")
        nombre = re.sub(r"\s+", " ", d.get_text(" ", strip=True)).strip() if d else ""
        img = art.select_one("img.product-image")
        if not (nombre and precio) or url in vistos:
            continue
        vistos.add(url)
        out.append({"nombre": nombre, "precio": precio,
                    "imagen": _abs((img.get("src") or "") if img is not None else "", base_url),
                    "url": url})
    return out


def _parse(html, base_url):
    hits = _hits(html)
    if hits:
        prods = _de_hits(hits, base_url)
        if prods:
            return prods
    return _de_dom(BeautifulSoup(html, "lxml"), base_url)


def _subcategorias(html, cat_url):
    soup = BeautifulSoup(html, "lxml")
    base_path = urlsplit(cat_url).path.rstrip("/")
    subs = []
    for a in soup.select("a[href]"):
        h = _abs(a.get("href") or "", cat_url)
        p = urlsplit(h)
        if not p.netloc.endswith("unieuro.it"):
            continue
        path = p.path.rstrip("/")
        if path.startswith(base_path) and path != base_path and "-pid" not in path:
            if h not in subs:
                subs.append(h)
    return subs[:40]


async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    try:
        html = await page.content()
    except Exception:
        html = ""
    if not html:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=35) as c:
            html = c.get(cat_url).text
    return [cat_url] + _subcategorias(html, cat_url or page.url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=35) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else \
        BASE + "/online/Computer-e-Tablet/Computer-Portatili/Notebook"
    print(json.dumps(scrape(target), ensure_ascii=False))
