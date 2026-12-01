"""Rutas del proyecto, siempre relativas a la raíz del repositorio."""
from __future__ import annotations

import os

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Biblioteca de scrapers por tienda (tier1..tier4 + _registry.json).
# Se puede apuntar a otra carpeta con KINGSTAR_SCRIPTS_DIR.
SCRIPTS_DIR = os.environ.get("KINGSTAR_SCRIPTS_DIR") or os.path.join(PROJECT_ROOT, "scripts")
