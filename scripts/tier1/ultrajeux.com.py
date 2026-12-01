# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: ultrajeux.com
# tecnica: HTML estatico (CMS propio en PHP, ni Shopify ni PrestaShop).
"""[ultrajeux.com] Tienda francesa de juegos de mesa / cartas coleccionables
con un CMS propio en PHP. El listado llega entero en el HTML, sin XHR.

Estructura medida el 2026-10-04
-------------------------------
- Listado: `div#container_droite` con tarjetas `div.block_produit` (20 por
  pagina). **Se acota al contenedor**: la cabecera del tema monta un carrusel
  `.hdr-evc-card` con 39 tarjetas (novedades/preventas de otras secciones) que
  si no se acota entran como productos de la categoria.
- Nombre completo: el `alt` de `img.produit_scan`
  ("Booster Francais Yu-Gi-Oh! Au-Dela Du Courage"); el `<b>` del enlace solo
  trae la mitad ("Au-Dela Du Courage") y el `title` del enlace otra mitad
  distinta. La ficha confirma el nombre entero en su `h1`.
- Precio de venta: `span.prix` DENTRO de la tarjeta. En rebaja la tarjeta pinta
    <p class="prix"><span class="titre_pourcent">Promo -50%</span>
      <span class="prix_normal"><strike>16,90 €</strike></span>
      <span class="prix">8,45 €</span></p>
  → el tachado vive en `.prix_normal` (verificado en la ficha del producto
  21246: 8,45 € de venta, 16,90 € tachado) y nunca se publica como precio;
  se emite aparte como `precio_anterior`.
- **Codificacion `iso-8859-1`** (lo dice la cabecera Content-Type, no hay
  `<meta charset>`): si se decodifica como UTF-8 los nombres salen con
  caracteres de reemplazo. Se fuerza el juego de la cabecera.
- EAN: el slug de la ficha termina en el GTIN
  (`produit-33053-au-dela-du-courage-4012927172902.html`) y la propia ficha lo
  publica etiquetado como "EAN : 4012927172902" (comprobado). Solo se emite si
  pasa el digito de control GTIN-8/12/13/14, no es todo ceros y no lleva
  prefijo de circulacion restringida. **Nunca `asin`**: el `produit-<id>` del
  slug es el id interno de la tienda.
- Precios TTC (IVA frances incluido), moneda EUR.
- Paginacion: `cat.php?cat=1&jeu=2&type=15&page=N`. Las URLs bonitas
  `cat-1-2-15-booster-francais.html` solo sirven para la pagina 1, asi que
  `discover_listing_urls` devuelve los enlaces de paginacion que la propia
  pagina publica (y comprueba que la 2 no solapa con la 1).

Contrato KSD: `extract_products(page)`, `discover_listing_urls(page, cat_url)`,
`scrape(url)` y bloque `__main__`.
"""
import json
import re
import sys
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.ultrajeux.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.7",
}
MAX_PAGINAS = 6

_PRECIO_RE = re.compile(r"\d{1,3}(?:[.\s  ]\d{3})*,\d{2}|\d+,\d{2}")

# ── EAN / GTIN (mismo criterio que backend/app/ean_utils.py) ───────────────
_PREFIJOS_RESTRINGIDOS = ("02", "04", "20", "21", "22", "23", "24",
                          "25", "26", "27", "28", "29")
_LONGITUDES_VALIDAS = (8, 12, 13, 14)


def _solo_digitos(valor):
    return "".join(c for c in str(valor or "") if c.isdigit())


def _checksum_gtin(codigo):
    c = _solo_digitos(codigo)
    if len(c) not in _LONGITUDES_VALIDAS:
        return False
    digitos = [int(x) for x in c]
    control = digitos[-1]
    cuerpo = digitos[:-1][::-1]
    suma = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(cuerpo))
    return (10 - suma % 10) % 10 == control


def _normalizar_ean(valor):
    c = _solo_digitos(valor)
    if not c or len(c) not in _LONGITUDES_VALIDAS:
        return ""
    if set(c) == {"0"}:
        return ""
    if not _checksum_gtin(c):
        return ""
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _PREFIJOS_RESTRINGIDOS:
        return ""
    return c


_EAN_EN_SLUG_RE = re.compile(r"(?<!\d)(\d{12,14})(?!\d)")


def _ean_de_url(url):
    """El GTIN va al final del slug de la ficha; el `produit-<id>` inicial es
    el id interno y queda fuera porque se exige >=12 digitos seguidos."""
    slug = (url or "").rsplit("/", 1)[-1]
    slug = re.sub(r"^produit-\d+-", "", slug)
    for run in _EAN_EN_SLUG_RE.findall(slug):
        ean = _normalizar_ean(run)
        if ean:
            return ean
    return ""


