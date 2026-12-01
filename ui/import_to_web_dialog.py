"""ImportToWebDialog — add providers directly to KingStarDiscover local DB.

Accepts a pasted list (one per line) and creates providers in state.db
so they are immediately visible in the main list, ready to start from Plan.
No discover flow required.
"""
from __future__ import annotations

import urllib.parse

from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from models import database as db
from ui.add_provider_dialog import detect_region_from_url


_PLACEHOLDER = """\
# Pega aquí la lista de proveedores, uno por línea.
# Formatos aceptados:
#   nombre | https://url.com | región
#   https://url.com
#   nombre | https://url.com
#
# Ejemplo:
#   Carrefour España | https://www.carrefour.es | ES
#   https://www.mediamarkt.es
#   Fnac | https://www.fnac.es
"""


def _extract_domain(url: str) -> str:
    try:
        return urllib.parse.urlparse(url).netloc.lstrip("www.")
    except Exception:
        return url


def _parse_entries(text: str) -> list[dict]:
    """Parse pasted list into [{"name", "url", "region"}]."""
    entries = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) >= 3:
            name, url, region = parts[0], parts[1], parts[2]
        elif len(parts) == 2:
            if parts[0].startswith("http"):
                url, name, region = parts[0], "", parts[1]
            else:
                name, url, region = parts[0], parts[1], ""
        else:
            url, name, region = parts[0], "", ""

        if not url.startswith("http"):
            continue
        if not name:
            name = _extract_domain(url)
        if not region:
            region = detect_region_from_url(url)
        entries.append({"name": name, "url": url, "region": region})
    return entries


class ImportToWebDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Añadir proveedores desde lista")
        self.setMinimumSize(600, 460)
        self.resize(720, 520)
        self.setSizeGripEnabled(True)
        self._setup_ui()

    def _setup_ui(self):
        lay = QVBoxLayout(self)
        lay.setSpacing(8)
        lay.setContentsMargins(12, 12, 12, 12)

        info = QLabel(
            "Pega la lista de proveedores (uno por línea). "
            "Se crearán directamente en KingStarDiscover, listos para empezar desde Plan."
        )
        info.setWordWrap(True)
        info.setStyleSheet("color: #9aa5ce; font-size: 12px;")
        lay.addWidget(info)

        self._input = QPlainTextEdit()
        self._input.setPlaceholderText(_PLACEHOLDER)
        self._input.setStyleSheet(
            "QPlainTextEdit { background: #1e1e2e; color: #c0caf5; "
            "font-family: Consolas, monospace; font-size: 12px; "
            "border: 1px solid #414868; border-radius: 6px; padding: 6px; }"
        )
        lay.addWidget(self._input, stretch=1)

        self._log = QPlainTextEdit()
        self._log.setReadOnly(True)
        self._log.setMaximumHeight(140)
        self._log.setStyleSheet(
            "QPlainTextEdit { background: #11111b; color: #9ece6a; "
            "font-family: Consolas, monospace; font-size: 11px; "
            "border: 1px solid #2a2b3d; border-radius: 6px; padding: 4px; }"
        )
        lay.addWidget(self._log)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self._btn_import = QPushButton("+ Añadir a KingStarDiscover")
        self._btn_import.setStyleSheet(
            "QPushButton { background: #7aa2f7; color: #1a1b26; border: none; "
            "border-radius: 8px; padding: 6px 18px; font-weight: 700; font-size: 13px; }"
            "QPushButton:hover { background: #89b8ff; }"
        )
        self._btn_import.clicked.connect(self._on_import_clicked)
        btn_row.addWidget(self._btn_import)

        btn_row.addStretch()

        btn_close = QPushButton("Cerrar")
        btn_close.setStyleSheet(
            "QPushButton { background: #2a2b3d; color: #c0caf5; border: 1px solid #414868; "
            "border-radius: 8px; padding: 6px 14px; font-weight: 600; }"
            "QPushButton:hover { background: #32344a; }"
        )
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)

        lay.addLayout(btn_row)

    def _log_line(self, msg: str):
        self._log.appendPlainText(msg)
        self._log.verticalScrollBar().setValue(self._log.verticalScrollBar().maximum())

    def _on_import_clicked(self):
        text = self._input.toPlainText().strip()
        if not text:
            QMessageBox.warning(self, "Sin datos", "Pega primero la lista de proveedores.")
            return

        entries = _parse_entries(text)
        if not entries:
            QMessageBox.warning(self, "Sin entradas válidas", "No se encontraron URLs válidas en el texto.")
            return

        self._log.clear()
        self._log_line(f"Procesando {len(entries)} entradas…")

        added = 0
        skipped = 0
        existing_domains = {p.domain for p in db.list_providers()}

        for e in entries:
            name = e["name"]
            url = e["url"]
            region = e["region"]
            domain = _extract_domain(url)

            if domain in existing_domains:
                self._log_line(f"  » Ya existe: {domain}")
                skipped += 1
                continue

            try:
                provider = db.create_provider(name, url)
                if region:
                    db.update_provider(provider.id, region=region)
                existing_domains.add(domain)
                self._log_line(f"  ✓ Añadido: {domain} ({region or 'sin región'})")
                added += 1
            except Exception as exc:
                self._log_line(f"  ✗ Error con {domain}: {exc}")
                skipped += 1

        self._log_line(f"\nListo: {added} añadidos, {skipped} omitidos.")

        if added > 0:
            QMessageBox.information(
                self,
                "Importación completada",
                f"✓ {added} proveedor(es) añadidos a KingStarDiscover.\n"
                f"{skipped} omitidos (ya existían o error).\n\n"
                "Recarga la lista o reinicia para verlos.",
            )
            self.accept()
        else:
            QMessageBox.warning(
                self,
                "Sin cambios",
                f"Todos los proveedores ya existían ({skipped} omitidos).",
            )
