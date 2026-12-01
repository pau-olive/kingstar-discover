from __future__ import annotations

import json
import re
import shutil
import sqlite3
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "state.db"
BACKUP_DIR = ROOT / "backups"
LOGS_DIR = ROOT / "logs"

SUCCESS_RE = re.compile(r"✓ Pág \d+ \([^)]*\):\s+(https?://\S+)")


PROVIDERS: dict[int, dict] = {
    1: {
        "name": "mediamarkt.es",
        "url": "https://www.mediamarkt.es",
        "log": LOGS_DIR / "discover_provider_1.log",
        "phase": "verify",
        "status": "idle",
        "pagination": {
            "type": "query_param",
            "param": "page",
            "step": 1,
            "start": 1,
            "page1_has_param": False,
            "base_url": "https://www.mediamarkt.es",
        },
        "normalize": {
            "precio": [{"op": "take_first_price"}],
            "url": [{"op": "regex_replace", "pattern": "^", "repl": "https://www.mediamarkt.es"}],
        },
        "normalize_name": "Mediamarkt restore",
    },
    2: {
        "name": "pccomponentes.com",
        "url": "https://www.pccomponentes.com",
        "log": LOGS_DIR / "discover_provider_2.log",
        "phase": "verify",
        "status": "idle",
        "pagination": {
            "type": "query_param",
            "param": "page",
            "step": 1,
            "start": 1,
            "page1_has_param": False,
            "base_url": "https://www.pccomponentes.com",
        },
        "normalize": {},
        "normalize_name": "",
    },
    4: {
        "name": "elcorteingles.es",
        "url": "https://www.elcorteingles.es",
        "log": LOGS_DIR / "discover_provider_4.log",
        "phase": "verify",
        "status": "idle",
        "pagination": {
            "type": "path_segment",
            "appended": True,
            "step": 1,
            "start": 2,
            "prefix": "",
            "page1_has_param": False,
            "base_url": "https://www.elcorteingles.es",
        },
        "normalize": {},
        "normalize_name": "",
    },
}


SCHEMA = """
CREATE TABLE IF NOT EXISTS providers (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT    NOT NULL,
    url             TEXT    NOT NULL,
    phase           TEXT    NOT NULL DEFAULT 'plan',
    status          TEXT    NOT NULL DEFAULT 'idle',
    selectors_json  TEXT    NOT NULL DEFAULT '{}',
    pagination_json TEXT    NOT NULL DEFAULT '{}',
    crawl_state_json TEXT   NOT NULL DEFAULT '{}',
    scrape_script   TEXT    NOT NULL DEFAULT '',
    scrape_script_version INTEGER NOT NULL DEFAULT 0,
    scrape_script_name TEXT NOT NULL DEFAULT '',
    normalize_json  TEXT    NOT NULL DEFAULT '{}',
    normalize_json_name TEXT NOT NULL DEFAULT '',
    error_msg       TEXT    NOT NULL DEFAULT '',
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS discovered_urls (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_id INTEGER NOT NULL REFERENCES providers(id) ON DELETE CASCADE,
    url         TEXT    NOT NULL,
    description TEXT    NOT NULL DEFAULT '',
    is_valid    INTEGER,
    error_msg   TEXT    NOT NULL DEFAULT '',
    selected    INTEGER NOT NULL DEFAULT 1,
    sample_json TEXT    NOT NULL DEFAULT '{}',
    created_at  TEXT    NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_urls_unique
    ON discovered_urls(provider_id, url);

CREATE INDEX IF NOT EXISTS idx_urls_provider
    ON discovered_urls(provider_id);

CREATE TABLE IF NOT EXISTS app_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS worker_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_id INTEGER NOT NULL REFERENCES providers(id) ON DELETE CASCADE,
    level       TEXT    NOT NULL DEFAULT 'info',
    message     TEXT    NOT NULL,
    data_json   TEXT    NOT NULL DEFAULT '{}',
    created_at  TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_worker_logs_provider_created
    ON worker_logs(provider_id, id DESC);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def extract_urls(log_path: Path) -> list[str]:
    urls: OrderedDict[str, None] = OrderedDict()
    if not log_path.exists():
        return []
    for raw_line in log_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        match = SUCCESS_RE.search(raw_line)
        if not match:
            continue
        urls[match.group(1).strip()] = None
    return list(urls.keys())


def backup_db() -> Path | None:
    if not DB_PATH.exists():
        return None
    BACKUP_DIR.mkdir(exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = BACKUP_DIR / f"state_before_restore_{ts}.db"
    shutil.copy2(DB_PATH, backup_path)
    for suffix in ("-wal", "-shm"):
        sidecar = DB_PATH.with_name(DB_PATH.name + suffix)
        if sidecar.exists():
            shutil.copy2(sidecar, BACKUP_DIR / f"state_before_restore_{ts}.db{suffix}")
    return backup_path


def restore() -> dict[int, int]:
    backup_db()
    conn = sqlite3.connect(DB_PATH, timeout=60)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA busy_timeout=60000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)

    inserted_counts: dict[int, int] = {}
    now = now_iso()

    with conn:
        for provider_id, config in PROVIDERS.items():
            urls = extract_urls(config["log"])
            if not urls:
                continue

            conn.execute("DELETE FROM discovered_urls WHERE provider_id = ?", (provider_id,))
            conn.execute("DELETE FROM worker_logs WHERE provider_id = ?", (provider_id,))
            conn.execute("DELETE FROM providers WHERE id = ?", (provider_id,))

            conn.execute(
                """
                INSERT INTO providers (
                    id, name, url, phase, status, selectors_json, pagination_json,
                    crawl_state_json, scrape_script, scrape_script_version,
                    scrape_script_name, normalize_json, normalize_json_name,
                    error_msg, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    provider_id,
                    config["name"],
                    config["url"],
                    config["phase"],
                    config["status"],
                    "{}",
                    json.dumps(config["pagination"], ensure_ascii=False),
                    "{}",
                    "",
                    0,
                    "",
                    json.dumps(config["normalize"], ensure_ascii=False),
                    config["normalize_name"],
                    "",
                    now,
                    now,
                ),
            )

            conn.executemany(
                """
                INSERT INTO discovered_urls (
                    provider_id, url, description, is_valid, error_msg,
                    selected, sample_json, created_at
                ) VALUES (?, ?, '', NULL, '', 1, '{}', ?)
                """,
                [(provider_id, url, now) for url in urls],
            )
            inserted_counts[provider_id] = len(urls)

        max_provider_id = max(PROVIDERS)
        conn.execute("DELETE FROM sqlite_sequence WHERE name = 'providers'")
        conn.execute(
            "INSERT INTO sqlite_sequence(name, seq) VALUES('providers', ?)",
            (max_provider_id,),
        )

    conn.close()
    return inserted_counts


if __name__ == "__main__":
    counts = restore()
    if not counts:
        print("No se encontraron logs válidos para restaurar.")
    else:
        for provider_id, total in sorted(counts.items()):
            print(f"provider {provider_id}: {total} URLs restauradas")