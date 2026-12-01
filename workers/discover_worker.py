"""Discover worker — iterates marked category URLs with pagination.

For each seed category (marked by user with Alt+1 in Plan phase):
  1. Navigate to the category URL.
  2. Check if the page has products (using sel_container).
  3. If products found → save the URL.
  4. Try to click the "next page" button / link (using next_page_selector).
  5. Repeat until no more pages or no products found.
  6. Move to the next category.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
import json
import os
from urllib.parse import urljoin, urlparse

from PyQt6.QtCore import QThread, pyqtSignal

from browser.anti_detect import (
    accept_cookies,
    clear_browser_cache,
    detect_antibot_challenge,
    get_or_create_page,
    launch_browser_session,
)
from models import database as db
from models.provider import Phase, Status
from utils.deps_installer import ensure_dependencies
from utils.domain_config import sync_provider_domain_config
from utils.scrape_runner import has_declared_function, run_script_function

# Auto-Excel snapshot every N new URLs found during discover
_EXCEL_SNAPSHOT_EVERY = 25
from .pagination_pattern import generate_category_page_urls, describe_pattern


MAX_PAGES_PER_CATEGORY = 200
PAGE_CHANGE_CONFIRM_DELAY_MS = 3000
# Max products to inline-scrape per listing page during discover (0 = disabled)
_INLINE_SCRAPE_MAX = 50
# Restart the browser every N categories to free accumulated renderer memory
_BROWSER_RESTART_EVERY = 30

BLOCK_KEYWORDS = [
    "access denied", "captcha", "recaptcha", "cloudflare",
    "blocked", "are you a robot", "incapsula",
]


class DiscoverWorker(QThread):
    """Iterates seed categories with pagination, saving product-listing URLs."""

    url_found = pyqtSignal(str, str)           # url, description
    progress = pyqtSignal(int, int)             # category_idx, total_categories
    status_msg = pyqtSignal(str)
    captcha_detected = pyqtSignal()
    error = pyqtSignal(str)
    finished_ok = pyqtSignal()
    excel_snapshot = pyqtSignal(str)           # path to auto-saved Excel
    script_threshold_reached = pyqtSignal()    # emitted once when >=20 URLs found this session

    def __init__(self, provider_id: int, url: str, selectors: dict,
                 crawl_state: dict | None = None, parent=None):
        super().__init__(parent)
        self.provider_id = provider_id
        self.url = url
        self.selectors = selectors
        self.initial_crawl_state = crawl_state or {}
        self._paused = False
        self._stop = False
        self._threshold_fired = False
        self._total_urls_this_session = 0
        self._pw = None
        self._session = None
        self._page = None

    def _is_browser_closed(self, exc: Exception) -> bool:
        msg = str(exc).lower()
        return "has been closed" in msg or "target closed" in msg

    async def _relaunch_browser(self) -> object:
        try:
            if self._session:
                await self._session.close()
        except Exception:
            pass
        self._log("Navegador cerrado. Relanzando...")
        self._session = await launch_browser_session(self._pw, profile_suffix=f"discover_{self.provider_id}")
        self._page = await get_or_create_page(self._session)
        return self._page

    def request_pause(self):
        self._paused = True

    def request_resume(self):
        self._paused = False

    def request_stop(self):
        self._stop = True


    def _log(self, msg: str):
        self.status_msg.emit(msg)
        try:
            log_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")
            os.makedirs(log_dir, exist_ok=True)
            path = os.path.join(log_dir, f"discover_provider_{self.provider_id}.log")
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"[{datetime.now().isoformat()}] {msg}\n")
        except Exception:
            pass

    def run(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._run_async())
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            try:
                # Shut down async generators to avoid "generator didn't stop" warnings
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            try:
                loop.close()
            except Exception:
                pass

    async def _run_async(self):
        from playwright.async_api import async_playwright

        provider = db.get_provider(self.provider_id)
        if not provider:
            self.error.emit("Proveedor no encontrado.")
            return
        # If the provider already has a script, skip the threshold dialog
        if provider.has_scrape_script:
            self._threshold_fired = True

        try:
            sync_result = await sync_provider_domain_config(provider)
            if sync_result.get("updated"):
                provider = db.get_provider(self.provider_id) or provider
                self._log(
                    f"Configuración de {provider.domain} sincronizada (v{sync_result.get('version', 0)})."
                )
        except Exception as exc:
            self._log(f"Aviso: Sync de dominio omitida: {exc}")

        # ── Format validation (non-blocking) ─────────────────────────────
        try:
            from utils.format_guide import validate_scrape_script, validate_normalize_rules
            if provider.has_scrape_script:
                for err in validate_scrape_script(provider.scrape_script):
                    self._log(f"Aviso: [Script] {err}")
            for err in validate_normalize_rules(provider.normalize_json):
                self._log(f"Aviso: [Normalización] {err}")
        except Exception:
            pass

        if provider.has_scrape_script:
            try:
                await asyncio.to_thread(ensure_dependencies, provider.scrape_script, self.status_msg.emit)
            except Exception as exc:
                self.error.emit(f"No se pudieron instalar dependencias del script: {exc}")
                return

        use_script_discover = provider.has_scrape_script and has_declared_function(
            provider.scrape_script, "discover_listing_urls"
        )

        # ── Load pagination pattern ────────────────────────────────
        try:
            pagination_pattern: dict = json.loads(provider.pagination_json or "{}")
        except Exception:
            pagination_pattern = {}

        if pagination_pattern:
            self._log(
                f"Patrón paginación: {describe_pattern(pagination_pattern)}"
            )

        # ── Load seed categories from crawl_state ─────────────────
        state = self.initial_crawl_state
        seed_categories: list[dict] = state.get("seed_categories", [])
        if not seed_categories:
            seed_categories = db.list_seed_urls(self.provider_id)
            if seed_categories:
                state = {
                    "seed_categories": seed_categories,
                    "completed_cat_idx": -1,
                    "listing_pages": [],
                }
                db.update_provider(
                    self.provider_id,
                    crawl_state_json=json.dumps(state, ensure_ascii=False),
                )
        if not seed_categories:
            self.error.emit(
                "No hay categorías marcadas. Vuelve a la fase Plan y marca "
                "categorías con Alt+1."
            )
            return

        container_selector = self.selectors.get("sel_container", "")
        next_page_selector = self.selectors.get("next_page_selector", "")

        if not use_script_discover and not container_selector:
            self.error.emit(
                "Falta el selector de contenedor de producto. Vuelve a Plan."
            )
            return

        # Restore progress
        completed_cat_idx = state.get("completed_cat_idx", -1)
        listing_pages: set[str] = set(state.get("listing_pages", []))
        self._urls_since_snapshot: int = 0  # auto-Excel counter

        total_cats = len(seed_categories)
        db.update_provider(self.provider_id, status=Status.RUNNING, phase=Phase.DISCOVER)
        self._log(
            f"Descubriendo productos en {total_cats} categoría(s)..."
        )

        async with async_playwright() as pw:
            self._pw = pw
            self._session = await launch_browser_session(pw, profile_suffix=f"discover_{self.provider_id}")
            self._page = await get_or_create_page(self._session)
            page = self._page
            # Bring the Chrome window to the foreground on Windows (focus-stealing
            # prevention means it would otherwise open behind the app window).
            try:
                await page.bring_to_front()
            except Exception:
                pass

            # Log which browser was actually launched so the user can see it.
            if self._session.process is not None:
                self._log("Usando Chrome real (CDP). La ventana de Chrome debe estar visible.")
            else:
                self._log("Usando Chromium de respaldo (Chrome no encontrado o no disponible).")

            # ── Warmup rápido (no bloqueante) ─────────────────────
            first_url = seed_categories[completed_cat_idx + 1]["url"] if completed_cat_idx + 1 < len(seed_categories) else seed_categories[0]["url"]
            try:
                await page.goto(first_url, wait_until="domcontentloaded", timeout=15_000)
            except Exception:
                pass  # el warmup es no crítico; cada categoría tiene su propio manejo

            # ── Main loop: iterate categories ─────────────────────
            for cat_idx, cat_info in enumerate(seed_categories):
                if self._stop:
                    break

                # Skip already-completed categories (resume support)
                if cat_idx <= completed_cat_idx:
                    continue

                cat_url = cat_info["url"]
                cat_title = cat_info.get("title", "")
                short_title = cat_title[:50] if cat_title else cat_url[-50:]
                cat_label = f"[{cat_idx + 1}/{total_cats}] {short_title}"
                self.progress.emit(cat_idx + 1, total_cats)
                self._log(
                    f"Categoría {cat_idx + 1}/{total_cats}: {short_title}"
                )
                self._log(
                    f"  i CONTEXTO {cat_label} | URL base: {cat_url}"
                )

                # Handle pause
                while self._paused and not self._stop:
                    self._save_state(seed_categories, cat_idx - 1, listing_pages)
                    db.update_provider(self.provider_id, status=Status.PAUSED)
                    self._log("Pausado.")
                    await asyncio.sleep(1)
                if self._stop:
                    break
                db.update_provider(self.provider_id, status=Status.RUNNING)

                # Periodic browser restart to free accumulated renderer memory.
                # Done at the category boundary so it never interrupts pagination.
                cats_since_start = cat_idx - completed_cat_idx  # categories processed this session
                if cats_since_start > 0 and cats_since_start % _BROWSER_RESTART_EVERY == 0:
                    self._log(f"Reiniciando navegador para liberar memoria ({cats_since_start} categorías procesadas)...")
                    try:
                        await self._session.close()
                    except Exception:
                        pass
                    self._session = await launch_browser_session(self._pw, profile_suffix=f"discover_{self.provider_id}")
                    self._page = await get_or_create_page(self._session)
                    page = self._page
                    self._log("Navegador reiniciado.")
                else:
                    # Light cache clear between categories — frees memory without restart
                    await clear_browser_cache(page)

                # Navigate to category
                try:
                    await page.goto(cat_url, wait_until="domcontentloaded", timeout=25_000)
                except Exception as e:
                    if self._is_browser_closed(e):
                        try:
                            page = await self._relaunch_browser()
                            await page.goto(cat_url, wait_until="domcontentloaded", timeout=25_000)
                        except Exception as e2:
                            self._log(f"  » CAMBIO CATEGORÍA | MOTIVO=NAV_ERROR | CAT={cat_label} | ERROR={e2}")
                            await asyncio.sleep(3)
                            continue
                    else:
                        self._log(f"  » CAMBIO CATEGORÍA | MOTIVO=NAV_ERROR | CAT={cat_label} | ERROR={e}")
                        await asyncio.sleep(3)
                        continue

                await page.wait_for_timeout(1500)

                # Handle Cloudflare mid-crawl
                blocked, reason = await detect_antibot_challenge(page)
                if blocked:
                    self._log(f"Aviso: Anti-bot ({reason}) en {short_title} — esperando...")
                    for _ in range(45):
                        await asyncio.sleep(1)
                        blocked, _reason = await detect_antibot_challenge(page)
                        if not blocked:
                            break

                await accept_cookies(page)

                # ── Paginate through this category ────────────────
                if use_script_discover:
                    try:
                        discovered_urls = await run_script_function(
                            provider.scrape_script,
                            "discover_listing_urls",
                            page,
                            cat_url,
                        )
                        if discovered_urls is None:
                            discovered_urls = []
                        if not isinstance(discovered_urls, list):
                            raise RuntimeError("discover_listing_urls debe devolver list[str]")

                        added_for_category = 0
                        for raw_url in discovered_urls:
                            if not isinstance(raw_url, str):
                                continue
                            normalized_url = raw_url.strip()
                            if not normalized_url:
                                continue
                            if not normalized_url.startswith("http"):
                                normalized_url = urljoin(cat_url, normalized_url)
                            if normalized_url in listing_pages:
                                continue
                            listing_pages.add(normalized_url)
                            if db.add_url(self.provider_id, normalized_url, cat_title or normalized_url):
                                self.url_found.emit(normalized_url, cat_title or normalized_url)
                                added_for_category += 1
                                self._urls_since_snapshot += 1
                                self._total_urls_this_session += 1
                                self._maybe_snapshot_excel(provider)
                                self._maybe_fire_threshold()

                        self._log(
                            f"  ✓ Script: {added_for_category} URL(s) en {short_title}"
                        )
                        self._log(
                            f"  » CAMBIO CATEGORÍA | MOTIVO=SCRIPT_DONE | CAT={cat_label} | URLS_AÑADIDAS={added_for_category}"
                        )
                        completed_cat_idx = cat_idx
                        self._save_state(seed_categories, completed_cat_idx, listing_pages)
                        await asyncio.sleep(3)
                        continue
                    except Exception as exc:
                        self._log(f"  ✗ Script discover: {exc}")
                        self._log(
                            f"  » CAMBIO CATEGORÍA | MOTIVO=SCRIPT_ERROR | CAT={cat_label}"
                        )
                        completed_cat_idx = cat_idx
                        self._save_state(seed_categories, completed_cat_idx, listing_pages)
                        await asyncio.sleep(3)
                        continue

                if pagination_pattern:
                    await self._paginate_by_pattern(
                        page, cat_url, cat_title,
                        pagination_pattern, container_selector,
                        seed_categories, listing_pages, completed_cat_idx,
                        provider,
                        cat_label,
                    )
                    page = self._page  # resync si el browser se relanzó dentro
                    completed_cat_idx = cat_idx
                else:
                    # ── Button-based fallback ─────────────────────
                    page_num = 1
                    visited_urls: set[str] = set()

                    while page_num <= MAX_PAGES_PER_CATEGORY and not self._stop:
                        while self._paused and not self._stop:
                            self._save_state(seed_categories, cat_idx - 1, listing_pages)
                            db.update_provider(self.provider_id, status=Status.PAUSED)
                            await asyncio.sleep(1)
                        if self._stop:
                            break

                        product_count = 0
                        try:
                            product_count = len(await page.query_selector_all(container_selector))
                        except Exception:
                            pass

                        if product_count < 1:
                            self._log(
                                f"  » CAMBIO CATEGORÍA | MOTIVO=NO_PRODUCTS | CAT={cat_label} | PÁG={page_num}"
                            )
                            break

                        current_url = page.url
                        if current_url in visited_urls:
                            self._log(
                                f"  » CAMBIO CATEGORÍA | MOTIVO=URL_REPEAT | CAT={cat_label} | PÁG={page_num} | URL={current_url}"
                            )
                            break
                        visited_urls.add(current_url)

                        if current_url not in listing_pages:
                            listing_pages.add(current_url)
                            try:
                                desc = (await page.title()).strip()[:120]
                            except Exception:
                                desc = cat_title
                            new_url_obj = db.add_url(self.provider_id, current_url, desc)
                            if new_url_obj:
                                self.url_found.emit(current_url, desc)
                                self._urls_since_snapshot += 1
                                self._total_urls_this_session += 1
                                self._maybe_snapshot_excel(provider)
                                self._maybe_fire_threshold()
                                scraped = await self._inline_scrape_page(page, new_url_obj.id, self.selectors)
                                if scraped:
                                    self._log(f"  {scraped} producto(s) extraídos de pág {page_num}")
                            self._log(
                                f"  ✓ Pág {page_num} ({product_count} prod): {current_url[-70:]}"
                            )
                            self._save_state(seed_categories, completed_cat_idx, listing_pages)

                        if not next_page_selector:
                            self._log(
                                f"  » CAMBIO CATEGORÍA | MOTIVO=NO_NEXT_SELECTOR | CAT={cat_label} | PÁG={page_num}"
                            )
                            break

                        next_btn = None
                        try:
                            next_btn = await page.query_selector(next_page_selector)
                            if next_btn:
                                is_visible = await next_btn.is_visible()
                                is_disabled = await next_btn.get_attribute("disabled")
                                aria_disabled = await next_btn.get_attribute("aria-disabled")
                                if not is_visible or is_disabled is not None or aria_disabled == "true":
                                    next_btn = None
                        except Exception:
                            next_btn = None

                        if not next_btn:
                            self._log(
                                f"  » CAMBIO CATEGORÍA | MOTIVO=NEXT_NOT_FOUND_OR_DISABLED | CAT={cat_label} | PÁG={page_num}"
                            )
                            break

                        url_before = page.url
                        try:
                            next_href = await page.evaluate("""(el) => {
                                let node = el;
                                while (node && node.tagName !== 'A' && node.tagName !== 'BUTTON')
                                    node = node.parentElement;
                                return (node && node.tagName === 'A' && node.href) ? node.href : null;
                            }""", next_btn)

                            if next_href and next_href in visited_urls:
                                self._log(
                                    f"  » CAMBIO CATEGORÍA | MOTIVO=NEXT_HREF_ALREADY_VISITED | CAT={cat_label} | PÁG={page_num + 1} | NEXT={next_href}"
                                )
                                break
                            if next_href and next_href != url_before:
                                await page.goto(next_href, wait_until="domcontentloaded", timeout=20_000)
                            else:
                                await page.evaluate("""(el) => {
                                    let node = el;
                                    while (node && node.tagName !== 'A' && node.tagName !== 'BUTTON')
                                        node = node.parentElement;
                                    if (node) node.click();
                                }""", next_btn)
                        except Exception as e:
                            self._log(f"  ✗ Error navegando: {e}")
                            self._log(
                                f"  » CAMBIO CATEGORÍA | MOTIVO=NEXT_NAV_ERROR | CAT={cat_label} | PÁG={page_num}"
                            )
                            break

                        for _ in range(50):
                            await page.wait_for_timeout(200)
                            if page.url != url_before:
                                break
                            try:
                                if len(await page.query_selector_all(container_selector)) != product_count:
                                    break
                            except Exception:
                                pass
                        await page.wait_for_timeout(500)
                        # Espera de 3 s para que la nueva página cargue bien antes de seguir
                        await page.wait_for_timeout(3000)

                        blocked, reason = await detect_antibot_challenge(page)
                        if blocked:
                            self._log(f"  Aviso: Anti-bot ({reason}) — esperando...")
                            for _ in range(30):
                                await asyncio.sleep(1)
                                blocked, _reason = await detect_antibot_challenge(page)
                                if not blocked:
                                    break

                        await accept_cookies(page)
                        page_num += 1

                # Mark this category as completed and save
                completed_cat_idx = cat_idx
                self._save_state(seed_categories, completed_cat_idx, listing_pages)
                self._log(
                    f"  ✓ CATEGORÍA COMPLETADA | CAT={cat_label} | TOTAL_LISTADOS_ACUM={len(listing_pages)}"
                )
                await asyncio.sleep(3)

            # ── Finished ──────────────────────────────────────────
            self._save_state(seed_categories, completed_cat_idx, listing_pages)

            if self._stop:
                db.update_provider(self.provider_id, status=Status.PAUSED)
                self._log(
                    f"Detenido. {len(listing_pages)} listados encontrados."
                )
            else:
                db.update_provider(
                    self.provider_id,
                    phase=Phase.SCRIPT,
                    status=Status.IDLE,
                )
                self._log(
                    f"Descubrimiento completado. {len(listing_pages)} listados "
                    f"encontrados en {total_cats} categoría(s)."
                )
                self.finished_ok.emit()

            try:
                await self._session.close()
            except Exception:
                pass

    async def _paginate_by_pattern(
        self, page, cat_url, cat_title,
        pattern, container_selector,
        seed_categories, listing_pages, completed_cat_idx,
        provider=None,
        cat_label: str = "",
    ):
        """Navigate category pages using a pre-detected URL pattern.

        Stops when a page has significantly fewer products than the normal
        full page (last partial page) or zero products (past last page).
        listing_pages is modified in-place.
        """
        page_urls = generate_category_page_urls(cat_url, pattern, MAX_PAGES_PER_CATEGORY)
        max_prod_count = 0
        seen_hrefs: set[str] = set()
        visited_page_urls: set[str] = set()
        self._log(f"  Navegando por patrón URL ({len(page_urls)} páginas máx.)")

        for page_num_0, page_url in enumerate(page_urls):
            page_num = page_num_0 + 1

            while self._paused and not self._stop:
                self._save_state(seed_categories, completed_cat_idx, listing_pages)
                db.update_provider(self.provider_id, status=Status.PAUSED)
                await asyncio.sleep(1)
            if self._stop:
                break

            # Page 1 is already loaded — only navigate for subsequent pages
            if page_num > 1:
                try:
                    await page.goto(page_url, wait_until="domcontentloaded", timeout=20_000)
                except Exception as e:
                    if self._is_browser_closed(e):
                        try:
                            page = await self._relaunch_browser()
                            await page.goto(page_url, wait_until="domcontentloaded", timeout=20_000)
                        except Exception as e2:
                            self._log(f"  ✗ Error en pág {page_num}: {e2}")
                            self._log(f"  » CAMBIO CATEGORÍA | MOTIVO=PATTERN_PAGE_GOTO_ERROR | CAT={cat_label or cat_title} | PÁG={page_num}")
                            break
                    else:
                        self._log(f"  ✗ Error en pág {page_num}: {e}")
                        self._log(f"  » CAMBIO CATEGORÍA | MOTIVO=PATTERN_PAGE_GOTO_ERROR | CAT={cat_label or cat_title} | PÁG={page_num}")
                        break

                # Small visual pause so the operator can confirm that the URL/page
                # actually changed before dedup/end-of-category logic is applied.
                self._log(
                    f"  Confirmando cambio a pág {page_num} ({PAGE_CHANGE_CONFIRM_DELAY_MS} ms)..."
                )
                await page.wait_for_timeout(PAGE_CHANGE_CONFIRM_DELAY_MS)

                # Redirect detection: site sent us to a page we already visited
                actual_url = page.url
                if actual_url in visited_page_urls:
                    self._log(
                        f"  Pág {page_num}: redirigido a pág ya visitada ({actual_url[-50:]})"
                    )
                    self._log(
                        f"  » CAMBIO CATEGORÍA | MOTIVO=PATTERN_REDIRECT_TO_VISITED | CAT={cat_label or cat_title} | PÁG={page_num} | URL_REAL={actual_url}"
                    )
                    break

                # Wait for SPA products to stabilize
                prev_cnt, stable = -1, 0
                for _ in range(40):
                    await page.wait_for_timeout(200)
                    try:
                        cnt = len(await page.query_selector_all(container_selector))
                    except Exception:
                        cnt = prev_cnt
                    if cnt == prev_cnt and cnt > 0:
                        stable += 1
                        if stable >= 3:
                            break
                    else:
                        stable = 0
                    prev_cnt = cnt

                blocked, reason = await detect_antibot_challenge(page)
                if blocked:
                    self._log(f"  Aviso: Anti-bot ({reason}) — esperando...")
                    for _ in range(30):
                        await asyncio.sleep(1)
                        blocked, _reason = await detect_antibot_challenge(page)
                        if not blocked:
                            break

                await accept_cookies(page)

            visited_page_urls.add(page.url)

            # Count products and extract their hrefs (for dup detection)
            product_count = 0
            current_hrefs: set[str] = set()
            try:
                els = await page.query_selector_all(container_selector)
                product_count = len(els)
                self._log(f"  [DEBUG] Pág {page_num}: current_url={page.url} | product_count={product_count}")
                for el in els:
                    try:
                        href = await page.evaluate(
                            "(el) => { if (el.tagName === 'A') return el.href; "
                            "var a = el.querySelector('a[href]'); if (a) return a.href; "
                            "var p = el.closest('a[href]'); return p ? p.href : null; }", el
                        )
                        if href:
                            current_hrefs.add(href)
                    except Exception:
                        pass
            except Exception:
                pass

            if product_count == 0:
                self._log(
                    f"  » CAMBIO CATEGORÍA | MOTIVO=PATTERN_NO_PRODUCTS | CAT={cat_label or cat_title} | PÁG={page_num}"
                )
                break

            # Duplicate content detection: >75% of product links already seen
            self._log(f"  [DEBUG] Pág {page_num}: Evaluando repetición. seen_hrefs={len(seen_hrefs)}, current_hrefs={len(current_hrefs)}")
            if seen_hrefs and current_hrefs:
                overlap = len(current_hrefs & seen_hrefs)
                dup_ratio = overlap / len(current_hrefs)
                self._log(f"  [DEBUG] Pág {page_num}: current_hrefs={len(current_hrefs)}, seen_hrefs={len(seen_hrefs)}, overlap={overlap}, dup_ratio={dup_ratio:.2f}")
                if dup_ratio > 0.75:
                    self._log(
                        f"  Pág {page_num}: {int(dup_ratio*100)}% productos repetidos"
                    )
                    self._log(
                        f"  » CAMBIO CATEGORÍA | MOTIVO=PATTERN_DUPLICATE_RATIO_HIGH | CAT={cat_label or cat_title} | PÁG={page_num} | DUP={dup_ratio:.2f}"
                    )
                    break
            seen_hrefs.update(current_hrefs)

            # Last page detection: count drops to < 60% of a full page
            is_last = max_prod_count > 0 and product_count < max_prod_count * 0.6
            self._log(f"  [DEBUG] Pág {page_num}: is_last={is_last}, product_count={product_count}, max_prod_count={max_prod_count}")
            if product_count > max_prod_count:
                max_prod_count = product_count

            # Save URL
            current_url = page.url
            if current_url not in listing_pages:
                listing_pages.add(current_url)
                try:
                    desc = (await page.title()).strip()[:120]
                except Exception:
                    desc = cat_title
                new_url_obj = db.add_url(self.provider_id, current_url, desc)
                if new_url_obj:
                    self.url_found.emit(current_url, desc)
                    self._urls_since_snapshot += 1
                    self._total_urls_this_session += 1
                    if provider is not None:
                        self._maybe_snapshot_excel(provider)
                    self._maybe_fire_threshold()
                    scraped = await self._inline_scrape_page(page, new_url_obj.id, self.selectors)
                    if scraped:
                        self._log(f"  {scraped} producto(s) extraídos de pág {page_num}")
                self._save_state(seed_categories, completed_cat_idx, listing_pages)

            self._log(
                f"  ✓ Pág {page_num} ({product_count} prod): {current_url[-70:]}"
            )

            if is_last:
                self._log(
                    f"  Última pág ({product_count} < {int(max_prod_count * 0.6)}) — fin."
                )
                self._log(
                    f"  » CAMBIO CATEGORÍA | MOTIVO=PATTERN_LAST_PAGE_DROP | CAT={cat_label or cat_title} | PÁG={page_num}"
                )
                break

    async def _inline_scrape_page(self, page, url_id: int, selectors: dict) -> int:
        """Extract products from the current listing page using CSS selectors.
        Saves results to the discovered URL's sample_json. Returns product count."""
        container_sel = selectors.get("sel_container", "")
        if not container_sel:
            return 0
        nombre_sel  = selectors.get("sel_nombre", "")
        precio_sel  = selectors.get("sel_precio", "")
        imagen_sel  = selectors.get("sel_imagen", "")
        ficha_sel   = selectors.get("sel_precio_ficha", "")
        try:
            containers = await page.query_selector_all(container_sel)
            products = []
            for el in containers[:_INLINE_SCRAPE_MAX]:
                p: dict = {}
                if nombre_sel:
                    try:
                        n = await el.query_selector(nombre_sel)
                        if n:
                            p["nombre"] = (await n.inner_text()).strip()
                    except Exception:
                        pass
                if precio_sel:
                    try:
                        pr = await el.query_selector(precio_sel)
                        if pr:
                            p["precio"] = (await pr.inner_text()).strip()
                    except Exception:
                        pass
                if imagen_sel:
                    try:
                        im = await el.query_selector(imagen_sel)
                        if im:
                            src = await im.get_attribute("src") or await im.get_attribute("data-src") or ""
                            p["imagen"] = src.strip()
                    except Exception:
                        pass
                if ficha_sel:
                    try:
                        fp = await el.query_selector(ficha_sel)
                        if fp:
                            p["precio_ficha"] = (await fp.inner_text()).strip()
                    except Exception:
                        pass
                # Always grab the product URL from an anchor inside the container
                try:
                    a = await el.query_selector("a[href]")
                    if a:
                        href = await a.get_attribute("href") or ""
                        if href:
                            from urllib.parse import urljoin
                            p["url"] = urljoin(page.url, href)
                except Exception:
                    pass
                if any(v for v in p.values()):
                    products.append(p)
            if products:
                db.update_url_sample(url_id, json.dumps(products, ensure_ascii=False))
            return len(products)
        except Exception:
            return 0

    def _save_state(self, seed_categories, completed_cat_idx, listing_pages):
        state = {
            "seed_categories": seed_categories,
            "completed_cat_idx": completed_cat_idx,
            "listing_pages": list(listing_pages),
        }
        db.update_provider(
            self.provider_id,
            crawl_state_json=json.dumps(state, ensure_ascii=False),
        )

    def _maybe_fire_threshold(self) -> None:
        """Emit script_threshold_reached once when >= 20 URLs discovered this session."""
        if not self._threshold_fired and self._total_urls_this_session >= 20:
            self._threshold_fired = True
            self.script_threshold_reached.emit()

    def _maybe_snapshot_excel(self, provider) -> None:
        """Auto-save an Excel snapshot every _EXCEL_SNAPSHOT_EVERY new URLs."""
        if self._urls_since_snapshot < _EXCEL_SNAPSHOT_EVERY:
            return
        self._urls_since_snapshot = 0
        try:
            from utils.excel_export import export_provider_to_excel
            out_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            path = os.path.join(out_dir, f"{provider.domain}_discover_live.xlsx")
            export_provider_to_excel(provider, path)
            self.excel_snapshot.emit(path)
            self._log(f"  Excel actualizado: {os.path.basename(path)}")
        except Exception as exc:
            self._log(f"  Aviso: No se pudo guardar snapshot Excel: {exc}")
