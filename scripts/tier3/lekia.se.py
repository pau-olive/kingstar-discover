# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: lekia.se
# tecnica: Next.js RSC flight payload (SSR) + API GraphQL interna Litium
# endpoint: POST https://www.lekia.se/storefront.graphql  (operationName GetProductSearch)
# sel_container: .global-gap-productlist > div   (solo fallback)
"""Scraper de lekia.se (juguetería sueca, Litium + Next.js App Router).

La web pinta 48 productos en SSR y el resto por scroll infinito contra su
propia API GraphQL (`/storefront.graphql`, operación `GetProductSearch`).
No hace falta token: basta `content-type: application/json` y la cabecera
`x-litium-storefront-context-url` con la URL de la categoría.

Orden de extracción:
  1. Payload RSC de Next.js (`self.__next_f.push`) → JSON con la respuesta
     GraphQL completa (nombre, precio con IVA, precio de oferta, imagen, url).
  2. Paginación: POST a /storefront.graphql con `after` = offset ("48", "96"…)
     usando el categoryId que viene en el propio payload (`__PAGE__?{"id":...}`).
  3. Fallback: selectores CSS del listado si el payload cambiara de formato.
"""
import json
import re
import sys
import time
from urllib.parse import urljoin, urlparse

import httpx

BASE = "https://www.lekia.se"
GRAPHQL_URL = BASE + "/storefront.graphql"
PAGE_SIZE = 48
MAX_EXTRA_PAGES = 2          # páginas GraphQL extra además de las 48 de SSR
REQUEST_DELAY = 1.0          # segundos entre peticiones (máx ~1 req/s)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "sv-SE,sv;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

GQL_QUERY = """query GetProductSearch($query: ProductSearchQueryInput!, $first: Int, $after: String, $sorts: [SearchSortItemInput!]) {
  productSearch(query: $query, first: $first, after: $after, sortBy: $sorts) {
    totalCount
    pageInfo { hasNextPage }
    nodes {
      articleNumber
      name
      mediumImages: images(max: {height: 600, width: 420}) { url }
      price { unitPriceIncludingVat discountPriceIncludingVat }
      ... on LekiaProductProduct { url }
    }
  }
}"""

GQL_SORTS = [{"field": "isInStock", "order": "DESCENDING"}, {"field": "#popular"}]

_FLIGHT_RE = re.compile(r'self\.__next_f\.push\(\[1,\s*"((?:\\.|[^"\\])*)"\s*\]\)')
_CATID_RE = re.compile(r'__PAGE__\?\{\\*"id\\*":\\*"(Q2F0ZWdvcnlQcm9kdWN0[A-Za-z0-9+/=]{20,})')
_NAVLINK_RE = re.compile(r'\{"url":"(/[^"]*)","text":"([^"]*)","__typename":"LinkFieldDefinition"\}')


# ---------------------------------------------------------------- flight / RSC

def _flight_payload(html):
    """Reconstruye el payload RSC de Next.js a partir de los self.__next_f.push."""
    chunks = []
    for raw in _FLIGHT_RE.findall(html or ""):
        try:
            chunks.append(json.loads('"' + raw + '"'))
        except Exception:
            continue
    return "".join(chunks)


def _json_span(text, start):
    """Devuelve el texto JSON balanceado que empieza en text[start] ('[' o '{')."""
    opener = text[start]
    closer = "]" if opener == "[" else "}"
    depth = 0
    in_str = False
    esc = False
    for j in range(start, len(text)):
        c = text[j]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == opener:
            depth += 1
        elif c == closer:
            depth -= 1
            if depth == 0:
                return text[start:j + 1]
    return None


def _nodes_from_payload(payload):
    """Saca los arrays "nodes":[...] cuyos elementos son productos."""
    out = []
    for m in re.finditer(r'"nodes"\s*:\s*\[', payload):
        i = payload.index("[", m.end() - 1)
        span = _json_span(payload, i)
        if not span:
            continue
        try:
            arr = json.loads(span)
        except Exception:
            continue
        if not isinstance(arr, list):
            continue
        if any(isinstance(x, dict) and "articleNumber" in x for x in arr):
            out.extend(x for x in arr if isinstance(x, dict) and x.get("articleNumber"))
    return out


# ------------------------------------------------------------------ productos

def _fmt_price(value):
    if value is None:
        return ""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return str(value).strip()
    if abs(f - round(f)) < 0.005:
        return "%d kr" % int(round(f))
    return "%.2f kr" % f


def _node_to_product(node, base_url):
    name = (node.get("name") or "").strip()
    price = node.get("price") or {}
    val = price.get("discountPriceIncludingVat")
    if val in (None, 0):
        val = price.get("unitPriceIncludingVat")
    imagen = ""
    for key in ("mediumImages", "largeImages", "images"):
        imgs = node.get(key) or []
        if isinstance(imgs, list) and imgs and isinstance(imgs[0], dict):
            imagen = urljoin(BASE, (imgs[0].get("url") or "").strip())
            break
    href = (node.get("url") or "").strip()
    url = urljoin(BASE, href) if href else base_url
    return {"nombre": name, "precio": _fmt_price(val), "imagen": imagen, "url": url}


