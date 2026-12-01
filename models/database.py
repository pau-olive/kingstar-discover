"""SQLite database manager — all CRUD for providers and discovered URLs."""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse
from typing import Optional

from models.provider import DiscoveredUrl, Phase, Provider, Status


# ── Path resolution ───────────────────────────────────────────────────────────

def _resolve_db_path() -> str:
    override = os.environ.get("KINGSTAR_DB_PATH", "").strip()
    if override:
        return os.path.abspath(os.path.expanduser(override))
    if getattr(sys, "frozen", False):
        base_dir = os.path.dirname(sys.executable)
        return os.path.join(base_dir, "state.db")
    return os.path.join(os.path.dirname(os.path.dirname(__file__)), "state.db")


DB_PATH = _resolve_db_path()
_BACKUP_DIR = os.path.join(os.path.dirname(DB_PATH), "backups")
_MAX_BACKUPS = 10
_BACKUP_EVERY_N_WRITES = 50

# ── Single shared connection + reentrant lock ─────────────────────────────────
# One connection shared by all threads, serialised with RLock.
# This is the only safe pattern for SQLite on SMB/network drives:
# - Eliminates concurrent-writer collisions (most common cause of corruption)
# - Avoids WAL shared-memory files (.db-shm) that SMB does not support
_conn: Optional[sqlite3.Connection] = None
_lock = threading.RLock()
_write_count = 0


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── DB file guard ─────────────────────────────────────────────────────────────

def _guard_db_file(path: str) -> None:
    """Move aside any file that is not a valid SQLite database."""
    if not os.path.exists(path):
        return
    try:
        with open(path, "rb") as f:
            header = f.read(16)
        if header[:16] == b"SQLite format 3\x00":
            return
    except OSError:
        return
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    bad_path = f"{path}.bad_{ts}"
    os.rename(path, bad_path)
    try:
        with open(f"{bad_path}.txt", "w", encoding="utf-8") as f:
            f.write(
                f"Este archivo era state.db pero no era una base de datos SQLite válida.\n"
                f"Fue movido automáticamente el {ts} UTC para proteger los datos.\n"
            )
    except OSError:
        pass


# ── Connection management ─────────────────────────────────────────────────────

def _open_conn() -> sqlite3.Connection:
    _guard_db_file(DB_PATH)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=60)
    # DELETE journal mode: the only reliable mode on SMB/network drives.
    # WAL uses .db-shm shared-memory files that network filesystems do not support.
    import os as _os
    if _os.environ.get("KINGSTAR_WAL", "0") == "1":
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA wal_autocheckpoint=1000")
    else:
        # DELETE journal: required for SMB/network drives (WAL uses .db-shm which SMB breaks)
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA busy_timeout=120000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA cache_size=-8000")
    conn.row_factory = sqlite3.Row
    return conn


def _get_conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = _open_conn()
    return _conn


def _close_conn() -> None:
    global _conn
    if _conn is not None:
        try:
            _conn.close()
        except Exception:
            pass
        _conn = None


# ── Auto-backup (async, never blocks writes) ──────────────────────────────────

def _backup_is_healthy(path: str, min_providers: int = 10) -> bool:
    """Return True only if the backup passes integrity_check AND has enough providers."""
    try:
        conn = sqlite3.connect(path, timeout=5)
        try:
            result = conn.execute("PRAGMA integrity_check(1)").fetchone()
            if not result or result[0] != "ok":
                return False
            count = conn.execute("SELECT COUNT(*) FROM providers").fetchone()[0]
            return count >= min_providers
        finally:
            conn.close()
    except Exception:
        return False


def _take_backup_async() -> None:
    """Hot-copy the DB in a background thread so it never blocks the main lock.
    Only saves the backup if it passes integrity_check and has ≥10 providers."""
    db_path = DB_PATH
    backup_dir = _BACKUP_DIR

    def _do() -> None:
        try:
            os.makedirs(backup_dir, exist_ok=True)
            ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            dst = os.path.join(backup_dir, f"state_{ts}.db")
            src = sqlite3.connect(db_path, timeout=5)
            dst_conn = sqlite3.connect(dst)
            try:
                src.backup(dst_conn)
            finally:
                src.close()
                dst_conn.close()
            # Verify the backup before keeping it
            if not _backup_is_healthy(dst):
                try:
                    os.unlink(dst)
                except OSError:
                    pass
                return
            # Prune old backups (keep only healthy ones)
            files = sorted(Path(backup_dir).glob("state_*.db"))
            for old in files[:-_MAX_BACKUPS]:
                try:
                    old.unlink()
                except OSError:
                    pass
        except Exception:
            pass

    threading.Thread(target=_do, daemon=True).start()


