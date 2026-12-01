"""Modo demo de KingStar Discover.

Con ``KINGSTAR_DEMO=1`` la app usa una base de datos y unos perfiles de
navegador propios dentro de ``demo_data/`` (ignorada por git), nunca los
datos reales. Debe llamarse antes de importar ``models.database``.
"""
from __future__ import annotations

import os

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEMO_DIR = os.path.join(PROJECT_ROOT, "demo_data")
DEMO_DB = os.path.join(DEMO_DIR, "demo.db")
TIENDA_PORT = int(os.environ.get("KINGSTAR_DEMO_PORT", "8777"))
TIENDA_URL = f"http://127.0.0.1:{TIENDA_PORT}"


def es_demo() -> bool:
    return os.environ.get("KINGSTAR_DEMO", "").strip().lower() in {"1", "true", "si", "yes"}


def activar_si_demo() -> bool:
    """Si el modo demo está activo, redirige BD y perfiles a demo_data/."""
    if not es_demo():
        return False
    os.makedirs(DEMO_DIR, exist_ok=True)
    os.environ.setdefault("KINGSTAR_DB_PATH", DEMO_DB)
    os.environ.setdefault("KINGSTAR_PROFILE_DIR", os.path.join(DEMO_DIR, "perfiles"))
    # La Tienda Demo no tiene antibots: basta el Chromium de Playwright, sin
    # lanzar el Chrome del sistema ni crear perfiles persistentes.
    os.environ.setdefault("KINGSTAR_BROWSER", "chromium")
    # En demo no se publica nada: sin backend de Open Profit.
    os.environ["KS_DISCOVER_SERVER_URL"] = ""
    return True
