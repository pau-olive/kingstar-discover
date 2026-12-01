# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: bricodepot.fr
#
# Brico Depot Francia. OJO: **NO comparte plataforma con bricodepot.es**. La
# espanola es Magento 2 + filtrado Plumrocket y hay que pedirle el endpoint
# `?ajax_listing=1`; la francesa es del grupo Kingfisher y corre sobre **Nuxt
# (Vue SSR)** con otras rutas (`/produits/<ruta>` para categorias y
# `/p/<gtin>/<slug>` para fichas). El script hermano no sirve: esto se ha
# escrito contra la .fr.
#
# FUENTE DEL DATO: el **JSON-LD `ItemList`** del listado, que trae un nodo
# `Product` completo por tarjeta (`name`, `image`, `sku`, `gtin13`, `url` y
# `offers.price` + `priceCurrency`). Es obligatorio usarlo porque la misma URL
# devuelve DOS renders distintos segun el borde de cache:
#   * uno "ligero" (~90-100 KB) con el grid vacio (`div.skeleton-loader`): CERO
#     precios en el DOM, solo el JSON-LD;
#   * uno completo (~550-660 KB) con `article.product-card` renderizado.
# El JSON-LD esta en los DOS, asi que es la unica fuente estable. El DOM se usa
# solo para rellenar lo que falte.
#
# PRECIO POR UNIDAD DE MEDIDA (trampa critica de bricolaje, igual que en la
# .es): en carrelage/parquet el numero GRANDE del DOM es el €/m². Medido el
# 02/10/2026 en /p/8056215534566/...gargano-ivoire-ep-9-mm:
#     `.product-price-tag`              -> 19€89  "TTC/Le M2"      (€/m²)
#     `.product-price-secondary-price`  -> "Soit 14€92 TTC/La pièce"
#     JSON-LD `offers.price`            -> 14.92   <- lo que se cobra
# Es decir el JSON-LD ya da el precio de la UNIDAD DE VENTA (la pieza/el
# paquete), que es lo correcto y lo mismo que publica bricodepot.es. Por eso el
# precio SIEMPRE sale del JSON-LD; el fallback del DOM solo se usa si no hay
# JSON-LD y entonces prefiere el "Soit X TTC/La pièce" sobre el €/m².
#
# Ademas el DOM parte el importe en dos nodos (`<span>9</span><sup>€99</sup>`):
# concatenar en crudo daria "9€99", asi que se recompone a "9,99 €".
#
# VERIFICACION DE PRECIO (02/10/2026):
#   /p/5059340399041/meuble-sous-vasque-double-a-suspendre-chene-idalie-...
#     listado 225,00 € <-> ficha 225€00 "TTC/La pièce". Coincide.
#   /p/8056215534566/carrelage-sol-interieur-gres-cerame-emaille-gargano-...
#     listado 14,92 € <-> ficha "Soit 14€92 TTC/La pièce" (y 19€89 el m²).
#   Precios TTC (IVA incluido), consumidor final. El listado de bricodepot.fr NO
#   publica precio tachado ni porcentaje de descuento en ningun producto (ni en
#   /produits/destockage): no hay precio de socio ni selector particular/pro, y
#   no hay cuota de financiacion en el listado.
#
# MONEDA: EUROS (`priceCurrency: "EUR"`). Se emite con su simbolo y sin
# convertir; la conversion la hace app/moneda_utils.py al guardar.
#
# EAN: `gtin13` del JSON-LD, 36 de 36 en las categorias medidas. Se filtra con
# el criterio de backend/app/ean_utils.py (checksum GS1, fuera todo ceros y
# fuera prefijos de circulacion restringida). El id de la ruta `/p/<id>/` es a
# veces el EAN y a veces un id interno (474005), asi que NO se usa la URL como
# fuente de EAN. Nunca se emite `asin`.
#
# PAGINACION: por RUTA, `/<ruta_categoria>/<N>` (`?page=N` lo IGNORA y vuelve a
# servir la pagina 1). Comprobado: /produits/destockage y
# /produits/destockage/2 no comparten ni un producto. 36 productos por pagina.
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.bricodepot.fr"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/avif,image/webp,image/apng,*/*;q=0.8,"
              "application/signed-exchange;v=b3;q=0.7",
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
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


def _eur(valor):
    """Importe numerico -> texto con simbolo, formato frances: '14,92 €'."""
    try:
        f = float(str(valor).replace(",", "."))
    except (TypeError, ValueError):
        return ""
    if f <= 0:
        return ""
    return f"{f:.2f}".replace(".", ",") + " €"


def _img(url):
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    return url if url.startswith("http") else urljoin(BASE, url)


# ── JSON-LD ───────────────────────────────────────────────────────────────

