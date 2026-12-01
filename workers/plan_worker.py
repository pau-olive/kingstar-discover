"""Plan worker — opens browser, user picks selectors + marks category URLs with Alt+1."""
from __future__ import annotations

import asyncio
import json

from PyQt6.QtCore import QThread, pyqtSignal

from browser.anti_detect import (
    accept_cookies,
    get_or_create_page,
    launch_browser_session,
    navigate_with_cf_wait,
)
from browser.overlay import OVERLAY_JS
from models import database as db
from models.provider import Phase, Status
from utils.scrape_runner import has_declared_function


class PlanWorker(QThread):
    """Opens a visible browser. User marks categories with Alt+1 and picks
    CSS selectors. On confirm, saves everything and advances to DISCOVER."""

    status_msg = pyqtSignal(str)
    selectors_saved = pyqtSignal(dict)  # final selectors dict
    error = pyqtSignal(str)
    finished_ok = pyqtSignal()

    def __init__(self, provider_id: int, url: str, parent=None):
        super().__init__(parent)
        self.provider_id = provider_id
        self.url = url
        self._stop = False

    def request_stop(self):
        self._stop = True

    def run(self):
        try:
            asyncio.run(self._run_async())
        except Exception as exc:
            self.error.emit(str(exc))

    async def _run_async(self):
        from playwright.async_api import async_playwright

        self.status_msg.emit("Abriendo navegador...")
        db.update_provider(self.provider_id, status=Status.RUNNING)

        provider = db.get_provider(self.provider_id)
        if not provider:
            self.error.emit("Proveedor no encontrado.")
            return

        optional_fields: list[str] = []
        if provider.has_scrape_script and has_declared_function(provider.scrape_script, "discover_listing_urls"):
            optional_fields.append("sel_container")
            self.status_msg.emit("Script detectado: el selector de contenedor pasa a ser opcional en Plan.")

        # Python-side category list — persists across page navigations
        python_categories: list[dict] = db.list_seed_urls(self.provider_id)

        async with async_playwright() as pw:
            session = await launch_browser_session(pw, profile_suffix="plan")
            page = await get_or_create_page(session)

            # Navigate (with Cloudflare wait)
            self.status_msg.emit(f"Navegando a {self.url}...")
            try:
                await navigate_with_cf_wait(page, self.url, nav_timeout=30_000, cf_timeout=45)
            except Exception as e:
                self.status_msg.emit(f"Página cargada (con avisos): {e}")

            # If navigation silently stayed on about:blank, force one direct retry.
            current_url = str(getattr(page, "url", "") or "").strip().lower()
            if not current_url or current_url == "about:blank":
                try:
                    await page.goto(self.url, wait_until="domcontentloaded", timeout=30_000)
                except Exception as e:
                    self.error.emit(f"No se pudo abrir la URL inicial: {e}")
                    db.update_provider(self.provider_id, status=Status.ERROR)
                    return

            await page.wait_for_timeout(1500)
            await accept_cookies(page)
            await page.wait_for_timeout(500)

            # Inject overlay
            self.status_msg.emit(
                "Overlay inyectado. Alt+1 = marcar categoría. "
                "Marca selectores y confirma."
            )
            await page.evaluate(
                "sessionStorage.setItem('__ks_optional_fields_v1', {});".format(
                    json.dumps(json.dumps(optional_fields, ensure_ascii=False))
                )
            )
            if python_categories:
                cats_js = json.dumps(json.dumps(python_categories, ensure_ascii=False))
                await page.evaluate(
                    f"sessionStorage.setItem('__ks_categories_v1', {cats_js});"
                )
            # Pre-load existing pagination so the overlay knows it's already set
            if provider.pagination_json and provider.pagination_json != "{}":
                try:
                    existing_pagin = json.loads(provider.pagination_json)
                    pagin_desc = existing_pagin.get("description") or existing_pagin.get("type", "")
                    if not pagin_desc:
                        pagin_desc = json.dumps(existing_pagin, ensure_ascii=False)
                    pagin_desc_js = json.dumps(json.dumps(pagin_desc, ensure_ascii=False))
                    await page.evaluate(
                        f"sessionStorage.setItem('__ks_pagination_desc_v1', {pagin_desc_js});"
                    )
                except Exception:
                    pass
            await page.evaluate(OVERLAY_JS)

            # Re-inject overlay on navigation — restoring saved categories first
            async def _on_load(page_ref):
                try:
                    await page_ref.wait_for_timeout(300)
                    if python_categories:
                        cats_js = json.dumps(json.dumps(python_categories, ensure_ascii=False))
                        await page_ref.evaluate(
                            f"sessionStorage.setItem('__ks_categories_v1', {cats_js});"
                        )
                    await page_ref.evaluate(
                        "sessionStorage.setItem('__ks_optional_fields_v1', {});".format(
                            json.dumps(json.dumps(optional_fields, ensure_ascii=False))
                        )
                    )
                    if provider.pagination_json and provider.pagination_json != "{}":
                        try:
                            existing_pagin = json.loads(provider.pagination_json)
                            pagin_desc = existing_pagin.get("description") or existing_pagin.get("type", "")
                            if not pagin_desc:
                                pagin_desc = json.dumps(existing_pagin, ensure_ascii=False)
                            pagin_desc_js = json.dumps(json.dumps(pagin_desc, ensure_ascii=False))
                            await page_ref.evaluate(
                                f"sessionStorage.setItem('__ks_pagination_desc_v1', {pagin_desc_js});"
                            )
                        except Exception:
                            pass
                    await page_ref.evaluate(OVERLAY_JS)
                except Exception:
                    pass

            page.on("load", lambda: asyncio.ensure_future(_on_load(page)))

            # ── Poll sessionStorage for confirmation ──────────────
            # No expose_function / Runtime.addBinding needed — avoids
            # CDP artifacts that Cloudflare detects.
            confirmed_payload: dict | None = None

            while not self._stop:
                if page.is_closed():
                    self.status_msg.emit("Navegador cerrado por el usuario.")
                    break

                # Check for confirmation flag in sessionStorage
                try:
                    raw = await page.evaluate(
                        "sessionStorage.getItem('__ks_confirmed_v1')"
                    )
                    if raw:
                        confirmed_payload = json.loads(raw)
                        # Merge any last-minute categories from the page
                        page_cats = confirmed_payload.get("__categories", [])
                        existing_urls = {c["url"] for c in python_categories}
                        for cat in page_cats:
                            if cat["url"] not in existing_urls:
                                python_categories.append(cat)
                        confirmed_payload["__categories"] = python_categories
                        # Clear flag so it doesn't fire again
                        await page.evaluate(
                            "sessionStorage.removeItem('__ks_confirmed_v1')"
                        )
                        break
                except Exception:
                    pass

                # Check for pagination auto-analysis trigger
                try:
                    pag_trig = await page.evaluate(
                        "sessionStorage.getItem('__ks_pagination_analyze_v1')"
                    )
                    if pag_trig == '1':
                        await page.evaluate(
                            "sessionStorage.removeItem('__ks_pagination_analyze_v1')"
                        )
                        pag_urls_raw = await page.evaluate(
                            "sessionStorage.getItem('__ks_pagination_urls_v1')"
                        )
                        if pag_urls_raw:
                            from .pagination_pattern import (
                                analyze_pagination_urls, explain_pattern
                            )
                            pag_urls = json.loads(pag_urls_raw)
                            pattern = analyze_pagination_urls(pag_urls)
                            if pattern:
                                db.update_provider(
                                    self.provider_id,
                                    pagination_json=json.dumps(pattern, ensure_ascii=False),
                                )
                                explanation = explain_pattern(pattern)
                                for line in explanation.split("\n"):
                                    self.status_msg.emit(line)
                                # Write back to overlay so it shows "Analizado"
                                # Use single json.dumps so the string in sessionStorage has
                                # real newline chars (pre-wrap renders them as line breaks).
                                await page.evaluate(
                                    "sessionStorage.setItem('__ks_pagination_desc_v1', {});".format(
                                        json.dumps(explanation, ensure_ascii=False)
                                    )
                                )
                            else:
                                # Not enough data yet — keep recording silently
                                pass
                except Exception:
                    pass

                # Sync categories from sessionStorage — respects adds AND undos
                try:
                    cat_raw = await page.evaluate(
                        "sessionStorage.getItem('__ks_categories_v1')"
                    )
                    if cat_raw:
                        cats_live = json.loads(cat_raw)
                        prev_count = len(python_categories)
                        # Full sync: JS is source of truth while browser is open
                        python_categories[:] = cats_live
                        db.replace_seed_urls(self.provider_id, python_categories)
                        if len(python_categories) != prev_count:
                            self.status_msg.emit(
                                f"{len(python_categories)} categoría(s) en cola. "
                                "Confirma cuando estés listo."
                            )
                except Exception:
                    pass

                await asyncio.sleep(0.5)

            if confirmed_payload:
                # Extract categories from the payload
                cats = confirmed_payload.pop("__categories", [])
                selectors = confirmed_payload  # remaining keys are CSS selectors

                # Save selectors
                db.update_provider(
                    self.provider_id,
                    selectors_json=json.dumps(selectors, ensure_ascii=False),
                )

                # Save categories as crawl_state
                crawl_state = {
                    "seed_categories": cats,
                    "completed_cat_idx": -1,
                    "listing_pages": [],
                }
                db.replace_seed_urls(self.provider_id, cats)
                db.update_provider(
                    self.provider_id,
                    crawl_state_json=json.dumps(crawl_state, ensure_ascii=False),
                    phase=Phase.DISCOVER,
                    status=Status.IDLE,
                )

                self.status_msg.emit(
                    f"✓ {len(cats)} categorías + selectores confirmados. "
                    "Listo para descubrimiento."
                )
                self.finished_ok.emit()
            elif self._stop:
                db.update_provider(self.provider_id, status=Status.PAUSED)
                self.status_msg.emit("Pausado por el usuario.")
            else:
                db.update_provider(self.provider_id, status=Status.IDLE)
                self.status_msg.emit("Navegador cerrado sin confirmar.")

            try:
                await session.close()
            except Exception:
                pass

    async def _reinject_overlay(self, page):
        """Re-inject overlay after page navigation."""
        try:
            if not page.is_closed():
                await page.wait_for_timeout(800)
                await page.evaluate(OVERLAY_JS)
        except Exception:
            pass
