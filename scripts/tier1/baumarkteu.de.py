# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: baumarkteu.de
# sel_container: ul.product-grid div.product-wrapper
#
# Tienda OpenCart alemana (bricolaje/jardin). Notas de auditoria:
#  - Los rebajados traen <div class="price"><span class="price-old">209,19 €</span>
#    <span class="price-new">138,90 €</span></div>. El bueno es price-new
#    (verificado en la ficha: span.sellPrice = 138,90 €; price-old es el tachado).
#  - Dentro de div.image hay primero un div.manufacturer_logo > img (logo de marca
#    60x35). La imagen del producto es el img hijo DIRECTO del <a>.
#  - item_id de data-gtm es el id interno de OpenCart: NO es EAN, no se emite.
#    El gtin solo existe en el JSON-LD de la ficha, no en el listado.
#  - No hay precios por unidad de medida (€/m², €/kg) en los listados.
#  - Paginacion real por ?page=N (p1 y p2 no solapan).
import html as _html
import json, re, sys
import httpx
from bs4 import BeautifulSoup
from urllib.parse import urljoin

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
           "Accept-Language": "de-DE,de;q=0.9"}
BASE = "https://www.baumarkteu.de"
_PRICE_RE = re.compile(r"\d[\d.\s]*,\d{2}\s*€")


def _abs(u):
    if not u:
        return ""
    if u.startswith("//"):
        return "https:" + u
    return urljoin(BASE, u)


def _price(item):
    """Precio de venta: price-new si esta rebajado; si no, el texto de div.price.
    Nunca price-old (el tachado)."""
    box = item.select_one("div.price")
    if not box:
        return ""
    new = box.select_one("span.price-new, span.sellPrice")
    if new:
        txt = new.get_text(" ", strip=True)
    else:
        # quitar el tachado por si apareciese sin price-new al lado
        clone = BeautifulSoup(str(box), "lxml")
        for bad in clone.select("span.price-old, .price-old, del, s"):
            bad.decompose()
        txt = clone.get_text(" ", strip=True)
    m = _PRICE_RE.search(txt)
    return m.group(0).strip() if m else txt.strip()


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out = []
    # acotado al grid del listado: deja fuera carruseles de cross-sell
    scope = soup.select("ul.product-grid div.product-wrapper") or \
        soup.select("div.product-wrapper")
    for item in scope:
        gtm = {}
        g_el = item.select_one("a.addToCart[data-gtm]")
        if g_el:
            try:
                gtm = json.loads(g_el["data-gtm"])
            except Exception:
                gtm = {}

        n_el = item.select_one("div.name h2, div.name h3, div.name")
        nombre = n_el.get_text(" ", strip=True) if n_el else ""
        # nombre completo del data-gtm si el del DOM viene cortado
        full = _html.unescape(str(gtm.get("item_name") or "")).strip()
        truncado = nombre.rstrip(". ").endswith(("…", "..")) or nombre.endswith("...")
        if full and (not nombre or truncado):
            nombre = full
        if not nombre:
            img = item.select_one("div.image a > img[alt]")
            nombre = (img.get("alt") or "").strip() if img else ""

        precio = _price(item)
        if not precio and gtm.get("price") is not None:
            precio = ("%.2f" % float(gtm["price"])).replace(".", ",") + " €"

        img_el = item.select_one("div.image a > img") or \
            item.select_one("img:not(.manufacturer_logo img)")
        imagen = ""
        if img_el:
            imagen = _abs(img_el.get("src") or img_el.get("data-src") or
                          img_el.get("data-original") or "")

        a_el = item.select_one("div.image a[href]") or item.select_one("a[href]")
        url = _abs(a_el["href"]) if a_el and a_el.get("href") else base_url

        if nombre and precio:
            out.append({"nombre": nombre, "precio": precio,
                        "imagen": imagen, "url": url})
    return out


def _page_urls(html, cat_url, limit=5):
    soup = BeautifulSoup(html, "lxml")
    urls, seen = [], {cat_url}
    for a in soup.select(".pagination a[href]"):
        u = _abs(a["href"])
        if "page=" in u and u not in seen:
            seen.add(u)
            urls.append(u)
        if len(urls) >= limit:
            break
    return urls


async def extract_products(page):          # <- lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return [cat_url] + _page_urls(html, cat_url)


def scrape(url):                           # <- para probar y para standalone
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=25)
    return _parse(r.text, url)


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else BASE + "/garten/"
    print(json.dumps(scrape(url), ensure_ascii=False))
