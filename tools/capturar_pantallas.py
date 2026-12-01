"""Genera las capturas de docs/screenshots/ a partir de la app REAL en modo demo.

    python -m demo.preparar --ejecutar      # datos de demo (workers reales)
    QT_QPA_PLATFORM=offscreen python tools/capturar_pantallas.py

Abre la ventana principal y algunos diálogos sin mostrarlos en pantalla
(plataforma Qt offscreen) y los guarda con QWidget.grab().
"""
from __future__ import annotations

import os
import sys

os.environ["KINGSTAR_DEMO"] = "1"
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from demo import activar_si_demo  # noqa: E402

activar_si_demo()

from PyQt6.QtCore import QTimer  # noqa: E402
from PyQt6.QtGui import QFont  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

import models.database as db  # noqa: E402
from ui.tema import aplicar_tema  # noqa: E402

SALIDA = os.path.join(ROOT, "docs", "screenshots")


def _pump(app, ms=600):
    loop_end = QTimer()
    loop_end.setSingleShot(True)
    loop_end.start(ms)
    while loop_end.isActive():
        app.processEvents()


def _guardar(widget, nombre, app):
    _pump(app)
    ruta = os.path.join(SALIDA, nombre)
    widget.grab().save(ruta)
    print("captura", os.path.relpath(ruta, ROOT))


def _asegurar_tienda():
    import threading
    import urllib.request

    from demo import TIENDA_PORT, TIENDA_URL
    try:
        urllib.request.urlopen(TIENDA_URL, timeout=1)
    except Exception:
        from demo.tienda_demo import crear_servidor
        srv = crear_servidor(port=TIENDA_PORT)
        threading.Thread(target=srv.serve_forever, daemon=True).start()


def main():
    _asegurar_tienda()
    db.init_db()
    if not db.list_providers(include_saved=True):
        from demo.preparar import sembrar
        sembrar()
    os.makedirs(SALIDA, exist_ok=True)

    app = QApplication(sys.argv)
    aplicar_tema(app)
    # En Linux no hay Segoe UI: usar una sans disponible para que se lea bien.
    app.setFont(QFont(os.environ.get("KINGSTAR_FONT", "Lato"), 10))

    from ui.main_window import MainWindow

    win = MainWindow()
    win.resize(1480, 940)
    win.show()
    _pump(app, 1500)
    _guardar(win, "panel-proveedores.png", app)

    # Mismo panel filtrado por fase "Finalizado": la Tienda Demo con su log real.
    idx = win._phase_combo.findText("Finalizado") if hasattr(win, "_phase_combo") else -1
    if idx >= 0:
        win._phase_combo.setCurrentIndex(idx)
        _guardar(win, "panel-finalizados.png", app)
        win._phase_combo.setCurrentIndex(0)

    tienda = next((p for p in db.list_providers() if p.url.startswith("http://127.0.0.1")), None)
    if tienda:
        from ui.url_editor_dialog import UrlEditorDialog
        dlg = UrlEditorDialog(tienda, parent=win)
        dlg.resize(1400, 820)
        dlg.show()
        _guardar(dlg, "urls-verificadas.png", app)
        dlg.close()

        from ui.script_creator_dialog import ScriptCreatorDialog
        dlg = ScriptCreatorDialog(tienda, parent=win)
        dlg.resize(1400, 860)
        dlg.show()
        _pump(app)
        # Prueba real del script contra la Tienda Demo (Playwright headless).
        dlg.spin_urls.setValue(2)
        dlg.btn_test.click()
        for _ in range(120):
            _pump(app, 500)
            if dlg.btn_test.isEnabled():
                break
        _guardar(dlg, "editor-script.png", app)
        dlg.close()

        from ui.export_dialog import ExportDialog
        dlg = ExportDialog(tienda, parent=win)
        dlg.show()
        _guardar(dlg, "exportar.png", app)
        dlg.close()

    win.close()
    capturar_web()


def capturar_web():
    """Tienda Demo y Swagger de la API REST, con Playwright/Chromium headless."""
    import subprocess
    import time
    import urllib.request

    from playwright.sync_api import sync_playwright

    from demo import TIENDA_URL

    port = os.environ.get("KINGSTAR_API_PORT", "7420")
    api = subprocess.Popen([sys.executable, os.path.join(ROOT, "api_server.py"), "--port", port],
                           cwd=ROOT, env=os.environ.copy(),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/v1/info", timeout=1)
                break
            except Exception:
                time.sleep(0.5)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(f"{TIENDA_URL}/c/auriculares?page=2")
            page.click("#accept-cookies")
            page.screenshot(path=os.path.join(SALIDA, "tienda-demo.png"))
            print("captura docs/screenshots/tienda-demo.png")
            page.goto(f"http://127.0.0.1:{port}/docs")
            page.wait_for_selector(".opblock", timeout=20000)
            page.screenshot(path=os.path.join(SALIDA, "api-swagger.png"), full_page=False)
            print("captura docs/screenshots/api-swagger.png")
            browser.close()
    finally:
        api.terminate()


if __name__ == "__main__":
    main()
