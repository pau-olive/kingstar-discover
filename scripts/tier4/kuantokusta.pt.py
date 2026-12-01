# requirements: playwright
# tier: 4
# domain: kuantokusta.pt
"""
Script de scraping para kuantokusta.pt (comparador + marketplace portugues).

QUE DEVUELVE ESTE SCRIPT (y por que es distinto al resto)
=========================================================
KuantoKusta no vende casi nada por si mismo: agrega ofertas de terceros. El
precio de la TARJETA DE LISTADO es un suelo agregado ("desde 114,00 EUR -
35 lojas") sin vendedor identificado y NO sirve para nada.

Por eso este script NO emite el listado. Emite **una fila por (producto,
tienda)** leida de la ficha `/p/<id>/<slug>`, con el nombre de la tienda, su
precio, sus portes y el EAN real del producto. La fase DISCOVER
(`discover_listing_urls`) convierte una categoria `/c/<id>/<slug>` en la lista
de fichas `/p/...` que hay que visitar; la fase de scrape
(`extract_products`) saca las ofertas de cada ficha.

COMISION: POR QUE SE DESCUENTA Y SOLO A VECES
=============================================
Hay dos tipos de oferta en una ficha, y se distinguen en el JSON que la propia
pagina trae embebido (`__NEXT_DATA__`), en `offer.businessRules`:

  * `cpc.active == True`  -> oferta de CLIC SALIENTE. El boton lleva a la web
    de la tienda (`/follow/products/<pid>/offers/<sellerId>`). El precio que se
    muestra es el precio de la tienda en su propia web, tal cual: KuantoKusta
    cobra a la tienda por el clic (CPC), no un porcentaje de la venta, y no
    toca el precio. AQUI NO SE DESCUENTA NADA.

  * `mkt.active == True` y `cpc.active == False` -> oferta de MARKETPLACE
    ("Comprar no KuantoKusta"). La venta se cierra dentro de KuantoKusta, que
    se queda una comision sobre el valor de la venta. El precio mostrado lleva
    esa comision DENTRO, asi que es mas alto que el de la tienda.
    AQUI SI SE DESCUENTA la comision para estimar el precio real de la tienda.

  * las dos activas -> la tienda vende por los dos canales (y seria candidata a
    la tarifa reducida DUO). No se puede saber desde el HTML a cual corresponde
    el `price` mostrado. CASO AMBIGUO: no se descuenta. Se puede cambiar con
    `APLICAR_DUO_A_MIXTO`, pero es una decision de negocio, no un dato.

Aritmetica, literal del PDF oficial de comisiones (ver la tabla mas abajo):

        base     = precio del producto + portes de envio
        comision = max(0,70 EUR, tasa * base)        (IVA aparte, no aplicado)
        precio   = precio_mostrado - comision

La comision se le DESCUENTA al vendedor del importe de la venta — CGU KMV
11.4: "Os valores a pagar pelo KuantoKusta aos Vendedores corresponderao ao
montante total do preco da encomenda, deduzindo as comissoes" — asi que lo que
queda es lo que la tienda ingresa de verdad. Esa es la estimacion del precio
que tendria en su propia web, que es lo que KSD necesita. (La tienda fija el
precio, CGU 5.1; KuantoKusta no anade nada al comprador. Que el precio de KK
salga mas alto que el de la tienda es consecuencia de que la tienda repercute
la comision para no perder margen — por eso esto es una ESTIMACION, no una
identidad contable.)

El dict de salida lleva SIEMPRE `precio_mostrado`, `comision_aplicada` (la tasa
usada, 0 si no se aplico ninguna), `comision_eur`, `comision_base` y
`comision_fuente`, para que el dato original nunca se pierda y cualquier fila
sea auditable. Si no hay comision conocida, `comision_aplicada` es 0 y
`precio == precio_mostrado`.

ESTADO DE ACCESO (medido el 2026-10-01 desde este servidor, sin proxy)
======================================================================
    httpx HTTP/1.1 con cabeceras completas pt-PT .......... 403 AkamaiGHost
    httpx /robots.txt .................................... 403 AkamaiGHost
    Chrome real (channel=chrome) CON pantalla bajo Xvfb ... 403 'Access Denied'
    (vias de la auditoria previa: curl h2/h1.1/h3, chromium headless,
     chrome --headless=new, Chrome real en linea residencial de PT? no,
     espanola, WebFetch -> todas 403)

El 403 es un DENY PLANO de configuracion Akamai (`Reference #18.<hex>`,
errors.edgesuite.net), llega antes de cualquier JS, y cae tambien
`static.kuantokusta.pt` (su CDN de imagenes) y `api.kuantokusta.pt`. No es
bot management: es una lista de red / valla geografica a IPs portuguesas mas
buscadores verificados por DNS inverso. El navegador NO es el discriminante.

=> Este script esta COMPLETO y validado contra HTML real (snapshots de
   archive.org de fichas de 5 categorias distintas, 2026-02/2026-05), pero
   NO puede devolver datos desde este servidor. Para ponerlo en produccion
   hace falta salida por IP de Portugal. No hay fallback a archive.org: un
   precio de hace meses presentado como actual contamina el margen sin dejar
   rastro. Si no hay dato fresco, lista VACIA.

NO se emite `asin`. `ean` sale del campo `ean` del producto en la ficha, que es
del PRODUCTO de la ficha (una ficha = un producto), no del primer JSON-LD de la
pagina: el anti-patron de la version anterior (un mismo EAN clonado a todos los
productos de una categoria) no se puede reproducir aqui.
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import urljoin, urlparse, urlunparse, parse_qsl, urlencode

BASE_URL = "https://www.kuantokusta.pt"

# ===========================================================================
# TABLA DE COMISIONES — DATO OFICIAL DE KUANTOKUSTA, VERIFICADO
# ===========================================================================
# FUENTE PRIMARIA (leida pagina a pagina, no citada de oidas):
#   "tabela-comissoes-kuantokusta.pdf" (titulo interno `tabela-comissoes-kk_2025`),
#   publicado por KuantoKusta en https://www.kuantokusta.pt/documents/
#   Encabezado del propio PDF: "Comissoes aplicaveis aquando da integracao da
#   sua loja. Serao sempre aplicaveis as comissoes em vigor configuradas na sua
#   Area Reservada KuantoKusta. **Valido a partir de 01 de Fevereiro de 2025**".
#   Recuperado el 2026-10-01 de la captura de Wayback del 2025-10-10:
#   https://web.archive.org/web/20251010151952id_/https://www.kuantokusta.pt/documents/tabela-comissoes-kuantokusta.pdf
#   (el dominio da 403 desde aqui; el PDF se leyo rasterizado porque lleva el
#   texto vectorizado)
# CONTRASTE: la version anterior del mismo documento ("Valido a partir de
#   01 de Janeiro de 2024", captura de Wayback del 2024-06-24) trae EXACTAMENTE
#   los mismos porcentajes MKP y DUO; 2025 solo anade la columna BNPL. Dos
#   versiones independientes coinciden.
# LIMITE HONESTO: no existe captura posterior a 2025-10-10, asi que no esta
#   confirmado que siga vigente en 2026. Dado que 2024 y 2025 son identicas, lo
#   mas probable es que si, pero revisarlo cuando haya acceso.
#
# TABLA OFICIAL (27 familias comerciales; MKP = marketplace, DUO = tarifa
# reducida solo "em caso de CPC activo e conta provisionada"):
#   7%  / 4,50%  Hardware informatico, Tablets e Computadores
#   7%  / 4,50%  Hardware de imagem, projecao, som, foto e video
#   7%  / 4,50%  Smartphones e Telemoveis
#   7%  / 4,50%  Smart Home/Gadgets e Redes
#   7%  / 4,50%  Eletrodomesticos
#   7%  / 4,50%  Eletronica e Componentes
#   9%  / 5,50%  Equipamento Desporto, Lazer
#   9%  / 5,50%  Consolas, Perifericos de Videojogos e Subscricoes
#   9%  / 5,50%  Usados e Recondicionados
#  10%  / 6,00%  Equipamento Escritorio
#  11%  / 6,50%  Consumiveis, Perifericos e Acessorios Tech
#  11%  / 6,50%  Puericultura
#  11%  / 6,50%  Saude e Beleza
#  11%  / 6,50%  Ferramentas Eletricas
#  11%  / 6,50%  Alimentacao Animais
#  12%  / 7,00%  Instrumentos Musicais
#  12%  / 7,00%  Jogos e Brinquedos
#  12%  / 7,00%  Produtos para Animais de Estimacao
#  13%  / 7,50%  Moda, Roupa, Calcado e Acessorios
#  13%  / 7,50%  Casa, Mobiliario, Jardim e Utensilios
#  13%  / 7,50%  Auto e Moto
#  13%  / 7,50%  Videojogos e Software
#  13%  / 7,50%  Papelaria e Merchandising
#  13%  / 7,50%  Livros, Entretenimento e Cultura
#  13%  / 7,50%  Gastronomia e Vinhos
#  13%  / 7,50%  Bricolagem e Construcao
#  13%  / 7,50%  Outros
#   + BNPL (Floa/Klarna): +1 punto porcentual
# Pie del PDF, literal:
#   "Comissao minima de venda por produto 0,70EUR
#    - Aplica-se ao valor total do produto (preco do produto + portes de envio).
#    - Ao valor da comissao acresce o IVA a taxa legal em vigor."
#
# DEL ARBOL DE LA WEB A LA TABLA
# ------------------------------
# La tabla usa familias comerciales; la web usa areas de primer nivel
# (`/a/<id>/<slug>`, las 16 del menu principal). Varias areas abarcan DOS
# familias con tasas distintas (p.ej. "Puericultura e Brinquedos" cubre
# Puericultura 11% y Jogos e Brinquedos 12%). En esos casos se usa **la tasa
# MAS BAJA** de las que caben: descontar de menos deja el precio mas alto y
# solo hace perder una oportunidad; descontar de mas inventa un margen que no
# existe y mete una oportunidad falsa en el sistema. El comentario de cada
# entrada dice a que familia(s) corresponde.
#
#   clave = id del area de primer nivel del breadcrumb (`/a/<id>/`)
#   valor = (tasa_MKP, tasa_DUO, "familia de la tabla + nota")
COMISION_POR_CATEGORIA: dict[int, tuple[float, float, str]] = {
    1:    (0.07, 0.045, "Hardware informatico, Tablets e Computadores. El area "
                        "tambien cubre Consumiveis/Perifericos (11%) e "
                        "Impressao; se usa 7% por ser la mas baja que aplica."),
    155:  (0.07, 0.045, "Smartphones e Telemoveis. Los accesorios del area "
                        "serian 'Acessorios Tech' (11%); se usa 7%."),
    223:  (0.07, 0.045, "Hardware de imagem, projecao, som, foto e video."),
    356:  (0.07, 0.045, "Eletrodomesticos."),
    520:  (0.13, 0.075, "Moda, Roupa, Calcado e Acessorios."),
    687:  (0.11, 0.065, "Puericultura (11%) + Jogos e Brinquedos (12%); "
                        "se usa 11%."),
    818:  (0.09, 0.055, "Equipamento Desporto, Lazer."),
    1075: (0.13, 0.075, "Casa, Mobiliario, Jardim e Utensilios."),
    1254: (0.11, 0.065, "Saude e Beleza."),
    1469: (0.09, 0.055, "Consolas, Perifericos de Videojogos e Subscricoes "
                        "(9%) + Videojogos e Software (13%); se usa 9%."),
    1532: (0.11, 0.065, "Alimentacao Animais (11%) + Produtos para Animais de "
                        "Estimacao (12%); se usa 11%."),
    1601: (0.13, 0.075, "Livros, Entretenimento e Cultura."),
    1667: (0.10, 0.060, "Equipamento Escritorio (10%) + Papelaria e "
                        "Merchandising (13%); se usa 10%."),
    1759: (0.13, 0.075, "Auto e Moto."),
    1863: (0.13, 0.075, "Gastronomia e Vinhos."),
    1937: (0.11, 0.065, "Ferramentas Eletricas (11%) + Bricolagem e "
                        "Construcao (13%); se usa 11%."),
}

# Por defecto para un area que no este arriba (categoria nueva, o ficha sin
# breadcrumb usable). La tabla oficial tiene una fila "Outros" al 13%, pero
# aqui se usa **el suelo de la tabla (7%)**: si no se sabe de que familia es el
# producto, el error barato es descontar de menos.
COMISION_DEFECTO: tuple[float, float, str] = (
    0.07, 0.045,
    "DEFECTO: suelo de la tabla oficial (7% MKP / 4,5% DUO). La fila 'Outros' "
    "del PDF es 13%, pero sin saber la familia se descuenta de menos a "
    "proposito.")

# Comision minima por producto (pie del PDF oficial, 2024 y 2025).
COMISION_MINIMA_EUR = 0.70

# El IVA que se suma a la comision (pie del PDF) NO se aplica: es IVA
# deducible para la tienda, no un coste neto. Dejarlo fuera tambien descuenta
# de menos, que es el lado prudente.
APLICAR_IVA_COMISION = False

# BNPL (Floa/Klarna) suma +1 punto. La ficha solo dice si la oferta es
# ELEGIBLE para BNPL, no con que medio paga el comprador, asi que NO se suma:
# se emite `comision_bnpl_elegible` para que se pueda estudiar aparte.
RECARGO_BNPL = 0.01

# Las tasas DUO solo valen "em caso de CPC activo e conta provisionada". Desde
# el HTML se ve si el CPC esta activo, pero NO si la cuenta esta aprovisionada,
# y ademas en una oferta con los dos canales activos no se sabe si el precio
# mostrado es el del marketplace o el de la web de la tienda. Por eso las
# ofertas 'mixto' se dejan SIN descuento (ver `_canal`). Poner esto en True
# aplica la tasa DUO a esas ofertas; es una decision de negocio, no un dato.
APLICAR_DUO_A_MIXTO = False

# Base de calculo (pie del PDF): "valor total do produto (preco do produto +
# portes de envio)". Si no se conocen los portes se usa 0 -> comision mas baja
# -> descuento menor. Lado prudente otra vez.
COMISION_SOBRE_PORTES = True

# Tope de cordura: una tasa fuera de este rango se ignora (se trata como
# desconocida) en vez de deformar el precio.
COMISION_MIN, COMISION_MAX = 0.0, 0.40

# Nombre del area -> clave de la tabla, para fichas cuyo breadcrumb trae el
# nombre pero no el id `/a/<id>/`. Solo mapea; no aporta ninguna cifra.
AREA_POR_NOMBRE = {
    "informatica": 1,
    "smartphones e acessorios": 155,
    "imagem e som": 223,
    "electrodomesticos": 356,
    "eletrodomesticos": 356,
    "moda e acessorios": 520,
    "puericultura e brinquedos": 687,
    "desporto": 818,
    "casa e decoracao": 1075,
    "saude e beleza": 1254,
    "gaming": 1469,
    "animais de estimacao": 1532,
    "cultura e lazer": 1601,
    "escritorio e papelaria": 1667,
    "auto e moto": 1759,
    "gastronomia e vinhos": 1863,
    "bricolagem e construcao": 1937,
}

MAX_PAGES = 12          # paginas de categoria a recorrer en DISCOVER
ROWS_POR_PAGINA = 48    # lo que sirve la web por pagina (campo `rows`)

_DENY_MARKS = ("access denied", "reference #18.", "errors.edgesuite.net",
               "acesso negado")

_RE_NEXT_DATA = re.compile(
    r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def _abs(u) -> str:
    u = str(u or "").strip()
    if not u:
        return ""
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("http"):
        return u
    return urljoin(BASE_URL + "/", u.lstrip("/"))


def _num(value):
    """A float, o None. Acepta int/float y texto pt-PT ('1.299,00 EUR')."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).replace("\xa0", " ").strip()
    m = re.search(r"\d[\d.,\s]*", s)
    if not m:
        return None
    raw = re.sub(r"\s", "", m.group(0)).strip(".,")
    if not raw:
        return None
    sep = max(raw.rfind("."), raw.rfind(","))
    dec = ""
    if sep >= 0:
        tail = raw[sep + 1:]
        # 3 digitos detras del ultimo separador = millar, no decimal
        # ("1.299" -> 1299). Con 1 o 2 digitos es decimal ("86,39").
        if tail.isdigit() and len(tail) != 3:
            dec = tail
            raw = raw[:sep]
    ent = re.sub(r"[^\d]", "", raw)
    if not ent and not dec:
        return None
    try:
        return float(f"{int(ent or 0)}.{(dec + '00')[:2] or '00'}")
    except ValueError:
        return None


