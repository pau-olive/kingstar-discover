# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: quiksilver.es
"""Parser del grupo **Boardriders** (dcshoes.de/.es/.fr, quiksilver.es/.de/.fr).

Las seis son Salesforce Commerce Cloud (SFRA) pero con las plantillas propias
de Boardriders, y por eso `tier3/_generico_salesforce.py` NO las coge:

- el tile no es `div.product[data-pid]` sino `div.product.producttile >
  div.producttileinner`, y el id va en `data-pid_key` / `data-productid`;
- el precio no esta en `span.sales` sino en `div.price.data-price >
  div.salesprice` (y el tachado en el hermano `div.standardprice`);
- el controlador `Search-UpdateGrid` devuelve **0 bytes** (medido en
  dcshoes.de: 200 con cuerpo vacio). La paginacion de verdad va por
  querystring sobre la propia categoria: `?start=N&sz=48`. `sz` NO es
  arbitrario: con `sz=200` el servidor sigue sirviendo 48.

Medido el 2026-10-02, httpx con cabeceras de navegador, sin proxy ni navegador:
las seis responden 200 y sirven el listado con precios en el HTML. La "senal
debil" del barrido venia de haber mirado la **portada**, que no es un listado.

## Precio
`div.price.data-price` lleva `data-standardprice` y `data-salesprice`. Se emite
el TEXTO de `div.salesprice` (lo que la web muestra) y se contrasta con
`data-salesprice`; `div.standardprice` es el PVP tachado y se guarda aparte en
`pvp`, nunca como precio. Verificado contra ficha: en dcshoes.de
EDYZT04358-WBB0 el listado da 21,00 € (tachado 35,00 €) y la ficha cobra
21,00 €.

## EAN
`data-pid_key` es la referencia de tienda con color (`EDYZT04358-WBB0`), no un
GTIN, y el GTIN real solo existe por talla en la ficha (seis distintos para un
mismo color). Por eso **no se emite `ean`** desde el listado. `asin` nunca.

Moneda: EUR en las seis (de/es/fr). Sin dato fresco -> lista vacia, nunca cache.
"""
import json
import re
import sys
from urllib.parse import urljoin, urlparse, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36")

IDIOMA = {"de": "de-DE,de;q=0.9", "es": "es-ES,es;q=0.9", "fr": "fr-FR,fr;q=0.9",
          "it": "it-IT,it;q=0.9", "nl": "nl-NL,nl;q=0.9", "uk": "en-GB,en;q=0.9",
          "com": "en-US,en;q=0.9"}

PAGE_SZ = 48            # el tope real del servidor (sz=200 devuelve 48)
MAX_PAGINAS = 6         # ~288 productos por categoria, de sobra
TOPE_PRODUCTOS = 300

_RE_PRECIO = re.compile(r"\d[\d.\s']*(?:,\d{1,2})?\s*(?:€|EUR)"
                        r"|(?:€|EUR|£|\$)\s*\d[\d.\s']*(?:[.,]\d{1,2})?", re.I)
_BASURA = ("/customer-service", "/gift-card", "/account", "/login", "/cart",
           "/wishlist", "/checkout", "/geschaefte", "/tiendas", "/magasins",
           "/store", "/blog", "/app/", "/crew", "/newsletter", "/sitemap",
           "/legal", "/size-chart", "/guia-de-tallas", "/faq")


def _headers(url):
    host = urlparse(url).netloc or "www.dcshoes.de"
    tld = host.rsplit(".", 1)[-1]
    return {"User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": IDIOMA.get(tld, "en-GB,en;q=0.9"),
            "Accept-Encoding": "gzip, deflate, br",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none", "Sec-Fetch-User": "?1",
            "Cache-Control": "no-cache", "Pragma": "no-cache",
            "Referer": "https://%s/" % host}


def _limpia(txt):
    return re.sub(r"\s+", " ", (txt or "").replace("\xa0", " ")).strip()


def _texto_precio(nodo):
    if nodo is None:
        return ""
    copia = BeautifulSoup(str(nodo), "lxml")
    for malo in copia.select(".sr-only, .visually-hidden, script, style, "
                             ".contentasset, .r-promo-callout, "
                             ".r-pricebook-promotion, .r-pricebook-promotion-revamp"):
        malo.decompose()
    m = _RE_PRECIO.search(_limpia(copia.get_text(" ", strip=True)))
    return _limpia(m.group(0)) if m else ""


