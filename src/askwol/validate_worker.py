"""Isolated validation worker, run as ``python -m askwol.validate_worker``.

Spawned as a fresh OS process per validation job by the web app (see
``web.py``'s ``run_isolated_validation``), so a slow or hung validation can
be killed outright without affecting any other concurrent request. Prints
one JSON result object to stdout when done; emits one JSON phase-update line
per pipeline stage to stderr as it progresses, so the parent process can log
what a job was doing even if it never finishes.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import resource
import sys
from contextlib import suppress
from pathlib import Path

from askwol.cache import OntologyCache
from askwol.pipeline import run_full_validation
from askwol.validation_runner import MAX_CONCURRENT_VALIDATIONS, OUT_OF_MEMORY_EXIT

DEFAULT_MEMORY_BYTES = 2 * 1024 * 1024 * 1024
CONTAINER_MEMORY_SHARE = 0.8


def _container_memory_limit() -> int:
    """The tightest readable memory limit for this process's cgroup."""
    unified = Path("/sys/fs/cgroup"), "memory.max"
    legacy = Path("/sys/fs/cgroup/memory"), "memory.limit_in_bytes"
    candidates = {mount / filename for mount, filename in (unified, legacy)}
    with suppress(OSError):
        for line in Path("/proc/self/cgroup").read_text(encoding="utf-8").splitlines():
            parts = line.split(":", 2)
            if len(parts) != 3:
                continue
            _ident, controllers, group = parts
            if not controllers:
                mount, filename = unified
            elif "memory" in controllers.split(","):
                mount, filename = legacy
            else:
                continue

            group_path = mount / group.lstrip("/")
            for directory in (group_path, *group_path.parents):
                if directory == mount:
                    break
                candidates.add(directory / filename)

    limits: list[int] = []
    for path in candidates:
        try:
            raw = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if not raw or raw == "max":
            continue
        try:
            limit = int(raw)
        except ValueError:
            continue
        if 0 < limit < 1 << 50:
            limits.append(limit)
    return min(limits, default=0)


def _memory_ceiling() -> int:
    """How much memory one validation may allocate."""
    override = (os.environ.get("ASKWOL_WORKER_MEMORY_MB") or "").strip()
    if override:
        with suppress(ValueError, OverflowError):
            megabytes = float(override)
            if math.isfinite(megabytes):
                return int(megabytes * 1024 * 1024)
    limit = _container_memory_limit()
    if not limit:
        return DEFAULT_MEMORY_BYTES
    return int(limit * CONTAINER_MEMORY_SHARE / max(1, MAX_CONCURRENT_VALIDATIONS))


def _limit_memory() -> None:
    """Cap this process's allocations with RLIMIT_DATA (enforced only on Linux)."""
    if not sys.platform.startswith("linux"):
        return
    ceiling = _memory_ceiling()
    if ceiling <= 0:
        return
    _soft, hard = resource.getrlimit(resource.RLIMIT_DATA)
    if hard != resource.RLIM_INFINITY:
        ceiling = min(ceiling, hard)
    with suppress(OSError, ValueError):
        resource.setrlimit(resource.RLIMIT_DATA, (ceiling, hard))


def _emit_phase(phase: str) -> None:
    sys.stderr.write(json.dumps({"phase": phase}) + "\n")
    sys.stderr.flush()


def _emit_units(done: int, total: int, item: str = "") -> None:
    sys.stderr.write(json.dumps({"units": [done, total], "item": item}) + "\n")
    sys.stderr.flush()


async def _run(args: argparse.Namespace) -> dict:
    report, mermaid = await run_full_validation(
        args.file,
        display_name=args.display_name,
        base_uri=args.base_uri,
        skip_resolution=args.skip_resolution,
        cache=OntologyCache(persist=True),
        phase=_emit_phase,
        units=_emit_units,
    )
    return {"report": report.model_dump(mode="json"), "mermaid": mermaid}


def main() -> None:
    parser = argparse.ArgumentParser(description="Run one isolated ontology validation.")
    parser.add_argument("file", help="Path to the ontology file to validate.")
    parser.add_argument("--display-name", default=None, help="Name shown in the report (e.g. original URL or filename).")
    parser.add_argument("--base-uri", default=None, help="Published URI, for resolving relative IRIs.")
    parser.add_argument("--skip-resolution", action="store_true", help="Skip namespace/import HTTP resolution.")
    args = parser.parse_args()

    _limit_memory()
    try:
        result = asyncio.run(_run(args))
        sys.stdout.write(json.dumps(result))
        sys.stdout.flush()
    except MemoryError:
        sys.stderr.write('{"error": "out_of_memory"}\n')
        sys.stderr.flush()
        sys.exit(OUT_OF_MEMORY_EXIT)


if __name__ == "__main__":
    main()
