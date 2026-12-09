"""Live step progress of running validations, for the browser's progress bar.

A validation is one long HTTP request that ends in the report page itself, so
the browser cannot learn about progress from that response. Instead the form
page keeps running while the request is pending and polls
``GET /validate/progress`` for the current step.

Jobs are looked up by (client IP, source name) rather than by a token: a token
would have to travel through the POST -> 303 -> GET redirect and end up in the
shareable result URL (or in a cookie, which askwol avoids). The cost is that
two people behind one IP validating the very same source at the same moment
share a progress display, which is harmless.

State is kept in two places. Each process holds the jobs it is running in memory
(the fast path, and all there is when usage tracking is disabled), and every
change is also written to the shared SQLite usage database, so a poll that is
answered by a different worker process than the one running the job still finds
it. The database copy is keyed by a hash, never by the raw IP or source. All of
it is best-effort: if a job cannot be found, the page simply falls back to a
plain busy indicator.
"""

from __future__ import annotations

import contextlib
import contextvars
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass

from askwol import usage

# The steps the pipeline reports, in order (see pipeline.run_full_validation).
# A URL submission has an extra first step: fetching the ontology.
_PIPELINE_STEPS = ("parsing", "imports", "checks", "reasoner", "namespaces")
UPLOAD_FLOW = _PIPELINE_STEPS
URL_FLOW = ("fetching", *_PIPELINE_STEPS)

LABELS = {
    "fetching": "Fetching the ontology",
    "parsing": "Reading and parsing the ontology",
    "imports": "Resolving the declared imports",
    "checks": "Running the ontology checks",
    "reasoner": "Running the reasoner checks",
    "namespaces": "Checking namespaces and external terms",
}

UNIT_WRITE_INTERVAL = 0.25
MAX_ITEM_LENGTH = 80

# A finished job stays visible briefly so a poll that lands while the report
# is still being sent reads "finishing" instead of "no such job".
FINISHED_TTL_SECONDS = 5.0
# A job nobody has updated for this long was left behind by a process that died.
STALE_JOB_SECONDS = 3600.0
MAX_JOBS = 1000
MAX_SOURCE_LENGTH = 2048


@dataclass(eq=False)
class Job:
    key: tuple[str, str]
    steps: tuple[str, ...]
    phase: str | None
    done: int = 0
    total: int = 0
    item: str = ""
    units_written_at: float = 0.0
    finished_at: float | None = None
    owner: str = ""  # identifies this request's row in the shared store
    store_key: str | None = None  # hashed key of that row, None if there is no store


_lock = threading.Lock()
_latest: dict[tuple[str, str], Job] = {}

# The job the current request is working on. A ContextVar (not a parameter) so
# run_isolated_validation and its phase-reader task can report progress without
# their signatures knowing about it.
current: contextvars.ContextVar[Job | None] = contextvars.ContextVar("askwol_progress_job", default=None)


def _key(client_ip: str | None, source: str | None) -> tuple[str, str] | None:
    source = (source or "").strip()[:MAX_SOURCE_LENGTH]
    if not client_ip or not source:
        return None
    return client_ip, source


def _prune(now: float) -> None:
    expired = [k for k, j in _latest.items() if j.finished_at is not None and now - j.finished_at > FINISHED_TTL_SECONDS]
    for k in expired:
        del _latest[k]
    while len(_latest) > MAX_JOBS:
        del _latest[next(iter(_latest))]


@contextlib.contextmanager
def track(client_ip: str | None, source: str | None, *, steps: tuple[str, ...]) -> Iterator[Job | None]:
    """Track one validation request for its whole lifetime. Yields None (and
    tracks nothing) when there is no client IP or source to look it up by."""
    key = _key(client_ip, source)
    if key is None:
        yield None
        return
    job = Job(key=key, steps=steps, phase=steps[0], owner=uuid.uuid4().hex)
    with _lock:
        _prune(time.monotonic())
        _latest[key] = job
    job.store_key = usage.progress_key(*key)
    if job.store_key:
        now = time.time()
        usage.progress_prune(now - 2 * FINISHED_TTL_SECONDS, now - STALE_JOB_SECONDS)
        usage.progress_put(job.store_key, job.owner, ",".join(steps), steps[0], now)
    token = current.set(job)
    try:
        yield job
    except BaseException:
        # Cancelled, abandoned or failed: no report is on its way. Drop the job
        # instead of leaving a "finishing" entry that a quick re-submit of the
        # same source would pick up.
        with _lock:
            if _latest.get(key) is job:
                del _latest[key]
        if job.store_key:
            usage.progress_drop(job.store_key, job.owner)
        raise
    finally:
        current.reset(token)
        job.finished_at = time.monotonic()
        if job.store_key:
            usage.progress_finish(job.store_key, job.owner, time.time())


