# requirements: httpx
# tier: 3
# domain: canon.co.uk
"""Scraper de la TIENDA Canon (canon.co.uk) — D2C real, no PVP orientativo.

Medido el 2026-10-02 desde este servidor, misma IP, sin proxy:

    httpx sobre www.canon.co.uk/...            403 Akamai "Access Denied"
    Chrome real headless                      403
    Chrome real CON pantalla (Xvfb)           200
    API interna SCAPI (commercecloud)         200  ← vía buena, SIN navegador

Canon es fabricante **y** tienda D2C: las fichas de /store/ traen precio
comprable ("Añadir a la cesta" / "In den Warenkorb" / "Add to basket") y stock
("Disponible online"). Las páginas de catálogo que NO están bajo /store/
(p.ej. /cameras/) son de producto, sin precio: este script no las toca.

Fuente de datos: Salesforce Commerce Cloud (PWA Kit). Las credenciales públicas
del cliente SLAS salen del propio HTML de la tienda:
    shortCode o711u7q2 · org f_ecom_bkrv_prd · clientId 302db941-… · siteId canon-uk
El host de la API (`*.api.commercecloud.salesforce.com`) NO está detrás de
Akamai, así que se llama con httpx:

  1. SLAS guest (PKCE) → access_token.                redirect_uri https://www.canon.co.uk/callback
  2. Shopper SEO `url-mapping?urlSegment=<slug>`      slug de la URL → cgid real
     (el slug SEO no es el id de catálogo: "objetivos-rf-rfs" → "rf-lenses").
  3. Shopper Search `product-search?refine=cgid=<cgid>&limit=200`
     → productName, price, c_listPrice, c_ean (GTIN-13 de verdad), c_mediaAssetID.

Precio: `price` es el de venta; `c_listPrice` es el PVP. Se emite el de venta en
`precio` y, SOLO si el PVP es mayor, se añade aparte en `pvp` para que no se
confundan (verificado contra ficha, ver notas de la tanda).
EAN: `c_ean` pasa por dígito de control GS1; si no es válido no se emite.
`productId` (p.ej. 5438C001) es el código de pedido de Canon, NO un GTIN ni un
ASIN: nunca se emite como tal.
Mercado: canon-uk · moneda GBP · locale en-GB.
Sin dato fresco → lista vacía (nunca cacheado ni de archivo).
"""
import asyncio
import base64
import hashlib
import json
import os
import re
import sys
import unicodedata
from urllib.parse import urlparse, parse_qs

import httpx

DOMAIN = "canon.co.uk"
HOST = "www.canon.co.uk"
BASE_URL = "https://www.canon.co.uk"
SITE_ID = "canon-uk"
LOCALE = "en-GB"
CURRENCY = "GBP"

SHORT_CODE = "o711u7q2"
ORG_ID = "f_ecom_bkrv_prd"
CLIENT_ID = "302db941-7a57-433a-9998-42addbbc6669"
API = "https://%s.api.commercecloud.salesforce.com" % SHORT_CODE
REDIRECT_URI = BASE_URL + "/callback"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36")
IMG = "https://i1.adis.ws/i/canon/%s?w=800&bg=rgb(245,246,246)&fmt=jpg&qlt=80&sm=aspect&aspect=1:1"
PAGE_LIMIT = 200          # tope de la API
MAX_PRODUCTS = 400        # 2 páginas por categoría, de sobra para el listado

_TOKEN = {"value": None}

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


# ── Formato de precio tal como lo muestra la tienda ──────────────────────────
def _fmt(valor):
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    if CURRENCY == "GBP":
        return "£{:,.2f}".format(v)
    entero = "{:,.2f}".format(v)
    return entero.replace(",", "\x00").replace(".", ",").replace("\x00", ".") + " €"


def _slug(texto):
    s = unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return re.sub(r"-+", "-", s).strip("-")


def _pdp_url(nombre, product_id):
    sl = _slug(nombre)
    if not sl.startswith("canon"):
        sl = "canon-" + sl
    return "%s/store/%s/%s/" % (BASE_URL, sl, product_id)