def _latest_backup() -> Optional[str]:
    """Return the most recent backup that passes integrity_check with ≥10 providers."""
    try:
        files = sorted(Path(_BACKUP_DIR).glob("state_*.db"), reverse=True)
        for f in files:
            if _backup_is_healthy(str(f)):
                return str(f)
        return None
    except Exception:
        return None


# ── Recovery ──────────────────────────────────────────────────────────────────

def _recover_from_backup() -> bool:
    """Replace state.db with the latest clean backup. Returns True if restored."""
    backup = _latest_backup()
    if not backup:
        return False
    _close_conn()
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    try:
        if os.path.exists(DB_PATH):
            os.rename(DB_PATH, f"{DB_PATH}.corrupted_{ts}")
        shutil.copy2(backup, DB_PATH)
        return True
    except Exception:
        return False


def repair_if_needed() -> bool:
    """Call at startup. Checks integrity; recovers from backup if malformed.
    Returns True if the DB is healthy (possibly after recovery)."""
    with _lock:
        try:
            conn = _get_conn()
            result = conn.execute("PRAGMA integrity_check(1)").fetchone()
            if result and result[0] == "ok":
                return True
        except Exception:
            pass

        # DB is malformed — try to recover from backup
        _close_conn()
        recovered = _recover_from_backup()
        if recovered:
            try:
                conn = _get_conn()
                result = conn.execute("PRAGMA integrity_check(1)").fetchone()
                if result and result[0] == "ok":
                    return True
            except Exception:
                pass

        # Last resort: no valid backup — move aside the corrupted file so
        # init_db() can create a fresh empty database.
        _close_conn()
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        try:
            if os.path.exists(DB_PATH):
                os.rename(DB_PATH, f"{DB_PATH}.corrupted_{ts}")
        except Exception:
            pass
        return False


# ── Retry helpers ─────────────────────────────────────────────────────────────
# SQLite returns OperationalError("database is locked") when multiple OS-level
# processes compete for the write lock.  busy_timeout handles the SQLite-engine
# wait, but Python's sqlite3 module can still surface the error before the
# timeout expires on some platforms/drivers.  We retry here as a second layer.

_RETRY_ATTEMPTS = 12
_RETRY_BASE_S   = 0.1    # 100 ms → 200 → 400 → 800 → 1600 → 3200 ms (×12 = ~12s total)


def _is_lock_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return isinstance(exc, sqlite3.OperationalError) and (
        "database is locked" in msg or "unable to open database" in msg
    )


# ── Transaction and read context managers ────────────────────────────────────

@contextmanager
def _tx():
    """Acquire the global lock, run the block in a transaction.
    Retries automatically on inter-process lock contention."""
    global _write_count
    last_exc: Exception = RuntimeError("unreachable")
    for attempt in range(_RETRY_ATTEMPTS):
        if attempt:
            time.sleep(_RETRY_BASE_S * (2 ** (attempt - 1)))
        with _lock:
            conn = _get_conn()
            try:
                yield conn
                conn.commit()
            except sqlite3.DatabaseError as exc:
                try:
                    conn.rollback()
                except Exception:
                    pass
                if _is_corruption_error(exc):
                    _try_recover_corruption()
                    raise
                if _is_lock_error(exc) and attempt < _RETRY_ATTEMPTS - 1:
                    _close_conn()
                    last_exc = exc
                    continue
                _close_conn()
                raise
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
            else:
                _write_count += 1
                if _write_count % _BACKUP_EVERY_N_WRITES == 0:
                    _take_backup_async()
                return  # success — exit the retry loop
    raise last_exc


