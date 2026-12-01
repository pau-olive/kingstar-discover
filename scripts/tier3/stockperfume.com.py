# requirements: httpx
# tier: 3
# domain: stockperfume.com
"""stockperfume.com — mayorista de perfumeria y cosmetica (Next.js + API propia).

## Por que la senal del barrido era casi nula (2 importes)
La web es un Next.js cuyo **render de servidor falla**: `GET /` con httpx
devuelve 200 con `<html id="__next_error__">` de 3 KB y ni un producto
(medido tambien en `/shop`, mismo resultado). El listado existe pero lo pinta
el navegador llamando a su propia API. Con Chrome real bajo Xvfb la pagina si
se ve: 45.142 articulos, con columna **EAN** y cabecera literal
**"Price (incl. VAT)"**.

## SI publica precios sin login, y CON IVA
El aviso de la tienda lo dice al reves de lo habitual:
*"Sign in or register with your VAT number to view prices **excluding** VAT"*.
O sea: el visitante anonimo ve el precio **con IVA** y es el cliente B2B
identificado quien ve el neto. Por eso esta tienda NO cae en el saco de
"netos sin remedio" (kalatex, britdeals, dkwholesale) ni en el de "precio tras
login" (cosibella-wholesale.com, que escribe "Sign in to see prices").
Verificado contra la ficha: `makeup-revolution-5d-lash-whip-mascara-black-12ml`
muestra 12,31 € y la API devuelve `Price: 12.31`.
Es mayorista (MOV 500 €) pero el precio unitario publicado es el que se cobra.

## El camino bueno: su propia API, sin navegador
`GET https://stockperfume.com/api/products?` responde JSON publico sin
cabecera de autenticacion:

    {"code":200,"result":{"data":[{"Name":..,"Price":25.22,"Currency":"EUR",
                                   "EAN":"8429420139336","Slug":..,"Images":[..],
                                   "Stock":"64"}],
                          "paging":{"total":45142,"pages":500,"current":1},
                          "aggregations":{"categories":[{"key":"Mascara",..}]}}}

Parametros medidos uno a uno:
- `p` = **pagina** (es el unico que mueve `paging.current`: `page`, `pg`,
  `pagina`, `offset`, `from`, `start`, `n`, `current`, `pageNumber` y
  `page_number` los ignora y devuelve los mismos 20 ids);
- `c` = tamano de lote, acepta 200;
- `Categories.Name=<nombre>` y `Brand-12=<marca>` son los filtros que usa la
  propia web en `/shop?...`.
Asi que `scrape` traduce la querystring de la URL de listado a la API. Sin
navegador y sin proxy.

## EAN
La API trae `EAN` y `Codes[].Value` por articulo, y la ficha lo repite como
"Barcode". Medido sobre 200 articulos: **200 pasan el digito de control GS1**
y los prefijos son de emisor real (847/843/841/842 Espana, 800-802 Italia,
400 Alemania, 410 Corea, 731 Suecia, 900 Austria). Aun asi se filtra: fuera
los de circulacion restringida (02/04/20-29), los de cupon (98/99) y los
rellenados con ceros a la izquierda (`0000030189195` y similares, que pasan el
checksum siendo un numero interno de 8 cifras con relleno — el fallo de
radiopopular.pt y e-stayon.com). `ID`/`Group` (9918) es el id interno y no se
emite. `asin` nunca.

Moneda: EUR, tal cual la declara la API (`Currency`). No se convierte: eso lo
hace `app/moneda_utils.py` al guardar.

Sin dato fresco -> lista vacia, nunca cache ni fichero.
"""
import asyncio
import json
import re
import sys
from urllib.parse import urlsplit, parse_qsl, urlencode

import httpx

API = "https://stockperfume.com/api/products"
WEB = "https://www.stockperfume.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-GB,en;q=0.9,es;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "Referer": WEB + "/shop",
    "Origin": WEB,
    "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-site",
    "Cache-Control": "no-cache", "Pragma": "no-cache",
}

LOTE = 200          # `c`: medido, acepta 200
MAX_PAGINAS = 3     # hasta 600 articulos por listado
_PREFIJOS_MALOS = ("02", "04", "20", "21", "22", "23", "24", "25", "26",
                   "27", "28", "29", "98", "99")
_SIMBOLO = {"EUR": "€", "GBP": "£", "USD": "$", "PLN": "zł"}
# parametros de /shop que la API entiende tal cual
_FILTROS = re.compile(r"^(?:Categories\.Name|Brand-\d+|Gender-\d+|"
                      r"Attributes\.|Stock\.|search|q)", re.I)


def _ean_valido(valor):
    """GTIN con digito de control GS1 y prefijo de emisor real."""
    c = re.sub(r"\D", "", str(valor or ""))
    if len(c) not in (12, 13, 14) or set(c) == {"0"}:
        return ""
    cuerpo = [int(x) for x in c[:-1]][::-1]
    suma = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(cuerpo))
    if (10 - suma % 10) % 10 != int(c[-1]):
        return ""
    if len(c) == 12:
        c = "0" + c
    if c[:2] in _PREFIJOS_MALOS:
        return ""
    if c.startswith("0000"):
        return ""          # numero interno rellenado con ceros, no un GTIN
    return c


