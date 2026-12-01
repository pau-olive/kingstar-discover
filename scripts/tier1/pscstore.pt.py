# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: pscstore.pt
# tecnica: HTML estatico PrestaShop 1.7 (article.product-miniature) + JSON-LD ItemList
#          para el nombre completo (el h3 del listado sale truncado con "...").
import json, re, sys
import httpx
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse, parse_qs, urlencode, urlunparse

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-PT,pt;q=0.9,en;q=0.8",
}
BASE = "https://pscstore.pt"
MAX_PAGES = 6          # tope de paginas por categoria en scrape()


def _ldjson_names(soup):
    """{url_producto: nombre_completo} sacado del ItemList de JSON-LD."""
    names = {}
    for sc in soup.select('script[type="application/ld+json"]'):
        raw = sc.string or sc.get_text() or ""
        raw = raw.strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        for block in (data if isinstance(data, list) else [data]):
            if not isinstance(block, dict):
                continue
            if block.get("@type") != "ItemList":
                continue
            for it in block.get("itemListElement") or []:
                if not isinstance(it, dict):
                    continue
                u = it.get("url") or ""
                n = it.get("name") or ""
                if u and n:
                    names[u.split("?")[0].rstrip("/")] = n.strip()
    return names


def _ean_from_url(url):
    m = re.search(r"-(\d{13})\.html", url)
    return m.group(1) if m else ""


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    ld = _ldjson_names(soup)
    out = []
    for item in soup.select("article.product-miniature, div.thumbnail-container"):
        a_el = item.select_one("h3.product-title a[href]") or item.select_one("a.product-thumbnail[href]") \
            or item.select_one("a[href]")
        u = urljoin(BASE, a_el["href"]) if a_el and a_el.get("href") else base_url
        key = u.split("?")[0].rstrip("/")

        img_el = item.select_one("img[src]") or item.select_one("img[data-src]")
        img = ""
        alt = ""
        if img_el:
            img = img_el.get("src") or img_el.get("data-src") or img_el.get("data-full-size-image-url") or ""
            if img:
                img = urljoin(BASE, img)
            alt = (img_el.get("alt") or "").strip()

        # nombre: JSON-LD (completo) > alt de la imagen (completo) > h3 (truncado)
        h3_el = item.select_one("h3.product-title") or item.select_one("h3")
        h3 = h3_el.get_text(" ", strip=True) if h3_el else ""
        nombre = ld.get(key) or alt or h3

        p_el = (item.select_one("span.price")
                or item.select_one(".product-price-and-shipping span.price")
                or item.select_one(".product-price"))
        precio = p_el.get_text(" ", strip=True) if p_el else ""
        if not precio:
            r_el = item.select_one("span.regular-price")
            precio = r_el.get_text(" ", strip=True) if r_el else ""

        art = item if item.name == "article" else (item.find_parent("article") or item)
        asin = str(art.get("data-id-product") or "")
        if not asin:
            m = re.search(r"/(\d+)-", u)
            asin = m.group(1) if m else ""

        if nombre and precio:
            out.append({"nombre": nombre, "precio": precio, "imagen": img,
                        "url": u, "asin": asin, "ean": _ean_from_url(u)})

    # dedup por url conservando el orden
    seen, uniq = set(), []
    for p in out:
        if p["url"] in seen:
            continue
        seen.add(p["url"])
        uniq.append(p)
    return uniq


def _next_pages(html, cat_url):
    """URLs ?page=N (N>=2) que anuncia la paginacion de PrestaShop."""
    soup = BeautifulSoup(html, "lxml")
    pages = set()
    for a in soup.select("nav.pagination ul.page-list a[href], nav.pagination a.js-search-link[href]"):
        href = urljoin(cat_url, a["href"])
        q = parse_qs(urlparse(href).query)
        try:
            n = int((q.get("page") or ["1"])[0])
        except ValueError:
            continue
        if n >= 2:
            pages.add((n, href))
    return [u for _, u in sorted(pages)]


def _page_url(cat_url, n):
    parts = urlparse(cat_url)
    q = parse_qs(parts.query)
    q["page"] = [str(n)]
    return urlunparse(parts._replace(query=urlencode(q, doseq=True)))


# ---------------- puntos de entrada del contrato KSD ----------------

async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    urls = [cat_url] + _next_pages(html, cat_url)
    seen, out = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out[:MAX_PAGES]


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as cli:
        r = cli.get(url)
        r.raise_for_status()
        prods = _parse(r.text, url)
        todo = [u for u in _next_pages(r.text, url) if u != url][:MAX_PAGES - 1]
        seen = {p["url"] for p in prods}
        for pu in todo:
            try:
                rp = cli.get(pu)
                rp.raise_for_status()
            except Exception:
                break
            nuevos = [p for p in _parse(rp.text, pu) if p["url"] not in seen]
            if not nuevos:
                break
            seen.update(p["url"] for p in nuevos)
            prods.extend(nuevos)
    return prods


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else BASE + "/229-placas-graficas"
    print(json.dumps(scrape(url), ensure_ascii=False))
