"""Verify worker — opens each discovered URL and checks that selectors can extract products.

Three verification modes:
  'local'    Default — launches real Chrome with full anti-detection stealth.
  'headless' Uses Playwright's built-in headless Chromium (no stealth).  Faster;
             reveals whether the site blocks plain bots at HTTP/JS level.
  'docker'   Starts a *dedicated, ephemeral* Docker container per provider that
             runs Chromium in CDP-only mode (no backend connection → NOT a normal
             worker).  Uses the real distributed-worker image so it benefits from
             the same code/browser as production workers.  The container is torn
             down automatically when verification finishes.
"""
from __future__ import annotations

import asyncio
import json
import subprocess

from PyQt6.QtCore import QThread, pyqtSignal

from browser.anti_detect import (
    accept_cookies,
    detect_antibot_challenge,
    get_or_create_page,
    launch_browser_session,
    navigate_with_cf_wait,
)
from models import database as db
from models.provider import Phase, Status
from utils.deps_installer import ensure_dependencies
from utils.domain_config import sync_provider_domain_config
from utils.normalize import apply_normalize_rules_batch
from utils.scrape_runner import has_declared_function, run_script_function

# Ordered list of Docker images to try for the verify container.
# Uses the real worker image so it shares the same browser/runtime as
# production workers and benefits from on-disk updates when rebuilt.
_WORKER_IMAGE_CANDIDATES = [
    "ks-test-worker-http",                   # manual build tag
    "kingstar-worker",                        # alternate custom tag
    "distributed-worker-kingstar_worker",     # docker-compose auto-name
    "mcr.microsoft.com/playwright/python:v1.53.0-jammy",  # fallback
]

# CDP base port for verify containers — each provider gets its own port in
# [_CDP_PORT_BASE, _CDP_PORT_BASE+99] so multiple providers can run in docker
# verify mode simultaneously without conflict.
_CDP_PORT_BASE = 9340

# HTTP status codes that clearly indicate bot-blocking
_BLOCK_HTTP_CODES = {403, 429, 503}


def _pick_docker_image() -> str:
    """Return the first available Docker image from _WORKER_IMAGE_CANDIDATES."""
    for img in _WORKER_IMAGE_CANDIDATES:
        try:
            r = subprocess.run(
                ["docker", "image", "inspect", img],
                capture_output=True, timeout=5,
            )
            if r.returncode == 0:
                return img
        except Exception:
            pass
    return _WORKER_IMAGE_CANDIDATES[-1]  # last is always available if pulled


