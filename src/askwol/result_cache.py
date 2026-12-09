"""Disk cache for ontology reports."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import tempfile
import time
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import NamedTuple

DEFAULT_TTL_SECONDS = 24 * 60 * 60
DEFAULT_EXAMPLE_TTL_SECONDS = 28 * 24 * 60 * 60
DEFAULT_RETRY_TTL_SECONDS = 3600.0
DEFAULT_UPLOAD_TTL_SECONDS = 3600.0
DEFAULT_MAX_ENTRIES = 200
REPORT_CACHE_HEADER = "X-AskWol-Report-Cache"

_OFF_VALUES = {"0", "off", "false", "no"}

_logger = logging.getLogger(__name__)


def cache_dir() -> Path:
    """Directory where entries are written."""
    return Path(os.environ.get("ASKWOL_CACHE_DIR", "data/cache"))


def env_number(name: str, default: float) -> float:
    """Read `name` as float, or return `default`."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        _logger.warning("%s is not a number: %r", name, raw)
        return default
    if not math.isfinite(value):
        _logger.warning("%s is not a finite number: %r", name, raw)
        return default
    return value


def env_positive_number(name: str, default: float) -> float:
    """Read `name` as float above zero."""
    value = env_number(name, default)
    if value <= 0:
        _logger.warning("%s is not above zero: %r", name, os.environ.get(name))
        return default
    return value


def touch(path: Path) -> None:
    """Record this entry as just used."""
    try:
        os.utime(path, None)
    except OSError:
        pass


def ttl_seconds(default: float = DEFAULT_TTL_SECONDS) -> float:
    """How long any entry stays valid."""
    return env_number("ASKWOL_CACHE_TTL", default)


def retry_ttl_seconds() -> float:
    """How long failed-fetch report stays valid."""
    return env_number("ASKWOL_CACHE_RETRY_TTL", DEFAULT_RETRY_TTL_SECONDS)


def upload_ttl_seconds() -> float:
    """How long file report stays valid."""
    return env_number("ASKWOL_CACHE_UPLOAD_TTL", DEFAULT_UPLOAD_TTL_SECONDS)


def max_entries() -> int:
    """How many entries to keep on disk."""
    return max(0, int(env_number("ASKWOL_CACHE_MAX_ENTRIES", DEFAULT_MAX_ENTRIES)))


def caching_enabled() -> bool:
    """True unless turned off by ASKWOL_CACHE."""
    return os.environ.get("ASKWOL_CACHE", "on").strip().lower() not in _OFF_VALUES


def uploads_cached() -> bool:
    """True if reports are cached using ASKWOL_CACHE_UPLOADS."""
    return (
        caching_enabled()
        and os.environ.get("ASKWOL_CACHE_UPLOADS", "off").strip().lower() not in _OFF_VALUES
    )


def digest(content: bytes) -> str:
    """SHA-256 hash of document."""
    return hashlib.sha256(content).hexdigest()


def upload_key(
    filename: str,
    content_digest: str,
    *,
    base_uri: str | None = None,
    input_format: str | None = None,
) -> str:
    """Cache key of file report: checksum, file name, base URI, format."""
    return "upload:" + json.dumps([content_digest, input_format or "", base_uri or "", filename])


def askwol_version() -> str:
    """Running version."""
    try:
        return version("askwol")
    except PackageNotFoundError:
        return "unknown"


@lru_cache(maxsize=1)
def code_signature() -> str:
    """Hash of installed askwol package."""
    package = Path(__file__).resolve().parent
    files = sorted(
        path for path in package.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    )
    digest = hashlib.sha256()
    try:
        for path in files:
            digest.update(str(path.relative_to(package)).encode("utf-8"))
            digest.update(path.read_bytes())
    except OSError as exc:
        _logger.warning("Could not read askwol package files: %s", exc)
        return askwol_version()
    return digest.hexdigest()[:16]


def _entry_path(key: str) -> Path:
    return cache_dir() / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()}.json"