def _precio_txt(v) -> str:
    """Punto decimal y 2 decimales siempre. El texto visible de la web es
    pt-PT ('1.299 EUR' son mil doscientos noventa y nueve) y la regla
    `take_first_price` de KSD toma el ULTIMO separador como decimal: emitir ya
    '1299.00' evita un error de x1000 en el margen aunque no haya normalize."""
    n = _num(v)
    return "" if n is None else f"{n:.2f}"


def _slug(s: str) -> str:
    s = str(s or "").lower().strip()
    for a, b in (("á", "a"), ("à", "a"), ("ã", "a"), ("â", "a"), ("é", "e"),
                 ("ê", "e"), ("í", "i"), ("ó", "o"), ("õ", "o"), ("ô", "o"),
                 ("ú", "u"), ("ç", "c")):
        s = s.replace(a, b)
    return re.sub(r"\s+", " ", s)


# ---------------------------------------------------------------------------
# Comision
# ---------------------------------------------------------------------------

def _area_id(breadcrumb) -> tuple[int | None, str]:
    """Id y nombre del area de primer nivel ('/a/<id>/...') de la ficha."""
    for b in (breadcrumb or []):
        if not isinstance(b, dict):
            continue
        url = str(b.get("url") or "")
        m = re.search(r"/a/(\d+)/", url)
        if m:
            return int(m.group(1)), str(b.get("name") or "")
    # sin /a/ en el breadcrumb: se intenta por nombre del primer nivel
    if breadcrumb and isinstance(breadcrumb[0], dict):
        nombre = str(breadcrumb[0].get("name") or "")
        return AREA_POR_NOMBRE.get(_slug(nombre)), nombre
    return None, ""


