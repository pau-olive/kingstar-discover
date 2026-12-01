# requirements: httpx, beautifulsoup4, lxml
# tier: 1
# domain: ligatu.pt
# sel_container: div.archive-products ul.products li.product
#
# Notas de la web (WooCommerce / WordPress, tema con tarjetas div.product-inner):
#  - HTML 100% renderizado en servidor: httpx basta (HTTP 200, sin Cloudflare ni JS).
#    El script anterior usaba Playwright (tier 2) sin necesidad.
#  - PRECIO: Woo pinta <span class="price"> con <del> = precio original tachado,
#    <ins> = precio de venta actual, y DOS <span class="screen-reader-text">
#    ("O preço original era: 29.99 €." / "O preço atual é: 9.99 €.").
#    El <del> va ANTES del <ins> en el DOM, asi que cualquier selector tipo
#    span.woocommerce-Price-amount / span.price "a secas" devuelve el TACHADO.
#    Se lee <ins> y, si no hay, span.price descartando lo que este dentro de <del>.
#  - FORMATO DEL PRECIO: esta tienda usa punto decimal y COMA de millares
#    ("3,149.00 €" = 3149 €). normalize_json aplica take_first_price, que resuelve
#    el separador por el ultimo signo, asi que sale "3149.00".
#  - PRODUCTOS VARIABLES: hay 23 en todo el catalogo y ninguno con rango de precio
#    (todas las variantes cuestan lo mismo), pero Woo puede pintar
#    "12.00 € – 25.00 €". Si aparecen varios importes se emite el MINIMO, que es el
#    precio real mas bajo al que se puede comprar (mismo criterio que el resto del lote).
#  - NOMBRE: h3.woocommerce-loop-product__title viene COMPLETO (0 truncados en 100
#    productos de 5 listados). Respaldo: item_name del JSON de gtm4wp.
#  - IMAGEN: sin lazyload, img.wp-post-image[src] es la real. OJO: la tarjeta tiene
#    un segundo <img class="hover-image"> y divs de etiquetas (.labels,
#    .advanced-woo-labels) que pueden traer imagenes de badge -> se ancla a
#    img.wp-post-image, no al primer <img>.
#  - EAN: el sku de Woo (data-product_sku / sku de gtm4wp) es un GTIN de verdad en
#    78 de 100 productos; en el resto es el post_id de WordPress (5 digitos). Se
#    emite ean SOLO si pasa longitud 8/12/13/14 y digito de control GTIN.
#    NO se emite asin: el 37243 de data-product_id/data-id es el id interno de
#    WordPress y provocaria matches falsos contra Amazon.
#  - SCOPE: en las fichas de producto y en la portada hay carruseles con la misma
#    <ul class="products"> ("Produtos Relacionados", dentro de div.slider-wrapper).
#    Se acota a div.archive-products (el listado de categoria) y solo si no existe
#    se cae al <ul.products> con mas productos.
#  - PAGINACION: /page/N/ (WordPress). Verificada viva: pagina 1 vs pagina 2 de
#    /produtos/smartwatches/ = 20 y 20 productos con 0 solapamiento.
import json, re, sys
import httpx
from bs4 import BeautifulSoup
from urllib.parse import urljoin

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
           "Accept-Language": "pt-PT,pt;q=0.9"}
BASE = "https://ligatu.pt"

_AMOUNT_RE = re.compile("\\d[\\d.,\\s\\xa0]*")


def _num(texto):
    """Pasa '3,149.00 €' / '9.99€' / '1.234,56' a float. El separador decimal es
    el ultimo punto o coma que aparezca."""
    crudo = re.sub(r"[^\d.,]", "", str(texto or ""))
    if not crudo:
        return None
    corte = max(crudo.rfind("."), crudo.rfind(","))
    if corte == -1:
        entero, decimal = re.sub(r"\D", "", crudo), ""
    else:
        entero = re.sub(r"\D", "", crudo[:corte])
        decimal = re.sub(r"\D", "", crudo[corte + 1:])
    if not entero and not decimal:
        return None
    try:
        return float(f"{entero or '0'}.{decimal or '0'}")
    except ValueError:
        return None


def _limpia(texto):
    return re.sub(r"\s+", " ", str(texto or "").replace("\xa0", " ")).strip()


def _gtm(item):
    """JSON de Google Tag Manager for WordPress embebido en cada tarjeta."""
    el = item.select_one("span.gtm4wp_productdata[data-gtm4wp_product_data]")
    if not el:
        return {}
    try:
        datos = json.loads(el.get("data-gtm4wp_product_data") or "{}")
        return datos if isinstance(datos, dict) else {}
    except Exception:
        return {}


def _gtin_valido(valor):
    """EAN/GTIN de verdad: solo digitos, longitud 8/12/13/14 y digito de control OK.
    Asi se descartan los sku que en realidad son el post_id de WordPress (5 cifras)."""
    s = str(valor if valor is not None else "").strip()
    if not s.isdigit() or len(s) not in (8, 12, 13, 14):
        return ""
    digitos = [int(c) for c in s][::-1]
    total = sum(d * (3 if i % 2 else 1) for i, d in enumerate(digitos))
    return s if total % 10 == 0 else ""


def _nombre(item, datos):
    el = item.select_one("h3.woocommerce-loop-product__title, h2.woocommerce-loop-product__title")
    nombre = _limpia(el.get_text(" ", strip=True)) if el else ""
    if not nombre or nombre.endswith(("…", "...")):
        completo = _limpia(datos.get("item_name"))
        if len(completo) > len(nombre.rstrip("…. ")):
            nombre = completo
    if not nombre:
        a = item.select_one("a.product-loop-title[title], a[aria-label]")
        if a:
            nombre = _limpia(a.get("title") or a.get("aria-label"))
    return nombre


