# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: onbit.pt
"""onbit.pt — Magento 2 (tema Hyvä).

Técnica: JSON-LD `ItemList` del listado (1 ListItem por producto, con name, url,
image, sku, gtin y offers). El precio real es
`offers.priceSpecification.price` (priceType SalePrice) cuando existe; si no,
`offers.price`. Fallback a selectores CSS (`li.product-item`) prefiriendo
`[data-price-type="finalPrice"]` para no coger el precio tachado.
Paginación Magento por querystring `?p=N`.
"""
import json
import re
import sys
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

import httpx
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-PT,pt;q=0.9",
}
BASE = "https://onbit.pt"


# ── helpers ───────────────────────────────────────────────────────────────

def _fmt_price(value):
    """1.894201 -> '1,89 €' (formato del propio sitio)."""
    try:
        return f"{float(value):.2f}".replace(".", ",") + " €"
    except (TypeError, ValueError):
        txt = str(value or "").strip()
        return txt


def _first_image(image):
    if isinstance(image, list):
        image = image[0] if image else ""
    if isinstance(image, dict):
        image = image.get("url", "")
    return str(image or "")


def _offer_price(offers):
    """Devuelve (precio_final, precio_tachado) como texto."""
    if isinstance(offers, list):
        offers = offers[0] if offers else {}
    if not isinstance(offers, dict):
        return "", ""
    regular = offers.get("price", "")
    special = ""
    spec = offers.get("priceSpecification", {})
    specs = spec if isinstance(spec, list) else [spec]
    for sp in specs:
        if not isinstance(sp, dict):
            continue
        ptype = str(sp.get("priceType", ""))
        if "SalePrice" in ptype or not ptype:
            if sp.get("price") not in (None, ""):
                special = sp.get("price")
                break
    if special not in ("", None):
        return _fmt_price(special), _fmt_price(regular)
    return _fmt_price(regular), ""


def _iter_itemlists(data):
    if isinstance(data, dict):
        if data.get("@type") == "ItemList" or "ItemList" in (data.get("@type") or []):
            yield data
        for v in data.values():
            yield from _iter_itemlists(v)
    elif isinstance(data, list):
        for v in data:
            yield from _iter_itemlists(v)


def _parse_jsonld(soup, base_url):
    out = []
    seen = set()
    for sc in soup.select('script[type="application/ld+json"]'):
        raw = sc.string or sc.get_text() or ""
        try:
            data = json.loads(raw)
        except Exception:
            continue
        for il in _iter_itemlists(data):
            for entry in il.get("itemListElement", []) or []:
                item = entry.get("item", entry) if isinstance(entry, dict) else {}
                if not isinstance(item, dict):
                    continue
                itype = item.get("@type", "")
                itypes = itype if isinstance(itype, list) else [itype]
                if "Product" not in itypes:
                    continue
                name = str(item.get("name", "")).strip()
                url = item.get("url") or base_url
                if url in seen:
                    continue
                price, old = _offer_price(item.get("offers", {}))
                prod = {
                    "nombre": name,
                    "precio": price,
                    "imagen": _first_image(item.get("image", "")),
                    "url": urljoin(base_url, str(url)),
                    "ean": str(item.get("gtin") or item.get("gtin13") or ""),
                    "sku": str(item.get("sku") or ""),
                    "marca": (item.get("brand") or {}).get("name", "")
                             if isinstance(item.get("brand"), dict) else str(item.get("brand") or ""),
                }
                if old:
                    prod["precio_anterior"] = old
                if prod["nombre"] and prod["precio"]:
                    seen.add(url)
                    out.append(prod)
    return out


def _parse_css(soup, base_url):
    """Fallback: tarjetas del listado Hyvä."""
    out = []
    for item in soup.select("li.product-item"):
        a_el = item.select_one("a.product-item-link") or item.select_one("a.product-item-photo") \
            or item.select_one("a[href]")
        n_el = item.select_one("a.product-item-link")
        # precio real: finalPrice; nunca el oldPrice tachado
        p_el = (item.select_one('[data-price-type="finalPrice"] .price')
                or item.select_one("span.special-price .price")
                or item.select_one('[data-price-type="finalPrice"]'))
        if p_el is None:
            boxes = item.select(".price-box")
            if boxes and not boxes[0].select_one("span.old-price"):
                p_el = boxes[0].select_one("span.price")
        i_el = item.select_one("img.product-image-photo") or item.select_one("img[src]")

        name = n_el.get_text(" ", strip=True) if n_el else ""
        price = p_el.get_text(strip=True) if p_el else ""
        img = ""
        if i_el:
            img = i_el.get("src") or i_el.get("data-src") or ""
            if img:
                img = urljoin(BASE, img)
        url = urljoin(base_url, a_el["href"]) if a_el and a_el.get("href") else base_url
        ean = ""
        pid_el = item.find(attrs={"data-product-id": True})
        sku = str(pid_el.get("data-product-id", "")) if pid_el else ""
        if name and price:
            out.append({"nombre": name, "precio": price, "imagen": img,
                        "url": url, "ean": ean, "sku": sku})
    return out


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    prods = _parse_jsonld(soup, base_url)
    if not prods:
        prods = _parse_css(soup, base_url)
    return prods


def _page_urls(soup, cat_url, max_pages=20):
    """URLs de las páginas siguientes del listado (Magento ?p=N)."""
    pages = set()
    for a in soup.select(".pages a[href], a.page[href], li.item.pages-item-next a[href]"):
        href = a.get("href") or ""
        if not href:
            continue
        full = urljoin(cat_url, href)
        q = dict(parse_qsl(urlparse(full).query))
        if q.get("p", "1") not in ("", "1"):
            pages.add(full)
    if not pages:
        total = 0
        tb = soup.select_one(".toolbar-amount")
        if tb:
            m = re.search(r"(\d+)\s*$", tb.get_text(" ", strip=True).replace(".", ""))
            if m:
                total = int(m.group(1))
        if total > 32:
            last = min(max_pages, (total + 31) // 32)
            for n in range(2, last + 1):
                pages.add(_with_page(cat_url, n))
    out = sorted(pages, key=lambda u: int(dict(parse_qsl(urlparse(u).query)).get("p", 1)))
    return out[:max_pages]


def _with_page(url, n):
    parts = urlparse(url)
    q = dict(parse_qsl(parts.query))
    q["p"] = str(n)
    return urlunparse(parts._replace(query=urlencode(q)))


# ── contrato KSD ──────────────────────────────────────────────────────────

async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    soup = BeautifulSoup(html, "lxml")
    return _page_urls(soup, cat_url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=25) as cli:
        r = cli.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/componentes-pc.html"
    print(json.dumps(scrape(target), ensure_ascii=False))
