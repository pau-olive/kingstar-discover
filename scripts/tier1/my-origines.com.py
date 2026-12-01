# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: my-origines.com
"""my-origines.com — perfumeria francesa sobre Salesforce Commerce Cloud con
plantillas propias (`article.mo-producttile`).

Medido el 2026-10-02 con httpx y cabeceras de navegador, sin proxy ni
navegador: 200 y el listado servido en el HTML, 28 tiles por pagina. La "senal
debil" del barrido (4 importes) venia de haber mirado `https://www.my-origines.com`,
que es la **portada**. Las hojas de verdad son `/fr/maquillage/yeux`,
`/fr/parfums/all`, `/fr/soins-visage/all`, etc.

## Por que no sirve `tier3/_generico_salesforce.py`
El tile no es `div.product[data-pid]` sino `article.mo-producttile[data-pid]`,
y el precio no esta en `span.sales` sino en `p.mo-text-current-price`. El
controlador `Search-UpdateGrid` existe pero **topa `sz` en 28** (medido:
`sz=200` devuelve 28), asi que la paginacion util es `?page=N` sobre la propia
categoria.

## Precio
`p.mo-text-current-price` es lo que se cobra; `p.mo-text-old-price` es el
tachado y va aparte en `pvp`. Se contrasta con el JSON de `data-trk`, que
publica los cuatro numeros: `displayed_tax` (23,30 = lo que cobra),
`displayed_taxfree` (19,42 = **sin IVA**, nunca se emite),
`discountfree_tax` (38,40 = el tachado) y `discountfree_taxfree` (32,00).
Coger el `taxfree` seria el fallo de conrad/kalatex: aqui se emite SIEMPRE el
texto visible, que es el precio con IVA.

## EAN
El `data-trk` del tile trae `ean` de 13 cifras del articulo concreto
(3614274491081, prefijo 361 = GS1 Francia; 3614272518131). Se exige digito de
control GS1 y prefijo de emisor real: se rechazan los de circulacion
restringida (02/04/20-29) y los de cupon (98/99), que son los que colaban en
spar-toys.de. `data-pid` (`5333854L`, `03A35X00M`) es la referencia de tienda
y NO se usa como EAN. `asin` nunca.

## Nombre
`.mo-text-label--secondline` viene **truncado** desde el servidor
("Mascara Courbe & Volume..."), asi que el nombre se arma con la marca
(`.mo-text-brand`) mas el `alt` de la imagen, que es el nombre completo
("Lash Idole Curl Goddess Mascara Courbe & Volume Instantanes").

Moneda: EUR. Sin dato fresco -> lista vacia, nunca cache.
"""
import json
import re
import sys
from urllib.parse import urljoin, urlparse, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.my-origines.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "fr-FR,fr;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none", "Sec-Fetch-User": "?1",
    "Cache-Control": "no-cache", "Pragma": "no-cache",
    "Referer": BASE + "/",
}

MAX_PAGINAS = 8
TOPE_PRODUCTOS = 300
_RE_PRECIO = re.compile(r"\d[\d.\s']*(?:,\d{1,2})?\s*(?:€|EUR)", re.I)
_PREFIJOS_MALOS = ("02", "04", "20", "21", "22", "23", "24", "25", "26",
                   "27", "28", "29", "98", "99")


def _limpia(txt):
    return re.sub(r"\s+", " ", (txt or "").replace("\xa0", " ")).strip()


def _ean_valido(valor):
    """GTIN-13/14 con digito de control GS1 y prefijo de emisor real."""
    c = "".join(ch for ch in str(valor or "") if ch.isdigit())
    if len(c) not in (12, 13, 14) or set(c) == {"0"}:
        return ""
    cuerpo = [int(x) for x in c[:-1]][::-1]
    suma = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(cuerpo))
    if (10 - suma % 10) % 10 != int(c[-1]):
        return ""
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _PREFIJOS_MALOS:
        return ""
    return c


def _texto_precio(nodo):
    if nodo is None:
        return ""
    m = _RE_PRECIO.search(_limpia(nodo.get_text(" ", strip=True)))
    return _limpia(m.group(0)) if m else ""


def _num(txt):
    m = _RE_PRECIO.search(txt or "")
    if not m:
        return None
    raw = re.sub(r"[^\d.,]", "", m.group(0)).replace(".", "").replace(",", ".")
    try:
        return float(raw)
    except ValueError:
        return None


def _trk(tile):
    for el in tile.select("[data-trk]"):
        try:
            d = json.loads(el["data-trk"])
        except Exception:
            continue
        p = d.get("product")
        if isinstance(p, dict):
            return p
    return {}


def _nombre(tile, trk):
    marca = _limpia((tile.select_one(".mo-text-brand") or {}).get_text(" ", strip=True)
                    if tile.select_one(".mo-text-brand") is not None else "")
    img = tile.select_one(".mo-producttile-image img[alt]")
    completo = _limpia(img.get("alt")) if img is not None else ""
    if not completo:
        partes = [_limpia(n.get_text(" ", strip=True))
                  for n in tile.select(".mo-text-label")]
        completo = " ".join(p for p in partes if p and not p.endswith(("…", "...")))
    if not completo:
        completo = _limpia(str(trk.get("name") or ""))
    if marca and completo and not completo.lower().startswith(marca.lower()):
        return _limpia("%s %s" % (marca, completo))
    return completo or marca


