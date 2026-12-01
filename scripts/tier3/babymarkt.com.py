# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: babymarkt.com
# sel_container: li[data-test-id="listing-productCard-div"]
# fuente: JSON-LD ItemList (SSR Nuxt/SCAYLE) + brand del card del listado
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.babymarkt.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9",
}
# contenedor real del listado (el registry decia "article": en esta web no existe
# ni un solo <article>, los productos son <li data-test-id="listing-productCard-div">)
SEL_CARD = 'li[data-test-id="listing-productCard-div"]'
MAX_PAGES = 5


def _money(value):
    """79.69 -> '79,69 €' (formato tal cual lo pinta la web)."""
    try:
        return f"{float(value):.2f}".replace(".", ",") + " €"
    except (TypeError, ValueError):
        return ""


def _big_image(url):
    """El src del <img> del listado es un placeholder de 10x10 px
    (?quality=50&width=10&height=10). Lo reescribimos a tamano util."""
    if not url:
        return ""
    if url.startswith("//"):
        url = "https:" + url
    parts = urlsplit(url)
    if not parts.query:
        return url
    q = dict(parse_qsl(parts.query))
    if "width" in q or "height" in q:
        q["width"] = "600"
        q["height"] = "600"
        q["quality"] = "80"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def _iter_ld(soup):
    for sc in soup.select('script[type="application/ld+json"]'):
        raw = sc.string or sc.get_text() or ""
        raw = raw.strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        for node in (data.get("@graph") or [data]) if isinstance(data, dict) else data:
            if isinstance(node, dict):
                yield node


def _cards_from_dom(soup):
    """Mapa path-del-producto -> {marca, precio, imagen} leido del card del listado.
    Scope acotado a los <li> del listado: los carruseles de cross-sell y los
    bloques de contenido/banner no son <li data-test-id=listing-productCard-div>.
    """
    out = {}
    order = []
    for card in soup.select(SEL_CARD):
        a_el = card.select_one('a[href*="/p/"]')
        href = a_el.get("href") if a_el else ""
        path = urlsplit(urljoin(BASE, href)).path if href else ""

        # brandName viene a veces como "Britax Römer - Britax Römer Diamond";
        # nos quedamos con el fabricante (1er tramo) y sin (R)/(TM)
        brand_el = card.select_one('[data-test-id="brandName"]')
        brand = brand_el.get_text(strip=True) if brand_el else ""
        brand = re.split(r"\s+-\s+", brand)[0].strip().strip("®™").strip()

        name_el = card.select_one("p.line-clamp-2") or card.select_one("[aria-label]")
        name = (name_el.get_text(strip=True) if name_el and name_el.name == "p"
                else (name_el.get("aria-label", "") if name_el else ""))

        # PRECIO: dentro de [data-test-id=product-price] hay DOS numeros:
        #   <span class="line-through">UVP 99,90 €</span>  <- PVP tachado, NO vale
        #   <div class="font-mikado font-black ...">79,69 €</div>  <- precio real
        # (en producto sin rebaja solo esta el segundo, sin la clase text-sale-100)
        precio = ""
        pbox = card.select_one('[data-test-id="product-price"]')
        if pbox:
            box = BeautifulSoup(str(pbox), "lxml")
            for strike in box.select(".line-through, del, s"):
                strike.decompose()
            cur = box.select_one("div.font-mikado")
            txt = cur.get_text(" ", strip=True) if cur else box.get_text(" ", strip=True)
            m = re.search(r"\d[\d.\s]*,\d{2}\s*€", txt) or re.search(r"\d[\d.,]*\s*€", txt)
            precio = m.group(0).strip() if m else ""

        img_el = card.select_one("img[src], img[data-src]")
        imagen = ""
        if img_el:
            imagen = _big_image(img_el.get("src") or img_el.get("data-src") or "")

        info = {"marca": brand, "nombre": name, "precio": precio, "imagen": imagen}
        if path:
            out[path] = info
        order.append(info)
    return out, order


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    dom_by_path, dom_order = _cards_from_dom(soup)
    out = []
    vistos = set()

    for node in _iter_ld(soup):
        if node.get("@type") != "ItemList":
            continue
        for pos, el in enumerate(node.get("itemListElement") or []):
            item = el.get("item") if isinstance(el, dict) else None
            if not isinstance(item, dict) or item.get("@type") != "Product":
                continue
            url = (item.get("@id") or item.get("url") or "").split("#")[0]
            url = urljoin(BASE, url) if url else base_url
            path = urlsplit(url).path
            dom = dom_by_path.get(path) or (dom_order[pos] if pos < len(dom_order) else {})

            nombre = (item.get("name") or dom.get("nombre") or "").strip()
            marca = (dom.get("marca") or "").strip()
            if marca and marca.lower() not in nombre.lower():
                nombre = f"{marca} {nombre}".strip()

            offers = item.get("offers") or {}
            if isinstance(offers, list):
                offers = offers[0] if offers else {}
            precio = _money(offers.get("lowPrice", offers.get("price")))
            if not precio:
                precio = dom.get("precio", "")

            imagen = item.get("image") or ""
            if isinstance(imagen, list):
                imagen = imagen[0] if imagen else ""
            if isinstance(imagen, dict):
                imagen = imagen.get("url", "")
            imagen = _big_image(imagen) or dom.get("imagen", "")

            if url in vistos:
                continue
            vistos.add(url)
            if nombre and precio:
                # sin gtin/ean fiable en la web: no se inventa asin ni ean
                out.append({"nombre": nombre, "precio": precio,
                            "imagen": imagen, "url": url})

    if out:
        return out

    # respaldo: sin JSON-LD, directo del DOM del listado
    for card in soup.select(SEL_CARD):
        a_el = card.select_one('a[href*="/p/"]')
        url = urljoin(BASE, a_el["href"]) if a_el else base_url
        info = dom_by_path.get(urlsplit(url).path, {})
        nombre = " ".join(x for x in (info.get("marca"), info.get("nombre")) if x).strip()
        precio = info.get("precio", "")
        if nombre and precio and url not in vistos:
            vistos.add(url)
            out.append({"nombre": nombre, "precio": precio,
                        "imagen": info.get("imagen", ""), "url": url})
    return out


def _page_urls(html, cat_url):
    """URLs de paginas siguientes. El paginador son <a data-type="page" value="N">
    y ?page=N SI funciona (pagina 2 de /de/sale/unterwegs/ no solapa con la 1)."""
    soup = BeautifulSoup(html, "lxml")
    maxp = 1
    for a_el in soup.select('a[data-type="page"][value]'):
        try:
            maxp = max(maxp, int(a_el.get("value")))
        except (TypeError, ValueError):
            pass
    if maxp == 1:
        for a_el in soup.select('a[href*="page="]'):
            m = re.search(r"[?&]page=(\d+)", a_el.get("href", ""))
            if m:
                maxp = max(maxp, int(m.group(1)))
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"]
    urls = []
    for n in range(2, min(maxp, MAX_PAGES) + 1):
        urls.append(urlunsplit((parts.scheme, parts.netloc, parts.path,
                                urlencode(q + [("page", str(n))]), "")))
    return urls


async def extract_products(page):          # <- lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):   # <- fase DISCOVER (paginacion)
    html = await page.content()
    return [cat_url] + _page_urls(html, cat_url)


def scrape(url):                           # <- para probar y para standalone
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=30)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else BASE + "/de/sale/unterwegs/"
    print(json.dumps(scrape(url), ensure_ascii=False))
