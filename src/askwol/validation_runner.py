"""Isolated validation jobs, concurrency limits, and cancellation cleanup."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

from starlette.requests import Request

from askwol import progress, usage
from askwol.models import ValidationReport

logger = logging.getLogger(__name__)

# Isolated validation. Each job parses and checks the ontology in its own OS
# process (validate_worker.py), never inline in this event loop, so a slow
# or hung ontology can be killed outright without blocking /health or any
# other concurrent request. Both /validate and /api/validate call
# run_isolated_validation() below - the one place this is implemented.
VALIDATION_TIMEOUT = float(os.environ.get("ASKWOL_VALIDATION_TIMEOUT", "300"))
MAX_CONCURRENT_VALIDATIONS = int(os.environ.get("ASKWOL_MAX_CONCURRENT_VALIDATIONS", "2"))
MAX_QUEUED_VALIDATIONS = int(os.environ.get("ASKWOL_MAX_QUEUED_VALIDATIONS", "2"))
QUEUE_WAIT_SECONDS = float(os.environ.get("ASKWOL_QUEUE_WAIT", "30"))

# The command used to spawn the worker, as a plain module-level list rather
# than hardcoded inline, so tests can monkeypatch it to a small fake process
# to exercise timeout/kill/concurrency behaviour without a real slow ontology.
WORKER_CMD: list[str] = [sys.executable, "-m", "askwol.validate_worker"]


@dataclass(eq=False)
class _QueuedJob:
    future: asyncio.Future[None]
    progress_job: progress.Job | None


_validation_slots_in_use = 0
_validation_queue: deque[_QueuedJob] = deque()
_pending_downloads = 0

BUSY_MESSAGE = "Wol is busy validating other ontologies right now. Please try again in a few minutes."
TIMEOUT_MESSAGE = "This ontology took too long to validate. Please try a smaller file, or try again later."
ERROR_MESSAGE = "Something went wrong while validating this ontology. Please try again."
MEMORY_MESSAGE = (
    "This ontology needs more memory than currently available. "
    "Please try a smaller file or split it into multiple parts."
)

OUT_OF_MEMORY_EXIT = 3


class ValidationBusyError(Exception):
    """Raised when the validation queue is full or a queued wait times out."""


class ValidationTimeoutError(Exception):
    """Raised when a validation job exceeds VALIDATION_TIMEOUT."""


class ValidationMemoryError(Exception):
    """Raised when a job ran out of the memory it was allowed."""


class ValidationExecutionError(Exception):
    """Raised when a worker cannot produce a valid validation result."""


class ClientDisconnectedError(Exception):
    """Raised when the client closes the connection while its request is still
    being worked on, so there is nobody left to send a response to."""


def _refresh_queue_positions() -> None:
    """Update every queued request's position in the progress display."""
    position = 0
    for entry in _validation_queue:
        if entry.future.done():
            continue
        position += 1
        if entry.progress_job is not None:
            progress.report_queued(position, job=entry.progress_job)


def _cancel_waiter(entry: _QueuedJob) -> None:
    """Drop a waiter that timed out or was cancelled, passing on its slot."""
    if entry.future.done() and not entry.future.cancelled():
        _release_validation_slot()
        return
    if not entry.future.done():
        entry.future.cancel()
    try:
        _validation_queue.remove(entry)
    except ValueError:
        pass
    _refresh_queue_positions()


def _available_validation_capacity() -> int:
    """Free validation slots plus open queue spots."""
    if MAX_CONCURRENT_VALIDATIONS <= 0:
        return 0
    free_slots = max(0, MAX_CONCURRENT_VALIDATIONS - _validation_slots_in_use)
    effective_queue = 0 if QUEUE_WAIT_SECONDS <= 0 else max(0, MAX_QUEUED_VALIDATIONS)
    free_queue = max(0, effective_queue - len(_validation_queue))
    return free_slots + free_queue


@contextlib.contextmanager
def admit_validation_download(*, kind: str, source: str) -> Iterator[None]:
    """Reserve download admission against free slots and open queue spots."""
    global _pending_downloads
    if _pending_downloads >= _available_validation_capacity():
        request_id = uuid.uuid4().hex[:12]
        usage.job_started(request_id, kind=kind, source=source)
        usage.job_finished(request_id, outcome="rejected", status="503", duration_ms=0)
        raise ValidationBusyError()
    _pending_downloads += 1
    try:
        yield
    finally:
        _pending_downloads = max(0, _pending_downloads - 1)


