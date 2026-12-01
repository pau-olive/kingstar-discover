"""Main window — provider list with controls, manages worker lifecycle."""
from __future__ import annotations

import ast
import json
import os
import tempfile
import time
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QAction, QFont
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStatusBar,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

# ── Plantillas integradas ──────────────────────────────────────────────────
_TPL_CARREFOUR_SCRIPT = json.dumps({
    "selectores": {
        "nombre": ".product-card__title",
        "precio": [".prices__price", ".prices__price--strikethrough"],
        "imagen": ".media__image",
        "url": ".product-card__title-link",
    },
    "scroll": True,
    "click_mas": "span[aria-label='Página siguiente']",
    "apartados": [".product-card"],
    "paginador": {"tipo": "offset", "incremento": 24, "formato": "offset={OFFSET}"},
}, indent=2, ensure_ascii=False)

_TPL_NORMALIZE = json.dumps({
    "nombre": [{"op": "strip"}, {"op": "collapse_spaces"}],
    "precio": [
        {"op": "remove_chars", "chars": " "},
        {"op": "take_first_price"},
    ],
    "descripcion": [{"op": "strip"}, {"op": "truncate", "length": 200}],
}, indent=2, ensure_ascii=False)

_BATCH_TIER_INSTRUCTIONS = """\
## Instrucciones generales — FLUJO COMPLETO

> Aplican a todos los proveedores anteriores. Sigue los pasos en orden.

---

### PASO A — Comprueba si el sitio sirve HTML estático

```bash
# Si devuelve >0 → el catálogo está en el HTML → usa Tier 1
curl -s -A "Mozilla/5.0" "URL_DE_MUESTRA" | grep -c "SEL_CONTENEDOR"
# Si devuelve 0 → necesita JS → salta directo a Tier 2
```

---

### PASO B — Escoge el tier correcto (de más ligero a más pesado)

Aviso: **ESTRUCTURA OBLIGATORIA DE TODOS LOS SCRIPTS:**
El script DEBE definir `extract_products(page)` — es la función que llama el worker de
KingStar (recibe un objeto Playwright con la página ya cargada en la URL).
`scrape(url)` es solo para pruebas manuales desde terminal.
Si el script no define `extract_products`, el worker lo ignorará completamente.

---

**Tier 1 — httpx + BeautifulSoup (sin navegador)**
Cuándo: el HTML del curl ya contiene los productos.
Cuándo NO: la página renderiza con JS (respuesta da 0 en el curl de arriba).

```python
# requirements: httpx beautifulsoup4 lxml
# tier: 1
# domain: DOMINIO
import json, sys
import httpx
from bs4 import BeautifulSoup
from urllib.parse import urljoin

HEADERS = {{"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0"}}
BASE = "URL_BASE"

def _parse(html, base_url):
    soup = BeautifulSoup(html, "lxml")
    out = []
    for item in soup.select("SEL_CONTAINER"):
        n_el = item.select_one("SEL_NOMBRE")
        p_el = item.select_one("SEL_PRECIO")
        i_el = item.select_one("img[src]")
        a_el = item.select_one("a[href]")
        n = n_el.get_text(strip=True) if n_el else ""
        p = p_el.get_text(strip=True) if p_el else ""
        i = i_el["src"] if i_el else ""
        u = urljoin(BASE, a_el["href"]) if a_el else base_url
        if n or p:
            out.append({{"nombre": n, "precio": p, "imagen": i, "url": u}})
    return out

# Llamado por el worker de KingStar (page = objeto Playwright ya en la URL)
async def extract_products(page):
    html = await page.content()
    return _parse(html, page.url)

# Para pruebas locales: python3 script.py URL
def scrape(url):
    r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=15)
    return _parse(r.text, url)

if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(scrape(url), ensure_ascii=False))
```
Guardar en: `{scripts_dir}/tier1/<dominio>.py`

---

**Tier 2 — Playwright headless simple (sin anti-detección)**
Cuándo: el sitio necesita JS pero no detecta bots headless normales.
Cuándo NO: devuelve 403, CAPTCHA, o respuesta vacía con Playwright básico.

```python
# requirements: playwright
# tier: 2
# domain: DOMINIO
import asyncio, json, sys
from playwright.async_api import async_playwright
from urllib.parse import urljoin

BASE = "URL_BASE"

async def _extract(page):
    await page.wait_for_timeout(2000)
    items = await page.query_selector_all("SEL_CONTAINER")
    out = []
    for item in items:
        n_el = await item.query_selector("SEL_NOMBRE")
        p_el = await item.query_selector("SEL_PRECIO")
        i_el = await item.query_selector("img[src]")
        a_el = await item.query_selector("a[href]")
        n = (await n_el.inner_text()).strip() if n_el else ""
        p = (await p_el.inner_text()).strip() if p_el else ""
        i = await i_el.get_attribute("src") if i_el else ""
        u = urljoin(BASE, await a_el.get_attribute("href")) if a_el else page.url
        if n or p:
            out.append({{"nombre": n, "precio": p, "imagen": i, "url": u}})
    return out

# Llamado por el worker de KingStar (page = objeto Playwright ya en la URL)
async def extract_products(page):
    return await _extract(page)

# Para pruebas locales: python3 script.py URL
async def scrape(url):
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = await (await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0",
            locale="es-ES")).new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        result = await _extract(page)
        await browser.close()
        return result

if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(asyncio.run(scrape(url)), ensure_ascii=False))
```
Guardar en: `{scripts_dir}/tier2/<dominio>.py`

---

**Tier 3 — Playwright con anti-detección (stealth)**
Cuándo: el sitio bloquea headless normal (403 / página en blanco).
Diferencia: init_script oculta señales de automatización + delays aleatorios.

```python
# requirements: playwright
# tier: 3
# domain: DOMINIO
import asyncio, json, sys, random
from playwright.async_api import async_playwright
from urllib.parse import urljoin

BASE = "URL_BASE"

async def _extract(page):
    await page.wait_for_timeout(int(random.uniform(1500, 3000)))
    items = await page.query_selector_all("SEL_CONTAINER")
    out = []
    for item in items:
        n_el = await item.query_selector("SEL_NOMBRE")
        p_el = await item.query_selector("SEL_PRECIO")
        i_el = await item.query_selector("img[src]")
        a_el = await item.query_selector("a[href]")
        n = (await n_el.inner_text()).strip() if n_el else ""
        p = (await p_el.inner_text()).strip() if p_el else ""
        i = await i_el.get_attribute("src") if i_el else ""
        u = urljoin(BASE, await a_el.get_attribute("href")) if a_el else page.url
        if n or p:
            out.append({{"nombre": n, "precio": p, "imagen": i, "url": u}})
    return out

# Llamado por el worker de KingStar (page = objeto Playwright ya en la URL)
async def extract_products(page):
    return await _extract(page)

# Para pruebas locales: python3 script.py URL (lanza navegador stealth)
async def scrape(url):
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True,
            args=["--no-sandbox","--disable-dev-shm-usage",
                  "--disable-blink-features=AutomationControlled"])
        ctx = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0",
            locale="es-ES", viewport={{"width": 1280, "height": 900}})
        await ctx.add_init_script(
            "(function(){{Object.defineProperty(navigator,'webdriver',"
            "{{get:function(){{return undefined;}}}});}})()")
        page = await ctx.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        result = await _extract(page)
        await browser.close()
        return result

if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else BASE
    print(json.dumps(asyncio.run(scrape(url)), ensure_ascii=False))
```
Guardar en: `{scripts_dir}/tier3/<dominio>.py`

---

**Tier 4 — Último recurso (proxy, esperas largas, lógica especial)**
Cuándo: Cloudflare que no cede, necesita proxy rotativo, fingerprinting avanzado.
Misma estructura: `_extract(page)` + `extract_products(page)` + `scrape(url)`.
Guardar en: `{scripts_dir}/tier4/<dominio>.py`

---

### PASO C — Prueba local con 3 URLs distintas

```bash
# Guarda el script en /tmp/DOMINIO.py y ejecuta:
python3 /tmp/DOMINIO.py "URL_1_PRIMERA"
python3 /tmp/DOMINIO.py "URL_2_MEDIA"
python3 /tmp/DOMINIO.py "URL_3_ULTIMA"
```

Las 3 deben devolver JSON con `nombre`, `precio`, `imagen` y `url` NO vacíos.
Si alguna falla → ajusta y repite. **No pases al siguiente paso hasta que las 3 funcionen.**

---

### PASO D — Sube el script a la API local de KingStar y lanza el worker de verificación

```bash
# 1. Sube el script a la API local (puerto 7420)
SCRIPT=$(python3 -c "import json; print(json.dumps(open('/tmp/DOMINIO.py').read()))")
curl -s -X PUT http://localhost:7420/api/v1/providers/ID_PROVEEDOR/script \\
     -H "Content-Type: application/json" \\
     -d "{{\\"code\\": $SCRIPT, \\"name\\": \\"tier_ia\\"}}"

# 2. Lanza el worker de verificación local (usa el script recién subido)
curl -s -X POST http://localhost:7420/api/v1/providers/ID_PROVEEDOR/workers/verify/start \\
     -H "Content-Type: application/json" \\
     -d '{{"verify_mode": "local"}}'

# 3. Sigue el progreso hasta que termine (repite hasta ver running: false)
curl -s http://localhost:7420/api/v1/providers/ID_PROVEEDOR/workers/status

# 4. Revisa cuántas URLs tienen los 4 campos rellenos
curl -s "http://localhost:7420/api/v1/providers/ID_PROVEEDOR/urls?valid_only=true&limit=10"

# 5. Si algo falla, mira los logs del worker
curl -s "http://localhost:7420/api/v1/providers/ID_PROVEEDOR/logs?limit=30"
```

---

### PASO E — Criterio de éxito (≥90 %% de URLs válidas)

- `nombre` no vacío
- `precio` no vacío y reconocible como número
- `imagen` URL absoluta válida (empieza por http)
- `url` URL absoluta del producto

Si no se cumple → vuelve al PASO B con el tier siguiente.

**Aviso: EL ERROR MÁS COMÚN:** declarar éxito tras una sola URL manual.
El worker de verificación prueba todas las URLs del catálogo; solo él decide si el script vale.

---

### PASO F — Guarda el script en la carpeta del tier y actualiza el registry

```bash
# Copia el script a la carpeta correcta
cp /tmp/DOMINIO.py {scripts_dir}/tierN/DOMINIO.py

# Actualiza _registry.json
python3 -c "
import json, os
reg_path = '{scripts_dir}/_registry.json'
reg = json.loads(open(reg_path).read()) if os.path.exists(reg_path) else {{}}
reg['DOMINIO'] = {{
    'tier': N,
    'status': 'ok',
    'script_path': '{scripts_dir}/tierN/DOMINIO.py',
    'test_url': 'URL_DE_MUESTRA',
    'last_tested': '$(date +%Y-%m-%d)',
}}
open(reg_path, 'w').write(json.dumps(reg, indent=2, ensure_ascii=False))
print('Registry actualizado')
"
```

---

### PASO G — Publica las URLs a Open Profit

**Opción A — Desde la API de KingStar (recomendado, sin GUI):**

```bash
curl -s -X POST http://localhost:7420/api/v1/providers/ID_PROVEEDOR/publish \
     -H "Content-Type: application/json" | python3 -m json.tool
# Respuesta esperada: {"uploaded": N, "skipped": 0, "errors": [], "pending_after": 0}
```

- Crea el proveedor en Open Profit si no existe todavía.
- Sube todas las URLs válidas con `uploaded_at IS NULL` en chunks de 200.
- Nunca sube duplicados.
- Cuando el worker de verificación termine (o se pause), lo llama automáticamente.

**Opción B — Desde la GUI de KingStar:**

1. Busca la card del proveedor (fase **Script** o **Descubrimiento**).
2. Pulsa **Guardar Script** — KingStar sube las URLs pendientes automáticamente.
3. La card pasará a fase **Finalizado** cuando todas las URLs estén subidas.

---

### Resumen rápido del flujo

```
curl HTML → ¿productos? → Tier1 → ✓ PASO C (3 URLs) → PASO D (worker local)
                        → ✗ Tier2 → PASO C → PASO D
                        → ✗ Tier3 → PASO C → PASO D
                        → ✗ Tier4 → contactar soporte
                                      ↓ ≥90% válidas
                               PASO F (registry) → PASO G (/publish o GUI)
```
"""