def _num(txt):
    m = _RE_PRECIO.search(txt or "")
    if not m:
        return None
    raw = re.sub(r"[^\d.,]", "", m.group(0))
    if "," in raw and "." in raw:
        raw = raw.replace(".", "") if raw.rfind(",") > raw.rfind(".") else raw.replace(",", "")
    elif "," in raw:
        raw = raw.replace(",", ".")
    try:
        return float(raw)
    except ValueError:
        return None


def _nombre(tile):
    a = tile.select_one("a.name")
    if a is not None:
        txt = _limpia(a.get_text(" ", strip=True))
        if txt and not txt.endswith(("…", "...")):
            return txt
        if a.get("title"):
            return _limpia(a["title"])
        if txt:
            return txt
    a = tile.select_one("a[title][data-productid], a[title][data-pid_key]")
    if a is not None and a.get("title"):
        return _limpia(a["title"])
    img = tile.select_one("img[alt]")
    return _limpia(img.get("alt")) if img else ""


def _imagen(tile, base):
    copia = BeautifulSoup(str(tile), "lxml")
    for malo in copia.select("button, svg, .swatchgroup, .palette, "
                             "[class*=badge], [class*=flag], [class*=lozenge], "
                             "[class*=wishlist], [class*=icon], .tech-callout-container"):
        malo.decompose()
    for img in copia.select("img"):
        for a in ("src", "data-src", "data-original", "data-lazy"):
            v = (img.get(a) or "").strip()
            if (v and not v.startswith("data:")
                    and not re.search(r"placeholder|no-?img|blank|spacer", v, re.I)):
                return urljoin(base, "https:" + v if v.startswith("//") else v)
        ss = (img.get("srcset") or img.get("data-srcset") or "").strip()
        if ss:
            v = ss.split(",")[0].strip().split(" ")[0]
            if v and not v.startswith("data:"):
                return urljoin(base, "https:" + v if v.startswith("//") else v)
    for src in copia.select("source[srcset], source[data-srcset]"):
        v = (src.get("srcset") or src.get("data-srcset") or "").split(",")[0].strip().split(" ")[0]
        if v:
            return urljoin(base, "https:" + v if v.startswith("//") else v)
    return ""


def _url(tile, base):
    for sel in ("a.name[href]", "a[href*='.html'][data-productid]",
                "a[href*='.html']", "a[href]"):
        a = tile.select_one(sel)
        if a is not None and (a.get("href") or "").strip():
            return urljoin(base, a["href"].strip())
    return ""


def _tiles(soup):
    vistos, salida = set(), []
    for el in soup.select("div.producttileinner, div.product.producttile"):
        if el.select_one("div.producttileinner") is not None:
            continue                      # el contenedor externo: nos quedamos el interno
        clave = (el.get("data-tile-index") or "") + "|" + (
            (el.select_one("[data-pid_key]") or {}).get("data-pid_key", "")
            if el.select_one("[data-pid_key]") is not None else "")
        if clave.strip("|") and clave in vistos:
            continue
        vistos.add(clave)
        salida.append(el)
    return salida


def _parse(html, base_url):
    soup = BeautifulSoup(html or "", "lxml")
    pr = urlparse(base_url or "")
    base = "%s://%s" % (pr.scheme or "https", pr.netloc)
    out, vistas = [], set()
    for tile in _tiles(soup):
        bloque = tile.select_one("div.price.data-price") or tile.select_one(".pricing")
        if bloque is None:
            continue
        venta = _texto_precio(bloque.select_one("div.salesprice, .salesprice"))
        tachado = _texto_precio(bloque.select_one("div.standardprice, .standardprice"))
        if not venta:
            # sin nodo de venta: el texto del bloque quitando el tachado
            copia = BeautifulSoup(str(bloque), "lxml")
            for malo in copia.select(".standardprice, .r-pricebook-promotion, "
                                     ".r-pricebook-promotion-revamp, .contentasset"):
                malo.decompose()
            venta = _texto_precio(copia)
        if not venta:
            attr = bloque.get("data-salesprice") if bloque.has_attr("data-salesprice") else ""
            try:
                v = float(attr)
            except (TypeError, ValueError):
                v = None
            if v and v > 0:
                venta = ("%.2f" % v).replace(".", ",") + " €"
        nombre = _nombre(tile)
        if not (nombre and venta):
            continue
        u = _url(tile, base) or base_url
        if u in vistas:
            continue
        vistas.add(u)
        prod = {"nombre": nombre, "precio": venta,
                "imagen": _imagen(tile, base), "url": u, "moneda": "EUR"}
        v_venta, v_tach = _num(venta), _num(tachado)
        if tachado and tachado != venta and (v_tach is None or v_venta is None or v_tach > v_venta):
            prod["pvp"] = tachado
        out.append(prod)                  # sin `ean`: el pid no es GTIN
    return out


