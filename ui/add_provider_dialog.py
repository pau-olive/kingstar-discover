"""Dialog to add a new provider."""
from __future__ import annotations

import re
from urllib.parse import urlparse

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QCompleter,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QVBoxLayout,
)

_TLD_TO_REGION = {
    "es": "es",
    "de": "de",
    "fr": "fr",
    "it": "it",
    "pt": "pt",
    "nl": "nl",
    "be": "be",
    "pl": "pl",
    "se": "se",
    "tr": "tr",
    "co.uk": "uk",
    "com.be": "be",
    "com.tr": "tr",
    "com": "com",
    "net": "com",
    "org": "com",
    "eu": "eu",
}

_REGION_FLAG = {
    "es":  "",
    "de":  "",
    "fr":  "",
    "it":  "",
    "pt":  "",
    "nl":  "",
    "be":  "",
    "pl":  "",
    "se":  "",
    "tr":  "",
    "uk":  "",
    "com": "",
    "eu":  "",
}

_KNOWN_REGIONS = sorted(set(_TLD_TO_REGION.values()))


def detect_region_from_url(url: str) -> str:
    """Extract region code from URL TLD. Returns '' if unknown."""
    try:
        netloc = urlparse(url.strip()).netloc.lower()
        host = netloc.replace("www.", "")
        # com.be / com.tr / co.uk style (two-part TLD)
        m = re.search(r"\.(com|co)\.([a-z]{2})$", host)
        if m:
            compound = f"{m.group(1)}.{m.group(2)}"
            return _TLD_TO_REGION.get(compound, m.group(2))
        # normal TLD
        tld = host.rsplit(".", 1)[-1] if "." in host else ""
        return _TLD_TO_REGION.get(tld, "")
    except Exception:
        return ""


class AddProviderDialog(QDialog):
    def __init__(self, parent=None, existing_regions: list[str] | None = None):
        super().__init__(parent)
        self.setWindowTitle("Añadir Proveedor")
        self.setMinimumWidth(480)
        self.setStyleSheet("""
            QDialog { background: #1e1e2e; color: #e0e4f0; }
            QLabel  { color: #e0e4f0; }
            QLineEdit {
                background: #232336; color: #e0e4f0; border: 1px solid #3b3d57;
                border-radius: 6px; padding: 6px 10px; font-size: 13px;
            }
            QLineEdit:focus { border-color: #7aa2f7; }
        """)

        all_regions = sorted(set(_KNOWN_REGIONS + (existing_regions or [])))

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        header = QLabel("Introduce la URL principal de la tienda (sin subcategorías)")
        header.setWordWrap(True)
        header.setStyleSheet("font-size: 13px; color: #9aa5ce;")
        layout.addWidget(header)

        form = QFormLayout()
        form.setSpacing(8)

        self._url_input = QLineEdit()
        self._url_input.setPlaceholderText("https://www.pccomponentes.com")
        self._url_input.textChanged.connect(self._on_url_changed)
        form.addRow("URL:", self._url_input)

        self._name_input = QLineEdit()
        self._name_input.setPlaceholderText("(se auto-completa del dominio)")
        form.addRow("Nombre:", self._name_input)

        self._region_input = QLineEdit()
        self._region_input.setPlaceholderText("es / de / fr / uk / com …")
        region_completer = QCompleter(all_regions, self)
        region_completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._region_input.setCompleter(region_completer)
        form.addRow("Región:", self._region_input)

        layout.addLayout(form)

        self._error_lbl = QLabel()
        self._error_lbl.setStyleSheet("color: #f7768e; font-size: 12px;")
        self._error_lbl.hide()
        layout.addWidget(self._error_lbl)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        buttons.setStyleSheet("""
            QPushButton {
                background: #7aa2f7; color: #1a1b26; border: none;
                border-radius: 6px; padding: 6px 20px; font-weight: 600;
            }
            QPushButton:hover { background: #89b8ff; }
        """)
        layout.addWidget(buttons)

    def _on_url_changed(self, text: str):
        try:
            parsed = urlparse(text.strip())
            if parsed.netloc:
                domain = parsed.netloc.replace("www.", "")
                if not self._name_input.text().strip() or self._name_input.property("auto_filled"):
                    self._name_input.setText(domain)
                    self._name_input.setProperty("auto_filled", True)
                # Auto-fill region if not manually changed
                if not self._region_input.text().strip() or self._region_input.property("auto_filled"):
                    region = detect_region_from_url(text.strip())
                    if region:
                        self._region_input.setText(region)
                        self._region_input.setProperty("auto_filled", True)
        except Exception:
            pass

    def _validate_and_accept(self):
        url = self._url_input.text().strip()
        if not url:
            self._show_error("La URL es obligatoria.")
            return

        if not url.startswith("http://") and not url.startswith("https://"):
            url = "https://" + url
            self._url_input.setText(url)

        parsed = urlparse(url)
        if not parsed.netloc or "." not in parsed.netloc:
            self._show_error("URL no válida. Ejemplo: https://www.pccomponentes.com")
            return

        name = self._name_input.text().strip()
        if not name:
            name = parsed.netloc.replace("www.", "")
            self._name_input.setText(name)

        self.accept()

    def _show_error(self, msg: str):
        self._error_lbl.setText(msg)
        self._error_lbl.show()

    def get_result(self) -> tuple[str, str, str]:
        """Return (url, name, region) after dialog accepted."""
        return (
            self._url_input.text().strip(),
            self._name_input.text().strip(),
            self._region_input.text().strip(),
        )
