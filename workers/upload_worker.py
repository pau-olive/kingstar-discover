"""Upload worker — authenticates with the Open Profit backend and uploads the discovery JSON."""
from __future__ import annotations

import json
from urllib.parse import urljoin

from PyQt6.QtCore import QThread, pyqtSignal

import aiohttp
import asyncio


class UploadWorker(QThread):
    """Uploads a discovery payload to the Open Profit backend via API."""

    progress = pyqtSignal(str)
    finished_ok = pyqtSignal(dict)   # result dict from backend
    error = pyqtSignal(str)

    def __init__(self, backend_url: str, username: str, password: str,
                 payload: dict, provider_id: int, parent=None):
        super().__init__(parent)
        self.backend_url = backend_url.rstrip("/")
        self.username = username
        self.password = password
        self.payload = payload
        self.provider_id = provider_id

    def run(self):
        try:
            asyncio.run(self._upload())
        except Exception as exc:
            self.error.emit(str(exc))

    async def _upload(self):
        async with aiohttp.ClientSession() as session:
            # Step 1: authenticate
            self.progress.emit("Autenticando...")
            login_url = f"{self.backend_url}/auth/bearer/login"
            form = aiohttp.FormData()
            form.add_field("username", self.username)
            form.add_field("password", self.password)
            async with session.post(login_url, data=form) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    self.error.emit(f"Login fallido ({resp.status}): {body[:200]}")
                    return
                data = await resp.json()
                token = data.get("access_token", "")

            if not token:
                self.error.emit("No se recibió token de autenticación.")
                return

            headers = {"Authorization": f"Bearer {token}"}

            # Step 2: trigger backup
            self.progress.emit("Creando backup automático...")
            backup_url = f"{self.backend_url}/admin/backup/run"
            async with session.post(backup_url, headers=headers) as resp:
                if resp.status not in (200, 201, 202):
                    # Non-critical — warn but continue
                    self.progress.emit("Aviso: No se pudo crear backup (continuando).")
                else:
                    # Wait for backup to finish
                    for _ in range(60):  # max 30 seconds
                        await asyncio.sleep(0.5)
                        status_url = f"{self.backend_url}/admin/backup/status"
                        async with session.get(status_url, headers=headers) as sr:
                            if sr.status == 200:
                                sd = await sr.json()
                                if sd.get("done") or sd.get("operation") == "idle":
                                    break
                    self.progress.emit("Backup completado.")

            # Step 3: upload discovery (strip internal _ fields)
            self.progress.emit("Subiendo proveedor y URLs...")
            import_url = f"{self.backend_url}/links/importar-descubrimiento"
            import_payload = {k: v for k, v in self.payload.items() if not k.startswith("_")}
            async with session.post(
                import_url,
                headers={**headers, "Content-Type": "application/json"},
                json=import_payload,
            ) as resp:
                body = await resp.text()
                if resp.status not in (200, 201):
                    self.error.emit(f"Error de importación ({resp.status}): {body[:300]}")
                    return
                try:
                    result = json.loads(body)
                except Exception:
                    result = {"raw": body}

            # Step 4: publish Python script to domain-configs
            scrape_script = self.payload.get("_scrape_script", "").strip()
            domain = self.payload.get("_domain", "")
            normalize_json = self.payload.get("_normalize_json", "{}")

            if scrape_script and domain:
                self.progress.emit("Subiendo script Python al backend...")
                script_body = {"domain": domain, "scrape_script": scrape_script,
                               "normalize_json": normalize_json, "scrape_script_version": 1}
                configs_url = f"{self.backend_url}/admin/domain-configs"
                async with session.post(configs_url, headers={**headers, "Content-Type": "application/json"},
                                        json=script_body) as resp:
                    if resp.status == 409:
                        put_url = f"{self.backend_url}/admin/domain-configs/{domain}"
                        async with session.put(put_url, headers={**headers, "Content-Type": "application/json"},
                                               json=script_body) as r2:
                            self.progress.emit("Script Python actualizado." if r2.status in (200, 201)
                                               else f"Aviso: Script no actualizado ({r2.status})")
                    else:
                        self.progress.emit("Script Python publicado." if resp.status in (200, 201)
                                           else f"Aviso: Script no subido ({resp.status})")

            # Step 5: insert verified products directly
            productos = self.payload.get("_productos", [])
            if productos:
                self.progress.emit(f"Insertando {len(productos)} productos verificados...")
                bulk_url = f"{self.backend_url}/admin/productos/bulk"
                async with session.post(bulk_url, headers={**headers, "Content-Type": "application/json"},
                                        json={"domain": domain, "productos": productos}) as resp:
                    if resp.status in (200, 201):
                        data = await resp.json()
                        self.progress.emit(f"Productos insertados: {data.get('insertados', 0)} nuevos, "
                                           f"{data.get('actualizados', 0)} actualizados.")
                    else:
                        body_txt = await resp.text()
                        self.progress.emit(f"Aviso: Productos no insertados ({resp.status}): {body_txt[:120]}")

            self.finished_ok.emit(result)