def _is_corruption_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return isinstance(exc, sqlite3.DatabaseError) and (
        "malformed" in msg or "corrupt" in msg or "disk image is malformed" in msg
    )


def _try_recover_corruption() -> None:
    """Called when a read/write operation detects in-flight corruption.
    Moves the broken DB aside and restores the latest backup (or starts fresh).
    Does NOT call init_db() to avoid re-entrant loops — the caller must handle
    the raised exception and the UI will show a recoverable error."""
    _close_conn()
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    try:
        if os.path.exists(DB_PATH):
            os.rename(DB_PATH, f"{DB_PATH}.corrupted_{ts}")
    except Exception:
        pass
    _recover_from_backup()


@contextmanager
def _read():
    """Acquire the global lock for a read-only operation.
    Retries automatically on inter-process lock contention.
    If SQLite reports corruption, attempts in-place recovery."""
    last_exc: Exception = RuntimeError("unreachable")
    for attempt in range(_RETRY_ATTEMPTS):
        if attempt:
            time.sleep(_RETRY_BASE_S * (2 ** (attempt - 1)))
        with _lock:
            try:
                yield _get_conn()
                return
            except sqlite3.DatabaseError as exc:
                if _is_corruption_error(exc):
                    _try_recover_corruption()
                    raise
                if _is_lock_error(exc) and attempt < _RETRY_ATTEMPTS - 1:
                    _close_conn()
                    last_exc = exc
                    continue
                raise
    raise last_exc


# ── Schema ────────────────────────────────────────────────────────────────────

def init_db():
    """Create tables if they don't exist, run migrations, ensure clean state."""
    # repair_if_needed() runs before init so we start with a healthy file
    repair_if_needed()

    with _lock:
        conn = _get_conn()
        # executescript runs in autocommit mode (issues implicit COMMIT first)
        conn.executescript("""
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
                region          TEXT    NOT NULL DEFAULT '',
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

            CREATE INDEX IF NOT EXISTS idx_urls_provider
                ON discovered_urls(provider_id);

            CREATE UNIQUE INDEX IF NOT EXISTS idx_urls_unique
                ON discovered_urls(provider_id, url);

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

            CREATE TABLE IF NOT EXISTS seed_urls (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                provider_id INTEGER NOT NULL REFERENCES providers(id) ON DELETE CASCADE,
                url         TEXT    NOT NULL,
                title       TEXT    NOT NULL DEFAULT '',
                created_at  TEXT    NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_worker_logs_provider_created
                ON worker_logs(provider_id, id DESC);

            CREATE UNIQUE INDEX IF NOT EXISTS idx_seed_urls_unique
                ON seed_urls(provider_id, url);
        """)

        # ── Migrate existing DBs ──────────────────────────────────────
        provider_cols = {r["name"] for r in conn.execute("PRAGMA table_info(providers)").fetchall()}
        if "scrape_script" not in provider_cols:
            conn.execute("ALTER TABLE providers ADD COLUMN scrape_script TEXT NOT NULL DEFAULT ''")
        if "scrape_script_version" not in provider_cols:
            conn.execute("ALTER TABLE providers ADD COLUMN scrape_script_version INTEGER NOT NULL DEFAULT 0")
        if "scrape_script_name" not in provider_cols:
            conn.execute("ALTER TABLE providers ADD COLUMN scrape_script_name TEXT NOT NULL DEFAULT ''")
        if "normalize_json" not in provider_cols:
            conn.execute("ALTER TABLE providers ADD COLUMN normalize_json TEXT NOT NULL DEFAULT '{}' ")
        if "normalize_json_name" not in provider_cols:
            conn.execute("ALTER TABLE providers ADD COLUMN normalize_json_name TEXT NOT NULL DEFAULT ''")
        if "region" not in provider_cols:
            conn.execute("ALTER TABLE providers ADD COLUMN region TEXT NOT NULL DEFAULT ''")
        if "is_saved" not in provider_cols:
            conn.execute("ALTER TABLE providers ADD COLUMN is_saved INTEGER NOT NULL DEFAULT 0")

        cols = {r["name"] for r in conn.execute("PRAGMA table_info(discovered_urls)").fetchall()}
        if "selected" not in cols:
            conn.execute("ALTER TABLE discovered_urls ADD COLUMN selected INTEGER NOT NULL DEFAULT 1")
        if "sample_json" not in cols:
            conn.execute("ALTER TABLE discovered_urls ADD COLUMN sample_json TEXT NOT NULL DEFAULT '{}'")
        if "uploaded_at" not in cols:
            conn.execute("ALTER TABLE discovered_urls ADD COLUMN uploaded_at TEXT")

        seed_cols = {r["name"] for r in conn.execute("PRAGMA table_info(seed_urls)").fetchall()}
        if "title" not in seed_cols:
            conn.execute("ALTER TABLE seed_urls ADD COLUMN title TEXT NOT NULL DEFAULT ''")

        wlog_cols = {r["name"] for r in conn.execute("PRAGMA table_info(worker_logs)").fetchall()}
        if "data_json" not in wlog_cols:
            conn.execute("ALTER TABLE worker_logs ADD COLUMN data_json TEXT NOT NULL DEFAULT '{}'")

        conn.commit()

    # Take an initial backup after a clean init
    _take_backup_async()


