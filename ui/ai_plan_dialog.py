"""AI batch dialog — paste URLs, generate Claude Code prompt files (tiered scrapers)."""
from __future__ import annotations

import datetime
import json
import math
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from utils.domain_config import get_server_url

from utils.paths import SCRIPTS_DIR

BATCH_SIZE = 30  # default — user can change in the dialog
SESSION_STATE_PATH = Path(SCRIPTS_DIR) / "_session_state.json"


def _load_session_state() -> dict:
    try:
        if SESSION_STATE_PATH.exists():
            return json.loads(SESSION_STATE_PATH.read_text())
    except Exception:
        pass
    return {}


def _save_session_state(state: dict) -> None:
    try:
        SESSION_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        SESSION_STATE_PATH.write_text(json.dumps(state, indent=2, ensure_ascii=False))
    except Exception:
        pass


def _parse_entries(text: str) -> list[tuple[str, str, str]]:
    entries: list[tuple[str, str, str]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        for sep in ("|", ",", "\t"):
            if sep in line:
                parts = [p.strip() for p in line.split(sep)]
                name_part = parts[0]
                url_part = parts[1] if len(parts) > 1 else ""
                region_part = parts[2] if len(parts) > 2 else ""
                if url_part.startswith("http"):
                    entries.append((name_part or _domain(url_part), url_part, region_part))
                    break
        else:
            url = line if line.startswith("http") else "https://" + line
            entries.append((_domain(url), url, ""))
    return entries


def _domain(url: str) -> str:
    try:
        return urlparse(url).netloc.replace("www.", "")
    except Exception:
        return url


_STYLE = """
    QDialog  { background: #1e1e2e; color: #e0e4f0; }
    QWidget  { background: #1e1e2e; color: #e0e4f0; }
    QLabel   { color: #e0e4f0; }
    QTabWidget::pane          { border: 1px solid #3b3d57; border-radius: 6px; }
    QTabBar::tab              { background: #232336; color: #9aa5ce; padding: 5px 14px;
                                border: 1px solid #3b3d57; border-bottom: none;
                                border-top-left-radius: 5px; border-top-right-radius: 5px; }
    QTabBar::tab:selected     { background: #2a2b3d; color: #9ece6a; font-weight: bold; }
    QPlainTextEdit { background: #232336; color: #e0e4f0;
                     border: 1px solid #3b3d57; border-radius: 6px;
                     font-family: monospace; font-size: 11px; }
"""


class AiPlanDialog(QDialog):

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Modo IA — Prompts para Claude Code")
        self.setMinimumSize(820, 600)
        self.setStyleSheet(_STYLE)

        self._main_layout = QVBoxLayout(self)
        self._main_layout.setSpacing(10)
        self._main_layout.setContentsMargins(16, 14, 16, 14)

        # ── Entrada ───────────────────────────────────────────────────
        self._input_widget = QWidget()
        input_layout = QVBoxLayout(self._input_widget)
        input_layout.setContentsMargins(0, 0, 0, 0)
        input_layout.setSpacing(8)

        info = QLabel(
            "Pega la lista de proveedores (formato «nombre | URL | región»).\n"
            "Se genera un prompt autocontenido por cada N tiendas. "
            "Pega cada uno en una sesión nueva de Claude Code.\n"
            "El worker detecta el proveedor por el dominio de la URL automáticamente."
        )
        info.setStyleSheet("color: #9aa5ce; font-size: 12px;")
        info.setWordWrap(True)
        input_layout.addWidget(info)

        self._url_input = QPlainTextEdit()
        self._url_input.setPlaceholderText(
            "Carrefour Es | https://www.carrefour.es | es\n"
            "Pccomponentes | https://www.pccomponentes.com | es\n"
            "Mediamarkt De | https://www.mediamarkt.de | de\n"
            "https://www.fnac.es"
        )
        self._url_input.setMinimumHeight(180)
        input_layout.addWidget(self._url_input)

        size_row = QHBoxLayout()
        size_lbl = QLabel("Tiendas por sesión:")
        size_lbl.setStyleSheet("color: #9aa5ce; font-size: 12px;")
        size_row.addWidget(size_lbl)
        self._batch_spin = QSpinBox()
        self._batch_spin.setRange(1, 50)
        self._batch_spin.setValue(BATCH_SIZE)
        self._batch_spin.setFixedWidth(65)
        self._batch_spin.setStyleSheet(
            "QSpinBox { background: #232336; color: #e0e4f0; border: 1px solid #3b3d57; "
            "border-radius: 4px; padding: 2px 6px; font-size: 13px; }"
        )
        size_row.addWidget(self._batch_spin)
        hint = QLabel("  (recomendado 3–8)")
        hint.setStyleSheet("color: #565f89; font-size: 11px;")
        size_row.addWidget(hint)
        size_row.addStretch()
        input_layout.addLayout(size_row)

        btn_row = QHBoxLayout()
        gen_btn = QPushButton("Generar prompts")
        gen_btn.setFixedHeight(38)
        gen_btn.setStyleSheet(
            "QPushButton { background: #9ece6a; color: #1a2e1a; border: none; "
            "border-radius: 7px; padding: 5px 22px; font-weight: 700; font-size: 13px; }"
            "QPushButton:hover { background: #b9e07a; }"
        )
        gen_btn.clicked.connect(self._on_generate)
        btn_row.addWidget(gen_btn)

        close_btn = QPushButton("Cerrar")
        close_btn.setFixedHeight(38)
        close_btn.setStyleSheet(
            "QPushButton { background: #2a2b3d; color: #9aa5ce; border: 1px solid #414868; "
            "border-radius: 7px; padding: 5px 16px; font-weight: 600; font-size: 12px; }"
            "QPushButton:hover { background: #32344a; }"
        )
        close_btn.clicked.connect(self.reject)
        btn_row.addStretch()
        btn_row.addWidget(close_btn)
        input_layout.addLayout(btn_row)

        self._main_layout.addWidget(self._input_widget)

        # ── Pestañas de prompts (ocultas hasta generar) ───────────────
        self._tabs = QTabWidget()
        self._tabs.setVisible(False)
        self._main_layout.addWidget(self._tabs, stretch=1)

        # Restaurar estado guardado si existe
        self._restore_session_state()

    def _restore_session_state(self):
        """Al abrir el diálogo, carga los prompts de la última sesión guardada."""
        state = _load_session_state()
        if not state:
            return
        out_dir = state.get("out_dir", "")
        if not out_dir or not os.path.isdir(out_dir):
            return

        # Restaurar lista de proveedores en el input
        providers = state.get("providers", [])
        if providers:
            lines = [f"{p['name']} | {p['url']}" + (f" | {p['region']}" if p.get('region') else "")
                     for p in providers]
            self._url_input.setPlainText("\n".join(lines))

        # Restaurar tamaño de batch
        bs = state.get("batch_size", BATCH_SIZE)
        self._batch_spin.setValue(bs)

        # Cargar archivos generados
        import glob
        md_files = sorted(glob.glob(os.path.join(out_dir, "*.md")))
        if not md_files:
            return

        active_tab = state.get("active_batch_tab", 0)

        # Recalcular qué batch está activo según registry actual
        try:
            reg_path = Path(SCRIPTS_DIR) / "_registry.json"
            if reg_path.exists():
                reg = json.loads(reg_path.read_text())
                n_batches = state.get("n_batches", 1)
                for bi in range(n_batches):
                    batch_domains = [
                        _domain(p["url"]) for p in providers[bi * bs:(bi + 1) * bs]
                    ]
                    done = all(reg.get(d, {}).get("status", "pending") in ("ok", "ok_preexisting")
                               for d in batch_domains)
                    if not done:
                        active_tab = bi
                        break
                else:
                    active_tab = n_batches - 1
        except Exception:
            pass

        self._tabs.clear()
        for fpath in md_files:
            fname = os.path.basename(fpath)
            label = fname.replace(".md", "").replace("_batch_", " [").replace("-", "–")
            if "_" in label:
                label += "]"
            content = Path(fpath).read_text(encoding="utf-8")

            page_widget = QWidget()
            page_layout = QVBoxLayout(page_widget)
            page_layout.setContentsMargins(4, 4, 4, 4)
            page_layout.setSpacing(4)

            top_row = QHBoxLayout()
            tab_idx = self._tabs.count()
            is_active = (tab_idx == active_tab)
            status_lbl = QLabel("◀ AQUÍ ESTÁS" if is_active else "")
            status_lbl.setStyleSheet("color: #e0af68; font-weight: bold; font-size: 11px;")
            top_row.addWidget(status_lbl)
            top_row.addStretch()
            copy_btn = QPushButton("Copiar todo")
            copy_btn.setFixedHeight(26)
            copy_btn.setStyleSheet(
                "QPushButton { background: #2a2b3d; color: #9ece6a; border: 1px solid #3b3d57; "
                "border-radius: 5px; padding: 2px 12px; font-size: 11px; font-weight: 600; }"
                "QPushButton:hover { background: #32344a; }"
            )
            _txt = content
            copy_btn.clicked.connect(lambda _, t=_txt: self._copy_to_clipboard(t))
            top_row.addWidget(copy_btn)
            page_layout.addLayout(top_row)

            te = QPlainTextEdit()
            te.setPlainText(content)
            te.setReadOnly(True)
            page_layout.addWidget(te)
            self._tabs.addTab(page_widget, label)

        self._tabs.setCurrentIndex(min(active_tab, self._tabs.count() - 1))
        self._url_input.setMinimumHeight(50)
        self._url_input.setMaximumHeight(70)
        self._tabs.setVisible(True)
        self.resize(self.width(), 920)

        gen_at = state.get("generated_at", "?")
        n_total = state.get("n_total", "?")
        n_batches = state.get("n_batches", "?")
        self.setWindowTitle(
            f"Modo IA — {n_total} tiendas · {n_batches} prompts · generado {gen_at}"
        )

    def _on_generate(self):
        try:
            self._do_generate()
        except Exception as exc:
            import traceback
            QMessageBox.critical(self, "Error al generar", traceback.format_exc())

    def _do_generate(self):
        text = self._url_input.toPlainText().strip()
        if not text:
            QMessageBox.warning(self, "Sin URLs", "Pega al menos una URL.")
            return
        entries = _parse_entries(text)
        if not entries:
            QMessageBox.warning(self, "Sin URLs válidas", "No se encontraron URLs válidas.")
            return

        batch_size = self._batch_spin.value()
        server_url = get_server_url() or "http://localhost:8000"
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M")
        out_dir = os.path.expanduser(f"~/scraper_batch_{stamp}")
        try:
            os.makedirs(out_dir, exist_ok=True)
        except Exception as mkdir_err:
            QMessageBox.warning(self, "Error", str(mkdir_err))
            return

        # Carrefour first
        carrefour = [e for e in entries if "carrefour" in e[1].lower() or "carrefour" in e[0].lower()]
        rest = [e for e in entries if e not in carrefour]
        entries = carrefour + rest

        n = len(entries)
        n_batches = math.ceil(n / batch_size)

        # Pre-write _registry.json if it doesn't exist yet (avoids inlining it in the prompt)
        reg_path = Path(SCRIPTS_DIR) / "_registry.json"
        try:
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            if not reg_path.exists():
                init_data = {
                    _domain(e[1]): {
                        "status": "pending",
                        "tier": None,
                        "name": e[0],
                        "region": e[2] or "",
                        "url": e[1],
                    }
                    for e in entries
                }
                reg_path.write_text(
                    json.dumps(init_data, indent=2, ensure_ascii=False), encoding="utf-8"
                )
        except Exception:
            pass  # non-fatal: the prompt will still reference the path

        # Build all prompt texts
        prompts: list[tuple[str, str]] = []  # (tab_label, content)

        for bi in range(n_batches):
            batch = entries[bi * batch_size : (bi + 1) * batch_size]
            start_n = bi * batch_size + 1
            end_n = min((bi + 1) * batch_size, n)
            label = f"{bi+1:02d} [{start_n}–{end_n}]"
            content = _build_batch(batch, bi, n_batches, server_url, batch_size, entries)
            prompts.append((label, content))
            fname = f"{bi+1:02d}_batch_{start_n}-{end_n}.md"
            Path(os.path.join(out_dir, fname)).write_text(content, encoding="utf-8")

        # Guardar estado de sesión — qué prompt estamos usando
        state = _load_session_state()
        # Determinar el batch activo: el primero que no esté completado en el registry
        active_batch = 0
        try:
            reg_path = Path(SCRIPTS_DIR) / "_registry.json"
            if reg_path.exists():
                reg = json.loads(reg_path.read_text())
                for bi in range(n_batches):
                    batch_domains = [_domain(e[1]) for e in entries[bi * batch_size:(bi + 1) * batch_size]]
                    done = all(reg.get(d, {}).get("status", "pending") in ("ok", "ok_preexisting") for d in batch_domains)
                    if not done:
                        active_batch = bi  # índice 0-based directo, sin setup
                        break
                else:
                    active_batch = n_batches - 1  # todos completados, último tab
        except Exception:
            active_batch = 0

        state.update({
            "out_dir": out_dir,
            "n_batches": n_batches,
            "batch_size": batch_size,
            "n_total": n,
            "active_batch_tab": active_batch,
            "generated_at": stamp,
            "providers": [{"name": e[0], "url": e[1], "region": e[2]} for e in entries],
        })
        _save_session_state(state)

        # Populate tabs
        self._tabs.clear()
        for i, (label, content) in enumerate(prompts):
            page_widget = QWidget()
            page_layout = QVBoxLayout(page_widget)
            page_layout.setContentsMargins(4, 4, 4, 4)
            page_layout.setSpacing(4)

            top_row = QHBoxLayout()
            # Marcar el batch activo
            is_active = (i == active_batch)
            status_lbl = QLabel("◀ AQUÍ ESTÁS" if is_active else "")
            status_lbl.setStyleSheet("color: #e0af68; font-weight: bold; font-size: 11px;")
            top_row.addWidget(status_lbl)
            top_row.addStretch()
            copy_btn = QPushButton("Copiar todo")
            copy_btn.setFixedHeight(26)
            copy_btn.setStyleSheet(
                "QPushButton { background: #2a2b3d; color: #9ece6a; border: 1px solid #3b3d57; "
                "border-radius: 5px; padding: 2px 12px; font-size: 11px; font-weight: 600; }"
                "QPushButton:hover { background: #32344a; }"
            )
            _txt = content
            copy_btn.clicked.connect(lambda _, t=_txt: self._copy_to_clipboard(t))
            top_row.addWidget(copy_btn)
            page_layout.addLayout(top_row)

            te = QPlainTextEdit()
            te.setPlainText(content)
            te.setReadOnly(True)
            page_layout.addWidget(te)
            self._tabs.addTab(page_widget, label)

        # Ir al batch activo
        self._tabs.setCurrentIndex(active_batch)

        # Shrink input, show tabs
        self._url_input.setMinimumHeight(50)
        self._url_input.setMaximumHeight(70)
        self._tabs.setVisible(True)
        self.resize(self.width(), 920)
        self.setWindowTitle(
            f"Modo IA — {n} tiendas · {n_batches} prompts · generado {stamp}"
        )

        # Open folder in background
        try:
            if sys.platform == "win32":
                os.startfile(out_dir)
            elif sys.platform == "darwin":
                subprocess.run(["open", out_dir])
            else:
                subprocess.run(["xdg-open", out_dir])
        except Exception:
            pass

    def _copy_to_clipboard(self, text: str):
        from PyQt6.QtWidgets import QApplication
        QApplication.clipboard().setText(text)


# ── Prompt builders ────────────────────────────────────────────────────────────

def _build_batch(
    batch: list[tuple[str, str, str]],
    batch_idx: int,
    n_batches: int,
    server_url: str,
    batch_size: int = BATCH_SIZE,
    all_entries: list[tuple[str, str, str]] | None = None,
) -> str:
    batch_num = batch_idx + 1
    start = batch_idx * batch_size + 1
    end = start + len(batch) - 1

    provider_lines = "\n".join(
        f"  {i+1}. {e[0]:30s} | {e[1]:50s} | región={e[2] or '(auto)'} | domain={_domain(e[1])}"
        for i, e in enumerate(batch)
    )
    batch_domains = [_domain(e[1]) for e in batch]
    batch_domains_repr = json.dumps(batch_domains)

    # Resumen global (sin listar todas las tiendas — el detalle está en _registry.json)
    global_lines = (
        f"  {len(all_entries)} tiendas en {n_batches} sesiones — ver _registry.json para la lista completa"
        if all_entries else ""
    )

    # Bloque de setup solo en el primer batch
    if batch_idx == 0 and all_entries:
        setup_block = f"""\
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
PREPARACIÓN INICIAL — ejecutar solo la primera vez
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

1. Crear carpetas de scripts por tier (si no existen):
   mkdir -p {SCRIPTS_DIR}/tier1 {SCRIPTS_DIR}/tier2 {SCRIPTS_DIR}/tier3 {SCRIPTS_DIR}/tier4
   #  tier1 → httpx+BS4 sin JS (~50ms)  tier2 → Playwright simple (~2s)
   #  tier3 → Playwright anti-detect (~5s)  tier4 → Playwright networkidle (~10s)

2. El registro de estado ya está creado en {SCRIPTS_DIR}/_registry.json
   con {len(all_entries)} proveedores en estado "pending".
   Verificar:
   python3 -c "
import json, pathlib
reg = pathlib.Path('{SCRIPTS_DIR}/_registry.json')
data = json.loads(reg.read_text())
print(f'Registro: {{len(data)}} entradas')
print('  pending:', len([d for d,v in data.items() if v[\\'status\\']==\\'pending\\']),
      '  ok:', len([d for d,v in data.items() if v[\\'status\\'] in (\\'ok\\',\\'ok_preexisting\\')]))
"

3. Obtener token y marcar como ya-hechos los que estén en Open Profit:
   TOKEN=$(curl -s -X POST {server_url}/auth/bearer/login \\
     --data-urlencode "username=$OPEN_PROFIT_USER" --data-urlencode "password=$OPEN_PROFIT_PASSWORD" \\
     | python3 -c "import sys,json; print(json.load(sys.stdin)['access_token'])")

   python3 -c "
import json, pathlib, urllib.request
token = '$TOKEN'
reg_path = pathlib.Path('{SCRIPTS_DIR}/_registry.json')
reg = json.loads(reg_path.read_text())
req = urllib.request.Request('{server_url}/admin/domain-configs',
    headers={{'Authorization': f'Bearer {{token}}', 'Accept':'application/json'}})
configs = json.loads(urllib.request.urlopen(req, timeout=10).read())
existing = {{c['domain'] for c in configs}}
updated = 0
for domain in reg:
    if domain in existing and reg[domain]['status'] == 'pending':
        reg[domain]['status'] = 'ok_preexisting'; updated += 1
reg_path.write_text(json.dumps(reg, indent=2, ensure_ascii=False))
print(f'{{updated}} dominios ya tenían script en Open Profit → marcados como ok_preexisting')
"

"""
    else:
        setup_block = ""

    return f"""\
╔══════════════════════════════════════════════════════╗
  SESIÓN {batch_num} DE {n_batches} — Tiendas {start} a {end}
  Open Profit: {server_url}
  Scripts locales: {SCRIPTS_DIR}/
╚══════════════════════════════════════════════════════╝

QUÉ HAY QUE HACER EN ESTA SESIÓN
─────────────────────────────────
  1. [PARALELO] Navegar cada tienda con Playwright → detectar selectores CSS + URLs de categorías
  2. [PARALELO] Registrar cada tienda en KingStarDiscover (API localhost:7420) con los selectores
     y las categorías → ARRANCAR EL CRAWL COMPLETO en background (corre solo, no esperar)
  3. [PARALELO] Descubrir ≥20 URLs de listado de muestra por tienda (solo para probar el script)
  4. [TIENDA A TIENDA] Escribir script Python tier1→tier4, probar en Docker, registrar en Open Profit
  5. [TIENDA A TIENDA] Subir las 20 URLs de muestra a Open Profit para que el worker empiece ya
  6. [TIENDA A TIENDA] Actualizar _registry.json + repaso de scripts anteriores

KingStarDiscover tiene una API REST en localhost:7420 — Claude la usa directamente
para registrar proveedores y arrancar crawls. El crawl descubre TODAS las URLs de listado
(cientos/miles) y las sube a Open Profit solo cuando termina. Las URLs se asignan al
proveedor correcto AUTOMÁTICAMENTE por el dominio — sin configuración manual.

TIENDAS DE ESTA SESIÓN ({len(batch)} tiendas):
{provider_lines}

LISTA GLOBAL — {len(all_entries) if all_entries else '?'} tiendas en {n_batches} sesiones:
{global_lines}

{setup_block}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
INICIO DE SESIÓN — hacer al abrir este prompt
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    # Token (reutilizar para toda la sesión):
    TOKEN=$(curl -s -X POST {server_url}/auth/bearer/login \\
      --data-urlencode "username=$OPEN_PROFIT_USER" --data-urlencode "password=$OPEN_PROFIT_PASSWORD" \\
      | python3 -c "import sys,json; print(json.load(sys.stdin)['access_token'])")

    # Estado actual de las tiendas de esta sesión:
    python3 -c "
import json, pathlib
reg = json.loads(pathlib.Path('{SCRIPTS_DIR}/_registry.json').read_text())
this_batch = {batch_domains_repr}
for d in this_batch:
    v = reg.get(d, {{}})
    print(f'  {{d:40s}} status={{v.get(\"status\",\"?\")}} tier={{v.get(\"tier\",\"?\")}}')
pending = [d for d in this_batch if reg.get(d,{{}}).get('status','pending') == 'pending']
print(f'\\nA procesar: {{len(pending)}}/{{len(this_batch)}} — saltar los que ya son ok o ok_preexisting')
"

    # Scripts locales guardados:
    for t in 1 2 3 4; do echo "--- tier$t ---"; ls {SCRIPTS_DIR}/tier$t/*.py 2>/dev/null || echo "(vacío)"; done

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
FASES DE TRABAJO (leer una vez, luego ejecutar)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

═══════════════════════════════════════
FASE 1 — PARALELO: Extraer selectores + categorías de TODAS las tiendas a la vez
═══════════════════════════════════════

Para CADA tienda del batch (hacerlas TODAS antes de pasar a la Fase 2):

1. mcp__playwright__browser_navigate → URL de la tienda

2. Extraer clases CSS frecuentes (NO usar snapshot, usar evaluate):
   mcp__playwright__browser_evaluate:
   (() => {{
     const counts = {{}};
     document.querySelectorAll('*').forEach(el => {{
       const tag = el.tagName.toLowerCase();
       const cls = el.classList[0];
       if (!cls || cls.length < 3) return;
       const key = tag + '.' + cls;
       counts[key] = (counts[key]||0) + 1;
     }});
     const PROD = ['product','item','card','article','tile','result','prod','listing'];
     return Object.entries(counts)
       .filter(([k,v]) => v >= 3)
       .sort((a,b) => {{
         const sa = PROD.filter(w=>a[0].includes(w)).length*1000 + a[1];
         const sb = PROD.filter(w=>b[0].includes(w)).length*1000 + b[1];
         return sb-sa;
       }})
       .slice(0,30).map(([k,v]) => k+':'+v).join('\\n');
   }})()

   Del resultado:
   - sel_container: la primera entrada con keyword de producto; si ninguna, la de count más alto
   - sel_nombre: clase con title/name/heading/product-name
   - sel_precio: clase con price/precio/preis/prix/cost
   - sel_imagen: clase con img.*, si no: "img"

   Buscar también el selector de paginación:
   mcp__playwright__browser_evaluate:
   (() => {{
     // Buscar enlace/botón de "siguiente página"
     const kw = ['next','siguiente','›','»','weiter','suivant','prossim'];
     const candidates = [...document.querySelectorAll('a,button')]
       .filter(el => {{
         const t = (el.textContent || el.getAttribute('aria-label') || '').toLowerCase().trim();
         const rel = (el.getAttribute('rel') || '').toLowerCase();
         return kw.some(k => t.includes(k) || rel === 'next') || rel === 'next';
       }});
     if (candidates.length) {{
       const el = candidates[0];
       const id = el.id ? '#'+el.id : null;
       const cls = el.className ? '.'+el.className.trim().split(/\s+/)[0] : null;
       const rel = el.getAttribute('rel') === 'next' ? 'a[rel=next]' : null;
       return rel || id || (el.tagName.toLowerCase()+(cls||''));
     }}
     // Buscar patrón URL de paginación (alternativa sin botón)
     const url = location.href;
     if (url.includes('?page=') || url.includes('&page=')) return 'URL_PATTERN:?page=N';
     if (/\/page\/\d/.test(url)) return 'URL_PATTERN:/page/N';
     if (/\/p\/\d/.test(url)) return 'URL_PATTERN:/p/N';
     return 'NO_FOUND';
   }})()

   Si devuelve un selector CSS → usar como next_page_selector
   Si devuelve URL_PATTERN → usar como pagination_pattern (el worker lo soporta)
   Si devuelve NO_FOUND → navegar 1-2 páginas manualmente y observar cómo cambia la URL

3. Extraer URLs de categorías (nav/header):
   mcp__playwright__browser_evaluate:
   (() => {{
     const base = location.hostname;
     const kw = ['categor','catalog','shop','products','tienda','productos','produkte'];
     return [...new Set(
       [...document.querySelectorAll('nav a,header a,[class*="menu"] a,[class*="nav"] a')]
         .map(a=>a.href).filter(h=>h.includes(base) && h.length>20)
     )].sort((a,b)=>kw.filter(k=>b.includes(k)).length-kw.filter(k=>a.includes(k)).length)
      .slice(0,15);
   }})()

4. Registrar la tienda en KingStarDiscover y ARRANCAR EL CRAWL COMPLETO en background:
   (KingStarDiscover tiene una API REST en localhost:7420 — usarla directamente)

   # Crear o localizar el proveedor en KingStarDiscover:
   PROV_ID=$(curl -s http://localhost:7420/api/v1/providers \\
     | python3 -c "
import sys,json
data=json.load(sys.stdin)
existing=[p for p in data['providers'] if p['domain']=='DOMINIO']
print(existing[0]['id'] if existing else '')
")
   [ -z "$PROV_ID" ] && PROV_ID=$(curl -s -X POST http://localhost:7420/api/v1/providers \\
     -H "Content-Type: application/json" \\
     -d '{{\\"name\\":\\"NOMBRE\\",\\"url\\":\\"URL_BASE\\"}}' \\
     | python3 -c "import sys,json; print(json.load(sys.stdin)['id'])")
   echo "Provider ID: $PROV_ID"

   # Guardar selectores + URLs de categorías → avanza a fase DISCOVER automáticamente:
   #
   # PAGINACIÓN — elegir UNA de las dos opciones según lo que encontró el evaluate:
   #
   # Opción A — botón "siguiente" (next_page_selector detectado):
   curl -s -X POST http://localhost:7420/api/v1/providers/$PROV_ID/plan/save \\
     -H "Content-Type: application/json" \\
     -d '{{"selectors":{{"sel_container":"SEL_CONTAINER","sel_name":"SEL_NOMBRE","sel_price":"SEL_PRECIO","sel_image":"SEL_IMAGEN","next_page_selector":"SEL_NEXT"}},"seeds":[{{"url":"CAT_URL_1"}},{{"url":"CAT_URL_2"}},...]}}'
   #
   # Opción B — patrón URL (?page=2, /page/2, /p/2):
   # curl -s -X POST http://localhost:7420/api/v1/providers/$PROV_ID/plan/save \\
   #   -H "Content-Type: application/json" \\
   #   -d '{{"selectors":{{"sel_container":"SEL_CONTAINER","sel_name":"SEL_NOMBRE","sel_price":"SEL_PRECIO","sel_image":"SEL_IMAGEN"}},"seeds":[...],"pagination":{{"type":"query","param":"page"}}}}'
   # (para /page/N usar: "pagination":{{"type":"path","prefix":"/page/"}})
   #
   # El worker paginará AUTOMÁTICAMENTE hasta 200 páginas por categoría.

   # Arrancar el crawl completo en background — NO esperar, continuará solo:
   curl -s -X POST http://localhost:7420/api/v1/providers/$PROV_ID/workers/discover/start \\
     -H "Content-Type: application/json" -d '{{"verify_mode":"headless"}}' | python3 -m json.tool
   echo "✓ KingStarDiscover crawleando DOMINIO en background (rastreará TODAS las categorías)"

   # Verificar que arrancó:
   curl -s http://localhost:7420/api/v1/providers/$PROV_ID/workers/status \\
     | python3 -c "import sys,json; d=json.load(sys.stdin); print('discover running:', d['workers']['discover']['running'])"

→ Hacer esto para TODAS las tiendas antes de pasar a la Fase 2.
→ El crawl continuará solo en background mientras Claude trabaja en las siguientes fases.
   Descubrirá TODAS las URLs de listado (cientos o miles) sin intervención.

═══════════════════════════════════════
FASE 2 — PARALELO: Descubrir ≥20 URLs de muestra por tienda (para el script)
═══════════════════════════════════════

El crawl completo ya está corriendo en background. Aquí solo necesitamos 20 URLs
de muestra para poder escribir y probar el script Python de scraping.

Para CADA tienda (con las categorías ya extraídas en Fase 1):

1. Navegar las primeras 2-3 categorías de esa tienda, paginando hasta 3 páginas cada una
2. En cada página: verificar que sel_container aparece ≥3 veces → recoger la URL de esa página
3. Siguiente página: buscar a[rel='next'] o URL con ?page= / /page=
4. Parar cuando tengas ≥20 URLs de listado para esa tienda
5. Anotar las 20 URLs para usarlas en Fase 3

→ Con 20 URLs es suficiente para escribir y probar el script.
→ KingStarDiscover ya está rastreando el catálogo completo en background.
→ Si una categoría no da productos o redirige, saltar a la siguiente.

═══════════════════════════════════════
FASE 3 — TIENDA A TIENDA: Script → Docker → Open Profit
═══════════════════════════════════════

Con los selectores y 20 URLs de listado de cada tienda, procesar EN ORDEN
(saltar las que ya tienen status=ok en el registro):

  A) Comprobar si ya existe script (en orden):
       {SCRIPTS_DIR}/tier1/DOMINIO.py  →  si existe, ir directamente al PASO REGISTRAR
       {SCRIPTS_DIR}/tier2/DOMINIO.py  →  ídem
       {SCRIPTS_DIR}/tier3/DOMINIO.py  →  ídem
       {SCRIPTS_DIR}/tier4/DOMINIO.py  →  ídem
  B) Probar tiers en orden: Tier1 → Tier2 → Tier3 → Tier4 hasta que uno pase Docker
  C) Guardar en {SCRIPTS_DIR}/tierN/DOMINIO.py  (N = el tier que funcionó)
  D) Registrar en Open Profit + subir las 20 URLs + verificar visible + test E2E
  E) Actualizar _registry.json con status=ok y script_path
  F) REPASO: re-testar scripts anteriores en Docker (todos los tiers)

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
POR CADA TIENDA: INTENTAR TIERS EN ORDEN
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Aviso: IMPORTANTE — Cómo asignar el tier correcto:
  El tier lo determina qué librería usa el script, NO lo que pone en el header.
  Mira los imports reales:
    - Solo httpx/requests + BeautifulSoup/lxml → tier1  (sin JS, muy rápido)
    - import playwright, sin args anti-detect  → tier2  (~2s/pág)
    - playwright + --disable-blink-features / navigator.webdriver → tier3  (~5s/pág)
    - playwright + wait_until="networkidle" o wait_for_timeout > 3000 → tier4  (~10s/pág)
  Si un script tiene playwright en los imports aunque el header diga "tier: 1",
  MUÉVELO a tier2 o superior según las esperas reales.
  Ejemplo real: pccomponentes.com usa Playwright extensamente → es tier2, no tier1.

Antes de crear cualquier script:
  - ¿Existe {SCRIPTS_DIR}/tier*/DOMINIO.py? → usarlo directamente (ir a PASO REGISTRAR)
  - ¿Existe script en Open Profit para este dominio? → copiar y adaptar
  - ¿Hay script de la misma cadena (ej: mediamarkt.es → mediamarkt.de)? → adaptar dominio/idioma

Si no hay nada reutilizable, probar en orden:

──────────────────────────────────────────────────
TIER 1 — httpx + BeautifulSoup (más barato, ~50ms/página)
──────────────────────────────────────────────────
Intentar primero. Funciona cuando los productos están en el HTML inicial (sin JS).

    # requirements: httpx, beautifulsoup4, lxml
    # tier: 1
    # domain: DOMINIO
    # sel_container: SEL
    import json, sys
    import httpx
    from bs4 import BeautifulSoup
    from urllib.parse import urljoin

    HEADERS = {{"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0"}}
    SEL_CONTAINER = "SEL_CONTAINER"
    SEL_NOMBRE    = "SEL_NOMBRE"
    SEL_PRECIO    = "SEL_PRECIO"

    def scrape(url):
        r = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=15)
        soup = BeautifulSoup(r.text, "lxml")
        productos = []
        for item in soup.select(SEL_CONTAINER):
            nombre = (item.select_one(SEL_NOMBRE) or item).get_text(strip=True)[:120]
            precio = (item.select_one(SEL_PRECIO) or item).get_text(strip=True)[:30]
            img_el = item.select_one("img")
            imagen = img_el.get("src","") if img_el else ""
            a_el   = item.select_one("a")
            href   = urljoin(url, a_el["href"]) if a_el and a_el.get("href") else url
            if nombre or precio:
                productos.append({{"nombre":nombre,"precio":precio,"imagen":imagen,"url":href}})
        return productos

    if __name__ == "__main__":
        if len(sys.argv) < 2: print(json.dumps([])); sys.exit()
        print(json.dumps(scrape(sys.argv[1]), ensure_ascii=False))

Test Tier 1:
    docker cp /tmp/DOMINIO.py open_profit_local_worker:/tmp/DOMINIO.py
    docker exec open_profit_local_worker pip install -q httpx beautifulsoup4 lxml
    docker exec open_profit_local_worker python3 /tmp/DOMINIO.py "URL_TEST"
    → Éxito si: JSON array, count ≥3, nombre y precio no vacíos

Si Tier 1 funciona → guardar como {SCRIPTS_DIR}/tier1/DOMINIO.py y saltar a PASO REGISTRAR.
Si devuelve 0 productos → la web usa JavaScript para renderizar. Pasar a Tier 2.

──────────────────────────────────────────────────
TIER 2 — Playwright simple (sin anti-detección, ~2s/página)
──────────────────────────────────────────────────

    # requirements: playwright
    # tier: 2
    # domain: DOMINIO
    # sel_container: SEL
    import asyncio, json, sys
    from playwright.async_api import async_playwright
    from urllib.parse import urljoin

    SEL_CONTAINER = "SEL_CONTAINER"
    SEL_NOMBRE    = "SEL_NOMBRE"
    SEL_PRECIO    = "SEL_PRECIO"

    async def scrape(url):
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True,
                args=["--no-sandbox","--disable-dev-shm-usage"])
            page = await browser.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=25000)
            await page.wait_for_timeout(1500)
            productos = []
            items = page.locator(SEL_CONTAINER)
            for i in range(min(await items.count(), 60)):
                try:
                    item = items.nth(i)
                    nombre = (await item.locator(SEL_NOMBRE).first.inner_text()).strip()
                    precio = (await item.locator(SEL_PRECIO).first.inner_text()).strip()
                    imagen = await item.locator("img").first.get_attribute("src") or ""
                    href   = await item.locator("a").first.get_attribute("href") or url
                    if not href.startswith("http"): href = urljoin(url, href)
                    if nombre or precio:
                        productos.append({{"nombre":nombre,"precio":precio,
                                          "imagen":imagen,"url":href}})
                except Exception: continue
            await browser.close()
            return productos

    if __name__ == "__main__":
        if len(sys.argv) < 2: print(json.dumps([])); sys.exit()
        print(json.dumps(asyncio.run(scrape(sys.argv[1])), ensure_ascii=False))

Test igual que Tier 1. Si funciona → guardar como {SCRIPTS_DIR}/tier2/DOMINIO.py y saltar a PASO REGISTRAR.
Si 0 productos → la web detecta Playwright simple. Pasar a Tier 3.

──────────────────────────────────────────────────
TIER 3 — Playwright completo con anti-detección (~5s/página)
──────────────────────────────────────────────────

    # requirements: playwright
    # tier: 3
    # domain: DOMINIO
    # sel_container: SEL
    import asyncio, json, sys
    from playwright.async_api import async_playwright
    from urllib.parse import urljoin

    SEL_CONTAINER = "SEL_CONTAINER"
    SEL_NOMBRE    = "SEL_NOMBRE"
    SEL_PRECIO    = "SEL_PRECIO"

    async def scrape(url):
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                headless=True,
                args=["--no-sandbox","--disable-dev-shm-usage",
                      "--disable-blink-features=AutomationControlled",
                      "--disable-web-security"])
            ctx = await browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                viewport={{"width":1280,"height":900}},
                locale="es-ES",
                timezone_id="Europe/Madrid",
                extra_http_headers={{"Accept-Language":"es-ES,es;q=0.9"}},
            )
            await ctx.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{{get:()=>undefined}})")
            page = await ctx.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(2500)
            # Scroll to trigger lazy load
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight/2)")
            await page.wait_for_timeout(800)
            productos = []
            items = page.locator(SEL_CONTAINER)
            for i in range(min(await items.count(), 60)):
                try:
                    item = items.nth(i)
                    nombre = (await item.locator(SEL_NOMBRE).first.inner_text()).strip()
                    precio = (await item.locator(SEL_PRECIO).first.inner_text()).strip()
                    imagen = await item.locator("img").first.get_attribute("src") or ""
                    href   = await item.locator("a").first.get_attribute("href") or url
                    if not href.startswith("http"): href = urljoin(url, href)
                    if nombre or precio:
                        productos.append({{"nombre":nombre,"precio":precio,
                                          "imagen":imagen,"url":href}})
                except Exception: continue
            await browser.close()
            return productos

    if __name__ == "__main__":
        if len(sys.argv) < 2: print(json.dumps([])); sys.exit()
        print(json.dumps(asyncio.run(scrape(sys.argv[1])), ensure_ascii=False))

Si funciona → guardar como {SCRIPTS_DIR}/tier3/DOMINIO.py y saltar a PASO REGISTRAR.
Si 0 productos → la web necesita esperas más largas o tiene Cloudflare duro. Pasar a Tier 4.

──────────────────────────────────────────────────
TIER 4 — Playwright pesado con esperas largas y scroll (~10s/página)
──────────────────────────────────────────────────

Igual que Tier 3 pero:
  - wait_until="networkidle" en lugar de "domcontentloaded"
  - wait_for_timeout(4000) después de goto
  - Scroll completo: await page.evaluate("window.scrollTo(0,document.body.scrollHeight)")
  - wait_for_selector(SEL_CONTAINER, timeout=15000) antes de iterar
  - Si aún falla: intentar con try_count=3 (reintentar la página 3 veces)

Si Tier 4 funciona → guardar como {SCRIPTS_DIR}/tier4/DOMINIO.py y saltar a PASO REGISTRAR.
Si Tier 4 falla: marcar como ✗ BLOQUEADO (Cloudflare/CAPTCHA), continuar con el siguiente.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
PASO REGISTRAR (después de confirmar que funciona en Docker)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    # Guardar script en la carpeta del tier correspondiente:
    # (sustituir TIER por 1, 2, 3 o 4 según el tier que funcionó)
    cp /tmp/DOMINIO.py {SCRIPTS_DIR}/tierTIER/DOMINIO.py

    # Actualizar registro — HACER SIEMPRE antes de pasar a la siguiente tienda:
    python3 -c "
import fcntl, pathlib, json, os
reg_path = pathlib.Path('{SCRIPTS_DIR}/_registry.json')
lock_path = str(reg_path) + '.lock'
with open(lock_path, 'w') as lf:
    fcntl.flock(lf, fcntl.LOCK_EX)
    try:
        data = json.loads(reg_path.read_text())
        data['DOMINIO'] = {{
            'tier': TIER,
            'status': 'ok',
            'script_path': '{SCRIPTS_DIR}/tierTIER/DOMINIO.py',
            'sel_container': 'SEL_CONTAINER_DETECTADO',
            'urls_count': N_URLS,
            'last_tested': 'HOY',
            'test_url': 'URL_QUE_FUNCIONO',
            'name': 'NOMBRE_TIENDA',
            'region': 'REGION',
        }}
        tmp = reg_path.with_suffix('.tmp')
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
        tmp.replace(reg_path)
    finally:
        fcntl.flock(lf, fcntl.LOCK_UN)
done   = sum(1 for v in data.values() if v.get('status') in ('ok','ok_preexisting'))
total  = len(data)
broken = sum(1 for v in data.values() if v.get('status') == 'broken')
print(f'Registro: {{done}}/{{total}} completados, {{broken}} rotos')
"

    # Registrar scrape_script en Open Profit (domain-configs):
    SCRIPT=$(python3 -c "import json; print(json.dumps(open('/tmp/DOMINIO.py').read()))")
    EXISTS=$(curl -s -H "Authorization: Bearer $TOKEN" {server_url}/admin/domain-configs \\
      | python3 -c "import sys,json; c=json.load(sys.stdin); print('yes' if any(x['domain']=='DOMINIO' for x in c) else 'no')")
    [ "$EXISTS" = "no" ] && \\
      curl -s -X POST {server_url}/admin/domain-configs \\
        -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \\
        -d "{{\\"domain\\":\\"DOMINIO\\",\\"scrape_script\\":$SCRIPT,\\"scrape_script_version\\":1}}" \\
    || \\
      curl -s -X PUT {server_url}/admin/domain-configs/DOMINIO \\
        -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \\
        -d "{{\\"domain\\":\\"DOMINIO\\",\\"scrape_script\\":$SCRIPT,\\"scrape_script_version\\":1}}"

    # Subir URLs a Open Profit usando la API de KingStar Discover.
    # - Crea el proveedor en Open Profit si no existe (POST /links/crear-proveedor).
    # - Sube todas las URLs pendientes (uploaded_at IS NULL) en chunks de 200.
    # - Marca cada URL como subida para no repetirlas.
    # - Cuando el worker de verificación termine, subirá automáticamente las nuevas.
    curl -s -X POST http://localhost:7420/api/v1/providers/ID_PROVEEDOR/publish \\
      -H "Content-Type: application/json" | python3 -m json.tool
    # Respuesta esperada: {{"uploaded": N, "skipped": 0, "errors": [], "pending_after": 0}}

    # Verificar que el proveedor y sus URLs son visibles en Open Profit:
    curl -s -H "Authorization: Bearer $TOKEN" {server_url}/links/proveedores \\
      | python3 -c "import sys,json; print([p.get('dominio') for p in json.load(sys.stdin).get('proveedores',[])])"

    # Test E2E worker:
    docker exec open_profit_local_worker bash -c "timeout 60 python3 -c \\"
import subprocess,sys,json,tempfile,os,urllib.request
key=open('/keys/device_key.txt').read().strip()
url_test='URL_TEST'
req=urllib.request.Request(
  '{server_url}/worker/normal/plan?url='+urllib.request.quote(url_test,safe=''),
  headers={{'X-Worker-Key':key}})
data=json.loads(urllib.request.urlopen(req,timeout=10).read())
script=data.get('python_script','')
fd,path=tempfile.mkstemp(suffix='.py')
os.write(fd,script.encode());os.close(fd)
proc=subprocess.run([sys.executable,path,url_test],capture_output=True,text=True,timeout=55)
os.remove(path)
out=proc.stdout.strip();idx=out.find('[')
if idx>=0:out=out[idx:]
prods=json.loads(out) if out else []
print(json.dumps({{'domain':'DOMINIO','count':len(prods),'ok':len(prods)>=3}}))
\\" 2>&1"

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
REPASO DE SCRIPTS ANTERIORES (después de cada nuevo proveedor)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Después de registrar cada tienda nueva, ejecutar los scripts de todos los proveedores
anteriores para detectar si alguno rompió (los ecommerces cambian CSS con frecuencia):

    python3 << 'REPASO'
import json, subprocess, pathlib

scripts_dir = pathlib.Path("{SCRIPTS_DIR}")
reg = json.loads((scripts_dir / "_registry.json").read_text())
broken = []
for domain, info in sorted(reg.items()):
    test_url = info.get("test_url","")
    if not test_url: continue
    # Buscar el script en la subcarpeta del tier (tier1, tier2, tier3, tier4)
    script_path = info.get("script_path","")
    if script_path:
        script = pathlib.Path(script_path)
    else:
        tier = info.get("tier", 1)
        script = scripts_dir / f"tier{{tier}}" / f"{{domain}}.py"
    if not script.exists(): continue

    subprocess.run(["docker","cp", str(script), f"open_profit_local_worker:/tmp/{{domain}}.py"],
                   capture_output=True)
    r = subprocess.run(
        ["docker","exec","open_profit_local_worker","python3",f"/tmp/{{domain}}.py",test_url],
        capture_output=True, text=True, timeout=60)
    try:
        out = r.stdout.strip()
        idx = out.find("[")
        prods = json.loads(out[idx:]) if idx >= 0 else []
        count = len(prods)
        status = "✓" if count >= 3 else "✗"
        print(f"{{status}} {{domain:40s}} tier={{info['tier']}} count={{count}}")
        if count < 3:
            broken.append(domain)
    except Exception as e:
        print(f"✗ {{domain:40s}} ERROR: {{e}}")
        broken.append(domain)

if broken:
    print(f"\\nAviso: {{len(broken)}} scripts rotos: {{broken}}")
    print("Volver a detectar selectores con Playwright y actualizar cada uno.")
else:
    print("\\n✓ Todos los scripts anteriores siguen funcionando.")
REPASO

Si hay scripts rotos: usar Playwright para re-detectar selectores actuales de esa tienda
y subir la versión corregida a Open Profit (scrape_script_version + 1).

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
AL TERMINAR EL BATCH
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

1. Mostrar tabla resumen del batch:

   | # | Dominio | Región | Tier | Carpeta script | Docker | Open Profit | E2E |
   |---|---------|--------|------|----------------|--------|-------------|-----|
   (una fila por tienda — Tier indica tier1/tier2/tier3/tier4, ✓/✗)

2. Mostrar estado global del registro:

    python3 -c "
import json, pathlib, collections
data = json.loads(pathlib.Path('{SCRIPTS_DIR}/_registry.json').read_text())
by_status = collections.Counter(v.get('status','?') for v in data.values())
by_tier   = collections.Counter(v.get('tier') for v in data.values() if v.get('status')=='ok')
total = len(data)
done  = by_status.get('ok',0) + by_status.get('ok_preexisting',0)
print(f'PROGRESO GLOBAL: {{done}}/{{total}} completados')
print(f'  Por tier: {{dict(by_tier)}}')
print(f'  Pendientes: {{by_status.get(\"pending\",0)}}')
print(f'  Rotos: {{by_status.get(\"broken\",0)}}')
remaining = [d for d,v in data.items() if v.get('status')=='pending']
if remaining:
    print(f'Siguiente batch empieza por: {{remaining[0]}}')
"

3. Si hay pendientes: cierra esta sesión y abre una nueva con el siguiente archivo batch.
   El registro mantiene el estado — la nueva sesión arrancará exactamente donde quedó este.

{"Si este era el ÚLTIMO BATCH:" if batch_num == n_batches else ""}
{"  ✓ Todos los proveedores procesados. Revisar los marcados como broken o pending." if batch_num == n_batches else ""}
"""
