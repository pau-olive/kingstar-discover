# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: madridhifi.com
# tecnica: Next.js App Router (RSC). El listado viaja YA SERVIDO dentro del
#          payload "flight" (`self.__next_f.push([1,"..."])`) en la clave
#          "initialProducts": lista de objetos con title/price/priceBefore/url/
#          image/refurbished. Se reconstruye el flight concatenando los trozos y
#          se parsea con JSONDecoder.raw_decode. Es el ancla ESTABLE: el tema es
#          Tailwind y las clases del DOM (text-[18px], font-roboto-bold...) rotan
#          al recompilar, por eso NO se cablean. Hay un parser DOM de respaldo
#          anclado a #product-list-container + a[href^="/p/"].
#          Precio de venta = "price" (CON IVA, tvaTx 21; priceNoTax va aparte);
#          "priceBefore" es el TACHADO y nunca se emite.
#          Paginacion ?page=N (initialPagination: {total, current, rpp:50}),
#          comprobado que la pagina 2 NO solapa con la 1.
#          Sin EAN: el campo "barcode" del listado viene vacio en las 3
#          categorias medidas (si esta en la ficha, pero no se piden fichas).
#          NUNCA emite "asin" (prodRowid es un id interno).
#
# VERIFICACION DE PRECIO (02/10/2026)
#   https://www.madridhifi.com/p/behringer-pk108a
#   listado 94 € ficha 94 € (JSON-LD Offer price "94.00"; tachado 149 €;
#   priceNoTax 77,69 + IVA 21% = 94,00 -> el emitido es el de venta con IVA)
#   Categoria del listado: https://www.madridhifi.com/sonido/
#   Paginacion: /sonido/ pag.1 -> behringer-pk108a, wiibo-neo-100...
#               /sonido/?page=2 -> behringer-go-cam-wireless, audibax-AWM-M1T...
#               (0 solapamiento, initialPagination.current pasa de 1 a 2)
import json
import re
import sys
import time
from urllib.parse import urljoin, urlparse, urlencode, parse_qsl, urlunparse

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.madridhifi.com"
MAX_PAGES = 4

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
    "Accept-Language": "es-ES,es;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "Cache-Control": "max-age=0",
    "sec-ch-ua": '"Chromium";v="140", "Not=A?Brand";v="24", "Google Chrome";v="140"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Priority": "u=0, i",
}

_CHUNK_RE = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')
_PRICE_TXT_RE = re.compile(r"^\s*\d[\d.\s]*(?:,\d{1,2})?\s*€\s*$")
_DEC = json.JSONDecoder()


# --------------------------------------------------------------- utilidades
def _flight(html):
    """Reconstruye el payload RSC a partir de los trozos self.__next_f.push."""
    parts = []
    for raw in _CHUNK_RE.findall(html):
        try:
            parts.append(json.loads(raw))
        except Exception:
            continue
    return "".join(parts)


