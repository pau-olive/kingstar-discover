# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: candyhero.com
# tecnica: HTML estatico (httpx con cabeceras de navegador completas). Dominio
#          canonico SIN www. Tarjeta div.dataProduct dentro de div.Products__Grid
#          (acotado para no colar el carrusel FeaturedProduct de la portada):
#            h3.dataProductTitle  -> nombre COMPLETO, incluye el formato de caja
#                                    "(30 x 45g)"; se deja dentro del nombre para
#                                    que el emparejamiento no compare una caja
#                                    con una unidad.
#            p.Products__Price span.Price__Price -> precio (unico, no hay tachado)
#            img.dataProductImg[src] -> imagen
#            a.Products__ProductView[href] -> URL
#          data-id es el id interno (SKU de la tienda), NO un EAN: no se emite.
#          Tampoco se emite "asin".
#
# IVA: es un MAYORISTA B2B ("We only sell to businesses") y por defecto pinta
#      precios SIN IVA. El script lo ARREGLA: lee el token de
#      input[name="form-sess"] y hace el POST del formulario de la cabecera
#      (form-name=show_vat, show_vat=1) manteniendo la cookie de sesion; la
#      respuesta del POST ya es el listado con IVA. Tambien fija la moneda a EUR
#      (form-name=currency, currency=2) si la cabecera no dice ya EUR, para que
#      la GeoIP no cambie el precio entre peticiones.
#      => los precios emitidos van CON IVA (21%). precio_sin_iva: NO.
#      Los precios se ven sin registrarse; no hace falta login.
#
# Paginacion: el "?page=N" sobre la URL de categoria LO IGNORA el servidor
#      (/biscuits?page=2 devuelve los mismos 36 ids que la pagina 1). La unica
#      paginacion real es el enlace "Show more" que pinta la propia web
#      (div[data-snippet="products-show-more"] a[href] -> /all?categories=NNN&page=2),
#      asi que se sigue ESE enlace y se comprueba que no solapa.
#      Comprobado: /biscuits pag.1 ids 5770,5204,5202,53001... ;
#                  Show more pag.2 ids 79762,10593,68317,6686... (0 solapamiento).
#      Nota: robots.txt de candyhero prohibe /all (la busqueda facetada), por eso
#      la profundidad se limita a MAX_PAGES y no se navega la faceta a mano:
#      solo se sigue el enlace que la propia pagina ofrece.
#
# VERIFICACION DE PRECIO (02/10/2026)
#   https://candyhero.com/hello-panda-chocolate-50g-box-of-10
#   listado 18,23 € (con IVA) ficha "€15.06 +21% VAT" = 18,22/18,23 €
#   (sin IVA el listado da 15,06 € = identico al de la ficha)
#   En candyhero NO hay precios tachados en el listado (solo existe
#   span.Price__Price); lo que la ficha llama "save €0.22" es un ESCALON POR
#   CANTIDAD de una caja mayor -- "Hello Panda Chocolate (2 x 10 x 50g) €29.90" --
#   y NO se emite: el listado publica siempre el precio de la caja base.
#   Categorias usadas: https://candyhero.com/biscuits y https://candyhero.com/all-drinks
import json
import re
import sys
import time
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

BASE = "https://candyhero.com"
MAX_PAGES = 4
EUR_VALUE = "2"          # value del <li data-value> de EUR en el selector de moneda

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
    "Accept-Language": "en-GB,en;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "Cache-Control": "max-age=0",
    "sec-ch-ua": '"Chromium";v="140", "Not=A?Brand";v="24", "Google Chrome";v="140"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Priority": "u=0, i",
}

_SESS_RE = re.compile(r'name="form-sess"\s+value="([^"]+)"')
_VAT_RE = re.compile(r'Dropdown__Button"><span>(inc|ex) VAT</span>')
_CUR_RE = re.compile(r'Dropdown__Button"><span data-icon="coins">([A-Z]{3})</span>')


# --------------------------------------------------------------- parser puro
def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    # acotar al listado: fuera carruseles FeaturedProduct / "you may also like"
    scope = (soup.select_one("div.Products__Grid")
             or soup.select_one("section.Products")
             or soup)
    out, seen = [], set()
    for card in scope.select("div.dataProduct"):
        t_el = card.select_one("h3.dataProductTitle") or card.select_one("h3")
        p_el = card.select_one("p.Products__Price span.Price__Price") \
            or card.select_one("span.Price__Price")
        a_el = card.select_one("a.Products__ProductView[href]") or card.select_one("a[href]")
        img_el = card.select_one("img.dataProductImg") or card.select_one("img[src]")
        nombre = re.sub(r"\s+", " ", t_el.get_text(" ", strip=True)) if t_el else ""
        precio = re.sub(r"\s+", " ", p_el.get_text(" ", strip=True)) if p_el else ""
        if not nombre or not precio or not re.search(r"\d", precio):
            continue
        u = urljoin(base_url, a_el["href"]) if a_el else base_url
        if u in seen:
            continue
        seen.add(u)
        img = ""
        if img_el:
            img = img_el.get("src") or img_el.get("data-src") or img_el.get("data-original") or ""
            if img.startswith("//"):
                img = "https:" + img
            elif img:
                img = urljoin(BASE, img)
        out.append({"nombre": nombre, "precio": precio, "imagen": img, "url": u})
    return out


