"""Prepara la base de datos del modo demo.

    python -m demo.preparar              # BD demo con proveedores de ejemplo
    python -m demo.preparar --ejecutar   # además ejecuta los workers REALES
                                         # (descubrimiento + verificación) contra
                                         # la Tienda Demo local, en headless

Todo lo que se crea aquí es inventado: la Tienda Demo se sirve en 127.0.0.1 y el
resto de proveedores usan dominios reservados .example que no existen.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
import sys
import threading
import time

os.environ["KINGSTAR_DEMO"] = "1"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from demo import DEMO_DB, PROJECT_ROOT, TIENDA_PORT, TIENDA_URL, activar_si_demo  # noqa: E402

activar_si_demo()

SELECTORES_TIENDA = {
    "sel_container": "li.product-card",
    "sel_nombre": "h3.product-name",
    "sel_precio": "span.price",
    "sel_imagen": "img",
    "next_page_selector": "a.next",
}

# Proveedores ficticios para que el panel muestre todas las fases.
FICTICIOS = [
    # nombre, dominio, región, fase, nº de listados, verificados
    ("Electrohogar Norte", "electrohogar-norte.example", "es", "plan", 0, False),
    ("Juguetes Atlántico", "juguetes-atlantico.example", "pt", "script", 64, False),
    ("Bricolaje Rhein", "bricolaje-rhein.example", "de", "discover", 23, False),
    ("Parafarmacia Delta", "parafarmacia-delta.example", "fr", "done", 38, True),
    ("Libreria Sud", "libreria-sud.example", "it", "verify", 51, True),
]
CATEGORIAS_FICTICIAS = ["ofertas", "novedades", "hogar", "infantil", "salud", "electronica", "jardin", "regalos"]


def _reset_db():
    for suf in ("", "-wal", "-shm", "-journal"):
        try:
            os.remove(DEMO_DB + suf)
        except FileNotFoundError:
            pass


def sembrar(con_tienda_local: bool = True) -> int | None:
    """Crea la BD demo. Devuelve el id del proveedor de la Tienda Demo."""
    import models.database as db
    from models.provider import Phase, Status

    db.init_db()
    rnd = random.Random(7)

    for nombre, dominio, region, fase, n_urls, verificados in FICTICIOS:
        p = db.create_provider(nombre, f"https://www.{dominio}")
        selectores = {"sel_container": "div.product-tile", "sel_nombre": ".tile-title", "sel_precio": ".tile-price"}
        db.update_provider(
            p.id, region=region, phase=Phase(fase), status=Status.IDLE,
            selectors_json=json.dumps(selectores),
        )
        if fase != "plan":
            seeds = [{"url": f"https://www.{dominio}/{c}", "title": c.capitalize()} for c in CATEGORIAS_FICTICIAS[:4]]
            db.replace_seed_urls(p.id, seeds)
        urls = []
        for i in range(n_urls):
            cat = CATEGORIAS_FICTICIAS[i % len(CATEGORIAS_FICTICIAS)]
            urls.append((f"https://www.{dominio}/{cat}?page={i // len(CATEGORIAS_FICTICIAS) + 1}", f"{cat.capitalize()} - página {i // len(CATEGORIAS_FICTICIAS) + 1}"))
        if urls:
            db.add_urls_batch(p.id, urls)
        if verificados:
            for u in db.get_urls(p.id):
                ok = rnd.random() > 0.1
                muestras = [
                    {"nombre": f"Producto de ejemplo {rnd.randint(100, 999)}", "precio": round(rnd.uniform(3, 90), 2),
                     "url": f"{u.url.split('?')[0]}/item-{rnd.randint(1000, 9999)}"}
                    for _ in range(3)
                ] if ok else []
                db.update_url_validity(u.id, ok, "" if ok else "contenedor:0", json.dumps(muestras, ensure_ascii=False))

    tienda_id = None
    if con_tienda_local:
        from demo.tienda_demo import CATEGORIAS

        p = db.create_provider("Tienda Demo (local)", TIENDA_URL)
        script_path = os.path.join(PROJECT_ROOT, "demo", "script_tienda_demo.py")
        with open(script_path, encoding="utf-8") as f:
            script = f.read()
        seeds = [{"url": f"{TIENDA_URL}/c/{slug}", "title": titulo} for slug, titulo, *_ in CATEGORIAS]
        db.replace_seed_urls(p.id, seeds)
        db.update_provider(
            p.id, region="es", phase=Phase.DISCOVER, status=Status.IDLE,
            selectors_json=json.dumps(SELECTORES_TIENDA),
            crawl_state_json=json.dumps({"seed_categories": seeds, "completed_cat_idx": -1, "listing_pages": []}),
            scrape_script=script, scrape_script_name="script_tienda_demo.py", scrape_script_version=1,
        )
        tienda_id = p.id
    db._flush_log_buffer()
    return tienda_id


def _tienda_en_marcha() -> bool:
    import urllib.request
    try:
        urllib.request.urlopen(TIENDA_URL, timeout=1)
        return True
    except Exception:
        return False


def ejecutar_workers(provider_id: int):
    """Lanza los workers reales (los mismos que usa la API) contra la Tienda Demo."""
    if not _tienda_en_marcha():
        from demo.tienda_demo import crear_servidor
        srv = crear_servidor(port=TIENDA_PORT)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print(f"Tienda Demo arrancada en {TIENDA_URL}")
    env = os.environ.copy()
    # Sin pantalla: que el navegador vaya en headless aunque haya DISPLAY.
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    runner = os.path.join(PROJECT_ROOT, "api_runner.py")
    for modo, extra in (("discover", []), ("verify", ["--verify_mode", "headless"])):
        print(f"Ejecutando {modo}...", flush=True)
        t0 = time.time()
        subprocess.run([sys.executable, runner, "--mode", modo, "--provider_id", str(provider_id), *extra],
                       cwd=PROJECT_ROOT, env=env, check=False)
        print(f"{modo} terminado en {time.time() - t0:.0f} s", flush=True)


def main():
    ap = argparse.ArgumentParser(description="Prepara la base de datos del modo demo")
    ap.add_argument("--ejecutar", action="store_true", help="ejecutar descubrimiento y verificación reales")
    a = ap.parse_args()
    _reset_db()
    pid = sembrar()
    print(f"BD demo creada en {DEMO_DB}")
    if a.ejecutar and pid:
        ejecutar_workers(pid)
        import models.database as db
        c = db.get_url_counts(pid)
        print(f"Tienda Demo: {c}")


if __name__ == "__main__":
    main()