def _from_jsonld(soup, base_url):
    out, vistos = [], set()
    for sc in soup.select('script[type="application/ld+json"]'):
        raw = sc.string or sc.get_text() or ""
        if "ItemList" not in raw or "Product" not in raw:
            continue
        try:
            data = json.loads(raw, strict=False)
        except Exception:
            continue
        candidatos = data if isinstance(data, list) else [data]
        for d in candidatos:
            if not isinstance(d, dict) or d.get("@type") != "ItemList":
                continue
            for el in d.get("itemListElement") or []:
                item = el.get("item") if isinstance(el, dict) else None
                if not isinstance(item, dict) or item.get("@type") != "Product":
                    continue
                of = item.get("offers") or {}
                if isinstance(of, list):
                    of = of[0] if of else {}
                precio = _eur(of.get("price"))
                nombre = (item.get("name") or "").strip()
                url = (of.get("url") or item.get("url")
                       or (item.get("@id") or "").split("#")[0])
                url = urljoin(base_url or BASE, url)
                if not (nombre and precio) or url in vistos:
                    continue
                vistos.add(url)
                p = {"nombre": re.sub(r"\s+", " ", nombre), "precio": precio,
                     "imagen": _img(item.get("image") if isinstance(item.get("image"), str)
                                    else (item.get("image") or [""])[0]),
                     "url": url}
                ean = _ean(item.get("gtin13") or item.get("gtin14")
                           or item.get("gtin") or "")
                if ean:
                    p["ean"] = ean
                out.append(p)
    return out


# ── DOM (solo fallback del render completo) ───────────────────────────────

def _dom_price(card):
    """Precio de la UNIDAD DE VENTA. Prefiere el 'Soit X TTC/La pièce' porque el
    importe grande puede ser el €/m² en carrelage/parquet."""
    sec = card.select_one(".product-price-secondary-price")
    if sec is not None:
        txt = sec.get_text(" ", strip=True)
        if "pi" in txt.lower():          # "Soit 14€92 TTC/La pièce"
            m = re.search(r"(\d[\d\s.]*)\s*€\s*(\d{2})?", txt)
            if m:
                ent = re.sub(r"[^\d]", "", m.group(1))
                dec = m.group(2) or "00"
                if ent:
                    return f"{ent},{dec} €"
    tag = card.select_one(".product-price-tag")
    det = card.select_one(".product-price-details")
    unidad = det.get_text(" ", strip=True).lower() if det is not None else ""
    if tag is None:
        return ""
    if "m2" in unidad or "m²" in unidad:
        # importe grande = €/m² y no hay unitario legible: mejor no emitir nada
        return ""
    ent_el = tag.select_one("span")
    dec_el = tag.select_one("sup")
    ent = re.sub(r"[^\d]", "", ent_el.get_text(strip=True)) if ent_el is not None else ""
    dec = re.sub(r"[^\d]", "", dec_el.get_text(strip=True)) if dec_el is not None else ""
    if not ent:
        return ""
    return f"{ent},{(dec or '00')[:2]} €"


def _from_dom(soup, base_url):
    grid = soup.select_one(".plp-products-grid")
    if grid is None:
        return []
    out, vistos = [], set()
    for card in grid.select("article.product-card"):
        t = card.select_one(".product-card-title")
        nombre = t.get_text(" ", strip=True) if t is not None else ""
        precio = _dom_price(card)
        a = card.select_one("a.product-card-link[href]") or card.select_one("a[href]")
        url = urljoin(base_url or BASE, a.get("href") or "") if a is not None else ""
        img = card.select_one("img.product-card-image[src]") or card.select_one("img[src]")
        if not (nombre and precio) or url in vistos:
            continue
        vistos.add(url)
        out.append({"nombre": re.sub(r"\s+", " ", nombre), "precio": precio,
                    "imagen": _img(img.get("src") if img is not None else ""),
                    "url": url})
    return out


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    prods = _from_jsonld(soup, base_url)
    if prods:
        # el DOM, cuando viene renderizado, rellena imagen que falte
        dom = {p["url"]: p for p in _from_dom(soup, base_url)}
        for p in prods:
            if not p.get("imagen") and p["url"] in dom:
                p["imagen"] = dom[p["url"]]["imagen"]
        return prods
    return _from_dom(soup, base_url)


# ── contrato KSD ──────────────────────────────────────────────────────────

def _listing_urls(html, cat_url):
    """Paginas siguientes. La paginacion va en la RUTA: /<categoria>/<N>."""
    soup = BeautifulSoup(html, "lxml")
    cat_url = cat_url or BASE
    urls, vistos = [], {cat_url.rstrip("/")}
    for a in soup.select('[class*="pagination"] a[href]'):
        u = urljoin(cat_url, a.get("href") or "")
        if u.rstrip("/") in vistos:
            continue
        vistos.add(u.rstrip("/"))
        urls.append(u)
    if not urls:
        p = urlsplit(cat_url)
        ruta = p.path.rstrip("/")
        if not re.search(r"/\d+$", ruta):
            urls.append(urlunsplit((p.scheme or "https", p.netloc,
                                    f"{ruta}/2", "", "")))
    return urls[:20]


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
    u = sys.argv[1] if len(sys.argv) > 1 else f"{BASE}/produits/destockage"
    print(json.dumps(scrape(u), ensure_ascii=False))
