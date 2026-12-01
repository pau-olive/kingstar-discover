# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: hugendubel.de
"""hugendubel.de (libreria, DE) — Next.js + buscador Coveo. Via: API de Coveo.

POR QUE SE HABIA DESCARTADO: "listado por JS". Es el caso extremo: el HTML
servido solo trae esqueletos (`react-loading-skeleton skeleton-price`) y ni
Chrome real con pantalla pinta la rejilla desde este servidor (Myra WAF). Lo que
SI funciona desde httpx es el buscador que usa la propia web:

  1) POST https://www.hugendubel.de/api/search/config  (cuerpo vacio)
     -> {"accessToken": "<JWT publico>", "organizationId": "hugendubel...57y"}
     Mismo patron que elgiganten.se (clave firmada servida por la propia web).
  2) POST https://<organizationId>.org.coveo.com/rest/search/v2
     Authorization: Bearer <accessToken>
     {"q":"", "aq":'@ec_category=="Bücher|Manga"', "numberOfResults":50,
      "firstResult":<offset>, "organizationId":"..."}
     -> `totalCount` + `results[].raw` con ean, ec_name, price_current,
        ec_images, arti_id, author_display, product_type_display_name.

CATEGORIA: el `aq` necesita la ruta `ec_category`, que NO es la del URL. Se
  resuelve con el facet jerarquico de Coveo (campo `ec_category`,
  delimitador "|"): se lee el BreadcrumbList del JSON-LD de la pagina
  ("Bücher" -> "Manga - Bücher") y se baja nivel a nivel buscando el valor del
  facet cuyo slug sea prefijo del slug del breadcrumb ("manga" dentro de
  "manga_buecher"). Si algun nivel NO casa se devuelve lista VACIA: antes nada
  que productos de otra categoria.

PRECIO: `price_current`, en CENTIMOS. Es el precio de VENTA real, no el de
  catalogo: verificado contra los importes que la propia web imprime en el HTML
  de la categoria para el mismo articulo —
    "Alte Sorten" eBook epub: web 5,49 € (statt 10,99 €) / price_current 549
    "Krakel-Spektakel": web 24,79 € (statt 26,39 €) / price_current 2479
  o sea, trae el rebajado, no el tachado. Moneda EUR, IVA incluido (B2C aleman;
  libros al 7 %). No hay campo de precio por unidad ni cuota de financiacion.

EAN: campo `ean` (es el ISBN-13 del libro), validado con el digito de control
  GS1. `asin` NUNCA se emite (`arti_id`, `gold_id`, `libri_id` son internos).

URL: la web la construye en cliente con la misma forma que reproducimos aqui:
  /de/<tipo>/<autores>-<titulo>-<arti_id>-produkt-details.html
  con slug en minusculas, dieresis transliteradas y no-alfanumericos a "_".
  Comprobado 200 en 3 de 3 (Spielware, Taschenbuch x2).
  OJO: /de/produkt/<id> devuelve 200 para CUALQUIER id (es el shell del SPA),
  asi que no sirve como URL de producto.

PAGINACION: `firstResult` de Coveo (50 por pagina). Para el worker se emiten
  URLs `?page=N` de la propia categoria, que es lo que la web usa.
"""
import json
import re
import sys
import unicodedata
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

import httpx

BASE = "https://www.hugendubel.de"
CONFIG_URL = BASE + "/api/search/config"
HITS = 50
MAX_PAGES = 3
SCRAPE_PAGES = 2

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA,
           "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
           "Accept-Language": "de-DE,de;q=0.9"}
API_HEADERS = {"User-Agent": UA, "Accept": "application/json",
               "Content-Type": "application/json", "Accept-Language": "de-DE,de;q=0.9",
               "Origin": BASE, "Referer": BASE + "/"}
_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                 "25", "26", "27", "28", "29")


def _gtin(valor):
    c = re.sub(r"\D", "", str(valor or ""))
    if len(c) not in (8, 12, 13, 14) or set(c) == {"0"}:
        return ""
    d = [int(x) for x in c]
    cuerpo = d[:-1][::-1]
    suma = sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(cuerpo))
    if (10 - suma % 10) % 10 != d[-1]:
        return ""
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _RESTRINGIDOS:
        return ""
    return c


def _slug(txt):
    s = (txt or "").lower()
    s = (s.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
          .replace("ß", "ss"))
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_")


def _token(cli):
    r = cli.post(CONFIG_URL, headers=API_HEADERS, json={})
    r.raise_for_status()
    d = r.json()
    tok, org = d.get("accessToken"), d.get("organizationId")
    if not tok or not org:
        return None, None, None
    return tok, org, f"https://{org}.org.coveo.com/rest/search/v2"


def _breadcrumbs(html):
    """Nombres del BreadcrumbList del JSON-LD de la categoria."""
    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>',
                         html or "", re.S):
        try:
            d = json.loads(m.group(1))
        except ValueError:
            continue
        candidatos = d if isinstance(d, list) else [d]
        for c in candidatos:
            if not isinstance(c, dict) or c.get("@type") != "BreadcrumbList":
                continue
            nombres = []
            for el in c.get("itemListElement") or []:
                n = ((el or {}).get("name") or "").strip()
                if n:
                    nombres.append(n)
            if nombres:
                return nombres
    return []


