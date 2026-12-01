# requirements: httpx
# tier: 3
# domain: on4tech.pt
#
# on4tech.pt (plataforma "Memogadget"/p2-c-/p3-p-) — JSON embebido + API interna.
#
# IMPORTANTE — NO HACE FALTA PAGINAR:
#   La pagina de categoria (/p2-c-{ID}-{slug}-pt) trae en un <script> inline
#   `var products=[{...}]` con el CATALOGO COMPLETO de la categoria (p.ej. 388
#   productos en /p2-c-1059-apple-iphone-pt, 573 en /p2-c-1016-discos-internos-ssd-pt).
#   El DOM solo pinta 18 tarjetas .prd_d y el boton button.product_button_next
#   es 100% client-side: recorta ese mismo array en JS. Por eso NO se clica nada
#   ni se pide ?page=N: con UNA sola peticion httpx ya tenemos todos los productos.
#
# Mapa de campos del array inline:
#   a1 = id de producto · a10 = nombre (HTML-escapado) · a4 = precio final EUR
#   a6 = pvp · a5 = precio tachado · a7 = stock · a17 = id marca
#
# Enriquecimiento (opcional, mejora imagen y URL canonica):
#   GET https://www.on4tech.pt/ajax/ajax_prod_info.php?filterdProducts=id1;id2;...
#   -> JSON con a3=ref, a4=precio, a9=ruta imagen, a10=nombre, a12=URL canonica.
#   Es la misma llamada que hace filter_v_V199.js; no necesita sesion ni cookies.
#   Si falla, el fallback deriva imagen (/files/products/{id}_1_thum.png) y URL
#   (/p3-p-{id}-{slug}-pt; el router solo mira el id, el slug es decorativo).
import html as _html
import json
import re
import sys
import time
import unicodedata
from urllib.parse import urlsplit

import httpx

BASE = "https://www.on4tech.pt"
AJAX = BASE + "/ajax/ajax_prod_info.php"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "pt-PT,pt;q=0.9",
}
_PRODUCTS_RE = re.compile(r"var\s+products\s*=\s*(\[.*?\])\s*;", re.S)
CHUNK = 150          # ids por llamada a ajax_prod_info.php
MAX_ENRICH = 600     # tope de productos a enriquecer (4 llamadas como mucho)


def _txt(v):
    return _html.unescape(str(v or "")).replace("\xa0", " ").strip()


def _price(v):
    """a4 llega como entero/decimal en EUR; la web lo pinta numberformat(p,2,',','.')."""
    s = str(v or "").strip().replace(",", ".")
    try:
        n = float(s)
    except ValueError:
        return ""
    if n <= 0:
        return ""
    return f"{n:,.2f}".replace(",", "\x00").replace(".", ",").replace("\x00", ".") + " €"


def _slug(name):
    s = unicodedata.normalize("NFKD", _txt(name)).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-zA-Z0-9]+", "-", s).strip("-").lower()
    return s or "p"


def _abs(u):
    u = str(u or "").strip()
    if not u:
        return ""
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("http"):
        return u
    return BASE + ("" if u.startswith("/") else "/") + u


def _inline_products(html_text):
    """Saca el `var products=[...]` inline: el catalogo completo de la categoria."""
    best = []
    for m in _PRODUCTS_RE.finditer(html_text):
        try:
            arr = json.loads(m.group(1))
        except Exception:
            continue
        if isinstance(arr, list) and len(arr) > len(best):
            best = arr
    return [p for p in best if isinstance(p, dict) and str(p.get("a1", "")).strip()]


def _base_rows(arr):
    rows = []
    for p in arr:
        pid = str(p.get("a1", "")).strip()
        nombre = _txt(p.get("a10"))
        precio = _price(p.get("a4")) or _price(p.get("a6"))
        if not pid or not nombre:
            continue
        rows.append({
            "nombre": nombre,
            "precio": precio,
            "imagen": f"{BASE}/files/products/{pid}_1_thum.png",
            "url": f"{BASE}/p3-p-{pid}-{_slug(nombre)}-pt",
            "_id": pid,
        })
    return rows