# ── Llamadas a la API (sincronas, httpx) ─────────────────────────────────────
def _guest_token(client):
    verifier = base64.urlsafe_b64encode(os.urandom(48)).decode().rstrip("=")
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    r = client.get("%s/shopper/auth/v1/organizations/%s/oauth2/authorize" % (API, ORG_ID),
                   params={"client_id": CLIENT_ID, "code_challenge": challenge,
                           "response_type": "code", "redirect_uri": REDIRECT_URI,
                           "hint": "guest", "channel_id": SITE_ID},
                   follow_redirects=False)
    loc = r.headers.get("location", "")
    q = parse_qs(urlparse(loc).query)
    if "code" not in q:
        return None
    r2 = client.post("%s/shopper/auth/v1/organizations/%s/oauth2/token" % (API, ORG_ID),
                     data={"grant_type": "authorization_code_pkce", "code": q["code"][0],
                           "client_id": CLIENT_ID, "code_verifier": verifier,
                           "redirect_uri": REDIRECT_URI, "usid": q.get("usid", [""])[0],
                           "channel_id": SITE_ID})
    if r2.status_code != 200:
        return None
    return r2.json().get("access_token")


def _cgid_from_url(client, token, url):
    """slug SEO de la URL → id de categoría de catálogo (cgid)."""
    if not url:
        return ""
    q = parse_qs(urlparse(url).query)
    for clave in ("cgid", "refine"):
        for v in q.get(clave, []):
            m = re.search(r"cgid=([\w\-]+)", v) or (re.match(r"^[\w\-]+$", v) and re.match(r"^([\w\-]+)$", v))
            if m:
                return m.group(1)
    partes = [p for p in urlparse(url).path.split("/") if p]
    if partes and partes[0] == "store":
        partes = partes[1:]
    if not partes:
        return ""
    slug = partes[-1]
    h = {"Authorization": "Bearer " + token, "User-Agent": UA}
    for seg in (slug, "/".join(partes)):
        try:
            r = client.get("%s/site/shopper-seo/v1/organizations/%s/url-mapping" % (API, ORG_ID),
                           params={"siteId": SITE_ID, "urlSegment": seg}, headers=h)
        except Exception:
            continue
        if r.status_code == 200:
            d = r.json()
            if d.get("resourceType") == "category" and d.get("resourceId"):
                return d["resourceId"]
    return ""


def _hits(client, token, cgid):
    h = {"Authorization": "Bearer " + token, "User-Agent": UA}
    out, offset = [], 0
    while len(out) < MAX_PRODUCTS:
        try:
            r = client.get("%s/search/shopper-search/v1/organizations/%s/product-search" % (API, ORG_ID),
                           params={"siteId": SITE_ID, "refine": "cgid=" + cgid,
                                   "limit": PAGE_LIMIT, "offset": offset,
                                   "locale": LOCALE, "currency": CURRENCY},
                           headers=h)
        except Exception:
            break
        if r.status_code != 200:
            break
        d = r.json()
        hits = d.get("hits") or []
        out.extend(hits)
        total = d.get("total") or 0
        offset += len(hits)
        if not hits or offset >= total:
            break
    return out


def _parse_hits(hits):
    productos, vistos = [], set()
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        nombre = str(hit.get("productName") or "").strip()
        pid = str(hit.get("productId") or "").strip()
        precio = _fmt(hit.get("price"))
        if not nombre or not precio:
            continue
        if pid in vistos:
            continue
        vistos.add(pid)
        prod = {"nombre": nombre, "precio": precio,
                "imagen": IMG % str(hit["c_mediaAssetID"]).split("|")[0].strip() if hit.get("c_mediaAssetID") else "",
                "url": _pdp_url(nombre, pid) if pid else BASE_URL + "/store/",
                "moneda": str(hit.get("currency") or CURRENCY)}
        # PVP del fabricante APARTE: solo si es mayor que el precio de venta.
        try:
            lp, pv = float(hit.get("c_listPrice") or 0), float(hit.get("price") or 0)
        except (TypeError, ValueError):
            lp = pv = 0
        if lp > pv > 0:
            prod["pvp"] = _fmt(lp)
        ean = _ean_valido(hit.get("c_ean"))
        if ean:
            prod["ean"] = ean
        productos.append(prod)
    return productos