async def _acquire_validation_slot() -> None:
    """Claim one validation slot, waiting in FIFO order while all slots are busy."""
    global _validation_slots_in_use
    if _validation_slots_in_use < MAX_CONCURRENT_VALIDATIONS and not _validation_queue:
        _validation_slots_in_use += 1
        return

    max_queued = max(0, MAX_QUEUED_VALIDATIONS)
    wait_seconds = max(0.0, QUEUE_WAIT_SECONDS)
    if MAX_CONCURRENT_VALIDATIONS <= 0 or max_queued == 0 or wait_seconds == 0.0 or len(_validation_queue) >= max_queued:
        raise ValidationBusyError()

    entry = _QueuedJob(
        future=asyncio.get_running_loop().create_future(),
        progress_job=progress.current.get(),
    )
    _validation_queue.append(entry)
    _refresh_queue_positions()
    try:
        # A cancelled waiter may already have the slot and must pass it on.
        done, _ = await asyncio.wait((entry.future,), timeout=wait_seconds)
    except asyncio.CancelledError:
        _cancel_waiter(entry)
        raise
    if not done:
        _cancel_waiter(entry)
        raise ValidationBusyError()


def _release_validation_slot() -> None:
    """Release a validation slot, handing it directly to the oldest live waiter."""
    global _validation_slots_in_use
    while _validation_queue:
        entry = _validation_queue.popleft()
        if not entry.future.done():
            if _validation_slots_in_use <= MAX_CONCURRENT_VALIDATIONS:
                entry.future.set_result(None)
                _refresh_queue_positions()
                return
            _validation_queue.appendleft(entry)
            break
    _validation_slots_in_use = max(0, _validation_slots_in_use - 1)
    _refresh_queue_positions()


@contextlib.asynccontextmanager
async def _validation_slot(*, kind: str, source: str) -> AsyncIterator[None]:
    """Hold one validation slot for the block."""
    queue_started = time.perf_counter()
    try:
        await _acquire_validation_slot()
    except ValidationBusyError:
        request_id = uuid.uuid4().hex[:12]
        usage.job_started(request_id, kind=kind, source=source)
        usage.job_finished(
            request_id, outcome="rejected", status="503",
            duration_ms=int((time.perf_counter() - queue_started) * 1000),
        )
        raise
    except asyncio.CancelledError:
        request_id = uuid.uuid4().hex[:12]
        usage.job_started(request_id, kind=kind, source=source)
        usage.job_finished(
            request_id, outcome="cancelled", status="499",
            duration_ms=int((time.perf_counter() - queue_started) * 1000),
        )
        raise

    try:
        yield
    finally:
        _release_validation_slot()