def _apply_info(rows, info):
    """Mezcla la respuesta de ajax_prod_info.php sobre las filas del array inline."""
    by_id = {}
    for o in info or []:
        if isinstance(o, dict) and str(o.get("a1", "")).strip():
            by_id[str(o["a1"]).strip()] = o
    for r in rows:
        o = by_id.get(r["_id"])
        if not o:
            continue
        n = _txt(o.get("a10"))
        if n:
            r["nombre"] = n
        pr = _price(o.get("a4")) or _price(o.get("a6"))
        if pr:
            r["precio"] = pr
        img = _abs(o.get("a9"))
        if img and "no_photo" not in img:
            r["imagen"] = img
        u = _abs(o.get("a12"))
        if u:
            r["url"] = u
        ref = _txt(o.get("a3"))
        if re.fullmatch(r"\d{8}|\d{12,14}", ref):
            r["ean"] = ref
    return rows


def _chunks(ids):
    ids = ids[:MAX_ENRICH]
    return [ids[i:i + CHUNK] for i in range(0, len(ids), CHUNK)]


def _finish(rows):
    out = []
    for r in rows:
        r.pop("_id", None)
        if r.get("nombre") and r.get("precio"):
            out.append(r)
    return out


# ---------------------------------------------------------------- worker (KSD)
async def extract_products(page):
    """page ya cargada en una categoria. Nunca cerramos page."""
    html_text = await page.content()
    rows = _base_rows(_inline_products(html_text))
    if not rows:
        return []
    try:
        info = await page.evaluate(
            """async (chunks) => {
                   const out = [];
                   for (const c of chunks) {
                       try {
                           const r = await fetch('/ajax/ajax_prod_info.php?filterdProducts='
                                                 + c.join(';'), {credentials: 'same-origin'});
                           const j = await r.json();
                           if (Array.isArray(j)) out.push(...j);
                       } catch (e) {}
                   }
                   return out;
               }""",
            _chunks([r["_id"] for r in rows]),
        )
        _apply_info(rows, info)
    except Exception:
        pass
    return _finish(rows)


# ----------------------------------------------------------- prueba/standalone
def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40) as cli:
        r = cli.get(url)
        r.raise_for_status()
        rows = _base_rows(_inline_products(r.text))
        if not rows:
            return []
        hdr = {"X-Requested-With": "XMLHttpRequest", "Referer": url,
               "Accept": "application/json, text/javascript, */*; q=0.01"}
        for i, c in enumerate(_chunks([x["_id"] for x in rows])):
            if i:
                time.sleep(1)          # ~1 peticion/segundo
            try:
                rr = cli.get(AJAX, params={"filterdProducts": ";".join(c)}, headers=hdr)
                if rr.status_code == 200:
                    _apply_info(rows, rr.json())
            except Exception:
                pass
    return _finish(rows)


def _family_urls(html_text):
    """Algunas /p2-c- son indices de familia: el array inline trae subcategorias
    (a34=="1", a12 = ruta de la subcategoria) en vez de productos."""
    out, seen = [], set()
    for p in _inline_products(html_text):
        if str(p.get("a34", "")) != "1":
            continue
        u = _abs(p.get("a12"))
        if u and "/p2-c-" in u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


async def discover_listing_urls(page, cat_url):
    """Sin paginacion que resolver (el array inline ya trae toda la categoria).
    Solo expande los indices de familia en sus subcategorias reales."""
    try:
        subs = _family_urls(await page.content())
    except Exception:
        subs = []
    if subs:
        return subs
    if cat_url and "/p2-c-" in urlsplit(cat_url).path:
        return [cat_url]
    return []


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/p2-c-1059-apple-iphone-pt"
    print(json.dumps(scrape(u), ensure_ascii=False))