def _facet_hijos(cli, url, org, tok, base_path):
    cuerpo = {"q": "", "numberOfResults": 0, "organizationId": org,
              "facets": [{"facetId": "ec_category", "field": "ec_category",
                          "type": "hierarchical", "delimitingCharacter": "|",
                          "numberOfValues": 60, "basePath": list(base_path),
                          "filterByBasePath": bool(base_path)}]}
    try:
        r = cli.post(url, headers={**API_HEADERS, "Authorization": "Bearer " + tok},
                     json=cuerpo)
        if r.status_code != 200:
            return []
        facets = r.json().get("facets") or []
    except Exception:
        return []
    if not facets:
        return []
    return [v.get("value") for v in (facets[0].get("values") or []) if v.get("value")]


def _ruta_categoria(cli, url, org, tok, nombres):
    """Breadcrumbs -> ruta `ec_category`. Vacio si algun nivel no casa."""
    ruta = []
    for nombre in nombres:
        objetivo = _slug(nombre)
        if not objetivo:
            return []
        hijos = _facet_hijos(cli, url, org, tok, ruta)
        mejor, largo = "", -1
        for valor in hijos:
            s = _slug(valor)
            if not s:
                continue
            if objetivo == s or objetivo.startswith(s + "_") or s.startswith(objetivo + "_"):
                if len(s) > largo:
                    mejor, largo = valor, len(s)
        if not mejor:
            return []
        ruta.append(mejor)
    return ruta


def _precio(centimos):
    try:
        v = int(centimos)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    return f"{v / 100:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".") + " €"


def _producto(raw):
    if not isinstance(raw, dict):
        return None
    nombre = (raw.get("ec_name") or raw.get("title") or "").strip()
    precio = _precio(raw.get("price_current"))
    arti = raw.get("arti_id")
    if not nombre or not precio or not arti:
        return None
    tipo = _slug((raw.get("product_type_display_name") or [""])[0])
    autores = raw.get("author_display") or []
    autor = _slug(", ".join(autores) if isinstance(autores, list)
                  else str(autores or ""))
    titulo = _slug(nombre)
    if not tipo or not titulo:
        return None
    url = f"{BASE}/de/{tipo}/{autor}-{titulo}-{arti}-produkt-details.html"
    imgs = raw.get("ec_images") or raw.get("ec_thumbnails") or []
    imagen = imgs[0] if isinstance(imgs, list) and imgs else ""
    prod = {"nombre": re.sub(r"\s+", " ", nombre)[:200], "precio": precio,
            "imagen": imagen, "url": url}
    ean = _gtin(raw.get("ean"))
    if ean:
        prod["ean"] = ean          # sin `asin`: los demas ids son internos
    return prod


def _buscar(cli, url, org, tok, ruta, offset):
    aq = '@ec_category=="%s"' % "|".join(ruta)
    cuerpo = {"q": "", "aq": aq, "numberOfResults": HITS,
              "firstResult": int(offset), "organizationId": org}
    try:
        r = cli.post(url, headers={**API_HEADERS, "Authorization": "Bearer " + tok},
                     json=cuerpo)
        if r.status_code != 200:
            return [], 0
        d = r.json()
    except Exception:
        return [], 0
    out = []
    for res in d.get("results") or []:
        p = _producto((res or {}).get("raw"))
        if p:
            out.append(p)
    return out, int(d.get("totalCount") or 0)


def _page_url(cat_url, n):
    parts = urlsplit(cat_url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"]
    if n > 1:
        q.append(("page", str(n)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def _desde_html(html, cat_url, paginas=1, pagina0=1):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=60) as cli:
        nombres = _breadcrumbs(html)
        if not nombres:
            return []
        tok, org, url = _token(cli)
        if not tok:
            return []
        ruta = _ruta_categoria(cli, url, org, tok, nombres)
        if not ruta:
            return []               # mejor nada que otra categoria
        todos, vistos = [], set()
        for i in range(paginas):
            prods, _ = _buscar(cli, url, org, tok, ruta,
                               (pagina0 - 1 + i) * HITS)
            nuevos = [p for p in prods if p["url"] not in vistos]
            if not nuevos:
                break
            vistos.update(p["url"] for p in nuevos)
            todos.extend(nuevos)
    return todos


# ── puntos de entrada del contrato KSD ──────────────────────────────────────

async def extract_products(page):
    """El DOM son esqueletos: se usa el buscador Coveo de la propia web."""
    try:
        html = await page.content()
        url = page.url or ""
    except Exception:
        return []
    try:
        n = int(dict(parse_qsl(urlsplit(url).query)).get("page") or 1)
    except ValueError:
        n = 1
    return _desde_html(html, url, paginas=1, pagina0=max(n, 1))


async def discover_listing_urls(page, cat_url):
    base = cat_url or page.url
    return [_page_url(base, n) for n in range(1, MAX_PAGES + 1)]


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=60) as cli:
        try:
            r = cli.get(url)
            html = r.text if r.status_code == 200 else ""
        except Exception:
            return []
    if not html:
        return []
    q = dict(parse_qsl(urlsplit(url).query))
    try:
        n = max(int(q.get("page") or 1), 1)
    except ValueError:
        n = 1
    paginas = 1 if "page" in q else SCRAPE_PAGES
    return _desde_html(html, url, paginas=paginas, pagina0=n)


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/de/category/12882/manga_buecher.html"
    print(json.dumps(scrape(u), ensure_ascii=False))