FUENTE_TABLA = ("tabela-comissoes-kuantokusta.pdf (KuantoKusta, valido desde "
                "2025-02-01; Wayback 2025-10-10); leido 2026-10-01")


def comision_para(area_id, area_nombre="") -> tuple[float, float, str]:
    """(tasa_MKP, tasa_DUO, fuente). (0, 0, "") = no hay tasa usable."""
    entrada = None
    if area_id is not None:
        try:
            entrada = COMISION_POR_CATEGORIA.get(int(area_id))
        except (TypeError, ValueError):
            entrada = None
    if entrada is None and area_nombre:
        clave = AREA_POR_NOMBRE.get(_slug(area_nombre))
        if clave is not None:
            entrada = COMISION_POR_CATEGORIA.get(clave)
    if entrada is None:
        entrada = COMISION_DEFECTO
    if not entrada:
        return 0.0, 0.0, ""
    try:
        mkp, duo = float(entrada[0]), float(entrada[1])
    except (TypeError, ValueError, IndexError):
        return 0.0, 0.0, ""
    if not (COMISION_MIN <= mkp <= COMISION_MAX):
        return 0.0, 0.0, ""
    if not (COMISION_MIN <= duo <= COMISION_MAX):
        duo = 0.0
    nota = str(entrada[2]) if len(entrada) > 2 else ""
    return mkp, duo, f"{FUENTE_TABLA} | {nota}".strip(" |")


