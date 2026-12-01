from __future__ import annotations

import asyncio
import json
import os
from urllib import error, parse, request

from models import database as db
from models.provider import Provider


SERVER_URL_SETTING_KEY = "server_url"


def normalize_server_url(value: str | None) -> str:
    return str(value or "").strip().rstrip("/")


def get_server_url() -> str:
    stored = normalize_server_url(db.get_setting(SERVER_URL_SETTING_KEY, ""))
    if stored:
        return stored
    return normalize_server_url(os.getenv("KS_DISCOVER_SERVER_URL"))


def set_server_url(value: str | None):
    db.set_setting(SERVER_URL_SETTING_KEY, normalize_server_url(value))


def fetch_domain_config_sync(domain: str) -> dict | None:
    server_url = get_server_url()
    normalized_domain = str(domain or "").strip().lower()
    if not server_url or not normalized_domain:
        return None

    url = f"{server_url}/domain-config/{parse.quote(normalized_domain, safe='')}"
    req = request.Request(url, headers={"Accept": "application/json", "User-Agent": "KingStarDiscover/1.0"})
    try:
        with request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise RuntimeError(f"Error HTTP {exc.code} sincronizando {normalized_domain}") from exc
    except error.URLError as exc:
        raise RuntimeError(f"No se pudo conectar con el backend: {exc.reason}") from exc


async def sync_provider_domain_config(provider: Provider, force: bool = False) -> dict:
    return await asyncio.to_thread(_sync_provider_domain_config_sync, provider, force)


def _sync_provider_domain_config_sync(provider: Provider, force: bool = False) -> dict:
    server_url = get_server_url()
    if not server_url:
        return {"updated": False, "reason": "no_server"}

    config = fetch_domain_config_sync(provider.domain)
    if not config:
        return {"updated": False, "reason": "not_found"}

    remote_script = str(config.get("scrape_script") or "")
    remote_normalize = str(config.get("normalize_json") or "{}")
    remote_version = int(config.get("scrape_script_version") or 0)
    current_version = int(provider.scrape_script_version or 0)
    same_content = (
        str(provider.scrape_script or "") == remote_script
        and str(provider.normalize_json or "{}").strip() == remote_normalize.strip()
    )

    if not force and remote_version < current_version:
        return {"updated": False, "reason": "older_version", "version": remote_version}
    if not force and remote_version == current_version and same_content:
        return {"updated": False, "reason": "up_to_date", "version": remote_version}

    db.update_provider(
        provider.id,
        scrape_script=remote_script,
        scrape_script_version=remote_version,
        scrape_script_name=f"{provider.domain}.py" if remote_script else "",
        normalize_json=remote_normalize,
        normalize_json_name=f"{provider.domain}.json" if remote_normalize.strip() not in {"", "{}"} else "",
    )
    return {"updated": True, "reason": "synced", "version": remote_version}