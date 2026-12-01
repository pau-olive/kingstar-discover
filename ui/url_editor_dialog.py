"""Editable table of discovered URLs for a provider — with selection checkboxes."""
from __future__ import annotations

import json
import re

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from models import database as db
from models.provider import DiscoveredUrl, Provider


def _es_isbn(identificador: str) -> bool:
    s = str(identificador).strip().replace("-", "").replace(" ", "")
    if len(s) == 13 and s[:3] in ("978", "979") and s.isdigit():
        return True
    if len(s) == 10 and s[:9].isdigit() and (s[9].isdigit() or s[9].upper() == "X"):
        return True
    return False


def _isbn13_a_isbn10(isbn13: str) -> str | None:
    """Convierte ISBN-13 prefijo 978 a ISBN-10. Los 979 no tienen ISBN-10."""
    s = str(isbn13).strip().replace("-", "").replace(" ", "")
    if len(s) != 13 or not s.isdigit() or s[:3] != "978":
        return None
    base = s[3:12]
    total = sum((10 - i) * int(d) for i, d in enumerate(base))
    check = (11 - (total % 11)) % 11
    return base + ("X" if check == 10 else str(check))


def _extraer_primer_asin_html(html: str) -> str | None:
    """Extrae el ASIN del primer resultado de búsqueda de Amazon desde HTML estático.

    Estrategia: busca bloques con data-index ordenados numéricamente y coge el /dp/ASIN
    del bloque con el data-index más bajo que contenga un producto real.
    """
    # Buscar todos los bloques data-index con su posición en el HTML
    bloques = list(re.finditer(r'data-index="(\d+)"', html))
    if not bloques:
        # Fallback simple: primer /dp/ en el HTML
        m = re.search(r"/dp/([A-Z0-9]{10})", html)
        return m.group(1).upper() if m else None

    # Ordenar por índice numérico
    bloques_sorted = sorted(bloques, key=lambda m: int(m.group(1)))

    for match in bloques_sorted:
        idx = int(match.group(1))
        pos_inicio = match.start()
        # Encontrar el siguiente data-index para delimitar el bloque
        siguiente = None
        for other in bloques:
            if other.start() > pos_inicio:
                siguiente = other.start()
                break
        bloque_html = html[pos_inicio: siguiente] if siguiente else html[pos_inicio: pos_inicio + 4000]

        # Buscar /dp/ASIN en este bloque
        m = re.search(r"/dp/([A-Z0-9]{10})", bloque_html)
        if m:
            return m.group(1).upper()

    return None


def _ean_desde_sample(sample_json: str) -> str:
    """Extrae el EAN/ISBN del sample_json de una URL descubierta."""
    try:
        data = json.loads(sample_json) if sample_json else []
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            for key in ("ean", "EAN", "isbn", "ISBN", "barcode", "codigo_barras", "gtin"):
                val = str(item.get(key) or "").strip()
                if val and val.isdigit() and len(val) >= 8:
                    return val
    except Exception:
        pass
    return ""


