import asyncio
import json

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QTextCursor
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QSplitter, QWidget,
    QLabel, QPlainTextEdit, QPushButton, QSpinBox, QTableWidget,
    QTableWidgetItem, QHeaderView, QMessageBox
)

import models.database as db
from models.provider import Provider, Phase
from utils.scrape_runner import run_script_function
from utils.normalize import apply_normalize_rules


class _ScriptTestWorker(QThread):
    """Runs extract_products(page) against one URL using Playwright in a background thread."""
    log_line    = pyqtSignal(str)
    products_ready = pyqtSignal(list)   # list[dict]
    url_done    = pyqtSignal(int)       # exit code: 0=ok, 1=error

    def __init__(self, script_code: str, url: str, parent=None):
        super().__init__(parent)
        self.script_code = script_code
        self.url = url

    def run(self):
        try:
            asyncio.run(self._run_async())
        except Exception as exc:
            self.log_line.emit(f"Error fatal: {exc}\n")
            self.url_done.emit(1)

    async def _run_async(self):
        from playwright.async_api import async_playwright
        try:
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(
                    headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-setuid-sandbox"],
                )
                context = await browser.new_context(locale="es-ES", timezone_id="Europe/Madrid")
                page = await context.new_page()

                self.log_line.emit(f"Cargando {self.url} ...\n")
                resp = await page.goto(self.url, wait_until="domcontentloaded", timeout=30_000)

                if resp and resp.status >= 400:
                    self.log_line.emit(f"✗ HTTP {resp.status}\n")
                    self.url_done.emit(1)
                    await browser.close()
                    return

                await page.wait_for_timeout(2000)

                self.log_line.emit("Ejecutando extract_products(page) ...\n")
                products = await run_script_function(self.script_code, "extract_products", page)
                products = [p for p in (products or []) if isinstance(p, dict)]
                self.log_line.emit(f"-> {len(products)} productos encontrados\n")
                self.products_ready.emit(products)
                self.url_done.emit(0)
                await browser.close()
        except Exception as exc:
            self.log_line.emit(f"Error: {exc}\n")
            self.url_done.emit(1)


class _CodeEditor(QPlainTextEdit):
    """QPlainTextEdit with Tab/Shift+Tab block indentation."""

    _INDENT = "    "  # 4 spaces

    def keyPressEvent(self, event):
        from PyQt6.QtCore import Qt
        if event.key() == Qt.Key.Key_Tab:
            self._indent_selection()
            return
        if event.key() == Qt.Key.Key_Backtab:  # Shift+Tab
            self._unindent_selection()
            return
        super().keyPressEvent(event)

    def _indent_selection(self):
        cursor = self.textCursor()
        if not cursor.hasSelection():
            cursor.insertText(self._INDENT)
            return
        start, end = sorted([cursor.selectionStart(), cursor.selectionEnd()])
        cursor.setPosition(start)
        cursor.movePosition(cursor.MoveOperation.StartOfBlock)
        cursor.beginEditBlock()
        while cursor.position() <= end:
            cursor.movePosition(cursor.MoveOperation.StartOfBlock)
            cursor.insertText(self._INDENT)
            end += len(self._INDENT)
            if not cursor.movePosition(cursor.MoveOperation.NextBlock):
                break
        cursor.endEditBlock()

    def _unindent_selection(self):
        cursor = self.textCursor()
        start = cursor.selectionStart() if cursor.hasSelection() else cursor.position()
        end   = cursor.selectionEnd()   if cursor.hasSelection() else cursor.position()
        cursor.setPosition(start)
        cursor.movePosition(cursor.MoveOperation.StartOfBlock)
        cursor.beginEditBlock()
        while cursor.position() <= end:
            cursor.movePosition(cursor.MoveOperation.StartOfBlock)
            cursor.movePosition(cursor.MoveOperation.EndOfBlock, cursor.MoveMode.KeepAnchor)
            line = cursor.selectedText()
            removed = 0
            if line and line[0] == "\t":
                removed = 1
            elif line and line[0] == " ":
                removed = 1
            if removed:
                cursor.movePosition(cursor.MoveOperation.StartOfBlock)
                for _ in range(removed):
                    cursor.deleteChar()
                end -= removed
            if not cursor.movePosition(cursor.MoveOperation.NextBlock):
                break
        cursor.endEditBlock()



class _AIContextDialog(QDialog):
    """Modal dialog that shows the AI context markdown and offers copy/save."""

    def __init__(self, content: str, domain: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Contexto IA — {domain}")
        self.setMinimumSize(900, 700)
        self.resize(1100, 800)
        self.setSizeGripEnabled(True)
        self._content = content
        self._setup_ui(content, domain)

    def _setup_ui(self, content: str, domain: str):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        lbl = QLabel("Copia este texto y pásalo a Claude Code:")
        lbl.setStyleSheet("font-weight: bold; font-size: 13px; color: #7aa2f7; padding-bottom: 4px;")
        layout.addWidget(lbl)

        self._text_edit = QPlainTextEdit()
        self._text_edit.setReadOnly(True)
        self._text_edit.setPlainText(content)
        self._text_edit.setStyleSheet(
            "background: #1e1e2e; color: #c0caf5;"
            " font-family: Consolas, monospace; font-size: 11px;"
            " border: 1px solid #2a2b3d;"
        )
        layout.addWidget(self._text_edit, stretch=1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self._btn_copy = QPushButton("Copiar al portapapeles")
        self._btn_copy.setStyleSheet(
            "background:#7aa2f7; color:#1a1b26; font-weight:bold; padding:6px 16px; border-radius:5px;"
        )
        self._btn_copy.clicked.connect(self._copy_to_clipboard)
        btn_row.addWidget(self._btn_copy)

        btn_save = QPushButton("Guardar .md")
        btn_save.setStyleSheet(
            "background:#9ece6a; color:#1a1b26; font-weight:bold; padding:6px 16px; border-radius:5px;"
        )
        btn_save.clicked.connect(lambda: self._save_md(domain))
        btn_row.addWidget(btn_save)

        btn_row.addStretch()

        btn_close = QPushButton("✓ Cerrar")
        btn_close.setStyleSheet(
            "background:#565f89; color:#c0caf5; font-weight:bold; padding:6px 16px; border-radius:5px;"
        )
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)

        layout.addLayout(btn_row)

        # Atajos de teclado globales en el diálogo
        from PyQt6.QtGui import QKeySequence, QShortcut
        QShortcut(QKeySequence("Ctrl+C"), self).activated.connect(self._copy_to_clipboard)
        QShortcut(QKeySequence("Ctrl+A"), self).activated.connect(
            lambda: (self._text_edit.setFocus(), self._text_edit.selectAll())
        )

    def _copy_to_clipboard(self):
        from PyQt6.QtWidgets import QApplication
        from PyQt6.QtCore import QTimer
        import subprocess
        import sys

        copied = False

        if sys.platform == "win32":
            # Windows: usar el comando 'clip' que viene integrado
            try:
                proc = subprocess.Popen(
                    ["clip"], stdin=subprocess.PIPE, shell=False
                )
                proc.communicate(self._content.encode("utf-16"))
                copied = True
            except Exception:
                pass
        else:
            # Linux: xclip o wl-copy
            for cmd in (["xclip", "-selection", "clipboard"], ["wl-copy"]):
                try:
                    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
                    proc.communicate(self._content.encode("utf-8"))
                    copied = True
                    break
                except FileNotFoundError:
                    continue
                except Exception:
                    continue

        # Fallback Qt (funciona en algunos entornos)
        if not copied:
            try:
                QApplication.clipboard().setText(self._content)
            except Exception:
                pass

        self._btn_copy.setText("✓ Copiado!")
        QTimer.singleShot(2000, lambda: self._btn_copy.setText("Copiar al portapapeles"))

    def _save_md(self, domain: str):
        import os
        from datetime import datetime
        from PyQt6.QtWidgets import QMessageBox
        out_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "prompts_ia",
        )
        os.makedirs(out_dir, exist_ok=True)
        domain_slug = domain.replace(".", "_")
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"{domain_slug}_{ts}.md"
        path = os.path.join(out_dir, filename)
        with open(path, "w", encoding="utf-8") as f:
            f.write(self._content)
        QMessageBox.information(self, "Guardado", f"Archivo guardado en:\nprompts_ia/{filename}\n\n{path}")


