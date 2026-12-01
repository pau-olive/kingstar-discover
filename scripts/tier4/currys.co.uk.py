# requirements: playwright, beautifulsoup4, lxml
# tier: 4
# domain: currys.co.uk
"""Scraper de Currys (currys.co.uk).

Medido el 2026-10-02 desde este servidor, misma IP, sin proxy:

    httpx / requests  ................ 403  Akamai (devuelve una página entera)
    Chrome real CON pantalla (Xvfb) .. 200  ← vía buena

El discriminante es tener display, no la IP. Ninguna variante headless pasa.

MERCADO: **Reino Unido, GBP** (es la única tienda de Currys; el propio dato trae
`"currency":"GBP"` y se guarda en cada producto).

Fuente del dato: el atributo `data-productdatalayer` de cada tarjeta — JSON de
Adobe DataLayer que la propia web usa. De ahí salen:
    name            → nombre COMPLETO (el del DOM lleva pegada la puntuación)
    price[0].revenue→ precio que se cobra  (verificado: 1199 £1,199.00 en el
                      listado y `<span class="sales"><span class="value"
                      content="1199.00">£1,199.00` en la ficha)
    price[0].baseRevenue → el "antes"; se emite APARTE en `pvp` solo si es mayor
    ean[0]          → GTIN de verdad (8806099113759); pasa por dígito de control
    currency        → GBP

Trampas evitadas:
  · **`payment[]` NO es el precio**: es la cuota de financiación (48,59 £/mes a
    36 plazos). Solo se usa `price[].revenue`.
  · El bloque de precio del DOM trae "Save £400.00" (importe de AHORRO) junto al
    precio; por eso no se lee el DOM sino el JSON.
  · Ámbito acotado a `div.product-item-element` (los 20 del listado); los
    `recentlyviewed-pricing` del carrusel quedan fuera.
  · `offerReduction` / "price drop" de `offer[]` son promos, no el precio.

Paginación: `?start=N&sz=20` (así la pagina la propia web). Verificado en el
HTML: start=20, 40, …, 400.
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import time

from bs4 import BeautifulSoup

_CHALLENGE_MARKS = ("just a moment", "un momento", "attention required",
                    "checking your browser", "verifying you are human",
                    "access denied", "pardon our interruption")

# ── EAN: solo con dígito de control GS1 válido ───────────────────────────────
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


def _num(texto):
    """'£1,199.00' / '16,82 €' / '1.299,00' → float. 0.0 si no hay número."""
    t = re.sub(r"[^\d.,]", "", str(texto or ""))
    if not t:
        return 0.0
    if "," in t and "." in t:
        t = t.replace(".", "").replace(",", ".") if t.rfind(",") > t.rfind(".") \
            else t.replace(",", "")
    elif "," in t:
        t = t.replace(",", ".") if len(t.split(",")[-1]) == 2 else t.replace(",", "")
    try:
        return float(t)
    except ValueError:
        return 0.0


def _img_de(el):
    if el is None:
        return ""
    for attr in ("src", "data-src", "data-original", "data-lazy"):
        v = (el.get(attr) or "").strip()
        if v and not v.startswith("data:"):
            return v
    # el srcset de estos CDN lleva comas DENTRO de la URL: no se puede partir
    # por comas, hay que buscar la URL seguida del descriptor.
    ss = el.get("srcset") or ""
    m = re.search(r"(https?://\S+?)\s+\d+(?:\.\d+)?[wx]", ss)
    if m:
        return m.group(1)
    m = re.match(r"\s*(https?://\S+)", ss)
    return m.group(1) if m else ""


async def _is_challenged(page):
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



BASE_URL = "https://www.currys.co.uk"
LOCALE = "en-GB"
TZ = "Europe/London"
MONEDA = "GBP"
_XVFB_DISPLAY = ":95"
SCROLLS = 3
URL_DEMO = BASE_URL + "/tv-and-audio/televisions/tvs"

SEL_CARD = "div.product-item-element"
PAGINA = 20


def _fix_url(url):
    return url


def _fmt_gbp(valor):
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return ""
    return "£{:,.2f}".format(v) if v > 0 else ""


def _parse(html, base_url):
    soup = BeautifulSoup(html or "", "lxml")
    productos, vistos = [], set()
    for card in soup.select(SEL_CARD):
        d = card.select_one("div.product[data-productdatalayer]")
        if d is None:
            continue
        try:
            pdl = json.loads(d["data-productdatalayer"])
        except Exception:
            continue
        if isinstance(pdl, list):
            pdl = pdl[0] if pdl else {}
        if not isinstance(pdl, dict):
            continue

        nombre = str(pdl.get("name") or "").strip()
        bloque = (pdl.get("price") or [{}])
        bloque = bloque[0] if isinstance(bloque, list) and bloque else {}
        precio = _fmt_gbp(bloque.get("revenue"))
        if not nombre or not precio:
            continue

        a = card.select_one('a[href*="/products/"]') or card.select_one("a[href]")
        url = (a.get("href") or "").strip() if a is not None else ""
        if url.startswith("/"):
            url = BASE_URL + url
        if not url:
            url = base_url
        if url in vistos:
            continue
        vistos.add(url)

        prod = {"nombre": nombre, "precio": precio,
                "imagen": _img_de(card.select_one("img")), "url": url,
                "moneda": str(bloque.get("currency") or MONEDA)}
        base = bloque.get("baseRevenue")
        try:
            if base and float(base) > float(bloque.get("revenue") or 0) > 0:
                prod["pvp"] = _fmt_gbp(base)
        except (TypeError, ValueError):
            pass
        ean = ""
        valores = pdl.get("ean")
        if isinstance(valores, list):
            for v in valores:
                ean = _ean_valido(v)
                if ean:
                    break
        else:
            ean = _ean_valido(valores)
        if ean:
            prod["ean"] = ean
        # Sin `asin`: `id`/`sku` (10303250 / 611386) son ids internos de Currys.
        productos.append(prod)
    return productos


async def discover_listing_urls(page, cat_url):
    """Páginas siguientes del listado (`?start=N&sz=20`) y, si no hay listado,
    las categorías del propio menú."""
    base = (cat_url or "").split("?")[0]
    urls = []
    if base.startswith("http"):
        urls.append(cat_url)
        for n in range(1, 6):
            urls.append("%s?start=%d&sz=%d" % (base, n * PAGINA, PAGINA))
    try:
        html = await page.content()
    except Exception:
        html = ""
    extra = sorted(set(re.findall(r'href="(?:https://www\.currys\.co\.uk)?(/[a-z0-9\-]+/[a-z0-9\-]+/[a-z0-9\-]+)"',
                                  html or "")))
    urls += ["%s%s" % (BASE_URL, e) for e in extra
             if not any(b in e for b in ("/help/", "/about/", "/services/", "/brands/"))]
    salida = []
    for u in urls:
        if u and u not in salida:
            salida.append(u)
    return salida[:60]


# ── Sesión propia de Chrome real (con pantalla) ──────────────────────────────
_XVFB_PROC = None


def _ensure_display():
    """En Linux sin DISPLAY arranca un Xvfb. Chrome DEBE tener pantalla: medido
    hoy, headless (bundled o Chrome real) da 403 y con pantalla da 200."""
    global _XVFB_PROC
    if sys.platform.startswith("win") or sys.platform == "darwin":
        return True
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        return True
    if _XVFB_PROC is not None and _XVFB_PROC.poll() is None:
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return True
    lock = "/tmp/.X%s-lock" % _XVFB_DISPLAY.lstrip(":")
    if os.path.exists(lock):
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
        return False


_CHROME_CANDIDATES = [
    "/usr/bin/google-chrome-stable", "/usr/bin/google-chrome",
    "/opt/google/chrome/chrome",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]

_LAUNCH_ARGS = [
    "--no-sandbox", "--disable-dev-shm-usage", "--lang=" + LOCALE,
    "--disable-blink-features=AutomationControlled",
    "--no-first-run", "--no-default-browser-check", "--disable-gpu",
    "--window-size=1366,900",
]

_FRESH = {"pw": None, "browser": None, "ctx": None, "page": None}
_FRESH_LOCK = asyncio.Lock()


async def _fresh_page():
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
        # Sin Chrome real no se pasa el challenge. Mejor nada que un dato falso.
        try:
            await pw.stop()
        except Exception:
            pass
        return None
    ctx = await browser.new_context(locale=LOCALE, timezone_id=TZ,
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


async def _scroll(page):
    try:
        for _ in range(SCROLLS):
            await page.mouse.wheel(0, 2200)
            await page.wait_for_timeout(900)
    except Exception:
        pass


async def _fetch_fresh(url):
    """Chrome real con pantalla. Dato FRESCO o lista vacía: nunca cacheado ni
    de archive.org (un precio de hace meses falsea el margen)."""
    if not url or not url.startswith("http"):
        return []
    async with _FRESH_LOCK:
        page = await _fresh_page()
        if page is None:
            return []
        url = _fix_url(url)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception:
            pass
        deadline = time.time() + 45
        libre = 0
        while time.time() < deadline:
            try:
                html = await page.content()
            except Exception:
                html = ""
            productos = _parse(html, url)
            if productos:
                await _scroll(page)
                try:
                    html = await page.content()
                except Exception:
                    pass
                return _parse(html, url) or productos
            if await _is_challenged(page):
                libre = 0
            else:
                libre += 1
                if libre >= 3:      # cargada y sin challenge: no hay productos
                    return []
            await page.wait_for_timeout(1500)
        return []


# ── Puntos de entrada del contrato KSD ───────────────────────────────────────
async def extract_products(page):
    # 1 — el page del worker (en producción es Chrome real visible → suele valer)
    try:
        html = await page.content()
    except Exception:
        html = ""
    productos = _parse(html, getattr(page, "url", BASE_URL))
    if productos:
        await _scroll(page)
        try:
            html = await page.content()
        except Exception:
            pass
        return _parse(html, getattr(page, "url", BASE_URL)) or productos

    try:
        url = page.url or ""
    except Exception:
        url = ""
    if not url.startswith("http"):
        return []
    # 2 — ¿bloqueado, o categoría sin productos?
    if not await _is_challenged(page):
        return []
    # 3 — reintento con Chrome real + pantalla
    return await _fetch_fresh(url)


async def scrape(url):
    """Camino de prueba / standalone: sesión propia, autocontenida."""
    try:
        return await _fetch_fresh(url)
    finally:
        await _close_fresh()


async def _main():
    urls = sys.argv[1:] or [URL_DEMO]
    todos = []
    for u in urls:
        todos.extend(await _fetch_fresh(u))
    await _close_fresh()
    print(json.dumps(todos, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(_main())
