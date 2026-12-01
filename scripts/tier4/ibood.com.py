# requirements: playwright
# tier: 4
# domain: ibood.com
"""iBOOD ("Internet's Best Online Offer Daily"): outlet de ofertas con reloj.

MODELO DE NEGOCIO (comprobado el 02/10/2026): NO es "una sola oferta del dia".
Hay 9 verticales navegables (electronics, household, living, diy,
fashion-accessories, consumables, sports-outdoor, experiences, extra), un
listado /all-offers con ~184 ofertas vivas a la vez, paginas de marca (/b/...) y
taxonomias (/t/<slug>/<id>). Cada oferta dura dias ("Nog 5 dagen") y se agota;
el catalogo rota entero cada pocos dias. Es decir: SI tiene catalogo navegable
y sirve para arbitraje, pero con stock corto y vida util del dato muy breve.

ESTRUCTURA: `www.ibood.com` es solo un selector de pais -> redirige a
/shops/<lang>/select-shop. Las tiendas reales son rutas
`/<lang>/s-<pais>/...` (nl, be, de, at, fr: EUR; pl: PLN). La web es Next.js y
pide los productos a su API interna `https://api.ibood.io/search/items/live`
con las cabeceras `ibex-tenant-id` / `ibex-shop-id`.

POR QUE TIER 4: Akamai ("Access Denied", errors.edgesuite.net) corta httpx en
TODO lo que no sea la portada, y tambien en api.ibood.io. Solo pasa un Chrome
real. Por eso se lee el DOM ya renderizado, sin proxies.

TRAMPAS COMPROBADAS:
- `txt-recommended-price` = "Adviesprijs fabrikant" (PVP del fabricante, el
  tachado). Vive en OTRO bloque, fuera de `flex-hor-price`: el precio de venta
  es solo el de `flex-hor-price`. Verificado en ficha
  /o/philips-65-inch-4k-qd-mini-led-ambilight-tv/3448331: "Adviesprijs
  fabrikant € 1.199,00" y precio real "799,-" (la API interna dice
  price=799 / referencePrice=1199).
- La ficha ofrece financiacion ("Betaal in 3x € 266,33 per maand"): ese importe
  NO es el precio. Queda fuera porque solo se lee el bloque del precio.
- El precio viene partido en dos nodos: `_price_` "39," + `_priceSup_` "95".
  Hay que concatenar con textContent (sin separador) o sale "39, 95".
- El precio del DOM NO lleva simbolo ("799,-"), asi que se le pone el de la
  tienda del propio path (€ / zł). No se convierte nada.
- Dentro de la tarjeta hay un `img` con el logo de la marca: se descarta por
  clase para no emitir el logo como foto del producto.
- Se excluyen las tarjetas de recomendadores y de marcas/taxonomias (el enlace
  las marca con `ibx_tag`), que son cross-sell y no son de la categoria.
- Precios B2C con IVA incluido (los shops son `b2bMode: none`).
- El listado NO publica EAN/GTIN en ningun sitio -> no se emite `ean`.
  `asin` jamas.
"""
import json
import re
import sys

BASE = "https://www.ibood.com/nl/s-nl/all-offers"
VERTICALES = ["electronics", "household", "living", "diy", "fashion-accessories",
              "consumables", "sports-outdoor", "experiences", "extra"]
SIMBOLO_POR_TIENDA = {"s-pl": "zł"}        # el resto de tiendas facturan en EUR
SIMBOLO_DEFECTO = "€"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")

# JS que recorre las tarjetas ya renderizadas y saca los campos crudos.
_JS = r"""
() => {
  const malos = /recommender|brands|taxonom|crosssell|upsell/i;
  const vistos = new Set();
  const out = [];
  for (const box of document.querySelectorAll('[data-testid^="box-"]')) {
    const a = box.querySelector('a[href*="/o/"]');
    const h = box.querySelector('h2');
    const pb = box.querySelector('[data-testid="flex-hor-price"]');
    if (!a || !h || !pb) continue;
    let href = a.href || '';
    let tag = '';
    try { tag = new URL(href, location.href).searchParams.get('ibx_tag') || ''; } catch (e) {}
    if (malos.test(tag)) continue;                       // cross-sell, no catalogo
    href = href.split('?')[0].split('#')[0];
    if (!href || vistos.has(href)) continue;
    // precio de VENTA: solo este bloque (el PVP tachado vive fuera de el)
    const precio = (pb.textContent || '').replace(/\s+/g, '');
    if (!/\d/.test(precio)) continue;
    const nombre = (h.textContent || '').replace(/\s+/g, ' ').trim();
    if (!nombre) continue;
    // imagen del producto: nunca el logo de la marca
    let imagen = '';
    for (const img of box.querySelectorAll('img')) {
      const cls = img.className || '';
      if (/_logo_/.test(cls)) continue;
      if (!/_image_/.test(cls) && !img.hasAttribute('sizes')) continue;
      const ss = img.getAttribute('srcset') || '';
      let mejor = '', ancho = -1;
      for (const parte of ss.split(',')) {
        const bits = parte.trim().split(/\s+/);
        if (!bits[0] || bits[0].startsWith('data:')) continue;
        const w = bits[1] ? parseInt(bits[1].replace(/\D/g, '') || '0', 10) : 0;
        if (w > ancho) { ancho = w; mejor = bits[0]; }
      }
      imagen = mejor || img.getAttribute('src') || '';
      if (imagen) break;
    }
    vistos.add(href);
    out.push({nombre: nombre, precio_crudo: precio, imagen: imagen, url: href});
  }
  return out;
}
"""


