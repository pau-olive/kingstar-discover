"""KingStar Discover — Desktop app entry point."""
import sys
import os
import faulthandler
import traceback
from datetime import datetime

# Ensure the project root is on the path
sys.path.insert(0, os.path.dirname(__file__))

# ── Crash logging ─────────────────────────────────────────────────────────────
_log_dir = os.path.join(os.path.dirname(__file__), "logs")
os.makedirs(_log_dir, exist_ok=True)
_crash_log = os.path.join(_log_dir, f"crash_{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.log")
_crash_file = open(_crash_log, "w", encoding="utf-8", buffering=1)

# Redirect stdout/stderr to log (además de consola)
class _Tee:
    def __init__(self, *streams):
        self._streams = streams
    def write(self, data):
        for s in self._streams:
            try:
                s.write(data)
                s.flush()
            except Exception:
                pass
    def flush(self):
        for s in self._streams:
            try:
                s.flush()
            except Exception:
                pass
    def fileno(self):
        return self._streams[0].fileno()

sys.stdout = _Tee(sys.__stdout__, _crash_file)
sys.stderr = _Tee(sys.__stderr__, _crash_file)

# faulthandler vuelca el traceback en segfaults / SIGABRT (crashes nativos)
faulthandler.enable(file=_crash_file, all_threads=True)

# Captura excepciones Python no manejadas
def _excepthook(exc_type, exc_value, exc_tb):
    msg = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    print(f"\n[CRASH NO MANEJADO]\n{msg}", file=sys.__stderr__)
    _crash_file.write(f"\n[CRASH NO MANEJADO]\n{msg}\n")
    _crash_file.flush()
    sys.__excepthook__(exc_type, exc_value, exc_tb)

sys.excepthook = _excepthook
print(f"[LOG] Crash log activo: {_crash_log}")

# ── Playwright browser path for PyInstaller builds ────────────────────────
# When running as a bundled .exe, Playwright looks for browsers inside the
# temporary extraction folder which doesn't contain them. Point it to the
# system-installed browsers instead.
if not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
    _ms_pw = os.path.join(os.environ.get("LOCALAPPDATA", ""), "ms-playwright")
    if os.path.isdir(_ms_pw):
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = _ms_pw

from demo import activar_si_demo, es_demo

activar_si_demo()

from PyQt6.QtWidgets import QApplication

from models.database import init_db, repair_if_needed
from ui.main_window import MainWindow
from ui.tema import aplicar_tema


def main():
    repair_if_needed()
    init_db()
    if es_demo():
        import models.database as _db
        if not _db.list_providers(include_saved=True):
            from demo.preparar import sembrar
            sembrar()

    app = QApplication(sys.argv)
    aplicar_tema(app)

    window = MainWindow()
    window.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