from models import database as db
from models.provider import Phase, Provider, Status
from ui.add_provider_dialog import AddProviderDialog
from ui.export_dialog import ExportDialog
from ui.provider_card import ProviderCard
from ui.url_editor_dialog import UrlEditorDialog
from ui.script_creator_dialog import ScriptCreatorDialog
from utils.domain_config import get_server_url, set_server_url
from utils.normalize import load_normalize_rules
from workers.discover_worker import DiscoverWorker
from workers.plan_worker import PlanWorker
from workers.verify_worker import VerifyWorker
from workers.url_uploader import upload_pending_urls


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("KingStar Discover")
        self.setMinimumSize(780, 560)
        self.setStyleSheet("""
            QMainWindow { background: #181825; }
            QScrollArea { background: transparent; border: none; }
            QStatusBar  { background: #1a1b26; color: #9aa5ce; border-top: 1px solid #2a2b3d; padding: 4px 8px; }
        """)

        self._cards: dict[int, ProviderCard] = {}
        self._workers: dict[int, PlanWorker | DiscoverWorker | VerifyWorker] = {}
        self._last_excel_paths: dict[int, str] = {}  # provider_id → live xlsx path
        self._region_filter_value: str = ""
        self._phase_filter_value: str = ""
        self._db_corruption_notified: bool = False
        self._selected_providers: set[int] = set()
        self._initial_publish_done: dict[int, bool] = {}

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 12, 16, 0)
        root.setSpacing(10)

        # ── Header ────────────────────────────────────────────────────
        header = QHBoxLayout()
        title = QLabel("KingStar Discover")
        title.setFont(QFont("Segoe UI", 18, QFont.Weight.Bold))
        title.setStyleSheet("color: #7aa2f7;")
        header.addWidget(title)
        header.addStretch()

        self._saved_btn = QPushButton("Guardados")
        self._saved_btn.setFixedHeight(36)
        self._saved_btn.setStyleSheet(
            "QPushButton { background: #2a2b3d; color: #e0af68; border: 1px solid #e0af6844; "
            "border-radius: 8px; padding: 6px 14px; font-weight: 600; font-size: 12px; }"
            "QPushButton:hover { background: #32344a; }"
        )
        self._saved_btn.clicked.connect(self._on_saved_urls)
        header.addWidget(self._saved_btn)

        server_btn = QPushButton("Servidor")
        server_btn.setFixedHeight(36)
        server_btn.setStyleSheet(
            "QPushButton { background: #2a2b3d; color: #c0caf5; border: 1px solid #414868; "
            "border-radius: 8px; padding: 6px 14px; font-weight: 600; font-size: 12px; }"
            "QPushButton:hover { background: #32344a; }"
        )
        server_btn.clicked.connect(self._on_server_settings)
        header.addWidget(server_btn)

        add_btn = QPushButton("+ Añadir uno")
        add_btn.setFixedHeight(36)
        add_btn.setStyleSheet(
            "QPushButton { background: #7aa2f7; color: #1a1b26; border: none; "
            "border-radius: 8px; padding: 6px 18px; font-weight: 700; font-size: 13px; }"
            "QPushButton:hover { background: #89b8ff; }"
        )
        add_btn.clicked.connect(self._on_add_provider)
        header.addWidget(add_btn)

        import_btn = QPushButton("Importar lista")
        import_btn.setFixedHeight(36)
        import_btn.setToolTip("Añadir proveedores desde lista de texto directamente a KingStarDiscover")
        import_btn.setStyleSheet(
            "QPushButton { background: #7dcfff; color: #1a1b26; border: none; "
            "border-radius: 8px; padding: 6px 18px; font-weight: 700; font-size: 13px; }"
            "QPushButton:hover { background: #9ee0ff; }"
        )
        import_btn.clicked.connect(self._on_import_to_web)
        header.addWidget(import_btn)

        self._batch_prompt_btn = QPushButton("Prompt IA (0)")
        self._batch_prompt_btn.setFixedHeight(36)
        self._batch_prompt_btn.setVisible(False)
        self._batch_prompt_btn.setStyleSheet(
            "QPushButton { background: #bb9af7; color: #1a1b26; border: none; "
            "border-radius: 8px; padding: 6px 18px; font-weight: 700; font-size: 13px; }"
            "QPushButton:hover { background: #cba8ff; }"
        )
        self._batch_prompt_btn.clicked.connect(self._on_batch_prompt)
        header.addWidget(self._batch_prompt_btn)
        root.addLayout(header)

        # ── Filtro de región ───────────────────────────────────────────
        filter_row = QHBoxLayout()
        filter_row.setContentsMargins(0, 0, 0, 0)
        filter_row.setSpacing(8)
        filter_lbl = QLabel("Región:")
        filter_lbl.setStyleSheet("color: #9aa5ce; font-size: 12px;")
        filter_row.addWidget(filter_lbl)
        self._region_combo = QComboBox()
        self._region_combo.setFixedHeight(28)
        self._region_combo.setMinimumWidth(140)
        self._region_combo.setStyleSheet(
            "QComboBox { background: #232336; color: #e0e4f0; border: 1px solid #3b3d57; "
            "border-radius: 6px; padding: 3px 8px; font-size: 12px; }"
            "QComboBox::drop-down { border: none; }"
            "QComboBox QAbstractItemView { background: #1e1e2e; color: #e0e4f0; "
            "selection-background-color: #7aa2f740; }"
        )
        self._region_combo.addItem("Todas las regiones", "")
        self._region_combo.currentIndexChanged.connect(self._on_region_filter_changed)
        filter_row.addWidget(self._region_combo)

        _combo_style = (
            "QComboBox { background: #232336; color: #e0e4f0; border: 1px solid #3b3d57; "
            "border-radius: 6px; padding: 3px 8px; font-size: 12px; }"
            "QComboBox::drop-down { border: none; }"
            "QComboBox QAbstractItemView { background: #1e1e2e; color: #e0e4f0; "
            "selection-background-color: #7aa2f740; }"
        )

        phase_lbl = QLabel("Fase:")
        phase_lbl.setStyleSheet("color: #9aa5ce; font-size: 12px;")
        filter_row.addWidget(phase_lbl)
        self._phase_combo = QComboBox()
        self._phase_combo.setFixedHeight(28)
        self._phase_combo.setMinimumWidth(160)
        self._phase_combo.setStyleSheet(_combo_style)
        _phase_items = [
            ("Todas las fases",   ""),
            ("Plan de web",    "plan"),
            ("Descubriendo",   "discover"),
            ("URL Selectores", "script"),
            ("✓ Publicar en web","verify"),
            ("Finalizado",     "done"),
        ]
        for label, value in _phase_items:
            self._phase_combo.addItem(label, value)
        self._phase_combo.currentIndexChanged.connect(self._on_phase_filter_changed)
        filter_row.addWidget(self._phase_combo)

        filter_row.addStretch()
        root.addLayout(filter_row)

        # ── Splitter: cards arriba, log abajo ─────────────────────────
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setStyleSheet("QSplitter::handle { background: #2a2b3d; height: 4px; }")

        # Cards
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self._cards_container = QWidget()
        self._cards_layout = QVBoxLayout(self._cards_container)
        self._cards_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._cards_layout.setSpacing(8)
        scroll.setWidget(self._cards_container)
        splitter.addWidget(scroll)

        # Empty state label
        self._empty_lbl = QLabel(
            "No hay proveedores.\nHaz clic en «+ Añadir Proveedor» para empezar."
        )
        self._empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_lbl.setStyleSheet("color: #6b6e8a; font-size: 14px; padding: 40px;")
        self._cards_layout.addWidget(self._empty_lbl)

        # Log panel
        log_widget = QWidget()
        log_layout = QVBoxLayout(log_widget)
        log_layout.setContentsMargins(0, 4, 0, 0)
        log_layout.setSpacing(2)
        log_header = QHBoxLayout()
        log_lbl = QLabel("Log")
        log_lbl.setStyleSheet("color: #9aa5ce; font-size: 11px; font-weight: 600;")
        log_header.addWidget(log_lbl)
        self._log_provider_filter = QComboBox()
        self._log_provider_filter.setFixedHeight(24)
        self._log_provider_filter.currentIndexChanged.connect(self._refresh_log_view)
        log_header.addWidget(self._log_provider_filter)

        self._log_level_filter = QComboBox()
        self._log_level_filter.setFixedHeight(24)
        self._log_level_filter.addItem("Todo", "all")
        self._log_level_filter.addItem("Info", "info")
        self._log_level_filter.addItem("Warning", "warning")
        self._log_level_filter.addItem("Error", "error")
        self._log_level_filter.currentIndexChanged.connect(self._refresh_log_view)
        log_header.addWidget(self._log_level_filter)

        log_header.addStretch()
        export_log_btn = QPushButton("Exportar")
        export_log_btn.setFixedHeight(20)
        export_log_btn.setStyleSheet(
            "QPushButton { background: transparent; color: #7aa2f7; border: none; font-size: 11px; }"
            "QPushButton:hover { color: #89b8ff; }"
        )
        export_log_btn.clicked.connect(self._on_export_logs)
        log_header.addWidget(export_log_btn)
        clear_log_btn = QPushButton("Limpiar")
        clear_log_btn.setFixedHeight(20)
        clear_log_btn.setStyleSheet(
            "QPushButton { background: transparent; color: #565876; border: none; font-size: 11px; }"
            "QPushButton:hover { color: #f7768e; }"
        )
        clear_log_btn.clicked.connect(self._on_clear_logs)
        log_header.addWidget(clear_log_btn)
        log_layout.addLayout(log_header)

        self._log = QPlainTextEdit()
        self._log.setReadOnly(True)
        self._log.setMaximumBlockCount(0)
        self._log.setStyleSheet(
            "QPlainTextEdit { background: #11111b; color: #a6adc8; font-family: Consolas, monospace; "
            "font-size: 11px; border: 1px solid #2a2b3d; border-radius: 6px; padding: 4px; }"
        )
        log_layout.addWidget(self._log)
        splitter.addWidget(log_widget)

        splitter.setSizes([420, 180])
        root.addWidget(splitter, stretch=1)

        # ── Status bar ────────────────────────────────────────────────
        self._status_bar = QStatusBar()
        self.setStatusBar(self._status_bar)

        # ── Load providers ────────────────────────────────────────────
        self._reload_providers()
        self._refresh_log_filters()
        self._refresh_log_view()
        saved_count = len(db.list_saved_providers())
        if saved_count:
            self._saved_btn.setText(f"Guardados ({saved_count})")

        # Periodic refresh for counts — active workers refresh every 3s,
        # idle providers refresh every ~15s to reduce DB contention on SMB.
        self._refresh_timer = QTimer(self)
        self._refresh_timer.timeout.connect(self._refresh_counts)
        self._refresh_timer.start(3000)
        self._idle_tick: int = 0  # counts 3s ticks; idle refresh every 5 ticks = 15s

        # Debounce log view repaints — at most one repaint per 400ms
        self._log_dirty: bool = False
        self._log_timer = QTimer(self)
        self._log_timer.setSingleShot(True)
        self._log_timer.timeout.connect(self._flush_log_view)
        self._log_timer.setInterval(400)

        # Cache of last-known (phase, status, total_urls) per provider to skip no-op repaints
        self._card_state_cache: dict[int, tuple] = {}

        # Throttle _on_discover_progress repaints: last repaint timestamp per provider
        self._discover_progress_last: dict[int, float] = {}

    # ── Provider CRUD ─────────────────────────────────────────────────

    def _reload_providers(self):
        # Clear existing cards
        for card in list(self._cards.values()):
            self._cards_layout.removeWidget(card)
            card.deleteLater()
        self._cards.clear()

        try:
            providers = db.list_providers()
        except Exception as exc:
            QMessageBox.critical(
                self,
                "Base de datos corrupta",
                f"La base de datos está dañada y no se pudo cargar.\n"
                f"Se intentará recuperar desde un backup automáticamente al reiniciar.\n\n"
                f"Detalle técnico: {exc}",
            )
            providers = []

        self._empty_lbl.setVisible(len(providers) == 0)

        all_counts = db.get_all_url_counts()
        for p in providers:
            try:
                self._add_card(p, _batch=True, _counts=all_counts.get(p.id))
            except Exception:
                continue

        self._refresh_region_combo()
        self._apply_filters()
        self._update_status_bar()

    def _refresh_region_combo(self):
        try:
            current = self._region_combo.currentData() or ""
            self._region_combo.blockSignals(True)
            self._region_combo.clear()
            self._region_combo.addItem("Todas las regiones", "")
            for r in db.list_regions():
                self._region_combo.addItem(r.upper(), r)
            idx = self._region_combo.findData(current)
            self._region_combo.setCurrentIndex(max(0, idx))
        except Exception:
            pass
        finally:
            self._region_combo.blockSignals(False)

    def _on_region_filter_changed(self):
        self._region_filter_value = self._region_combo.currentData() or ""
        self._apply_filters()

    def _on_phase_filter_changed(self):
        self._phase_filter_value = self._phase_combo.currentData() or ""
        self._apply_filters()

    def _apply_region_filter(self):
        self._apply_filters()

    def _apply_filters(self):
        for card in self._cards.values():
            region_ok = not self._region_filter_value or card.provider.region == self._region_filter_value
            phase_ok  = not self._phase_filter_value  or card.provider.phase  == self._phase_filter_value
            card.setVisible(region_ok and phase_ok)

    def _add_card(self, provider: Provider, _batch: bool = False, _counts: dict | None = None):
        # Enrich with counts
        try:
            counts = _counts if _counts is not None else db.get_url_counts(provider.id)
        except Exception:
            counts = {"total": 0, "valid": 0, "invalid": 0, "pending": 0, "selected": 0}
        provider.discovered_count = counts["total"]
        provider.verified_count = counts["valid"] + counts["invalid"]
        provider.valid_count = counts["valid"]
        provider.invalid_count = counts["invalid"]

        card = ProviderCard(provider)
        card.play_clicked.connect(self._on_play)
        card.pause_clicked.connect(self._on_pause)
        card.delete_clicked.connect(self._on_delete)
        card.card_clicked.connect(self._on_card_clicked)
        card.edit_selectors_clicked.connect(self._on_edit_selectors)
        card.scrape_script_clicked.connect(self._on_attach_scrape_script)
        card.normalize_rules_clicked.connect(self._on_attach_normalize_rules)
        card.reset_phase_clicked.connect(self._on_reset_phase)
        card.verify_mode_changed.connect(self._on_verify_mode_changed)
        card.reset_antibot_clicked.connect(self._on_reset_antibot)
        card.remove_duplicates_clicked.connect(self._on_remove_duplicates)
        card.export_for_claude_clicked.connect(self._on_export_for_claude)
        card.selection_changed.connect(self._on_card_selection_changed)
        card.save_for_later_clicked.connect(self._on_save_for_later)
        self._cards_layout.insertWidget(self._cards_layout.count() - 1, card)  # before stretch
        self._cards[provider.id] = card
        if not _batch:
            self._refresh_region_combo()
            self._apply_filters()

    def _on_add_provider(self):
        existing_regions = db.list_regions()
        dlg = AddProviderDialog(self, existing_regions=existing_regions)
        if dlg.exec():
            url, name, region = dlg.get_result()
            provider = db.create_provider(name, url)
            if region:
                db.update_provider(provider.id, region=region)
                provider = db.get_provider(provider.id) or provider
            provider = self._apply_domain_preset(provider)
            self._empty_lbl.hide()
            self._add_card(provider)
            self._refresh_log_filters()
            self._update_status_bar()

    def _on_import_to_web(self):
        from ui.import_to_web_dialog import ImportToWebDialog
        dlg = ImportToWebDialog(self)
        if dlg.exec():
            self._reload_providers()
            self._refresh_log_filters()
            self._update_status_bar()

    def _on_card_selection_changed(self, provider_id: int, checked: bool):
        if checked:
            self._selected_providers.add(provider_id)
        else:
            self._selected_providers.discard(provider_id)
        self._refresh_batch_btn()

    def _refresh_batch_btn(self):
        n = len(self._selected_providers)
        self._batch_prompt_btn.setVisible(n > 0)
        self._batch_prompt_btn.setText(f"Prompt IA ({n})")

    def _on_batch_prompt(self):
        if not self._selected_providers:
            return
        providers = [db.get_provider(pid) for pid in self._selected_providers]
        providers = [p for p in providers if p]
        if not providers:
            return

        import json as _json
        import os as _os
        from datetime import datetime

        from utils.paths import SCRIPTS_DIR as scripts_dir
        reg_path = _os.path.join(scripts_dir, "_registry.json")
        try:
            registry = _json.loads(open(reg_path).read()) if _os.path.exists(reg_path) else {}
        except Exception:
            registry = {}

        lines = []
        lines.append("# KingStar Discover — Prompt IA por lote\n\n")
        lines.append(f"> Generado: {datetime.now().strftime('%Y-%m-%d %H:%M')} — {len(providers)} proveedor(es)\n\n")
        lines.append("---\n\n")

        for provider in providers:
            pid = provider.id
            domain = provider.domain
            reg_entry = registry.get(domain, {})
            existing_tier = reg_entry.get("tier")
            existing_script_path = reg_entry.get("script_path", "")
            existing_test_url = reg_entry.get("test_url", "")

            urls_obj = db.get_urls(pid)
            sample_urls = [u.url for u in urls_obj[:8]]

            lines.append(f"## Proveedor: {domain} (ID={pid})\n\n")
            lines.append(f"- URL base: {provider.url}\n")
            lines.append(f"- URLs descubiertas: {provider.discovered_count}\n")
            lines.append(f"- Tier actual en registry: {existing_tier or 'ninguno'}\n")
            if existing_script_path:
                lines.append(f"- Script guardado: `{existing_script_path}`\n")
            lines.append("\n")

            if sample_urls:
                lines.append("URLs de muestra:\n")
                for i, u in enumerate(sample_urls):
                    lines.append(f"  {i+1}. {u}\n")
                lines.append("\n")

            sel = provider.selectors
            if sel:
                lines.append("Selectores CSS del Plan:\n")
                for k, v in sel.items():
                    if isinstance(v, str) and v:
                        lines.append(f"  - {k}: `{v}`\n")
                lines.append("\n")

            lines.append(f"**Instrucción para {domain}:**\n\n")
            if existing_script_path and _os.path.exists(existing_script_path):
                test_url = existing_test_url or (sample_urls[0] if sample_urls else provider.url)
                lines.append(
                    f"Ya existe un script en `{existing_script_path}` (tier{existing_tier}). "
                    f"Pruébalo primero contra `{test_url}` en Docker. "
                    f"Si funciona, salta a PASO REGISTRAR. Si falla, empieza por tier{existing_tier}.\n\n"
                )
            else:
                lines.append(
                    f"No hay script previo para {domain}. Probar en orden: Tier1 → Tier2 → Tier3 → Tier4.\n"
                    f"Guardar el que funcione en `{scripts_dir}/tierN/{domain}.py`.\n\n"
                )
            lines.append("---\n\n")

        lines.append(
            _BATCH_TIER_INSTRUCTIONS
            .replace("{scripts_dir}", scripts_dir)
            .replace("{{", "{")
            .replace("}}", "}")
        )

        content = "".join(lines)
        out_dir = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "prompts_ia")
        _os.makedirs(out_dir, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = _os.path.join(out_dir, f"batch_{ts}.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)

        from ui.script_creator_dialog import _AIContextDialog
        dlg = _AIContextDialog(content, f"Lote {len(providers)} proveedores", self)
        dlg.exec()

    def _apply_domain_preset(self, provider: Provider) -> Provider:
        """Apply domain-specific starter config after provider creation."""
        domain = str(provider.domain or "").lower()

        if "mediamarkt" not in domain:
            return provider

        selectors = {
            "sel_container": (
                "article[data-test='mms-product-tile'], "
                "li[data-test='mms-product-tile'], "
                "article.mms-product-tile"
            ),
            "sel_nombre": (
                "[data-test='mms-product-title'], "
                ".mms-product-tile__title, "
                "h2 a span"
            ),
            "sel_precio": (
                "[data-test='mms-product-price'], "
                ".mms-price, "
                ".price"
            ),
            "sel_imagen": "img[src]",
            "sel_precio_ficha": "[data-test='mms-product-price'], .mms-price, .price",
            "next_page_selector": "a[rel='next'], [aria-label*='Siguiente' i], [data-test*='next' i]",
        }

        normalize = {
            "nombre": [{"op": "strip"}, {"op": "collapse_spaces"}],
            "precio": [
                {"op": "remove_chars", "chars": " \u00a0\u20acEUR"},
                {"op": "take_first_price"},
            ],
        }

        db.update_provider(
            provider.id,
            selectors_json=json.dumps(selectors, ensure_ascii=False),
            normalize_json=json.dumps(normalize, ensure_ascii=False, indent=2),
            normalize_json_name="mediamarkt.default.json",
        )

        updated = db.get_provider(provider.id)
        self._status_bar.showMessage(
            "Preset MediaMarkt aplicado: selectores y normalización base cargados.",
            7000,
        )
        return updated or provider

    def _on_delete(self, provider_id: int):
        # Stop worker if running
        if provider_id in self._workers:
            self._workers[provider_id].request_stop()
            self._workers[provider_id].wait(3000)
            del self._workers[provider_id]

        db.delete_provider(provider_id)
        card = self._cards.pop(provider_id, None)
        if card:
            self._cards_layout.removeWidget(card)
            card.deleteLater()

        if not self._cards:
            self._empty_lbl.show()
        self._refresh_log_filters()
        self._refresh_log_view()
        self._update_status_bar()

    def _on_card_clicked(self, provider_id: int):
        provider = db.get_provider(provider_id)
        if not provider:
            return

        if provider.phase in (Phase.DONE, Phase.EXPORTED):
            # Show export dialog
            dlg = ExportDialog(provider, self)
            dlg.exec()
            self._refresh_card(provider_id)
        elif provider.phase in (Phase.DISCOVER, Phase.VERIFY) or provider.discovered_count > 0:
            # Show URL editor
            dlg = UrlEditorDialog(provider, self)
            dlg.exec()
            self._refresh_card(provider_id)

    # ── Play / Pause ──────────────────────────────────────────────────

    def _on_play(self, provider_id: int):
        provider = db.get_provider(provider_id)
        if not provider:
            return

        # Resume existing worker if still alive and paused
        if provider_id in self._workers:
            w = self._workers[provider_id]
            if w.isRunning() and isinstance(w, (DiscoverWorker, VerifyWorker)):
                w.request_resume()
                self._refresh_card(provider_id)
                return
            elif not w.isRunning():
                # Worker muerto — limpiar para que se pueda crear uno nuevo
                del self._workers[provider_id]

        # Start new worker based on phase
        if provider.phase == Phase.PLAN:
            self._start_plan(provider)
        elif provider.phase == Phase.DISCOVER:
            self._start_discover(provider)
        elif provider.phase == Phase.SCRIPT:
            dlg = ScriptCreatorDialog(provider, self)
            dlg.exec()
            self._refresh_card(provider.id)
            # Tras guardar el script en modo normal se pasa a VERIFY (subir a web)
            updated = db.get_provider(provider.id)
            if updated and updated.phase == Phase.VERIFY and updated.status == Status.IDLE:
                self._start_upload(updated)
        elif provider.phase == Phase.VERIFY:
            self._start_upload(provider)

    def _on_pause(self, provider_id: int):
        if provider_id in self._workers:
            w = self._workers[provider_id]
            if hasattr(w, "request_pause"):
                w.request_pause()
            else:
                w.request_stop()
        db.update_provider(provider_id, status=Status.PAUSED)
        self._refresh_card(provider_id)

    # ── Worker launchers ──────────────────────────────────────────────

    def _start_plan(self, provider: Provider):
        worker = PlanWorker(provider.id, provider.url)
        worker.status_msg.connect(lambda msg, pid=provider.id: self._on_worker_msg(pid, msg))
        worker.finished_ok.connect(lambda pid=provider.id: self._on_worker_done(pid))
        worker.error.connect(lambda msg, pid=provider.id: self._on_worker_error(pid, msg))
        self._workers[provider.id] = worker
        worker.start()
        self._refresh_card(provider.id)

    def _start_discover(self, provider: Provider):
        worker = DiscoverWorker(
            provider.id,
            provider.url,
            provider.selectors,
            provider.crawl_state if provider.crawl_state else None,
        )
        worker.url_found.connect(lambda url, desc, pid=provider.id: self._on_url_found_throttled(pid))
        worker.progress.connect(lambda v, t, pid=provider.id: self._on_discover_progress(pid, v, t))
        worker.status_msg.connect(lambda msg, pid=provider.id: self._on_worker_msg(pid, msg))
        worker.captcha_detected.connect(lambda pid=provider.id: self._on_captcha(pid))
        worker.finished_ok.connect(lambda pid=provider.id: self._on_worker_done(pid))
        worker.error.connect(lambda msg, pid=provider.id: self._on_worker_error(pid, msg))
        worker.excel_snapshot.connect(lambda path, pid=provider.id: self._on_excel_snapshot(path, pid))
        # script_threshold_reached intentionally not connected — dialog opened manually
        self._workers[provider.id] = worker
        worker.start()
        self._refresh_card(provider.id)

    def _start_upload(self, provider: Provider):
        """Upload all pending URLs for a provider to Open Profit, then mark as DONE."""
        pid = provider.id
        domain = provider.domain
        db.update_provider(pid, status=Status.RUNNING)
        self._refresh_card(pid)
        self._status_bar.showMessage(f"Subiendo URLs de {domain} a Open Profit…", 8000)

        # Los callbacks se llaman desde un thread daemon. En Windows (y en general)
        # tocar Qt fuera del hilo principal crashea. QTimer.singleShot(0, fn)
        # encola fn en el event loop del hilo principal de forma segura.
        def _gui(fn):
            QTimer.singleShot(0, fn)

        def _on_progress(done: int, total: int):
            _gui(lambda: (
                self._status_bar.showMessage(f"{domain}: {done}/{total} URLs subidas…", 5000),
                self._append_worker_log(pid, f"{done}/{total} URLs subidas…"),
            ))

        def _on_done(n: int):
            def _apply():
                db.update_provider(pid, phase=Phase.DONE, status=Status.IDLE)
                self._refresh_card(pid)
                self._update_status_bar()
                msg = f"✓ {domain}: {n} URLs subidas a Open Profit." if n else f"✓ {domain}: sin URLs pendientes."
                self._status_bar.showMessage(msg, 12000)
                self._append_worker_log(pid, msg)
            _gui(_apply)

        def _on_error(msg: str):
            def _apply():
                db.update_provider(pid, status=Status.ERROR, error_msg=msg)
                self._refresh_card(pid)
                self._update_status_bar()
                self._status_bar.showMessage(f"Aviso: Upload {domain}: {msg}", 10000)
                self._append_worker_log(pid, f"Aviso: {msg}", level="error")
            _gui(_apply)

        upload_pending_urls(pid, domain,
                            on_progress=_on_progress,
                            on_done=_on_done,
                            on_error=_on_error)


    def _start_verify(self, provider: Provider):
        # Keep for any legacy code paths; redirects to _start_upload
        self._start_upload(provider)

    # ── Worker callbacks ──────────────────────────────────────────────

    def _on_discover_progress(self, provider_id: int, cat_idx: int, total_cats: int):
        card = self._cards.get(provider_id)
        if card:
            card.set_discover_progress(cat_idx, total_cats)
        # Throttle DB reads: repaint at most every 3 s per provider
        now = time.monotonic()
        if now - self._discover_progress_last.get(provider_id, 0) >= 3.0:
            self._discover_progress_last[provider_id] = now
            self._refresh_card(provider_id)

    def _on_url_found_throttled(self, provider_id: int):
        now = time.monotonic()
        if now - self._discover_progress_last.get(provider_id, 0) >= 3.0:
            self._discover_progress_last[provider_id] = now
            self._refresh_card(provider_id)

    def _on_worker_msg(self, provider_id: int, msg: str):
        self._status_bar.showMessage(msg, 5000)
        self._append_worker_log(provider_id, msg)

    def _on_worker_done(self, provider_id: int):
        finished_worker = self._workers.pop(provider_id, None)
        from workers.plan_worker import PlanWorker as _PlanWorker
        was_plan = isinstance(finished_worker, _PlanWorker)
        self._refresh_card(provider_id)
        self._update_status_bar()

        # Auto-start next phase
        provider = db.get_provider(provider_id)
        if not provider:
            return
        # Plan worker just confirmed selectors → leave in DISCOVER, don't auto-advance to SCRIPT
        if was_plan:
            return
        if provider.phase == Phase.DISCOVER and provider.status == Status.IDLE:
            domain = provider.domain
            had_initial = self._initial_publish_done.get(provider_id, False)

            if provider.has_scrape_script:
                # IA already saved the script at threshold → upload remaining URLs → DONE.
                if had_initial:
                    self._append_worker_log(provider_id, f"Script ya guardado. Subiendo URLs restantes de {domain}…")
                else:
                    self._status_bar.showMessage(f"Script listo. Subiendo URLs de {domain}…", 8000)
                self._start_upload(provider)
            else:
                # No script yet → park at SCRIPT so the user/IA can create one.
                db.update_provider(provider_id, phase=Phase.SCRIPT)
                self._refresh_card(provider_id)
                self._status_bar.showMessage(
                    f"✓ Discover terminado para {domain}. Crea el script para continuar.", 10000
                )
        elif provider.phase == Phase.VERIFY and provider.status == Status.IDLE:
            self._start_upload(provider)

    def _on_worker_error(self, provider_id: int, msg: str):
        self._append_worker_log(provider_id, msg, level="error")
        db.update_provider(provider_id, status=Status.ERROR, error_msg=msg)
        self._workers.pop(provider_id, None)
        self._refresh_card(provider_id)
        self._update_status_bar()

    def _on_edit_selectors(self, provider_id: int):
        """Reopen browser so user can re-pick selectors without losing categories."""
        provider = db.get_provider(provider_id)
        if not provider:
            return
        if provider_id in self._workers and self._workers[provider_id].isRunning():
            QMessageBox.warning(self, "En ejecución", "Para el proceso antes de editar selectores.")
            return
        db.update_provider(provider_id, phase=Phase.PLAN, status=Status.IDLE)
        self._refresh_card(provider_id)
        self._start_plan(provider)

    # ── Template dialog ────────────────────────────────────────────────────

    def _show_template_editor(self, title: str, initial: str, file_filter: str) -> str | None:
        """Show an editor pre-filled with `initial`. Returns final text or None."""
        dlg = QDialog(self)
        dlg.setWindowTitle(title)
        dlg.setMinimumSize(640, 460)
        dlg.setStyleSheet(
            "QDialog { background:#1e1e2e; color:#e0e4f0; }"
            "QTextEdit { background:#181825; color:#e0e4f0; border:1px solid #414868;"
            " border-radius:6px; padding:8px; font-family:Consolas,monospace; font-size:11px; }"
        )
        lay = QVBoxLayout(dlg)
        info = QLabel("Edita si necesitas y pulsa <b>Usar</b> para aplicar, o <b>Archivo…</b> para cargar desde disco.")
        info.setStyleSheet("color:#9aa5ce; font-size:11px;")
        info.setWordWrap(True)
        lay.addWidget(info)
        ed = QTextEdit()
        ed.setPlainText(initial)
        lay.addWidget(ed)
        btns = QDialogButtonBox()
        use_btn  = btns.addButton("Usar", QDialogButtonBox.ButtonRole.AcceptRole)
        file_btn = btns.addButton("Archivo…", QDialogButtonBox.ButtonRole.ActionRole)
        btns.addButton("Cancelar", QDialogButtonBox.ButtonRole.RejectRole)
        btns.rejected.connect(dlg.reject)
        use_btn.clicked.connect(dlg.accept)

        _file_result: list[str] = []

        def _load_file():
            path, _ = QFileDialog.getOpenFileName(dlg, "Cargar archivo", "", file_filter)
            if path:
                try:
                    _file_result.append(Path(path).read_text(encoding="utf-8-sig"))
                    dlg.accept()
                except Exception as exc:
                    QMessageBox.warning(dlg, "Error", str(exc))

        file_btn.clicked.connect(_load_file)
        lay.addWidget(btns)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        return _file_result[0] if _file_result else ed.toPlainText()

    def _on_attach_scrape_script(self, provider_id: int):
        provider = db.get_provider(provider_id)
        if not provider:
            return
        if provider_id in self._workers and self._workers[provider_id].isRunning():
            QMessageBox.warning(self, "En ejecución", "Para el proceso antes de cambiar el script.")
            return

        action = self._resolve_attachment_action(
            title="Script de scraping",
            current_name=provider.scrape_script_name or ("script actual" if provider.has_scrape_script else ""),
            has_current=provider.has_scrape_script,
        )
        if action == "cancel":
            return
        if action == "remove":
            db.update_provider(provider_id, scrape_script="", scrape_script_name="", scrape_script_version=0)
            self._refresh_card(provider_id)
            return

        # ── Elegir fuente: plantilla Carrefour, archivo, o editar en blanco ──
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background:#1e1e2e; color:#e0e4f0; border:1px solid #2a2b3d; }"
            "QMenu::item:selected { background:#7aa2f740; }"
        )
        act_carrefour = menu.addAction("Plantilla Carrefour (plan JSON)")
        act_file      = menu.addAction("Cargar desde archivo .py / .json")
        act_blank     = menu.addAction("Editar script en blanco")
        chosen = menu.exec(self.cursor().pos())
        if chosen is None:
            return

        if chosen is act_carrefour:
            initial = _TPL_CARREFOUR_SCRIPT
            name    = "carrefour_plan.json"
            ffilter = "JSON/Python (*.json *.py)"
        elif chosen is act_file:
            path, _ = QFileDialog.getOpenFileName(self, "Cargar script .py / .json",
                                                   provider.domain + ".py", "JSON/Python (*.json *.py)")
            if not path:
                return
            try:
                content = Path(path).read_text(encoding="utf-8-sig")
                ast.parse(content) if path.endswith(".py") else json.loads(content)
            except Exception as exc:
                QMessageBox.warning(self, "Archivo inválido", str(exc))
                return
            db.update_provider(provider_id, scrape_script=content,
                               scrape_script_name=Path(path).name, scrape_script_version=0)
            self._refresh_card(provider_id)
            return
        else:  # blank
            initial = ""
            name    = provider.domain + ".json"
            ffilter = "JSON/Python (*.json *.py)"

        content = self._show_template_editor("Script / Plan de scraping", initial, ffilter)
        if content is None:
            return
        try:
            # Accept both plain Python and JSON plan
            try:
                json.loads(content)
            except json.JSONDecodeError:
                ast.parse(content)
        except Exception as exc:
            QMessageBox.warning(self, "Contenido inválido", str(exc))
            return

        # Deep format validation
        from utils.format_guide import validate_scrape_script
        errs = validate_scrape_script(content)
        if errs:
            msg = "\n".join(f"• {e}" for e in errs)
            reply = QMessageBox.warning(
                self,
                "Advertencias de formato del script",
                f"Se encontraron {len(errs)} problema(s) de formato:\n\n{msg}\n\n"
                "¿Guardar igualmente?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        db.update_provider(provider_id, scrape_script=content.strip(),
                           scrape_script_name=name, scrape_script_version=0)
        self._refresh_card(provider_id)

    def _on_attach_normalize_rules(self, provider_id: int):
        provider = db.get_provider(provider_id)
        if not provider:
            return
        if provider_id in self._workers and self._workers[provider_id].isRunning():
            QMessageBox.warning(self, "En ejecución", "Para el proceso antes de cambiar la normalización.")
            return

        action = self._resolve_attachment_action(
            title="Normalización JSON",
            current_name=provider.normalize_json_name or ("normalización actual" if provider.has_normalize_rules else ""),
            has_current=provider.has_normalize_rules,
        )
        if action == "cancel":
            return
        if action == "remove":
            db.update_provider(provider_id, normalize_json="{}", normalize_json_name="")
            self._refresh_card(provider_id)
            return

        # ── Elegir fuente: plantilla, archivo, o editar ────────────────────
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background:#1e1e2e; color:#e0e4f0; border:1px solid #2a2b3d; }"
            "QMenu::item:selected { background:#7aa2f740; }"
        )
        act_tpl  = menu.addAction("Plantilla de normalización")
        act_file = menu.addAction("Cargar desde archivo .json")
        act_edit = menu.addAction("Editar JSON en blanco")
        chosen = menu.exec(self.cursor().pos())
        if chosen is None:
            return

        if chosen is act_tpl:
            initial = _TPL_NORMALIZE
            name    = "normalize.json"
        elif chosen is act_file:
            path, _ = QFileDialog.getOpenFileName(self, "Cargar reglas .json",
                                                   provider.domain + ".json", "JSON (*.json)")
            if not path:
                return
            try:
                content = Path(path).read_text(encoding="utf-8-sig")
                load_normalize_rules(content)
            except Exception as exc:
                QMessageBox.warning(self, "JSON inválido", str(exc))
                return
            db.update_provider(provider_id, normalize_json=content.strip() or "{}",
                               normalize_json_name=Path(path).name)
            self._refresh_card(provider_id)
            return
        else:
            initial = "{}"
            name    = provider.domain + ".json"

        content = self._show_template_editor("Reglas de normalización (JSON)", initial, "JSON (*.json)")
        if content is None:
            return
        try:
            load_normalize_rules(content)
        except Exception as exc:
            QMessageBox.warning(self, "JSON inválido", str(exc))
            return

        # Deep format validation
        from utils.format_guide import validate_normalize_rules
        errs = validate_normalize_rules(content)
        if errs:
            msg = "\n".join(f"• {e}" for e in errs)
            reply = QMessageBox.warning(
                self,
                "Advertencias de formato de normalización",
                f"Se encontraron {len(errs)} problema(s) de formato:\n\n{msg}\n\n"
                "¿Guardar igualmente?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        db.update_provider(provider_id, normalize_json=content.strip() or "{}",
                           normalize_json_name=name)
        self._refresh_card(provider_id)

    def _on_save_for_later(self, provider_id: int):
        """Park a provider — remove from main list, keep all data intact."""
        # Stop any running worker first
        if provider_id in self._workers:
            w = self._workers[provider_id]
            if w.isRunning():
                w.request_stop()
                w.wait(2000)
            self._workers.pop(provider_id)

        db.set_provider_saved(provider_id, True)

        card = self._cards.pop(provider_id, None)
        if card:
            self._cards_layout.removeWidget(card)
            card.deleteLater()

        if not self._cards:
            self._empty_lbl.show()

        saved_count = len(db.list_saved_providers())
        self._saved_btn.setText(f"Guardados ({saved_count})" if saved_count else "Guardados")
        self._apply_filters()
        self._update_status_bar()
        self._status_bar.showMessage("Proveedor aparcado. Recupéralo en «Guardados».", 6000)

    def _on_saved_urls(self):
        from ui.saved_urls_dialog import SavedProvidersDialog
        dlg = SavedProvidersDialog(self)
        dlg.provider_restored.connect(self._on_provider_restored)
        dlg.exec()
        # Refresh count badge after dialog closes
        saved_count = len(db.list_saved_providers())
        self._saved_btn.setText(f"Guardados ({saved_count})" if saved_count else "Guardados")

    def _on_provider_restored(self, provider_id: int):
        """Add a restored provider back into the main list."""
        provider = db.get_provider(provider_id)
        if not provider:
            return
        counts = db.get_url_counts(provider_id)
        provider.discovered_count = counts["total"]
        provider.verified_count = counts["valid"] + counts["invalid"]
        provider.valid_count = counts["valid"]
        provider.invalid_count = counts["invalid"]
        self._empty_lbl.hide()
        self._add_card(provider)
        self._refresh_log_filters()
        self._update_status_bar()
        self._status_bar.showMessage(f"{provider.domain} restaurado a la lista principal.", 5000)

    def _on_server_settings(self):
        current = get_server_url()
        value, ok = QInputDialog.getText(
            self,
            "Backend de dominio",
            "URL del backend para sincronizar configs de dominio (vacío = desactivar):",
            text=current,
        )
        if not ok:
            return
        set_server_url(value)
        self._status_bar.showMessage(
            f"Backend de dominio: {get_server_url() or 'desactivado'}",
            5000,
        )

    def _on_verify_mode_changed(self, provider_id: int, mode: str):
        """Called when the per-provider verify mode button is clicked in a card."""
        _desc = {
            "local":    "Chrome real (stealth anti-bot)",
            "headless": "Headless — rápido, revela bloqueos",
            "docker":   "Docker — contenedor dedicado, imagen de worker, no conecta al backend",
        }
        self._status_bar.showMessage(
            f"[{provider_id}] Modo verificación → {_desc.get(mode, mode)}",
            6000,
        )

    def _on_reset_antibot(self, provider_id: int):
        count = db.reset_antibot_urls(provider_id)
        self._refresh_card(provider_id)
        self._status_bar.showMessage(f"{count} URLs anti-bot reseteadas — puedes reanudar la verificación.", 6000)

    def _on_remove_duplicates(self, provider_id: int):
        count = db.remove_duplicate_urls(provider_id)
        self._refresh_card(provider_id)
        self._status_bar.showMessage(
            f"{count} URLs duplicadas eliminadas." if count else "No se encontraron URLs duplicadas.",
            6000,
        )

    def _on_reset_phase(self, provider_id: int, phase_name: str):
        """Reset provider to a previous phase and auto-start it."""
        provider = db.get_provider(provider_id)
        if not provider:
            return
        if provider_id in self._workers:
            w = self._workers[provider_id]
            if w.isRunning():
                w.request_stop()
                w.wait(3000)
            self._workers.pop(provider_id)

        labels = {
            "plan": "Selectores",
            "discover": "Descubrimiento",
            "script": "Creación Script",
            "verify": "Subir a web",
            "done": "Finalizado",
        }
        dst = labels.get(phase_name, phase_name)
        if phase_name == "done":
            confirm = QMessageBox.question(
                self,
                "Marcar como finalizado",
                f"¿Marcar '{provider.name}' como Finalizado?\n"
                "Puedes deshacer esto volviendo a cualquier fase anterior.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
        else:
            confirm = QMessageBox.question(
                self,
                "Confirmar cambio de fase",
                f"Vas a volver a la fase: {dst}.\n"
                "Esto puede reiniciar progreso de la fase actual.\n\n"
                "¿Quieres continuar?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
        if confirm != QMessageBox.StandardButton.Yes:
            return

        if phase_name == "plan":
            db.update_provider(provider_id, phase=Phase.PLAN, status=Status.IDLE)
            self._refresh_card(provider_id)
            provider = db.get_provider(provider_id)
            self._start_plan(provider)

        elif phase_name == "discover":
            # Reset completed_cat_idx so all categories get processed again
            import json as _json
            state = provider.crawl_state or {}
            state["completed_cat_idx"] = -1
            state["listing_pages"] = []
            db.update_provider(provider_id,
                               phase=Phase.DISCOVER,
                               status=Status.IDLE,
                               crawl_state_json=_json.dumps(state, ensure_ascii=False))
            self._refresh_card(provider_id)
            provider = db.get_provider(provider_id)
            self._start_discover(provider)

        elif phase_name == "script":
            db.update_provider(provider_id, phase=Phase.SCRIPT, status=Status.IDLE)
            self._refresh_card(provider_id)
            provider = db.get_provider(provider_id)
            dlg = ScriptCreatorDialog(provider, self)
            dlg.exec()
            self._refresh_card(provider_id)
            updated = db.get_provider(provider_id)
            if updated and updated.phase == Phase.VERIFY and updated.status == Status.IDLE:
                self._start_upload(updated)

        elif phase_name == "verify":
            db.update_provider(provider_id, phase=Phase.VERIFY, status=Status.IDLE)
            self._refresh_card(provider_id)
            provider = db.get_provider(provider_id)
            self._start_upload(provider)

        elif phase_name == "done":
            db.update_provider(provider_id, phase=Phase.DONE, status=Status.IDLE)
            self._refresh_card(provider_id)
            self._status_bar.showMessage(f"✓ {provider.name} marcado como Finalizado.", 5000)

    def _on_discover_threshold(self, provider_id: int):
        provider = db.get_provider(provider_id)
        if not provider or provider.has_scrape_script:
            return
        dlg = ScriptCreatorDialog(provider, self, auto_mode=True)
        dlg.exec()
        updated = db.get_provider(provider_id)
        if updated and updated.has_scrape_script:
            self._auto_publish_initial(provider_id)

    def _auto_publish_initial(self, provider_id: int):
        provider = db.get_provider(provider_id)
        if not provider:
            return
        d = provider.domain

        def _gui(fn):
            QTimer.singleShot(0, fn)

        upload_pending_urls(
            provider_id,
            d,
            on_progress=lambda done, total: _gui(
                lambda: self._status_bar.showMessage(f"Publicando {d}: {done}/{total} URLs…", 3000)
            ),
            on_done=lambda n, pid=provider_id: _gui(
                lambda: self._on_initial_publish_ok(pid, n)
            ),
            on_error=lambda msg: _gui(
                lambda: self._status_bar.showMessage(f"Aviso: Auto-publicación fallida: {msg}", 10000)
            ),
        )

    def _on_initial_publish_ok(self, provider_id: int, n: int):
        self._initial_publish_done[provider_id] = True
        provider = db.get_provider(provider_id)
        name = provider.domain if provider else str(provider_id)
        self._status_bar.showMessage(
            f"✓ {name} publicado ({n} URLs). URLs restantes se subirán al terminar.", 12000
        )

    def _on_captcha(self, provider_id: int):
        QMessageBox.warning(
            self,
            "CAPTCHA detectado",
            "Se ha detectado un CAPTCHA o bloqueo.\n"
            "Resuélvelo manualmente en el navegador y pulsa Play para continuar.",
        )

    def _on_excel_snapshot(self, path: str, provider_id: int | None = None):
        import os as _os
        if provider_id is not None:
            self._last_excel_paths[provider_id] = path
        basename = _os.path.basename(path)
        self._status_bar.showMessage(
            f"Excel en vivo actualizado: {basename}  — Doble clic aquí para abrir", 12000
        )
        if provider_id is not None:
            self._append_worker_log(
                provider_id,
                f"Excel en vivo: {path}",
            )
        # Refresh cards so "Abrir Excel en vivo" button state updates
        if provider_id is not None:
            card = self._cards.get(provider_id)
            if card:
                card.set_live_excel_path(path)

    # ── Refresh helpers ───────────────────────────────────────────────

    def _refresh_card(self, provider_id: int):
        try:
            provider = db.get_provider(provider_id)
            if not provider:
                return
            counts = db.get_url_counts(provider_id)
            provider.discovered_count = counts["total"]
            provider.verified_count = counts["valid"] + counts["invalid"]
            provider.valid_count = counts["valid"]
            provider.invalid_count = counts["invalid"]
            # Invalidate cache so periodic tick doesn't skip this card after an event
            self._card_state_cache.pop(provider_id, None)
            card = self._cards.get(provider_id)
            if card:
                card.refresh(provider)
                region_ok = not self._region_filter_value or provider.region == self._region_filter_value
                phase_ok  = not self._phase_filter_value  or provider.phase  == self._phase_filter_value
                card.setVisible(region_ok and phase_ok)
        except Exception:
            pass

    def _refresh_counts(self):
        """Periodic smart refresh — one batch query, only repaint cards that changed."""
        self._idle_tick += 1
        do_idle = (self._idle_tick % 5) == 0  # idle providers refresh every ~10s

        try:
            active_pids = set(self._workers.keys())
            pids_to_check = set(self._cards.keys())
            if not do_idle:
                # On fast ticks only refresh cards with a running/paused worker
                pids_to_check = pids_to_check & active_pids
            if not pids_to_check:
                return

            # One batch query for all URL counts
            all_counts = db.get_all_url_counts()
            # One query for all provider rows (lightweight)
            all_providers = {p.id: p for p in db.list_providers()}

            for pid in pids_to_check:
                if pid not in self._cards:
                    continue
                provider = all_providers.get(pid)
                if not provider:
                    continue
                counts = all_counts.get(pid, {"total": 0, "valid": 0, "invalid": 0, "pending": 0})
                provider.discovered_count = counts["total"]
                provider.verified_count   = counts["valid"] + counts["invalid"]
                provider.valid_count      = counts["valid"]
                provider.invalid_count    = counts["invalid"]

                # Skip repaint if nothing visible has changed
                key = (provider.phase, provider.status, counts["total"], counts["valid"], counts["invalid"])
                if self._card_state_cache.get(pid) == key:
                    continue
                self._card_state_cache[pid] = key

                card = self._cards.get(pid)
                if card:
                    card.refresh(provider)
                    region_ok = not self._region_filter_value or provider.region == self._region_filter_value
                    phase_ok  = not self._phase_filter_value  or provider.phase  == self._phase_filter_value
                    card.setVisible(region_ok and phase_ok)

            self._update_status_bar()
        except Exception as exc:
            msg = str(exc).lower()
            if ("malformed" in msg or "corrupt" in msg) and not self._db_corruption_notified:
                self._db_corruption_notified = True
                self._refresh_timer.stop()
                QMessageBox.critical(
                    self,
                    "Base de datos corrupta",
                    "Se detectó corrupción en la base de datos durante la ejecución.\n\n"
                    "La app intentó recuperarse automáticamente desde el último backup.\n"
                    "Cierra y vuelve a abrir KingStar Discover para continuar.\n\n"
                    f"Detalle: {exc}",
                )
                self._refresh_timer.start(2000)

    def _resolve_attachment_action(self, title: str, current_name: str, has_current: bool) -> str:
        if not has_current:
            return "replace"

        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setText(f"Ya hay un archivo cargado: {current_name}")
        replace_btn = box.addButton("Reemplazar", QMessageBox.ButtonRole.AcceptRole)
        remove_btn = box.addButton("Quitar", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton("Cancelar", QMessageBox.ButtonRole.RejectRole)
        box.exec()

        if box.clickedButton() is replace_btn:
            return "replace"
        if box.clickedButton() is remove_btn:
            return "remove"
        return "cancel"

    @staticmethod
    def _infer_log_level(message: str) -> str:
        text = str(message or "")
        lowered = text.lower()
        if "✗" in text or "error" in lowered:
            return "error"
        if "Aviso:" in text or "warning" in lowered or "bloquea" in lowered:
            return "warning"
        return "info"

    def _append_worker_log(self, provider_id: int, message: str, level: str | None = None):
        db.add_worker_log(provider_id, level or self._infer_log_level(message), message)
        # Debounce: mark log dirty and let the timer flush at most every 400ms
        self._log_dirty = True
        if not self._log_timer.isActive():
            self._log_timer.start()

    def _flush_log_view(self):
        """Called by the debounce timer — actually repaints the log widget."""
        if self._log_dirty:
            self._log_dirty = False
            self._refresh_log_view(scroll_to_bottom=True)

    def _refresh_log_filters(self):
        current_provider = self._log_provider_filter.currentData() if hasattr(self, "_log_provider_filter") else None
        providers = db.list_providers()
        self._log_provider_filter.blockSignals(True)
        self._log_provider_filter.clear()
        self._log_provider_filter.addItem("Todos", None)
        selected_index = 0
        for idx, provider in enumerate(providers, start=1):
            self._log_provider_filter.addItem(provider.domain, provider.id)
            if provider.id == current_provider:
                selected_index = idx
        self._log_provider_filter.setCurrentIndex(selected_index)
        self._log_provider_filter.blockSignals(False)

    def _build_log_lines(self) -> list[str]:
        try:
            provider_id = self._log_provider_filter.currentData()
            level = self._log_level_filter.currentData()
            providers = {provider.id: provider.domain for provider in db.list_providers()}
            entries = db.list_worker_logs(provider_id=provider_id, level=level, limit=500)
            return [
                f"[{entry['created_at']}] [{str(entry['level']).upper()}] [{providers.get(entry['provider_id'], entry['provider_id'])}] {entry['message']}"
                for entry in entries
            ]
        except Exception as exc:
            return [f"[ERROR] No se pudo cargar el log: {exc}"]

    def _refresh_log_view(self, *_, scroll_to_bottom: bool = False):
        try:
            self._log.setPlainText("\n".join(self._build_log_lines()))
            if scroll_to_bottom:
                self._log.verticalScrollBar().setValue(self._log.verticalScrollBar().maximum())
        except Exception:
            pass

    def _on_clear_logs(self):
        provider_id = self._log_provider_filter.currentData()
        scope = "todos los proveedores" if provider_id is None else self._log_provider_filter.currentText()
        reply = QMessageBox.question(
            self,
            "Limpiar logs",
            f"¿Eliminar los logs de {scope}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        db.clear_worker_logs(provider_id=provider_id)
        self._refresh_log_view()

    def _on_export_logs(self):
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Exportar logs",
            "kingstar_discover_logs.txt",
            "Texto (*.txt)",
        )
        if not path:
            return
        try:
            Path(path).write_text("\n".join(self._build_log_lines()), encoding="utf-8")
            self._status_bar.showMessage(f"Logs exportados a {path}", 5000)
        except Exception as exc:
            QMessageBox.warning(self, "Exportación fallida", f"No se pudieron exportar los logs:\n{exc}")

    def _update_status_bar(self):
        providers = db.list_providers()
        running = sum(1 for p in providers if p.status == Status.RUNNING)
        paused = sum(1 for p in providers if p.status == Status.PAUSED)
        done = sum(1 for p in providers if p.phase in (Phase.DONE, Phase.EXPORTED))
        self._status_bar.showMessage(
            f"  {len(providers)} proveedores  ·  {running} activos  ·  "
            f"‖ {paused} en pausa  ·  ✓ {done} completados"
        )

    def _on_export_for_claude(self, provider_id: int):
        """Generate a scraper_<domain>.md file ready to paste into Claude Code."""
        provider = db.get_provider(provider_id)
        if not provider:
            return

        all_urls = db.get_urls(provider_id)
        valid_urls = [u for u in all_urls if u.is_valid is not False]
        sample_urls = valid_urls[:10]
        all_upload_urls = [u.url for u in valid_urls]

        url_lines = "\n".join(f"- {u.url}" for u in sample_urls) if sample_urls else "(sin URLs aún)"
        total_urls = len(all_upload_urls)

        selectors_json = provider.selectors_json or "{}"
        server_url = get_server_url() or "http://localhost:8000"
        script_current = provider.scrape_script.strip() if provider.has_scrape_script else "(sin script)"
        norm_current = provider.normalize_json.strip() if provider.has_normalize_rules else "{}"

        import json as _json
        urls_json_str = _json.dumps(all_upload_urls[:200], ensure_ascii=False, indent=2)
        first_url = sample_urls[0].url if sample_urls else "URL_TEST"

        content = f"""\
=== PROTOCOLO SCRAPER AGÉNTICO KINGSTAR → OPEN PROFIT ===

Tienda:    {provider.domain}
Dominio:   {provider.domain}
Región:    {provider.region or '(no especificada)'}
Open Profit backend: {server_url}
URLs descubiertas (válidas): {total_urls}

MUESTRA DE URLS DESCUBIERTAS EN KINGSTAR DISCOVER:
{url_lines}

SELECTORES CSS detectados en KingStar Discover:
{selectors_json}

SCRIPT ACTUAL EN KINGSTAR DISCOVER (si existe):
{script_current}

NORMALIZE ACTUAL:
{norm_current}

═══════════════════════════════════════════════════════════════
FORMATO QUE ESPERA OPEN PROFIT (script standalone con __main__)
═══════════════════════════════════════════════════════════════

El script debe ser Python puro ejecutable como subprocess:
  python3 script.py <url>  →  imprime JSON array en stdout

IMPORTANTE: Usar SIEMPRE Playwright como herramienta principal de scraping.
No usar requests/urllib/curl_cffi salvo que Playwright falle explícitamente.

Estructura mínima:
─────────────────────────────────────────────────────────────
# requirements: playwright
import asyncio, json, sys
from playwright.async_api import async_playwright

async def _main():
    if len(sys.argv) < 2:
        print(json.dumps([]))
        return
    url = sys.argv[1]
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = await browser.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(2000)
        productos = []
        items = page.locator(".product-card")
        for i in range(await items.count()):
            item = items.nth(i)
            nombre = (await item.locator(".title").inner_text()).strip()
            precio = (await item.locator(".price").inner_text()).strip()
            productos.append({{"nombre": nombre, "precio": precio, "imagen": "", "url": url}})
        print(json.dumps(productos, ensure_ascii=False))
        await browser.close()

if __name__ == "__main__":
    asyncio.run(_main())
─────────────────────────────────────────────────────────────

Reglas:
- argv[1] = URL de la página de listado
- stdout = JSON array: [{{"nombre":"","precio":"","imagen":"","url":""}}]
- Si 0 productos → print(json.dumps([]))
- Usar SIEMPRE Playwright (ver nota arriba)

═══════════════════════════════════════════════════════════════
PROTOCOLO COMPLETO: TEST → REGISTRO → PROVEEDOR VISIBLE EN WEB
═══════════════════════════════════════════════════════════════

PASO 0 — ANTES DE CREAR NADA: buscar scripts existentes reutilizables
─────────────────────────────────────────────────────────────
PRIMERO revisa si ya existe un script para {provider.domain} o uno similar:

A) Scripts registrados en Open Profit (ya en producción):
   curl -s -H "Authorization: Bearer $TOKEN" {server_url}/admin/domain-configs \\
     | python3 -c "import sys,json; [print(c['domain'], '→', len(c.get('scrape_script','')),'chars') for c in json.load(sys.stdin)]"

   Si ya existe {provider.domain} → usa ese script directamente (ir a PASO 2).
   Si hay un dominio parecido (misma tienda, otro país) → adáptalo cambiando solo el dominio/idioma.

B) Scripts en la carpeta local de KingStar Discover:
   Lee todos los archivos .py en: scripts/
   Si hay uno para {provider.domain} o una tienda del mismo grupo → úsalo como base.

C) Scripts adjuntos en KingStar Discover (campo scrape_script del proveedor):
   Script actual en KD: {script_current}
   Si tiene contenido → úsalo directamente, solo ajusta si los selectores fallaron.

REGLA: Solo crea un script nuevo si ninguna de las opciones A/B/C es aprovechable.
─────────────────────────────────────────────────────────────

PASO 1 — Crear/ajustar el script Python para {provider.domain}
- Ejecuta PASO 0 primero
- Si creas uno nuevo, usa los selectores CSS de arriba como punto de partida
- USA PLAYWRIGHT (obligatorio, ver arriba)
- Copiar script a /tmp/{provider.domain}.py
- Probar en el worker:
    docker exec open_profit_local_worker python3 /tmp/{provider.domain}.py "{first_url}"
- Verificar: JSON válido, nombre y precio no vacíos, count ≥ 3

PASO 2 — Test con al menos 3 URLs de la muestra
  Para cada URL:
    docker exec open_profit_local_worker python3 /tmp/{provider.domain}.py "<url>"
  Umbral mínimo: todas deben devolver productos.

PASO 3 — Obtener token admin
  TOKEN=$(curl -s -X POST {server_url}/auth/bearer/login \\
    --data-urlencode "username=$OPEN_PROFIT_USER" --data-urlencode "password=$OPEN_PROFIT_PASSWORD" \\
    | python3 -c "import sys,json; print(json.load(sys.stdin)['access_token'])")

PASO 4 — Registrar el script en Open Profit
  SCRIPT=$(python3 -c "import json; print(json.dumps(open('/tmp/{provider.domain}.py').read()))")

  # Verificar si ya existe:
  EXISTS=$(curl -s -H "Authorization: Bearer $TOKEN" \\
    {server_url}/admin/domain-configs | python3 -c "
import sys,json; configs=json.load(sys.stdin)
print('yes' if any(c['domain']=='{provider.domain}' for c in configs) else 'no')")

  # Si NO existe → POST:
  curl -s -X POST {server_url}/admin/domain-configs \\
    -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \\
    -d "{{\\"domain\\":\\"{provider.domain}\\",\\"scrape_script\\":$SCRIPT,\\"scrape_script_version\\":1}}"

  # Si YA existe → PUT:
  curl -s -X PUT {server_url}/admin/domain-configs/{provider.domain} \\
    -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \\
    -d "{{\\"domain\\":\\"{provider.domain}\\",\\"scrape_script\\":$SCRIPT,\\"scrape_script_version\\":1}}"

PASO 5 — Subir las URLs descubiertas al catálogo de Open Profit
  URLS_JSON='{urls_json_str}'

  curl -s -X POST {server_url}/admin/url-catalog/bulk \\
    -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \\
    -d "{{\\"urls\\":$URLS_JSON,\\"descripcion\\":\\"KingStar Discover — {provider.domain}\\"}}" \\
    | python3 -m json.tool

  Verificar que aparece en proveedores:
  curl -s {server_url}/monitor/providers | python3 -c "import sys,json; print(json.load(sys.stdin))"

PASO 6 — Test end-to-end desde el worker (confirmar que recibe el script)
  docker exec open_profit_local_worker bash -c "
    timeout 90 python3 -c \\"
import subprocess, sys, json, tempfile, os, urllib.request
key = open('/keys/device_key.txt').read().strip()
url_test = '{first_url}'
req = urllib.request.Request(
    '{server_url}/worker/normal/plan?url=' + urllib.request.quote(url_test, safe=''),
    headers={{'X-Worker-Key': key}})
data = json.loads(urllib.request.urlopen(req, timeout=10).read())
script = data.get('python_script','')
print('Script len:', len(script), '| provider:', data.get('provider'))
fd, path = tempfile.mkstemp(suffix='.py')
os.write(fd, script.encode()); os.close(fd)
proc = subprocess.run([sys.executable, path, url_test],
    capture_output=True, text=True, timeout=80)
os.remove(path)
out = proc.stdout.strip()
idx = out.find('[')
if idx >= 0: out = out[idx:]
prods = json.loads(out) if out else []
print(json.dumps({{'count': len(prods), 'first': prods[0] if prods else None}}))
\\" 2>&1"

PASO 7 — Reporte final
Mostrar:
- Script guardado en Open Profit: dominio, versión, chars
- URLs subidas al catálogo: insertadas / ya_existentes
- Proveedor visible en /monitor/providers: sí/no
- Test end-to-end: count de productos obtenidos, primer producto
- Si algún paso falla: parar y reportar el error exacto
"""

        out_path = os.path.expanduser(f"~/scraper_{provider.domain}.md")
        try:
            Path(out_path).write_text(content, encoding="utf-8")
        except Exception as exc:
            QMessageBox.warning(self, "Error al exportar", str(exc))
            return

        QMessageBox.information(
            self,
            "Exportado para Claude",
            f"Archivo generado:\n{out_path}\n\n"
            "Pégalo en Claude Code para ejecutar el protocolo de validación y registro.",
        )

    def _on_export_for_claude_batch(self, results: list):
        """Generate one .md file per provider plus an index file, as an escalated batch."""
        import datetime
        server_url = get_server_url() or "http://localhost:8000"
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M")
        out_dir = os.path.expanduser(f"~/scraper_batch_{stamp}")
        os.makedirs(out_dir, exist_ok=True)

        index_lines = [
            "=== BATCH KINGSTAR → OPEN PROFIT ===",
            f"Fecha: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}",
            f"Total proveedores: {len(results)}",
            "",
            "ORDEN DE EJECUCIÓN (pega cada archivo en Claude Code por separado):",
        ]

        for i, r in enumerate(results, start=1):
            provider_id = r.get("provider_id")
            provider = db.get_provider(provider_id) if provider_id else None
            if not provider:
                continue

            domain = provider.domain
            region = provider.region or r.get("region", "")
            selectors_json = r.get("selectors_json") or provider.selectors_json or "{}"
            cat_urls = r.get("category_urls", [])
            cat_lines = "\n".join(f"- {u}" for u in cat_urls[:30]) or "(ninguna detectada)"

            all_urls = db.get_urls(provider_id)
            valid_urls = [u for u in all_urls if u.is_valid is not False]
            urls_json_str = json.dumps([u.url for u in valid_urls[:200]], ensure_ascii=False, indent=2)
            sample_urls = valid_urls[:10]
            url_lines = "\n".join(f"- {u.url}" for u in sample_urls) or "(sin URLs aún)"
            total_urls = len(valid_urls)
            script_current = provider.scrape_script.strip() if provider.has_scrape_script else "(sin script)"
            norm_current = provider.normalize_json.strip() if provider.has_normalize_rules else "{}"
            first_url = sample_urls[0].url if sample_urls else "URL_TEST"

            fname = f"{i:02d}_{domain.replace('.', '_')}.md"
            fpath = os.path.join(out_dir, fname)

            content = f"""\
=== PROTOCOLO SCRAPER AGÉNTICO KINGSTAR → OPEN PROFIT ===

Tienda:    {domain}
Dominio:   {domain}
Región:    {region or '(no especificada)'}
Open Profit backend: {server_url}
URLs descubiertas (válidas): {total_urls}

MUESTRA DE URLS DESCUBIERTAS EN KINGSTAR DISCOVER:
{url_lines}

SELECTORES CSS detectados automáticamente con Playwright:
{selectors_json}

URLS DE CATEGORÍA DETECTADAS:
{cat_lines}

SCRIPT ACTUAL EN KINGSTAR DISCOVER (si existe):
{script_current}

NORMALIZE ACTUAL:
{norm_current}

═══════════════════════════════════════════════════════════════
FORMATO QUE ESPERA OPEN PROFIT (script standalone con __main__)
═══════════════════════════════════════════════════════════════

El script debe ser Python puro ejecutable como subprocess:
  python3 script.py <url>  →  imprime JSON array en stdout

IMPORTANTE: Usar SIEMPRE Playwright como herramienta principal de scraping.
No usar requests/urllib/curl_cffi salvo que Playwright falle explícitamente.

Estructura mínima:
─────────────────────────────────────────────────────────────
# requirements: playwright
import asyncio, json, sys
from playwright.async_api import async_playwright

async def _main():
    if len(sys.argv) < 2:
        print(json.dumps([]))
        return
    url = sys.argv[1]
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = await browser.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(2000)
        productos = []
        items = page.locator(".product-card")
        for i in range(await items.count()):
            item = items.nth(i)
            nombre = (await item.locator(".title").inner_text()).strip()
            precio = (await item.locator(".price").inner_text()).strip()
            productos.append({{"nombre": nombre, "precio": precio, "imagen": "", "url": url}})
        print(json.dumps(productos, ensure_ascii=False))
        await browser.close()

if __name__ == "__main__":
    asyncio.run(_main())
─────────────────────────────────────────────────────────────

Reglas:
- argv[1] = URL de la página de listado
- stdout = JSON array: [{{"nombre":"","precio":"","imagen":"","url":""}}]
- Si 0 productos → print(json.dumps([]))
- Usar SIEMPRE Playwright (obligatorio)

PASO 0 — ANTES DE CREAR NADA: buscar scripts existentes reutilizables
─────────────────────────────────────────────────────────────
A) Scripts registrados en Open Profit:
   curl -s -H "Authorization: Bearer $TOKEN" {server_url}/admin/domain-configs \\
     | python3 -c "import sys,json; [print(c['domain'], '→', len(c.get('scrape_script','')),'chars') for c in json.load(sys.stdin)]"
   Si ya existe {domain} o uno similar → reutilizarlo/adaptarlo.

B) Scripts en scripts/
   Leer todos los .py disponibles. Si hay uno para {domain} o misma cadena → usarlo como base.

C) Script adjunto en KingStar Discover: {script_current}
   Si tiene contenido → úsalo directamente.

REGLA: Solo crea un script nuevo si A/B/C no son aprovechables.
─────────────────────────────────────────────────────────────

PASO 1 — Crear/ajustar el script Python para {domain}
  Primero ejecuta PASO 0. Si creas uno nuevo, usa selectores de arriba.
  USA PLAYWRIGHT (obligatorio).
  Copiar a /tmp/{domain}.py y probar:
    docker exec open_profit_local_worker python3 /tmp/{domain}.py "{first_url}"

PASO 2 — Test con 3 URLs de la muestra

PASO 3 — Obtener token admin
  TOKEN=$(curl -s -X POST {server_url}/auth/bearer/login \\
    --data-urlencode "username=$OPEN_PROFIT_USER" --data-urlencode "password=$OPEN_PROFIT_PASSWORD" \\
    | python3 -c "import sys,json; print(json.load(sys.stdin)['access_token'])")

PASO 4 — Registrar el script en Open Profit
  SCRIPT=$(python3 -c "import json; print(json.dumps(open('/tmp/{domain}.py').read()))")

  # Verificar si ya existe:
  EXISTS=$(curl -s -H "Authorization: Bearer $TOKEN" \\
    {server_url}/admin/domain-configs | python3 -c "
import sys,json; configs=json.load(sys.stdin)
print('yes' if any(c['domain']=='{domain}' for c in configs) else 'no')")

  # Si NO existe → POST:
  curl -s -X POST {server_url}/admin/domain-configs \\
    -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \\
    -d "{{\\"domain\\":\\"{domain}\\",\\"scrape_script\\":$SCRIPT,\\"scrape_script_version\\":1}}"

  # Si YA existe → PUT:
  curl -s -X PUT {server_url}/admin/domain-configs/{domain} \\
    -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \\
    -d "{{\\"domain\\":\\"{domain}\\",\\"scrape_script\\":$SCRIPT,\\"scrape_script_version\\":1}}"

PASO 5 — Subir las URLs descubiertas
  URLS_JSON='{urls_json_str}'
  curl -s -X POST {server_url}/admin/url-catalog/bulk \\
    -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \\
    -d "{{\\"urls\\":$URLS_JSON,\\"descripcion\\":\\"KingStar Discover — {domain}\\"}}" \\
    | python3 -m json.tool

PASO 6 — Verificar proveedor visible
  curl -s {server_url}/monitor/providers | python3 -c "import sys,json; print(json.load(sys.stdin))"

PASO 7 — Reporte: script guardado / URLs subidas / proveedor visible / test E2E.
"""
            try:
                Path(fpath).write_text(content, encoding="utf-8")
            except Exception:
                pass
            index_lines.append(f"{i}. {fname}  →  {domain} (región: {region or '?'})")

        index_path = os.path.join(out_dir, "00_indice.md")
        index_lines += [
            "",
            "─────────────────────────────────────────────",
            "CUANDO TERMINES CADA PROVEEDOR, pasa al siguiente.",
            "Cada archivo es independiente y autocontenido.",
        ]
        try:
            Path(index_path).write_text("\n".join(index_lines), encoding="utf-8")
        except Exception:
            pass

        try:
            import subprocess, sys as _sys
            if _sys.platform == "win32":
                os.startfile(out_dir)
            elif _sys.platform == "darwin":
                subprocess.run(["open", out_dir])
            else:
                subprocess.run(["xdg-open", out_dir])
        except Exception:
            pass

        QMessageBox.information(
            self,
            "Batch exportado",
            f"✓ {len(results)} archivos generados en:\n{out_dir}\n\n"
            "Empieza por 00_indice.md y pega cada archivo en Claude Code.",
        )

    def closeEvent(self, event):
        for w in self._workers.values():
            w.request_stop()
        for w in self._workers.values():
            w.wait(8000)
        # Ensure all running providers are marked as paused so they resume correctly
        for pid in self._workers:
            db.update_provider(pid, status=Status.PAUSED)
        super().closeEvent(event)
