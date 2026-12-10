"""Tests for the memory cap on a validation worker and for every path that reports a job out of memory."""

from __future__ import annotations

import asyncio
import resource
import signal
import sys
from contextlib import closing

import httpx
import pytest
from httpx import ASGITransport

from askwol import pipeline, rdf_io, resolver, usage, validate_worker as worker
from askwol import validation_runner as runner
from askwol import web

MINIMAL_TTL = (
    b"@prefix owl: <http://www.w3.org/2002/07/owl#> .\n"
    b"<http://example.org/test-ontology-minimal> a owl:Ontology .\n"
)

MIB = 1024 * 1024
GIB = 1024 ** 3

_EXIT_THREE_CMD = [sys.executable, "-c", "import sys; sys.exit(3)"]
_SIGKILL_CMD = [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"]
ALLOCATION_FAILURE = b"memory allocation of 8589934592 bytes failed" + bytes([10])
RUST_PANIC = b"panicked at src/lib.rs:41" + bytes([10])


class _EndedProcess:
    def __init__(self, returncode: int, diagnostics: bytes) -> None:
        self._code = returncode
        self.returncode: int | None = None
        self.stdout = asyncio.StreamReader()
        self.stdout.feed_eof()
        self.stderr = asyncio.StreamReader()
        self.stderr.feed_data(diagnostics)
        self.stderr.feed_eof()

    async def wait(self) -> int:
        self.returncode = self._code
        return self._code


def _worker_ended_by(monkeypatch, returncode: int, diagnostics: bytes) -> None:
    async def create(*_args, **_kwargs):
        return _EndedProcess(returncode, diagnostics)

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", create)


@pytest.fixture(autouse=True)
def _no_override(monkeypatch):
    """Keep a developer's own ASKWOL_WORKER_MEMORY_MB out of these tests."""
    monkeypatch.delenv("ASKWOL_WORKER_MEMORY_MB", raising=False)


@pytest.fixture
def cgroup_tree(tmp_path, monkeypatch):
    """Point the worker's file reads at a fake cgroup tree built under tmp_path."""
    def build(files: dict[str, str]) -> None:
        for name, text in files.items():
            path = tmp_path / name.lstrip("/")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        monkeypatch.setattr(worker, "Path", lambda p: tmp_path / str(p).lstrip("/"))
    return build


def test_default_applies_without_a_container_limit(monkeypatch):
    monkeypatch.setattr(worker, "_container_memory_limit", lambda: 0)
    assert worker._memory_ceiling() == worker.DEFAULT_MEMORY_BYTES


def test_override_in_megabytes_wins(monkeypatch):
    monkeypatch.setenv("ASKWOL_WORKER_MEMORY_MB", "512")
    monkeypatch.setattr(worker, "_container_memory_limit", lambda: 4 * GIB)
    assert worker._memory_ceiling() == 512 * MIB


def test_zero_override_disables_the_cap(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setenv("ASKWOL_WORKER_MEMORY_MB", "0")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(worker.resource, "setrlimit", lambda *args: calls.append(args))
    worker._limit_memory()
    assert worker._memory_ceiling() == 0
    assert calls == []


@pytest.mark.parametrize("value", ["", "   ", "inf", "-inf", "nan", "nonsense"])
def test_unusable_override_falls_back_to_the_container_figure(monkeypatch, value):
    monkeypatch.setenv("ASKWOL_WORKER_MEMORY_MB", value)
    monkeypatch.setattr(worker, "_container_memory_limit", lambda: 4 * GIB)
    monkeypatch.setattr(worker, "MAX_CONCURRENT_VALIDATIONS", 2)
    assert worker._memory_ceiling() == int(4 * GIB * worker.CONTAINER_MEMORY_SHARE / 2)


@pytest.mark.parametrize(("concurrency", "share_of_four_gib"), [(1, 0.8), (2, 0.4), (4, 0.2)])
def test_container_limit_is_shared_between_concurrent_jobs(monkeypatch, concurrency, share_of_four_gib):
    monkeypatch.setattr(worker, "_container_memory_limit", lambda: 4 * GIB)
    monkeypatch.setattr(worker, "MAX_CONCURRENT_VALIDATIONS", concurrency)
    assert worker._memory_ceiling() == int(4 * GIB * share_of_four_gib)


def test_cgroup_v2_limit_under_the_group_path(cgroup_tree):
    cgroup_tree({
        "/proc/self/cgroup": "0::/docker/abc" + chr(10),
        "/sys/fs/cgroup/docker/abc/memory.max": str(4 * GIB),
    })
    assert worker._container_memory_limit() == 4 * GIB


def test_cgroup_v2_falls_back_to_the_container_root(cgroup_tree):
    """A container run with --cgroupns=host names a group path that holds no limit file."""
    cgroup_tree({
        "/proc/self/cgroup": "0::/docker/abc" + chr(10),
        "/sys/fs/cgroup/memory.max": str(2 * GIB),
    })
    assert worker._container_memory_limit() == 2 * GIB


def test_cgroup_v1_limit_under_the_group_path(cgroup_tree):
    cgroup_tree({
        "/proc/self/cgroup": "12:memory:/docker/abc" + chr(10),
        "/sys/fs/cgroup/memory/docker/abc/memory.limit_in_bytes": str(3 * GIB),
    })
    assert worker._container_memory_limit() == 3 * GIB


@pytest.mark.parametrize(
    ("membership", "mount", "filename", "unlimited"),
    [
        ("0::", "/sys/fs/cgroup", "memory.max", "max"),
        ("12:memory:", "/sys/fs/cgroup/memory", "memory.limit_in_bytes", "9223372036854771712"),
    ],
    ids=["cgroup-v2", "cgroup-v1"],
)
@pytest.mark.parametrize(
    ("group_limit", "expected"),
    [(None, 768 * MIB), (2 * GIB, 768 * MIB), (512 * MIB, 512 * MIB)],
    ids=["unlimited-child", "tighter-parent", "tighter-child"],
)
def test_nested_cgroups_use_the_tightest_limit(
    cgroup_tree, monkeypatch, membership, mount, filename, unlimited, group_limit, expected,
):
    cgroup_tree({
        "/proc/self/cgroup": f"{membership}/docker/abc/workers\n",
        f"{mount}/{filename}": unlimited,
        f"{mount}/docker/abc/{filename}": str(768 * MIB),
        f"{mount}/docker/abc/workers/{filename}": unlimited if group_limit is None else str(group_limit),
    })
    monkeypatch.setattr(worker, "MAX_CONCURRENT_VALIDATIONS", 2)
    assert worker._container_memory_limit() == expected
    assert worker._memory_ceiling() == int(expected * 0.8 / 2)


def test_root_limit_is_read_without_proc(cgroup_tree):
    cgroup_tree({"/sys/fs/cgroup/memory.max": str(GIB)})
    assert worker._container_memory_limit() == GIB


@pytest.mark.parametrize("raw", ["max", "", "9223372036854771712", "not-a-number"])
def test_no_limit_is_reported_as_none(cgroup_tree, raw):
    cgroup_tree({
        "/proc/self/cgroup": "0::/" + chr(10),
        "/sys/fs/cgroup/memory.max": raw,
    })
    assert worker._container_memory_limit() == 0


def test_nothing_readable_reports_no_limit(cgroup_tree):
    cgroup_tree({})
    assert worker._container_memory_limit() == 0


def test_cap_is_not_applied_off_linux(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(worker.resource, "setrlimit", lambda *args: calls.append(args))
    worker._limit_memory()
    assert calls == []


def test_cap_stays_within_the_hard_limit(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(worker, "_memory_ceiling", lambda: 8 * GIB)
    monkeypatch.setattr(worker.resource, "getrlimit", lambda _which: (resource.RLIM_INFINITY, 2 * GIB))
    monkeypatch.setattr(worker.resource, "setrlimit", lambda *args: calls.append(args))
    worker._limit_memory()
    assert calls == [(worker.resource.RLIMIT_DATA, (2 * GIB, 2 * GIB))]


def test_worker_reports_running_out_of_memory(monkeypatch, capsys):
    async def out_of_memory(_args):
        raise MemoryError

    monkeypatch.setattr(worker, "_run", out_of_memory)
    monkeypatch.setattr(worker, "_limit_memory", lambda: None)
    monkeypatch.setattr(sys, "argv", ["validate_worker", "ontology.ttl"])
    with pytest.raises(SystemExit) as exit_info:
        worker.main()
    assert exit_info.value.code == runner.OUT_OF_MEMORY_EXIT
    assert capsys.readouterr().err.strip() == '{"error": "out_of_memory"}'


def test_parse_failure_for_memory_is_not_a_parse_error_report(monkeypatch, tmp_path):
    """A parser that runs out of memory must reach the worker."""
    def out_of_memory(*_args, **_kwargs):
        raise MemoryError

    monkeypatch.setattr(pipeline, "parse_ontology", out_of_memory)
    source = tmp_path / "ontology.ttl"
    source.write_bytes(MINIMAL_TTL)
    with pytest.raises(MemoryError):
        asyncio.run(pipeline.run_full_validation(str(source), skip_resolution=True))


def test_rdf_io_does_not_turn_a_memory_failure_into_a_parse_error(monkeypatch):
    def out_of_memory(*_args, **_kwargs):
        raise MemoryError

    monkeypatch.setattr(rdf_io.Graph, "parse", out_of_memory)
    with pytest.raises(MemoryError):
        rdf_io.parse_rdf_bytes(rdf_io.Graph(), MINIMAL_TTL, format="turtle")


def test_resolver_does_not_treat_memory_failure_as_invalid_rdf(monkeypatch):
    def out_of_memory(*_args, **_kwargs):
        raise MemoryError

    monkeypatch.setattr(resolver, "parse_rdf_bytes", out_of_memory)
    with pytest.raises(MemoryError):
        resolver._try_parse_rdf(MINIMAL_TTL, content_type="text/turtle")


@pytest.fixture(autouse=True)
def _clean_isolation_state(monkeypatch):
    runner._validation_slots_in_use = 0
    runner._validation_queue.clear()
    runner._pending_downloads = 0
    monkeypatch.setattr(web, "_rate_limit_buckets", {})
    yield
    runner._validation_slots_in_use = 0
    runner._validation_queue.clear()
    runner._pending_downloads = 0


def _job_rows() -> list[tuple[str, str]]:
    usage._init()
    with closing(usage._connect()) as conn:
        rows = conn.execute("SELECT outcome, status FROM validation_jobs ORDER BY started_at")
        return [(row["outcome"], row["status"]) for row in rows]


async def _post(client, path="/validate"):
    return await client.post(path, files={"file": ("x.ttl", MINIMAL_TTL, "text/turtle")})


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [_EXIT_THREE_CMD, _SIGKILL_CMD])
async def test_page_reports_a_job_out_of_memory(monkeypatch, command):
    monkeypatch.setattr(runner, "WORKER_CMD", command)
    async with httpx.AsyncClient(transport=ASGITransport(app=web.app), base_url="http://test") as client:
        response = await _post(client)
    assert response.status_code == 413
    assert "more memory" in response.text


@pytest.mark.asyncio
async def test_api_reports_a_job_out_of_memory(monkeypatch):
    monkeypatch.setattr(runner, "WORKER_CMD", _EXIT_THREE_CMD)
    async with httpx.AsyncClient(transport=ASGITransport(app=web.app), base_url="http://test") as client:
        response = await _post(client, "/api/validate")
    assert response.status_code == 413
    assert response.json()["detail"] == runner.MEMORY_MESSAGE
    assert _job_rows()[-1] == ("too_large", "413")


@pytest.mark.asyncio
async def test_abort_after_an_allocation_failure_is_reported_as_memory(monkeypatch):
    """A Rust allocation failure in the reasoner aborts the worker instead of raising MemoryError."""
    _worker_ended_by(monkeypatch, -signal.SIGABRT, ALLOCATION_FAILURE)
    async with httpx.AsyncClient(transport=ASGITransport(app=web.app), base_url="http://test") as client:
        response = await _post(client, "/api/validate")
    assert response.status_code == 413
    assert response.json()["detail"] == runner.MEMORY_MESSAGE


@pytest.mark.asyncio
async def test_abort_from_another_cause_is_not_reported_as_memory(monkeypatch):
    _worker_ended_by(monkeypatch, -signal.SIGABRT, RUST_PANIC)
    async with httpx.AsyncClient(transport=ASGITransport(app=web.app), base_url="http://test") as client:
        response = await _post(client, "/api/validate")
    assert response.status_code == 500
    assert response.json()["detail"] == runner.ERROR_MESSAGE


@pytest.mark.asyncio
async def test_a_job_out_of_memory_frees_its_slot(monkeypatch):
    """One slot and no queue, so a second request can only succeed if the first released its slot."""
    monkeypatch.setattr(runner, "WORKER_CMD", _EXIT_THREE_CMD)
    monkeypatch.setattr(runner, "MAX_CONCURRENT_VALIDATIONS", 1)
    monkeypatch.setattr(runner, "MAX_QUEUED_VALIDATIONS", 0)
    async with httpx.AsyncClient(transport=ASGITransport(app=web.app), base_url="http://test") as client:
        first = await _post(client, "/api/validate")
        assert first.status_code == 413
        monkeypatch.setattr(runner, "WORKER_CMD", [sys.executable, "-m", "askwol.validate_worker"])
        second = await _post(client, "/api/validate")
    assert second.status_code == 200
    assert runner._validation_slots_in_use == 0
