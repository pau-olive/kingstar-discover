# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: alternate.it
# sel_container: div.listing-container a.productBox
# nota: hermana de alternate.de (misma plataforma JSF). El listado de categoria SI
#       llega en el HTML servido: lo que no llega son las portadas/hubs y las
#       paginas de ofertas, que solo tienen carruseles por JS (por eso se descarto
#       en el barrido automatico). Se acota a div.listing-container para dejar
#       fuera los carruseles de cross-sell (div.product-carousel-card).
#       Precio de VENTA = span.price. El tachado vive en
#       div.campaign-timer-striked-price-section (y en rebajas aparece PRIMERO
#       dentro de campaign-timer-price-section), que nunca es un span.price.
#       Verificado contra ficha: listado == PDP.
#       Sin ean/asin: la tarjeta no publica GTIN y el id de la URL
#       (/html/product/100181172) es interno de Alternate.
import json, re, sys
import httpx
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
           "Accept-Language": "it-IT,it;q=0.9",
           "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
BASE = "https://www.alternate.it"
MAX_PAGES = 8
SCRAPE_PAGES = 2


def _clean(txt):
    return re.sub(r"\s+", " ", (txt or "").replace("­", "").replace(" ", " ")).strip()


def _cards(soup):
    """Solo las tarjetas del listado, nunca los carruseles de la portada."""
    scope = soup.select("div.listing-container")
    if scope:
        out = []
        for sc in scope:
            out.extend(sc.select("a.productBox"))
        if out:
            return out
    return soup.select("a.productBox")


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out, vistos = [], set()
    for item in _cards(soup):
        n_el = item.select_one("div.product-name")
        sub_el = item.select_one(".product-name-sub")
        img_el = item.select_one("img.productPicture") or item.select_one("img[src]")
        p_el = item.select_one("span.price")

        nombre = _clean(n_el.get_text(" ", strip=True)) if n_el else ""
        sub = _clean(sub_el.get_text(" ", strip=True)) if sub_el else ""
        if sub and sub.lower() not in nombre.lower():
            nombre = (nombre + " " + sub).strip()
        if not nombre and img_el:
            nombre = _clean(img_el.get("alt"))

        precio = _clean(p_el.get_text(" ", strip=True)) if p_el else ""
        # el simbolo se conserva tal cual ("€ 66,90"); solo se limpia ruido
        precio = re.sub(r"\s*(?:En stock|Op voorraad|Disponibile|En rupture|"
                        r"Auf Lager|Non disponibile).*$", "", precio, flags=re.I).strip()
        if precio and not any(c.isdigit() for c in precio):
            precio = ""

        imagen = ""
        if img_el:
            imagen = (img_el.get("src") or img_el.get("data-src")
                      or img_el.get("data-original") or "")
            if imagen.startswith("//"):
                imagen = "https:" + imagen
            elif imagen:
                imagen = urljoin(BASE, imagen)
            if imagen.startswith("data:"):
                imagen = ""

        href = item.get("href") or ""
        url = urljoin(BASE, href) if href else base_url

        if nombre and precio and url not in vistos:
            vistos.add(url)
            out.append({"nombre": nombre[:200], "precio": precio,
                        "imagen": imagen, "url": url})
    return out


def _page_url(cat_url, n):
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"]
    q.append(("page", str(n)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def _listing_urls(html, cat_url):
    nums = {int(m) for m in re.findall(r"[?&]page=(\d{1,4})", html)}
    last = max(nums) if nums else 1
    return [_page_url(cat_url, n) for n in range(2, min(last, MAX_PAGES) + 1)]


async def extract_products(page):           # <- lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _listing_urls(html, cat_url)


def scrape(url):                            # <- para probar y para standalone
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as cli:
        r = cli.get(url)
        r.raise_for_status()
        todos = _parse(r.text, str(r.url))
        if "page=" not in url:
            for extra in _listing_urls(r.text, url)[:SCRAPE_PAGES - 1]:
                try:
                    r2 = cli.get(extra)
                    if r2.status_code != 200:
                        continue
                    nuevos = _parse(r2.text, str(r2.url))
                except Exception:
                    continue
                vistos = {p["url"] for p in todos}
                nuevos = [p for p in nuevos if p["url"] not in vistos]
                if not nuevos:
                    break
                todos.extend(nuevos)
    return todos


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/Alloggiamento-del-PC"
    print(json.dumps(scrape(u), ensure_ascii=False))