class VerifyWorker(QThread):
    """Verifies discovered URLs by navigating and checking selectors extract ≥1 product."""

    progress = pyqtSignal(int, int, int, int)  # checked, total, valid, invalid
    status_msg = pyqtSignal(str)
    error = pyqtSignal(str)
    finished_ok = pyqtSignal()

    def __init__(self, provider_id: int, selectors: dict,
                 mode: str = "local", parent=None):
        """
        Args:
            mode: one of 'local', 'headless', 'docker'.
        """
        super().__init__(parent)
        self.provider_id = provider_id
        self.selectors = selectors
        self.mode = mode  # 'local' | 'headless' | 'docker'
        self._paused = False
        self._stop = False

        # Per-provider Docker resources — unique to this instance
        self._docker_container_name = f"ks_verify_{provider_id}"
        self._docker_cdp_port = _CDP_PORT_BASE + (provider_id % 100)
        self._docker_container_started = False  # did we start it?

    def request_pause(self):
        self._paused = True

    def request_resume(self):
        self._paused = False

    def request_stop(self):
        self._stop = True

    def run(self):
        try:
            asyncio.run(self._run_async())
        except Exception as exc:
            self.error.emit(str(exc))

    # ── Browser session factories ─────────────────────────────────────────

    async def _open_session(self, pw):
        if self.mode == "headless":
            return await self._open_headless_session(pw)
        if self.mode == "docker":
            return await self._open_docker_session(pw)
        try:
            return await launch_browser_session(
                pw, profile_suffix=f"verify_{self.provider_id}"
            )
        except Exception as exc:
            # Last-resort safety net: do not fail verification if local Chrome
            # is blocked by profile lock/instance conflicts.
            self.status_msg.emit(
                f"Aviso: Chrome local no disponible ({exc}). Fallback a headless."
            )
            self.mode = "headless"
            return await self._open_headless_session(pw)

    async def _open_headless_session(self, pw):
        """Playwright headless Chromium — fast, no stealth, reveals bot blocks."""
        from browser.anti_detect import STEALTH_JS
        browser = await pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        context = await browser.new_context(
            locale="es-ES",
            timezone_id="Europe/Madrid",
        )
        await context.add_init_script(STEALTH_JS)
        setattr(context, "_ks_browser", browser)
        return context

    async def _open_docker_session(self, pw):
        """Start a dedicated verify-only Docker container and connect via CDP.

        The container:
        - Uses the real worker image (same browser runtime as production)
        - Overrides the entrypoint — never connects to backend, never registers
          as a worker
        - Is ephemeral: named ks_verify_{provider_id}, torn down when done
        - Exposes CDP on a per-provider port (9340 + provider_id % 100)
        """
        cdp_url = f"http://localhost:{self._docker_cdp_port}"

        # Kill any stale container with the same name (from a previous run)
        self._stop_docker_container(silent=True)

        image = await asyncio.to_thread(_pick_docker_image)
        self.status_msg.emit(
            f"[{self._docker_container_name}] Iniciando contenedor CDP "
            f"(imagen: {image}, port: {self._docker_cdp_port})..."
        )
        await asyncio.to_thread(self._start_docker_container, image)

        # Wait up to 30 s for CDP to become reachable.
        # If container exits early, stop waiting and surface logs immediately.
        for attempt in range(30):
            await asyncio.sleep(1)
            if await self._cdp_reachable(cdp_url):
                break
            if not await asyncio.to_thread(self._docker_is_running):
                break
        else:
            docker_logs = await asyncio.to_thread(self._docker_logs_tail, 40)
            self._stop_docker_container(silent=False)
            raise RuntimeError(
                f"CDP del contenedor '{self._docker_container_name}' no respondió "
                f"en 30 s ({cdp_url}).\n"
                "Asegúrate de que Docker Desktop está activo y el puerto "
                f"{self._docker_cdp_port} está libre.\n"
                f"Últimos logs del contenedor:\n{docker_logs}"
            )

        if not await self._cdp_reachable(cdp_url):
            docker_logs = await asyncio.to_thread(self._docker_logs_tail, 40)
            self._stop_docker_container(silent=False)
            raise RuntimeError(
                f"CDP del contenedor '{self._docker_container_name}' no respondió "
                f"en 30 s ({cdp_url}).\n"
                "Asegúrate de que Docker Desktop está activo y el puerto "
                f"{self._docker_cdp_port} está libre.\n"
                f"Últimos logs del contenedor:\n{docker_logs}"
            )

        self.status_msg.emit(
            f"[{self._docker_container_name}] Conectado vía CDP — "
            "proveedor aislado, NO registrado como worker."
        )
        browser = await pw.chromium.connect_over_cdp(cdp_url)
        contexts = browser.contexts
        context = contexts[0] if contexts else await browser.new_context()
        return context

    def _start_docker_container(self, image: str):
        """Launch the Docker container overriding the entrypoint to expose raw CDP.

        The container does NOT receive SERVER_URL / DEVICE_KEY and never
        calls the backend — it just starts Chromium with remote-debugging.
        """
        cdp_port = self._docker_cdp_port
        container_name = self._docker_container_name

        # Chrome in headless mode binds CDP to 127.0.0.1 inside the container.
        # To expose CDP to the host, we launch a tiny TCP relay on 0.0.0.0:cdp_port.
        chrome_internal = cdp_port + 1000

        proxy_src = (
            "import glob,socket,subprocess,threading,time,sys\n"
            f"INT={chrome_internal}\nEXT={cdp_port}\n"
            "cands=glob.glob('/ms-playwright/**/chrome-linux/chrome', recursive=True)\n"
            "if not cands:\n"
            " print('Chrome not found in image', flush=True)\n"
            " sys.exit(1)\n"
            "chrome=cands[0]\n"
            "subprocess.Popen([chrome,'--headless=new','--no-sandbox','--disable-gpu',"
            "f'--remote-debugging-port={INT}','--remote-debugging-address=127.0.0.1',"
            "'--disable-dev-shm-usage','--user-data-dir=/tmp/chrome_verify'])\n"
            "for _ in range(20):\n"
            " try:\n"
            "  s=socket.create_connection(('127.0.0.1',INT), timeout=0.5); s.close(); break\n"
            " except Exception:\n"
            "  time.sleep(0.25)\n"
            "def relay(a,b):\n"
            " try:\n"
            "  while True:\n"
            "   d=a.recv(65536)\n"
            "   if not d:break\n"
            "   b.sendall(d)\n"
            " except Exception:\n"
            "  pass\n"
            " finally:\n"
            "  for x in (a,b):\n"
            "   try:x.close()\n"
            "   except Exception:pass\n"
            "srv=socket.socket()\n"
            "srv.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\n"
            "srv.bind(('0.0.0.0',EXT))\n"
            "srv.listen(16)\n"
            "while True:\n"
            " c,_=srv.accept()\n"
            " r=socket.socket();r.connect(('127.0.0.1',INT))\n"
            " threading.Thread(target=relay,args=(c,r),daemon=True).start()\n"
            " threading.Thread(target=relay,args=(r,c),daemon=True).start()\n"
        )

        cmd = [
            "docker", "run",
            "--detach",
            "--rm",
            "--name", container_name,
            "-p", f"{cdp_port}:{cdp_port}",
            "--shm-size=1gb",
            # Override entrypoint so /entrypoint.sh is never executed.
            "--entrypoint", "python3",
            image,
            "-c", proxy_src,
        ]

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode == 0:
            self._docker_container_started = True
            cid = result.stdout.strip()[:12]
            self.status_msg.emit(
                f"[{container_name}] Contenedor iniciado (id: {cid}) — "
                "sólo verificación, no conectado al backend."
            )
        else:
            raise RuntimeError(
                f"No se pudo iniciar contenedor Docker '{container_name}':\n"
                f"{result.stderr.strip()[:400]}"
            )

    def _docker_logs_tail(self, lines: int = 40) -> str:
        """Return recent logs for the verify container, best effort."""
        try:
            result = subprocess.run(
                ["docker", "logs", "--tail", str(lines), self._docker_container_name],
                capture_output=True,
                text=True,
                timeout=10,
            )
            out = (result.stdout or "").strip()
            err = (result.stderr or "").strip()
            merged = "\n".join(part for part in [out, err] if part)
            return merged[:2000] if merged else "(sin salida de logs)"
        except Exception as exc:
            return f"(no se pudieron leer logs: {exc})"

    def _docker_is_running(self) -> bool:
        """Return True when verify container exists and is running."""
        try:
            result = subprocess.run(
                [
                    "docker", "inspect", "-f",
                    "{{.State.Running}}",
                    self._docker_container_name,
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            return result.returncode == 0 and result.stdout.strip().lower() == "true"
        except Exception:
            return False

    def _stop_docker_container(self, *, silent: bool = False):
        """Remove the verify container (idempotent)."""
        try:
            subprocess.run(
                ["docker", "rm", "-f", self._docker_container_name],
                capture_output=True, timeout=10,
            )
            if not silent:
                self.status_msg.emit(
                    f"[{self._docker_container_name}] Contenedor de verificación eliminado."
                )
        except Exception:
            pass

    @staticmethod
    async def _cdp_reachable(url: str) -> bool:
        """Return True if the CDP /json/version endpoint responds 200."""
        try:
            import httpx
            async with httpx.AsyncClient(timeout=2) as client:
                r = await client.get(f"{url}/json/version")
                return r.status_code == 200
        except Exception:
            return False

    async def _close_session(self, session) -> None:
        """Close Playwright session and (if we started it) stop the Docker container."""
        try:
            if hasattr(session, "close"):
                await session.close()
        except Exception:
            pass
        try:
            browser_ref = getattr(session, "_ks_browser", None)
            if browser_ref is not None:
                await browser_ref.close()
        except Exception:
            pass
        if self._docker_container_started:
            await asyncio.to_thread(self._stop_docker_container)

    async def _run_async(self):
        from playwright.async_api import async_playwright

        provider = db.get_provider(self.provider_id)
        if not provider:
            self.error.emit("Proveedor no encontrado.")
            return

        try:
            sync_result = await sync_provider_domain_config(provider)
            if sync_result.get("updated"):
                provider = db.get_provider(self.provider_id) or provider
                self.status_msg.emit(
                    f"Configuración de {provider.domain} sincronizada (v{sync_result.get('version', 0)})."
                )
        except Exception as exc:
            self.status_msg.emit(f"Aviso: Sync de dominio omitida: {exc}")

        # ── Format validation (non-blocking) ─────────────────────────────
        try:
            from utils.format_guide import validate_scrape_script, validate_normalize_rules
            if provider.has_scrape_script:
                for err in validate_scrape_script(provider.scrape_script):
                    self.status_msg.emit(f"Aviso: [Script] {err}")
            for err in validate_normalize_rules(provider.normalize_json):
                self.status_msg.emit(f"Aviso: [Normalización] {err}")
        except Exception:
            pass

        if provider.has_scrape_script:
            try:
                await asyncio.to_thread(ensure_dependencies, provider.scrape_script, self.status_msg.emit)
            except Exception as exc:
                self.error.emit(f"No se pudieron instalar dependencias del script: {exc}")
                return

        selectors = provider.selectors
        use_script_extract = provider.has_scrape_script and has_declared_function(
            provider.scrape_script, "extract_products"
        )
        if provider.has_scrape_script and not use_script_extract:
            self.status_msg.emit(
                "Aviso: El script no define extract_products() — se usarán selectores CSS como fallback."
            )
        elif use_script_extract:
            self.status_msg.emit("Script con extract_products() detectado — verificación vía script.")

        urls = db.get_urls(self.provider_id)
        # Only verify URLs that are selected AND not yet checked
        pending = [u for u in urls if u.selected and u.is_valid is None]
        total = sum(1 for u in urls if u.selected)
        already_valid = sum(1 for u in urls if u.selected and u.is_valid is True)
        already_invalid = sum(1 for u in urls if u.selected and u.is_valid is False)

        if not pending:
            self.status_msg.emit("Todas las URLs ya están verificadas.")
            db.update_provider(self.provider_id, phase=Phase.DONE, status=Status.IDLE)
            self.finished_ok.emit()
            return

        sel_nombre = selectors.get("sel_nombre", "")
        sel_precio = selectors.get("sel_precio", "")
        sel_container = selectors.get("sel_container", "")

        db.update_provider(self.provider_id, status=Status.RUNNING, phase=Phase.VERIFY)

        mode_label = {"local": "local (Chrome)", "headless": "headless", "docker": "Docker"}.get(self.mode, self.mode)
        self.status_msg.emit(f"Verificando {len(pending)} URLs pendientes... [modo: {mode_label}]")

        async with async_playwright() as pw:
            session = await self._open_session(pw)

            # For headless/docker sessions the 'session' is a BrowserContext directly.
            # For 'local' it's a BrowserSession namedtuple. Normalise to context.
            if hasattr(session, "context"):
                context = session.context
            else:
                context = session  # BrowserContext duck-type

            pages = context.pages
            page = pages[0] if pages else await context.new_page()

            # ── Cloudflare/connectivity warmup on first URL ───────────
            if pending:
                self.status_msg.emit("Comprobando acceso al sitio...")
                try:
                    resp = await page.goto(
                        pending[0].url,
                        wait_until="domcontentloaded",
                        timeout=30_000,
                    )
                    if resp and resp.status in _BLOCK_HTTP_CODES:
                        self.status_msg.emit(
                            f"Bloqueo: HTTP {resp.status} en warmup — posible bloqueo IP/bot."
                        )
                    else:
                        blocked, reason = await detect_antibot_challenge(page)
                        if blocked:
                            self.status_msg.emit(
                                f"Bloqueo: Warmup bloqueado por anti-bot ({reason})."
                            )
                    if self.mode == "local":
                        # CF challenge wait only in local mode (needs visible browser)
                        from browser.anti_detect import _is_cloudflare_challenge
                        for _ in range(45):
                            if not await _is_cloudflare_challenge(page):
                                break
                            await asyncio.sleep(1)
                except Exception as exc:
                    self.status_msg.emit(f"Aviso: Warmup: {exc}")

            checked = total - len(pending)
            valid = already_valid
            invalid = already_invalid

            _was_paused = False
            for url_obj in pending:
                if self._paused:
                    _was_paused = True
                    while self._paused and not self._stop:
                        db.update_provider(self.provider_id, status=Status.PAUSED)
                        await asyncio.sleep(1)

                if self._stop:
                    break

                if _was_paused:
                    _was_paused = False
                    db.update_provider(self.provider_id, status=Status.RUNNING)
                self.status_msg.emit(f"Verificando ({checked + 1}/{total}): {url_obj.url}")

                ok = False
                err_msg = ""
                samples: list = []

                try:
                    resp = await page.goto(url_obj.url, wait_until="domcontentloaded", timeout=25000)

                    # ── Block/bot detection ────────────────────────────
                    if resp and resp.status in _BLOCK_HTTP_CODES:
                        if use_script_extract:
                            # Script may handle CF/block internally (e.g. archive fallback)
                            self.status_msg.emit(
                                f"  Aviso: ({checked + 1}/{total}) HTTP {resp.status} — intentando script: {url_obj.url[-60:]}"
                            )
                            raw_samples = await run_script_function(
                                provider.scrape_script, "extract_products", page
                            )
                            if raw_samples is None:
                                raw_samples = []
                            if isinstance(raw_samples, list):
                                samples = [dict(item) for item in raw_samples if isinstance(item, dict)]
                                samples = apply_normalize_rules_batch(samples, provider.normalize_json)
                            if samples:
                                ok = True
                                err_msg = f"script:{len(samples)} productos (CF bypass)"
                                self.status_msg.emit(
                                    f"  ✓ ({checked + 1}/{total}) [{len(samples)} prods] CF bypass: {url_obj.url[-60:]}"
                                )
                            else:
                                err_msg = f"HTTP {resp.status} — BLOQUEADO (script sin productos)"
                                self.status_msg.emit(
                                    f"  Bloqueo: ({checked + 1}/{total}) HTTP {resp.status} bloqueado, sin datos: {url_obj.url[-60:]}"
                                )
                        else:
                            err_msg = f"HTTP {resp.status} — BLOQUEADO"
                            self.status_msg.emit(
                                f"  Bloqueo: ({checked + 1}/{total}) HTTP {resp.status} (bloqueado): {url_obj.url[-60:]}"
                            )
                    elif resp and resp.status >= 400:
                        err_msg = f"HTTP {resp.status}"
                        self.status_msg.emit(
                            f"  ✗ ({checked + 1}/{total}) HTTP {resp.status}: {url_obj.url[-60:]}"
                        )
                    else:
                        await page.wait_for_timeout(1500)
                        await accept_cookies(page)

                        blocked, reason = await detect_antibot_challenge(page)
                        if blocked:
                            err_msg = f"CAPTCHA/Anti-bot detectado ({reason})"
                            self.status_msg.emit(
                                f"  Bloqueo: ({checked + 1}/{total}) Anti-bot detectado ({reason}): {url_obj.url[-60:]}"
                            )
                            samples = []
                            ok = False
                            db.update_url_validity(
                                url_obj.id,
                                ok,
                                err_msg,
                                sample_json=json.dumps(samples, ensure_ascii=False, default=str),
                            )
                            checked += 1
                            invalid += 1
                            self.progress.emit(checked, total, valid, invalid)
                            continue

                        if True:
                            if use_script_extract:
                                raw_samples = await run_script_function(
                                    provider.scrape_script,
                                    "extract_products",
                                    page,
                                )
                                if raw_samples is None:
                                    raw_samples = []
                                if not isinstance(raw_samples, list):
                                    raise RuntimeError("extract_products debe devolver list[dict]")
                                samples = [dict(item) for item in raw_samples if isinstance(item, dict)]
                                samples = apply_normalize_rules_batch(samples, provider.normalize_json)
                                if samples:
                                    ok = True
                                    err_msg = f"script:{len(samples)} productos"
                                    self.status_msg.emit(
                                        f"  ✓ ({checked + 1}/{total}) script [{len(samples)} productos]: {url_obj.url[-60:]}"
                                    )
                                else:
                                    err_msg = "script:0 productos"
                                    self.status_msg.emit(
                                        f"  ✗ ({checked + 1}/{total}) script sin productos: {url_obj.url[-60:]}"
                                    )
                            else:
                                # CSS selector based extraction
                                container_count = 0
                                nombre_count = 0
                                precio_count = 0
                                if sel_container:
                                    try:
                                        container_count = len(await page.query_selector_all(sel_container))
                                    except Exception:
                                        pass
                                if sel_nombre:
                                    try:
                                        nombre_count = len(await page.query_selector_all(sel_nombre))
                                    except Exception:
                                        pass
                                if sel_precio:
                                    try:
                                        precio_count = len(await page.query_selector_all(sel_precio))
                                    except Exception:
                                        pass

                                samples = []

                                if container_count >= 1:
                                    ok = True
                                    err_msg = f"contenedor:{container_count}"
                                    if sel_nombre:
                                        err_msg += f" nombre:{nombre_count}"
                                    if sel_precio:
                                        err_msg += f" precio:{precio_count}"

                                    samples = await self._extract_samples(
                                        page, sel_container, sel_nombre, sel_precio
                                    )
                                    samples = apply_normalize_rules_batch(samples, provider.normalize_json)
                                    self.status_msg.emit(
                                        f"  ✓ ({checked + 1}/{total}) contenedor:{container_count}"
                                        + (f" nombre:{nombre_count}" if sel_nombre else "")
                                        + (f" precio:{precio_count}" if sel_precio else "")
                                        + f" [{len(samples)} muestras]: {url_obj.url[-60:]}"
                                    )
                                else:
                                    has_nombre = nombre_count >= 1
                                    has_precio = precio_count >= 1
                                    if has_nombre and has_precio:
                                        ok = True
                                        err_msg = f"contenedor:0 nombre:{nombre_count} precio:{precio_count}"
                                        samples = await self._extract_samples(
                                            page, sel_container, sel_nombre, sel_precio
                                        )
                                        samples = apply_normalize_rules_batch(samples, provider.normalize_json)
                                        self.status_msg.emit(
                                            f"  ✓ ({checked + 1}/{total}) nombre+precio OK"
                                            + f" [{len(samples)} muestras]: {url_obj.url[-60:]}"
                                        )
                                    else:
                                        parts = [f"contenedor:{container_count}"]
                                        if sel_nombre:
                                            parts.append(f"nombre:{nombre_count}")
                                        if sel_precio:
                                            parts.append(f"precio:{precio_count}")
                                        err_msg = " ".join(parts)
                                        self.status_msg.emit(
                                            f"  ✗ ({checked + 1}/{total}) {err_msg}: {url_obj.url[-60:]}"
                                        )

                except Exception as e:
                    err_msg = str(e)[:200]
                    samples = []
                    self.status_msg.emit(f"  ✗ Error: {err_msg}")

                db.update_url_validity(
                    url_obj.id, ok, err_msg,
                    sample_json=json.dumps(samples, ensure_ascii=False, default=str),
                )
                checked += 1
                if ok:
                    valid += 1
                else:
                    invalid += 1

                self.progress.emit(checked, total, valid, invalid)

            # Done
            if self._stop:
                db.update_provider(self.provider_id, status=Status.PAUSED)
                self.status_msg.emit("Verificación pausada.")
                self._publish_pending()
            else:
                db.update_provider(self.provider_id, phase=Phase.DONE, status=Status.IDLE)
                self.status_msg.emit(
                    f"Verificación completada. ✓ {valid} válidas, ✗ {invalid} inválidas de {total}."
                )
                self._export_verified_products(provider)
                self._publish_pending()
                self.finished_ok.emit()

            try:
                await self._close_session(session)
            except Exception:
                pass

    def _publish_pending(self):
        """Sube a Open Profit todas las URLs con uploaded_at IS NULL."""
        from demo import es_demo
        if es_demo():
            self.status_msg.emit("Modo demo: no se publica nada en el backend.")
            return
        from workers.url_uploader import upload_pending_urls
        provider = db.get_provider(self.provider_id)
        if not provider:
            return
        domain = provider.domain or provider.name

        def _on_progress(done, total):
            self.status_msg.emit(f"Publicando {domain}: {done}/{total} URLs…")

        def _on_done(n):
            self.status_msg.emit(f"{domain}: {n} URLs publicadas en Open Profit.")

        def _on_error(msg):
            self.status_msg.emit(f"Aviso: Error publicando {domain}: {msg}")

        upload_pending_urls(
            self.provider_id, domain,
            on_progress=_on_progress,
            on_done=_on_done,
            on_error=_on_error,
        )

    def _export_verified_products(self, provider):
        """Creates a JSON and Excel file with all scraped products after verify finishes."""
        import os
        from utils.excel_export import export_provider_to_excel
        urls = db.get_urls(self.provider_id)

        all_products = []
        for u in urls:
            if u.is_valid and u.samples:
                all_products.extend(u.samples)

        if not all_products:
            return

        export_dir = os.path.join(os.getcwd(), "exports")
        os.makedirs(export_dir, exist_ok=True)
        domain_safe = provider.domain.replace('.', '_')
        json_path = os.path.join(export_dir, f"{domain_safe}_productos_verificados.json")
        xlsx_path = os.path.join(export_dir, f"{domain_safe}_productos_verificados.xlsx")

        try:
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(all_products, f, ensure_ascii=False, indent=2)
            export_provider_to_excel(provider, xlsx_path)
            self.status_msg.emit(f"Guardados {len(all_products)} productos en exports/")
        except Exception as e:
            self.status_msg.emit(f"Aviso: Error exportando productos: {e}")

    @staticmethod
    async def _check_selector(page, selector: str) -> bool:
        if not selector:
            return False
        try:
            els = await page.query_selector_all(selector)
            return len(els) >= 1
        except Exception:
            return False

    @staticmethod
    async def _extract_sample(page, sel_container, sel_nombre, sel_precio) -> dict:
        """Extract nombre, precio, imagen_url from the first product on the page (legacy single)."""
        samples = await VerifyWorker._extract_samples(page, sel_container, sel_nombre, sel_precio, max_products=1)
        return samples[0] if samples else {}

    @staticmethod
    async def _extract_samples(page, sel_container, sel_nombre, sel_precio, max_products: int = 8) -> list:
        """Extract nombre, precio, imagen_url from the first N products on the page."""
        samples: list = []
        try:
            samples = await page.evaluate("""
                ([sel_container, sel_nombre, sel_precio, max_products]) => {
                    var results = [];

                    var scopes = sel_container
                        ? Array.from(document.querySelectorAll(sel_container)).slice(0, max_products)
                        : [document];

                    for (var i = 0; i < scopes.length; i++) {
                        var scope = scopes[i];
                        var item = {};

                        // Nombre
                        if (sel_nombre) {
                            var n = scope.querySelector(sel_nombre)
                                || document.querySelector(sel_nombre);
                            if (n) item.nombre = (n.textContent || '').trim().substring(0, 120);
                        }

                        // Precio
                        if (sel_precio) {
                            var p = scope.querySelector(sel_precio)
                                || document.querySelector(sel_precio);
                            if (p) item.precio = (p.textContent || '').trim().substring(0, 40);
                        }

                        // Imagen
                        var img = scope.querySelector('img[src]');
                        if (img) item.imagen_url = img.src || img.dataset.src || '';

                        // Link del producto
                        var a = scope.closest ? scope.closest('a[href]') : null;
                        if (!a) a = scope.querySelector('a[href]');
                        if (a) item.producto_url = a.href;

                        if (item.nombre || item.precio || item.imagen_url) {
                            results.push(item);
                        }
                    }
                    return results;
                }
            """, [sel_container, sel_nombre, sel_precio, max_products])
        except Exception:
            pass
        return samples or []
