# requirements: playwright
# tier: 4
# domain: pccomponentes.pt
"""
Script de scraping para pccomponentes.pt (tienda portuguesa de PcComponentes).

Por que se reescribio (auditoria 2026-10-01)
--------------------------------------------
La version que habia en `domain_configs` (v2) definia SOLO `scrape()` y un
bloque `if __name__ == "__main__"`. KSD ejecuta el script con `exec()` fijando
`__name__ = "ks_script_<hash>"` (utils/scrape_runner.py:40), asi que ese bloque
NUNCA se dispara y, al no existir `extract_products(page)`, el worker caia al
fallback de selectores CSS genericos: el script no habia corrido jamas.
Ademas usaba Chromium headless, que aqui recibe 403 de Cloudflare.

Cloudflare (medido el 2026-10-01 desde este servidor, misma IP, sin proxy):

    httpx / curl .................... 403  (cf-mitigated: challenge)
    Chromium bundled headless ....... 403
    Chrome real --headless=new ...... 403
    Chrome real CON pantalla (Xvfb) .. 200 en 3,2 s, sin challenge   <- via buena

Identico a pccomponentes.com: el discriminante es el binario con display, no la
IP. Sin proxies (las IPs disponibles estan igual de bloqueadas).

Estructura de la web (la .pt comparte front con la .com, mismo deploy)
----------------------------------------------------------------------
- Las URLs de categoria llevan prefijo: `/categorias/<slug>` (en la .com es
  `/<slug>` a secas). Paginacion `?page=N`, viva y sin solape.
- El listado trae un JSON-LD `ItemList` en
  `script#microdata-product-list-script` con nombre COMPLETO, url, imagen, sku
  y `offers.price` ya con el precio de VENTA. Es la fuente primaria: no depende
  de clases con hash.
- Respaldo DOM: `div.product-card` (clase BEM, sin hash) dentro de
  `#product-listing-product-grid`. Las hasheadas (`productCard-Y_mbUE`,
  `styledPrice-roCPNV`, `container-iTDhwB`, `image-UbNt7e`) rotan en cada
  despliegue y ya rompieron el script una vez: solo se usan como ultimo recurso.
- Precio de venta = `[data-e2e="price-card"]`. El tachado (PVPR) es
  `[data-e2e="crossedPrice"]` / `.referencePrice-*` y nunca se emite.
- NO se emite `ean` ni `asin`: la tarjeta del listado no trae GTIN. `sku`
  (11015170) y `data-product-id` son ids internos de la tienda y `data-product-mpn`
  es referencia de fabricante; darlos por EAN/ASIN provoca matches falsos.

NO hay fallback a archive.org / Wayback. Si no hay dato fresco se devuelve lista
VACIA: un precio de hace meses presentado como actual contamina el margen sin
dejar rastro. Un hueco se recupera en la siguiente pasada.
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import urljoin, urlparse, urlunparse, parse_qsl, urlencode

BASE_URL = "https://www.pccomponentes.pt"

# Ambito del listado. Deja fuera los carruseles de cross-sell: en una ficha de
# producto el mismo [data-e2e="price-card"] captura 4+ tarjetas de recomendados.
SEL_SCOPE = "#product-listing-product-grid, #product-listing-product-list"
SEL_CARD = "div.product-card"
SEL_JSONLD = "script#microdata-product-list-script"

_CHALLENGE_MARKS = ("just a moment", "um momento", "un momento",
                    "attention required", "checking your browser",
                    "verifying you are human")

MAX_PAGES = 8

# ---------------------------------------------------------------------------
# Normalizacion de un producto
# ---------------------------------------------------------------------------

def _abs(u: str) -> str:
    u = str(u or "").strip()
    if not u:
        return ""
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("http"):
        return u
    return urljoin(BASE_URL + "/", u.lstrip("/"))


def _price_text(value) -> str:
    """Devuelve el precio en formato canonico "1299.00".

    Hace falta normalizarlo aqui: el texto visible es pt-PT ("1.299EUR" son mil
    doscientos noventa y nueve) y la regla `take_first_price` de KSD toma el
    ULTIMO separador como decimal, con lo que "1.299" se convertiria en 1,299 EUR
    -> un error de x1000 en el margen. Emitiendo ya "1299.00" da igual que
    normalize este puesto o no.
    """
    if value is None:
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.2f}"
    s = str(value).replace("\xa0", " ").strip()
    m = re.search(r"\d[\d.,\s]*", s)
    if not m:
        return ""
    raw = re.sub(r"\s", "", m.group(0)).strip(".,")
    if not raw:
        return ""
    last_dot, last_comma = raw.rfind("."), raw.rfind(",")
    sep = max(last_dot, last_comma)
    dec = ""
    if sep >= 0:
        tail = raw[sep + 1:]
        # Grupo de 3 digitos sin mas separadores detras = millar, no decimal
        # ("1.299" -> 1299). Con 1 o 2 digitos es decimal ("86,39", "749.5").
        if tail.isdigit() and len(tail) != 3:
            dec = tail
            raw = raw[:sep]
    ent = re.sub(r"[^\d]", "", raw)
    if not ent and not dec:
        return ""
    if not dec:
        return f"{int(ent):d}.00"
    dec = (dec + "00")[:2]
    return f"{int(ent or 0):d}.{dec}"


def _clean(prod: dict) -> dict | None:
    n = re.sub(r"\s+", " ", str(prod.get("nombre") or "")).strip()
    p = _price_text(prod.get("precio"))
    if not n or not p:
        return None
    # Nombre truncado del listado ("Monitor Alurin...") -> no deberia pasar,
    # el h3 y el JSON-LD lo traen entero, pero si pasa se limpia el relleno.
    n = n.rstrip(" .\u2026")
    return {
        "nombre": n,
        "precio": p,
        "imagen": _abs(prod.get("imagen")),
        "url": _abs(prod.get("url")),
    }


def _dedup(prods: list[dict]) -> list[dict]:
    out, vistos = [], set()
    for pr in prods:
        c = _clean(pr)
        if c is None:
            continue
        key = c["url"] or (c["nombre"], c["precio"])
        if key in vistos:
            continue
        vistos.add(key)
        out.append(c)
    return out

# ---------------------------------------------------------------------------
# Fuente primaria: JSON-LD ItemList del listado
# ---------------------------------------------------------------------------

def _from_jsonld(html: str) -> list[dict]:
    m = re.search(r'<script[^>]*id="microdata-product-list-script"[^>]*>(.*?)</script>',
                  html, re.S)
    if not m:
        return []
    try:
        data = json.loads(m.group(1).strip())
    except Exception:
        return []
    if not isinstance(data, dict) or data.get("@type") != "ItemList":
        return []
    out = []
    for el in data.get("itemListElement") or []:
        if not isinstance(el, dict):
            continue
        item = el.get("item") if isinstance(el.get("item"), dict) else el
        if not isinstance(item, dict) or item.get("@type") != "Product":
            continue
        offers = item.get("offers")
        if isinstance(offers, list):
            offers = offers[0] if offers else {}
        if not isinstance(offers, dict):
            offers = {}
        img = item.get("image")
        if isinstance(img, list):
            img = img[0] if img else ""
        out.append({
            "nombre": item.get("name") or "",
            "precio": offers.get("price"),
            "imagen": img or "",
            "url": item.get("url") or "",
        })
    return _dedup(out)

# ---------------------------------------------------------------------------
# Respaldo: DOM del grid
# ---------------------------------------------------------------------------

_JS_EXTRACT = r"""
() => {
  const scope = document.querySelector("#product-listing-product-grid")
             || document.querySelector("#product-listing-product-list");
  if (!scope) return null;                 // sin grid: no es un listado
  let cards = Array.from(scope.querySelectorAll("div.product-card"));
  if (!cards.length) cards = Array.from(scope.querySelectorAll('div[class*="productCard-"]'));
  const txt = el => (el && el.textContent ? el.textContent.trim() : "");
  const out = [];
  for (const c of cards) {
    const tEl = c.querySelector('[data-e2e="title-card"]')
             || c.querySelector("h3.product-card__title")
             || c.querySelector('[class*="product-card__title"]');
    const imgEl = c.querySelector(".product-card__img-container img")
               || c.querySelector("img");
    // Precio de VENTA. data-e2e="price-card" es el id de test de la web y es
    // estable; el tachado es data-e2e="crossedPrice" (.referencePrice-*) y
    // nunca casa con estos selectores.
    const pEl = c.querySelector('[data-e2e="price-card"]')
             || c.querySelector('span[class*="priceBase-"]')
             || c.querySelector('span[class*="styledPrice-"]');

    const a = c.closest("a[href]") || c.querySelector("a[href]");

    // Nombre: h3 -> title del enlace/imagen (los tres vienen completos).
    let nombre = txt(tEl);
    if (!nombre && a) nombre = (a.getAttribute("data-product-name") || a.getAttribute("title") || "").trim();
    if (!nombre && imgEl) nombre = (imgEl.getAttribute("title") || imgEl.getAttribute("alt") || "").trim();

    // Precio: texto visible; si falta, el data-product-price del enlace
    // (numerico, tambien el de venta: 86.39 frente al tachado 114,99).
    let precio = txt(pEl);
    if (!precio && a) precio = (a.getAttribute("data-product-price") || "").trim();

    let imagen = "";
    if (imgEl) {
      imagen = imgEl.getAttribute("src") || imgEl.getAttribute("data-src") || "";
      if ((!imagen || imagen.startsWith("data:") || /placeholder|blank|spacer/i.test(imagen))
          && imgEl.getAttribute("srcset")) {
        imagen = imgEl.getAttribute("srcset").split(",")[0].trim().split(" ")[0];
      }
      if (!imagen || imagen.startsWith("data:")) imagen = imgEl.currentSrc || "";
    }

    out.push({nombre, precio, imagen, url: a ? a.href : ""});
  }
  return out;
}
"""


def _from_dom_html(html: str) -> list[dict]:
    """Respaldo del respaldo: mismo criterio sobre el HTML (para scrape())."""
    i = html.find('id="product-listing-product-grid"')
    if i < 0:
        i = html.find('id="product-listing-product-list"')
    if i < 0:
        return []
    chunk = html[i:]
    out = []
    for b in re.split(r'(?=<a [^>]*data-testid="normal-link")', chunk)[1:]:
        if "product-card" not in b:
            continue
        href = re.search(r'href="([^"]+)"', b)
        name = (re.search(r'data-e2e="title-card"[^>]*>(.*?)</h3>', b, re.S)
                or re.search(r'data-product-name="([^"]*)"', b))
        price = (re.search(r'data-e2e="price-card"[^>]*>([^<]*)', b)
                 or re.search(r'data-product-price="([^"]*)"', b))
        img = re.search(r'<img[^>]*\ssrc="([^"]+)"', b)
        if not name or not price:
            continue
        nm = re.sub(r"<[^>]+>", "", name.group(1))
        nm = (nm.replace("&quot;", '"').replace("&amp;", "&")
                .replace("&#x27;", "'").replace("&lt;", "<").replace("&gt;", ">"))
        out.append({"nombre": nm, "precio": price.group(1),
                    "imagen": img.group(1) if img else "",
                    "url": href.group(1) if href else ""})
    return _dedup(out)


async def _extract_from_page(page) -> list[dict]:
    # 1 - JSON-LD (fuente estable)
    try:
        html = await page.content()
    except Exception:
        html = ""
    prods = _from_jsonld(html) if html else []
    if prods:
        return prods
    # 2 - DOM via JS, acotado al grid
    try:
        data = await page.evaluate(_JS_EXTRACT)
    except Exception:
        data = None
    if isinstance(data, list) and data:
        return _dedup([d for d in data if isinstance(d, dict)])
    # 3 - DOM sobre el HTML
    return _from_dom_html(html) if html else []


async def _is_challenged(page) -> bool:
    try:
        title = (await page.title() or "").lower()
    except Exception:
        title = ""
    if any(m in title for m in _CHALLENGE_MARKS):
        return True
    try:
        head = (await page.content())[:6000].lower()
    except Exception:
        return False
    return any(m in head for m in _CHALLENGE_MARKS) or "challenge-platform" in head

# ---------------------------------------------------------------------------
# Paginacion
# ---------------------------------------------------------------------------

def _with_page(url: str, n: int) -> str:
    parts = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
         if k.lower() != "page"]
    if n > 1:
        q.append(("page", str(n)))
    return urlunparse(parts._replace(query=urlencode(q)))


def _page_urls(html: str, cat_url: str) -> list[str]:
    """URLs de las paginas siguientes. ?page=N esta verificado vivo:
    page=1/2/3 de /categorias/monitores dan 40 productos cada una y 0 solape."""
    base = _with_page(cat_url or BASE_URL, 1)
    maxp = 1
    for m in re.finditer(r'[?&]page=(\d{1,3})\b', html or ""):
        try:
            maxp = max(maxp, int(m.group(1)))
        except Exception:
            pass
    # tope por numberOfItems del JSON-LD (40 por pagina)
    m = re.search(r'"numberOfItems"\s*:\s*(\d+)', html or "")
    if m:
        try:
            maxp = max(maxp, -(-int(m.group(1)) // 40))
        except Exception:
            pass
    maxp = min(maxp, MAX_PAGES)
    return [base] + [_with_page(base, n) for n in range(2, maxp + 1)]

# ---------------------------------------------------------------------------
# Sesion propia de Chrome real (con pantalla)
# ---------------------------------------------------------------------------

_XVFB_DISPLAY = ":98"
_XVFB_PROC = None


def _ensure_display() -> bool:
    """En Linux sin pantalla arranca un Xvfb. Chrome DEBE tener display:
    cualquier variante headless recibe 403 de Cloudflare."""
    global _XVFB_PROC
    if sys.platform.startswith("win") or sys.platform == "darwin":
        return True
    if os.environ.get("WAYLAND_DISPLAY"):
        return True
    disp = os.environ.get("DISPLAY") or ""
    # Un DISPLAY reenviado por SSH (localhost:10.0) suele no existir dentro del
    # worker; se prueba y, si no sirve, se levanta el Xvfb propio.
    if disp and not disp.startswith("localhost"):
        return True
    if _XVFB_PROC is not None and _XVFB_PROC.poll() is None:
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return True
    if os.path.exists("/tmp/.X%s-lock" % _XVFB_DISPLAY.lstrip(":")):
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return True
    try:
        _XVFB_PROC = subprocess.Popen(
            ["Xvfb", _XVFB_DISPLAY, "-screen", "0", "1920x1080x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(2)
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return _XVFB_PROC.poll() is None
    except Exception:
        if disp:
            return True
        return False


_CHROME_CANDIDATES = [
    "/usr/bin/google-chrome-stable", "/usr/bin/google-chrome",
    "/opt/google/chrome/chrome",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]

_LAUNCH_ARGS = [
    "--no-sandbox", "--disable-dev-shm-usage", "--lang=pt-PT",
    "--disable-blink-features=AutomationControlled",
    "--no-first-run", "--no-default-browser-check",
    "--window-size=1920,1080",
]

_FRESH = {"pw": None, "browser": None, "ctx": None, "page": None}
_FRESH_LOCK = asyncio.Lock()


async def _fresh_page():
    """Chrome real con pantalla, sesion persistente: el challenge se resuelve
    una vez y vale para el resto de URLs."""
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
        # Sin Chrome real no se pasa el challenge. Mejor nada que un dato viejo.
        try:
            await pw.stop()
        except Exception:
            pass
        return None

    ctx = await browser.new_context(locale="pt-PT", timezone_id="Europe/Lisbon",
                                    viewport={"width": 1920, "height": 1080})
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


async def _goto_fresh(url: str):
    """Abre la URL en Chrome real y espera a que haya listado (o se rinde).
    Devuelve el `page` listo, o None."""
    if not url or not url.startswith("http"):
        return None
    page = await _fresh_page()
    if page is None:
        return None
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    except Exception:
        pass
    deadline = time.time() + 35
    libre = 0
    while time.time() < deadline:
        try:
            if await page.query_selector(SEL_JSONLD) or await page.query_selector(SEL_CARD):
                return page
        except Exception:
            pass
        if await _is_challenged(page):
            libre = 0
        else:
            # Cargada y sin challenge: 3 s de gracia al render. Si no salen
            # tarjetas, la categoria simplemente no tiene productos.
            libre += 1
            if libre >= 3:
                return page
        await page.wait_for_timeout(1000)
    return page


async def _fetch_fresh(url: str) -> list[dict]:
    async with _FRESH_LOCK:
        page = await _goto_fresh(url)
        if page is None:
            return []
        return await _extract_from_page(page)

# ---------------------------------------------------------------------------
# Puntos de entrada del contrato KSD
# ---------------------------------------------------------------------------

async def extract_products(page) -> list[dict]:
    # 1 - el page que trae el worker (en Windows ya es Chrome real visible)
    productos = await _extract_from_page(page)
    if productos:
        return productos

    try:
        url = page.url or ""
    except Exception:
        url = ""
    if not url.startswith("http"):
        return []

    # 2 - ¿venia bloqueado, o la categoria no tiene productos?
    if not await _is_challenged(page):
        return []

    # 3 - reintento con Chrome real + pantalla. Dato FRESCO o nada.
    return await _fetch_fresh(url)


async def discover_listing_urls(page, cat_url) -> list[str]:
    url = cat_url or ""
    try:
        if not url:
            url = page.url or ""
    except Exception:
        pass
    try:
        html = await page.content()
    except Exception:
        html = ""
    if (not html) or (not _from_jsonld(html) and 'id="product-listing-product-grid"' not in html):
        async with _FRESH_LOCK:
            p = await _goto_fresh(url)
            if p is not None:
                try:
                    html = await p.content()
                except Exception:
                    html = ""
    return _page_urls(html, url)


async def scrape(url: str) -> list[dict]:
    """Camino de prueba / standalone: mismo extractor, sesion propia.
    Se cierra al salir para que cada llamada sea autocontenida (los runners de
    prueba abren un event loop por URL y los objetos de Playwright no
    sobreviven al cierre del loop)."""
    try:
        return await _fetch_fresh(url)
    finally:
        await _close_fresh()


async def _main():
    urls = sys.argv[1:] or [BASE_URL + "/categorias/monitores"]
    todos = []
    for u in urls:
        todos.extend(await _fetch_fresh(u))
    await _close_fresh()
    print(json.dumps(todos, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(_main())
