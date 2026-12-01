# requirements: httpx, beautifulsoup4, lxml
# tier: 3
# domain: digitfoto.pt
"""[digitfoto.pt] Hermana portuguesa de digitfoto.de / digit-photo.com (mismo
CMS, mismo API, mismo `smp.xml` que apunta a digit-photo.com). CMS propio en PHP (jQuery + `js/liste.js`), ni Magento ni
PrestaShop. Las fichas SI traen el precio en el HTML, pero los **listados no**:
la pagina de familia (`/Akkus-aFA0043/`) llega con el menu y el aviso de
cookies y **cero productos**; el grid lo rellena un XHR. Medido con Chrome real
bajo Xvfb: la pagina renderizada tiene 57 simbolos de euro y el unico XHR es

    POST https://www.digitfoto.pt/filtres.php
    categ=FA0044&type=&page=1&tri=triventes-down

que devuelve el HTML del listado ya montado (50 productos por pagina) mas dos
`<input hidden>` utiles: `#nbresultats` ("236 resultados") y `#nbpages` ("5").
Se llama directamente con httpx: no hace falta navegador.

## Como se saca el `categ`
Del propio slug de la URL: `/<nombre>-aFA0094/` -> `FA0094`. Las URLs
`-cCA####` son **hubs** de navegacion y el API responde "Keine Ergebnisse"
para ellas (probado con CA0008): los listados de verdad son las `-aFA####`.

## Trampas medidas
- El HTML usa la entidad `&euro;` en vez del caracter: contar "€" sobre el
  texto crudo da 0 y la web parece no tener precios. BeautifulSoup la
  desescapa, asi que se parsea siempre con el, nunca con regex sobre el crudo.
  (Fue justo lo que hizo que este dominio pareciera "sin precios".)
- El precio es BRUTO: el asterisco de "12,90 €*" remite a "* Alle Preise
  inklusive Mwst., zzgl. Versandkosten" (comprobado en la ficha
  CARUBA134922, que cobra los mismos 12,90 € del listado).
- La tarjeta `section.infosprod` lleva TRES enlaces mas al mismo producto
  (las `ul.threelines`) y uno de `.moystars` con `&tousavis` pegado: el bueno
  es `a.title`.
- `.mainphoto` viene con ruta relativa (`/images/produits/<REF>/thumb/1-s.jpg`).
- EAN: la referencia interna ("CARUBA134922", "DJAR10000142") no es un GTIN y
  la ficha no publica EAN -> no se emite `ean`. Nunca `asin`.
- Paginacion `page=N`: medido, pagina 2 no solapa nada con la 1.

Sin dato fresco → lista vacia. Nunca cache.

Contrato KSD: `extract_products(page)`, `discover_listing_urls(page, cat_url)`,
`scrape(url)` y `__main__`.
"""
import json
import re
import sys
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.digitfoto.pt"
API = BASE + "/filtres.php"
POR_PAGINA = 50
MAX_PAGINAS = 10

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36")

_PRECIO_RE = re.compile(r"\d{1,3}(?:[.\s ]\d{3})*,\d{2}\s*€|\d+,\d{2}\s*€")
# digitfoto.pt pinta el precio PARTIDO: <span class="prix">54€<sup>01</sup></span>
# (euros antes del simbolo, centimos en el <sup>), al estilo digit-photo.com,
# y no "54,01 €" como la hermana alemana. El regex clasico devolvia 0
# productos aqui, que es justo lo que hacia parecer esta web "sin precios".
_EUROS_RE = re.compile(r"(\d{1,3}(?:[.\s\u00a0\u202f]\d{3})*|\d+)\s*€")


def _precio_de_tarjeta(item):
    """'54€' + <sup>01</sup>  ->  '54,01 €'. "" si la tarjeta no trae precio."""
    pel = item.select_one(".infosprix .prix") or item.select_one(".infosprix")
    if pel is None:
        return ""
    sup = pel.select_one("sup")
    centimos = ""
    if sup is not None:
        centimos = "".join(c for c in sup.get_text(strip=True) if c.isdigit())
        sup.extract()
    txt = re.sub(r"\s+", " ", pel.get_text(" ", strip=True))
    m = _EUROS_RE.search(txt)
    if m:
        euros = re.sub(r"[.\s\u00a0\u202f]", "", m.group(1))
        return f"{euros},{(centimos or '00').zfill(2)[:2]} €"
    m = _PRECIO_RE.search(txt)   # por si algun dia pintan el formato clasico
    return re.sub(r"\s+", " ", m.group(0)).strip() if m else ""