def _precio(item, datos):
    """Precio de VENTA. <ins> manda sobre <del>; con varios importes (rango de
    producto variable) se devuelve el minimo."""
    caja = item.select_one("span.price")
    importes = []
    if caja is not None:
        rebajado = caja.find("ins")
        ambito = rebajado if rebajado is not None else caja
        nodos = [n for n in ambito.select("span.woocommerce-Price-amount")
                 if rebajado is not None or n.find_parent("del") is None]
        if nodos:
            importes = [_limpia(n.get_text(" ", strip=True)) for n in nodos]
        else:
            # tema sin span.woocommerce-Price-amount: texto plano del ambito,
            # fuera los <del> y los literales de accesibilidad de WooCommerce
            trozos = []
            for hijo in ambito.descendants:
                if getattr(hijo, "name", None) is not None:
                    continue
                padre_del = hijo.find_parent("del")
                padre_sr = hijo.find_parent(class_="screen-reader-text")
                if rebajado is None and (padre_del is not None or padre_sr is not None):
                    continue
                trozos.append(str(hijo))
            texto = _limpia(" ".join(trozos))
            importes = [m.group(0).strip() for m in _AMOUNT_RE.finditer(texto)]
    if not importes:
        valor = datos.get("price")
        if isinstance(valor, (int, float)):
            return f"{float(valor):.2f} \u20ac"
        return ""
    pares = [(_num(t), t) for t in importes]
    pares = [p for p in pares if p[0] is not None]
    if not pares:
        return ""
    minimo = min(pares, key=lambda p: p[0])[1]
    return minimo if "\u20ac" in minimo else f"{minimo} \u20ac"


def _imagen(item, base_url):
    img = (item.select_one("img.wp-post-image")
           or item.select_one("div.product-image div.inner img")
           or item.select_one("div.product-image img"))
    if img is None:
        return ""
    for attr in ("src", "data-src", "data-lazy-src", "data-original", "data-large_image"):
        valor = (img.get(attr) or "").strip()
        if valor and not valor.startswith("data:"):
            return urljoin(base_url or BASE, valor)
    mejor, ancho_mejor = "", -1
    for parte in (img.get("srcset") or img.get("data-srcset") or "").split(","):
        trozos = parte.strip().split()
        if not trozos:
            continue
        ancho = 0
        if len(trozos) > 1 and trozos[1].endswith("w"):
            try:
                ancho = int(trozos[1][:-1])
            except ValueError:
                ancho = 0
        if ancho >= ancho_mejor:
            mejor, ancho_mejor = trozos[0], ancho
    return urljoin(base_url or BASE, mejor) if mejor else ""


def _url(item, datos, base_url):
    a = (item.select_one("a.product-loop-title[href]")
         or item.select_one("div.product-image a[href]")
         or item.select_one("a[href*='/produto/']"))
    if a is not None:
        return urljoin(base_url or BASE, a.get("href"))
    enlace = _limpia(datos.get("productlink"))
    return enlace or (base_url or BASE)


def _items(soup):
    """Tarjetas del listado de categoria, nunca los carruseles de cross-sell."""
    tarjetas = soup.select("div.archive-products ul.products li.product")
    if tarjetas:
        return tarjetas
    # respaldo: el <ul class="products"> con mas productos de la pagina
    mejor = []
    for ul in soup.select("ul.products"):
        if ul.find_parent(class_="slider-wrapper") is not None:
            continue
        hijos = ul.select("li.product")
        if len(hijos) > len(mejor):
            mejor = hijos
    if mejor:
        return mejor
    return soup.select("li.product") or soup.select("div.product-inner")


def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    productos = []
    for item in _items(soup):
        datos = _gtm(item)
        nombre = _nombre(item, datos)
        precio = _precio(item, datos)
        if not (nombre or precio):
            continue
        producto = {
            "nombre": nombre,
            "precio": precio,
            "imagen": _imagen(item, base_url),
            "url": _url(item, datos, base_url),
        }
        ean = _gtin_valido(datos.get("sku"))
        if not ean:
            boton = item.select_one("a.add_to_cart_button[data-product_sku]")
            if boton is not None:
                ean = _gtin_valido(boton.get("data-product_sku"))
        if ean:
            producto["ean"] = ean
        productos.append(producto)
    return productos


def _paginas(html, cat_url, limite=5):
    """URLs de las paginas siguientes: WordPress pagina con /page/N/."""
    soup = BeautifulSoup(html, "lxml")
    maximo = 1
    for a in soup.select("nav.woocommerce-pagination a.page-numbers, ul.page-numbers a.page-numbers, a.page-numbers"):
        m = re.search(r"/page/(\d+)/?", a.get("href") or "")
        if m:
            maximo = max(maximo, int(m.group(1)))
        texto = _limpia(a.get_text())
        if texto.isdigit():
            maximo = max(maximo, int(texto))
    raiz = re.sub(r"/page/\d+/?$", "/", cat_url or BASE)
    if not raiz.endswith("/"):
        raiz += "/"
    return [f"{raiz}page/{n}/" for n in range(2, min(maximo, limite) + 1)]


async def extract_products(page):              # lo llama el worker de KSD
    html = await page.content()
    return _parse(html, page.url or BASE)


async def discover_listing_urls(page, cat_url):
    html = await page.content()
    urls = [cat_url] + _paginas(html, page.url or cat_url)
    vistas, salida = set(), []
    for u in urls:
        if u and u not in vistas:
            vistas.add(u)
            salida.append(u)
    return salida[:6]


def scrape(url):                               # para probar y para standalone
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=25)
    r.raise_for_status()
    return _parse(r.text, str(r.url))


if __name__ == "__main__":
    u = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(u), ensure_ascii=False))