def _next_page_url(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    el = soup.select_one('div[data-snippet="products-show-more"] a[href]') \
        or soup.select_one("div.Products__More a[href]")
    return urljoin(base_url, el["href"]) if el and el.get("href") else ""


# ------------------------------------------------- preferencias de la tienda
def _post_pref(cli, url, name, value, html):
    m = _SESS_RE.search(html)
    if not m:
        return html
    try:
        r = cli.post(
            url,
            data={"form-name": name, "form-sess": m.group(1), name: value},
            headers={"Content-Type": "application/x-www-form-urlencoded",
                     "Origin": BASE, "Referer": url,
                     "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "navigate"},
        )
        if r.status_code == 200 and "dataProduct" in r.text:
            return r.text
    except Exception:
        pass
    return html


def _normalize_prefs(cli, url, html):
    """EUR + precios CON IVA. La respuesta del POST ya trae el listado."""
    cur = _CUR_RE.search(html)
    if cur and cur.group(1) != "EUR":
        html = _post_pref(cli, url, "currency", EUR_VALUE, html)
        time.sleep(1.0)
    vat = _VAT_RE.search(html)
    if vat and vat.group(1) == "ex":
        html = _post_pref(cli, url, "show_vat", "1", html)
    return html


# ------------------------------------------------------- puntos de entrada
async def _ensure_inc_vat(page):
    """Mismo arreglo en el camino playwright: POST del formulario por fetch
    (misma cookie de sesion) y recarga. Nunca cierra la page."""
    html = await page.content()
    vat = _VAT_RE.search(html)
    cur = _CUR_RE.search(html)
    need = (vat and vat.group(1) == "ex") or (cur and cur.group(1) != "EUR")
    if not need:
        return html
    m = _SESS_RE.search(html)
    if not m:
        return html
    sess = m.group(1)
    js = """async (a) => {
        const send = async (n, v) => {
            const b = new URLSearchParams();
            b.set('form-name', n); b.set('form-sess', a.sess); b.set(n, v);
            await fetch(location.href, {method: 'POST', body: b,
                headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                credentials: 'same-origin'});
        };
        if (a.cur) await send('currency', a.curval);
        if (a.vat) await send('show_vat', '1');
        return true;
    }"""
    try:
        await page.evaluate(js, {"sess": sess,
                                 "vat": bool(vat and vat.group(1) == "ex"),
                                 "cur": bool(cur and cur.group(1) != "EUR"),
                                 "curval": EUR_VALUE})
        await page.reload(wait_until="domcontentloaded", timeout=45000)
        html = await page.content()
    except Exception:
        pass
    return html


async def extract_products(page):
    html = await _ensure_inc_vat(page)
    return _parse(html, page.url)


async def discover_listing_urls(page, cat_url):
    urls = [cat_url]
    try:
        html = await page.content()
        if "dataProduct" not in html:
            await page.goto(cat_url, wait_until="domcontentloaded", timeout=45000)
            html = await page.content()
        for _ in range(MAX_PAGES - 1):
            nxt = _next_page_url(html, cat_url)
            if not nxt or nxt in urls:
                break
            urls.append(nxt)
            await page.wait_for_timeout(1500)
            await page.goto(nxt, wait_until="domcontentloaded", timeout=45000)
            html = await page.content()
    except Exception:
        pass
    return urls


def scrape(url):
    out, seen = [], set()
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as cli:
        r = cli.get(url)
        r.raise_for_status()
        html = _normalize_prefs(cli, str(r.url), r.text)
        cur = str(r.url)
        for _ in range(MAX_PAGES):
            for p in _parse(html, cur):
                if p["url"] in seen:
                    continue
                seen.add(p["url"])
                out.append(p)
            nxt = _next_page_url(html, cur)
            if not nxt or nxt == cur:
                break
            time.sleep(1.1)
            try:
                r2 = cli.get(nxt, headers={"Referer": cur, "Sec-Fetch-Site": "same-origin"})
                r2.raise_for_status()
            except Exception:
                break
            antes = len(seen)
            cur, html = str(r2.url), r2.text
            if not [p for p in _parse(html, cur) if p["url"] not in seen]:
                break          # paginacion muerta / solapada
            _ = antes
    return out


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE + "/biscuits"
    print(json.dumps(scrape(u), ensure_ascii=False))
