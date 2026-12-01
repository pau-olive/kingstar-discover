# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: brewers.co.uk
"""brewers.co.uk (Brewers Decorator Centres) — tienda propia en Laravel +
Livewire (`wire:id`, `wire:snapshot`) con Alpine.js, NO es Magento, Shopware,
PrestaShop ni Shopify. El listado llega servido en el HTML: httpx basta.

MONEDA: LIBRAS. El importe va con la entidad `&pound;`, no con el caracter £,
por eso un grep de "£" en el HTML da cero. Se emite TAL CUAL con su simbolo y
sin convertir (la conversion la hace app/moneda_utils.py y necesita el simbolo).

IVA — la trampa principal de esta web: cada tarjeta imprime LOS DOS precios y
los esconde con Alpine segun el conmutador del usuario:

    <span x-show="!vat">£3.59 <span class="card-text-vat">Inc VAT</span></span>
    <span x-show="vat"> £2.99 <span class="card-text-vat">Exc VAT</span></span>

El valor por defecto es `vat = false`, o sea que lo que ve un cliente nuevo es
el precio CON IVA (£3.59). Este parser coge solo el bloque `x-show="!vat"` /
el que esta etiquetado "Inc VAT" y descarta el "Exc VAT". Si se cogiera el
visible "a pelo" saldria el NETO y la tienda quedaria un 17 % mas barata de lo
que cobra. NO es una web de precios netos: publica el bruto por defecto.

URL DE FICHA: las tarjetas del listado NO llevan `<a href>` (la navegacion la
hace Livewire por JS). La ficha se compone con el codigo de producto que
publica la propia tarjeta en `span.product-code`: `/product/<SKU>`
(comprobado con `/product/BN18541005N`, enlazado desde la portada).

EAN: no se publica. El `sku` (JL0371005) es la referencia interna de Brewers,
no un GTIN, asi que no se emite `ean`. `asin` NUNCA se emite.

Paginacion: `?page=N`, enlazada en el DOM (`.page-item a`), 12 productos por
pagina.
"""
import json
import re
import sys
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.brewers.co.uk"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}

_PRECIO_RE = re.compile(r"£\s*\d[\d,]*(?:\.\d{1,2})?")


def _limpia(txt):
    return re.sub(r"\s+", " ", (txt or "").replace("\xa0", " ")).strip()


def _precio_con_iva(card):
    """Importe "Inc VAT". Nunca el "Exc VAT" (neto)."""
    candidatos = card.select('span[x-show="!vat"]') or []
    for sp in candidatos:
        txt = _limpia(sp.get_text(" ", strip=True))
        if "EXC" in txt.upper():
            continue
        m = _PRECIO_RE.search(txt)
        if m:
            return _limpia(m.group(0))
    # respaldo: cualquier bloque etiquetado explicitamente "Inc VAT"
    for et in card.select(".card-text-vat"):
        if "INC" not in _limpia(et.get_text()).upper():
            continue
        padre = et.parent
        if padre is None:
            continue
        txt = _limpia(padre.get_text(" ", strip=True))
        m = _PRECIO_RE.search(txt)
        if m:
            return _limpia(m.group(0))
    return ""


def _imagen(card, base):
    for img in card.select("img[src], img[data-src]"):
        for attr in ("data-src", "src"):
            v = _limpia(img.get(attr) or "")
            if v and not v.startswith("data:") and "/uploads/" in v:
                return urljoin(base, v)
    for img in card.select("img[src]"):
        v = _limpia(img.get("src") or "")
        if v and not v.startswith("data:"):
            return urljoin(base, v)
    return ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    base = base_url or BASE
    out, vistos = [], set()
    for card in soup.select("div.card.w-100"):
        sku_el = card.select_one("span.product-code")
        h_el = card.select_one("h5") or card.select_one("h4, h3")
        nombre = _limpia(h_el.get_text(" ", strip=True)) if h_el is not None else ""
        precio = _precio_con_iva(card)
        sku = _limpia(sku_el.get_text(" ", strip=True)) if sku_el is not None else ""
        if not (nombre and precio):
            continue
        a_el = card.select_one("a[href^='/product/']")
        if a_el is not None:
            url = urljoin(base, a_el.get("href") or "")
        elif sku:
            url = f"{BASE}/product/{sku}"
        else:
            url = base
        clave = url if url != base else nombre
        if clave in vistos:
            continue
        vistos.add(clave)
        out.append({"nombre": nombre, "precio": precio,
                    "imagen": _imagen(card, base), "url": url})
    return out


def _page_urls(html, cat_url):
    soup = BeautifulSoup(html, "lxml")
    urls, nums = [], set()
    for a in soup.select(".page-item a[href], .pagination a[href]"):
        for m in re.finditer(r"[?&]page=(\d+)", a.get("href") or ""):
            nums.add(int(m.group(1)))
    base = re.sub(r"[?&]page=\d+", "", cat_url or BASE)
    sep = "&" if "?" in base else "?"
    for n in sorted(x for x in nums if x > 1)[:19]:
        u = f"{base}{sep}page={n}"
        if u not in urls:
            urls.append(u)
    return urls


# ── puntos de entrada del contrato KSD ──────────────────────────────────────
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    try:
        html = await page.content()
    except Exception:
        html = ""
    if not html:
        try:
            with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
                html = c.get(cat_url).text
        except Exception:
            return [cat_url]
    return [cat_url] + _page_urls(html, cat_url or page.url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(target), ensure_ascii=False))
