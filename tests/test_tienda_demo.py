import threading
import urllib.request

from demo.tienda_demo import CATALOGO, POR_PAGINA, crear_servidor


def _ean_ok(ean):
    d = [int(x) for x in ean]
    return len(d) == 13 and (sum(v * (3 if i % 2 else 1) for i, v in enumerate(d[:12])) + d[12]) % 10 == 0


def test_catalogo_determinista_con_ean_valido():
    total = sum(len(v) for v in CATALOGO.values())
    assert total == 153
    for productos in CATALOGO.values():
        for p in productos:
            assert _ean_ok(p["ean"]) and p["ean"][0] == "2"


def test_servidor_pagina_y_ficha():
    srv = crear_servidor(port=0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        html = urllib.request.urlopen(f"http://127.0.0.1:{port}/c/auriculares").read().decode()
        assert html.count('class="product-card"') == POR_PAGINA
        assert 'class="next"' in html
        ult = urllib.request.urlopen(f"http://127.0.0.1:{port}/c/auriculares?page=4").read().decode()
        assert 'class="next"' not in ult
        ficha = urllib.request.urlopen(f"http://127.0.0.1:{port}/p/KS00001").read().decode()
        assert '"gtin13"' in ficha
    finally:
        srv.shutdown()
