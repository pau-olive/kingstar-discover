# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: auchan.pt
"""auchan.pt — hipermercado portugues sobre **Salesforce Commerce Cloud (SFRA)**.

Copia del motor `tier3/_generico_salesforce.py` (que NO se toca) con dos
anadidos propios de un hipermercado. Medido el 2026-10-02 con httpx y
cabeceras de navegador, sin proxy ni navegador: 200, listado servido en el
HTML y `Search-UpdateGrid?cgid=...&start=N&sz=N` operativo (una hoja de
coloracion da 207 productos).

La "senal debil" del barrido (4 importes) venia de haber mirado
`https://www.auchan.pt` — la **portada**, que no es un listado. Las hojas de
verdad son de tres o cuatro niveles:
`/pt/beleza-e-higiene/champo-e-coloracao/coloracao-longa-duracao/`.

## 1. Precio por kilo/litro: se DESCARTA el producto
En los frescos el precio del tile ES el precio por unidad de medida:
`banana del monte kg -> "1,19 € /Kg"`, con `span.auc-avgWeight` al lado
("Quant. Minima = 200g (1 un) 0.24 €/un"). Un importe por kilo no es
comparable con el precio de un articulo, y publicarlo es el fallo de
bellaffair.de (5,95 € entrados como 39,67 € por coger el €/100 ml). Aqui no
se puede resolver el precio del envase porque no hay envase: se mide a peso.
Asi que cuando el bloque de precio lleva sufijo de unidad (`/Kg`, `/L`,
`/un`, `/100 ml`...) o el tile lleva `auc-avgWeight`, **el producto se
descarta**, igual que el "Ab X €" sin unitario resoluble.
Medido: 14 de 24 tiles de `/pt/produtos-frescos/` caen por esta regla; 0 de 24
en la hoja de coloracion.

## 2. PVP Recomendado y promocion
`span.sales span.value[content]` es el precio que se cobra. Al lado viven:
- `div.auc-price__stricked > span.list > span.strike-through` -> tachado;
- `span.pvp-recommended` ("PVP Recomendado: 9,49 €") y `span.pvp-percentage`
  ("-30% sobre PVPR") -> PVP del fabricante, jamas el precio;
- `div.auc-price__promotion--pdp__date` ("de 30/9/2026 a 16/10/2026") -> fecha,
  que trae numeros y podria colarse en un regex de precio.
Todos se descomponen antes de leer, y el tachado se guarda aparte en `pvp`.
Verificado contra ficha: pid 4058432 da 4,49 € en listado (tachado 5,99 €) y
la ficha cobra 4,49 €.

## 3. EAN
`data-pid` es el id interno de 7 cifras (`3368824`, `4058432`), no un GTIN; el
GTIN real (8410436495240) solo esta en la ficha. Desde el listado **no se
emite `ean`**. `asin` nunca.

Moneda: EUR. Sin dato fresco -> lista vacia, nunca cache.
"""
import json
import re
import sys
import time
from urllib.parse import urljoin, urlparse, parse_qs

import httpx
from bs4 import BeautifulSoup

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36")


def _headers(url):
    host = urlparse(url).netloc
    tld = host.rsplit(".", 1)[-1]
    idioma = {"uk": "en-GB,en;q=0.9", "pt": "pt-PT,pt;q=0.9", "es": "es-ES,es;q=0.9",
              "de": "de-DE,de;q=0.9", "fr": "fr-FR,fr;q=0.9", "it": "it-IT,it;q=0.9",
              "nl": "nl-NL,nl;q=0.9", "se": "sv-SE,sv;q=0.9"}.get(tld, "en-GB,en;q=0.9")
    return {"User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": idioma,
            "Accept-Encoding": "gzip, deflate, br",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none", "Sec-Fetch-User": "?1",
            "Cache-Control": "no-cache", "Pragma": "no-cache",
            "Referer": "https://%s/" % host}


PAGE_SZ = 200          # el controlador acepta sz arbitrario
MAX_PRODUCTOS = 400    # dos llamadas por categoría, de sobra para un listado
LAZY_MAX = 24          # tiles diferidos que se resuelven (spacenk: 12 servidos
                       # + resto en <re-call url=...>, uno por petición)
