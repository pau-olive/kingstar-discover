# requirements: playwright
# tier: 4
# domain: galaxus.fr
"""Scraper de galaxus.fr (Digitec Galaxus, tienda Francia).

ACCESO (medido 2026-10-02 desde este servidor, misma IP, sin proxy):
    httpx a la home / al listado ..................... 403 (Akamai Bot Manager)
    httpx al /graphql interno (replicando la peticion) 403
    Chrome real CON pantalla (Xvfb) .................. 200               <- via buena
El /robots.txt si responde 200 a httpx, pero nada mas: el sitemap y el resto de
la zona van con reto. Tier 4.

FUENTE DEL DATO: el propio GraphQL interno de Galaxus, llamado DESDE DENTRO del
navegador ya autenticado por Akamai (`fetch` en el contexto de la pagina). Esto
da 60 productos por peticion con el precio exacto, frente a parsear un DOM cuyas
clases son hashes que cambian en cada despliegue (`yRGTUHk1`, `yNEJ7cq`).
  * La URL de la operacion persistida se saca de
    `performance.getEntriesByType('resource')` -- es la peticion que la propia
    pagina acaba de hacer, asi que el hash es siempre el del despliegue vivo.
  * `navigationItemId`, `sectorId` y `tagIds` salen de `__NEXT_DATA__`.
  * Cabeceras obligatorias: `x-dg-portal` (32 = galaxus.fr) y
    `x-dg-language` (fr-CH). Sin `x-dg-portal` la API responde
    400 "Missing required header 'X-Dg-Portal'".
  * Paginacion por cursor: `pageInfo.endCursor` -> `after`. Se piden GQL_PAGES
    paginas como mucho.

PRECIO: `price.amountInclusive` (CON IVA), que es el que pinta la tarjeta
(comprobado: 799 EUR en el JSON y "EUR 799.-" en el DOM). Se ignoran a proposito
`price.amountExclusive` (neto) e `insteadOfPrice` (el tachado).

SIN `ean` ni `asin`: el nodo del listado no publica GTIN y `databaseId`
(68052691) es el id interno de Galaxus; emitirlo como EAN daria matches falsos.

RESPALDO DOM: si el GraphQL no esta disponible se parsea el grid de forma
estructural (article que contiene un enlace /product/, nombre del `aria-label`,
precio del nodo con moneda que NO tenga `line-through`), nunca por clase hash.
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import time

BASE_URL = "https://www.galaxus.fr"
LOCALE = "fr-FR"
TIMEZONE = "Europe/Paris"
PORTAL = "32"
DG_LANG = "fr-CH"
IMG_BASE = "https://static01.galaxus.com"
GQL_PAGES = 3            # 3 x 60 = hasta 180 productos por listado
PRODUCT_PATH = "/product/"

_JS_GQL = r"""
async ([portal, lang, pages]) => {
  const perf = performance.getEntriesByType('resource').map(e => e.name)
      .filter(u => u.indexOf('/graphql/o/') >= 0 && /ProductList/i.test(u));
  const nd = document.getElementById('__NEXT_DATA__');
  if (!perf.length || !nd) return null;
  let data;
  try { data = JSON.parse(nd.textContent); } catch (e) { return null; }
  const pp = (data.props || {}).pageProps || {};
  const vars = (pp.preloadedQuery || {}).variables || {};
  let navId = null;
  const dig = o => {
    if (!o || typeof o !== 'object') return;
    if (!navId && o.navigationItem && o.navigationItem.id) navId = o.navigationItem.id;
    if (!navId && o.defaultNavigationItem && o.defaultNavigationItem.id) navId = o.defaultNavigationItem.id;
    for (const k in o) dig(o[k]);
  };
  dig(((pp.preloadedQuery || {}).rawResponse || {}).data || {});
  if (!navId) return null;
  const H = {'content-type': 'application/json',
             'accept': 'application/graphql-response+json; charset=utf-8, application/json; charset=utf-8',
             'x-dg-portal': portal, 'x-dg-language': lang,
             'x-dg-graphql-client-name': 'isomorph', 'x-dg-team': 'endeavour'};
  const out = [];
  let after = null;
  for (let p = 0; p < pages; p++) {
    let r;
    try {
      r = await fetch(perf[0], {method: 'POST', headers: H, body: JSON.stringify({variables: {
        navigationItemId: navId, first: 60, after: after, filters: [],
        sortOrder: 'RELEVANCE', sectorId: vars.sectorId || null,
        tagIds: vars.tagIds || [], asPath: pp.asPath || location.pathname,
        debugInfoEnabled: false}})});
    } catch (e) { break; }
    if (!r.ok) break;
    let j;
    try { j = await r.json(); } catch (e) { break; }
    const node = (j.data || {}).navigationItemById;
    const prods = node ? node.products : null;
    if (!prods || !prods.edges) break;
    for (const e of prods.edges) {
      const n = e.node || {};
      const pr = n.price || {};
      const img = (((n.previewImages || {}).edges || [])[0] || {}).node || {};
      const brand = n.brand || {};
      out.push({
        name: n.name || '',
        brand: brand.showNameInProductName ? (brand.name || '') : '',
        ext: (n.nameExtensions || {}).properties || '',
        amount: pr.amountInclusive,
        currency: pr.currency || '',
        rel: n.relativeUrl || '',
        img: img.relativeUrl || ''
      });
    }
    if (!prods.pageInfo || !prods.pageInfo.hasNextPage) break;
    after = prods.pageInfo.endCursor;
    await new Promise(res => setTimeout(res, 1100));   // <= 1 peticion/segundo
  }
  return out;
}
"""

_JS_DOM = r"""
() => {
  const clean = s => (s || '').replace(/ /g, ' ').replace(/\s+/g, ' ').trim();
  const arts = Array.from(document.querySelectorAll('article'))
      .filter(a => a.querySelector('a[href*="/product/"]'));
  const out = [];
  for (const art of arts) {
    const a = art.querySelector('a[aria-label][href*="/product/"]')
           || art.querySelector('a[href*="/product/"]');
    if (!a) continue;
    let nombre = clean(a.getAttribute('aria-label'));
    if (!nombre) {
      const img = art.querySelector('img[alt]');
      nombre = clean((img ? img.getAttribute('alt') : '')).replace(/^Produktbild\s*/i, '');
    }
    // Precio: nodo hoja con moneda y sin tachado.
    let precio = '';
    for (const el of Array.from(art.querySelectorAll('span, div'))) {
      if (el.children.length > 1) continue;
      const t = clean(el.textContent);
      if (!/(EUR|CHF|€)/.test(t)) continue;
      const st = getComputedStyle(el);
      const stp = el.parentElement ? getComputedStyle(el.parentElement) : null;
      if (/line-through/.test(st.textDecorationLine || '')) continue;
      if (stp && /line-through/.test(stp.textDecorationLine || '')) continue;
      if (el.closest('s, del')) continue;
      const m = t.match(/(\d[\d'’.\s]*(?:,(?:\d{1,2}|–|-))?)/);
      if (!m) continue;
      precio = t;
      break;
    }
    let imagen = '';
    const im = art.querySelector('img[src]');
    if (im) imagen = im.getAttribute('src') || '';
    let url = '';
    try { url = a.href; } catch (e) { url = a.getAttribute('href') || ''; }
    if (nombre && precio) out.push({nombre: nombre, precio: precio, imagen: imagen, url: url});
  }
  return out;
}
"""


def _fmt_price(amount, currency):
    try:
        v = float(amount)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    simbolo = {"EUR": "€", "CHF": "CHF"}.get((currency or "EUR").upper(), currency or "€")
    txt = ("%.2f" % v).replace(".", ",")
    entera, dec = txt.split(",")
    grupos = []
    while len(entera) > 3:
        grupos.insert(0, entera[-3:])
        entera = entera[:-3]
    grupos.insert(0, entera)
    return "%s,%s %s" % (".".join(grupos), dec, simbolo)


def _norm_precio_dom(texto):
    """'EUR799,–' / 'EUR 1'605.99' -> '799,00 €' / '1.605,99 €'."""
    t = re.sub(r"\s+", " ", str(texto or "")).strip()
    moneda = "CHF" if "CHF" in t.upper() else "EUR"
    m = re.search(r"(\d[\d'’.\s]*)(?:,(\d{1,2})|,\s*(–|-))?", t)
    if not m:
        return ""
    entera = re.sub(r"[^\d]", "", m.group(1))
    dec = m.group(2) or "00"
    if len(dec) == 1:
        dec += "0"
    if not entera:
        return ""
    return _fmt_price(float(entera) + float(dec) / 100.0, moneda)


def _limpiar(items, base_url):
    out, vistos = [], set()
    for d in items or []:
        if not isinstance(d, dict):
            continue
        partes = [p for p in (d.get("brand"), d.get("name")) if p]
        nombre = " ".join(partes).strip()
        ext = re.sub(r"\s+", " ", str(d.get("ext") or "")).strip()
        if ext:
            nombre = "%s (%s)" % (nombre, ext)
        nombre = re.sub(r"\s+", " ", nombre).strip()
        precio = _fmt_price(d.get("amount"), d.get("currency"))
        if not nombre or not precio:
            continue
        rel = str(d.get("rel") or "").strip()
        url = (BASE_URL + rel) if rel.startswith("/") else (rel or base_url)
        img = str(d.get("img") or "").strip()
        imagen = (IMG_BASE + img + "_720.jpeg") if img.startswith("/") else img
        if url in vistos:
            continue
        vistos.add(url)
        out.append({"nombre": nombre, "precio": precio, "imagen": imagen, "url": url})
    return out


def _limpiar_dom(items, base_url):
    out, vistos = [], set()
    for d in items or []:
        if not isinstance(d, dict):
            continue
        nombre = re.sub(r"\s+", " ", str(d.get("nombre") or "")).strip()
        precio = _norm_precio_dom(d.get("precio"))
        if not nombre or not precio:
            continue
        url = str(d.get("url") or "").strip().split("?")[0]
        if url.startswith("/"):
            url = BASE_URL + url
        imagen = str(d.get("imagen") or "").strip()
        if imagen.startswith("//"):
            imagen = "https:" + imagen
        clave = url or (nombre + "|" + precio)
        if clave in vistos:
            continue
        vistos.add(clave)
        out.append({"nombre": nombre, "precio": precio, "imagen": imagen,
                    "url": url or base_url})
    return out


async def _extract_from_page(page) -> list:
    try:
        url = page.url
    except Exception:
        url = BASE_URL
    try:
        data = await page.evaluate(_JS_GQL, [PORTAL, DG_LANG, GQL_PAGES])
    except Exception:
        data = None
    items = _limpiar(data, url) if data else []
    if items:
        return items
    try:
        dom = await page.evaluate(_JS_DOM)
    except Exception:
        dom = None
    return _limpiar_dom(dom, url)


# --- Chrome real con pantalla (Xvfb) -----------------------------------------
# Medido el 2026-10-02 desde este servidor, misma IP, SIN proxy:
#   httpx con cabeceras completas .................. 403 (reto anti-bot)
#   Chrome real --headless=new ..................... 403
#   Chrome real CON pantalla (Xvfb) ................ 200
# El discriminante es tener display, no la IP. Mismo patron que desbloqueo
# hornbach.se, pccomponentes.com y decathlon.es.

_CHALLENGE_MARKS = ("just a moment", "nur einen moment", "un momento",
                    "attention required", "access denied", "sicherheits-check",
                    "checking your browser", "verifying you are human",
                    "wird ueberprueft", "pardon our interruption")

_XVFB_DISPLAY = ":98"
_XVFB_PROC = None


def _ensure_display() -> bool:
    """Chrome DEBE tener pantalla. En Linux sin DISPLAY arranca un Xvfb."""
    global _XVFB_PROC
    if sys.platform.startswith("win") or sys.platform == "darwin":
        return True
    if os.environ.get("DISPLAY") and os.path.exists(
            "/tmp/.X11-unix/X" + os.environ["DISPLAY"].lstrip(":").split(".")[0]):
        return True
    if _XVFB_PROC is not None and _XVFB_PROC.poll() is None:
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return True
    if os.path.exists("/tmp/.X%s-lock" % _XVFB_DISPLAY.lstrip(":")):
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return True
    try:
        _XVFB_PROC = subprocess.Popen(
            ["Xvfb", _XVFB_DISPLAY, "-screen", "0", "1366x900x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(2)
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return _XVFB_PROC.poll() is None
    except Exception:
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


_CHROME_CANDIDATES = [
    "/usr/bin/google-chrome-stable", "/usr/bin/google-chrome",
    "/opt/google/chrome/chrome",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]

_LAUNCH_ARGS = [
    "--no-sandbox", "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
    "--no-first-run", "--no-default-browser-check",
    "--window-size=1366,900", "--lang=" + LOCALE,
]

_FRESH = {"pw": None, "browser": None, "ctx": None, "page": None}
_FRESH_LOCK = asyncio.Lock()


async def _fresh_page():
    """Sesion propia de Chrome real con pantalla. El reto se resuelve una vez y
    la cookie vale para las URLs siguientes. Sin Chrome real -> None (mejor
    nada que un precio inventado)."""
    if _FRESH["page"] is not None:
        try:
            await _FRESH["page"].evaluate("1")
            return _FRESH["page"]
        except Exception:
            await _close_fresh()
    if not _ensure_display():
        return None
    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    browser = None
    try:
        browser = await pw.chromium.launch(channel="chrome", headless=False, args=_LAUNCH_ARGS)
    except Exception:
        for exe in _CHROME_CANDIDATES:
            if not os.path.exists(exe):
                continue
            try:
                browser = await pw.chromium.launch(executable_path=exe, headless=False,
                                                   args=_LAUNCH_ARGS)
                break
            except Exception:
                continue
    if browser is None:
        try:
            await pw.stop()
        except Exception:
            pass
        return None
    ctx = await browser.new_context(locale=LOCALE, timezone_id=TIMEZONE,
                                    viewport={"width": 1366, "height": 900})
    page = await ctx.new_page()
    _FRESH.update({"pw": pw, "browser": browser, "ctx": ctx, "page": page})
    return page


async def _close_fresh():
    for key, closer in (("browser", "close"), ("pw", "stop")):
        obj = _FRESH.get(key)
        if obj is not None:
            try:
                await getattr(obj, closer)()
            except Exception:
                pass
    _FRESH.update({"pw": None, "browser": None, "ctx": None, "page": None})


async def _is_challenged(page) -> bool:
    try:
        title = (await page.title() or "").lower()
    except Exception:
        title = ""
    if any(m in title for m in _CHALLENGE_MARKS):
        return True
    try:
        head = (await page.content())[:8000].lower()
    except Exception:
        return False
    return any(m in head for m in _CHALLENGE_MARKS) or "challenge-platform" in head


async def _load(page, url: str) -> list:
    """Carga `url`, espera a que caiga el reto y extrae. Nunca cierra `page`."""
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    except Exception:
        pass
    deadline = time.time() + 40
    libre = 0
    while time.time() < deadline:
        productos = await _extract_from_page(page)
        if productos:
            return productos
        if await _is_challenged(page):
            libre = 0
        else:
            libre += 1
            if libre >= 4:
                return []
        await page.wait_for_timeout(1500)
    return []


async def _fetch_fresh(url: str) -> list:
    if not url or not url.startswith("http"):
        return []
    async with _FRESH_LOCK:
        page = await _fresh_page()
        if page is None:
            return []
        return await _load(page, url)


# --- Puntos de entrada del contrato KSD --------------------------------------

async def extract_products(page) -> list:
    """Lo llama el worker de KSD sobre la pagina ya cargada. NUNCA cierra `page`.

    Si la pagina trae el reto anti-bot, abre una sesion propia de Chrome real con
    pantalla y la recarga. Si no consigue dato FRESCO devuelve [] -- jamas un
    precio cacheado.
    """
    productos = await _extract_from_page(page)
    if productos:
        return productos
    try:
        url = page.url or ""
    except Exception:
        url = ""
    if not url.startswith("http"):
        return []
    if not await _is_challenged(page):
        return []
    return await _fetch_fresh(url)


async def discover_listing_urls(page, cat_url: str) -> list:
    """Galaxus pagina por cursor dentro del propio GraphQL, no por querystring
    (`?page=N` no existe; lo unico que hay es `?take=N`, que solo cambia el
    tamano de la primera tanda). La paginacion se resuelve en extract_products,
    asi que aqui basta la URL de la categoria.
    """
    return [cat_url or (page.url if page else BASE_URL)]


async def scrape(url: str) -> list:
    """Camino de prueba / standalone: sesion propia de Chrome real con pantalla."""
    try:
        page = await _fresh_page()
        if page is None:
            return []
        return await _load(page, url)
    finally:
        await _close_fresh()


async def _main():
    urls = sys.argv[1:] or [BASE_URL + "/fr/s1/producttype/ordinateur-portable-6"]
    todos = []
    for u in urls:
        todos.extend(await scrape(u))
    print(json.dumps(todos, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(_main())