# ── normalizacion del precio ────────────────────────────────────────────────
def _tienda(url):
    m = re.search(r"/(s-[a-z]{2})(?:/|$)", url or "")
    return m.group(1) if m else "s-nl"


def _simbolo(url):
    return SIMBOLO_POR_TIENDA.get(_tienda(url), SIMBOLO_DEFECTO)


def _num(texto):
    """'799,-' -> 799.0 · '1.199,-' -> 1199.0 · '39,95' -> 39.95"""
    crudo = re.sub(r"[^\d.,-]", "", texto or "")
    crudo = re.sub(r",-$|,$|\.-$", "", crudo)
    if "," in crudo and "." in crudo:
        crudo = (crudo.replace(".", "") if crudo.rfind(",") > crudo.rfind(".")
                 else crudo.replace(",", ""))
    elif "," in crudo:
        ent, _, dec = crudo.rpartition(",")
        crudo = (ent.replace(".", "") + "." + dec) if len(dec) in (1, 2) else crudo.replace(",", "")
    elif crudo.count(".") >= 1 and len(crudo.split(".")[-1]) == 3:
        crudo = crudo.replace(".", "")
    try:
        return float(crudo)
    except ValueError:
        return None


def _precio(texto, simbolo):
    v = _num(texto)
    if v is None or v <= 0:
        return ""
    s = f"{v:,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")
    return f"{s} {simbolo}"


def _limpiar(crudos, url):
    simbolo = _simbolo(url)
    out = []
    for p in crudos or []:
        precio = _precio(p.get("precio_crudo", ""), simbolo)
        nombre = re.sub(r"\s+", " ", (p.get("nombre") or "")).strip()
        if not (nombre and precio):
            continue
        # sin `ean` (iBOOD no lo publica) y sin `asin` (nunca se inventa)
        out.append({"nombre": nombre, "precio": precio,
                    "imagen": p.get("imagen") or "", "url": p.get("url") or url})
    return out


# ── puntos de entrada del contrato KSD ──────────────────────────────────────
async def _cargar(page):
    """Espera a que React pinte precios y baja para soltar el lazy-load."""
    try:
        await page.wait_for_selector('[data-testid="flex-hor-price"]', timeout=25000)
    except Exception:
        return False
    previos = -1
    for _ in range(8):
        try:
            n = await page.evaluate(
                '() => document.querySelectorAll(\'[data-testid="flex-hor-price"]\').length')
        except Exception:
            break
        if n == previos:
            break
        previos = n
        try:
            await page.mouse.wheel(0, 4000)
        except Exception:
            pass
        await page.wait_for_timeout(1200)
    return True


async def extract_products(page):
    """Productos de la pagina ya abierta. Sin dato fresco -> lista vacia."""
    if not await _cargar(page):
        return []
    try:
        crudos = await page.evaluate(_JS)
    except Exception:
        return []
    return _limpiar(crudos, page.url)


async def discover_listing_urls(page, cat_url):
    """Listados de la tienda: /all-offers y las 9 verticales."""
    url = cat_url or (page.url if page is not None else BASE)
    m = re.search(r"https?://[^/]+/([a-z]{2})/(s-[a-z]{2})", url)
    lang, tienda = (m.group(1), m.group(2)) if m else ("nl", "s-nl")
    raiz = f"https://www.ibood.com/{lang}/{tienda}"
    urls = [f"{raiz}/all-offers"] + [f"{raiz}/v/{v}" for v in VERTICALES]
    if cat_url and cat_url not in urls:
        urls.insert(0, cat_url)
    return urls


# ── standalone / pruebas: Chrome real (Akamia corta httpx) ──────────────────
def scrape(url):
    from playwright.sync_api import sync_playwright
    objetivo = url or BASE
    if re.fullmatch(r"https?://(www\.)?ibood\.com/?", objetivo or ""):
        objetivo = BASE
    lang = (re.search(r"ibood\.com/([a-z]{2})/", objetivo) or [None, "nl"])[1]
    crudos = []
    with sync_playwright() as p:
        nav = p.chromium.launch(
            channel="chrome", headless=False,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"])
        ctx = nav.new_context(locale=f"{lang}-{lang.upper()}", user_agent=UA,
                              viewport={"width": 1366, "height": 900})
        pg = ctx.new_page()
        try:
            pg.goto(objetivo, wait_until="domcontentloaded", timeout=70000)
            pg.wait_for_selector('[data-testid="flex-hor-price"]', timeout=30000)
            previos = -1
            for _ in range(8):
                n = pg.evaluate(
                    '() => document.querySelectorAll(\'[data-testid="flex-hor-price"]\').length')
                if n == previos:
                    break
                previos = n
                pg.mouse.wheel(0, 4000)
                pg.wait_for_timeout(1200)
            crudos = pg.evaluate(_JS)
            objetivo = pg.url
        except Exception:
            crudos = []
        finally:
            ctx.close()
            nav.close()
    return _limpiar(crudos, objetivo)


if __name__ == "__main__":
    destino = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(destino), ensure_ascii=False))