LAZY_PAUSA = 0.2
PRESUPUESTO = 45       # segundos por URL de listado: con tiles diferidos la
                       # cuenta de peticiones se dispara y el worker no espera

SIMBOLO = {"GBP": "£", "EUR": "€", "USD": "$", "SEK": "kr", "DKK": "kr",
           "NOK": "kr", "PLN": "zł", "CHF": "CHF", "CZK": "Kč"}

_BASURA_URL = (
    "/contact", "/delivery", "/returns", "/terms", "/privacy", "/cookie",
    "/faq", "/help", "/about", "/careers", "/store-locator", "/stores",
    "/account", "/login", "/register", "/wishlist", "/cart", "/checkout",
    "/blog", "/inspiration", "/news", "/press", "/gift-card", "/giftcard",
    "/sitemap", "/legal", "/warranty", "/track", "/compare", "/search",
    "/newsletter", "/customer-service", "/payment", "/shipping", "/size-guide",
    "/politica", "/garantia", "/condicoes", "/condiciones", "/ayuda",
    "/sobre-nos", "/contacto", "/encomenda", "/devolucoes",
)

# ── EAN: solo con dígito de control GS1 válido ───────────────────────────────
# (misma regla que backend/app/ean_utils.py de Open Profit; se
#  excluye la longitud 8 porque en la práctica son ids internos de tienda)
_PREFIJOS_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                          "25", "26", "27", "28", "29")


def _ean_valido(valor):
    c = "".join(ch for ch in str(valor or "") if ch.isdigit())
    if len(c) not in (12, 13, 14) or set(c) == {"0"}:
        return ""
    if c[:2] in _PREFIJOS_RESTRINGIDOS:
        return ""
    cuerpo = [int(x) for x in c[:-1]][::-1]
    suma = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(cuerpo))
    if (10 - suma % 10) % 10 != int(c[-1]):
        return ""
    return "0" + c if len(c) == 12 else c


# ── Configuración deducida del HTML ─────────────────────────────────────────
def _config(html, url):
    """siteId, locale, cgid y moneda, todo leído de la propia página."""
    cfg = {"site_id": "", "locale": "", "cgid": "", "moneda": ""}
    m = re.search(r"Sites-([A-Za-z0-9_\-]+)-Site/([a-z]{2}_[A-Z]{2})/", html or "")
    if m:
        cfg["site_id"], cfg["locale"] = m.group(1), m.group(2)
    else:
        m = re.search(r"Sites-([A-Za-z0-9_\-]+)-Site", html or "")
        if m:
            cfg["site_id"] = m.group(1)

    # cgid: primero el de la querystring de la URL (si la trae), luego el que
    # el propio controlador deja escrito en los enlaces de orden/paginación.
    q = parse_qs(urlparse(url or "").query)
    if q.get("cgid"):
        cfg["cgid"] = q["cgid"][0]
    if not cfg["cgid"]:
        for pat in (r"Search-UpdateGrid\?cgid=([A-Za-z0-9_\-]+)",
                    r"Search-ShowAjax\?cgid=([A-Za-z0-9_\-]+)",
                    r'applyContext\(\{category:\s*"([A-Za-z0-9_\-]+)"',
                    r"cgid=([A-Za-z0-9_\-]+)"):
            m = re.search(pat, html or "")
            if m:
                cfg["cgid"] = m.group(1)
                break

    m = (re.search(r'"currency(?:Code)?"\s*:\s*"([A-Z]{3})"', html or "")
         or re.search(r"currency(?:Code)?['\"]?\s*[:=]\s*['\"]([A-Z]{3})['\"]", html or ""))
    if m:
        cfg["moneda"] = m.group(1)
    return cfg


