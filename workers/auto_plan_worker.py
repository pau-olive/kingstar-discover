"""Auto-plan worker — Playwright detection only.

Per provider:
  1. Navigate with Playwright, detect CSS selectors + category URLs
  2. Crawl each category (pagination) to collect product listing page URLs
  3. Save everything to the DB

The actual script creation, Docker testing, Open Profit registration and
visibility check are done afterwards by pasting the generated .md prompt
into Claude Code.
"""
from __future__ import annotations

import asyncio
import json
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

from PyQt6.QtCore import QThread, pyqtSignal

from models import database as db
from models.provider import Phase, Status
from ui.add_provider_dialog import detect_region_from_url


# ── HTML heuristics ────────────────────────────────────────────────────────────

_PRICE_RE = re.compile(r"\d[\d.,]+\s*[€$£]|[€$£]\s*\d[\d.,]+")
_SKIP_TAGS = {"script", "style", "noscript", "head", "meta", "link", "svg"}
_PRODUCT_KEYWORDS = {"product", "item", "card", "article", "tile", "result", "prod", "listing"}
_NEXT_KEYWORDS = {"next", "siguiente", "weiter", "suivant", "successivo", "volgende"}


class _CountParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self._depth = 0
        self._skip_depth: int | None = None
        self.tag_class_count: dict[str, int] = {}

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip_depth = self._depth
        self._depth += 1
        attrs_dict = dict(attrs)
        classes = attrs_dict.get("class", "").strip().split()
        first_cls = classes[0] if classes else ""
        key = f"{tag}.{first_cls}" if first_cls else tag
        self.tag_class_count[key] = self.tag_class_count.get(key, 0) + 1

    def handle_endtag(self, tag):
        self._depth -= 1
        if self._skip_depth is not None and self._depth <= self._skip_depth:
            self._skip_depth = None


def _detect_selectors(html: str) -> dict:
    parser = _CountParser()
    try:
        parser.feed(html[:500_000])
    except Exception:
        pass
    counts = parser.tag_class_count

    candidates = sorted(
        ((k, v) for k, v in counts.items() if v >= 3),
        key=lambda kv: (any(kw in kv[0].lower() for kw in _PRODUCT_KEYWORDS) * 1000 + kv[1]),
        reverse=True,
    )
    sel_container = ""
    if candidates:
        top = candidates[0][0]
        sel_container = ("." + top.split(".", 1)[1]) if "." in top else top

    sel_nombre = _find_sel(counts, {"title", "name", "nombre", "heading", "product-name", "product-title", "item-name"})
    sel_precio = _find_sel(counts, {"price", "precio", "cost", "amount", "preis", "prix"})
    sel_imagen = "img"
    sel_next = _find_sel(counts, {"next", "siguiente", "pagination-next", "pager-next", "arrow-right", "btn-next"})

    return {
        "sel_container": sel_container,
        "sel_nombre": sel_nombre,
        "sel_precio": sel_precio,
        "sel_imagen": sel_imagen,
        "sel_precio_ficha": sel_precio,
        "next_page_selector": sel_next,
    }


def _find_sel(counts: dict, keywords: set) -> str:
    for key, _ in sorted(counts.items(), key=lambda kv: -kv[1]):
        if any(kw in key.lower() for kw in keywords):
            cls_part = key.split(".", 1)[1] if "." in key else ""
            return f".{cls_part}" if cls_part else ""
    return ""


def _extract_category_links(html: str, base_url: str) -> list[str]:
    """Extract nav/category anchor hrefs from the page."""
    parsed_base = urlparse(base_url)
    base_domain = parsed_base.netloc

    urls: list[str] = []
    seen: set[str] = set()

    for m in re.finditer(r'<a[^>]+href=["\']([^"\'#\s][^"\']*)["\']', html, re.IGNORECASE):
        href = m.group(1).strip()
        if not href or href.startswith("javascript") or href.startswith("mailto"):
            continue
        if href.startswith("/"):
            full = f"{parsed_base.scheme}://{base_domain}{href}"
        elif href.startswith("http"):
            full = href
        else:
            full = urljoin(base_url, href)

        parsed = urlparse(full)
        if parsed.netloc != base_domain:
            continue
        if re.search(r'\.(jpg|jpeg|png|gif|svg|css|js|ico|webp)(\?|$)', parsed.path, re.I):
            continue
        if len(parsed.path.strip("/")) < 3:
            continue
        norm = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        if norm not in seen:
            seen.add(norm)
            urls.append(full)

    cat_kw = {"categor", "categ", "catalog", "shop", "products", "collections",
              "tienda", "productos", "produkte", "produit", "categoria",
              "department", "section", "genre", "famille"}
    scored = []
    for u in urls:
        path = urlparse(u).path.lower()
        score = sum(1 for kw in cat_kw if kw in path)
        scored.append((score, u))
    scored.sort(key=lambda x: -x[0])
    return [u for _, u in scored[:50]]