# ── Providers ─────────────────────────────────────────────────────────────────

def _row_to_provider(row: sqlite3.Row) -> Provider:
    keys = row.keys()
    return Provider(
        id=row["id"],
        name=row["name"],
        url=row["url"],
        phase=Phase(row["phase"]),
        status=Status(row["status"]),
        selectors_json=row["selectors_json"],
        pagination_json=row["pagination_json"],
        crawl_state_json=row["crawl_state_json"],
        scrape_script=row["scrape_script"] if "scrape_script" in keys else "",
        scrape_script_version=row["scrape_script_version"] if "scrape_script_version" in keys else 0,
        scrape_script_name=row["scrape_script_name"] if "scrape_script_name" in keys else "",
        normalize_json=row["normalize_json"] if "normalize_json" in keys else "{}",
        normalize_json_name=row["normalize_json_name"] if "normalize_json_name" in keys else "",
        error_msg=row["error_msg"],
        region=row["region"] if "region" in keys else "",
        is_saved=bool(row["is_saved"]) if "is_saved" in keys and row["is_saved"] is not None else False,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def create_provider(name: str, url: str) -> Provider:
    now = _now_iso()
    with _tx() as conn:
        cur = conn.execute(
            """INSERT INTO providers (name, url, phase, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (name, url, Phase.PLAN.value, Status.IDLE.value, now, now),
        )
        row = conn.execute("SELECT * FROM providers WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _row_to_provider(row)


def get_provider(provider_id: int) -> Optional[Provider]:
    with _read() as conn:
        row = conn.execute("SELECT * FROM providers WHERE id = ?", (provider_id,)).fetchone()
        return _row_to_provider(row) if row else None


def list_providers(include_saved: bool = False) -> list[Provider]:
    with _read() as conn:
        if include_saved:
            rows = conn.execute("SELECT * FROM providers ORDER BY created_at DESC").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM providers WHERE COALESCE(is_saved, 0) = 0 ORDER BY created_at DESC"
            ).fetchall()
        providers = [_row_to_provider(r) for r in rows]

    # Sort by urgency: providers that need action most appear first.
    # Priority: SCRIPT (needs script now) > DISCOVER (running/waiting) >
    #           PLAN (not started yet) > VERIFY / DONE (already publishing / done)
    _phase_priority = {
        "script": 0,
        "discover": 1,
        "plan": 2,
        "verify": 3,
        "done": 4,
        "exported": 5,
    }
    providers.sort(key=lambda p: _phase_priority.get(p.phase.value, 99))
    return providers


def update_provider(provider_id: int, **fields) -> Optional[Provider]:
    allowed = {
        "name", "url", "phase", "status", "selectors_json",
        "pagination_json", "crawl_state_json", "scrape_script",
        "scrape_script_version", "scrape_script_name", "normalize_json",
        "normalize_json_name", "error_msg", "region", "is_saved",
    }
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return get_provider(provider_id)

    for k, v in updates.items():
        if isinstance(v, (Phase, Status)):
            updates[k] = v.value

    updates["updated_at"] = _now_iso()
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [provider_id]

    with _tx() as conn:
        conn.execute(f"UPDATE providers SET {set_clause} WHERE id = ?", values)
        row = conn.execute("SELECT * FROM providers WHERE id = ?", (provider_id,)).fetchone()
        return _row_to_provider(row) if row else None


def delete_provider(provider_id: int):
    with _tx() as conn:
        conn.execute("DELETE FROM providers WHERE id = ?", (provider_id,))


def list_regions() -> list[str]:
    with _read() as conn:
        rows = conn.execute(
            "SELECT DISTINCT region FROM providers WHERE region != '' AND COALESCE(is_saved,0)=0 ORDER BY region"
        ).fetchall()
        return [r["region"] for r in rows]


def list_saved_providers() -> list[Provider]:
    with _read() as conn:
        rows = conn.execute(
            "SELECT * FROM providers WHERE COALESCE(is_saved, 0) = 1 ORDER BY updated_at DESC"
        ).fetchall()
    return [_row_to_provider(r) for r in rows]


def set_provider_saved(provider_id: int, saved: bool):
    with _tx() as conn:
        conn.execute(
            "UPDATE providers SET is_saved = ?, updated_at = ? WHERE id = ?",
            (1 if saved else 0, _now_iso(), provider_id),
        )


# ── Discovered URLs ──────────────────────────────────────────────────────────

def _row_to_url(row: sqlite3.Row) -> DiscoveredUrl:
    keys = row.keys()
    return DiscoveredUrl(
        id=row["id"],
        provider_id=row["provider_id"],
        url=row["url"],
        description=row["description"],
        is_valid=None if row["is_valid"] is None else bool(row["is_valid"]),
        error_msg=row["error_msg"],
        selected=bool(row["selected"]),
        created_at=row["created_at"],
        sample_json=row["sample_json"] if "sample_json" in keys else "{}",
    )


def add_url(provider_id: int, url: str, description: str = "") -> Optional[DiscoveredUrl]:
    """Insert URL if not duplicate for this provider. Returns None on dup."""
    now = _now_iso()
    try:
        with _tx() as conn:
            cur = conn.execute(
                """INSERT INTO discovered_urls (provider_id, url, description, created_at)
                   VALUES (?, ?, ?, ?)""",
                (provider_id, url, description, now),
            )
            row = conn.execute(
                "SELECT * FROM discovered_urls WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return _row_to_url(row)
    except sqlite3.IntegrityError:
        return None


def add_urls_batch(provider_id: int, urls: list[tuple[str, str]]) -> int:
    """Batch insert (url, description) tuples. Returns count of new URLs added."""
    now = _now_iso()
    added = 0
    with _tx() as conn:
        for url, desc in urls:
            try:
                conn.execute(
                    """INSERT INTO discovered_urls (provider_id, url, description, created_at)
                       VALUES (?, ?, ?, ?)""",
                    (provider_id, url, desc, now),
                )
                added += 1
            except sqlite3.IntegrityError:
                continue
    return added


def _canonical_url_for_dedupe(raw_url: str) -> str:
    url = str(raw_url or "").strip()
    if not url:
        return ""
    try:
        p = urlparse(url)
    except Exception:
        return url

    scheme = (p.scheme or "https").lower()
    netloc = (p.netloc or "").lower()
    if netloc.endswith(":80") and scheme == "http":
        netloc = netloc[:-3]
    if netloc.endswith(":443") and scheme == "https":
        netloc = netloc[:-4]

    path = p.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")

    query = ""
    if p.query:
        parts = parse_qsl(p.query, keep_blank_values=True)
        parts.sort()
        query = urlencode(parts, doseq=True)

    canonical = f"{scheme}://{netloc}{path}"
    if query:
        canonical += f"?{query}"
    return canonical


def remove_duplicate_urls(provider_id: int) -> int:
    """Delete duplicate discovered URLs (exact + canonicalized). Returns deleted count."""
    # Read and write happen inside the same transaction + lock to avoid races
    with _tx() as conn:
        rows = conn.execute(
            "SELECT id, url FROM discovered_urls WHERE provider_id = ? ORDER BY id ASC",
            (provider_id,),
        ).fetchall()

        seen_raw: set[str] = set()
        seen_canon: set[str] = set()
        to_delete: list[int] = []

        for row in rows:
            url = str(row["url"] or "").strip()
            canon = _canonical_url_for_dedupe(url)

            if (url and url in seen_raw) or (canon and canon in seen_canon):
                to_delete.append(int(row["id"]))
                continue

            if url:
                seen_raw.add(url)
            if canon:
                seen_canon.add(canon)

        if not to_delete:
            return 0

        placeholders = ",".join("?" for _ in to_delete)
        conn.execute(
            f"DELETE FROM discovered_urls WHERE id IN ({placeholders})",
            to_delete,
        )
        return len(to_delete)


def get_pending_upload_urls(provider_id: int) -> list[DiscoveredUrl]:
    """Return discovered URLs not yet uploaded to Open Profit."""
    with _read() as conn:
        rows = conn.execute(
            "SELECT * FROM discovered_urls WHERE provider_id = ? AND uploaded_at IS NULL ORDER BY id",
            (provider_id,),
        ).fetchall()
    return [_row_to_url(r) for r in rows]


def mark_urls_uploaded(url_ids: list[int]) -> None:
    """Mark a batch of URLs as uploaded to Open Profit."""
    if not url_ids:
        return
    now = _now_iso()
    placeholders = ",".join("?" for _ in url_ids)
    with _tx() as conn:
        conn.execute(
            f"UPDATE discovered_urls SET uploaded_at = ? WHERE id IN ({placeholders})",
            [now, *url_ids],
        )


def get_urls(provider_id: int, valid_only: bool = False, invalid_only: bool = False) -> list[DiscoveredUrl]:
    with _read() as conn:
        sql = "SELECT * FROM discovered_urls WHERE provider_id = ?"
        params: list = [provider_id]
        if valid_only:
            sql += " AND is_valid = 1"
        elif invalid_only:
            sql += " AND is_valid = 0"
        sql += " ORDER BY id"
        return [_row_to_url(r) for r in conn.execute(sql, params).fetchall()]


def get_url_counts(provider_id: int) -> dict:
    with _read() as conn:
        row = conn.execute("""
            SELECT
                COUNT(*)                           AS total,
                SUM(CASE WHEN is_valid = 1 THEN 1 ELSE 0 END) AS valid,
                SUM(CASE WHEN is_valid = 0 THEN 1 ELSE 0 END) AS invalid,
                SUM(CASE WHEN is_valid IS NULL THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN selected = 1 THEN 1 ELSE 0 END) AS selected
            FROM discovered_urls WHERE provider_id = ?
        """, (provider_id,)).fetchone()
        return {
            "total": row["total"] or 0,
            "valid": row["valid"] or 0,
            "invalid": row["invalid"] or 0,
            "pending": row["pending"] or 0,
            "selected": row["selected"] or 0,
        }


def get_all_url_counts() -> dict[int, dict]:
    """Return url counts for ALL providers in a single query. {provider_id: {total, valid, ...}}"""
    with _read() as conn:
        rows = conn.execute("""
            SELECT
                provider_id,
                COUNT(*)                                        AS total,
                SUM(CASE WHEN is_valid = 1 THEN 1 ELSE 0 END)  AS valid,
                SUM(CASE WHEN is_valid = 0 THEN 1 ELSE 0 END)  AS invalid,
                SUM(CASE WHEN is_valid IS NULL THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN selected = 1 THEN 1 ELSE 0 END)  AS selected
            FROM discovered_urls
            GROUP BY provider_id
        """).fetchall()
    result: dict[int, dict] = {}
    for r in rows:
        result[r["provider_id"]] = {
            "total": r["total"] or 0,
            "valid": r["valid"] or 0,
            "invalid": r["invalid"] or 0,
            "pending": r["pending"] or 0,
            "selected": r["selected"] or 0,
        }
    return result


def update_url_validity(url_id: int, is_valid: bool, error_msg: str = "", sample_json: str = "{}"):
    with _tx() as conn:
        conn.execute(
            "UPDATE discovered_urls SET is_valid = ?, error_msg = ?, sample_json = ? WHERE id = ?",
            (1 if is_valid else 0, error_msg, sample_json, url_id),
        )


def update_url_sample(url_id: int, sample_json: str):
    with _tx() as conn:
        conn.execute(
            "UPDATE discovered_urls SET sample_json = ? WHERE id = ?",
            (sample_json, url_id),
        )


def update_url_url(url_id: int, new_url: str):
    with _tx() as conn:
        conn.execute(
            "UPDATE discovered_urls SET url = ? WHERE id = ?",
            (new_url, url_id),
        )


def delete_url(url_id: int):
    with _tx() as conn:
        conn.execute("DELETE FROM discovered_urls WHERE id = ?", (url_id,))


def delete_urls_batch(url_ids: list[int]):
    if not url_ids:
        return
    placeholders = ",".join("?" for _ in url_ids)
    with _tx() as conn:
        conn.execute(f"DELETE FROM discovered_urls WHERE id IN ({placeholders})", url_ids)


def reset_url_validity(provider_id: int):
    with _tx() as conn:
        conn.execute(
            "UPDATE discovered_urls SET is_valid = NULL, error_msg = '', sample_json = '{}' WHERE provider_id = ?",
            (provider_id,),
        )


def reset_antibot_urls(provider_id: int) -> int:
    with _tx() as conn:
        cur = conn.execute(
            "UPDATE discovered_urls SET is_valid = NULL, error_msg = '', sample_json = '{}' "
            "WHERE provider_id = ? AND (error_msg LIKE '%CAPTCHA%' OR error_msg LIKE '%Anti-bot%' OR error_msg LIKE '%anti-bot%')",
            (provider_id,),
        )
        return cur.rowcount


# ── URL selection ────────────────────────────────────────────────────────────

def toggle_url_selected(url_id: int, selected: bool):
    with _tx() as conn:
        conn.execute(
            "UPDATE discovered_urls SET selected = ? WHERE id = ?",
            (1 if selected else 0, url_id),
        )


def set_urls_selected_batch(url_ids: list[int], selected: bool):
    if not url_ids:
        return
    placeholders = ",".join("?" for _ in url_ids)
    with _tx() as conn:
        conn.execute(
            f"UPDATE discovered_urls SET selected = ? WHERE id IN ({placeholders})",
            [1 if selected else 0] + url_ids,
        )


def select_all_urls(provider_id: int, selected: bool = True):
    with _tx() as conn:
        conn.execute(
            "UPDATE discovered_urls SET selected = ? WHERE provider_id = ?",
            (1 if selected else 0, provider_id),
        )


# ── Seed URLs (Plan categories) ─────────────────────────────────────────────

def replace_seed_urls(provider_id: int, categories: list[dict]) -> int:
    """Replace all persisted seed categories for a provider. Returns saved count."""
    now = _now_iso()
    rows: list[tuple[int, str, str, str]] = []
    seen: set[str] = set()

    for item in categories or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        title = str(item.get("title") or url).strip()
        rows.append((provider_id, url, title, now))

    with _tx() as conn:
        conn.execute("DELETE FROM seed_urls WHERE provider_id = ?", (provider_id,))
        if rows:
            conn.executemany(
                "INSERT INTO seed_urls (provider_id, url, title, created_at) VALUES (?, ?, ?, ?)",
                rows,
            )
    return len(rows)


def list_seed_urls(provider_id: int) -> list[dict]:
    with _read() as conn:
        rows = conn.execute(
            "SELECT url, title FROM seed_urls WHERE provider_id = ? ORDER BY id",
            (provider_id,),
        ).fetchall()
        return [{"url": r["url"], "title": r["title"] or r["url"]} for r in rows]


# ── App State ────────────────────────────────────────────────────────────────

def get_setting(key: str, default: str = "") -> str:
    with _read() as conn:
        row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_setting(key: str, value: str):
    with _tx() as conn:
        conn.execute(
            "INSERT INTO app_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = ?",
            (key, value, value),
        )


# ── Worker Logs ─────────────────────────────────────────────────────────────

# Log buffer: avoids one SQLite transaction per log line when multiple scrapers
# run concurrently.  Rows are flushed to disk every 2 s (background thread) or
# immediately when the buffer reaches 50 entries, whichever comes first.
_log_buffer: list[tuple] = []
_log_buffer_lock = threading.Lock()
_LOG_FLUSH_INTERVAL = 2.0   # seconds
_LOG_FLUSH_MAX = 50         # flush immediately when this many rows are buffered


def _flush_log_buffer() -> None:
    """Write buffered log rows to SQLite in a single transaction."""
    with _log_buffer_lock:
        rows = _log_buffer[:]
        _log_buffer.clear()
    if not rows:
        return
    try:
        with _tx() as conn:
            conn.executemany(
                "INSERT INTO worker_logs (provider_id, level, message, data_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                rows,
            )
    except Exception:
        pass


def _log_flush_daemon() -> None:
    while True:
        time.sleep(_LOG_FLUSH_INTERVAL)
        _flush_log_buffer()


threading.Thread(target=_log_flush_daemon, daemon=True, name="log-flush").start()


def add_worker_log(provider_id: int, level: str, message: str, data_json: str = "{}"):
    row = (
        provider_id,
        str(level or "info").lower(),
        str(message or ""),
        data_json or "{}",
        _now_iso(),
    )
    with _log_buffer_lock:
        _log_buffer.append(row)
        flush_now = len(_log_buffer) >= _LOG_FLUSH_MAX
    if flush_now:
        _flush_log_buffer()


def list_worker_logs(provider_id: Optional[int] = None, level: Optional[str] = None, limit: int = 500) -> list[dict]:
    _flush_log_buffer()
    with _read() as conn:
        sql = "SELECT * FROM worker_logs"
        clauses: list[str] = []
        params: list = []

        if provider_id is not None:
            clauses.append("provider_id = ?")
            params.append(provider_id)

        normalized_level = str(level or "").strip().lower()
        if normalized_level and normalized_level != "all":
            clauses.append("level = ?")
            params.append(normalized_level)

        if clauses:
            sql += " WHERE " + " AND ".join(clauses)

        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, int(limit or 500)))

        rows = conn.execute(sql, params).fetchall()
        return [
            {
                "id": row["id"],
                "provider_id": row["provider_id"],
                "level": row["level"],
                "message": row["message"],
                "data_json": row["data_json"],
                "created_at": row["created_at"],
            }
            for row in reversed(rows)
        ]


def clear_worker_logs(provider_id: Optional[int] = None):
    # Flush buffered rows first so the delete catches everything
    _flush_log_buffer()
    with _tx() as conn:
        if provider_id is None:
            conn.execute("DELETE FROM worker_logs")
        else:
            conn.execute("DELETE FROM worker_logs WHERE provider_id = ?", (provider_id,))


# ── Saved URLs (bookmark list) ───────────────────────────────────────────────

def add_saved_url(url: str, title: str = "", notes: str = "") -> bool:
    """Save a URL to the bookmarks list. Returns True if inserted, False if duplicate."""
    now = _now_iso()
    try:
        with _tx() as conn:
            conn.execute(
                "INSERT INTO saved_urls (url, title, notes, created_at) VALUES (?, ?, ?, ?)",
                (url.strip(), title.strip(), notes.strip(), now),
            )
        return True
    except sqlite3.IntegrityError:
        return False


def list_saved_urls() -> list[dict]:
    with _read() as conn:
        rows = conn.execute(
            "SELECT id, url, title, notes, created_at FROM saved_urls ORDER BY id DESC"
        ).fetchall()
    return [{"id": r["id"], "url": r["url"], "title": r["title"],
             "notes": r["notes"], "created_at": r["created_at"]} for r in rows]


def update_saved_url(saved_id: int, title: str | None = None, notes: str | None = None):
    parts, vals = [], []
    if title is not None:
        parts.append("title = ?"); vals.append(title.strip())
    if notes is not None:
        parts.append("notes = ?"); vals.append(notes.strip())
    if not parts:
        return
    vals.append(saved_id)
    with _tx() as conn:
        conn.execute(f"UPDATE saved_urls SET {', '.join(parts)} WHERE id = ?", vals)


def delete_saved_url(saved_id: int):
    with _tx() as conn:
        conn.execute("DELETE FROM saved_urls WHERE id = ?", (saved_id,))
