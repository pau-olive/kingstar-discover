# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: lojashampoo.pt
# NOTA: OpenCart + LiteSpeed. El plan avisaba de WAF LiteSpeed bloqueando IPs de
# datacenter, pero con cabeceras de navegador completas devuelve 200 (probado).
# Cada tarjeta (div.product-cols) lleva un JSON en data-ga4-item con nombre,
# precio numerico, EAN e imagen -> es la fuente primaria (mas estable que el CSS).
# Fallback a selectores CSS si el atributo desaparece.
# Si el WAF llegara a dar 403/503, scrape() reintenta con Playwright.
import json
import re
import sys
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.lojashampoo.pt"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "pt-PT,pt;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Referer": BASE + "/",
}


def _fmt_price(value):
    try:
        return "€{:.2f}".format(float(value))
    except (TypeError, ValueError):
        return ""


def _from_ga4(item):
    """Lee el JSON de data-ga4-item de la tarjeta (nombre, precio, EAN, imagen)."""
    holder = item.select_one("[data-ga4-item]")
    if not holder:
        return {}
    raw = holder.get("data-ga4-item") or ""
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        "nombre": (data.get("item_name") or "").strip(),
        "precio": _fmt_price(data.get("price")),
        "imagen": (data.get("image") or "").strip(),
        "ean": str(data.get("product_ean") or "").strip(),
    }


def _css_price(item):
    """Precio de venta visible. price-sales es el real; price-new es el PVPR."""
    el = (item.select_one(".price-group .price.price-sales")
          or item.select_one(".price-group .price:not(.price-new)")
          or item.select_one(".price"))
    if not el:
        return ""
    txt = el.get_text(strip=True)
    txt = re.sub(r"\s*PVPR\s*$", "", txt).strip()
    return txt


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out = []
    seen = set()
    for item in soup.select("div.product-cols"):
        info = _from_ga4(item)

        # h4.name es el nombre mostrado (con acentos); item_name del ga4 viene
        # sin acentos, asi que solo se usa de reserva.
        n_el = item.select_one("h4.name")
        n = n_el.get_text(strip=True) if n_el else ""
        if not n:
            n = info.get("nombre") or ""

        p = info.get("precio") or _css_price(item)

        i = info.get("imagen") or ""
        if not i:
            img_el = item.select_one(".image img")
            if img_el:
                i = (img_el.get("src") or img_el.get("data-src")
                     or img_el.get("data-original") or "")
        if i.startswith("//"):
            i = "https:" + i
        elif i:
            i = urljoin(BASE, i)

        a_el = item.select_one(".image a[href]") or item.select_one("a[href]")
        u = urljoin(base_url or BASE, a_el["href"]) if a_el else (base_url or BASE)

        if not (n or p):
            continue
        key = (n, u)
        if key in seen:
            continue
        seen.add(key)

        prod = {"nombre": n, "precio": p, "imagen": i, "url": u}
        ean = info.get("ean") or ""
        if ean and ean.lower() not in ("none", "null", "0"):
            prod["ean"] = ean
        out.append(prod)
    return out


def _next_pages(html, cat_url, limit=3):
    """URLs de las paginas siguientes (?page=N) a partir del paginador."""
    soup = BeautifulSoup(html, "lxml")
    urls = []
    for a in soup.select("ul.pagination a[href]"):
        href = urljoin(cat_url, a["href"])
        if "page=" not in href:
            continue
        m = re.search(r"[?&]page=(\d+)", href)
        if not m or int(m.group(1)) < 2:
            continue
        if href not in urls:
            urls.append(href)
    urls.sort(key=lambda h: int(re.search(r"[?&]page=(\d+)", h).group(1)))
    return urls[:limit]


async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    return _next_pages(html, cat_url or page.url)


def _scrape_playwright(url):
    """Ultimo recurso si el WAF de LiteSpeed corta las peticiones httpx."""
    import asyncio

    from playwright.async_api import async_playwright

    async def _run():
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage",
                      "--disable-blink-features=AutomationControlled"],
            )
            ctx = await browser.new_context(
                user_agent=HEADERS["User-Agent"], locale="pt-PT",
                viewport={"width": 1366, "height": 900},
            )
            pg = await ctx.new_page()
            await pg.goto(url, wait_until="domcontentloaded", timeout=45000)
            try:
                await pg.wait_for_selector("div.product-cols", timeout=15000)
            except Exception:
                pass
            html = await pg.content()
            await browser.close()
            return _parse(html, url)

    return asyncio.run(_run())


def scrape(url):
    try:
        r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=30)
        if r.status_code >= 400:
            raise httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request,
                                        response=r)
        prods = _parse(r.text, str(r.url))
        if prods:
            return prods
    except Exception:
        prods = []
    try:
        return _scrape_playwright(url)
    except Exception:
        return prods


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else BASE + "/cabelo"
    print(json.dumps(scrape(url), ensure_ascii=False))
