"""Background URL uploader — pushes discovered URLs to Open Profit automatically.

Called after DiscoverWorker finishes for a provider. Runs in a daemon thread
so it never blocks the UI. Uses the same auth token approach as the batch prompt.
"""
from __future__ import annotations

import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from models import database as db
from utils.domain_config import get_server_url

_CHUNK_SIZE = 200
_TIMEOUT = 30
_EAN_FETCH_TIMEOUT = 8  # segundos por producto al buscar EAN


def _extract_ean_from_html(html: str) -> str | None:
    """Extrae EAN/ISBN del HTML de una ficha de producto.
    Misma lógica que price_checker._extract_ean_from_product_html en Open Profit."""
    import json as _json

    # 1. JSON-LD
    for raw_ld in re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html, re.DOTALL | re.IGNORECASE
    ):
        try:
            ld = _json.loads(raw_ld.strip())
            items = ld if isinstance(ld, list) else [ld]
            for item in items:
                if not isinstance(item, dict):
                    continue
                for field in ("gtin13", "gtin12", "gtin", "gtin14", "isbn", "gtin8", "identifier"):
                    val = str(item.get(field) or "").strip()
                    if re.match(r'^\d{8,14}$', val):
                        return val
                gtins = item.get("gtins") or []
                if isinstance(gtins, list):
                    for g in gtins:
                        g = str(g).strip()
                        if re.match(r'^\d{8,14}$', g) and not g.startswith('2'):
                            return g
        except Exception:
            continue

    # 2. JSON inline: "ean":"...", "barcode":"...", "EAN-nr":"..."
    m = re.search(r'"(?:ean|gtin1[23]?|barcode|EAN-nr)"\s*:\s*"(\d{8,14})"', html, re.IGNORECASE)
    if m:
        return m.group(1)

    # 3. itemprop gtin13 (PrestaShop / kontrolsat)
    m = re.search(r'itemprop=["\']gtin13["\'][^>]*>(\d{8,14})<', html, re.IGNORECASE)
    if m:
        return m.group(1)

    # 4. Span con clase barcode (Shopify)
    m = re.search(r'class=["\'][^"\']*barcode[^"\']*["\'][^>]*>(\d{8,14})<', html, re.IGNORECASE)
    if m:
        return m.group(1)

    # 5. Tabla HTML con label EAN (bygghemma, genérico)
    m = re.search(r'EAN[^<]{0,10}</[^>]+>\s*<[^>]+>\s*(\d{8,14})\s*<', html, re.IGNORECASE)
    if m:
        return m.group(1).strip()

    return None


_ASIN_RE = re.compile(r'/dp/([A-Z0-9]{10})(?:[/?]|$)')


def _extract_asin_from_html(html: str) -> str | None:
    """Extrae ASIN de links de Amazon embebidos en la página del proveedor."""
    m = _ASIN_RE.search(html)
    return m.group(1) if m else None


def _fetch_ean_or_asin_for_product(url: str) -> tuple[str | None, str | None]:
    """GET HTTP a la URL del producto y extrae EAN/ISBN y/o ASIN. Devuelve (ean, asin)."""
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
                "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        )
        with urllib.request.urlopen(req, timeout=_EAN_FETCH_TIMEOUT) as resp:
            if resp.status == 200:
                html = resp.read().decode("utf-8", errors="replace")
                ean = _extract_ean_from_html(html)
                asin = _extract_asin_from_html(html)
                return ean, asin
    except Exception:
        pass
    return None, None