# ── Pagination ─────────────────────────────────────────────────────────────────

async def _collect_product_urls_from_category(
    page, cat_url: str, sel_container: str, next_sel: str,
    max_pages: int = 20, status_cb=None
) -> list[str]:
    """Navigate a category, paginate, collect all product listing page URLs."""
    found: list[str] = []
    visited: set[str] = set()
    current_url = cat_url

    for page_num in range(max_pages):
        if current_url in visited:
            break
        visited.add(current_url)

        try:
            if page_num == 0:
                await page.goto(current_url, wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(1800)
        except Exception as exc:
            if status_cb:
                status_cb(f"    Aviso: Error pág {page_num + 1}: {exc}")
            break

        has_products = False
        if sel_container:
            try:
                count = await page.locator(sel_container).count()
                has_products = count > 0
            except Exception:
                pass
        if not has_products:
            html_snippet = await page.content()
            has_products = bool(_PRICE_RE.search(html_snippet[:100_000]))

        if has_products:
            found.append(page.url)

        if status_cb and (page_num % 5 == 0 or not has_products):
            status_cb(f"    Pág {page_num + 1}: {'✓' if has_products else '✗'} · {len(found)} URLs")

        next_url = None

        if next_sel:
            try:
                el = page.locator(next_sel).first
                if await el.count() > 0:
                    href = await el.get_attribute("href")
                    if href:
                        next_url = urljoin(page.url, href)
                    else:
                        await el.click(timeout=5000)
                        await page.wait_for_timeout(2000)
                        if page.url not in visited:
                            next_url = page.url
            except Exception:
                pass

        if not next_url:
            try:
                fallback_sels = [
                    "a[rel='next']",
                    "[aria-label*='next' i]", "[aria-label*='siguiente' i]",
                    "[aria-label*='weiter' i]", "[aria-label*='suivant' i]",
                    "a.pagination__next", "a.next-page", "a.pager-next",
                    "li.next a", ".pagination .next a",
                ]
                for fs in fallback_sels:
                    try:
                        el = page.locator(fs).first
                        if await el.count() > 0:
                            href = await el.get_attribute("href")
                            if href:
                                next_url = urljoin(page.url, href)
                                break
                    except Exception:
                        continue
            except Exception:
                pass

        if not next_url or next_url in visited:
            break
        current_url = next_url

    return found


# ── Worker ────────────────────────────────────────────────────────────────────

class AutoPlanWorker(QThread):
    """
    Detection-only pipeline per provider:
      1. Playwright: detect CSS selectors + category links
      2. Crawl categories with pagination → collect product listing URLs
      3. Save everything to the DB

    Signals:
        progress(done, total, name)
        provider_done(provider_id, result_dict)
        all_done(results_list)
        ask_region(provider_id, domain)
        status_msg(str)
        error(str)
    """

    progress = pyqtSignal(int, int, str)
    provider_done = pyqtSignal(int, dict)
    all_done = pyqtSignal(list)
    ask_region = pyqtSignal(int, str)
    status_msg = pyqtSignal(str)
    error = pyqtSignal(str)

    def __init__(self, entries: list[tuple[str, str, str]], parent=None):
        """entries: list of (name, url, region) — region may be empty"""
        super().__init__(parent)
        self._entries = entries
        self._stop = False

    def request_stop(self):
        self._stop = True

    def run(self):
        try:
            asyncio.run(self._run_async())
        except Exception as exc:
            self.error.emit(f"Error en AutoPlanWorker: {exc}")

    async def _run_async(self):
        from playwright.async_api import async_playwright

        results: list[dict] = []
        total = len(self._entries)

        self.status_msg.emit(
            f"Detectando selectores y descubriendo URLs para {total} proveedor(es)..."
        )

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage",
                      "--disable-blink-features=AutomationControlled"],
            )
            context = await browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1280, "height": 900},
            )

            for i, entry in enumerate(self._entries):
                if self._stop:
                    break

                name = entry[0]
                url = entry[1]
                region_hint = entry[2] if len(entry) > 2 else ""

                self.status_msg.emit(f"\n{'─'*55}")
                self.status_msg.emit(f"[{i+1}/{total}] ▶ {name}  ({url})")

                # Create provider in DB
                provider = db.create_provider(name, url)
                db.update_provider(provider.id, status=Status.RUNNING)
                region = region_hint.strip() or detect_region_from_url(url)

                parsed = urlparse(url)
                domain = parsed.netloc.replace("www.", "")

                selectors: dict = {}
                category_urls: list[str] = []
                product_urls: list[str] = []

                page = await context.new_page()
                try:
                    # FASE 1: Detectar selectores y categorías
                    self.status_msg.emit("  [1/2] Detectando selectores y categorías...")
                    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    await page.wait_for_timeout(2500)
                    html = await page.content()

                    selectors = _detect_selectors(html)
                    category_urls = _extract_category_links(html, url)

                    self.status_msg.emit(
                        f"       sel_container: {selectors.get('sel_container') or '(no detectado)'}\n"
                        f"       next_page: {selectors.get('next_page_selector') or '(no detectado)'}\n"
                        f"       {len(category_urls)} URLs de categoría encontradas"
                    )

                    # FASE 2: Crawl categorías y descubrir URLs de listado
                    cats_to_crawl = category_urls[:10]
                    if not cats_to_crawl:
                        cats_to_crawl = [url]

                    self.status_msg.emit(
                        f"  [2/2] Crawling {len(cats_to_crawl)} categorías con paginación..."
                    )

                    for cat_url in cats_to_crawl:
                        if self._stop:
                            break
                        self.status_msg.emit(f"    → {cat_url}")
                        urls_from_cat = await _collect_product_urls_from_category(
                            page, cat_url,
                            selectors.get("sel_container", ""),
                            selectors.get("next_page_selector", ""),
                            max_pages=20,
                            status_cb=self.status_msg.emit,
                        )
                        for u in urls_from_cat:
                            if u not in product_urls:
                                product_urls.append(u)

                    self.status_msg.emit(f"       ✓ {len(product_urls)} URLs de listado descubiertas")

                    if product_urls:
                        pairs = [(u, f"KD auto — {domain}") for u in product_urls]
                        db.add_urls_batch(provider.id, pairs)

                except Exception as exc:
                    self.status_msg.emit(f"  ✗ Error procesando {name}: {exc}")
                    db.update_provider(provider.id, status=Status.ERROR, error_msg=str(exc))
                finally:
                    try:
                        await page.close()
                    except Exception:
                        pass

                # Persist final state
                db.update_provider(
                    provider.id,
                    selectors_json=json.dumps(selectors, ensure_ascii=False),
                    region=region,
                    phase=Phase.VERIFY,
                    status=Status.IDLE,
                    error_msg="",
                )

                if category_urls:
                    seed_cats = [{"url": u, "title": ""} for u in category_urls[:30]]
                    db.replace_seed_urls(provider.id, seed_cats)

                if not region:
                    self.ask_region.emit(provider.id, domain)

                result = {
                    "provider_id": provider.id,
                    "name": name,
                    "url": url,
                    "region": region,
                    "domain": domain,
                    "selectors_json": json.dumps(selectors, ensure_ascii=False),
                    "category_urls": category_urls,
                    "product_urls_count": len(product_urls),
                }
                results.append(result)
                self.provider_done.emit(provider.id, result)
                self.progress.emit(i + 1, total, name)

                self.status_msg.emit(
                    f"  ✓ {name}: {len(category_urls)} categorías · "
                    f"{len(product_urls)} URLs descubiertas"
                )

            await browser.close()

        self.all_done.emit(results)
        self.status_msg.emit(
            f"\n{'═'*55}\n"
            f"✓ Detección completada: {len(results)}/{total} proveedores.\n"
            f"Pulsa «Generar prompt IA» para obtener el archivo .md con el protocolo completo."
        )
