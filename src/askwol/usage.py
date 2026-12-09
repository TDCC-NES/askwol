"""Lightweight, privacy-friendly usage tracking.

Records validation events to a local SQLite database. No cookies, no JS,
no third-party services. IPs are hashed with a per-database secret so
they cannot be recovered from the stored data.

Configuration via environment variables:
- ASKWOL_USAGE_DB: path to the SQLite file (default: ``data/usage.db``).
- ASKWOL_USAGE_DISABLED: set to ``1`` to disable tracking entirely.
- ASKWOL_STATS_TOKEN: required to access the ``/stats`` endpoint.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_DB_PATH = Path(os.environ.get("ASKWOL_USAGE_DB", "data/usage.db"))
_DISABLED = os.environ.get("ASKWOL_USAGE_DISABLED") == "1"
_lock = threading.Lock()
_initialised = False
_ip_secret: str | None = None


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _init() -> None:
    """Create tables and load (or generate) the IP-hash secret."""
    global _initialised, _ip_secret
    if _initialised:
        return
    with _lock:
        if _initialised:
            return
        _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        with closing(_connect()) as conn, conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts           TEXT    NOT NULL,
                    kind         TEXT    NOT NULL,
                    source       TEXT,
                    status       TEXT,
                    duration_ms  INTEGER,
                    ip_hash      TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
                CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind);

                CREATE TABLE IF NOT EXISTS meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS validation_jobs (
                    request_id   TEXT PRIMARY KEY,
                    kind         TEXT NOT NULL,
                    source       TEXT,
                    started_at   TEXT NOT NULL,
                    phase        TEXT,
                    phase_at     TEXT,
                    finished_at  TEXT,
                    outcome      TEXT,
                    status       TEXT,
                    duration_ms  INTEGER
                );
                CREATE INDEX IF NOT EXISTS idx_validation_jobs_started ON validation_jobs(started_at);
                CREATE INDEX IF NOT EXISTS idx_validation_jobs_outcome ON validation_jobs(outcome);

                -- Live step progress, shared by every worker process (see askwol.progress).
                -- Keyed by a hash of (client, source); the raw values are never stored.
                CREATE TABLE IF NOT EXISTS progress_jobs (
                    key         TEXT PRIMARY KEY,
                    owner       TEXT NOT NULL,
                    steps       TEXT NOT NULL,
                    phase       TEXT,
                    done        INTEGER NOT NULL DEFAULT 0,
                    total       INTEGER NOT NULL DEFAULT 0,
                    item        TEXT NOT NULL DEFAULT '',
                    updated_at  REAL NOT NULL,
                    finished_at REAL
                );
                """
            )
            known = {row["name"] for row in conn.execute("PRAGMA table_info(progress_jobs)")}
            for column, kind in (
                ("done", "INTEGER NOT NULL DEFAULT 0"),
                ("total", "INTEGER NOT NULL DEFAULT 0"),
                ("item", "TEXT NOT NULL DEFAULT ''"),
            ):
                if column not in known:
                    conn.execute(f"ALTER TABLE progress_jobs ADD COLUMN {column} {kind}")
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'ip_secret'"
            ).fetchone()
            if row is None:
                _ip_secret = secrets.token_hex(32)
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES ('ip_secret', ?)",
                    (_ip_secret,),
                )
            else:
                _ip_secret = row["value"]
        _initialised = True


def _hash_ip(ip: str | None) -> str | None:
    if not ip or _ip_secret is None:
        return None
    digest = hashlib.sha256(f"{_ip_secret}:{ip}".encode()).hexdigest()
    return digest[:16]


def record(
    kind: str,
    *,
    source: str | None = None,
    status: str | None = None,
    duration_ms: int | None = None,
    ip: str | None = None,
) -> None:
    """Insert a usage event. Failures are swallowed - tracking must never break the app."""
    if _DISABLED:
        return
    try:
        _init()
        with closing(_connect()) as conn, conn:
            conn.execute(
                "INSERT INTO events(ts, kind, source, status, duration_ms, ip_hash) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    kind,
                    source,
                    status,
                    duration_ms,
                    _hash_ip(ip),
                ),
            )
    except Exception:
        # Never let tracking errors propagate.
        pass


