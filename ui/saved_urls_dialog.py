"""Dialog showing providers that have been 'parked' (saved for later)."""
from __future__ import annotations

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from models import database as db
from models.provider import Provider, PHASE_LABELS, PHASE_COLORS


class SavedProvidersDialog(QDialog):
    """Shows parked providers. User can restore them back to the main list."""

    provider_restored = pyqtSignal(int)  # provider_id

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Guardados para después")
        self.setMinimumSize(660, 480)
        self.setStyleSheet(
            "QDialog { background: #181825; color: #e0e4f0; }"
            "QScrollArea { background: transparent; border: none; }"
            "QPushButton { border-radius: 6px; padding: 5px 14px; "
            "font-weight: 600; font-size: 12px; }"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        hdr = QHBoxLayout()
        title_lbl = QLabel("Guardados para después")
        title_lbl.setFont(QFont("Segoe UI", 14, QFont.Weight.Bold))
        title_lbl.setStyleSheet("color: #e0af68;")
        hdr.addWidget(title_lbl)
        hdr.addStretch()
        self._count_lbl = QLabel()
        self._count_lbl.setStyleSheet("color: #9aa5ce; font-size: 11px;")
        hdr.addWidget(self._count_lbl)
        root.addLayout(hdr)

        info = QLabel(
            "Estos proveedores están aparcados — no aparecen en la lista principal. "
            "Pulsa «Restaurar» para volver a añadirlos."
        )
        info.setStyleSheet("color: #6b6e8a; font-size: 11px;")
        info.setWordWrap(True)
        root.addWidget(info)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self._list_container = QWidget()
        self._list_layout = QVBoxLayout(self._list_container)
        self._list_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._list_layout.setSpacing(6)
        scroll.setWidget(self._list_container)
        root.addWidget(scroll, stretch=1)

        btm = QHBoxLayout()
        btm.addStretch()
        close_btn = QPushButton("Cerrar")
        close_btn.setStyleSheet(
            "QPushButton { background: #2a2b3d; color: #9aa5ce; border: 1px solid #414868; }"
            "QPushButton:hover { color: #e0e4f0; }"
        )
        close_btn.clicked.connect(self.accept)
        btm.addWidget(close_btn)
        root.addLayout(btm)

        self._reload()

    def _reload(self):
        while self._list_layout.count():
            item = self._list_layout.takeAt(0)
            if item and item.widget():
                item.widget().deleteLater()

        providers = db.list_saved_providers()
        self._count_lbl.setText(f"{len(providers)} guardado{'s' if len(providers) != 1 else ''}")

        if not providers:
            empty = QLabel("No hay ningún proveedor guardado.")
            empty.setStyleSheet("color: #565876; font-size: 13px; padding: 30px;")
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._list_layout.addWidget(empty)
            return

        counts = db.get_all_url_counts()
        for p in providers:
            c = counts.get(p.id, {})
            row = _SavedProviderRow(p, c, on_restore=self._on_restore)
            self._list_layout.addWidget(row)

    def _on_restore(self, provider_id: int):
        db.set_provider_saved(provider_id, False)
        self.provider_restored.emit(provider_id)
        self._reload()


class _SavedProviderRow(QWidget):
    def __init__(self, provider: Provider, counts: dict, on_restore, parent=None):
        super().__init__(parent)
        self.provider = provider
        self._on_restore_cb = on_restore

        self.setStyleSheet(
            "QWidget { background: #1e1f2e; border: 1px solid #2a2b3d; border-radius: 8px; }"
        )

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(10)

        # Phase color dot
        color = PHASE_COLORS.get(provider.phase, "#888")
        dot = QLabel("●")
        dot.setStyleSheet(f"color: {color}; font-size: 14px; border: none;")
        dot.setFixedWidth(16)
        lay.addWidget(dot)

        # Info column
        info = QVBoxLayout()
        info.setSpacing(2)

        name_lbl = QLabel(provider.domain)
        name_lbl.setStyleSheet("color: #e0e4f0; font-weight: 700; font-size: 12px; border: none;")
        info.addWidget(name_lbl)

        url_lbl = QLabel(provider.url[:80] + ("…" if len(provider.url) > 80 else ""))
        url_lbl.setStyleSheet("color: #565876; font-size: 10px; border: none;")
        url_lbl.setToolTip(provider.url)
        info.addWidget(url_lbl)

        # Phase + URL count
        phase_label = PHASE_LABELS.get(provider.phase, provider.phase.value)
        total = counts.get("total", 0)
        url_text = f"{total} URLs" if total else "Sin URLs"
        detail_lbl = QLabel(f"Fase: {phase_label}  ·  {url_text}")
        detail_lbl.setStyleSheet(f"color: {color}; font-size: 10px; border: none;")
        info.addWidget(detail_lbl)

        if provider.region:
            region_lbl = QLabel(provider.region.upper())
            region_lbl.setStyleSheet(
                "color: #7aa2f7; background: #7aa2f715; border: 1px solid #7aa2f730; "
                "border-radius: 3px; padding: 0 5px; font-size: 10px; font-weight: 600;"
            )
            info.addWidget(region_lbl)

        info_w = QWidget()
        info_w.setStyleSheet("border: none; background: transparent;")
        info_w.setLayout(info)
        lay.addWidget(info_w, stretch=1)

        # Restore button
        restore_btn = QPushButton("↩ Restaurar")
        restore_btn.setStyleSheet(
            "QPushButton { background: #1a3a1a; color: #9ece6a; border: 1px solid #9ece6a44; "
            "border-radius: 6px; padding: 5px 14px; font-weight: 600; font-size: 11px; }"
            "QPushButton:hover { background: #9ece6a; color: #1a1b26; }"
        )
        restore_btn.clicked.connect(lambda: self._on_restore_cb(provider.id))
        lay.addWidget(restore_btn)
