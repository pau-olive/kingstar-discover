# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: oportunidade24.pt
"""Scraper de listados de oportunidade24.pt (loja PT, plataforma propia).

La web devuelve el listado COMPLETO en HTML estatico (httpx 200, sin reto de
Cloudflare), 24 productos por pagina dentro de `div.prod-list-wrapper`.

Notas de la ficha (verificadas contra la web el 2026-10-01):
  * `span.price` es el precio de VENTA; `span.old-price` es el tachado.
    Nunca leer el texto de `.prod-price-wrapper` entero: devuelve los dos
    numeros pegados ("209,56 €\\n142,67 €").
  * `.prod-list-buy-btn[data-price]` lleva el mismo precio de venta en formato
    numerico -> se usa de respaldo.
  * `.prod-list-buy-btn[data-ref]` es el EAN/GTIN-13 real (se valida el digito
    de control antes de emitirlo). NO se emite `asin`: la web no lo tiene.
  * La imagen va en `img[data-src]`; `src` es siempre un placeholder
    (`lazyload-placeholder.jpg`). Si `data-src` apunta a `no-pic.jpg` el
    producto no tiene foto y se deja vacio.
  * Paginacion real por path: `/pt/produtos/<slug>/page/N` (el numero de
    paginas esta en `a.pagination-load-more[data-pages]`). Comprobado que
    page/2..15 NO solapan con page/1 y que page/99 devuelve 0 productos.
"""
import json
import re
import sys
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

BASE = "https://oportunidade24.pt"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "pt-PT,pt;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
_PLACEHOLDERS = ("no-pic", "lazyload-placeholder", "icon-pic-")
_MAX_PAGES = 20


def _valid_gtin13(value):
    """True solo si es un GTIN-13 de verdad (13 digitos + digito de control)."""
    v = re.sub(r"\D", "", value or "")
    if len(v) != 13:
        return False
    d = [int(c) for c in v]
    total = sum(d[i] * (1 if i % 2 == 0 else 3) for i in range(12))
    return (10 - total % 10) % 10 == d[12]


def _name_from_slug(href):
    """Respaldo cuando la web deja el nombre vacio o en '-'."""
    m = re.search(r"/product/([^/?#]+)", href or "")
    if not m:
        return ""
    slug = re.sub(r"-\d{8,14}$", "", m.group(1))          # quita el EAN final
    slug = re.sub(r"[-_]+", " ", slug).strip()
    return " ".join(w.capitalize() if w.islower() else w for w in slug.split())


def _scope(soup):
    """Acota al contenedor del listado: fuera carruseles de cross-sell."""
    wrap = soup.select_one("div.prod-list-wrapper")
    if wrap is not None:
        return wrap
    content = soup.select_one("#content")
    return content if content is not None else soup


def _abs(url, base_url):
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    return urljoin(base_url or BASE, url)


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out = []
    for item in _scope(soup).select("div.prod-list-block"):
        btn = item.select_one(".prod-list-buy-btn")
        link = item.select_one("a.prod-list-img[href]") or item.select_one("a[href*='/product/']")
        href = link.get("href") if link else ""
        u = _abs(href, base_url) if href else (base_url or BASE)

        # --- nombre: el div ya trae el titulo completo (el recorte es CSS) ---
        n_el = item.select_one(".prod-list-name")
        n = n_el.get_text(" ", strip=True) if n_el else ""
        if not n or n == "-":
            n = (link.get("title", "").strip() if link else "")
        if not n or n == "-":
            n = (btn.get("data-title", "").strip() if btn else "")
        if not n or n == "-":
            n = _name_from_slug(href)
        n = " ".join(n.split())

        # --- precio de VENTA (nunca el tachado .old-price) ---
        wrap = item.select_one(".prod-price-wrapper") or item
        p_el = wrap.select_one("span.price")
        p = p_el.get_text(" ", strip=True) if p_el else ""
        if not p and btn and btn.get("data-price"):
            raw = btn["data-price"].strip()
            try:
                p = ("%.2f" % float(raw)).replace(".", ",") + " €"
            except ValueError:
                p = ""
        p = " ".join(p.split())

        # --- imagen: siempre data-src (src es placeholder de lazyload) ---
        img_el = item.select_one("img")
        i = ""
        if img_el is not None:
            cand = img_el.get("data-src") or img_el.get("data-original") or ""
            if not cand:
                srcset = img_el.get("srcset") or ""
                if srcset:
                    cand = srcset.split(",")[0].strip().split(" ")[0]
            if not cand:
                cand = img_el.get("src") or ""
            if cand and not any(ph in cand for ph in _PLACEHOLDERS):
                i = _abs(cand, base_url)

        prod = {"nombre": n, "precio": p, "imagen": i, "url": u}

        # --- ean: solo si data-ref es un GTIN-13 autentico. Sin asin. ---
        ref = (btn.get("data-ref", "").strip() if btn else "")
        if _valid_gtin13(ref):
            prod["ean"] = re.sub(r"\D", "", ref)

        if n or p:
            out.append(prod)
    return out


def _page_urls(html, cat_url):
    """URLs de las paginas siguientes del mismo listado."""
    soup = BeautifulSoup(html, "lxml")
    lm = soup.select_one("a.pagination-load-more")
    if lm is None:
        return []
    try:
        pages = int(lm.get("data-pages") or 1)
    except ValueError:
        pages = 1
    if pages < 2:
        return []
    baseurl = (lm.get("data-baseurl") or "").strip()
    if baseurl:
        root = urljoin(BASE, "/pt" + baseurl if baseurl.startswith("/produtos/") else baseurl)
    else:
        root = re.sub(r"/page/\d+/?$", "", cat_url or "")
    root = root.rstrip("/")
    return ["%s/page/%d" % (root, n) for n in range(2, min(pages, _MAX_PAGES) + 1)]


# ---------------------------------------------------------------- contrato KSD
async def extract_products(page):
    """Lo llama el worker de KSD sobre la pagina ya cargada. No cerrar `page`."""
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _page_urls(html, cat_url or page.url)


def scrape(url):
    """Un listado (una pagina). Para pruebas y para el modo standalone."""
    if urlparse(url).netloc == "":
        url = urljoin(BASE, url)
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as cli:
        r = cli.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/pt/produtos/fritadeiras-1"
    print(json.dumps(scrape(target), ensure_ascii=False))