# ── paginacion ──────────────────────────────────────────────────────────────
def _hitcount(html):
    nums = [int(n) for n in re.findall(r"hitcount=(\d+)", html or "")]
    return max(nums) if nums else 0


def _page_url(cat_url, start, sz=PAGE_SZ):
    p = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(p.query) if k not in ("start", "sz")]
    q += [("start", str(start)), ("sz", str(sz))]
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), ""))


def _page_urls(html, cat_url):
    total = _hitcount(html)
    if not total:
        for href in re.findall(r'href="([^"]*start=\d+[^"]*)"', html or ""):
            m = re.search(r"start=(\d+)", href)
            if m:
                total = max(total, int(m.group(1)) + PAGE_SZ)
    urls = []
    for n in range(1, min(MAX_PAGINAS, (total + PAGE_SZ - 1) // PAGE_SZ or 1)):
        urls.append(_page_url(cat_url, n * PAGE_SZ))
    return urls


def _categorias(html, cat_url):
    host = urlparse(cat_url).netloc
    base = "https://%s" % host
    out, vistos = [], set()
    for href in re.findall(r'href="([^"#]+)"', html or ""):
        if href.startswith("http"):
            if urlparse(href).netloc != host:
                continue
            ruta = urlparse(href).path
        elif href.startswith("/"):
            ruta = href.split("?")[0]
        else:
            continue
        if not ruta.endswith("/") or ruta == "/":
            continue
        if any(b in ruta.lower() for b in _BASURA):
            continue
        if len([p for p in ruta.split("/") if p]) != 1:
            continue
        u = base + ruta
        if u in vistos:
            continue
        vistos.add(u)
        out.append(u)
    if cat_url and cat_url not in out:
        out.insert(0, cat_url)
    return out[:60]


# ── contrato KSD ────────────────────────────────────────────────────────────
async def extract_products(page):
    """Parsea el HTML que el worker ya tiene cargado. Sin dato fresco -> []."""
    try:
        url = page.url or ""
        html = await page.content()
    except Exception:
        return []
    if not url.startswith("http") or not html:
        return []
    return _parse(html, url)


async def discover_listing_urls(page, cat_url):
    html, url = "", cat_url
    try:
        html = await page.content()
        url = page.url or cat_url
    except Exception:
        html = ""
    if not html:
        try:
            with httpx.Client(timeout=40, headers=_headers(cat_url),
                              follow_redirects=True) as cli:
                r = cli.get(cat_url)
                html, url = r.text, str(r.url)
        except Exception:
            return [cat_url]
    salida = [cat_url] + _page_urls(html, url)
    if not _parse(html, url):              # no era un listado: ofrece categorias
        salida += [c for c in _categorias(html, url) if c not in salida]
    return salida[:60]


def scrape(url):
    """Camino de prueba / standalone: httpx puro, con paginacion por start."""
    with httpx.Client(timeout=40, headers=_headers(url), follow_redirects=True) as cli:
        try:
            r = cli.get(url)
        except Exception:
            return []
        if r.status_code != 200:
            return []
        out = _parse(r.text, str(r.url))
        if not out:
            return []
        vistas = {p["url"] for p in out}
        for u in _page_urls(r.text, str(r.url)):
            if len(out) >= TOPE_PRODUCTOS:
                break
            try:
                rr = cli.get(u)
            except Exception:
                break
            if rr.status_code != 200:
                break
            nuevos = [p for p in _parse(rr.text, str(rr.url)) if p["url"] not in vistas]
            if not nuevos:
                break
            vistas.update(p["url"] for p in nuevos)
            out.extend(nuevos)
        return out


if __name__ == "__main__":
    todos = []
    for u in sys.argv[1:]:
        todos.extend(scrape(u))
    print(json.dumps(todos, ensure_ascii=False))