def _get_token(server_url: str) -> str | None:
    user = os.environ.get("OPEN_PROFIT_USER", "").strip()
    password = os.environ.get("OPEN_PROFIT_PASSWORD", "")
    if not user or not password:
        return None
    data = urllib.parse.urlencode({
        "username": user,
        "password": password,
    }).encode()
    req = urllib.request.Request(
        f"{server_url}/auth/bearer/login",
        data=data,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            body = json.loads(resp.read())
            return body.get("access_token")
    except Exception:
        return None


def _ensure_provider_exists(
    server_url: str,
    token: str,
    domain: str,
    region: str = "",
    selectors: dict | None = None,
) -> bool:
    """Comprueba si el proveedor existe en Open Profit; si no, lo crea con selectores y región."""
    headers = {"Authorization": f"Bearer {token}"}

    # GET /links/proveedores — lista de dominios activos
    req = urllib.request.Request(f"{server_url}/links/proveedores", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            body = json.loads(resp.read())
            proveedores = body.get("proveedores", body) if isinstance(body, dict) else body
            for p in proveedores:
                d = p.get("dominio") if isinstance(p, dict) else p
                if d == domain:
                    existing_region = (p.get("region", "") if isinstance(p, dict) else "") or ""
                    if region and not existing_region:
                        _patch_region(server_url, token, domain, region)
                    if selectors:
                        _patch_selectors(server_url, token, domain, selectors)
                    return True
    except Exception:
        return False

    # No existe — crear con selectores y región
    params: dict = {"dominio": domain, "formato_paginador": "query_param"}
    if region:
        params["region"] = region
    if selectors:
        if selectors.get("sel_container"):
            params["sel_apartados"] = selectors["sel_container"]
        if selectors.get("sel_nombre"):
            params["sel_nombre"] = selectors["sel_nombre"]
        if selectors.get("sel_precio"):
            params["sel_precio"] = selectors["sel_precio"]
        if selectors.get("sel_imagen"):
            params["sel_imagen"] = selectors["sel_imagen"]
        if selectors.get("sel_precio_ficha"):
            params["sel_precio_ficha"] = selectors["sel_precio_ficha"]
    qs = urllib.parse.urlencode(params)
    req = urllib.request.Request(
        f"{server_url}/links/crear-proveedor?{qs}",
        data=b"",
        method="POST",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            return True
    except Exception:
        return False


def _patch_region(server_url: str, token: str, domain: str, region: str) -> None:
    """Update region on an existing provider via /admin/proveedores/editar."""
    payload = json.dumps({"dominio": domain, "region": region}).encode()
    req = urllib.request.Request(
        f"{server_url}/admin/proveedores/editar",
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        urllib.request.urlopen(req, timeout=_TIMEOUT)
    except Exception:
        pass


def _patch_selectors(server_url: str, token: str, domain: str, selectors: dict) -> None:
    """Update CSS selectors on an existing provider via /admin/proveedores/editar."""
    payload_dict: dict = {"dominio": domain}
    sel_map = {
        "sel_container": "sel_apartados",
        "sel_nombre": "sel_nombre",
        "sel_precio": "sel_precio",
        "sel_imagen": "sel_imagen",
        "sel_precio_ficha": "sel_precio_ficha",
    }
    for ks_key, server_key in sel_map.items():
        val = selectors.get(ks_key, "")
        if val:
            payload_dict[server_key] = val
    if len(payload_dict) <= 1:
        return
    payload = json.dumps(payload_dict).encode()
    req = urllib.request.Request(
        f"{server_url}/admin/proveedores/editar",
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        urllib.request.urlopen(req, timeout=_TIMEOUT)
    except Exception:
        pass


def _post_urls(server_url: str, token: str, domain: str, urls: list[str]) -> int:
    """POST a batch of URLs via /links/add-urls-to-provider. Returns count accepted."""
    payload = json.dumps({"domain": domain, "urls": urls}).encode()
    req = urllib.request.Request(
        f"{server_url}/links/add-urls-to-provider",
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            body = json.loads(resp.read())
            return int(body.get("urls_añadidas") or 0)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}: {exc.read().decode(errors='replace')[:200]}") from exc


def _post_productos(server_url: str, token: str, domain: str, productos: list[dict]) -> int:
    """POST scraped products via /admin/productos/bulk. Returns count inserted+updated."""
    payload = json.dumps({"domain": domain, "productos": productos}).encode()
    req = urllib.request.Request(
        f"{server_url}/admin/productos/bulk",
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            body = json.loads(resp.read())
            return int(body.get("insertados", 0)) + int(body.get("actualizados", 0))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}: {exc.read().decode(errors='replace')[:200]}") from exc


def upload_pending_urls(
    provider_id: int,
    domain: str,
    *,
    on_progress: Callable[[int, int], None] | None = None,
    on_done: Callable[[int], None] | None = None,
    on_error: Callable[[str], None] | None = None,
) -> None:
    """Launch a daemon thread that uploads all not-yet-uploaded URLs for a provider.

    Callbacks are called from the background thread — use Qt signals if you need
    to update the UI (the callers in main_window already do this via lambda wrappers).
    """
    def _run():
        server_url = get_server_url()
        if not server_url:
            if on_error:
                on_error("No hay server_url configurado — configura la URL del backend en Ajustes.")
            return

        pending = db.get_pending_upload_urls(provider_id)
        if not pending:
            if on_done:
                on_done(0)
            return

        token = _get_token(server_url)
        if not token:
            if on_error:
                on_error("No se pudo obtener token de Open Profit: revisa OPEN_PROFIT_USER y OPEN_PROFIT_PASSWORD y que el backend esté activo.")
            return

        # Read region and selectors from local DB
        provider = db.get_provider(provider_id)
        region = (provider.region or "") if provider else ""
        selectors: dict = {}
        if provider and provider.selectors:
            s = provider.selectors
            selectors = {
                "sel_container": s.get("sel_container", ""),
                "sel_nombre": s.get("sel_nombre", ""),
                "sel_precio": s.get("sel_precio", ""),
                "sel_imagen": s.get("sel_imagen", ""),
                "sel_precio_ficha": s.get("sel_precio_ficha", ""),
            }

        if not _ensure_provider_exists(server_url, token, domain, region=region, selectors=selectors):
            if on_error:
                on_error(f"No se pudo crear/verificar el proveedor '{domain}' en Open Profit.")
            return

        total = len(pending)
        uploaded = 0

        for i in range(0, total, _CHUNK_SIZE):
            chunk = pending[i:i + _CHUNK_SIZE]
            urls = [u.url for u in chunk]
            try:
                n = _post_urls(server_url, token, domain, urls)
                uploaded += n
                if on_progress:
                    on_progress(uploaded, total)
            except Exception as exc:
                if on_error:
                    on_error(f"Error subiendo chunk {i}–{i+len(chunk)}: {exc}")
                # Continue with next chunk even if one fails

        # Mark all processed URLs (even those deduped by server) as uploaded
        db.mark_urls_uploaded([u.id for u in pending])

        # ── Subir productos extraídos (sample_json) ───────────────────
        productos: list[dict] = []
        for url_obj in pending:
            try:
                samples = json.loads(url_obj.sample_json) if url_obj.sample_json else []
                if isinstance(samples, dict) and samples:
                    samples = [samples]
                if isinstance(samples, list):
                    for s in samples:
                        if isinstance(s, dict) and s.get("nombre") and s.get("url"):
                            prod_url = s.get("url", url_obj.url)
                            ean = s.get("ean") or s.get("isbn") or ""
                            asin = s.get("asin") or ""
                            # Si faltan identificadores, intentar extraerlos de la ficha
                            if (not ean and not asin) and prod_url and prod_url.startswith("http"):
                                fetched_ean, fetched_asin = _fetch_ean_or_asin_for_product(prod_url)
                                ean = fetched_ean or ""
                                asin = fetched_asin or ""
                            prod: dict = {
                                "nombre": s.get("nombre", ""),
                                "precio": s.get("precio", ""),
                                "imagen": s.get("imagen", ""),
                                "url": prod_url,
                                "proveedor": domain,
                            }
                            if ean:
                                prod["ean"] = ean
                            if asin:
                                prod["asin"] = asin
                            productos.append(prod)
            except Exception:
                continue

        if productos:
            try:
                _post_productos(server_url, token, domain, productos)
            except Exception as exc:
                if on_error:
                    on_error(f"Advertencia: productos no subidos: {exc}")

        if on_done:
            on_done(uploaded)

    t = threading.Thread(target=_run, daemon=True, name=f"url-upload-{provider_id}")
    t.start()