def _headers(referer=None):
    return {"User-Agent": UA,
            "Accept": "*/*",
            "Accept-Language": "pt-PT,pt;q=0.9",
            "Accept-Encoding": "gzip, deflate, br",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": BASE,
            "Referer": referer or (BASE + "/")}


def _categ(url):
    """`/Akkus-aFA0043/` -> 'FA0043'.  `-cCA0008` tambien se acepta, aunque el
    API no devuelve nada para los hubs."""
    m = re.search(r"-[ac]([A-Z]{2}\d{3,5})(?:/|$|\?)", url or "")
    return m.group(1) if m else ""


def _parse(html, base_url=BASE):
    soup = BeautifulSoup(html or "", "lxml")
    out, vistos = [], set()
    for item in soup.select("section.infosprod"):
        a = item.select_one("a.title[href]") or item.select_one("a.fullsize[href]")
        if a is None:
            continue
        nombre = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
        precio = _precio_de_tarjeta(item)
        if not (nombre and precio):
            continue
        href = (a.get("href") or "").split("&tousavis")[0]
        url = urljoin(base_url, href)
        if url in vistos:
            continue
        vistos.add(url)
        img = item.select_one("img.mainphoto") or item.select_one("img")
        imagen = ""
        if img is not None:
            imagen = (img.get("data-src") or img.get("src") or "").strip()
            imagen = urljoin(BASE, imagen) if imagen else ""
        # sin `ean`: la referencia interna no es GTIN.  sin `asin`: nunca.
        out.append({"nombre": nombre, "precio": precio,
                    "imagen": imagen, "url": url})
    return out


def _paginas(html):
    m = re.search(r"id='nbpages'\s+value='(\d+)'", html or "")
    if not m:
        m = re.search(r'id="nbpages"\s+value="(\d+)"', html or "")
    return min(int(m.group(1)) if m else 1, MAX_PAGINAS)


def _pedir(client, categ, pagina, referer):
    r = client.post(API, headers=_headers(referer),
                    data={"categ": categ, "type": "", "page": str(pagina),
                          "tri": "triventes-down"})
    return r.text if r.status_code == 200 else ""


def scrape(url):
    categ = _categ(url)
    if not categ:
        return []
    out, vistos = [], set()
    with httpx.Client(follow_redirects=True, timeout=40) as c:
        html = _pedir(c, categ, 1, url)
        if not html:
            return []
        for p in _parse(html, url):
            vistos.add(p["url"])
            out.append(p)
        for n in range(2, _paginas(html) + 1):
            h = _pedir(c, categ, n, url)
            nuevos = 0
            for p in _parse(h, url):
                if p["url"] not in vistos:
                    vistos.add(p["url"])
                    out.append(p)
                    nuevos += 1
            if not nuevos:
                break
    return out


# ── contrato KSD ───────────────────────────────────────────────────────────
async def extract_products(page):
    """Primero el DOM ya renderizado (el worker trae navegador y el XHR ya ha
    corrido); si viniera vacio, se llama al API con el `categ` de la URL."""
    try:
        html = await page.content()
        url = page.url
    except Exception:
        return []
    prods = _parse(html, url)
    if prods:
        return prods
    categ = _categ(url)
    if not categ:
        return []
    async with httpx.AsyncClient(follow_redirects=True, timeout=40) as c:
        r = await c.post(API, headers=_headers(url),
                         data={"categ": categ, "type": "", "page": "1",
                               "tri": "triventes-down"})
        if r.status_code != 200:
            return []
        return _parse(r.text, url)


async def discover_listing_urls(page, cat_url):
    # El API pagina por POST, no por URL: el worker solo necesita la hoja.
    return [cat_url]


if __name__ == "__main__":
    target = (sys.argv[1] if len(sys.argv) > 1
              else "https://www.digitfoto.pt/Cartoes_memoria-aFA0044/")
    print(json.dumps(scrape(target), ensure_ascii=False))
