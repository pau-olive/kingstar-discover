"""Provider card widget — shows status, progress, and controls for a single provider."""
from __future__ import annotations

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QAction, QFont
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
    QInputDialog,
)

from models.provider import PHASE_LABELS, Provider, Phase, Status

_VERIFY_MODES = [
    ("local",    "Local",    "Chrome real con anti-detección (stealth)"),
    ("headless", "Headless", "Playwright headless — rápido, revela bloqueos de bot"),
    ("docker",   "Docker",   "Contenedor dedicado por proveedor — imagen de worker real, no conecta al backend"),
]
_VERIFY_MODE_SHORT = {m: s for m, s, _ in _VERIFY_MODES}
_VERIFY_MODE_DESC  = {m: d for m, _, d in _VERIFY_MODES}


class ProviderCard(QFrame):
    """Compact card for a single provider in the main list."""

    play_clicked = pyqtSignal(int)
    pause_clicked = pyqtSignal(int)
    delete_clicked = pyqtSignal(int)
    card_clicked = pyqtSignal(int)
    edit_selectors_clicked = pyqtSignal(int)
    scrape_script_clicked = pyqtSignal(int)
    normalize_rules_clicked = pyqtSignal(int)
    reset_phase_clicked = pyqtSignal(int, str)  # provider_id, phase name
    verify_mode_changed = pyqtSignal(int, str)  # provider_id, new_mode
    reset_antibot_clicked = pyqtSignal(int)  # provider_id
    remove_duplicates_clicked = pyqtSignal(int)  # provider_id
    export_for_claude_clicked = pyqtSignal(int)  # provider_id
    selection_changed = pyqtSignal(int, bool)  # provider_id, is_checked
    save_for_later_clicked = pyqtSignal(int)   # provider_id

    def __init__(self, provider: Provider, parent: QWidget | None = None):
        super().__init__(parent)
        self.provider = provider
        self._verify_mode: str = "local"  # per-provider verify mode
        self._discover_cat_idx: int = 0
        self._discover_total_cats: int = 0
        self._setup_ui()
        self._select_cb.toggled.connect(
            lambda checked, pid=provider.id: self.selection_changed.emit(pid, checked)
        )
        self.refresh(provider)

    def _setup_ui(self):
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setStyleSheet("""
            ProviderCard {
                background: #1e1e2e;
                border: 1px solid #2a2b3d;
                border-radius: 10px;
                padding: 12px;
            }
            ProviderCard:hover {
                border-color: #7aa2f7;
                background: #222236;
            }
        """)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 10, 14, 10)
        root.setSpacing(6)

        # ── Row 1: name + phase badge ─────────────────────────────────
        top = QHBoxLayout()

        self._select_cb = QCheckBox()
        self._select_cb.setVisible(False)
        self._select_cb.setToolTip("Seleccionar para generar prompt de IA en lote")
        self._select_cb.setStyleSheet(
            "QCheckBox { color: #7aa2f7; font-size: 12px; }"
            "QCheckBox::indicator { width: 16px; height: 16px; }"
        )
        top.addWidget(self._select_cb)

        self._name_lbl = QLabel()
        self._name_lbl.setFont(QFont("Segoe UI", 12, QFont.Weight.Bold))
        self._name_lbl.setStyleSheet("color: #e0e4f0;")
        top.addWidget(self._name_lbl)

        self._phase_badge = QLabel()
        self._phase_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._phase_badge.setFixedHeight(24)
        self._phase_badge.setStyleSheet("border-radius: 6px; padding: 2px 10px; font-size: 11px; font-weight: 600;")
        top.addWidget(self._phase_badge)

        top.addStretch()

        self._status_lbl = QLabel()
        self._status_lbl.setStyleSheet("color: #9aa5ce; font-size: 11px;")
        top.addWidget(self._status_lbl)

        root.addLayout(top)

        # ── Row 2: URL + región ───────────────────────────────────────
        url_row = QHBoxLayout()
        url_row.setSpacing(8)
        self._url_lbl = QLabel()
        self._url_lbl.setStyleSheet("color: #828bb8; font-size: 11px;")
        self._url_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        url_row.addWidget(self._url_lbl, stretch=1)
        self._region_lbl = QLabel()
        self._region_lbl.setStyleSheet(
            "color: #7aa2f7; background: #7aa2f720; border: 1px solid #7aa2f740; "
            "border-radius: 4px; padding: 1px 6px; font-size: 10px; font-weight: 600;"
        )
        self._region_lbl.hide()
        url_row.addWidget(self._region_lbl)
        root.addLayout(url_row)

        # ── Row 3: progress bar + counts ──────────────────────────────
        prog_row = QHBoxLayout()
        self._progress = QProgressBar()
        self._progress.setFixedHeight(8)
        self._progress.setTextVisible(False)
        self._progress.setStyleSheet("""
            QProgressBar { background: #2a2b3d; border-radius: 4px; }
            QProgressBar::chunk { background: #7aa2f7; border-radius: 4px; }
        """)
        prog_row.addWidget(self._progress, stretch=1)

        self._count_lbl = QLabel()
        self._count_lbl.setStyleSheet("color: #9aa5ce; font-size: 11px; min-width: 120px;")
        self._count_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        self._count_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        prog_row.addWidget(self._count_lbl)
        root.addLayout(prog_row)

        # ── Row 4: phase timeline (clickable rollback) ─────────────────
        phase_row = QHBoxLayout()
        phase_row.setSpacing(6)
        self._step_plan_btn = QPushButton("Selectores")
        self._step_plan_btn.setFixedHeight(24)
        self._step_plan_btn.clicked.connect(lambda: self.reset_phase_clicked.emit(self.provider.id, "plan"))
        phase_row.addWidget(self._step_plan_btn)

        phase_row.addWidget(QLabel("→"))

        self._step_discover_btn = QPushButton("Descubrimiento")
        self._step_discover_btn.setFixedHeight(24)
        self._step_discover_btn.clicked.connect(lambda: self.reset_phase_clicked.emit(self.provider.id, "discover"))
        phase_row.addWidget(self._step_discover_btn)

        phase_row.addWidget(QLabel("→"))

        self._step_script_btn = QPushButton("Crear Script")
        self._step_script_btn.setFixedHeight(24)
        self._step_script_btn.clicked.connect(lambda: self.reset_phase_clicked.emit(self.provider.id, "script"))
        phase_row.addWidget(self._step_script_btn)

        phase_row.addWidget(QLabel("→"))

        self._step_verify_btn = QPushButton("Subir web")
        self._step_verify_btn.setFixedHeight(24)
        self._step_verify_btn.clicked.connect(lambda: self.reset_phase_clicked.emit(self.provider.id, "verify"))
        phase_row.addWidget(self._step_verify_btn)

        phase_row.addWidget(QLabel("→"))

        self._step_done_lbl = QPushButton("Listo")
        self._step_done_lbl.setFixedHeight(24)
        self._step_done_lbl.setCursor(Qt.CursorShape.PointingHandCursor)
        self._step_done_lbl.clicked.connect(lambda: self.reset_phase_clicked.emit(self.provider.id, "done"))
        phase_row.addWidget(self._step_done_lbl)
        phase_row.addStretch()

        root.addLayout(phase_row)

        # ── Row 5: error message (hidden by default) ──────────────────
        self._error_lbl = QLabel()
        self._error_lbl.setStyleSheet("color: #f7768e; font-size: 11px;")
        self._error_lbl.setWordWrap(True)
        self._error_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._error_lbl.hide()
        root.addWidget(self._error_lbl)

        # ── Row 6: buttons ────────────────────────────────────────────
        btn_row = QHBoxLayout()
        btn_row.addStretch()

        self._play_btn = QPushButton("▶ Continuar")
        self._play_btn.setStyleSheet(self._btn_style("#9ece6a", "#1a2e1a"))
        self._play_btn.setFixedHeight(30)
        self._play_btn.clicked.connect(lambda: self.play_clicked.emit(self.provider.id))
        btn_row.addWidget(self._play_btn)

        self._pause_btn = QPushButton("‖ Pausar")
        self._pause_btn.setStyleSheet(self._btn_style("#e0af68", "#2e2516"))
        self._pause_btn.setFixedHeight(30)
        self._pause_btn.clicked.connect(lambda: self.pause_clicked.emit(self.provider.id))
        btn_row.addWidget(self._pause_btn)

        self._edit_sel_btn = QPushButton("Selectores")
        self._edit_sel_btn.setStyleSheet(self._btn_style("#bb9af7", "#1e1a2e"))
        self._edit_sel_btn.setFixedHeight(30)
        self._edit_sel_btn.clicked.connect(lambda: self.edit_selectors_clicked.emit(self.provider.id))
        btn_row.addWidget(self._edit_sel_btn)

        self._scrape_btn = QPushButton("Scrape")
        self._scrape_btn.setStyleSheet(self._btn_style("#7dcfff", "#0d1e2e"))
        self._scrape_btn.setFixedHeight(30)
        self._scrape_btn.clicked.connect(lambda: self.scrape_script_clicked.emit(self.provider.id))
        btn_row.addWidget(self._scrape_btn)

        self._normalize_btn = QPushButton("Normalizar")
        self._normalize_btn.setStyleSheet(self._btn_style("#e0af68", "#2e2516"))
        self._normalize_btn.setFixedHeight(30)
        self._normalize_btn.clicked.connect(lambda: self.normalize_rules_clicked.emit(self.provider.id))
        btn_row.addWidget(self._normalize_btn)

        self._reset_btn = QPushButton("↩ Reiniciar fase")
        self._reset_btn.setStyleSheet(self._btn_style("#7dcfff", "#0d1e2e"))
        self._reset_btn.setFixedHeight(30)
        self._reset_btn.clicked.connect(self._on_reset_phase)
        btn_row.addWidget(self._reset_btn)

        self._verify_mode_btn = QPushButton("Verificar: local")
        self._verify_mode_btn.setStyleSheet(self._btn_style("#e0af68", "#2e2516"))
        self._verify_mode_btn.setFixedHeight(30)
        self._verify_mode_btn.setToolTip("Modo de verificación para esta web (local / headless / Docker)")
        self._verify_mode_btn.clicked.connect(self._on_pick_verify_mode)
        self._verify_mode_btn.setVisible(False)
        btn_row.addWidget(self._verify_mode_btn)

        self._reset_antibot_btn = QPushButton("Resetear anti-bot")
        self._reset_antibot_btn.setStyleSheet(self._btn_style("#f7768e", "#2e0d11"))
        self._reset_antibot_btn.setFixedHeight(30)
        self._reset_antibot_btn.setToolTip("Resetear URLs marcadas como bloqueadas por anti-bot para re-verificarlas")
        self._reset_antibot_btn.clicked.connect(lambda: self.reset_antibot_clicked.emit(self.provider.id))
        self._reset_antibot_btn.setVisible(False)
        btn_row.addWidget(self._reset_antibot_btn)

        self._dedupe_btn = QPushButton("Borrar duplicadas")
        self._dedupe_btn.setStyleSheet(self._btn_style("#c0caf5", "#1b1d2a"))
        self._dedupe_btn.setFixedHeight(30)
        self._dedupe_btn.setToolTip("Eliminar URLs duplicadas para este proveedor")
        self._dedupe_btn.clicked.connect(lambda: self.remove_duplicates_clicked.emit(self.provider.id))
        self._dedupe_btn.setVisible(False)
        btn_row.addWidget(self._dedupe_btn)

        self._live_excel_btn = QPushButton("Excel en vivo")
        self._live_excel_btn.setStyleSheet(self._btn_style("#7dcfff", "#0d1e2e"))
        self._live_excel_btn.setFixedHeight(30)
        self._live_excel_btn.setToolTip("Abrir el Excel generado en tiempo real durante el descubrimiento")
        self._live_excel_btn.clicked.connect(self._on_open_live_excel)
        self._live_excel_btn.setVisible(False)
        self._live_excel_path: str = ""
        btn_row.addWidget(self._live_excel_btn)

        self._excel_btn = QPushButton("Excel")
        self._excel_btn.setStyleSheet(self._btn_style("#9ece6a", "#1a2e1a"))
        self._excel_btn.setFixedHeight(30)
        self._excel_btn.clicked.connect(self._on_export_excel)
        btn_row.addWidget(self._excel_btn)

        self._export_claude_btn = QPushButton("Prompt Claude")
        self._export_claude_btn.setStyleSheet(self._btn_style("#bb9af7", "#1e1a2e"))
        self._export_claude_btn.setFixedHeight(30)
        self._export_claude_btn.clicked.connect(
            lambda: self.export_for_claude_clicked.emit(self.provider.id)
        )
        btn_row.addWidget(self._export_claude_btn)

        self._save_later_btn = QPushButton("Guardar")
        self._save_later_btn.setStyleSheet(self._btn_style("#e0af68", "#2e2516"))
        self._save_later_btn.setFixedHeight(30)
        self._save_later_btn.setToolTip("Aparcar este proveedor — desaparece de la lista principal y se puede restaurar desde «Guardados»")
        self._save_later_btn.clicked.connect(lambda: self.save_for_later_clicked.emit(self.provider.id))
        btn_row.addWidget(self._save_later_btn)

        self._delete_btn = QPushButton("Eliminar")
        self._delete_btn.setStyleSheet(self._btn_style("#f7768e", "#2e1520"))
        self._delete_btn.setFixedHeight(30)
        self._delete_btn.clicked.connect(self._on_delete)
        btn_row.addWidget(self._delete_btn)

        root.addLayout(btn_row)

    @staticmethod
    def _btn_style(fg: str, bg: str) -> str:
        return (
            f"QPushButton {{ background: {bg}; color: {fg}; border: 1px solid {fg}40; border-radius: 6px; "
            f"padding: 4px 14px; font-weight: 600; font-size: 12px; }}"
            f"QPushButton:hover {{ background: {fg}; color: #1a1b26; border-color: {fg}; }}"
        )

    @staticmethod
    def _compact_button_text(text: str, fallback: str) -> str:
        value = str(text or "").strip()
        if not value:
            return fallback
        if len(value) <= 18:
            return value
        return value[:17] + "…"

    @staticmethod
    def _phase_step_style(active: bool, done: bool = False) -> str:
        if active:
            return (
                "QPushButton { background:#7aa2f740; color:#7aa2f7; border:1px solid #7aa2f780; "
                "border-radius:6px; padding:2px 8px; font-size:11px; font-weight:700; }"
                "QPushButton:hover { background:#7aa2f760; }"
            )
        if done:
            return (
                "QPushButton { background:#9ece6a20; color:#9ece6a; border:1px solid #9ece6a55; "
                "border-radius:6px; padding:2px 8px; font-size:11px; font-weight:600; }"
                "QPushButton:hover { background:#9ece6a35; }"
            )
        return (
            "QPushButton { background:#2a2b3d; color:#6b6e8a; border:1px solid #414868; "
            "border-radius:6px; padding:2px 8px; font-size:11px; font-weight:600; }"
            "QPushButton:hover { background:#32344a; color:#c0caf5; }"
        )

    def refresh(self, provider: Provider):
        self.provider = provider
        self._select_cb.setVisible((provider.discovered_count or 0) >= 20)
        self._name_lbl.setText(provider.domain)
        self._url_lbl.setText(provider.url)
        if provider.region:
            self._region_lbl.setText(provider.region.upper())
            self._region_lbl.show()
        else:
            self._region_lbl.hide()

        # Phase badge
        color = provider.phase_color
        self._phase_badge.setText(provider.phase_label)
        self._phase_badge.setStyleSheet(
            f"background: {color}35; color: {color}; border: 1px solid {color}50; border-radius: 6px; "
            f"padding: 2px 10px; font-size: 11px; font-weight: 600;"
        )

        # Status
        status_map = {
            Status.IDLE: ("■ En espera", "#9aa5ce"),
            Status.RUNNING: ("Ejecutando", "#7aa2f7"),
            Status.PAUSED: ("‖ Pausado", "#e0af68"),
            Status.ERROR: ("✗ Error", "#f7768e"),
        }
        s_text, s_color = status_map.get(provider.status, ("?", "#888"))
        self._status_lbl.setText(s_text)
        self._status_lbl.setStyleSheet(f"color: {s_color}; font-size: 11px;")

        # Progress
        total = provider.discovered_count or 0
        done = provider.verified_count or 0
        if provider.phase == Phase.DISCOVER:
            if self._discover_total_cats > 0:
                self._progress.setMaximum(self._discover_total_cats)
                self._progress.setValue(self._discover_cat_idx)
                self._count_lbl.setText(
                    f"Cat {self._discover_cat_idx}/{self._discover_total_cats} · {total} URLs"
                )
            else:
                self._progress.setMaximum(0)  # indeterminate
                self._count_lbl.setText(f"{total} URLs encontradas")
        elif provider.phase == Phase.VERIFY and total > 0:
            self._progress.setMaximum(0)  # indeterminate while uploading
            self._count_lbl.setText(f"{total} URLs — subiendo a web…")
        elif provider.phase in (Phase.DONE, Phase.EXPORTED):
            self._progress.setMaximum(1)
            self._progress.setValue(1)
            self._count_lbl.setText(f"{total} URLs — ✓{provider.valid_count} ✗{provider.invalid_count}")
        elif provider.phase == Phase.SCRIPT:
            self._progress.setMaximum(1)
            self._progress.setValue(0)
            self._count_lbl.setText(f"{total} URLs descubiertas" if total > 0 else "Sin URLs aún")
        else:
            self._progress.setMaximum(1)
            self._progress.setValue(0)
            self._count_lbl.setText("")

        # Error
        if provider.error_msg:
            self._error_lbl.setText(provider.error_msg)
            self._error_lbl.show()
        else:
            self._error_lbl.hide()

        # Button visibility
        is_running = provider.status == Status.RUNNING
        is_terminal = provider.phase in (Phase.DONE, Phase.EXPORTED)
        has_urls = (provider.discovered_count or 0) > 0
        scrape_label = provider.scrape_script_name or ("Scrape cargado" if provider.has_scrape_script else "Scrape")
        normalize_label = provider.normalize_json_name or ("Normalizar listo" if provider.has_normalize_rules else "Normalizar")

        self._scrape_btn.setText(self._compact_button_text(scrape_label, "Scrape"))
        self._scrape_btn.setToolTip(scrape_label)
        self._normalize_btn.setText(self._compact_button_text(normalize_label, "Normalizar"))
        self._normalize_btn.setToolTip(normalize_label)

        # Play button label changes based on phase
        if provider.phase == Phase.VERIFY:
            self._play_btn.setText("Subir a web")
        else:
            self._play_btn.setText("▶ Continuar")

        self._play_btn.setVisible(not is_running and not is_terminal)
        self._pause_btn.setVisible(is_running)
        self._edit_sel_btn.setVisible(provider.phase != Phase.PLAN)
        self._scrape_btn.setEnabled(not is_running)
        self._normalize_btn.setEnabled(not is_running)
        self._reset_btn.setVisible(provider.phase != Phase.PLAN and not is_running)
        # Verify mode picker: no longer relevant (VERIFY now means upload, not scraping)
        self._verify_mode_btn.setVisible(False)
        self._reset_antibot_btn.setVisible(False)
        self._dedupe_btn.setVisible(has_urls and not is_running)
        self._dedupe_btn.setEnabled(not is_running)
        self._excel_btn.setVisible(has_urls)
        self._delete_btn.setVisible(True)

        # Timeline styles + enabled state (allow rollback while not running)
        phase_order = [Phase.PLAN, Phase.DISCOVER, Phase.SCRIPT, Phase.VERIFY, Phase.DONE]
        try:
            idx = phase_order.index(provider.phase if provider.phase in phase_order else Phase.DONE)
        except Exception:
            idx = 0
        self._step_plan_btn.setStyleSheet(self._phase_step_style(active=(idx == 0), done=(idx > 0)))
        self._step_discover_btn.setStyleSheet(self._phase_step_style(active=(idx == 1), done=(idx > 1)))
        self._step_script_btn.setStyleSheet(self._phase_step_style(active=(idx == 2), done=(idx > 2)))
        self._step_verify_btn.setStyleSheet(self._phase_step_style(active=(idx == 3), done=(idx > 3)))
        
        done_active = provider.phase in (Phase.DONE, Phase.EXPORTED)
        self._step_done_lbl.setStyleSheet(self._phase_step_style(active=done_active, done=False))
        self._step_done_lbl.setEnabled(not is_running)

        can_jump = not is_running
        self._step_plan_btn.setEnabled(can_jump)
        self._step_discover_btn.setEnabled(can_jump)
        self._step_script_btn.setEnabled(can_jump)
        self._step_verify_btn.setEnabled(can_jump)

    def _on_pick_verify_mode(self):
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background:#1e1e2e; color:#e0e4f0; border:1px solid #2a2b3d; padding:4px; } "
            "QMenu::item { padding:5px 20px 5px 8px; } "
            "QMenu::item:selected { background:#7aa2f740; }"
        )
        for mode, short, desc in _VERIFY_MODES:
            label = ("✓ " if mode == self._verify_mode else "   ") + short
            act = QAction(label, self)
            act.setData(mode)
            act.setToolTip(desc)
            menu.addAction(act)

        chosen = menu.exec(self.mapToGlobal(self._verify_mode_btn.rect().bottomLeft()))
        if chosen and chosen.data() != self._verify_mode:
            self._verify_mode = chosen.data()
            short = _VERIFY_MODE_SHORT.get(self._verify_mode, self._verify_mode)
            self._verify_mode_btn.setText(f"{short}")
            self._verify_mode_btn.setToolTip(
                f"Modo verificación: {_VERIFY_MODE_DESC.get(self._verify_mode, '')}"
            )
            self.verify_mode_changed.emit(self.provider.id, self._verify_mode)

    def get_verify_mode(self) -> str:
        return self._verify_mode

    def _on_reset_phase(self):
        from PyQt6.QtWidgets import QMenu
        from PyQt6.QtGui import QAction
        menu = QMenu(self)
        menu.setStyleSheet("QMenu { background:#1e1e2e; color:#e0e4f0; border:1px solid #2a2b3d; } QMenu::item:selected { background:#7aa2f740; }")
        phases = [("Volver a Plan (reconfigurar)", "plan"),
                  ("Volver a Discover (redescubrir URLs)", "discover"),
                  ("Volver a Script (editar script)", "script"),
                  ("Volver a Subir a web", "verify")]
        for label, phase_name in phases:
            act = QAction(label, self)
            act.setData(phase_name)
            menu.addAction(act)
        chosen = menu.exec(self.mapToGlobal(self._reset_btn.pos()))
        if chosen:
            self.reset_phase_clicked.emit(self.provider.id, chosen.data())

    def set_live_excel_path(self, path: str):
        """Called by MainWindow when a live Excel snapshot is saved for this provider."""
        self._live_excel_path = path
        self._live_excel_btn.setToolTip(f"Abrir: {path}")
        self._live_excel_btn.setVisible(True)

    def _on_open_live_excel(self):
        import os, subprocess, sys
        path = self._live_excel_path
        if not path or not os.path.exists(path):
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.warning(self, "Excel no disponible",
                                "Aún no se ha generado ningún Excel en vivo.\n"
                                "Inicia el proceso de descubrimiento primero.")
            return
        try:
            if sys.platform == "win32":
                os.startfile(path)
            elif sys.platform == "darwin":
                subprocess.run(["open", path])
            else:
                subprocess.run(["xdg-open", path])
        except Exception as exc:
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.warning(self, "Error al abrir", str(exc))

    def _on_export_excel(self):
        from PyQt6.QtWidgets import QFileDialog, QMessageBox
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Exportar a Excel",
            f"{self.provider.domain}_urls.xlsx",
            "Excel (*.xlsx)",
        )
        if not path:
            return
        try:
            from utils.excel_export import export_provider_to_excel
            n = export_provider_to_excel(self.provider, path)
            QMessageBox.information(self, "Exportado", f"✓ {n} URLs exportadas a:\n{path}")
        except RuntimeError as e:
            QMessageBox.warning(self, "Error", str(e))
        except Exception as e:
            QMessageBox.warning(self, "Error", f"No se pudo exportar:\n{e}")

    def set_discover_progress(self, cat_idx: int, total_cats: int):
        """Llamado por MainWindow en cada señal progress del DiscoverWorker."""
        self._discover_cat_idx = cat_idx
        self._discover_total_cats = total_cats

    def _on_delete(self):
        r1 = QMessageBox.question(
            self,
            "Eliminar proveedor",
            f"¿Estás seguro de que quieres eliminar «{self.provider.domain}»?\n"
            f"Se borrarán todas las URLs descubiertas.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if r1 != QMessageBox.StandardButton.Yes:
            return

        text, ok = QInputDialog.getText(
            self,
            "Confirmar eliminación",
            "Escribe ELIMINAR para confirmar:",
        )
        if not ok or text.strip() != "ELIMINAR":
            return

        self.delete_clicked.emit(self.provider.id)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            # Don't fire card_clicked if a button was the actual target
            child = self.childAt(event.pos())
            if isinstance(child, QPushButton):
                super().mousePressEvent(event)
                return
            self.card_clicked.emit(self.provider.id)
        super().mousePressEvent(event)