def _imagen(tile, base):
    img = tile.select_one(".mo-producttile-image img")
    if img is not None:
        for a in ("src", "data-src", "data-original"):
            v = (img.get(a) or "").strip()
            if v and not v.startswith("data:") and "placeholder" not in v.lower():
                return urljoin(base, "https:" + v if v.startswith("//") else v)
    src = tile.select_one(".mo-producttile-image source[srcset]")
    if src is not None:
        v = (src.get("srcset") or "").split(",")[0].strip().split(" ")[0]
        if v:
            return urljoin(base, "https:" + v if v.startswith("//") else v)
    return ""


def _url(tile, base):
    for a in tile.select("a[href]"):
        href = (a.get("href") or "").strip()
        if href and not href.startswith("#") and ".html" in href:
            return urljoin(base, href)
    return ""


def _parse(html, base_url):
    soup = BeautifulSoup(html or "", "lxml")
    pr = urlparse(base_url or BASE)
    base = "%s://%s" % (pr.scheme or "https", pr.netloc or "www.my-origines.com")
    out, vistas = [], set()
    for tile in soup.select("article.mo-producttile[data-pid], .mo-producttile[data-pid]"):
        bloque = tile.select_one(".mo-text-prices") or tile
        venta = _texto_precio(bloque.select_one(".mo-text-current-price"))
        tachado = _texto_precio(bloque.select_one(".mo-text-old-price"))
        trk = _trk(tile)
        if not venta:
            # respaldo: el precio CON IVA del JSON del tile, nunca el taxfree
            v = (trk.get("price") or {}).get("displayed_tax")
            try:
                v = float(v)
            except (TypeError, ValueError):
                v = None
            if v and v > 0:
                venta = ("%.2f" % v).replace(".", ",") + " €"
        nombre = _nombre(tile, trk)
        if not (nombre and venta):
            continue
        u = _url(tile, base)
        if not u or u in vistas:
            continue
        vistas.add(u)
        prod = {"nombre": nombre, "precio": venta,
                "imagen": _imagen(tile, base), "url": u, "moneda": "EUR"}
        v_venta, v_tach = _num(venta), _num(tachado)
        if tachado and tachado != venta and (v_tach is None or v_venta is None
                                             or v_tach > v_venta):
            prod["pvp"] = tachado
        ean = _ean_valido(trk.get("ean"))
        if not ean:
            for e in (trk.get("eans") or []):
                if isinstance(e, dict) and e.get("default"):
                    ean = _ean_valido(e.get("ean"))
                    if ean:
                        break
        if ean:
            prod["ean"] = ean
        out.append(prod)
    return out


def _page_url(cat_url, n):
    p = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(p.query) if k not in ("page", "start", "sz")]
    q.append(("page", str(n)))
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), ""))


def _page_urls(html, cat_url):
    nums = {1}
    for href in re.findall(r'href="([^"]*[?&]page=\d+[^"]*)"', html or ""):
        m = re.search(r"[?&]page=(\d+)", href)
        if m:
            nums.add(int(m.group(1)))
    tope = min(max(nums), MAX_PAGINAS)
    return [_page_url(cat_url, n) for n in range(2, tope + 1)]


def _categorias(html, cat_url):
    host = urlparse(cat_url or BASE).netloc or "www.my-origines.com"
    malo = ("/login", "/cart", "/account", "/faq", "/contact", "/newsletter",
            "/search", "/e-carte-cadeau", "/sitemap", "/marques/", ".html")
    out, vistos = [], set()
    for href in re.findall(r'href="([^"#?]+)"', html or ""):
        ruta = urlparse(href).path if href.startswith("http") else href
        if href.startswith("http") and urlparse(href).netloc != host:
            continue
        if not ruta.startswith("/fr/") or any(b in ruta.lower() for b in malo):
            continue
        if not (2 <= len([p for p in ruta.split("/") if p]) <= 4):
            continue
        u = "https://%s%s" % (host, ruta)
        if u not in vistos:
            vistos.add(u)
            out.append(u)
    if cat_url and cat_url not in out:
        out.insert(0, cat_url)
    return out[:60]


# ── contrato KSD ────────────────────────────────────────────────────────────
async def extract_products(page):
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
            with httpx.Client(timeout=40, headers=HEADERS, follow_redirects=True) as c:
                r = c.get(cat_url)
                html, url = r.text, str(r.url)
        except Exception:
            return [cat_url]
    salida = [cat_url] + _page_urls(html, url)
    if not _parse(html, url):
        salida += [c for c in _categorias(html, url) if c not in salida]
    return salida[:60]


def scrape(url):
    with httpx.Client(timeout=40, headers=HEADERS, follow_redirects=True) as c:
        try:
            r = c.get(url)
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
                rr = c.get(u)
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