def _grid_url(url, cfg, start, sz):
    """`page` es el parámetro que de verdad pagina en algunas tiendas:
    globaldata.pt ignora `start` a secas (devuelve los mismos 40) pero con
    `&page=N` sí cambia el lote. theworks.co.uk pagina con `start` y acepta
    sz=200. Se mandan los tres y cada tienda usa el que entiende."""
    base = "%s://%s" % (urlparse(url).scheme or "https", urlparse(url).netloc)
    loc = cfg["locale"] or "en_GB"
    return ("%s/on/demandware.store/Sites-%s-Site/%s/Search-UpdateGrid"
            "?cgid=%s&start=%d&sz=%d&page=%d"
            % (base, cfg["site_id"], loc, cfg["cgid"], start, sz,
               start // max(sz, 1) + 1))


# ── Lectura de un tile ──────────────────────────────────────────────────────
_RE_PRECIO = re.compile(
    r"(?:£|€|\$|zł|Kč|kr|CHF)\s?\d[\d.,\s]*|\d[\d.,\s]*\s?(?:£|€|\$|zł|Kč|kr|CHF)")


def _limpia(txt):
    return re.sub(r"\s+", " ", (txt or "").replace("\xa0", " ")).strip()


def _texto_precio(nodo):
    """Texto del precio tal como lo muestra la tienda, con su símbolo."""
    if nodo is None:
        return ""
    copia = BeautifulSoup(str(nodo), "lxml")
    for malo in copia.select(".sr-only, .visually-hidden, .screen-reader-text"):
        malo.decompose()
    txt = _limpia(copia.get_text(" ", strip=True))
    m = _RE_PRECIO.search(txt)
    if m:
        return _limpia(m.group(0))
    return ""


def _num(nodo):
    """Valor numérico del atributo `content` (SFRA lo pone siempre)."""
    if nodo is None:
        return None
    for el in [nodo] + nodo.select("[content], [data-price]"):
        v = el.get("content") or el.get("data-price")
        if v:
            try:
                return float(str(v).replace(",", "."))
            except ValueError:
                continue
    return None


def _fmt(valor, moneda):
    if valor is None or valor <= 0:
        return ""
    sim = SIMBOLO.get(moneda or "", "")
    if moneda == "GBP" or sim == "$":
        return "%s%.2f" % (sim or "", valor)
    ent = "{:,.2f}".format(valor)
    ent = ent.replace(",", "\x00").replace(".", ",").replace("\x00", ".")
    return ("%s %s" % (ent, sim)).strip()


_RE_UNIDAD = re.compile(r"/\s*(?:kg|kgs|k?g|l|lt|cl|ml|un|und|unid|m|m2|m²|doses?|lav)\b"
                        r"|€\s*/\s*\w|por\s+(?:kg|litro|unidade)", re.I)


def _es_precio_por_unidad(tile):
    """True si el precio del tile es un €/kg, €/L o €/un (producto a peso).

    No se puede convertir a precio de articulo: se descarta el producto.
    """
    # `.auc-measures--price-per-unit` NO sirve de criterio: en un articulo
    # envasado tambien aparece, y vale lo mismo que el precio ("4.91 €/un").
    # Solo descalifican el peso medio y un unitario en peso/volumen.
    for n in tile.select(".auc-avgWeight, .auc-measures--avg-weight"):
        if _limpia(n.get_text(" ", strip=True)):
            return True
    for n in tile.select(".auc-measures--price-per-unit"):
        if re.search(r"/\s*(?:kg|k|l|lt|cl|ml|g|m2|m²)\b",
                     _limpia(n.get_text(" ", strip=True)), re.I):
            return True
    bloque = tile.select_one("div.price")
    if bloque is None:
        return False
    txt = _limpia(bloque.get_text(" ", strip=True))
    return bool(_RE_UNIDAD.search(txt))


def _nodo_venta(tile):
    """`span.sales` es el precio de VENTA; `sales-original`/`list`/
    `strike-through` son el tachado y `.price-saving` el importe de ahorro."""
    bloque = tile.select_one("div.price, .price.js-price, .price-main, .product-price")
    if bloque is None:
        bloque = tile
    copia = BeautifulSoup(str(bloque), "lxml")
    for malo in copia.select(".price-saving, .sales-original, .strike-through, "
                             ".list, .old-price, .regular-price, .price-standard, "
                             ".was-price, .rrp, .unit-price-per, .price-per-unit, "
                             ".omnibus, .financing, .finance, .installment, "
                             ".pvp-recommended, .pvp-recommended-container, "
                             ".pvp-percentage, .auc-price__stricked, "
                             ".auc-price__promotion, .auc-price__promotion--pdp, "
                             ".auc-avgWeight, .auc-measures, "
                             ".auc-measures--price-per-unit"):
        malo.decompose()
    return copia.select_one("span.sales, .sales, .price-sales, [data-price]") or copia


def _nodo_tachado(tile):
    for sel in (".auc-price__stricked .strike-through", ".auc-price__stricked",
                ".price-saving-rrp-price .strike-through", ".sales-original .list",
                ".sales-original", "span.list", ".strike-through", ".price-standard",
                ".old-price", ".regular-price", ".was-price"):
        n = tile.select_one(sel)
        if n is not None:
            return n
    return None


def _desadorna(titulo):
    """Quita el envoltorio del atributo `title` ("Go to X product page")."""
    t = _limpia(titulo)
    t = re.sub(r"^(?:Go to|Ir a|Ver|Aller|Vai a)\s+", "", t, flags=re.I)
    t = re.sub(r"[\s,]*(?:product page|p.gina de producto|p.gina do produto|"
               r"-\s*Add To Bag|-\s*A.adir)\s*$", "", t, flags=re.I)
    return _limpia(t)


def _nombre(tile):
    for sel in (".product-tile-pdp-link a", ".pdp-link a", ".product-name a",
                ".tile-name a", "a.product-name-link", ".product-tile-name a",
                ".name-link", "h2 a", "h3 a"):
        n = tile.select_one(sel)
        if n is None:
            continue
        txt = _limpia(n.get_text(" ", strip=True))
        titulo = _desadorna(n.get("title") or "")
        # el texto del enlace es el nombre real; el `title` suele venir
        # envuelto ("Go to <nombre> product page") y solo sirve si el texto
        # llega truncado con puntos suspensivos desde el servidor
        if txt and not txt.endswith(("…", "...")):
            return txt
        if titulo:
            return titulo
        if txt:
            return txt
    # JSON de analítica del tile: solo para el NOMBRE (su precio no es fiable)
    for attr in ("data-tracking-product-tile", "data-snk-e-cxt", "data-gtm", "data-analytics"):
        for el in [tile] + tile.select("[%s]" % attr):
            raw = el.get(attr)
            if not raw:
                continue
            try:
                d = json.loads(raw)
            except Exception:
                continue
            d = d[0] if isinstance(d, list) and d and isinstance(d[0], dict) else d
            if isinstance(d, dict):
                for k in ("item_name", "name", "productName", "title"):
                    if d.get(k):
                        return _limpia(str(d[k]))
    for el in tile.select(".product-tile[aria-label], [aria-label]"):
        t = _limpia(el.get("aria-label") or "")
        if t and len(t) > 10 and not t.lower().startswith(("sku", "add", "ir ", "go to")):
            return t
    img = tile.select_one("img[alt]")
    return _limpia(img.get("alt")) if img else ""


def _imagen(tile, base):
    copia = BeautifulSoup(str(tile), "lxml")
    for malo in copia.select("button, svg, .product-lozenge, [class*=lozenge], "
                             "[class*=badge], [class*=flag], [class*=swatch], "
                             "[class*=wishlist], [class*=icon], .promo, .ratings, "
                             ".stars"):
        malo.decompose()
    for img in copia.select("img"):
        for a in ("src", "data-src", "data-original", "data-lazy", "data-image"):
            v = (img.get(a) or "").strip()
            if v and "placeholder" not in v.lower() and not v.startswith("data:"):
                return urljoin(base, "https:" + v if v.startswith("//") else v)
        ss = (img.get("srcset") or img.get("data-srcset") or "").strip()
        if ss:
            v = ss.split(",")[0].strip().split(" ")[0]
            if v:
                return urljoin(base, "https:" + v if v.startswith("//") else v)
    return ""


def _url(tile, base):
    for sel in (".product-tile-pdp-link a[href]", ".pdp-link a[href]",
                "a[href*='.html']", "a[href*='/p/']", "a[href]"):
        a = tile.select_one(sel)
        if a is not None and a.get("href"):
            return urljoin(base, a["href"])
    return ""


def _tiles(soup):
    """Acota al tile del listado: `[data-pid]` a secas cuela el botón de
    añadir a la cesta (spacenk lo lleva con el mismo data-pid)."""
    vistos, salida = set(), []
    for el in soup.select("div.product[data-pid], div.product-tile[data-pid], "
                          "li.product[data-pid], article[data-pid], "
                          ".product-grid [data-pid]"):
        if el.name in ("button", "input", "a", "span"):
            continue
        pid = el.get("data-pid") or ""
        if not pid or pid in vistos:
            continue
        vistos.add(pid)
        salida.append((pid, el))
    return salida


def _parse(html, base_url, moneda=""):
    soup = BeautifulSoup(html or "", "lxml")
    if not moneda:
        moneda = _config(html or "", base_url).get("moneda") or ""
    base = "%s://%s" % (urlparse(base_url).scheme or "https", urlparse(base_url).netloc)
    out = []
    for pid, tile in _tiles(soup):
        if _es_precio_por_unidad(tile):
            continue                      # €/kg, €/L, €/un: no es comparable
        nombre = _nombre(tile)
        nodo = _nodo_venta(tile)
        precio = _texto_precio(nodo) or _fmt(_num(nodo), moneda)
        if not nombre or not precio:
            continue
        prod = {"nombre": nombre, "precio": precio,
                "imagen": _imagen(tile, base), "url": _url(tile, base) or base_url}
        if moneda:
            prod["moneda"] = moneda
        tach = _nodo_tachado(tile)
        if tach is not None:
            pvp = _texto_precio(tach) or _fmt(_num(tach), moneda)
            v_pvp, v_venta = _num(tach), _num(nodo)
            # PVP aparte, y solo si de verdad es MAYOR que el de venta
            if pvp and pvp != precio and (v_pvp is None or v_venta is None or v_pvp > v_venta):
                prod["pvp"] = pvp
        ean = ""                  # data-pid es el id interno de 7 cifras
        if not ean:
            for el in [tile] + tile.select("[itemprop], [data-gtin], [data-ean]"):
                cand = (el.get("data-gtin") or el.get("data-ean") or
                        (el.get("content") if el.get("itemprop") in
                         ("gtin13", "gtin", "gtin14", "gtin12") else ""))
                ean = _ean_valido(cand)
                if ean:
                    break
        if ean:
            prod["ean"] = ean
        out.append(prod)
    return out


# ── Camino httpx (el bueno) ─────────────────────────────────────────────────
def _productos(url, html_previo=""):
    with httpx.Client(timeout=45, headers=_headers(url), follow_redirects=True) as cli:
        html = html_previo
        if not html:
            try:
                r = cli.get(url)
            except Exception:
                return []
            if r.status_code != 200:
                return []
            html = r.text
        cfg = _config(html, url)
        limite = time.monotonic() + PRESUPUESTO
        productos = []
        if cfg["site_id"] and cfg["cgid"]:
            start, sz, vistas = 0, PAGE_SZ, set()
            while len(productos) < MAX_PRODUCTOS and time.monotonic() < limite:
                try:
                    g = cli.get(_grid_url(url, cfg, start, sz),
                                headers={"X-Requested-With": "XMLHttpRequest"})
                except Exception:
                    break
                if g.status_code != 200:
                    break
                lote = _parse(g.text, url, cfg["moneda"])
                servidos = len(lote)          # lo que el servidor renderiza
                lote += _diferidos(cli, g.text, url, cfg["moneda"], lote, limite)
                nuevos = [p for p in lote if p["url"] not in vistas]
                for p in nuevos:
                    vistas.add(p["url"])
                productos.extend(nuevos)
                if not nuevos or servidos == 0:
                    break
                if start == 0 and servidos < sz:
                    sz = servidos             # la tienda topa el tamaño de lote
                start += sz
        if not productos:                      # respaldo: el HTML del listado
            productos = _parse(html, url, cfg["moneda"])
            if productos:
                productos += _diferidos(cli, html, url, cfg["moneda"], productos, limite)
        return productos


def _diferidos(cli, html, url, moneda, ya, limite=None):
    """Tiles que el listado deja sin renderizar y carga el navegador al verlos.

    spacenk.com sirve 12 tiles y deja el resto como
    `<re-call data-pid=... url="/on/demandware.store/.../Globale-Cache?
    remoteIncludeUrl=Tile-Show&pid=...">`. `start`/`sz` del grid los ignora
    (medido: tres combinaciones devuelven los mismos 194.589 bytes), así que
    la única forma sin navegador es pedir cada tile. Se limita a LAZY_MAX.
    """
    soup = BeautifulSoup(html or "", "lxml")
    base = "%s://%s" % (urlparse(url).scheme or "https", urlparse(url).netloc)
    hechos = {p.get("url", "") for p in ya}
    pendientes = []
    for el in soup.select("re-call[url], [data-tile-url], [data-remote-url]"):
        u = el.get("url") or el.get("data-tile-url") or el.get("data-remote-url")
        if u and el.get("data-pid"):
            pendientes.append(urljoin(base, u.replace("&amp;", "&")))
    extra = []
    for u in pendientes[:LAZY_MAX]:
        if limite and time.monotonic() > limite:
            break
        try:
            r = cli.get(u, headers={"X-Requested-With": "XMLHttpRequest"})
        except Exception:
            continue
        if r.status_code != 200:
            continue
        for p in _parse(r.text, url, moneda):
            if p.get("url") and p["url"] not in hechos:
                hechos.add(p["url"])
                extra.append(p)
        time.sleep(LAZY_PAUSA)
    return extra


# ── Puntos de entrada del contrato KSD ──────────────────────────────────────
async def extract_products(page):
    """Reaprovecha el HTML que el worker ya cargó (de ahí salen siteId, locale
    y cgid) y pide el grid completo por httpx. Sin dato fresco → []."""
    import asyncio
    try:
        url = page.url or ""
        html = await page.content()
    except Exception:
        url, html = "", ""
    if not url.startswith("http"):
        return []
    api = await asyncio.to_thread(_productos, url, html)
    dom = _parse(html, url)
    # el navegador puede haber resuelto tiles diferidos que httpx no ve:
    # se queda la lectura con más productos, nunca una mezcla a medias
    return api if len(api) >= len(dom) else dom


async def discover_listing_urls(page, cat_url):
    try:
        html = await page.content()
        url = page.url or cat_url
    except Exception:
        html, url = "", cat_url
    if not html:
        with httpx.Client(timeout=40, headers=_headers(cat_url),
                          follow_redirects=True) as cli:
            try:
                html = cli.get(cat_url).text
                url = cat_url
            except Exception:
                return [cat_url]
    return _categorias(html, url, cat_url)


def _categorias(html, url, cat_url):
    host = urlparse(url).netloc
    base = "https://%s" % host
    raiz = [p for p in urlparse(cat_url or url).path.split("/") if p]
    prefijo = "/" + raiz[0] if raiz else ""
    cands, vistos = [], set()
    for href in re.findall(r'href="([^"#?]+)"', html):
        if href.startswith("http"):
            if urlparse(href).netloc != host:
                continue
            ruta = urlparse(href).path
        elif href.startswith("/"):
            ruta = href
        else:
            continue
        if ruta.endswith((".html", ".js", ".css", ".png", ".jpg", ".svg", ".xml", ".pdf")):
            continue
        if "/on/demandware" in ruta or "/dw/" in ruta:
            continue
        trozos = [p for p in ruta.split("/") if p]
        if not (1 <= len(trozos) <= 4):
            continue
        if any(b in ruta.lower() for b in _BASURA_URL):
            continue
        if not re.fullmatch(r"[a-z0-9/_.\-]+", ruta.lower()):
            continue
        u = base + (ruta if ruta.endswith("/") or "." in trozos[-1] else ruta)
        if u in vistos:
            continue
        vistos.add(u)
        # prioriza las hermanas/hijas de la categoría de partida
        cands.append((0 if prefijo and ruta.startswith(prefijo + "/") else 1, u))
    cands.sort()
    urls = [u for _, u in cands]
    if cat_url and cat_url not in urls:
        urls.insert(0, cat_url)
    return urls[:60]


def scrape(url):
    """Camino de prueba / standalone: httpx puro, sin navegador."""
    return _productos(url)


if __name__ == "__main__":
    todos = []
    for u in sys.argv[1:]:
        todos.extend(scrape(u))
    print(json.dumps(todos, ensure_ascii=False))