def _canal(offer: dict) -> str:
    """'mkt' (marketplace puro, el precio lleva comision dentro),
    'cpc' (clic saliente, precio de la tienda tal cual),
    'mixto' (los dos canales activos: ambiguo) o 'desconocido'."""
    br = offer.get("businessRules") or {}
    cpc = br.get("cpc") or {}
    mkt = br.get("mkt") or {}
    cpc_on = bool(cpc.get("active")) or bool(cpc.get("isClickable"))
    mkt_on = bool(mkt.get("active"))
    if not mkt_on:
        # respaldo: algunas fichas marcan el marketplace solo en los badges
        fl = offer.get("filters") or {}
        bg = offer.get("badges") or {}
        mkt_on = bool(fl.get("isMarketplace")) or bool(bg.get("isMarketplace"))
    if mkt_on and not cpc_on:
        return "mkt"
    if cpc_on and not mkt_on:
        return "cpc"
    if cpc_on and mkt_on:
        return "mixto"
    return "desconocido"


def aplicar_comision(precio_mostrado: float, canal: str, tasa_mkp: float,
                     tasa_duo: float, portes: float | None = None) -> dict:
    """Precio real estimado de la tienda a partir del precio mostrado.

    Aritmetica, tal como la define el propio PDF de KuantoKusta:
        base     = precio del producto + portes de envio
        comision = max(0,70 EUR, tasa * base)         (IVA aparte, no aplicado)
        precio   = precio_mostrado - comision
    La comision se le DESCUENTA al vendedor del importe de la venta (CGU KMV
    11.4: "Os valores a pagar pelo KuantoKusta aos Vendedores corresponderao ao
    montante total do preco da encomenda, deduzindo as comissoes"), asi que lo
    que queda es lo que la tienda ingresa de verdad — la mejor estimacion de su
    precio en su propia web, que es lo que KSD necesita.

    Solo se descuenta en el canal 'mkt'. Devuelve siempre un dict con el
    detalle para poder auditar cualquier fila."""
    mostrado = round(float(precio_mostrado), 2)
    sin_tocar = {"precio": mostrado, "tasa": 0.0, "comision_eur": 0.0,
                 "base": 0.0, "minimo": False}
    if canal == "mkt":
        tasa = tasa_mkp
    elif canal == "mixto" and APLICAR_DUO_A_MIXTO:
        tasa = tasa_duo
    else:
        return sin_tocar
    if not tasa or not (COMISION_MIN <= tasa <= COMISION_MAX):
        return sin_tocar

    base = mostrado
    if COMISION_SOBRE_PORTES and portes is not None and portes > 0:
        base = round(base + float(portes), 2)
    bruta = base * tasa
    minimo = bruta < COMISION_MINIMA_EUR
    comision = max(bruta, COMISION_MINIMA_EUR)
    if APLICAR_IVA_COMISION:
        comision *= 1.23          # IVA normal pt-PT
    comision = round(comision, 2)
    real = round(mostrado - comision, 2)
    if real <= 0:
        # Comision mayor que el precio: el calculo no tiene sentido para esta
        # oferta. Se deja el precio mostrado antes que emitir un disparate.
        return sin_tocar
    return {"precio": real, "tasa": tasa, "comision_eur": comision,
            "base": base, "minimo": minimo}