def _fmt_price(v):
    """Devuelve el precio como lo pinta la web: '94 €' / '149,99 €'."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return ""
    if f <= 0:
        return ""
    if abs(f - round(f)) < 0.005:
        return "%d €" % int(round(f))
    return ("%.2f" % f).replace(".", ",") + " €"


def _clean_name(p):
    n = (p.get("title") or p.get("label") or "").strip()
    n = re.sub(r"\s+", " ", n)
    if not n:
        return ""
    # un reacondicionado a precio de nuevo seria un match falso: marcalo.
    if p.get("refurbished") and "reacondicionad" not in n.lower():
        n += " (REACONDICIONADO)"
    return n


def _from_flight(html, base_url):
    """Camino principal: initialProducts del payload RSC."""
    flight = _flight(html)
    out, seen = [], set()
    for m in re.finditer(r'"initialProducts"\s*:', flight):
        try:
            arr, _ = _DEC.raw_decode(flight, m.end())
        except Exception:
            continue
        if not isinstance(arr, list):
            continue
        for p in arr:
            if not isinstance(p, dict):
                continue
            nombre = _clean_name(p)
            precio = _fmt_price(p.get("price"))
            if not nombre or not precio:
                continue
            u = (p.get("url") or "").strip()
            # OJO: el campo "url" del JSON a veces trae otro host del grupo
            # (thegroupmh.com). Nos quedamos solo con la ruta y la colgamos de
            # madridhifi.com para no emitir URLs de un dominio ajeno.
            if u:
                path = urlparse(u).path if "://" in u else u
                if not path.startswith("/"):
                    path = "/p/" + path.lstrip("/")
                u = BASE + path
            else:
                u = base_url
            if u in seen:
                continue
            seen.add(u)
            img = (p.get("image") or "").strip()
            if img.startswith("//"):
                img = "https:" + img
            elif img and not img.startswith("http"):
                img = urljoin(BASE, img)
            out.append({"nombre": nombre, "precio": precio, "imagen": img, "url": u})
    return out


def _from_dom(html, base_url):
    """Respaldo si el flight no esta (navegacion cliente): ancla estable
    #product-list-container + enlace /p/<slug>. Las clases Tailwind NO se
    cablean; el precio se saca por forma del texto descartando el tachado."""
    soup = BeautifulSoup(html, "lxml")
    scope = soup.select_one("#product-list-container") or soup.select_one("main") or soup
    out, seen = [], set()
    for a in scope.select('a[href^="/p/"], a[href*="madridhifi.com/p/"]'):
        card = a
        for _ in range(4):
            if card.parent is None:
                break
            card = card.parent
            if card.name in ("li", "article"):
                break
        u = urljoin(base_url, a.get("href") or "")
        if not u or u in seen:
            continue
        img_el = card.select_one("img[alt]")
        nombre = (img_el.get("alt") or "").strip() if img_el else ""
        if not nombre:
            h = card.select_one("h2, h3, p.line-clamp-2")
            nombre = h.get_text(" ", strip=True) if h else ""
        precio = ""
        for sp in card.find_all("span"):
            if sp.find("span"):          # solo nodos hoja de texto
                continue
            txt = sp.get_text(" ", strip=True)
            if not _PRICE_TXT_RE.match(txt):
                continue
            cls = " ".join(sp.get("class") or [])
            anc = " ".join(
                " ".join(x.get("class") or []) for x in sp.parents if x.name
            )
            if "line-through" in cls or "line-through" in anc:
                continue      # tachado / PVPR
            precio = re.sub(r"\s+", " ", txt)
            break
        if not nombre or not precio:
            continue
        src = ""
        if img_el:
            src = img_el.get("src") or img_el.get("data-src") or ""
            if "/_next/image" in src and "url=" in src:
                from urllib.parse import unquote
                src = unquote(src.split("url=", 1)[1].split("&", 1)[0])
        seen.add(u)
        out.append({"nombre": nombre, "precio": precio, "imagen": src, "url": u})
    return out


def _parse(html, base_url):
    out = _from_flight(html, base_url)
    if len(out) >= 3:
        return out
    dom = _from_dom(html, base_url)
    return dom if len(dom) > len(out) else out


def _page_url(cat_url, n):
    pr = urlparse(cat_url)
    q = [(k, v) for k, v in parse_qsl(pr.query) if k != "page"]
    if n > 1:
        q.append(("page", str(n)))
    return urlunparse(pr._replace(query=urlencode(q)))


def _total_pages(html):
    m = re.search(r'"initialPagination"\s*:\s*\{[^}]*"total"\s*:\s*(\d+)', _flight(html))
    return int(m.group(1)) if m else 1


# ------------------------------------------------------- puntos de entrada
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    if '"initialPagination"' not in html:
        try:
            await page.goto(cat_url, wait_until="domcontentloaded", timeout=45000)
            html = await page.content()
        except Exception:
            return [cat_url]
    total = _total_pages(html)
    return [_page_url(cat_url, n) for n in range(1, min(total, MAX_PAGES) + 1)]


def scrape(url):
    out, seen = [], set()
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as cli:
        r = cli.get(url)
        r.raise_for_status()
        first = _parse(r.text, str(r.url))
        for p in first:
            seen.add(p["url"])
        out.extend(first)
        total = min(_total_pages(r.text), MAX_PAGES)
        for n in range(2, total + 1):
            time.sleep(1.1)
            try:
                r2 = cli.get(_page_url(url, n))
                r2.raise_for_status()
            except Exception:
                break
            nuevos = [p for p in _parse(r2.text, str(r2.url)) if p["url"] not in seen]
            if not nuevos:          # la paginacion solapa/esta muerta: para
                break
            for p in nuevos:
                seen.add(p["url"])
            out.extend(nuevos)
    return out


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/sonido/"
    print(json.dumps(scrape(u), ensure_ascii=False))
