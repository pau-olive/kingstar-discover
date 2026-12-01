"""Tienda de ejemplo local para el modo demo de KingStar Discover.

Sirve un catálogo inventado (productos, marcas, precios y EAN ficticios) con
la misma forma que una tienda online real: portada con categorías, listados
paginados con botón "Siguiente" y fichas de producto con JSON-LD.

Así se puede probar el flujo completo (Plan -> Descubrimiento -> Verificación)
sin tocar ninguna web real.

Uso:
    python -m demo.tienda_demo            # http://127.0.0.1:8777
    python -m demo.tienda_demo --port 9000
"""
from __future__ import annotations

import argparse
import html
import json
import random
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

POR_PAGINA = 12

CATEGORIAS = [
    ("auriculares", "Auriculares", 41, ["Auriculares inalámbricos", "Auriculares de diadema", "Cascos gaming", "Auriculares deportivos"]),
    ("monitores", "Monitores", 30, ["Monitor IPS", "Monitor curvo", "Monitor gaming", "Monitor 4K"]),
    ("freidoras-de-aire", "Freidoras de aire", 26, ["Freidora de aire", "Freidora sin aceite", "Horno freidora"]),
    ("juegos-de-mesa", "Juegos de mesa", 37, ["Juego de cartas", "Juego de estrategia", "Juego cooperativo", "Puzzle"]),
    ("cafeteras", "Cafeteras", 19, ["Cafetera espresso", "Cafetera de cápsulas", "Cafetera de goteo"]),
]
MARCAS = ["Nordia", "Kelvo", "Austral", "Brisa", "Lumen", "Tramontana", "Orbis", "Vela"]
COLORES = ["#38bdf8", "#f472b6", "#a78bfa", "#34d399", "#fbbf24", "#f87171", "#60a5fa"]


def _ean13(base12: str) -> str:
    total = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(base12))
    return base12 + str((10 - total % 10) % 10)


def _catalogo() -> dict[str, list[dict]]:
    rnd = random.Random(42)
    cat: dict[str, list[dict]] = {}
    n = 0
    for slug, _titulo, total, tipos in CATEGORIAS:
        productos = []
        for _ in range(total):
            n += 1
            marca = rnd.choice(MARCAS)
            tipo = rnd.choice(tipos)
            modelo = f"{rnd.choice('AKMSTXZ')}{rnd.randint(10, 990)}"
            precio = round(rnd.uniform(12, 480), 2)
            antes = round(precio * rnd.uniform(1.05, 1.35), 2) if rnd.random() < 0.35 else None
            sku = f"KS{n:05d}"
            productos.append({
                "sku": sku,
                "nombre": f"{tipo} {marca} {modelo}",
                "marca": marca,
                "precio": precio,
                "precio_antes": antes,
                # Prefijo 200-299: rango GS1 de uso interno, nunca un EAN real.
                "ean": _ean13(f"2{rnd.randint(0, 99):02d}{n:09d}"[:12]),
                "color": rnd.choice(COLORES),
                "stock": rnd.random() > 0.12,
            })
        cat[slug] = productos
    return cat


CATALOGO = _catalogo()
POR_SKU = {p["sku"]: (slug, p) for slug, ps in CATALOGO.items() for p in ps}

CSS = """
*{box-sizing:border-box}body{margin:0;font-family:system-ui,Segoe UI,sans-serif;background:#f8fafc;color:#0f172a}
header{background:#0f172a;color:#fff;padding:14px 28px;display:flex;gap:24px;align-items:center}
header a{color:#cbd5e1;text-decoration:none;font-size:14px}header strong{color:#38bdf8;font-size:18px;margin-right:12px}
main{max-width:1100px;margin:0 auto;padding:24px}h1{font-size:24px}
ul.product-grid{list-style:none;padding:0;display:grid;grid-template-columns:repeat(4,1fr);gap:16px}
li.product-card{background:#fff;border:1px solid #e2e8f0;border-radius:10px;padding:12px}
li.product-card img{width:100%;height:auto;border-radius:6px}li.product-card a{color:inherit;text-decoration:none}
h3.product-name{font-size:14px;margin:8px 0 4px;min-height:36px}
.price{font-weight:700;color:#0369a1}.price-old{color:#94a3b8;text-decoration:line-through;margin-left:6px;font-size:13px}
nav.pagination{display:flex;gap:8px;margin-top:24px}nav.pagination a,nav.pagination span{padding:6px 12px;border:1px solid #cbd5e1;border-radius:6px;text-decoration:none;color:#0f172a}
nav.pagination .current{background:#0f172a;color:#fff}.cats a{display:block;padding:10px 0;font-size:16px}
.cookie-banner{position:fixed;bottom:0;left:0;right:0;background:#1e293b;color:#fff;padding:12px 28px}
"""


def _pagina(titulo: str, cuerpo: str, extra_head: str = "") -> bytes:
    nav = "".join(f'<a href="/c/{s}">{html.escape(t)}</a>' for s, t, *_ in CATEGORIAS)
    return f"""<!doctype html><html lang="es"><head><meta charset="utf-8">
<title>{html.escape(titulo)} | Tienda Demo</title><style>{CSS}</style>{extra_head}</head>
<body><header><strong>Tienda Demo</strong>{nav}</header><main>{cuerpo}</main>
<div class="cookie-banner" id="cookies">Esta tienda es ficticia y no usa cookies.
<button id="accept-cookies" onclick="this.parentNode.remove()">Aceptar</button></div></body></html>""".encode("utf-8")