# ---------------------------------------------------------------------------
# Parsing de la ficha /p/...
# ---------------------------------------------------------------------------

def _next_data(html: str):
    m = _RE_NEXT_DATA.search(html or "")
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except (ValueError, TypeError):
        return None


def _base_page(data):
    """La ficha ha usado dos envoltorios segun el despliegue:
    pageProps.basePage (actual) y pageProps.productPage (anterior)."""
    pp = ((data or {}).get("props") or {}).get("pageProps") or {}
    for clave in ("basePage", "productPage"):
        bp = pp.get(clave)
        if isinstance(bp, dict) and bp.get("product"):
            bc = bp.get("breadcrumb") or pp.get("breadcrumb") or []
            return bp.get("product") or {}, bc
    if isinstance(pp.get("product"), dict):
        return pp["product"], pp.get("breadcrumb") or []
    return None, []


def _es_denegado(html: str) -> bool:
    h = (html or "").lower()
    return any(m in h for m in _DENY_MARKS)


def _ofertas_de_ficha(html: str, page_url: str) -> list[dict]:
    """Una fila por (producto, tienda). Lista vacia si la ficha no trae ofertas."""
    data = _next_data(html)
    if data is None:
        return []
    prod, breadcrumb = _base_page(data)
    if not isinstance(prod, dict) or not prod.get("offers"):
        return []

    nombre = re.sub(r"\s+", " ", str(prod.get("name") or "")).strip()
    if not nombre:
        return []

    url_prod = _abs(prod.get("url") or page_url)
    imagen = _abs((prod.get("images") or [None])[0] or prod.get("imageThumbnail"))
    eans = [str(e).strip() for e in (prod.get("ean") or []) if str(e or "").strip()]
    ean = eans[0] if len(eans) == 1 else ""   # varios EAN = ambiguo, mejor ninguno
    pid = prod.get("id")
    area_id, area_nombre = _area_id(breadcrumb)
    tasa_mkp, tasa_duo, fuente = comision_para(area_id, area_nombre)
    categoria = str(prod.get("category") or "")

    filas, vistos = [], set()
    for offer in prod.get("offers") or []:
        if not isinstance(offer, dict):
            continue
        tienda = re.sub(r"\s+", " ", str(offer.get("storeName") or "")).strip()
        mostrado = _num(offer.get("price"))
        if not tienda or mostrado is None or mostrado <= 0:
            continue
        clave = (tienda, offer.get("sellerId"), f"{mostrado:.2f}")
        if clave in vistos:
            continue
        vistos.add(clave)

        canal = _canal(offer)
        env = offer.get("shipping") or {}
        portes = _num(env.get("minimumPrice"))
        total = _num(offer.get("totalPrice"))
        c = aplicar_comision(mostrado, canal, tasa_mkp, tasa_duo, portes)
        bg = offer.get("badges") or {}

        fila = {
            # --- contrato KSD ---
            "nombre": nombre,
            "precio": f"{c['precio']:.2f}",   # precio real estimado de la tienda
            "imagen": imagen,
            "url": url_prod,
            # --- auditoria del calculo de comision ---
            "precio_mostrado": f"{mostrado:.2f}",
            "comision_aplicada": c["tasa"],    # 0 = no se descuento nada
            "comision_eur": c["comision_eur"],
            "comision_base": f"{c['base']:.2f}" if c["tasa"] else "",
            "comision_minima": c["minimo"],
            "comision_tabla_mkp": tasa_mkp,
            "comision_tabla_duo": tasa_duo,
            "comision_fuente": fuente if c["tasa"] else "",
            "comision_bnpl_elegible": bool(bg.get("isKlarna")
                                           or bg.get("isFloaPayEligible")),
            # --- identificacion de la oferta ---
            "tienda": tienda,
            "tienda_slug": str(offer.get("storeSlug") or ""),
            "tienda_id": offer.get("sellerId"),
            "canal": canal,
            "nombre_oferta": re.sub(r"\s+", " ",
                                    str(offer.get("productName") or "")).strip(),
            "moneda": "EUR",
            "categoria": categoria,
            "area_id": area_id,
            "producto_id": pid,
            "comprobado": str(offer.get("lastCheckedAt") or ""),
        }
        if ean:
            fila["ean"] = ean
        if portes is not None:
            fila["portes"] = f"{portes:.2f}"
        if total is not None:
            fila["precio_total_mostrado"] = f"{total:.2f}"
        filas.append(fila)
    return filas