def _number_in(entry: dict, field: str) -> float:
    try:
        return float(entry.get(field) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _string_in(entry: dict[str, object], field: str) -> str | None:
    value = entry.get(field)
    return value if isinstance(value, str) else None


class Cached(NamedTuple):
    """Report from the cache with the validators that fetched it."""

    html: str
    stored_at: float
    content_digest: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    final_url: str | None = None
    rdf_format: str | None = None

    def matches_source(self, content_digest: str, final_url: str, rdf_format: str) -> bool:
        return (self.content_digest, self.final_url, self.rdf_format) == (
            content_digest, final_url, rdf_format,
        )


def _cached_entry(entry: dict, html: str, stored_at: float) -> Cached:
    return Cached(
        html, stored_at, _string_in(entry, "content_digest"),
        _string_in(entry, "etag"), _string_in(entry, "last_modified"),
        _string_in(entry, "final_url"), _string_in(entry, "rdf_format"),
    )


def load(
    key: str, *, content_digest: str, root_path: str, default_ttl: float = DEFAULT_TTL_SECONDS,
) -> Cached | None:
    """Cached report for these bytes."""
    return _load(key, content_digest=content_digest, root_path=root_path, ttl=ttl_seconds(default_ttl))


def load_example(
    key: str, *, root_path: str, content_digest: str | None = None,
) -> Cached | None:
    """Fresh example report from the cache, without fetching the source."""
    return _load(
        key, content_digest=content_digest, root_path=root_path,
        ttl=env_number("ASKWOL_CACHE_TTL", DEFAULT_EXAMPLE_TTL_SECONDS),
    )


def _load(
    key: str, *, content_digest: str | None, root_path: str, ttl: float,
) -> Cached | None:
    if not caching_enabled():
        return None
    path = _entry_path(key)
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
        if (
            entry["key"] != key
            or (content_digest is not None and entry["content_digest"] != content_digest)
            or entry["version"] != askwol_version()
            or entry.get("code") != code_signature()
            or entry["root_path"] != root_path
        ):
            return None
        stored_at = float(entry["stored_at"])
        limits = [limit for limit in (ttl, _number_in(entry, "ttl")) if limit > 0]
        if not math.isfinite(stored_at) or (limits and time.time() - stored_at > min(limits)):
            return None
        html = entry["html"]
    except (OSError, ValueError, TypeError, KeyError):
        return None
    if not isinstance(html, str) or not html:
        return None
    touch(path)
    return _cached_entry(entry, html, stored_at)


def load_stale(key: str, *, root_path: str) -> Cached | None:
    """Newest entry for this source."""
    if not caching_enabled():
        return None
    try:
        entry = json.loads(_entry_path(key).read_text(encoding="utf-8"))
        if (
            entry["key"] != key
            or entry["root_path"] != root_path
            or entry["version"] != askwol_version()
            or entry.get("code") != code_signature()
        ):
            return None
        html = entry["html"]
        stored_at = float(entry.get("stored_at") or 0.0)
    except (OSError, ValueError, TypeError, KeyError):
        return None
    if not isinstance(html, str) or not html:
        return None
    return _cached_entry(entry, html, stored_at)


def store(
    key: str, html: str, *, content_digest: str, root_path: str, ttl: float | None = None,
    etag: str | None = None, last_modified: str | None = None,
    final_url: str | None = None, rdf_format: str | None = None,
) -> bool:
    """Store the report and report whether it was kept."""
    if not caching_enabled():
        return False
    path = _entry_path(key)
    entry = {
        "key": key,
        "content_digest": content_digest,
        "version": askwol_version(),
        "code": code_signature(),
        "root_path": root_path,
        "stored_at": time.time(),
        "ttl": float(ttl) if ttl and ttl > 0 else 0.0,
        "etag": etag,
        "last_modified": last_modified,
        "final_url": final_url,
        "rdf_format": rdf_format,
        "html": html,
    }
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, prefix=f"{path.stem}.", suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(entry, handle)
        tmp_path.replace(path)
        tmp_path = None
        _prune()
        return path.is_file()
    except (OSError, ValueError) as exc:
        _logger.warning("Could not cache report for %s: %s", key, exc)
        return False
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _prune() -> None:
    """Keep directory within max_entries()."""
    limit = max_entries()
    try:
        entries = []
        for item in cache_dir().glob("*.json"):
            try:
                entries.append((item.stat().st_mtime, item))
            except FileNotFoundError:
                continue
        entries.sort()
        for _, stale in entries[: max(0, len(entries) - limit)]:
            stale.unlink(missing_ok=True)
    except OSError as exc:
        _logger.warning("Could not prune report cache: %s", exc)


def clear() -> int:
    """Remove every entry."""
    removed = 0
    try:
        for entry in cache_dir().glob("*.json"):
            entry.unlink(missing_ok=True)
            removed += 1
    except OSError as exc:
        _logger.warning("Could not clear report cache: %s", exc)
    return removed