async def _drain_phase_updates(request_id: str, stream: asyncio.StreamReader) -> str:
    """Read phase-update lines from the worker's stderr as it runs, logging
    each one so a job that never finishes still shows its last known phase."""
    diagnostics: deque[str] = deque(maxlen=20)
    async for raw_line in stream:
        try:
            data = json.loads(raw_line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            diagnostics.append(raw_line.decode("utf-8", errors="replace").rstrip()[:1000])
            continue
        if not isinstance(data, dict):
            continue
        phase = data.get("phase")
        if isinstance(phase, str) and phase:
            usage.job_phase(request_id, phase)
            progress.report(phase)
        counted = data.get("units")
        if (
            isinstance(counted, list)
            and len(counted) == 2
            and all(isinstance(n, int) and not isinstance(n, bool) for n in counted)
        ):
            item = data.get("item")
            progress.report_units(counted[0], counted[1], item if isinstance(item, str) else "")
    return "\n".join(diagnostics)


async def _stop_process(proc: asyncio.subprocess.Process) -> None:
    """Stop a worker process: ask it to exit, kill it if it won't, and reap it."""
    if proc.returncode is not None:
        return
    try:
        proc.terminate()
    except ProcessLookupError:  # exited between the check and the signal
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()


async def run_isolated_validation(
    tmp_path: Path,
    display_name: str,
    *,
    kind: str,
    base_uri: str | None = None,
) -> tuple[ValidationReport, str]:
    """Validate one ontology file in an isolated child process.

    Shared by /validate and /api/validate so both get identical protection:
    a global concurrency limit with a bounded FIFO queue (raises
    ValidationBusyError when the queue is full or a wait times out) and a
    hard wall-clock timeout that kills the child process outright (raises
    ValidationTimeoutError). Any other unexpected failure is turned into a
    ValidationExecutionError, separate from invalid ontology input. Job start, phase, and outcome are logged
    via askwol.usage so a job that never finishes can still be identified.

    If the awaiting request is cancelled (its client disconnected), the child
    is stopped, the concurrency slot is freed, and the job is logged as
    "cancelled" before the cancellation propagates.
    """
    async with _validation_slot(kind=kind, source=display_name):
        request_id = uuid.uuid4().hex[:12]
        usage.job_started(request_id, kind=kind, source=display_name)

        started = time.perf_counter()
        progress.report("parsing")

        proc: asyncio.subprocess.Process | None = None
        tasks: tuple[asyncio.Task, ...] = ()
        try:
            cmd = [*WORKER_CMD, str(tmp_path), "--display-name", display_name]
            if base_uri:
                cmd += ["--base-uri", base_uri]
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            assert proc.stdout is not None and proc.stderr is not None
            stdout_task = asyncio.create_task(proc.stdout.read())
            phase_task = asyncio.create_task(_drain_phase_updates(request_id, proc.stderr))
            wait_task = asyncio.create_task(proc.wait())
            tasks = (stdout_task, phase_task, wait_task)

            try:
                await asyncio.wait_for(asyncio.gather(stdout_task, phase_task, wait_task), timeout=VALIDATION_TIMEOUT)
            except asyncio.TimeoutError:
                await _stop_process(proc)
                for task in tasks:
                    task.cancel()
                usage.job_finished(
                    request_id, outcome="timeout", status="504",
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )
                raise ValidationTimeoutError() from None

            diagnostics = phase_task.result()
            if proc.returncode in (OUT_OF_MEMORY_EXIT, -signal.SIGKILL) or (
                proc.returncode == -signal.SIGABRT and "memory allocation" in diagnostics
            ):
                usage.job_finished(
                    request_id, outcome="too_large", status="413",
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )
                raise ValidationMemoryError()

            if proc.returncode != 0:
                detail = f":\n{diagnostics}" if diagnostics else ""
                raise RuntimeError(f"Validation worker exited with status {proc.returncode}{detail}")

            stdout = stdout_task.result()
            payload = json.loads(stdout)
            report = ValidationReport.model_validate(payload["report"])
            mermaid = payload.get("mermaid", "")
            if not isinstance(mermaid, str):
                raise TypeError("Validation worker returned an invalid diagram")
        except asyncio.CancelledError:
            # The client went away, so nobody is waiting for this result: stop the
            # worker instead of letting it run to completion.
            if proc is not None:
                await _stop_process(proc)
            for task in tasks:
                task.cancel()
            usage.job_finished(
                request_id, outcome="cancelled", status="499",
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
            raise
        except (ValidationTimeoutError, ValidationMemoryError):
            raise
        except Exception as exc:
            if proc is not None and proc.returncode is None:
                await _stop_process(proc)
            for task in tasks:
                task.cancel()
            usage.job_finished(
                request_id, outcome="error", status="500",
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
            logger.exception("Validation worker failed (job %s)", request_id)
            raise ValidationExecutionError(ERROR_MESSAGE) from exc
        finally:
            await asyncio.gather(*tasks, return_exceptions=True)

        duration_ms = int((time.perf_counter() - started) * 1000)
        if report.parse_errors:
            usage.job_finished(request_id, outcome="error", status="422", duration_ms=duration_ms)
        else:
            usage.job_finished(request_id, outcome="ok", status="200", duration_ms=duration_ms)
        return report, mermaid


# How often a running validation checks that its client is still connected.
DISCONNECT_POLL_SECONDS = 0.5

_T = TypeVar("_T")


async def unless_client_disconnects(request: Request, work: Awaitable[_T]) -> _T:
    """Await `work`, but stop it as soon as the client goes away.

    A plain Starlette handler keeps running after its client disconnects (the
    user pressed Stop or Reload, closed the tab, or an API client timed out),
    which burns CPU, holds one of the few concurrency slots and, for the
    browser, then counts a request nobody saw the result of. This races the
    work against a watcher that polls ``request.is_disconnected()``; if the
    client leaves first the work is cancelled - and given the chance to clean
    up, e.g. stop its worker process - and ClientDisconnectedError is raised.

    Only works if the ASGI server reports the disconnect and nothing in between
    (a BaseHTTPMiddleware, a proxy that doesn't pass the abort on) swallows it;
    otherwise this degrades to simply awaiting the work.
    """
    task = asyncio.ensure_future(work)
    stop_watching = asyncio.Event()

    async def _client_left() -> bool:
        try:
            while not stop_watching.is_set():
                if await request.is_disconnected():
                    return True
                try:
                    await asyncio.wait_for(stop_watching.wait(), timeout=DISCONNECT_POLL_SECONDS)
                except asyncio.TimeoutError:
                    pass
        except Exception:  # noqa: BLE001 - any failure to check means "can't tell"
            return False  # stop watching rather than cancel valid work
        return False

    watcher = asyncio.ensure_future(_client_left())
    try:
        await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            return task.result()
        if not watcher.result():
            return await task
        task.cancel()
        await asyncio.wait({task})  # let its cleanup (stopping the worker, freeing the slot) finish
        raise ClientDisconnectedError()
    finally:
        stop_watching.set()
        watcher.cancel()
        if not task.done():  # we were cancelled ourselves
            task.cancel()
        await asyncio.gather(task, watcher, return_exceptions=True)

