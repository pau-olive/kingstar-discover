# requirements: playwright, httpx, beautifulsoup4, lxml, undetected-chromedriver, selenium, curl_cffi
"""
Script de scraping para pccomponentes.com.

Estrategia:
  1. DOM directo del page Playwright (si no hay CF)
  2. UC (undetected-chromedriver) + Tor proxy + Xvfb
     → Tor cambia la IP (bypassa bloqueo de datacenter de CF Enterprise)
     → UC parchea Chrome para eliminar señales de automatización
     → Xvfb simula pantalla real
     → Sesión Chrome persistente: una instancia para todas las URLs del worker
  3. Fallback: archive.org
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

BASE_URL    = "https://www.pccomponentes.com"
PROFILE_DIR = "/tmp/pccomp_profile"
PREFS_PATH  = os.path.join(PROFILE_DIR, "Default", "Preferences")
SLIM_PREFS  = {"profile": {"name": "Person 1", "exit_type": "Normal"},
               "browser": {"has_seen_welcome_page": True}}
TOR_PROXY   = "socks5://127.0.0.1:9050"

SEL_CONTAINER = "div.container-iTDhwB"
SEL_NOMBRE    = "h3.product-card__title"
SEL_PRECIO    = "span.priceBase-av5at_"

_ARCHIVE_TIMESTAMPS = [
    "20260303000000",
    "20251018000000",
    "20250601000000",
    "20250201000000",
]
_ARCHIVE_CACHE: dict = {}

# ─── Tor ─────────────────────────────────────────────────────────────────────

_TOR_PROC = None
_TOR_LOCK = threading.Lock()

def _ensure_tor() -> bool:
    """Asegura que Tor está corriendo en 127.0.0.1:9050."""
    global _TOR_PROC
    import socket
    def _tor_alive():
        try:
            s = socket.create_connection(("127.0.0.1", 9050), timeout=1)
            s.close()
            return True
        except Exception:
            return False

    if _tor_alive():
        return True

    with _TOR_LOCK:
        if _tor_alive():
            return True
        try:
            _TOR_PROC = subprocess.Popen(
                ["tor"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            for _ in range(30):
                time.sleep(1)
                if _tor_alive():
                    return True
        except Exception:
            pass
    return False

# ─── Xvfb ────────────────────────────────────────────────────────────────────

_XVFB_PROC    = None
_XVFB_DISPLAY = ":98"
_XVFB_LOCK    = threading.Lock()

def _ensure_display() -> str:
    global _XVFB_PROC
    with _XVFB_LOCK:
        if _XVFB_PROC is None or _XVFB_PROC.poll() is not None:
            lock_file = f"/tmp/.X{_XVFB_DISPLAY.lstrip(':')}-lock"
            if os.path.exists(lock_file):
                try: os.remove(lock_file)
                except Exception: pass
            try:
                _XVFB_PROC = subprocess.Popen(
                    ["Xvfb", _XVFB_DISPLAY, "-screen", "0", "1920x1080x24", "-nolisten", "tcp"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                time.sleep(1)
            except Exception:
                if os.path.exists("/tmp/.X99-lock"): return ":99"
                return os.environ.get("DISPLAY", "")
    return _XVFB_DISPLAY

# ─── Sesión Chrome persistente (Tor + UC) ────────────────────────────────────

_UC_EXECUTOR    = ThreadPoolExecutor(max_workers=1)
_UC_THREAD_LOCK = threading.Lock()
_UC_DRIVER      = None
_UC_DRIVER_LOCK = threading.Lock()

def _cleanup_profile():
    subprocess.run(["pkill", "-9", "-f", f"user-data-dir={PROFILE_DIR}"], capture_output=True)
    time.sleep(1.5)
    for lf in ["Default/LOCK", "SingletonLock", "SingletonCookie", "SingletonSocket"]:
        p = os.path.join(PROFILE_DIR, lf)
        if os.path.exists(p):
            try: os.remove(p)
            except: pass
    try:
        with open(PREFS_PATH, "w") as f:
            json.dump(SLIM_PREFS, f)
    except Exception:
        pass

def _get_driver():
    """Devuelve la instancia Chrome existente o crea una nueva."""
    global _UC_DRIVER
    import undetected_chromedriver as uc
    with _UC_DRIVER_LOCK:
        if _UC_DRIVER is not None:
            try:
                _ = _UC_DRIVER.title
                return _UC_DRIVER
            except Exception:
                _UC_DRIVER = None

        _ensure_tor()
        _cleanup_profile()
        display = _ensure_display()
        os.environ["DISPLAY"] = display

        opts = uc.ChromeOptions()
        opts.add_argument(f"--user-data-dir={PROFILE_DIR}")
        opts.add_argument("--profile-directory=Default")
        opts.add_argument("--no-sandbox")
        opts.add_argument("--disable-dev-shm-usage")
        opts.add_argument("--disable-gpu")
        opts.add_argument("--window-size=1920,1080")
        opts.add_argument("--lang=es-ES")
        opts.add_argument(f"--proxy-server={TOR_PROXY}")

        _UC_DRIVER = uc.Chrome(
            options=opts,
            use_subprocess=True,
            headless=False,
            version_main=147,
            browser_executable_path="/usr/bin/google-chrome",
        )
        return _UC_DRIVER

def _uc_fetch_sync(url: str) -> list[dict]:
    with _UC_THREAD_LOCK:
        try:
            driver = _get_driver()
        except Exception:
            return []

        try:
            driver.get(url)
            time.sleep(3)

            t0 = time.time()
            while time.time() - t0 < 30:
                src = driver.page_source
                if "Un momento" not in src and "Just a moment" not in src:
                    break
                time.sleep(1)
            else:
                return []

            containers = driver.find_elements("css selector", SEL_CONTAINER)
            productos = []
            for el in containers:
                nombre = precio = imagen = prod_url = ""
                try:
                    nombre = el.find_element("css selector", SEL_NOMBRE).text.strip()
                except Exception: pass
                try:
                    precio = el.find_element("css selector", SEL_PRECIO).text.strip()
                except Exception: pass
                try:
                    img = None
                    try: img = el.find_element("css selector", "img.image-UbNt7e")
                    except Exception: pass
                    if not img:
                        try: img = el.find_element("css selector", "img[src]")
                        except Exception: pass
                    if img: imagen = img.get_attribute("src") or ""
                except Exception: pass
                try:
                    prod_url = driver.execute_script(
                        "var a=arguments[0].closest('a[href]');return a?a.href:'';", el
                    ) or ""
                except Exception: pass
                if nombre or precio:
                    if prod_url and not prod_url.startswith("http"): prod_url = BASE_URL + prod_url
                    if imagen and not imagen.startswith("http"): imagen = BASE_URL + imagen
                    productos.append({"nombre": nombre, "precio": precio, "imagen": imagen, "url": prod_url})
            return productos

        except Exception:
            global _UC_DRIVER
            try: driver.quit()
            except Exception: pass
            with _UC_DRIVER_LOCK:
                _UC_DRIVER = None
            return []

# ─── Parsing HTML (archive.org) ──────────────────────────────────────────────

def _parse_products_from_html(html: str) -> list[dict]:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml")
    products = []
    for container in soup.select(SEL_CONTAINER):
        nombre = precio = imagen = prod_url = ""
        el = container.select_one(SEL_NOMBRE)
        if el: nombre = el.get_text(strip=True)
        el = container.select_one(SEL_PRECIO)
        if el: precio = el.get_text(strip=True)
        img = container.select_one("img.image-UbNt7e") or container.select_one("img[src]")
        if img:
            src = img.get("src", "") or ""
            real_src = re.sub(r"^https?://web\.archive\.org/web/\d+(?:im_)?/", "", src)
            imagen = real_src if real_src.startswith("http") else src
        parent = container.parent
        if parent and parent.name == "a":
            href = parent.get("href", "") or ""
            real_href = re.sub(r"^https?://web\.archive\.org/web/\d+/", "", href)
            prod_url = real_href if real_href.startswith("http") else href
        if nombre or precio:
            if prod_url and not prod_url.startswith("http"): prod_url = BASE_URL + prod_url
            if imagen and not imagen.startswith("http"): imagen = BASE_URL + imagen
            products.append({"nombre": nombre, "precio": precio, "imagen": imagen, "url": prod_url})
    return products

# ─── URL cleaner ─────────────────────────────────────────────────────────────

def _clean_url(url: str) -> str:
    url = re.sub(r"[?&]__cf_chl[^&]*", "", url)
    return url.rstrip("?&")

# ─── Fallback: archive.org ────────────────────────────────────────────────────

async def _fetch_from_archive(url: str) -> list[dict]:
    import httpx
    clean_url = _clean_url(url)
    if not clean_url.startswith("http"):
        return []
    base_url = re.sub(r"[?&]page=\d+", "", clean_url).rstrip("?&")
    urls_to_try = [clean_url] if clean_url != base_url else []
    urls_to_try.append(base_url)

    async with httpx.AsyncClient(timeout=25, follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (compatible; KingStar/1.0)"}) as client:
        for target in urls_to_try:
            if target in _ARCHIVE_CACHE:
                cached = _ARCHIVE_CACHE[target]
                if cached: return cached
                continue
            for ts in _ARCHIVE_TIMESTAMPS:
                try:
                    r = await client.get(f"https://web.archive.org/web/{ts}/{target}")
                    if r.status_code != 200: continue
                    products = _parse_products_from_html(r.text)
                    if products:
                        _ARCHIVE_CACHE[target] = products
                        return products
                except Exception: continue
            _ARCHIVE_CACHE[target] = []
    return []

# ─── DOM directo desde Playwright ────────────────────────────────────────────

async def _extract_from_dom(page) -> list[dict]:
    try:
        containers = await page.query_selector_all(SEL_CONTAINER)
    except Exception:
        return []
    if not containers:
        return []
    productos = []
    for el in containers:
        nombre = precio = imagen = url = ""
        try:
            n = await el.query_selector(SEL_NOMBRE)
            if n: nombre = (await n.inner_text()).strip()
        except Exception: pass
        try:
            p = await el.query_selector(SEL_PRECIO)
            if p: precio = (await p.inner_text()).strip()
        except Exception: pass
        try:
            img = await el.query_selector("img.image-UbNt7e") or await el.query_selector("img[src]")
            if img: imagen = (await img.get_attribute("src")) or ""
        except Exception: pass
        try:
            url = await page.evaluate(
                "el => { var a = el.closest('a[href]'); return a ? a.href : ''; }", el)
        except Exception: pass
        if nombre or precio:
            if url and not url.startswith("http"): url = BASE_URL + url
            if imagen and not imagen.startswith("http"): imagen = BASE_URL + imagen
            productos.append({"nombre": nombre, "precio": precio, "imagen": imagen, "url": url})
    return productos

# ─── Función principal ────────────────────────────────────────────────────────

async def extract_products(page) -> list[dict]:
    # 1 — DOM directo (sin CF)
    products = await _extract_from_dom(page)
    if products:
        return products

    # 2 — UC + Tor + Xvfb (salta CF Enterprise)
    try:
        current_url = _clean_url(page.url)
    except Exception:
        current_url = ""

    if current_url:
        loop = asyncio.get_event_loop()
        products = await loop.run_in_executor(_UC_EXECUTOR, _uc_fetch_sync, current_url)
        if products:
            return products

    # 3 — Fallback archive.org
    if current_url:
        return await _fetch_from_archive(current_url)

    return []


# ── Test standalone ───────────────────────────────────────────────────────────
async def _main():
    if len(sys.argv) < 2:
        print("Uso: python3 script.py <url>")
        return
    url = sys.argv[1]
    print(f"Probando: {url}\n")
    display = _ensure_display()
    os.environ["DISPLAY"] = display
    _ensure_tor()
    products = _uc_fetch_sync(url)
    if products:
        print(f"✓ {len(products)} productos")
        for p in products[:3]:
            print(f"  {p['nombre'][:55]}  {p['precio']}")
        print(json.dumps(products, ensure_ascii=False))
        return
    print("UC falló, probando archive.org...")
    products = await _fetch_from_archive(url)
    if products:
        print(f"✓ {len(products)} productos via archive.org")
        print(json.dumps(products, ensure_ascii=False))
    else:
        print("✗ No se encontraron productos")
    global _UC_DRIVER
    if _UC_DRIVER:
        try: _UC_DRIVER.quit()
        except: pass

if __name__ == "__main__":
    asyncio.run(_main())