def stats(
    days: int = 30,
    *,
    url_source_page: int = 1,
    url_source_page_size: int = 25,
    upload_source_page: int = 1,
    upload_source_page_size: int = 25,
) -> dict[str, Any]:
    """Return aggregated counts for the dashboard.

    `avg_duration_ms` is scoped to the last `days` days. `total_events`,
    `unique_visitors`, `by_day`, `url_sources`, and `upload_sources` are
    all-time (not just the recent window) so long-lived sources and older
    activity aren't hidden. Sources are split by `kind`: `url_sources` comes
    from `validate` events (the Ontology URL field / shareable GET link),
    `upload_sources` from `validate_upload`/`validate_api` (a file upload,
    via the web UI or the JSON API - the API only accepts uploads). Each is
    paginated independently (ranked by event count, descending) so the full
    list is reachable.
    """
    if _DISABLED:
        return {"disabled": True}
    _init()
    url_source_page = max(1, url_source_page)
    upload_source_page = max(1, upload_source_page)
    with closing(_connect()) as conn, conn:
        cutoff = f"-{int(days)} days"
        totals = conn.execute(
            "SELECT COUNT(*) AS n, COUNT(DISTINCT ip_hash) AS uniq FROM events"
        ).fetchone()

        by_day = conn.execute(
            "SELECT substr(ts, 1, 10) AS day, COUNT(*) AS n "
            "FROM events "
            "GROUP BY day ORDER BY day DESC"
        ).fetchall()

        url_source_total = conn.execute(
            "SELECT COUNT(*) AS n FROM (SELECT source FROM events "
            "WHERE source IS NOT NULL AND kind = 'validate' GROUP BY source)"
        ).fetchone()
        url_source_max = conn.execute(
            "SELECT COUNT(*) AS n FROM events "
            "WHERE source IS NOT NULL AND kind = 'validate' "
            "GROUP BY source ORDER BY n DESC LIMIT 1"
        ).fetchone()
        url_sources = conn.execute(
            "SELECT source, COUNT(*) AS n FROM events "
            "WHERE source IS NOT NULL AND kind = 'validate' "
            "GROUP BY source ORDER BY n DESC LIMIT ? OFFSET ?",
            (url_source_page_size, (url_source_page - 1) * url_source_page_size),
        ).fetchall()

        upload_source_total = conn.execute(
            "SELECT COUNT(*) AS n FROM (SELECT source FROM events "
            "WHERE source IS NOT NULL AND kind IN ('validate_upload', 'validate_api') GROUP BY source)"
        ).fetchone()
        upload_source_max = conn.execute(
            "SELECT COUNT(*) AS n FROM events "
            "WHERE source IS NOT NULL AND kind IN ('validate_upload', 'validate_api') "
            "GROUP BY source ORDER BY n DESC LIMIT 1"
        ).fetchone()
        upload_sources = conn.execute(
            "SELECT source, COUNT(*) AS n FROM events "
            "WHERE source IS NOT NULL AND kind IN ('validate_upload', 'validate_api') "
            "GROUP BY source ORDER BY n DESC LIMIT ? OFFSET ?",
            (upload_source_page_size, (upload_source_page - 1) * upload_source_page_size),
        ).fetchall()

        avg_duration = conn.execute(
            "SELECT AVG(duration_ms) AS ms FROM events "
            "WHERE ts >= datetime('now', ?) AND duration_ms IS NOT NULL",
            (cutoff,),
        ).fetchone()

    return {
        "days": days,
        "total_events": totals["n"] or 0,
        "unique_visitors": totals["uniq"] or 0,
        "avg_duration_ms": int(avg_duration["ms"]) if avg_duration["ms"] else None,
        "by_day": [dict(r) for r in by_day],
        "url_sources": [dict(r) for r in url_sources],
        "url_source_total": url_source_total["n"] or 0,
        "url_source_max": url_source_max["n"] if url_source_max else 0,
        "url_source_page": url_source_page,
        "url_source_page_size": url_source_page_size,
        "upload_sources": [dict(r) for r in upload_sources],
        "upload_source_total": upload_source_total["n"] or 0,
        "upload_source_max": upload_source_max["n"] if upload_source_max else 0,
        "upload_source_page": upload_source_page,
        "upload_source_page_size": upload_source_page_size,
    }