# ---------------------------------------------------------------------------
# Parsing del listado /c/... y /a/...  (solo para DISCOVER)
# ---------------------------------------------------------------------------

def _con_pag(url: str, n: int) -> str:
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
         if k.lower() != "pag"]
    if n > 1:
        q.append(("pag", str(n)))
    return urlunparse(p._replace(query=urlencode(q)))


def _fichas_de_listado(html: str) -> list[str]:
    """URLs /p/... de una pagina de categoria, desde el JSON embebido; si no
    esta, desde los href (los `data` del JSON son la fuente fiable: los href
    sueltos arrastran carruseles de 'vistos recentemente')."""
    data = _next_data(html)
    urls, vistos = [], set()
    pp = ((data or {}).get("props") or {}).get("pageProps") or {}
    bp = pp.get("basePage") if isinstance(pp.get("basePage"), dict) else {}
    filas = bp.get("data") if isinstance(bp.get("data"), list) else None
    if filas:
        for it in filas:
            if not isinstance(it, dict):
                continue
            u = _abs(it.get("url"))
            if "/p/" in u and u not in vistos:
                vistos.add(u)
                urls.append(u)
        return urls
    for m in re.finditer(r'href="(/p/\d+/[^"#?]+)"', html or ""):
        u = _abs(m.group(1))
        if u not in vistos:
            vistos.add(u)
            urls.append(u)
    return urls


