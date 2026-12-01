"""
Kingstar Discover — Headless Worker Runner
==========================================
Lanza workers reales (DiscoverWorker / VerifyWorker) con una QCoreApplication
mínima (sin ventana) para que puedan ser invocados desde el API server sin
necesitar la GUI de PyQt.

Uso:
    python3 api_runner.py --mode discover --provider_id 3
    python3 api_runner.py --mode verify   --provider_id 3 --verify_mode headless

El runner escribe su estado en worker_logs (DB) y en stdout para que el
proceso padre (api_server.py) pueda leer el PID y hacer kill para parar.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys

# ── Asegurarse de que el root del proyecto esté en el path ────────────────────
_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from demo import activar_si_demo

activar_si_demo()

import models.database as db
db.init_db()


def _log(provider_id: int, level: str, msg: str):
    """Escribe en worker_logs y en stdout."""
    db.add_worker_log(provider_id, level, msg)
    print(f"[{level.upper()}] {msg}", flush=True)


def main():
    parser = argparse.ArgumentParser(description="Kingstar Discover headless worker")
    parser.add_argument("--mode", choices=["discover", "verify"], required=True)
    parser.add_argument("--provider_id", type=int, required=True)
    parser.add_argument(
        "--verify_mode",
        choices=["local", "headless", "docker"],
        default="local",
        help="Modo de verificación (solo para --mode verify)",
    )
    args = parser.parse_args()

    provider = db.get_provider(args.provider_id)
    if not provider:
        print(f"ERROR: Provider {args.provider_id} no encontrado.", file=sys.stderr)
        sys.exit(1)

    # ── Crear QCoreApplication mínima (sin GUI, sin ventana) ─────────────────
    from PyQt6.QtCore import QCoreApplication, QTimer
    app = QCoreApplication(sys.argv)

    worker = None

    # ── Señal SIGTERM/SIGINT → parar worker limpiamente ─────────────────────
    def _handle_signal(signum, frame):
        _log(args.provider_id, "warn", f"Señal {signum} recibida — deteniendo worker...")
        if worker is not None and hasattr(worker, "request_stop"):
            worker.request_stop()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    # ── DISCOVER ─────────────────────────────────────────────────────────────
    if args.mode == "discover":
        from workers.discover_worker import DiscoverWorker

        worker = DiscoverWorker(
            provider_id=provider.id,
            url=provider.url,
            selectors=provider.selectors,
            crawl_state=provider.crawl_state,
        )

        worker.status_msg.connect(
            lambda msg: _log(provider.id, "info", msg)
        )
        worker.url_found.connect(
            lambda url, desc: _log(provider.id, "info", f"URL_FOUND: {url}")
        )
        worker.progress.connect(
            lambda idx, total: _log(provider.id, "info", f"PROGRESS: {idx}/{total}")
        )
        worker.captcha_detected.connect(
            lambda: _log(provider.id, "warn", "CAPTCHA detectado — intervención manual necesaria")
        )
        worker.error.connect(
            lambda e: (_log(provider.id, "error", e), app.quit())
        )
        worker.finished_ok.connect(
            lambda: (_log(provider.id, "info", "DISCOVER_DONE"), app.quit())
        )

    # ── VERIFY ───────────────────────────────────────────────────────────────
    elif args.mode == "verify":
        from workers.verify_worker import VerifyWorker

        worker = VerifyWorker(
            provider_id=provider.id,
            selectors=provider.selectors,
            mode=args.verify_mode,
        )

        worker.status_msg.connect(
            lambda msg: _log(provider.id, "info", msg)
        )
        worker.progress.connect(
            lambda checked, total, valid, invalid: _log(
                provider.id, "info",
                f"PROGRESS: {checked}/{total} | ok={valid} fail={invalid}"
            )
        )
        worker.error.connect(
            lambda e: (_log(provider.id, "error", e), app.quit())
        )
        worker.finished_ok.connect(
            lambda: (_log(provider.id, "info", "VERIFY_DONE"), app.quit())
        )

    # ── Arrancar el worker en un QThread y ejecutar el event loop ────────────
    _log(args.provider_id, "info", f"Runner PID={os.getpid()} iniciando mode={args.mode}")
    worker.start()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