def report(phase: str) -> None:
    """Report that the current request's job entered `phase`. Phases outside
    the job's steps (such as the worker's final "done") are ignored."""
    job = current.get()
    if job is not None and phase in job.steps:
        job.phase = phase
        job.done = 0
        job.total = 0
        job.item = ""
        job.units_written_at = 0.0
        if job.store_key:
            usage.progress_set_phase(job.store_key, job.owner, phase, time.time())


def report_units(done: int, total: int, item: str = "") -> None:
    """Record how far the current step has got, writing to the shared store at intervals."""
    job = current.get()
    if job is None or total <= 0:
        return
    job.total = total
    job.done = max(0, min(done, total))
    job.item = item[:MAX_ITEM_LENGTH]
    if not job.store_key:
        return
    now = time.monotonic()
    if (
        job.units_written_at == 0.0
        or job.done >= job.total
        or now - job.units_written_at >= UNIT_WRITE_INTERVAL
    ):
        job.units_written_at = now
        usage.progress_set_units(
            job.store_key, job.owner, job.done, job.total, job.item, time.time()
        )


def report_queued(position: int, *, job: Job | None = None) -> None:
    """Report a job's position in the validation queue."""
    target = current.get() if job is None else job
    if target is None or position < 1:
        return
    phase = f"queued:{position}"
    if target.phase == phase:
        return
    target.phase = phase
    if target.store_key:
        usage.progress_set_phase(target.store_key, target.owner, phase, time.time())


def _queued_position(phase: str | None) -> int | None:
    if not phase or not phase.startswith("queued:"):
        return None
    try:
        position = int(phase.split(":", 1)[1])
    except ValueError:
        return None
    return position if position >= 1 else None


def _describe(
    steps: tuple[str, ...],
    phase: str | None,
    finished: bool,
    done: int = 0,
    total: int = 0,
    item: str = "",
) -> dict[str, object]:
    if finished:
        return {"state": "finishing", "steps": len(steps)}
    position = _queued_position(phase)
    if position is not None:
        return {
            "state": "queued",
            "position": position,
            "steps": len(steps),
            "label": f"Queued (position {position}): waiting for a free validation slot",
        }
    step = steps.index(phase) + 1 if phase in steps else 1
    snapshot: dict[str, object] = {
        "state": "running", "step": step, "steps": len(steps),
        "label": LABELS.get(steps[step - 1], ""),
    }
    if total > 0:
        snapshot["done"] = done
        snapshot["total"] = total
        if item:
            snapshot["item"] = item
    return snapshot


def snapshot(client_ip: str | None, source: str | None) -> dict[str, object]:
    """What the browser's poll gets back for its (IP, source) job. Asks this
    process first; if it isn't running that job, asks the shared store, since
    another worker process may be."""
    key = _key(client_ip, source)
    if key is None:
        return {"state": "waiting"}
    with _lock:
        _prune(time.monotonic())
        job = _latest.get(key)
    if job is not None:
        return _describe(
            job.steps, job.phase, job.finished_at is not None, job.done, job.total, job.item,
        )

    store_key = usage.progress_key(*key)
    row = usage.progress_get(store_key) if store_key else None
    if row is None:
        return {"state": "waiting"}
    finished_at = row["finished_at"]
    if finished_at is not None and time.time() - finished_at > FINISHED_TTL_SECONDS:
        return {"state": "waiting"}
    return _describe(
        tuple(row["steps"].split(",")), row["phase"], finished_at is not None,
        row["done"] or 0, row["total"] or 0, row["item"] or "",
    )