def _fmt(valor, moneda):
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    sim = _SIMBOLO.get((moneda or "EUR").upper(), "€")
    if sim in ("£", "$"):
        return "%s%.2f" % (sim, v)
    ent = "{:,.2f}".format(v).replace(",", "\x00").replace(".", ",").replace("\x00", ".")
    return "%s %s" % (ent, sim)


_MOJIBAKE = re.compile(r"[ÃÂ][\x80-\xbf]")


def _texto(valor):
    """Arregla el doble-codificado de la API.

    20 de 200 nombres vuelven en UTF-8 leido como latin-1
    ("L'OrÃ©al Paris", "mÃ¡scara de pestaÃ±as"). Se reconstruye solo cuando el
    viaje de vuelta es limpio; si no, se deja el original tal cual.
    """
    t = re.sub(r"\s+", " ", str(valor or "")).strip()
    if t and _MOJIBAKE.search(t):
        try:
            arreglado = t.encode("latin-1").decode("utf-8")
            if arreglado and not _MOJIBAKE.search(arreglado):
                return arreglado
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return t


def _imagen(prod):
    for im in (prod.get("Images") or []):
        u = (im.get("URL") or "").strip()
        if u.startswith("http"):
            return u
    return ""


def _producto(prod):
    nombre = _texto(prod.get("Name"))
    moneda = (prod.get("Currency") or "EUR").upper()
    precio = _fmt(prod.get("Price"), moneda)
    if not (nombre and precio):
        return None
    slug = (prod.get("Slug") or "").strip().lstrip("/")
    out = {"nombre": nombre, "precio": precio, "imagen": _imagen(prod),
           "url": "%s/shop/%s" % (WEB, slug) if slug else WEB + "/shop",
           "moneda": moneda}
    ean = _ean_valido(prod.get("EAN"))
    if not ean:
        for cod in (prod.get("Codes") or []):
            if isinstance(cod, dict) and str(cod.get("Type", "")).upper() == "EAN":
                ean = _ean_valido(cod.get("Value"))
                if ean:
                    break
    if ean:
        out["ean"] = ean          # nunca `asin`
    return out


def _params_de_url(url):
    """Traduce la querystring de /shop?... a los parametros de la API."""
    try:
        q = parse_qsl(urlsplit(url or "").query, keep_blank_values=False)
    except Exception:
        q = []
    return [(k, v) for k, v in q if _FILTROS.match(k)]


def _pedir(cli, filtros, pagina):
    qs = urlencode(filtros + [("c", str(LOTE)), ("p", str(pagina))])
    try:
        r = cli.get("%s?&%s" % (API, qs))
    except Exception:
        return [], 0
    if r.status_code != 200:
        return [], 0
    try:
        res = (r.json() or {}).get("result") or {}
    except Exception:
        return [], 0
    datos = res.get("data") or []
    paginas = int(((res.get("paging") or {}).get("pages")) or 0)
    return datos, paginas


def _productos(url):
    filtros = _params_de_url(url)
    salida, vistos = [], set()
    with httpx.Client(timeout=45, headers=HEADERS, follow_redirects=True) as cli:
        datos, paginas = _pedir(cli, filtros, 1)
        if not datos:
            return []
        for n in range(1, min(paginas or 1, MAX_PAGINAS) + 1):
            if n > 1:
                datos, _ = _pedir(cli, filtros, n)
                if not datos:
                    break
            nuevos = 0
            for d in datos:
                p = _producto(d)
                if p and p["url"] not in vistos:
                    vistos.add(p["url"])
                    salida.append(p)
                    nuevos += 1
            if not nuevos:
                break
    return salida


def _categorias():
    """Hojas de listado a partir de las agregaciones de la propia API."""
    urls = [WEB + "/shop"]
    try:
        with httpx.Client(timeout=45, headers=HEADERS, follow_redirects=True) as cli:
            r = cli.get("%s?&c=1" % API)
            agg = ((r.json() or {}).get("result") or {}).get("aggregations") or {}
    except Exception:
        return urls
    for cat in (agg.get("categories") or []):
        nombre = str((cat or {}).get("key") or "").strip()
        if nombre:
            urls.append("%s/shop?%s" % (WEB, urlencode({"Categories.Name": nombre})))
    return urls[:60]


# ── contrato KSD ────────────────────────────────────────────────────────────
async def extract_products(page):
    """El DOM lo pinta el navegador con utility classes volatiles, asi que se
    lee la MISMA API que usa la web, con los filtros de la URL cargada.
    Sin dato fresco -> []."""
    try:
        url = page.url or ""
    except Exception:
        url = ""
    if not url.startswith("http"):
        return []
    return await asyncio.to_thread(_productos, url)


async def discover_listing_urls(page, cat_url):
    urls = await asyncio.to_thread(_categorias)
    if cat_url and cat_url not in urls:
        urls.insert(0, cat_url)
    return urls[:60]


def scrape(url):
    return _productos(url)


if __name__ == "__main__":
    todos = []
    for u in (sys.argv[1:] or [WEB + "/shop"]):
        todos.extend(scrape(u))
    print(json.dumps(todos, ensure_ascii=False))