class _AsinSearchWorker(QThread):
    """Hilo de búsqueda de ASIN en Amazon por EAN/ISBN."""
    result_ready = pyqtSignal(int, int, str)  # row, url_id, asin_or_error

    def __init__(self, row: int, url_id: int, ean: str, parent=None):
        super().__init__(parent)
        self.row = row
        self.url_id = url_id
        self.ean = ean

    def run(self):
        try:
            import urllib.request
            from urllib.parse import quote_plus
            ean = self.ean.strip().replace("-", "").replace(" ", "")

            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept-Language": "es-ES,es;q=0.9",
            }

            if _es_isbn(ean):
                isbn10 = None
                if len(ean) == 13:
                    isbn10 = _isbn13_a_isbn10(ean)  # None si 979
                elif len(ean) == 10:
                    isbn10 = ean
                if isbn10:
                    url = f"https://www.amazon.es/dp/{isbn10}"
                    req = urllib.request.Request(url, headers=headers)
                    try:
                        with urllib.request.urlopen(req, timeout=15) as resp:
                            final_url = resp.geturl()
                            m = re.search(r"/dp/([A-Z0-9]{10})", final_url, re.IGNORECASE)
                            if m:
                                self.result_ready.emit(self.row, self.url_id, m.group(1).upper())
                                return
                    except Exception:
                        pass
                    # El ISBN-10 es el ASIN si no redirige
                    self.result_ready.emit(self.row, self.url_id, isbn10.upper())
                    return
                # ISBN-979: buscar por ISBN-13 como EAN (cae al bloque de búsqueda por EAN)

            # EAN normal (o ISBN-979): buscar en /s?k=EAN
            search_url = f"https://www.amazon.es/s?k={quote_plus(ean)}"
            req = urllib.request.Request(search_url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    html = resp.read().decode("utf-8", errors="ignore")
            except Exception as e:
                self.result_ready.emit(self.row, f"✗ {e}")
                return

            # Extraer el primer ASIN del primer s-result-item con data-index
            # Buscamos el data-index más bajo que contenga un /dp/ ASIN
            asin = _extraer_primer_asin_html(html)
            if asin:
                self.result_ready.emit(self.row, self.url_id, asin)
            else:
                self.result_ready.emit(self.row, self.url_id, "✗ No encontrado")
        except Exception as e:
            self.result_ready.emit(self.row, self.url_id, f"✗ {e}")


class UrlEditorDialog(QDialog):
    """Full-screen dialog showing all discovered URLs with checkboxes, filters and actions."""

    def __init__(self, provider: Provider, parent=None):
        super().__init__(parent)
        self.provider = provider
        self._block_signals = False
        self._asin_workers: list[_AsinSearchWorker] = []
        self.setWindowTitle(f"URLs — {provider.domain}")
        self.setMinimumSize(950, 600)
        self.setStyleSheet("""
            QDialog { background: #1e1e2e; color: #e0e4f0; }
            QLabel  { color: #e0e4f0; }
            QTableWidget {
                background: #1a1b26; color: #e0e4f0; border: 1px solid #2a2b3d;
                gridline-color: #2a2b3d; font-size: 12px;
            }
            QTableWidget::item:selected { background: #2a2e48; }
            QHeaderView::section {
                background: #1e1e2e; color: #9aa5ce; border: none;
                padding: 4px 8px; font-weight: 600;
            }
            QComboBox {
                background: #232336; color: #e0e4f0; border: 1px solid #3b3d57;
                border-radius: 6px; padding: 4px 10px;
            }
            QCheckBox { color: #e0e4f0; spacing: 4px; }
            QCheckBox::indicator {
                width: 16px; height: 16px; border: 2px solid #3b3d57;
                border-radius: 3px; background: #1a1b26;
            }
            QCheckBox::indicator:checked {
                background: #7aa2f7; border-color: #7aa2f7;
            }
        """)

        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        # ── Top bar: filter + select all + counts ─────────────────────
        top = QHBoxLayout()
        top.addWidget(QLabel("Filtrar:"))
        self._filter = QComboBox()
        self._filter.addItems(["Todas", "Válidas", "Inválidas", "Pendientes", "Seleccionadas"])
        self._filter.currentIndexChanged.connect(self._reload)
        top.addWidget(self._filter)

        top.addSpacing(16)

        self._select_all_cb = QCheckBox("Seleccionar todas")
        self._select_all_cb.setStyleSheet("QCheckBox { color: #7aa2f7; font-weight: 600; }")
        self._select_all_cb.stateChanged.connect(self._on_select_all)
        top.addWidget(self._select_all_cb)

        top.addStretch()
        self._count_lbl = QLabel()
        self._count_lbl.setStyleSheet("color: #9aa5ce;")
        top.addWidget(self._count_lbl)
        layout.addLayout(top)

        # ── Table ─────────────────────────────────────────────────────
        self._table = QTableWidget()
        self._table.setColumnCount(7)
        self._table.setHorizontalHeaderLabels(["Sel.", "URL", "Descripción", "Estado", "Error", "EAN", "ASIN"])
        self._table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self._table.setColumnWidth(0, 40)
        self._table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self._table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self._table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self._table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self._table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self._table.horizontalHeader().setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        layout.addWidget(self._table)

        # ── Bottom buttons ────────────────────────────────────────────
        bottom = QHBoxLayout()

        sel_btn = QPushButton("Marcar selección")
        sel_btn.setToolTip("Marca como seleccionadas las filas resaltadas")
        sel_btn.setStyleSheet(self._btn_css("#7aa2f7", "#1e2a4f"))
        sel_btn.clicked.connect(lambda: self._set_selection_for_highlighted(True))
        bottom.addWidget(sel_btn)

        unsel_btn = QPushButton("Desmarcar selección")
        unsel_btn.setToolTip("Desmarca las filas resaltadas")
        unsel_btn.setStyleSheet(self._btn_css("#e0af68", "#2e2a1a"))
        unsel_btn.clicked.connect(lambda: self._set_selection_for_highlighted(False))
        bottom.addWidget(unsel_btn)

        bottom.addSpacing(16)

        del_btn = QPushButton("Eliminar seleccionadas")
        del_btn.setStyleSheet(self._btn_css("#f7768e", "#2e1520"))
        del_btn.clicked.connect(self._delete_selected)
        bottom.addWidget(del_btn)

        reverify_btn = QPushButton("Re-verificar seleccionadas")
        reverify_btn.setStyleSheet(self._btn_css("#9ece6a", "#1a2e1a"))
        reverify_btn.clicked.connect(self._reverify_selected)
        bottom.addWidget(reverify_btn)

        bottom.addStretch()

        close_btn = QPushButton("Cerrar")
        close_btn.setStyleSheet(self._btn_css("#9aa5ce", "#232336"))
        close_btn.clicked.connect(self.accept)
        bottom.addWidget(close_btn)

        layout.addLayout(bottom)

        self._reload()

    @staticmethod
    def _btn_css(fg: str, bg: str) -> str:
        return (
            f"QPushButton {{ background: {bg}; color: {fg}; border: 1px solid {fg}40; "
            f"border-radius: 6px; padding: 6px 16px; font-weight: 600; }}"
            f"QPushButton:hover {{ background: {fg}; color: #1a1b26; border-color: {fg}; }}"
        )

    def _reload(self):
        self._block_signals = True
        idx = self._filter.currentIndex()
        all_urls = db.get_urls(self.provider.id)

        if idx == 1:
            urls = [u for u in all_urls if u.is_valid is True]
        elif idx == 2:
            urls = [u for u in all_urls if u.is_valid is False]
        elif idx == 3:
            urls = [u for u in all_urls if u.is_valid is None]
        elif idx == 4:
            urls = [u for u in all_urls if u.selected]
        else:
            urls = all_urls

        self._table.setRowCount(len(urls))
        self._url_ids: list[int] = []
        self._checkboxes: list[QCheckBox] = []

        for row, u in enumerate(urls):
            self._url_ids.append(u.id)

            # Checkbox column
            cb = QCheckBox()
            cb.setChecked(u.selected)
            cb.stateChanged.connect(lambda state, uid=u.id: self._on_checkbox_toggled(uid, state))
            container = QWidget()
            lay = QHBoxLayout(container)
            lay.addWidget(cb)
            lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lay.setContentsMargins(0, 0, 0, 0)
            self._table.setCellWidget(row, 0, container)
            self._checkboxes.append(cb)

            # URL
            self._table.setItem(row, 1, QTableWidgetItem(u.url))
            # Description
            self._table.setItem(row, 2, QTableWidgetItem(u.description))

            # State
            if u.is_valid is True:
                state = QTableWidgetItem("✓ Válida")
                state.setForeground(QColor("#9ece6a"))
            elif u.is_valid is False:
                state = QTableWidgetItem("✗ Inválida")
                state.setForeground(QColor("#f7768e"))
            else:
                state = QTableWidgetItem("Pendiente")
                state.setForeground(QColor("#9aa5ce"))
            self._table.setItem(row, 3, state)

            # Error
            self._table.setItem(row, 4, QTableWidgetItem(u.error_msg or ""))

            # EAN column (extraído del sample_json)
            ean = _ean_desde_sample(u.sample_json)
            ean_item = QTableWidgetItem(ean)
            if ean:
                ean_item.setForeground(QColor("#e0af68"))
            self._table.setItem(row, 5, ean_item)

            # ASIN column: botón "Buscar ASIN" si hay EAN, sino texto vacío
            asin_widget = QWidget()
            asin_lay = QHBoxLayout(asin_widget)
            asin_lay.setContentsMargins(2, 2, 2, 2)
            asin_lay.setSpacing(4)
            self._asin_result_lbl = QLabel("")  # será sobreescrito por índice
            asin_result = QLabel("")
            asin_result.setStyleSheet("color: #9ece6a; font-weight: 600; font-size: 11px;")
            asin_result.setObjectName(f"asin_lbl_{row}")
            asin_lay.addWidget(asin_result)
            if ean:
                tipo = "ISBN" if _es_isbn(ean) else "EAN"
                btn = QPushButton(f"{tipo} → ASIN")
                btn.setFixedHeight(22)
                btn.setStyleSheet(
                    "QPushButton { background: #7aa2f720; color: #7aa2f7; border: 1px solid #7aa2f740; "
                    "border-radius: 4px; padding: 1px 8px; font-size: 11px; font-weight: 600; }"
                    "QPushButton:hover { background: #7aa2f7; color: #1a1b26; }"
                    "QPushButton:disabled { color: #555; border-color: #333; }"
                )
                btn.clicked.connect(lambda _, r=row, e=ean, lbl=asin_result, b=btn: self._buscar_asin(r, e, lbl, b))
                asin_lay.addWidget(btn)
            self._table.setCellWidget(row, 6, asin_widget)

        # Update counts
        counts = db.get_url_counts(self.provider.id)
        self._count_lbl.setText(
            f"Total: {counts['total']}  ·  sel. {counts['selected']}  ·  "
            f"✓ {counts['valid']}  ·  ✗ {counts['invalid']}  ·  … {counts['pending']}"
        )

        # Update "select all" checkbox state
        total = counts["total"]
        sel = counts["selected"]
        if total > 0 and sel == total:
            self._select_all_cb.setCheckState(Qt.CheckState.Checked)
        elif sel > 0:
            self._select_all_cb.setCheckState(Qt.CheckState.PartiallyChecked)
        else:
            self._select_all_cb.setCheckState(Qt.CheckState.Unchecked)

        self._block_signals = False

    def _on_checkbox_toggled(self, url_id: int, state: int):
        if self._block_signals:
            return
        db.toggle_url_selected(url_id, state == Qt.CheckState.Checked.value)
        # Update counts label without full reload
        counts = db.get_url_counts(self.provider.id)
        self._count_lbl.setText(
            f"Total: {counts['total']}  ·  sel. {counts['selected']}  ·  "
            f"✓ {counts['valid']}  ·  ✗ {counts['invalid']}  ·  … {counts['pending']}"
        )

    def _on_select_all(self, state: int):
        if self._block_signals:
            return
        checked = state == Qt.CheckState.Checked.value
        db.select_all_urls(self.provider.id, selected=checked)
        self._reload()

    def _set_selection_for_highlighted(self, selected: bool):
        """Mark/unmark the 'selected' flag for rows currently highlighted in the table."""
        rows = sorted({idx.row() for idx in self._table.selectedIndexes()})
        if not rows:
            QMessageBox.information(self, "Info", "Selecciona filas primero (Ctrl+clic o Shift+clic).")
            return
        ids = [self._url_ids[r] for r in rows if r < len(self._url_ids)]
        db.set_urls_selected_batch(ids, selected)
        self._reload()

    def _delete_selected(self):
        rows = sorted({idx.row() for idx in self._table.selectedIndexes()})
        if not rows:
            return
        ids = [self._url_ids[r] for r in rows if r < len(self._url_ids)]
        reply = QMessageBox.question(
            self, "Eliminar URLs",
            f"¿Eliminar {len(ids)} URL(s) seleccionadas?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            db.delete_urls_batch(ids)
            self._reload()

    def _reverify_selected(self):
        rows = sorted({idx.row() for idx in self._table.selectedIndexes()})
        if not rows:
            return
        ids = [self._url_ids[r] for r in rows if r < len(self._url_ids)]
        for uid in ids:
            db.update_url_validity(uid, is_valid=None, error_msg="")  # type: ignore[arg-type]
        self._reload()

    def _buscar_asin(self, row: int, ean: str, lbl: QLabel, btn: QPushButton):
        """Lanza la búsqueda de ASIN en background y muestra el resultado en la fila."""
        btn.setEnabled(False)
        btn.setText("Buscando…")
        lbl.setText("")
        url_id = self._url_ids[row] if row < len(self._url_ids) else -1
        worker = _AsinSearchWorker(row, url_id, ean, self)
        worker.result_ready.connect(self._on_asin_result)
        self._asin_workers.append(worker)
        worker.start()

    def _on_asin_result(self, row: int, url_id: int, result: str):
        """Recibe el ASIN, actualiza la URL en BD a amazon.es/dp/ASIN y muestra el resultado."""
        cell = self._table.cellWidget(row, 6)
        if not cell:
            return

        is_error = result.startswith("✗")

        # Actualizar el QLabel de resultado
        lbl = cell.findChild(QLabel)
        if lbl:
            if is_error:
                lbl.setStyleSheet("color: #f7768e; font-size: 11px; font-weight: 600;")
            else:
                lbl.setStyleSheet("color: #9ece6a; font-size: 11px; font-weight: 600;")
            lbl.setText(result)

        # Re-habilitar el botón
        btn = cell.findChild(QPushButton)
        if btn:
            btn.setEnabled(True)
            btn.setText("Volver a buscar")

        # Si encontramos ASIN, actualizar la URL en BD y en la tabla
        if not is_error and url_id >= 0:
            new_url = f"https://www.amazon.es/dp/{result}"
            try:
                db.update_url_url(url_id, new_url)
            except Exception:
                pass
            url_item = self._table.item(row, 1)
            if url_item:
                url_item.setText(new_url)
