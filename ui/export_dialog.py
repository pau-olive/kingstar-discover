"""Export dialog — download JSON file or upload to the Open Profit backend."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

from models import database as db
from models.provider import Phase, Provider
from workers.upload_worker import UploadWorker


APP_VERSION = "1.0.0"


def _build_export_payload(provider: Provider) -> dict:
    import json as _json
    all_urls = db.get_urls(provider.id)
    urls = [u for u in all_urls if u.selected]
    # Collect verified product samples from each valid URL, including EAN if present
    productos = []
    for u in urls:
        if u.is_valid:
            # Extract EAN from sample_json to pass it alongside each product
            ean_url = ""
            try:
                sample_data = _json.loads(u.sample_json) if u.sample_json else []
                items = sample_data if isinstance(sample_data, list) else [sample_data]
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    for key in ("ean", "EAN", "isbn", "ISBN", "barcode", "codigo_barras", "gtin"):
                        val = str(item.get(key) or "").strip()
                        if val and val.isdigit() and len(val) >= 8:
                            ean_url = val
                            break
                    if ean_url:
                        break
            except Exception:
                pass
            for p in (u.samples or []):
                if isinstance(p, dict) and p.get("nombre"):
                    producto = {**p, "proveedor": provider.domain}
                    # Inject EAN: prefer product-level EAN, fallback to URL-level EAN
                    if not producto.get("ean") and ean_url:
                        producto["ean"] = ean_url
                    productos.append(producto)
    return {
        # Correct format expected by /links/importar-descubrimiento
        "providers": [{
            "name": provider.domain,
            "url": provider.url,
            "selectors": provider.selectors,
            "pagination": provider.pagination,
            "urls": [{"url": u.url, "description": u.description} for u in urls],
        }],
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "app_version": APP_VERSION,
        # Extra fields used by UploadWorker (ignored by /links/importar-descubrimiento)
        "_domain": provider.domain,
        "_scrape_script": provider.scrape_script or "",
        "_normalize_json": provider.normalize_json or "{}",
        "_productos": productos,
    }


class ExportDialog(QDialog):
    def __init__(self, provider: Provider, parent=None):
        super().__init__(parent)
        self.provider = provider
        self._worker: UploadWorker | None = None
        self.setWindowTitle(f"Exportar — {provider.domain}")
        self.setMinimumWidth(520)
        self.setStyleSheet("""
            QDialog   { background: #1e1e2e; color: #e0e4f0; }
            QLabel    { color: #e0e4f0; }
            QLineEdit {
                background: #232336; color: #e0e4f0; border: 1px solid #3b3d57;
                border-radius: 6px; padding: 6px 10px;
            }
            QLineEdit:focus { border-color: #7aa2f7; }
        """)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        # ── Summary ───────────────────────────────────────────────────
        counts = db.get_url_counts(provider.id)
        summary = QLabel(
            f"<b>{provider.domain}</b> — {counts['selected']} URLs seleccionadas de {counts['total']} "
            f"(✓ {counts['valid']}  ✗ {counts['invalid']}  … {counts['pending']})"
        )
        summary.setStyleSheet("font-size: 13px;")
        summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(summary)

        # ── Download section ──────────────────────────────────────────
        dl_btn = QPushButton("Descargar archivo JSON")
        dl_btn.setStyleSheet(self._btn_css("#9ece6a", "#1a2e1a"))
        dl_btn.setFixedHeight(36)
        dl_btn.clicked.connect(self._download)
        layout.addWidget(dl_btn)

        # ── Separator ─────────────────────────────────────────────────
        sep = QLabel("─── o subir directamente a Open Profit ───")
        sep.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sep.setStyleSheet("color: #565876; font-size: 12px; margin: 6px 0;")
        layout.addWidget(sep)

        # ── Upload section ────────────────────────────────────────────
        form = QFormLayout()
        form.setSpacing(6)

        self._backend_url = QLineEdit(db.get_setting("backend_url", "http://localhost:8000"))
        form.addRow("Backend URL:", self._backend_url)

        self._user_input = QLineEdit()
        self._user_input.setPlaceholderText("email")
        form.addRow("Usuario:", self._user_input)

        self._pass_input = QLineEdit()
        self._pass_input.setPlaceholderText("contraseña")
        self._pass_input.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("Contraseña:", self._pass_input)

        layout.addLayout(form)

        self._upload_btn = QPushButton("Subir a Open Profit")
        self._upload_btn.setStyleSheet(self._btn_css("#7aa2f7", "#1e2a4f"))
        self._upload_btn.setFixedHeight(36)
        self._upload_btn.clicked.connect(self._upload)
        layout.addWidget(self._upload_btn)

        self._progress = QProgressBar()
        self._progress.setFixedHeight(8)
        self._progress.setTextVisible(False)
        self._progress.setStyleSheet("""
            QProgressBar { background: #2a2b3d; border-radius: 4px; }
            QProgressBar::chunk { background: #7aa2f7; border-radius: 4px; }
        """)
        self._progress.hide()
        layout.addWidget(self._progress)

        self._status_lbl = QLabel()
        self._status_lbl.setStyleSheet("color: #9aa5ce; font-size: 12px;")
        self._status_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._status_lbl.hide()
        layout.addWidget(self._status_lbl)

    @staticmethod
    def _btn_css(fg: str, bg: str) -> str:
        return (
            f"QPushButton {{ background: {bg}; color: {fg}; border: 1px solid {fg}40; "
            f"border-radius: 6px; padding: 6px 16px; font-weight: 600; font-size: 13px; }}"
            f"QPushButton:hover {{ background: {fg}; color: #1a1b26; border-color: {fg}; }}"
        )

    def _download(self):
        payload = _build_export_payload(self.provider)
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Guardar archivo de proveedor",
            f"{self.provider.domain}_discovery.json",
            "JSON Files (*.json)",
        )
        if not path:
            return
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

        db.update_provider(self.provider.id, phase=Phase.EXPORTED)
        QMessageBox.information(self, "Exportado", f"Archivo guardado en:\n{path}")

    def _upload(self):
        backend_url = self._backend_url.text().strip().rstrip("/")
        user = self._user_input.text().strip()
        password = self._pass_input.text().strip()

        if not backend_url:
            QMessageBox.warning(self, "Error", "Introduce la URL del backend.")
            return
        if not user or not password:
            QMessageBox.warning(self, "Error", "Introduce usuario y contraseña.")
            return

        db.set_setting("backend_url", backend_url)
        payload = _build_export_payload(self.provider)

        self._upload_btn.setEnabled(False)
        self._progress.show()
        self._progress.setMaximum(0)
        self._status_lbl.setText("Conectando con Open Profit...")
        self._status_lbl.show()

        self._worker = UploadWorker(backend_url, user, password, payload, self.provider.id)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished_ok.connect(self._on_upload_ok)
        self._worker.error.connect(self._on_upload_error)
        self._worker.start()

    def _on_progress(self, msg: str):
        self._status_lbl.setText(msg)

    def _on_upload_ok(self, result: dict):
        self._progress.setMaximum(1)
        self._progress.setValue(1)
        self._upload_btn.setEnabled(True)
        imported = result.get("imported", 0)
        dupes = result.get("duplicates", 0)
        self._status_lbl.setText(
            f"✓ Subida completada — {imported} URLs importadas, {dupes} duplicadas ignoradas"
        )
        self._status_lbl.setStyleSheet("color: #9ece6a; font-size: 12px;")
        db.update_provider(self.provider.id, phase=Phase.EXPORTED)

    def _on_upload_error(self, msg: str):
        self._progress.hide()
        self._upload_btn.setEnabled(True)
        self._status_lbl.setText(f"✗ {msg}")
        self._status_lbl.setStyleSheet("color: #f38ba8; font-size: 12px;")