# Sentinel status value for "no status recorded" (a NULL status column),
# matching the display value usage.distinct_statuses() and web.py's
# _status_note()/_status_badge() already use for this same case.
STATUS_NONE = "(none)"


def _event_filter_clause(source: str | None, status: str | None) -> tuple[str, list[Any]]:
    """Build a WHERE clause + params for the optional source/status filters
    shared by events_count and all_events."""
    clauses = []
    params: list[Any] = []
    if source:
        clauses.append("source = ?")
        params.append(source)
    if status:
        if status == STATUS_NONE:
            clauses.append("status IS NULL")
        else:
            clauses.append("status = ?")
            params.append(status)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return where, params


def events_count(*, source: str | None = None, status: str | None = None) -> int:
    """Return the total number of usage events stored in the database,
    optionally filtered to a single source and/or status."""
    if _DISABLED:
        return 0
    _init()
    where, params = _event_filter_clause(source, status)
    with closing(_connect()) as conn, conn:
        row = conn.execute(f"SELECT COUNT(*) AS n FROM events{where}", params).fetchone()
    return int(row["n"]) if row else 0


def all_events(
    limit: int = 50, offset: int = 0, *, source: str | None = None, status: str | None = None
) -> list[dict[str, Any]]:
    """Return a page of usage events, newest first, optionally filtered to a
    single source and/or status."""
    if _DISABLED:
        return []
    _init()
    where, params = _event_filter_clause(source, status)
    with closing(_connect()) as conn, conn:
        rows = conn.execute(
            f"SELECT ts, kind, source, status, duration_ms, ip_hash FROM events{where} "
            "ORDER BY ts DESC LIMIT ? OFFSET ?",
            (*params, int(limit), int(offset)),
        ).fetchall()
    return [dict(row) for row in rows]


