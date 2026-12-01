# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: proshop.se
#
# Proshop.se - HTML estatico, httpx basta (antes estaba en tier2 con Playwright).
#
# PRECIO: se toma SIEMPRE el precio CON IVA (inkl. moms, 25% SE).
#   <span class="site-currency-lg">279,00 kr</span>        <- con IVA  (el que emitimos)
#   <span class="hidden-xs">(223,20 kr)</span>             <- SIN IVA  (exkl. moms) -> IGNORAR
#   <div class="presales-price"><span class="site-currency-pre">449,00 kr</span>  <- tachado "Normalpris" -> IGNORAR
# Verificado contra ficha /Byggset/.../3483885: PDP = "Normalpris 449,00 kr / 279,00 kr /
# 223,20 kr exkl. moms" y JSON-LD offers.price = "279.00" SEK  == site-currency-lg.
#
# NOMBRE: h2[product-display-name]; se valida con el JSON GA4 base64 de
#   ul.site-productlist-container[data-gtm] (item_name completo + price bruto).
# IMAGEN: lazy-load real -> la mayoria de <img> no tienen src, solo data-src.
#   El path /Images/174x116/<f> es un redimensionador parametrico: se sube a 640x480.
# EAN/ASIN: el listado NO expone GTIN (solo esta en el JSON-LD de la ficha).
#   No se inventa nada: no se emiten esos campos.
# PAGINACION: ?pn=N (verificado: pn=1 vs pn=2 -> 0 productos solapados).
import base64
import json
import re
import sys
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.proshop.se"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "sv-SE,sv;q=0.9,en;q=0.7",
}

SEL_SCOPE = "ul.site-productlist-container"      # acota: fuera carruseles/cross-sell
SEL_ITEM = "li.site-productlist-item"
SEL_NOMBRE = "h2[product-display-name]"
SEL_PRECIO = "span.site-currency-lg"             # CON IVA (no .site-currency-pre ni .hidden-xs)
SEL_URL = "a.site-product-link"
IMG_ATTRS = ("src", "data-src", "data-original", "data-lazy", "data-srcset")
_IMG_SIZE = re.compile(r"/Images/\d+x\d+/")
_NUM = re.compile(r"\d")


def _gtm_items(soup):
    """{item_id: {'name':..., 'price': float}} del payload GA4 view_item_list."""
    out = {}
    for ul in soup.select(SEL_SCOPE + "[data-gtm]"):
        raw = ul.get("data-gtm") or ""
        try:
            data = base64.b64decode(raw + "=" * (-len(raw) % 4))
        except Exception:
            continue
        for enc in ("utf-8", "cp1252", "latin-1"):
            try:
                txt = data.decode(enc)
                break
            except UnicodeDecodeError:
                txt = None
        if not txt:
            continue
        try:
            items = json.loads(txt).get("ecommerce", {}).get("items", [])
        except Exception:
            continue
        for it in items:
            pid = str(it.get("item_id") or "").strip()
            if pid:
                out[pid] = {"name": (it.get("item_name") or "").strip(),
                            "price": it.get("price")}
    return out


def _pid_from_href(href):
    m = re.search(r"/(\d+[a-z]?)(?:[/?#]|$)", href or "")
    return m.group(1) if m else ""


def _img_from(item, base_url):
    img = item.select_one("div.mr-2 a img") or item.select_one("a.show img") or item.select_one("img")
    if not img:
        return ""
    src = ""
    for attr in IMG_ATTRS:
        v = (img.get(attr) or "").strip()
        if v:
            src = v.split(",")[0].strip().split(" ")[0] if "srcset" in attr else v
            break
    if not src:
        ss = (img.get("srcset") or "").strip()
        if ss:
            src = ss.split(",")[0].strip().split(" ")[0]
    if not src:
        return ""
    src = _IMG_SIZE.sub("/Images/640x480/", src)       # 174x116 -> imagen util
    if src.startswith("//"):
        src = "https:" + src
    return urljoin(base_url or BASE, src)


def _fmt_price(val):
    try:
        f = float(val)
    except (TypeError, ValueError):
        return ""
    return ("%.2f" % f).replace(".", ",") + " kr"


def _parse(html, base_url=BASE):
    soup = BeautifulSoup(html, "lxml")
    gtm = _gtm_items(soup)
    scopes = soup.select(SEL_SCOPE)
    items = []
    for sc in scopes:
        items.extend(sc.select(SEL_ITEM))
    if not items:                                  # por si cambia el <ul>
        items = soup.select(SEL_ITEM)

    out, seen = [], set()
    for item in items:
        a_el = item.select_one(SEL_URL) or item.select_one("a.show[href]")
        href = (a_el.get("href") if a_el else "") or ""
        u = urljoin(base_url or BASE, href) if href else (base_url or BASE)
        pid = _pid_from_href(href)
        g = gtm.get(pid, {})

        n_el = item.select_one(SEL_NOMBRE)
        n = n_el.get_text(" ", strip=True) if n_el else ""
        if not n or n.endswith(("...", "…")):
            n = g.get("name") or n
        if not n and a_el is not None and a_el.get("title"):
            n = a_el["title"].strip()
        n = re.sub(r"\s+", " ", n).strip()

        p = ""
        p_el = item.select_one(SEL_PRECIO)
        if p_el is not None:
            p = p_el.get_text(" ", strip=True)
        if not p or not _NUM.search(p):
            p = _fmt_price(g.get("price"))
        p = re.sub(r"\s+", " ", p.replace("\xa0", " ")).strip()

        i = _img_from(item, base_url)

        if (n or p) and u not in seen:
            seen.add(u)
            out.append({"nombre": n, "precio": p, "imagen": i, "url": u})
    return out


def _page_urls(html, cat_url, max_pages=10):
    """URLs de las paginas de listado (?pn=N). Verificado: sin solape entre pn=1 y pn=2."""
    soup = BeautifulSoup(html, "lxml")
    last = 1
    for a in soup.select("a[href]"):
        m = re.search(r"[?&]pn=(\d+)", a.get("href") or "")
        if m:
            last = max(last, int(m.group(1)))
    parts = urlsplit(cat_url or BASE)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "pn"]
    urls = []
    for n in range(1, min(last, max_pages) + 1):
        qq = q if n == 1 else q + [("pn", str(n))]
        urls.append(urlunsplit((parts.scheme or "https", parts.netloc or "www.proshop.se",
                                parts.path, urlencode(qq), "")))
    return urls


# ---------- contrato KSD ----------
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _page_urls(html, cat_url or page.url)


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        r.raise_for_status()
        return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/Grafikkort"
    print(json.dumps(scrape(u), ensure_ascii=False))
