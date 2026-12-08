"""Disk cache for resolved namespaces and imports."""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import tempfile
import time
from pathlib import Path

from rdflib import Graph

from askwol.models import NamespaceCheck, Status
from askwol.result_cache import askwol_version, caching_enabled, env_number, touch

DEFAULT_TTL_SECONDS = 86400.0
DEFAULT_RETRY_TTL_SECONDS = 3600.0
DEFAULT_MAX_ENTRIES = 500
DEFAULT_MAX_BYTES = 4_000_000

_OFF_VALUES = {"0", "off", "false", "no"}

_logger = logging.getLogger(__name__)


def cache_dir() -> Path:
    """Directory where entries are written."""
    configured = os.environ.get("ASKWOL_RESOLUTION_CACHE_DIR")
    if configured:
        return Path(configured)
    return Path(os.environ.get("ASKWOL_CACHE_DIR", "data/cache")) / "resolutions"


def enabled() -> bool:
    """True unless turned off by ASKWOL_RESOLUTION_CACHE or ASKWOL_CACHE."""
    return (
        caching_enabled()
        and os.environ.get("ASKWOL_RESOLUTION_CACHE", "on").strip().lower() not in _OFF_VALUES
    )


def ttl_seconds() -> float:
    """How long successful resolution stays valid."""
    return env_number("ASKWOL_RESOLUTION_TTL", DEFAULT_TTL_SECONDS)


def retry_ttl_seconds() -> float:
    """How long failed resolution stays valid."""
    return env_number("ASKWOL_RESOLUTION_RETRY_TTL", DEFAULT_RETRY_TTL_SECONDS)


def max_entries() -> int:
    """How many entries to keep on disk."""
    return max(0, int(env_number("ASKWOL_RESOLUTION_MAX_ENTRIES", DEFAULT_MAX_ENTRIES)))


def max_bytes() -> int:
    """Largest graph kept, serialised as N-Triples."""
    return max(0, int(env_number("ASKWOL_RESOLUTION_MAX_BYTES", DEFAULT_MAX_BYTES)))


def _entry_path(uri: str) -> Path:
    return cache_dir() / f"{hashlib.sha256(uri.encode('utf-8')).hexdigest()}.json.gz"


def _expired(entry: dict) -> bool:
    try:
        stored = float(entry["ttl"] or 0.0)
    except (TypeError, ValueError):
        stored = 0.0
    limits = [limit for limit in (ttl_seconds(), stored) if limit > 0]
    return bool(limits) and time.time() - float(entry["stored_at"]) > min(limits)


def load(uri: str) -> tuple[NamespaceCheck, Graph | None] | None:
    """Resolution and graph last kept for this IRI."""
    if not enabled():
        return None
    path = _entry_path(uri)
    try:
        entry = json.loads(gzip.decompress(path.read_bytes()).decode("utf-8"))
        if entry["uri"] != uri or entry["version"] != askwol_version() or _expired(entry):
            return None
        resolution = NamespaceCheck.model_validate(entry["resolution"])
        graph = None
        if entry.get("graph") is not None:
            graph = Graph()
            graph.parse(data=entry["graph"], format="nt")
    except FileNotFoundError:
        return None
    except Exception as exc:  # noqa: BLE001
        _logger.warning("Ignoring cached resolution of %s: %s", uri, exc)
        return None
    touch(path)
    return resolution, graph


def store(uri: str, resolution: NamespaceCheck, graph: Graph | None = None) -> None:
    """Keep this resolution, unless it was skipped or graph is over max_bytes()."""
    if not enabled() or resolution.status == Status.SKIP:
        return
    serialised: str | None = None
    if graph is not None:
        try:
            serialised = graph.serialize(format="nt")
        except Exception as exc:  # noqa: BLE001
            _logger.warning("Could not cache resolution of %s: %s", uri, exc)
            return
        if len(serialised.encode("utf-8")) > max_bytes():
            try:
                _entry_path(uri).unlink(missing_ok=True)
            except OSError:
                pass
            return
    entry = {
        "uri": uri,
        "version": askwol_version(),
        "stored_at": time.time(),
        "ttl": retry_ttl_seconds() if resolution.status == Status.FAIL else ttl_seconds(),
        "resolution": resolution.model_dump(mode="json"),
        "graph": serialised,
    }
    path = _entry_path(uri)
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "wb", dir=path.parent, prefix=f"{path.stem}.", suffix=".tmp", delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(gzip.compress(json.dumps(entry).encode("utf-8")))
        tmp_path.replace(path)
        tmp_path = None
    except (OSError, ValueError) as exc:
        _logger.warning("Could not cache resolution of %s: %s", uri, exc)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    _prune()


def _prune() -> None:
    """Keep directory within max_entries()."""
    limit = max_entries()
    try:
        entries = []
        for item in cache_dir().glob("*.json.gz"):
            try:
                entries.append((item.stat().st_mtime, item))
            except FileNotFoundError:
                continue
        entries.sort()
        for _, stale in entries[: max(0, len(entries) - limit)]:
            stale.unlink(missing_ok=True)
    except OSError as exc:
        _logger.warning("Could not prune resolution cache: %s", exc)


def clear() -> int:
    """Remove every entry."""
    removed = 0
    try:
        for entry in cache_dir().glob("*.json.gz"):
            entry.unlink(missing_ok=True)
            removed += 1
    except OSError as exc:
        _logger.warning("Could not clear resolution cache: %s", exc)
    return removed