def _paginas_de_listado(html: str, cat_url: str) -> list[str]:
    data = _next_data(html)
    pp = ((data or {}).get("props") or {}).get("pageProps") or {}
    bp = pp.get("basePage") if isinstance(pp.get("basePage"), dict) else {}
    total = bp.get("total")
    rows = bp.get("rows") or ROWS_POR_PAGINA
    maxp = 1
    try:
        if int(total) > 0 and int(rows) > 0:
            maxp = -(-int(total) // int(rows))
    except (TypeError, ValueError):
        maxp = 1
    for m in re.finditer(r"[?&]pag=(\d+)", html or ""):
        try:
            maxp = max(maxp, int(m.group(1)))
        except ValueError:
            pass
    maxp = max(1, min(maxp, MAX_PAGES))
    base = _con_pag(cat_url, 1)
    return [_con_pag(base, n) for n in range(2, maxp + 1)]


# ---------------------------------------------------------------------------
# Sesion propia de Chrome real con pantalla
# ---------------------------------------------------------------------------
# Hoy no sirve de nada (Akamai deniega tambien a Chrome real con pantalla),
# pero es la via que funcionaria el dia que haya salida por IP de Portugal, y
# es la misma forma que ya usan pccomponentes.pt / hornbach.se.

_XVFB_DISPLAY = ":97"
_XVFB_PROC = None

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


def _ensure_display() -> bool:
    global _XVFB_PROC
    if sys.platform.startswith("win") or sys.platform == "darwin":
        return True
    if os.environ.get("WAYLAND_DISPLAY"):
        return True
    disp = os.environ.get("DISPLAY") or ""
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
            ["Xvfb", _XVFB_DISPLAY, "-screen", "0", "1920x1080x24",
             "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(2)
        os.environ["DISPLAY"] = _XVFB_DISPLAY
        return _XVFB_PROC.poll() is None
    except Exception:
        return bool(disp)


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
        browser = await pw.chromium.launch(channel="chrome", headless=False,
                                           args=_LAUNCH_ARGS)
    except Exception:
        for exe in _CHROME_CANDIDATES:
            if not os.path.exists(exe):
                continue
            try:
                browser = await pw.chromium.launch(executable_path=exe,
                                                   headless=False,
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


async def _html_fresco(url: str) -> str:
    """HTML de `url` con Chrome real. '' si no se consigue (403 incluido)."""
    if not url or not url.startswith("http"):
        return ""
    page = await _fresh_page()
    if page is None:
        return ""
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    except Exception:
        pass
    deadline = time.time() + 25
    while time.time() < deadline:
        try:
            html = await page.content()
        except Exception:
            html = ""
        if html and _next_data(html) is not None:
            return html
        if _es_denegado(html):
            return ""          # deny de Akamai: reintentar no cambia nada
        await page.wait_for_timeout(1000)
    try:
        return await page.content()
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Puntos de entrada del contrato KSD
# ---------------------------------------------------------------------------

async def _html_de_page(page) -> str:
    try:
        return await page.content()
    except Exception:
        return ""


async def extract_products(page) -> list[dict]:
    """Ofertas por tienda de la ficha ya cargada. Nunca cierra `page`."""
    html = await _html_de_page(page)
    try:
        url = page.url or ""
    except Exception:
        url = ""

    filas = _ofertas_de_ficha(html, url)
    if filas:
        return filas

    # El page del worker venia bloqueado (o sin JSON): un intento con Chrome
    # real y pantalla. Dato fresco o nada.
    if (not html) or _es_denegado(html) or _next_data(html) is None:
        if url.startswith("http"):
            async with _FRESH_LOCK:
                html2 = await _html_fresco(url)
            if html2:
                return _ofertas_de_ficha(html2, url)
    return []


async def discover_listing_urls(page, cat_url) -> list[str]:
    """Convierte una categoria en la lista de fichas /p/... a visitar.

    Devuelve FICHAS, no paginas de listado, porque el dato aprovechable
    (precio por tienda) solo esta en la ficha. El suelo agregado del listado no
    se emite nunca."""
    url = str(cat_url or "")
    if not url:
        try:
            url = page.url or ""
        except Exception:
            url = ""
    if not url.startswith("http"):
        return []

    html = await _html_de_page(page)
    if (not html) or _es_denegado(html) or _next_data(html) is None:
        async with _FRESH_LOCK:
            html = await _html_fresco(url)
    if not html:
        return []

    urls, vistos = [], set()
    for u in _fichas_de_listado(html):
        if u not in vistos:
            vistos.add(u)
            urls.append(u)

    siguientes = _paginas_de_listado(html, url)
    if siguientes:
        async with _FRESH_LOCK:
            for pag in siguientes:
                h = await _html_fresco(pag)
                if not h:
                    break
                nuevas = 0
                for u in _fichas_de_listado(h):
                    if u not in vistos:
                        vistos.add(u)
                        urls.append(u)
                        nuevas += 1
                if not nuevas:          # pagina repetida: paginacion agotada
                    break
                await asyncio.sleep(1.0)    # ~1 peticion/segundo
    return urls


async def scrape(url: str) -> list[dict]:
    """Camino de prueba / standalone. Sesion propia, cerrada al salir (los
    runners de prueba abren un event loop por URL y los objetos de Playwright
    no sobreviven al cierre del loop)."""
    try:
        async with _FRESH_LOCK:
            html = await _html_fresco(url)
        if not html:
            return []
        if re.search(r"/p/\d+/", url or ""):
            return _ofertas_de_ficha(html, url)
        # listado: se recorren sus fichas (tope prudente en modo prueba)
        salida = []
        for ficha in _fichas_de_listado(html)[:10]:
            async with _FRESH_LOCK:
                h = await _html_fresco(ficha)
            if h:
                salida.extend(_ofertas_de_ficha(h, ficha))
            await asyncio.sleep(1.0)
        return salida
    finally:
        await _close_fresh()


def scrape_html(html: str, url: str = BASE_URL) -> list[dict]:
    """Parser puro sobre HTML ya obtenido. Es el punto de validacion offline:
    con el no hace falta red para comprobar selectores ni el calculo de
    comision. No se usa en produccion."""
    if re.search(r"/c/\d+/|/a/\d+/", url or ""):
        return []
    return _ofertas_de_ficha(html, url)


async def _main():
    urls = sys.argv[1:] or [BASE_URL]
    todas = []
    for u in urls:
        todas.extend(await scrape(u))
    print(json.dumps(todas, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(_main())