def _productos_de_url(url):
    with httpx.Client(timeout=40, headers={"User-Agent": UA}) as client:
        token = _TOKEN["value"] or _guest_token(client)
        if not token:
            return []
        _TOKEN["value"] = token
        cgid = _cgid_from_url(client, token, url)
        if not cgid:
            return []
        hits = _hits(client, token, cgid)
        if not hits:                    # token caducado → uno nuevo y reintento
            token = _guest_token(client)
            if not token:
                return []
            _TOKEN["value"] = token
            hits = _hits(client, token, cgid)
        return _parse_hits(hits)


# ── Puntos de entrada del contrato KSD ───────────────────────────────────────
async def extract_products(page):
    """La API manda; el DOM del `page` solo sirve para sacar el cgid si el
    slug SEO no se resuelve (y como último recurso, para no volver vacío)."""
    try:
        url = page.url or ""
    except Exception:
        url = ""
    productos = await asyncio.to_thread(_productos_de_url, url) if url.startswith("http") else []
    if productos:
        return productos

    # cgid directamente del HTML ya cargado (PWA Kit lo deja en la página)
    try:
        html = await page.content()
    except Exception:
        html = ""
    m = re.search(r"cgid[=\"':\\]{1,4}([\w\-]+)", html or "")
    if m:
        cgid = m.group(1)

        def _por_cgid():
            with httpx.Client(timeout=40, headers={"User-Agent": UA}) as client:
                token = _guest_token(client)
                return _parse_hits(_hits(client, token, cgid)) if token else []

        productos = await asyncio.to_thread(_por_cgid)
        if productos:
            return productos

    return await _extract_dom(page)


async def _extract_dom(page):
    """Respaldo: las 12 tarjetas que el PLP trae renderizadas. Sin EAN.
    `[data-testid="product-tile-price"]` es el precio de VENTA; el PVP, cuando
    existe, va en otro nodo y nunca casa con ese data-testid."""
    js = r"""
    () => {
      const out = [];
      for (const t of document.querySelectorAll('[data-testid="product-tile"]')) {
        const a = t.querySelector('a[href]');
        const h = t.querySelector('h3');
        const p = t.querySelector('[data-testid="product-tile-price"]');
        const img = t.querySelector('picture img, img');
        if (!h || !p) continue;
        const nombre = h.textContent.trim(), precio = p.textContent.trim();
        if (!nombre || !precio) continue;
        out.push({nombre, precio,
                  url: a ? a.href : "",
                  imagen: img ? (img.getAttribute('src') || "") : ""});
      }
      return out;
    }
    """
    try:
        data = await page.evaluate(js)
    except Exception:
        return []
    salida = []
    for d in data or []:
        d["moneda"] = CURRENCY
        salida.append(d)
    return salida


async def discover_listing_urls(page, cat_url):
    """Categorías de la tienda a partir del menú de /store/ (y de la propia
    página). Solo rutas /store/<slug>/, nunca el catálogo sin precio."""
    try:
        html = await page.content()
    except Exception:
        html = ""
    slugs = set(re.findall(r'href="(?:https://%s)?(/store/[a-z0-9\-]{3,60}/)"' % re.escape(HOST), html or ""))
    basura = ("contact", "delivery-information", "warranty", "terms", "returns",
              "faqs", "site-map", "guia", "buying-guide", "why-buy", "policy",
              "conditions", "unidays", "garantia", "legal", "eligibility",
              "subscription", "localizador", "ink-repeat", "repeat-and-save")
    urls = ["https://%s%s" % (HOST, s) for s in sorted(slugs)
            if not any(b in s for b in basura)]
    if cat_url and cat_url not in urls:
        urls.insert(0, cat_url)
    return urls[:60]


def scrape(url):
    """Camino de prueba / standalone: httpx puro, sin navegador."""
    return _productos_de_url(url)


if __name__ == "__main__":
    urls = sys.argv[1:] or ["%s/store/" % BASE_URL]
    todos = []
    for u in urls:
        todos.extend(scrape(u))
    print(json.dumps(todos, ensure_ascii=False))