def distinct_sources(limit: int = 500) -> list[dict[str, Any]]:
    """Every distinct source with its all-time event count, ranked by count
    descending, for populating the All events source filter."""
    if _DISABLED:
        return []
    _init()
    with closing(_connect()) as conn, conn:
        rows = conn.execute(
            "SELECT source, COUNT(*) AS n FROM events "
            "WHERE source IS NOT NULL GROUP BY source ORDER BY n DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def distinct_statuses() -> list[dict[str, Any]]:
    """Every distinct status with its all-time event count, ranked by count
    descending, for populating the All events status filter."""
    if _DISABLED:
        return []
    _init()
    with closing(_connect()) as conn, conn:
        rows = conn.execute(
            "SELECT COALESCE(status, '(none)') AS status, COUNT(*) AS n "
            "FROM events GROUP BY status ORDER BY n DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def stats_token() -> str | None:
    return os.environ.get("ASKWOL_STATS_TOKEN") or None


def job_started(request_id: str, *, kind: str, source: str | None) -> None:
    """Record that an isolated validation job has started, before any work
    happens. Failures are swallowed - job tracking must never break the app."""
    if _DISABLED:
        return
    try:
        _init()
        with closing(_connect()) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO validation_jobs(request_id, kind, source, started_at, outcome) "
                "VALUES (?, ?, ?, ?, 'running')",
                (request_id, kind, source, datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
    except Exception:
        pass


def job_phase(request_id: str, phase: str) -> None:
    """Record a running job's current pipeline phase (parsing, checks, ...)."""
    if _DISABLED:
        return
    try:
        _init()
        with closing(_connect()) as conn, conn:
            conn.execute(
                "UPDATE validation_jobs SET phase = ?, phase_at = ? WHERE request_id = ?",
                (phase, datetime.now(timezone.utc).isoformat(timespec="seconds"), request_id),
            )
    except Exception:
        pass


def job_finished(request_id: str, *, outcome: str, status: str | None, duration_ms: int) -> None:
    """Record a job's outcome: one of 'ok', 'error', 'timeout', 'rejected', or
    'cancelled' (the client disconnected, so the job was stopped)."""
    if _DISABLED:
        return
    try:
        _init()
        with closing(_connect()) as conn, conn:
            conn.execute(
                "UPDATE validation_jobs SET finished_at = ?, outcome = ?, status = ?, duration_ms = ? "
                "WHERE request_id = ?",
                (
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    outcome, status, duration_ms, request_id,
                ),
            )
    except Exception:
        pass


def stuck_jobs(older_than_seconds: int = 600) -> list[dict[str, Any]]:
    """Jobs that started but never finished (still 'running' after the given
    age) - for identifying hangs after the fact, e.g. from a shell:
    ``python -c "from askwol import usage; print(usage.stuck_jobs())"``."""
    if _DISABLED:
        return []
    _init()
    with closing(_connect()) as conn, conn:
        rows = conn.execute(
            "SELECT request_id, kind, source, started_at, phase, phase_at FROM validation_jobs "
            "WHERE outcome = 'running' AND started_at < datetime('now', ?) "
            "ORDER BY started_at",
            (f"-{int(older_than_seconds)} seconds",),
        ).fetchall()
    return [dict(row) for row in rows]


# --- live step progress, shared between worker processes ---------------------
# Best-effort like the rest of this module: a database problem must never break
# a validation, it only means the progress display falls back to a plain
# busy indicator.


def progress_key(client_ip: str, source: str) -> str | None:
    """Opaque key for a (client, source) pair. Salted with the same per-database
    secret as the visitor hashes, so the raw IP and source name never reach the
    database. None when tracking is disabled."""
    if _DISABLED:
        return None
    try:
        _init()
    except Exception:  # noqa: BLE001 - tracking must never break the app
        return None
    return hashlib.sha256(f"{_ip_secret}:{client_ip}\n{source}".encode()).hexdigest()[:32]


def progress_put(key: str, owner: str, steps: str, phase: str, now: float) -> None:
    try:
        with closing(_connect()) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO progress_jobs"
                "(key, owner, steps, phase, done, total, item, updated_at, finished_at) "
                "VALUES (?, ?, ?, ?, 0, 0, '', ?, NULL)",
                (key, owner, steps, phase, now),
            )
    except Exception:  # noqa: BLE001
        pass


def progress_set_phase(key: str, owner: str, phase: str, now: float) -> None:
    try:
        with closing(_connect()) as conn, conn:
            conn.execute(
                "UPDATE progress_jobs SET phase = ?, done = 0, total = 0, item = '', "
                "updated_at = ? WHERE key = ? AND owner = ?",
                (phase, now, key, owner),
            )
    except Exception:  # noqa: BLE001
        pass


def progress_set_units(
    key: str, owner: str, done: int, total: int, item: str, now: float
) -> None:
    try:
        with closing(_connect()) as conn, conn:
            conn.execute(
                "UPDATE progress_jobs SET done = ?, total = ?, item = ?, updated_at = ? "
                "WHERE key = ? AND owner = ?",
                (done, total, item, now, key, owner),
            )
    except Exception:  # noqa: BLE001
        pass


def progress_finish(key: str, owner: str, now: float) -> None:
    try:
        with closing(_connect()) as conn, conn:
            conn.execute(
                "UPDATE progress_jobs SET finished_at = ? WHERE key = ? AND owner = ?",
                (now, key, owner),
            )
    except Exception:  # noqa: BLE001
        pass


def progress_drop(key: str, owner: str) -> None:
    """Remove a job, but only if it is still the one `owner` registered (a newer
    request for the same source may have replaced it)."""
    try:
        with closing(_connect()) as conn, conn:
            conn.execute("DELETE FROM progress_jobs WHERE key = ? AND owner = ?", (key, owner))
    except Exception:  # noqa: BLE001
        pass


def progress_get(key: str) -> dict[str, Any] | None:
    try:
        with closing(_connect()) as conn, conn:
            row = conn.execute(
                "SELECT steps, phase, done, total, item, finished_at "
                "FROM progress_jobs WHERE key = ?",
                (key,),
            ).fetchone()
    except Exception:  # noqa: BLE001
        return None
    return dict(row) if row else None


def progress_prune(finished_before: float, updated_before: float) -> None:
    """Drop jobs that finished long ago, and ones nobody has touched for ages
    (left behind by a process that died mid-validation)."""
    try:
        with closing(_connect()) as conn, conn:
            conn.execute(
                "DELETE FROM progress_jobs WHERE (finished_at IS NOT NULL AND finished_at < ?) "
                "OR updated_at < ?",
                (finished_before, updated_before),
            )
    except Exception:  # noqa: BLE001
        pass