class ScriptCreatorDialog(QDialog):
    def __init__(self, provider: Provider, parent=None, auto_mode: bool = False):
        super().__init__(parent)
        self.provider = provider
        self._auto_mode = auto_mode
        self._urls_to_test: list[str] = []
        self._current_url_index = 0
        self._current_worker: _ScriptTestWorker | None = None
        self.setWindowTitle(f"Creación de Script Python - {provider.domain}")
        self.setMinimumSize(900, 600)
        self.resize(1280, 820)
        self.setSizeGripEnabled(True)
        self._setup_ui()
        self._load_data()

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        splitter = QSplitter(Qt.Orientation.Horizontal)

        # ── Panel Izquierdo: Selectores ───────────────────────────────
        left_panel = QWidget()
        left_panel.setMinimumWidth(260)
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 6, 0)
        left_layout.setSpacing(6)

        sel_title = QLabel("Selectores del proveedor")
        sel_title.setStyleSheet("font-weight: bold; font-size: 13px; color: #7aa2f7; padding-bottom: 4px;")
        left_layout.addWidget(sel_title)

        self.selectors_table = QTableWidget()
        self.selectors_table.setColumnCount(2)
        self.selectors_table.setHorizontalHeaderLabels(["Campo", "Selector CSS"])
        self.selectors_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.selectors_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.selectors_table.verticalHeader().setVisible(False)
        self.selectors_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.selectors_table.setStyleSheet(
            "QTableWidget { background:#1e1e2e; color:#a9b1d6; border:1px solid #2a2b3d; font-family:Consolas,monospace; font-size:11px; }"
            "QHeaderView::section { background:#2a2b3d; color:#7aa2f7; font-weight:bold; padding:4px; border:none; }"
            "QTableWidget::item { padding:3px 6px; border-bottom:1px solid #2a2b3d; }"
        )
        left_layout.addWidget(self.selectors_table, stretch=1)

        fmt_title = QLabel("Formato requerido del script")
        fmt_title.setStyleSheet("font-weight: bold; font-size: 12px; color: #e0af68; margin-top: 8px; padding-bottom: 2px;")
        left_layout.addWidget(fmt_title)

        _FMT = (
            "# ══════════════════════════════════════════\n"
            "#  FORMATO — Base de datos Open Profit\n"
            "# ══════════════════════════════════════════\n"
            "#\n"
            "# extract_products(page) → list[dict]\n"
            "#\n"
            "# Cada dict DEBE tener exactamente:\n"
            "#\n"
            "#   'nombre'  str  OBLIGATORIO\n"
            "#             Nombre del producto.\n"
            "#\n"
            "#   'precio'  str  OBLIGATORIO\n"
            "#             Precio como texto.\n"
            "#             Ej: '29.99'  '29,99 €'\n"
            "#             Se convierte a float en DB.\n"
            "#\n"
            "#   'imagen'  str  OBLIGATORIO\n"
            "#             URL absoluta de la imagen.\n"
            "#\n"
            "#   'url'     str  OBLIGATORIO  ★ CLAVE ÚNICA\n"
            "#             URL del producto en el proveedor.\n"
            "#             Detecta duplicados en DB.\n"
            "#\n"
            "#   'ean'     str  OPCIONAL  ★ MUY RECOMENDADO\n"
            "#             EAN-13 / ISBN-13 / GTIN del producto.\n"
            "#             Permite buscar en Amazon por código\n"
            "#             exacto (mucho más preciso que por nombre).\n"
            "#             Si está en la página, EXTRÁELO.\n"
            "#             Busca en: JSON-LD gtin13/isbn/identifier,\n"
            "#             atributo data-ean, span itemprop=gtin13,\n"
            "#             o tabla de especificaciones 'EAN:'.\n"
            "#\n"
            "#   'asin'    str  OPCIONAL  ★★ MUY RECOMENDADO\n"
            "#             ASIN de Amazon (10 chars, ej: B0CXXXXX).\n"
            "#             Si la página tiene un enlace a Amazon\n"
            "#             (p.ej. 'Ver en Amazon' → /dp/B0CXXXXX),\n"
            "#             extrae el ASIN — permite ir directo a la\n"
            "#             ficha de Amazon sin búsqueda.\n"
            "#             Busca: href con /dp/ASIN10, data-asin,\n"
            "#             o cualquier link amazon.*/dp/XXXXXXXXXX.\n"
            "#\n"
            "# ──────────────────────────────────────────\n"
            "# EJEMPLO:\n"
            "#\n"
            "# return [{\n"
            "#     'nombre': 'Producto X',\n"
            "#     'precio': '29,99 €',\n"
            "#     'imagen': 'https://web.com/img.jpg',\n"
            "#     'url':    'https://web.com/producto-x',\n"
            "#     'ean':    '8411042123456',  # si está disponible\n"
            "#     'asin':   'B0CXXXXX12',    # si hay link a Amazon\n"
            "# }]\n"
            "#\n"
            "# ──────────────────────────────────────────\n"
            "# REGLAS:\n"
            "# • NO cerrar page ni el browser\n"
            "# • Puede ser sync o async\n"
            "# • [] o None = URL sin productos\n"
        )
        self.selectors_view = QPlainTextEdit()
        self.selectors_view.setReadOnly(True)
        self.selectors_view.setPlainText(_FMT)
        self.selectors_view.setStyleSheet(
            "background:#11111b; color:#e0af68; font-family:Consolas,monospace;"
            " font-size:10px; border:1px solid #2a2b3d;"
        )
        left_layout.addWidget(self.selectors_view, stretch=1)

        self.status_lbl = QLabel("Estado: ○ Esperando prueba")
        self.status_lbl.setStyleSheet("font-size: 13px; font-weight: bold; margin-top: 8px; color: #9aa5ce;")
        self.status_lbl.setWordWrap(True)
        left_layout.addWidget(self.status_lbl)

        splitter.addWidget(left_panel)

        # ── Panel Derecho: Editores + controles + resultados ──────────
        right_panel = QSplitter(Qt.Orientation.Vertical)

        editors_w = QWidget()
        editors_l = QVBoxLayout(editors_w)
        editors_l.setContentsMargins(0, 0, 0, 0)
        editors_l.setSpacing(4)

        editors_l.addWidget(QLabel("<b>Script Python</b> — debe definir <code>async def extract_products(page)</code>"))
        self.script_edit = _CodeEditor()
        self.script_edit.setStyleSheet("background: #1e1e2e; color: #c0caf5; font-family: Consolas, monospace; font-size: 12px;")
        editors_l.addWidget(self.script_edit, stretch=2)

        editors_l.addWidget(QLabel("<b>normalize_json</b> — reglas de limpieza de campos"))
        self.normalize_edit = _CodeEditor()
        self.normalize_edit.setStyleSheet("background: #1e1e2e; color: #c0caf5; font-family: Consolas, monospace; font-size: 12px;")
        editors_l.addWidget(self.normalize_edit, stretch=1)

        # Controles
        ctrl_layout = QHBoxLayout()
        ctrl_layout.setSpacing(8)

        ctrl_layout.addWidget(QLabel("URLs a probar:"))
        self.spin_urls = QSpinBox()
        self.spin_urls.setMinimum(1)
        self.spin_urls.setMaximum(50)
        self.spin_urls.setValue(1)
        self.spin_urls.setFixedWidth(70)
        self.spin_urls.setToolTip("Número de URLs del proveedor contra las que ejecutar el script (1–50)")
        ctrl_layout.addWidget(self.spin_urls)

        self.btn_test = QPushButton("▶ Probar Script")
        self.btn_test.setStyleSheet("background:#7aa2f7; color:#1a1b26; font-weight:bold; padding:6px 16px; border-radius:5px;")
        self.btn_test.setToolTip("Ejecuta extract_products(page) contra las URLs seleccionadas usando Playwright headless")
        self.btn_test.clicked.connect(self._on_test_clicked)
        ctrl_layout.addWidget(self.btn_test)

        ctrl_layout.addStretch()

        self.btn_ai = QPushButton("Generar contexto para IA")
        self.btn_ai.setStyleSheet("background:#bb9af7; color:#1a1b26; font-weight:bold; padding:6px 16px; border-radius:5px;")
        self.btn_ai.setToolTip("Genera un archivo .md con todo el contexto para que Claude Code escriba el script")
        self.btn_ai.clicked.connect(self._on_generate_ai_context)
        ctrl_layout.addWidget(self.btn_ai)

        self.btn_csv = QPushButton("Descargar CSV")
        self.btn_csv.setStyleSheet("background:#e0af68; color:#1a1b26; font-weight:bold; padding:6px 16px; border-radius:5px;")
        self.btn_csv.setToolTip("Exporta los resultados de la prueba a CSV en la carpeta pruebas/")
        self.btn_csv.clicked.connect(self._on_export_csv)
        ctrl_layout.addWidget(self.btn_csv)

        save_label = "Guardar Script" if self._auto_mode else "Guardar y Avanzar a Verificación"
        self.btn_save = QPushButton(save_label)
        self.btn_save.setStyleSheet("background:#9ece6a; color:#1a1b26; font-weight:bold; padding:6px 16px; border-radius:5px;")
        self.btn_save.clicked.connect(self._on_save_clicked)
        ctrl_layout.addWidget(self.btn_save)

        editors_l.addLayout(ctrl_layout)
        right_panel.addWidget(editors_w)
        
        # Derecho Inferior: Tabla y logs
        results_w = QWidget()
        results_l = QVBoxLayout(results_w)
        results_l.setContentsMargins(0, 0, 0, 0)
        
        self.table = QTableWidget()
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["Nombre", "Precio", "Imagen", "URL"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setVisible(False)
        self._insert_example_row()
        results_l.addWidget(self.table, stretch=1)
        
        results_l.addWidget(QLabel("<b>Logs en tiempo real:</b>"))
        self.logs_edit = QPlainTextEdit()
        self.logs_edit.setReadOnly(True)
        self.logs_edit.setStyleSheet("background: #11111b; color: #9ece6a; font-family: Consolas, monospace; font-size: 11px;")
        results_l.addWidget(self.logs_edit, stretch=1)
        
        right_panel.addWidget(results_w)
        right_panel.setSizes([400, 300])
        
        splitter.addWidget(right_panel)
        splitter.setSizes([300, 800])
        
        layout.addWidget(splitter)
        
    def _load_data(self):
        # ── Tabla de selectores ───────────────────────────────────────
        sel = self.provider.selectors
        # Campos principales primero, luego el resto
        priority = ["sel_container", "sel_nombre", "sel_precio", "sel_imagen", "sel_url"]
        labels = {
            "sel_container": "Contenedor",
            "sel_nombre":    "Nombre",
            "sel_precio":    "Precio",
            "sel_imagen":    "Imagen",
            "sel_url":       "URL producto",
        }
        rows = [(k, sel[k]) for k in priority if k in sel and sel[k]]
        rows += [(k, v) for k, v in sel.items() if k not in priority and isinstance(v, str) and v]

        self.selectors_table.setRowCount(len(rows))
        for i, (key, val) in enumerate(rows):
            label = labels.get(key, key)
            label_item = QTableWidgetItem(label)
            label_item.setForeground(__import__("PyQt6.QtGui", fromlist=["QColor"]).QColor("#7dcfff"))
            self.selectors_table.setItem(i, 0, label_item)
            self.selectors_table.setItem(i, 1, QTableWidgetItem(str(val)))
        self.selectors_table.resizeRowsToContents()

        # selectors_view muestra el formato requerido (fijo, cargado en _setup_ui)
            
        # Load script
        if self.provider.scrape_script:
            self.script_edit.setPlainText(self.provider.scrape_script)
        else:
            sel = self.provider.selectors
            sel_container = sel.get("sel_container", "")
            sel_nombre    = sel.get("sel_nombre", "")
            sel_precio    = sel.get("sel_precio", "")
            default_script = (
                "# requirements: playwright\n"
                "import asyncio, json, sys\n"
                "from playwright.async_api import async_playwright\n\n"
                f"SEL_CONTAINER = {json.dumps(sel_container)}\n"
                f"SEL_NOMBRE    = {json.dumps(sel_nombre)}\n"
                f"SEL_PRECIO    = {json.dumps(sel_precio)}\n\n"
                "async def extract_products(page):\n"
                "    \"\"\"Llamada por el worker de KingStar con la página Playwright activa.\"\"\"\n"
                "    productos = []\n"
                "    containers = await page.query_selector_all(SEL_CONTAINER) if SEL_CONTAINER else []\n"
                "    scope = containers if containers else [page]\n"
                "    for el in scope:\n"
                "        nombre = precio = imagen = url = ''\n"
                "        if SEL_NOMBRE:\n"
                "            n = await el.query_selector(SEL_NOMBRE)\n"
                "            if n: nombre = (await n.inner_text()).strip()\n"
                "        if SEL_PRECIO:\n"
                "            p = await el.query_selector(SEL_PRECIO)\n"
                "            if p: precio = (await p.inner_text()).strip()\n"
                "        img = await el.query_selector('img[src]')\n"
                "        if img: imagen = await img.get_attribute('src') or ''\n"
                "        a = await el.query_selector('a[href]')\n"
                "        if a: url = await a.get_attribute('href') or ''\n"
                "        if nombre or precio:\n"
                "            productos.append({'nombre': nombre, 'precio': precio,\n"
                "                              'imagen': imagen, 'url': url})\n"
                "    return productos\n\n"
                "async def _main():\n"
                "    if len(sys.argv) < 2:\n"
                "        print(json.dumps([]))\n"
                "        return\n"
                "    url = sys.argv[1]\n"
                "    async with async_playwright() as pw:\n"
                "        browser = await pw.chromium.launch(\n"
                "            headless=True,\n"
                "            args=['--no-sandbox', '--disable-dev-shm-usage']\n"
                "        )\n"
                "        page = await browser.new_page()\n"
                "        await page.goto(url, wait_until='domcontentloaded', timeout=30000)\n"
                "        await page.wait_for_timeout(2000)\n"
                "        prods = await extract_products(page)\n"
                "        print(json.dumps(prods, ensure_ascii=False))\n"
                "        await browser.close()\n\n"
                "if __name__ == '__main__':\n"
                "    asyncio.run(_main())\n"
            )
            self.script_edit.setPlainText(default_script)
            
        # Load normalize
        if self.provider.normalize_json and self.provider.normalize_json != "{}":
            self.normalize_edit.setPlainText(self.provider.normalize_json)
        else:
            default_norm = {
                "nombre": [{"op": "strip"}, {"op": "collapse_spaces"}],
                "precio": [{"op": "remove_chars", "chars": " €"}, {"op": "take_first_price"}],
                "descripcion": [{"op": "strip"}, {"op": "truncate", "length": 300}]
            }
            self.normalize_edit.setPlainText(json.dumps(default_norm, indent=2, ensure_ascii=False))

    def _insert_example_row(self):
        from PyQt6.QtGui import QColor, QBrush
        self.table.insertRow(0)
        example = [
            "EJEMPLO — Nombre del producto",
            "29,99 €",
            "https://proveedor.com/img/producto.jpg",
            "https://proveedor.com/producto-x",
        ]
        for col, text in enumerate(example):
            item = QTableWidgetItem(text)
            item.setForeground(QBrush(QColor("#565876")))
            item.setBackground(QBrush(QColor("#11111b")))
            font = item.font()
            font.setItalic(True)
            item.setFont(font)
            item.setToolTip("Fila de ejemplo — muestra el formato correcto que debe devolver extract_products()")
            self.table.setItem(0, col, item)

    def _append_log(self, text: str):
        self.logs_edit.moveCursor(QTextCursor.MoveOperation.End)
        self.logs_edit.insertPlainText(text)
        self.logs_edit.moveCursor(QTextCursor.MoveOperation.End)

    def _on_test_clicked(self):
        limit = self.spin_urls.value()
        urls = db.get_urls(self.provider.id)[:limit]
        if not urls:
            QMessageBox.warning(self, "Sin URLs", "No hay URLs descubiertas para probar. Vuelve a Descubrimiento.")
            return

        self._urls_to_test = [u.url for u in urls]
        self._current_url_index = 0
        self.table.setRowCount(0)
        self._insert_example_row()
        self.logs_edit.clear()

        self.status_lbl.setText("Estado: Probando...")
        self.status_lbl.setStyleSheet("color: #e0af68; font-weight: bold;")
        self.btn_test.setEnabled(False)
        self.btn_save.setEnabled(False)

        self._append_log(f"Iniciando prueba con {len(self._urls_to_test)} URLs...\n")
        self._run_next_url()

    def _run_next_url(self):
        if self._current_url_index >= len(self._urls_to_test):
            self._finish_all_tests()
            return

        url = self._urls_to_test[self._current_url_index]
        self._append_log(f"\n--- Probando URL [{self._current_url_index + 1}/{len(self._urls_to_test)}]: {url} ---\n")

        script_code = self.script_edit.toPlainText()
        self._current_worker = _ScriptTestWorker(script_code, url, self)
        self._current_worker.log_line.connect(self._append_log)
        self._current_worker.products_ready.connect(self._on_products_ready)
        self._current_worker.url_done.connect(self._on_url_done)
        self._current_worker.finished.connect(self._current_worker.deleteLater)
        self._current_worker.start()

    def _on_products_ready(self, products: list):
        try:
            norm_rules = json.loads(self.normalize_edit.toPlainText())
        except Exception:
            norm_rules = {}
            self._append_log("Aviso: normalize_json no es válido, no se aplicará normalización.\n")

        for item in products:
            norm_item = apply_normalize_rules(item, norm_rules)
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.table.setItem(row, 0, QTableWidgetItem(str(norm_item.get("nombre", ""))))
            self.table.setItem(row, 1, QTableWidgetItem(str(norm_item.get("precio", ""))))
            self.table.setItem(row, 2, QTableWidgetItem(str(norm_item.get("imagen", ""))))
            self.table.setItem(row, 3, QTableWidgetItem(str(norm_item.get("url", ""))))

        self._append_log(f"-> {len(products)} productos normalizados y añadidos.\n")

    def _on_url_done(self, exit_code: int):
        if exit_code != 0:
            self._append_log("[!] URL finalizada con error.\n")
        self._current_url_index += 1
        self._run_next_url()

    def _finish_all_tests(self):
        self.btn_test.setEnabled(True)
        self.btn_save.setEnabled(True)

        if self.table.rowCount() > 0:
            self.status_lbl.setText(f"Estado: ● Éxito ({self.table.rowCount()} productos)")
            self.status_lbl.setStyleSheet("color: #9ece6a; font-weight: bold;")
        else:
            self.status_lbl.setText("Estado: ● Fracaso (0 productos)")
            self.status_lbl.setStyleSheet("color: #f7768e; font-weight: bold;")

    def _on_export_csv(self):
        import csv
        import os
        from datetime import datetime
        pruebas_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pruebas")
        os.makedirs(pruebas_dir, exist_ok=True)
        domain = self.provider.domain.replace(".", "_")
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(pruebas_dir, f"{domain}_{ts}.csv")
        rows_exported = 0
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["nombre", "precio", "imagen", "url"])
            for row in range(self.table.rowCount()):
                # Saltar la fila de ejemplo (fondo distinto / cursiva)
                item0 = self.table.item(row, 0)
                if item0 and item0.font().italic():
                    continue
                writer.writerow([
                    (self.table.item(row, c).text() if self.table.item(row, c) else "")
                    for c in range(4)
                ])
                rows_exported += 1
        self._append_log(f"CSV guardado ({rows_exported} filas): {path}\n")
        QMessageBox.information(self, "CSV exportado", f"{rows_exported} productos guardados en:\npruebas/{os.path.basename(path)}")

    def _on_generate_ai_context(self):
        import os
        from datetime import datetime

        provider = self.provider
        pid = provider.id
        domain = provider.domain
        domain_slug = domain.replace(".", "_")
        sel = provider.selectors
        urls_obj = db.get_urls(pid)
        sample_urls = [u.url for u in urls_obj[:8]]
        sample_url = sample_urls[0] if sample_urls else provider.url

        current_script = self.script_edit.toPlainText().strip()

        # ── Rutas del sistema de tiers ────────────────────────────────
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        scripts_dir = os.path.join(project_root, "scripts")
        reg_path = os.path.join(scripts_dir, "_registry.json")

        try:
            registry = json.loads(open(reg_path).read()) if os.path.exists(reg_path) else {}
        except Exception:
            registry = {}

        reg_entry = registry.get(domain, {})
        existing_tier = reg_entry.get("tier")
        existing_script_path = reg_entry.get("script_path", "")

        # ── Scripts de cada tier (para mostrar como referencia) ───────
        def _read_tier_scripts(tier_n: int) -> list[dict]:
            tier_dir = os.path.join(scripts_dir, f"tier{tier_n}")
            result = []
            if not os.path.isdir(tier_dir):
                return result
            for fname in sorted(os.listdir(tier_dir))[:6]:  # max 6 por tier
                fpath = os.path.join(tier_dir, fname)
                if not fname.endswith(".py"):
                    continue
                try:
                    code = open(fpath, encoding="utf-8").read().strip()
                    result.append({"domain": fname[:-3], "path": fpath, "code": code})
                except Exception:
                    pass
            return result

        tier1_scripts = _read_tier_scripts(1)
        tier2_scripts = _read_tier_scripts(2)
        tier3_scripts = _read_tier_scripts(3)

        def _tier_index_md(tier_n: int, scripts: list[dict]) -> str:
            if not scripts:
                return f"_(sin scripts en tier{tier_n} todavía)_\n"
            lines = []
            for s in scripts:
                lines.append(f"- `scripts/tier{tier_n}/{s['domain']}.py`")
            return "\n".join(lines) + "\n"

        # ── Backend URL guardado en settings ─────────────────────────
        backend_url = db.get_setting("backend_url", "http://localhost:8000")

        # ── Selectores en tabla markdown ──────────────────────────────
        priority = ["sel_container", "sel_nombre", "sel_precio", "sel_imagen",
                    "sel_url", "next_page_selector"]
        labels = {
            "sel_container":      "Contenedor de producto",
            "sel_nombre":         "Nombre del producto",
            "sel_precio":         "Precio",
            "sel_imagen":         "Imagen",
            "sel_url":            "URL del producto",
            "next_page_selector": "Botón siguiente página",
        }
        sel_rows = [(k, sel[k]) for k in priority if sel.get(k)]
        sel_rows += [(k, v) for k, v in sel.items()
                     if k not in priority and isinstance(v, str) and v]

        sel_md_lines = ["| Campo | Selector CSS |", "|---|---|"]
        for k, v in sel_rows:
            sel_md_lines.append(f"| {labels.get(k, k)} | `{v}` |")
        sel_md = "\n".join(sel_md_lines) if sel_rows else "_No hay selectores guardados._"

        # ── URLs de ejemplo ───────────────────────────────────────────
        if sample_urls:
            urls_md = "\n".join(f"{i+1}. {u}" for i, u in enumerate(sample_urls))
        else:
            urls_md = "_No hay URLs descubiertas todavía. Ejecuta primero la fase Discover._"

        # ── JSON completos ────────────────────────────────────────────
        try:
            sel_json_pretty = json.dumps(
                json.loads(provider.selectors_json), indent=2, ensure_ascii=False
            )
        except Exception:
            sel_json_pretty = provider.selectors_json or "{}"

        try:
            pag_json_pretty = json.dumps(
                json.loads(provider.pagination_json), indent=2, ensure_ascii=False
            )
        except Exception:
            pag_json_pretty = provider.pagination_json or "{}"

        # ── Construir markdown ────────────────────────────────────────
        _reg_status = (
            f"Ya registrado en tier{existing_tier}: `{existing_script_path}`"
            if existing_tier else "Aún sin script en el registry"
        )

        md = (
            f"# KingStar Discover — Script para {domain}\n\n"
            f"> **LÉEME PRIMERO**\n\n"
            f"Tienes que escribir un scraper Python para **{domain}** que extraiga productos\n"
            f"de sus páginas de listado. El sistema usa un escalado de 4 tiers: empiezas\n"
            f"siempre por el más ligero (Tier 1) y solo subes si el anterior no funciona.\n\n"
            f"Estado actual en el registry: **{_reg_status}**\n\n"
            f"**Regla de oro: NO declares éxito hasta haber probado 3 URLs distintas\n"
            f"y que las 3 devuelvan los 4 campos rellenos.**\n\n"
            f"---\n\n"
            f"## Proveedor\n\n"
            f"- **Dominio**: {domain}\n"
            f"- **URL base**: {provider.url}\n"
            f"- **Provider ID en KingStar**: {pid}\n"
            f"- **API KingStar**: `http://localhost:7420` (Swagger en `/docs`)\n\n"
            f"---\n\n"
            f"## Selectores CSS detectados en Plan\n\n"
            f"{sel_md}\n\n"
            f"```json\n{sel_json_pretty}\n```\n\n"
            f"---\n\n"
            f"## URLs de muestra (páginas de listado, hasta 8)\n\n"
            f"{urls_md}\n\n"
            f"---\n\n"
            f"## Sistema de tiers — SIGUE ESTE ORDEN, no te lo saltes\n\n"
            f"Cada tier es más pesado y lento que el anterior. Agota siempre el tier actual\n"
            f"antes de subir al siguiente. Un script de tier1 es 10x más rápido y barato\n"
            f"que uno de tier3.\n\n"
            f"### Tier 1 — httpx + BeautifulSoup (sin navegador, HTML estático)\n\n"
            f"**Cuándo funciona**: el sitio sirve el catálogo en HTML sin JS.\n"
            f"**Cuándo NO**: si los productos los pinta JS después de cargar (SPA, lazy).\n\n"
            f"Aviso: **ESTRUCTURA OBLIGATORIA**: el script DEBE definir `extract_products(page)` —\n"
            f"es la función que llama el worker de KingStar (recibe la página Playwright ya\n"
            f"cargada). `scrape(url)` es solo para pruebas locales desde terminal.\n\n"
            f"Plantilla:\n"
            f"```python\n"
            f"# requirements: httpx beautifulsoup4 lxml\n"
            f"# tier: 1\n"
            f"# domain: {domain}\n"
            f"import json, sys\n"
            f"import httpx\n"
            f"from bs4 import BeautifulSoup\n"
            f"from urllib.parse import urljoin\n\n"
            f"HEADERS = {{\"User-Agent\": \"Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0\"}}\n"
            f"BASE = \"{provider.url}\"\n\n"
            f"def _parse(html, base_url):\n"
            f"    soup = BeautifulSoup(html, \"lxml\")\n"
            f"    out = []\n"
            f"    for item in soup.select(\"{sel.get('sel_container', 'article')}\"):\n"
            f"        n_el = item.select_one(\"{sel.get('sel_nombre', 'h2,h3')}\")\n"
            f"        p_el = item.select_one(\"{sel.get('sel_precio', '[class*=price]')}\")\n"
            f"        i_el = item.select_one(\"img[src]\")\n"
            f"        a_el = item.select_one(\"a[href]\")\n"
            f"        n = n_el.get_text(strip=True) if n_el else \"\"\n"
            f"        p = p_el.get_text(strip=True) if p_el else \"\"\n"
            f"        i = i_el[\"src\"] if i_el else \"\"\n"
            f"        u = urljoin(BASE, a_el[\"href\"]) if a_el else base_url\n"
            f"        if n or p:\n"
            f"            out.append({{\"nombre\": n, \"precio\": p, \"imagen\": i, \"url\": u}})\n"
            f"    return out\n\n"
            f"# Llamado por el worker de KingStar (page = objeto Playwright ya en la URL)\n"
            f"async def extract_products(page):\n"
            f"    html = await page.content()\n"
            f"    return _parse(html, page.url)\n\n"
            f"# Para pruebas locales: python3 script.py URL\n"
            f"def scrape(url):\n"
            f"    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=15)\n"
            f"    return _parse(r.text, url)\n\n"
            f"if __name__ == \"__main__\":\n"
            f"    url = sys.argv[1] if len(sys.argv) > 1 else \"{sample_url}\"\n"
            f"    print(json.dumps(scrape(url), ensure_ascii=False))\n"
            f"```\n\n"
            f"Scripts tier1 ya funcionales (como referencia):\n"
            f"{_tier_index_md(1, tier1_scripts)}\n"
            f"### Tier 2 — Playwright headless simple (sin anti-detección)\n\n"
            f"**Cuándo funciona**: el sitio necesita JS pero no detecta bots simples.\n"
            f"**Cuándo NO**: si da 403 / CAPTCHA con navegador headless normal.\n\n"
            f"Plantilla:\n"
            f"```python\n"
            f"# requirements: playwright\n"
            f"# tier: 2\n"
            f"# domain: {domain}\n"
            f"import asyncio, json, sys\n"
            f"from playwright.async_api import async_playwright\n"
            f"from urllib.parse import urljoin\n\n"
            f"BASE = \"{provider.url}\"\n\n"
            f"async def _extract(page):\n"
            f"    await page.wait_for_timeout(2000)\n"
            f"    items = await page.query_selector_all(\"{sel.get('sel_container', 'article')}\")\n"
            f"    out = []\n"
            f"    for item in items:\n"
            f"        n_el = await item.query_selector(\"{sel.get('sel_nombre', 'h2,h3')}\")\n"
            f"        p_el = await item.query_selector(\"{sel.get('sel_precio', '[class*=price]')}\")\n"
            f"        i_el = await item.query_selector(\"img[src]\")\n"
            f"        a_el = await item.query_selector(\"a[href]\")\n"
            f"        n = (await n_el.inner_text()).strip() if n_el else \"\"\n"
            f"        p = (await p_el.inner_text()).strip() if p_el else \"\"\n"
            f"        i = await i_el.get_attribute(\"src\") if i_el else \"\"\n"
            f"        u = urljoin(BASE, await a_el.get_attribute(\"href\")) if a_el else page.url\n"
            f"        if n or p:\n"
            f"            out.append({{\"nombre\": n, \"precio\": p, \"imagen\": i, \"url\": u}})\n"
            f"    return out\n\n"
            f"# Llamado por el worker de KingStar (page = objeto Playwright ya en la URL)\n"
            f"async def extract_products(page):\n"
            f"    return await _extract(page)\n\n"
            f"# Para pruebas locales: python3 script.py URL\n"
            f"async def scrape(url):\n"
            f"    async with async_playwright() as pw:\n"
            f"        browser = await pw.chromium.launch(headless=True,\n"
            f"            args=[\"--no-sandbox\", \"--disable-dev-shm-usage\"])\n"
            f"        page = await (await browser.new_context(\n"
            f"            user_agent=\"Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0\",\n"
            f"            locale=\"es-ES\")).new_page()\n"
            f"        await page.goto(url, wait_until=\"domcontentloaded\", timeout=30000)\n"
            f"        result = await _extract(page)\n"
            f"        await browser.close()\n"
            f"        return result\n\n"
            f"if __name__ == \"__main__\":\n"
            f"    url = sys.argv[1] if len(sys.argv) > 1 else \"{sample_url}\"\n"
            f"    print(json.dumps(asyncio.run(scrape(url)), ensure_ascii=False))\n"
            f"```\n\n"
            f"Scripts tier2 ya funcionales:\n"
            f"{_tier_index_md(2, tier2_scripts)}\n"
            f"### Tier 3 — Playwright con anti-detección (stealth)\n\n"
            f"**Cuándo funciona**: el sitio bloquea headless normal pero cede con stealth.\n"
            f"**Cuándo NO**: Cloudflare Enterprise, sitios con CAPTCHA interactivo.\n\n"
            f"Plantilla (misma estructura que Tier 2, con contexto stealth):\n"
            f"```python\n"
            f"# requirements: playwright\n"
            f"# tier: 3\n"
            f"# domain: {domain}\n"
            f"import asyncio, json, sys, random\n"
            f"from playwright.async_api import async_playwright\n"
            f"from urllib.parse import urljoin\n\n"
            f"BASE = \"{provider.url}\"\n\n"
            f"async def _extract(page):\n"
            f"    await page.wait_for_timeout(int(random.uniform(1500, 3000)))\n"
            f"    items = await page.query_selector_all(\"{sel.get('sel_container', 'article')}\")\n"
            f"    out = []\n"
            f"    for item in items:\n"
            f"        n_el = await item.query_selector(\"{sel.get('sel_nombre', 'h2,h3')}\")\n"
            f"        p_el = await item.query_selector(\"{sel.get('sel_precio', '[class*=price]')}\")\n"
            f"        i_el = await item.query_selector(\"img[src]\")\n"
            f"        a_el = await item.query_selector(\"a[href]\")\n"
            f"        n = (await n_el.inner_text()).strip() if n_el else \"\"\n"
            f"        p = (await p_el.inner_text()).strip() if p_el else \"\"\n"
            f"        i = await i_el.get_attribute(\"src\") if i_el else \"\"\n"
            f"        u = urljoin(BASE, await a_el.get_attribute(\"href\")) if a_el else page.url\n"
            f"        if n or p:\n"
            f"            out.append({{\"nombre\": n, \"precio\": p, \"imagen\": i, \"url\": u}})\n"
            f"    return out\n\n"
            f"# Llamado por el worker de KingStar (page = objeto Playwright ya en la URL)\n"
            f"async def extract_products(page):\n"
            f"    return await _extract(page)\n\n"
            f"# Para pruebas locales: python3 script.py URL (lanza navegador stealth)\n"
            f"async def scrape(url):\n"
            f"    async with async_playwright() as pw:\n"
            f"        browser = await pw.chromium.launch(headless=True,\n"
            f"            args=[\"--no-sandbox\", \"--disable-dev-shm-usage\",\n"
            f"                  \"--disable-blink-features=AutomationControlled\"])\n"
            f"        ctx = await browser.new_context(\n"
            f"            user_agent=\"Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0\",\n"
            f"            locale=\"es-ES\", viewport={{\"width\": 1280, \"height\": 900}})\n"
            f"        await ctx.add_init_script(\n"
            f"            \"(function(){{Object.defineProperty(navigator,'webdriver',"
            f"{{get:function(){{return undefined;}}}});}})()\"\n"
            f"        )\n"
            f"        page = await ctx.new_page()\n"
            f"        await page.goto(url, wait_until=\"domcontentloaded\", timeout=30000)\n"
            f"        result = await _extract(page)\n"
            f"        await browser.close()\n"
            f"        return result\n\n"
            f"if __name__ == \"__main__\":\n"
            f"    url = sys.argv[1] if len(sys.argv) > 1 else \"{sample_url}\"\n"
            f"    print(json.dumps(asyncio.run(scrape(url)), ensure_ascii=False))\n"
            f"```\n\n"
            f"Scripts tier3 ya funcionales:\n"
            f"{_tier_index_md(3, tier3_scripts)}\n"
            f"### Tier 4 — Playwright con esperas largas / proxy / técnicas especiales\n\n"
            f"**Cuándo**: último recurso. Cloudflare que no cede, necesita proxy o Tor.\n"
            f"Guardar en: `{scripts_dir}/tier4/{domain}.py`\n\n"
            f"---\n\n"
            f"## Script actual en KingStar (si existe)\n\n"
            f"```python\n{current_script}\n```\n\n"
            f"---\n\n"
            f"## Protocolo de trabajo — SIGUE ESTE ORDEN\n\n"
            f"### Paso 1 — Analiza el sitio\n\n"
            f"```bash\n"
            f"# ¿Sirve HTML estático? → prueba tier1\n"
            f"curl -A \"Mozilla/5.0\" \"{sample_url}\" | grep -c '{sel.get('sel_container', 'product')}'\n\n"
            f"# Si devuelve 0 → necesita JS → prueba tier2\n"
            f"# WebFetch también sirve para ver el HTML real\n"
            f"```\n\n"
            f"### Paso 2 — Prueba el script con las 3 URLs de verificación\n\n"
            f"```bash\n"
            f"# Primero guarda el script en /tmp/{domain}.py, luego:\n"
            f"python3 /tmp/{domain}.py \"{sample_urls[0] if sample_urls else provider.url}\"\n"
            f"python3 /tmp/{domain}.py \"{sample_urls[len(sample_urls)//2] if len(sample_urls) > 1 else sample_url}\"\n"
            f"python3 /tmp/{domain}.py \"{sample_urls[-1] if len(sample_urls) > 1 else sample_url}\"\n"
            f"```\n\n"
            f"**Las 3 deben devolver JSON con nombre, precio, imagen y url NO vacíos.**\n"
            f"Si alguna falla → ajusta y repite. No pases al paso 3 hasta que las 3 funcionen.\n\n"
            f"### Paso 3 — Sube el script a KingStar y prueba con la API\n\n"
            f"```bash\n"
            f"SCRIPT=$(python3 -c \"import json; print(json.dumps(open('/tmp/{domain}.py').read()))\")\n"
            f"curl -s -X PUT http://localhost:7420/api/v1/providers/{pid}/script \\\n"
            f"     -H \"Content-Type: application/json\" \\\n"
            f"     -d \"{{\\\"code\\\": $SCRIPT, \\\"name\\\": \\\"tier_ia\\\"}}\"\n\n"
            f"# Lanza verificación (prueba las primeras URLs del catálogo)\n"
            f"curl -s -X POST http://localhost:7420/api/v1/providers/{pid}/workers/verify/start \\\n"
            f"     -H \"Content-Type: application/json\" \\\n"
            f"     -d '{{\"verify_mode\": \"docker\"}}'\n\n"
            f"# Poll hasta que termine\n"
            f"curl -s http://localhost:7420/api/v1/providers/{pid}/workers/status\n\n"
            f"# Revisa resultados\n"
            f"curl -s \"http://localhost:7420/api/v1/providers/{pid}/urls?valid_only=true&limit=10\"\n"
            f"curl -s \"http://localhost:7420/api/v1/providers/{pid}/logs?limit=20\"\n"
            f"```\n\n"
            f"### Paso 4 — Criterio de éxito ESTRICTO\n\n"
            f"- ≥90%% de las URLs devuelven productos\n"
            f"- Cada producto tiene `nombre`, `precio`, `imagen` y `url` NO vacíos\n"
            f"- El precio es reconocible como número\n"
            f"- Las imágenes son URLs absolutas\n\n"
            f"Si no se cumple → vuelve al paso 1 con el tier siguiente.\n\n"
            f"**Aviso: VERIFICACIÓN MÚLTIPLE OBLIGATORIA — NO OMITIR:**\n"
            f"Una sola URL exitosa NO es suficiente. Los catálogos tienen variabilidad por\n"
            f"categoría, paginación y A/B testing. Las 3 URLs del paso 2 deben pasar.\n"
            f"**El error más común es declarar éxito tras una sola URL que funciona.**\n\n"
            f"### Paso 5 — Cuando funcione: guarda en el tier correcto y actualiza el registry\n\n"
            f"```bash\n"
            f"# Guarda el script en la carpeta del tier que ha funcionado\n"
            f"cp /tmp/{domain}.py {scripts_dir}/tierN/{domain}.py\n\n"
            f"# Actualiza _registry.json\n"
            f"python3 -c \"\n"
            f"import json, os\n"
            f"reg_path = '{reg_path}'\n"
            f"reg = json.loads(open(reg_path).read()) if os.path.exists(reg_path) else {{}}\n"
            f"reg['{domain}'] = {{\n"
            f"    'tier': N,\n"
            f"    'status': 'ok',\n"
            f"    'script_path': '{scripts_dir}/tierN/{domain}.py',\n"
            f"    'test_url': '{sample_url}',\n"
            f"    'last_tested': '$(date +%Y-%m-%d)',\n"
            f"}}\n"
            f"open(reg_path, 'w').write(json.dumps(reg, indent=2, ensure_ascii=False))\n"
            f"print('Registry actualizado')\n"
            f"\"\n"
            f"```\n\n"
            f"### Paso 6 — Guarda el script en KingStar (botón Guardar Script en la GUI)\n\n"
            f"Pega el script en el editor de la GUI de KingStar y pulsa **Guardar Script**.\n"
            f"KingStar subirá automáticamente todas las URLs al backend Open Profit.\n\n"
            f"---\n\n"
            f"## Consultas SQLite útiles\n\n"
            f"```sql\n"
            f"-- URLs descubiertas\n"
            f"SELECT url FROM discovered_urls WHERE provider_id = {pid} LIMIT 20;\n\n"
            f"-- Script actual\n"
            f"SELECT length(scrape_script), scrape_script_name FROM providers WHERE id = {pid};\n\n"
            f"-- Logs recientes\n"
            f"SELECT message FROM worker_logs WHERE provider_id = {pid} ORDER BY id DESC LIMIT 30;\n"
            f"```\n"
        )

        # ── Auto-guardar ──────────────────────────────────────────────
        out_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "prompts_ia",
        )
        os.makedirs(out_dir, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"{domain_slug}_{ts}.md"
        path = os.path.join(out_dir, filename)
        with open(path, "w", encoding="utf-8") as f:
            f.write(md)

        self._append_log(f"Contexto IA generado: {path}\n")
        dlg = _AIContextDialog(md, domain, self)
        dlg.exec()

    def _on_save_clicked(self):
        try:
            json.loads(self.normalize_edit.toPlainText())
        except Exception:
            QMessageBox.critical(self, "Error", "El JSON de normalización es inválido.")
            return

        script_val = self.script_edit.toPlainText()
        norm_val = self.normalize_edit.toPlainText()

        if self._auto_mode:
            db.update_provider(
                self.provider.id,
                scrape_script=script_val,
                normalize_json=norm_val,
                scrape_script_name="Script Local",
                normalize_json_name="Reglas Locales",
            )
            QMessageBox.information(
                self,
                "Guardado",
                "Script guardado.\nEl descubrimiento sigue en background.\n"
                "Las URLs se publicarán automáticamente al terminar.",
            )
        else:
            db.update_provider(
                self.provider.id,
                scrape_script=script_val,
                normalize_json=norm_val,
                phase=Phase.VERIFY,
                scrape_script_name="Script Local",
                normalize_json_name="Reglas Locales",
            )
            QMessageBox.information(self, "Guardado", "Script guardado. Pasando a Verificación.")
        self.accept()