# ── parseo ────────────────────────────────────────────────────────────────

def _texto(el):
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""


def _precio_de(el):
    m = _PRECIO_RE.search(_texto(el).replace(" ", " "))
    return (m.group(0).strip() + " €") if m else ""


def _scope(soup):
    """Contenedor del listado. Sin esto entran las 39 tarjetas del carrusel
    de cabecera (`.hdr-evc-card`), que no son de la categoria."""
    for sel in ("#container_droite", "div.produit", "#container"):
        el = soup.select_one(sel)
        if el is not None and el.select("div.block_produit"):
            return el
    return soup


def _parse(html, base_url=BASE):
    soup = BeautifulSoup(html or "", "lxml")
    raiz = _scope(soup)
    out, vistos = [], set()
    for card in raiz.select("div.block_produit"):
        a = card.select_one("p.titre a[href]") or card.select_one("p.image a[href]")
        if a is None:
            continue
        url = urljoin(base_url, (a.get("href") or "").split("#")[0])
        if not re.search(r"/produit-\d+", url) or url in vistos:
            continue

        # precio de venta: span.prix de la tarjeta, nunca el .prix_normal
        p_el = None
        for cand in card.select("span.prix"):
            clases = cand.get("class") or []
            if "prix_normal" in clases:
                continue
            if cand.find_parent(class_="prix_normal") is not None:
                continue
            p_el = cand
            break
        precio = _precio_de(p_el)
        if not precio:
            continue

        img = card.select_one("img.produit_scan") or card.select_one("p.image img")
        nombre = ""
        if img is not None:
            nombre = re.sub(r"\s+", " ", (img.get("alt") or "")).strip()
        if not nombre:
            nombre = re.sub(r"\s+", " ", (a.get("title") or "")).strip()
        if not nombre:
            nombre = _texto(a)
        if not nombre:
            continue

        imagen = ""
        if img is not None:
            imagen = (img.get("data-src") or img.get("src") or "").strip()
            if imagen:
                imagen = urljoin(BASE, imagen)

        prod = {"nombre": nombre, "precio": precio, "imagen": imagen, "url": url}
        anterior = _precio_de(card.select_one("span.prix_normal"))
        if anterior and anterior != precio:
            prod["precio_anterior"] = anterior
        ean = _ean_de_url(url)
        if ean:
            prod["ean"] = ean
        vistos.add(url)
        out.append(prod)
    return out


def _paginas(html, base_url=BASE):
    """URLs de paginacion que publica la propia pagina, en orden."""
    soup = BeautifulSoup(html or "", "lxml")
    vistas, orden = set(), []
    for a in _scope(soup).select("a[href]"):
        href = a.get("href") or ""
        if "page=" not in href:
            continue
        u = urljoin(base_url, href.replace("&amp;", "&"))
        if u not in vistas:
            vistas.add(u)
            orden.append(u)
    return orden


# ── HTTP ──────────────────────────────────────────────────────────────────

def _texto_de(resp):
    """Fuerza el juego de caracteres de la cabecera (iso-8859-1 aqui)."""
    ct = resp.headers.get("content-type", "")
    m = re.search(r"charset=([\w-]+)", ct, re.I)
    enc = (m.group(1) if m else "iso-8859-1")
    try:
        return resp.content.decode(enc, errors="replace")
    except LookupError:
        return resp.content.decode("iso-8859-1", errors="replace")


def scrape(url):
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30) as c:
        r = c.get(url)
        if r.status_code != 200:
            return []
        html = _texto_de(r)
        out = _parse(html, url)
        vistos = {p["url"] for p in out}
        for pag in _paginas(html, url)[:MAX_PAGINAS - 1]:
            r2 = c.get(pag)
            if r2.status_code != 200:
                continue
            nuevos = 0
            for p in _parse(_texto_de(r2), pag):
                if p["url"] not in vistos:
                    vistos.add(p["url"])
                    out.append(p)
                    nuevos += 1
            if not nuevos:           # paginacion que el servidor ignora
                break
    return out


# ── contrato KSD ───────────────────────────────────────────────────────────
async def extract_products(page):
    try:
        html = await page.content()
        url = page.url
    except Exception:
        return []
    return _parse(html, url)


async def discover_listing_urls(page, cat_url):
    try:
        html = await page.content()
    except Exception:
        return [cat_url]
    urls = [cat_url] + [u for u in _paginas(html, cat_url) if u != cat_url]
    return urls[:MAX_PAGINAS]


if __name__ == "__main__":
    target = (sys.argv[1] if len(sys.argv) > 1
              else BASE + "/cat-1-2-15-booster-francais.html")
    print(json.dumps(scrape(target), ensure_ascii=False))