def _img_svg(sku: str) -> bytes:
    _slug, p = POR_SKU[sku]
    inicial = html.escape(p["marca"][0])
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="300" height="220" viewBox="0 0 300 220">
<rect width="300" height="220" fill="#e2e8f0"/><circle cx="150" cy="105" r="62" fill="{p['color']}"/>
<text x="150" y="125" font-family="system-ui,sans-serif" font-size="56" font-weight="700" fill="#fff" text-anchor="middle">{inicial}</text>
<text x="150" y="205" font-family="monospace" font-size="13" fill="#475569" text-anchor="middle">{sku}</text></svg>""".encode("utf-8")


def _listado(slug: str, pagina: int) -> bytes | None:
    if slug not in CATALOGO:
        return None
    titulo = next(t for s, t, *_ in CATEGORIAS if s == slug)
    productos = CATALOGO[slug]
    paginas = max(1, -(-len(productos) // POR_PAGINA))
    if pagina > paginas:
        # Como muchas tiendas reales: 200 con listado vacío fuera de rango.
        return _pagina(titulo, f"<h1>{html.escape(titulo)}</h1><p>No hay más productos.</p>")
    trozo = productos[(pagina - 1) * POR_PAGINA: pagina * POR_PAGINA]
    tarjetas = []
    for p in trozo:
        antes = f'<span class="price-old">{p["precio_antes"]:.2f} €</span>' if p["precio_antes"] else ""
        tarjetas.append(
            f'<li class="product-card" data-sku="{p["sku"]}" data-ean="{p["ean"]}">'
            f'<a href="/p/{p["sku"]}"><img src="/img/{p["sku"]}.svg" alt="{html.escape(p["nombre"])}">'
            f'<h3 class="product-name">{html.escape(p["nombre"])}</h3></a>'
            f'<span class="price">{p["precio"]:.2f} €</span>{antes}</li>'
        )
    enlaces = []
    for n in range(1, paginas + 1):
        if n == pagina:
            enlaces.append(f'<span class="current">{n}</span>')
        else:
            enlaces.append(f'<a href="/c/{slug}?page={n}">{n}</a>')
    if pagina < paginas:
        enlaces.append(f'<a class="next" rel="next" href="/c/{slug}?page={pagina + 1}">Siguiente</a>')
    cuerpo = (
        f"<h1>{html.escape(titulo)}</h1><p>{len(productos)} productos - página {pagina} de {paginas}</p>"
        f'<ul class="product-grid">{"".join(tarjetas)}</ul>'
        f'<nav class="pagination">{"".join(enlaces)}</nav>'
    )
    return _pagina(f"{titulo} - página {pagina}", cuerpo)


def _ficha(sku: str) -> bytes | None:
    if sku not in POR_SKU:
        return None
    slug, p = POR_SKU[sku]
    ld = {
        "@context": "https://schema.org", "@type": "Product", "name": p["nombre"], "sku": p["sku"],
        "gtin13": p["ean"], "brand": {"@type": "Brand", "name": p["marca"]}, "image": f"/img/{sku}.svg",
        "offers": {"@type": "Offer", "price": f"{p['precio']:.2f}", "priceCurrency": "EUR",
                   "availability": "https://schema.org/" + ("InStock" if p["stock"] else "OutOfStock")},
    }
    cuerpo = (
        f'<p><a href="/c/{slug}">Volver</a></p><h1 class="product-title">{html.escape(p["nombre"])}</h1>'
        f'<img src="/img/{sku}.svg" width="300"><p class="price">{p["precio"]:.2f} €</p>'
        f'<p>Marca: {html.escape(p["marca"])} - EAN: <span class="ean">{p["ean"]}</span></p>'
    )
    head = f'<script type="application/ld+json">{json.dumps(ld, ensure_ascii=False)}</script>'
    return _pagina(p["nombre"], cuerpo, head)


def _portada() -> bytes:
    filas = "".join(
        f'<a href="/c/{s}">{html.escape(t)} ({len(CATALOGO[s])})</a>' for s, t, *_ in CATEGORIAS
    )
    return _pagina("Inicio", f"<h1>Categorías</h1><div class='cats'>{filas}</div>")


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # silencioso
        pass

    def _send(self, body: bytes | None, ctype: str = "text/html; charset=utf-8"):
        if body is None:
            self.send_response(404)
            body = _pagina("No encontrado", "<h1>404</h1>")
            ctype = "text/html; charset=utf-8"
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        partes = [x for x in u.path.split("/") if x]
        if not partes:
            return self._send(_portada())
        if partes[0] == "c" and len(partes) == 2:
            try:
                pagina = max(1, int(parse_qs(u.query).get("page", ["1"])[0]))
            except ValueError:
                pagina = 1
            return self._send(_listado(partes[1], pagina))
        if partes[0] == "p" and len(partes) == 2:
            return self._send(_ficha(partes[1]))
        if partes[0] == "img" and len(partes) == 2 and partes[1].endswith(".svg"):
            sku = partes[1][:-4]
            return self._send(_img_svg(sku) if sku in POR_SKU else None, "image/svg+xml")
        return self._send(None)


def crear_servidor(host: str = "127.0.0.1", port: int = 8777) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), _Handler)


def main():
    ap = argparse.ArgumentParser(description="Tienda ficticia local para el modo demo")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8777)
    a = ap.parse_args()
    srv = crear_servidor(a.host, a.port)
    print(f"Tienda Demo en http://{a.host}:{a.port}  (Ctrl+C para parar)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
