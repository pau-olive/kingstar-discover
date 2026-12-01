# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: alternate.de
# sel_container: a.productBox
# nota: el listado de categoria usa <a class="card ... productBox">; el precio de venta
#       es span.price (el tachado vive en div.campaign-timer-striked-price-section y se
#       excluye a proposito). La portada solo tiene carruseles (div.product-carousel-card),
#       no sirve como listado.
import json, re, sys
import httpx
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
           "Accept-Language": "de-DE,de;q=0.9",
           "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
BASE = "https://www.alternate.de"
MAX_PAGES = 10


def _clean(txt):
    return re.sub(r"\s+", " ", (txt or "").replace("­", "").replace(" ", " ")).strip()


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out = []
    for item in soup.select("a.productBox"):
        n_el = item.select_one("div.product-name")
        sub_el = item.select_one(".product-name-sub")
        img_el = item.select_one("img.productPicture") or item.select_one("img[src]")
        # precio de VENTA: span.price. El tachado esta en
        # div.campaign-timer-striked-price-section, que nunca es un span.price.
        p_el = item.select_one("span.price")

        nombre = _clean(n_el.get_text(" ", strip=True)) if n_el else ""
        sub = _clean(sub_el.get_text(" ", strip=True)) if sub_el else ""
        if sub and sub.lower() not in nombre.lower():
            nombre = (nombre + " " + sub).strip()
        if not nombre and img_el:
            nombre = _clean(img_el.get("alt"))

        precio = _clean(p_el.get_text(" ", strip=True)) if p_el else ""

        imagen = ""
        if img_el:
            imagen = (img_el.get("src") or img_el.get("data-src")
                      or img_el.get("data-original") or "")
            if imagen.startswith("//"):
                imagen = "https:" + imagen
            elif imagen:
                imagen = urljoin(BASE, imagen)

        href = item.get("href") or ""
        url = urljoin(BASE, href) if href else base_url

        if nombre and precio:
            out.append({"nombre": nombre[:200], "precio": precio,
                        "imagen": imagen, "url": url})
    return out


def _page_url(cat_url, n):
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"]
    q.append(("page", str(n)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def _listing_urls(html, cat_url):
    """URLs de las paginas 2..N del listado (?page=N, verificado: no solapan)."""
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
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=25)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/PC-Gehäuse"
    print(json.dumps(scrape(u), ensure_ascii=False))