def _dedupe(items):
    seen = set()
    out = []
    for p in items:
        key = p.get("url") or p.get("nombre")
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def _parse_css(html, base_url):
    """Fallback por selectores CSS del listado (si el payload RSC cambiara)."""
    try:
        from bs4 import BeautifulSoup
    except Exception:
        return []
    soup = BeautifulSoup(html or "", "lxml")
    out = []
    for grid in soup.select(".global-gap-productlist"):
        for card in grid.find_all("div", recursive=False):
            n_el = card.select_one("p[class*='name']")
            p_el = card.select_one("p[class*='price']")
            img_el = card.select_one("img")
            a_el = card.select_one("a[href]")
            nombre = (n_el.get("title") or n_el.get_text(strip=True)) if n_el else ""
            precio = p_el.get_text(strip=True) if p_el else ""
            precio = precio.replace("\xa0", " ").strip()
            if precio and "kr" not in precio.lower():
                precio += " kr"
            imagen = ""
            if img_el:
                imagen = img_el.get("src") or img_el.get("data-src") or ""
                if imagen.startswith("//"):
                    imagen = "https:" + imagen
                elif imagen.startswith("/"):
                    imagen = urljoin(BASE, imagen)
            url = urljoin(BASE, a_el["href"]) if a_el else base_url
            if nombre or precio:
                out.append({"nombre": nombre.strip(), "precio": precio,
                            "imagen": imagen, "url": url})
    return _dedupe(out)


def _parse(html, base_url):
    """Productos de una página de listado ya descargada."""
    payload = _flight_payload(html)
    prods = [_node_to_product(n, base_url) for n in _nodes_from_payload(payload)]
    prods = _dedupe([p for p in prods if p["nombre"]])
    if prods:
        return prods
    return _parse_css(html, base_url)


def _category_id(html_or_payload):
    payload = html_or_payload
    if "self.__next_f" in (html_or_payload or ""):
        payload = _flight_payload(html_or_payload)
    m = _CATID_RE.search(payload or "")
    return m.group(1) if m else None


def _gql_body(category_id, after):
    return {
        "operationName": "GetProductSearch",
        "variables": {
            "query": {"category": {"includeChildren": True, "categoryId": category_id}},
            "first": PAGE_SIZE,
            "after": str(after),
            "sorts": GQL_SORTS,
        },
        "query": GQL_QUERY,
    }


def _gql_headers(cat_url):
    h = {
        "content-type": "application/json",
        "accept": "*/*",
        "user-agent": HEADERS["User-Agent"],
        "accept-language": HEADERS["Accept-Language"],
        "referer": cat_url,
        "x-litium-storefront-context-url": cat_url,
    }
    return h


def _gql_nodes(data):
    ps = ((data or {}).get("data") or {}).get("productSearch") or {}
    nodes = [n for n in (ps.get("nodes") or []) if isinstance(n, dict)]
    has_next = bool(((ps.get("pageInfo") or {}).get("hasNextPage")))
    return nodes, has_next


# -------------------------------------------------------- puntos de entrada

async def extract_products(page):
    """Fase VERIFY/scrape del worker KSD: productos de la página ya cargada."""
    html = await page.content()
    prods = _parse(html, page.url)

    # Páginas extra por la API GraphQL reutilizando el contexto del navegador.
    cat_id = _category_id(html)
    if cat_id and MAX_EXTRA_PAGES > 0:
        after = len(prods) if prods else PAGE_SIZE
        for _ in range(MAX_EXTRA_PAGES):
            try:
                resp = await page.request.post(
                    GRAPHQL_URL,
                    data=_gql_body(cat_id, after),
                    headers=_gql_headers(page.url),
                    timeout=25000,
                )
                nodes, has_next = _gql_nodes(await resp.json())
            except Exception:
                break
            if not nodes:
                break
            prods.extend(_node_to_product(n, page.url) for n in nodes)
            after += len(nodes)
            if not has_next:
                break
    return _dedupe([p for p in prods if p["nombre"]])


async def discover_listing_urls(page, cat_url):
    """Fase DISCOVER: la paginación no cambia de URL (scroll infinito GraphQL),
    así que devolvemos las URLs de listado hijas que publica la navegación."""
    try:
        html = await page.content()
    except Exception:
        return [cat_url]
    payload = _flight_payload(html)
    path = urlparse(cat_url).path.rstrip("/") or "/leksaker"
    root = "/" + path.strip("/").split("/")[0]

    nav = []
    for href, _text in _NAVLINK_RE.findall(payload):
        href = href.split("?")[0].rstrip("/")
        if href.startswith(root + "/"):
            nav.append(urljoin(BASE, href))

    # Subcategorías reales: el segmento intermedio de las URLs de producto.
    kids = []
    for node in _nodes_from_payload(payload):
        href = (node.get("url") or "").split("?")[0].rstrip("/")
        if not href.startswith(path + "/"):
            continue
        parent = href.rsplit("/", 1)[0]
        if parent != path:
            kids.append(urljoin(BASE, parent))

    hijos = [u for u in nav if urlparse(u).path.rstrip("/").startswith(path + "/")]
    out = []
    for u in [cat_url] + kids + hijos + nav:
        u = u.rstrip("/")
        if u not in out:
            out.append(u)
    return out[:80]


def scrape(url):
    """Para pruebas y modo standalone: SSR + páginas extra por GraphQL."""
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as client:
        r = client.get(url)
        r.raise_for_status()
        html = r.text
        prods = _parse(html, url)
        cat_id = _category_id(html)
        if cat_id and MAX_EXTRA_PAGES > 0:
            after = len(prods) if prods else PAGE_SIZE
            for _ in range(MAX_EXTRA_PAGES):
                time.sleep(REQUEST_DELAY)
                try:
                    rr = client.post(GRAPHQL_URL, json=_gql_body(cat_id, after),
                                     headers=_gql_headers(url))
                    nodes, has_next = _gql_nodes(rr.json())
                except Exception:
                    break
                if not nodes:
                    break
                prods.extend(_node_to_product(n, url) for n in nodes)
                after += len(nodes)
                if not has_next:
                    break
    return _dedupe([p for p in prods if p["nombre"]])


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else BASE + "/leksaker"
    print(json.dumps(scrape(target), ensure_ascii=False))
