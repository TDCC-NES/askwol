"""Regression tests for isolated, timed-out, and rate-limited validation.

These exercise web.run_isolated_validation's real subprocess path (not the
in-process test hook used by test_api_integration.py), so a hanging
validation is simulated with a tiny fake worker command instead of a real
slow ontology - deterministic and fast, but still a genuine child process
that must be spawned, awaited, and killed exactly like the real worker.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import tempfile
from pathlib import Path

import httpx
import pytest
from httpx import ASGITransport

from askwol import validation_runner as runner
from askwol import web

# A minimal, valid, and fully offline ontology: no declared prefixes with
# subject-position terms and no owl:imports, so parsing and "resolution"
# both complete instantly with zero network calls.
MINIMAL_TTL = (
    b"@prefix owl: <http://www.w3.org/2002/07/owl#> .\n"
    b"<http://example.org/test-ontology-minimal> a owl:Ontology .\n"
)

# Ignores whatever arguments run_isolated_validation appends (the temp file
# path, --display-name, --base-uri) and just hangs, so it stands in for a
# validation that never finishes.
_SLEEP_FOREVER_CMD = [sys.executable, "-c", "import time; time.sleep(9999)"]


@pytest.fixture(autouse=True)
def _clean_isolation_state(monkeypatch):
    """Every test here manipulates module-level isolation state directly;
    reset it before and after so tests can't leak into each other."""
    runner._validation_slots_in_use = 0
    runner._validation_queue.clear()
    runner._pending_downloads = 0
    monkeypatch.setattr(web, "_rate_limit_buckets", {})
    yield
    runner._validation_slots_in_use = 0
    runner._validation_queue.clear()
    runner._pending_downloads = 0


async def _wait_until(predicate, timeout: float = 5.0) -> None:
    """Hand the event loop back until predicate holds."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "timed out waiting for the condition"
        await asyncio.sleep(0.002)


def _capture_spawns(monkeypatch) -> list:
    """Collect every worker process the runner spawns, so a test can wait for the real spawn."""
    spawned: list = []
    real_create = asyncio.create_subprocess_exec

    async def capture(*args, **kwargs):
        proc = await real_create(*args, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", capture)
    return spawned


async def _stop_request(task) -> None:
    """Stop a request still in flight, so a failed assertion leaves no worker behind."""
    if not task.done():
        task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def _post_file(client: httpx.AsyncClient, path: str, content: bytes = MINIMAL_TTL):
    return await client.post(path, files={"file": ("x.ttl", content, "text/turtle")})


@pytest.mark.asyncio
async def test_real_worker_preserves_structured_html_input_error():
    async with httpx.AsyncClient(transport=ASGITransport(app=web.app), base_url="http://test") as client:
        response = await client.post("/api/validate?compact=true", files={
            "file": ("viewer.owl", b"<html><body>File viewer</body></html>", "application/rdf+xml"),
        })
    assert response.status_code == 422, response.text
    report = response.json()
    assert report["input_error"]["code"] == "html_instead_of_rdf"
    assert "Raw" in report["input_error"]["message"]
    assert all(check["status"] == "skipped" for check in report["checks"])


@pytest.mark.asyncio
async def test_timeout_cleans_up_and_allows_next_validation(monkeypatch):
    monkeypatch.setattr(runner, "WORKER_CMD", _SLEEP_FOREVER_CMD)
    monkeypatch.setattr(runner, "VALIDATION_TIMEOUT", 0.15)

    real_create_subprocess_exec = asyncio.create_subprocess_exec
    spawned: list[asyncio.subprocess.Process] = []

    async def capture_process(*args, **kwargs):
        proc = await real_create_subprocess_exec(*args, **kwargs)
        spawned.append(proc)
        return proc

    real_named_temp_file = tempfile.NamedTemporaryFile
    created: list[str] = []

    def capture_file(*args, **kwargs):
        tmp = real_named_temp_file(*args, **kwargs)
        created.append(tmp.name)
        return tmp

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", capture_process)
    monkeypatch.setattr(web.tempfile, "NamedTemporaryFile", capture_file)

    async with httpx.AsyncClient(transport=ASGITransport(app=web.app), base_url="http://test") as client:
        r = await _post_file(client, "/validate")

        assert r.status_code == 504
        assert "too long" in r.text
        assert len(spawned) == 1
        assert spawned[0].returncode is not None, "the hung child should have been killed and reaped"
        assert len(created) == 1
        assert not Path(created[0]).exists()

        # Cleanup must leave the next validation able to run normally.
        monkeypatch.setattr(runner, "WORKER_CMD", [sys.executable, "-m", "askwol.validate_worker"])
        monkeypatch.setattr(runner, "VALIDATION_TIMEOUT", 300.0)
        ok = await _post_file(client, "/validate")
        assert ok.status_code == 200


@pytest.mark.asyncio
async def test_api_hanging_validation_returns_504(monkeypatch):
    monkeypatch.setattr(runner, "WORKER_CMD", _SLEEP_FOREVER_CMD)
    monkeypatch.setattr(runner, "VALIDATION_TIMEOUT", 0.15)

    async with httpx.AsyncClient(transport=ASGITransport(app=web.app), base_url="http://test") as client:
        r = await _post_file(client, "/api/validate")

    assert r.status_code == 504
    assert "detail" in r.json()


@pytest.mark.asyncio
async def test_health_and_normal_pages_stay_responsive_during_a_hang(monkeypatch):
    monkeypatch.setattr(runner, "WORKER_CMD", _SLEEP_FOREVER_CMD)
    monkeypatch.setattr(runner, "VALIDATION_TIMEOUT", 0.5)
    spawned = _capture_spawns(monkeypatch)

    async with httpx.AsyncClient(transport=ASGITransport(app=web.app), base_url="http://test") as client:
        hang_task = asyncio.create_task(_post_file(client, "/validate"))
        try:
            await _wait_until(lambda: bool(spawned))

            health = await asyncio.wait_for(client.get("/health"), timeout=2)
            assert health.status_code == 200
            assert health.json() == {"status": "ok"}

            home = await asyncio.wait_for(client.get("/"), timeout=2)
            assert home.status_code == 200

            # Let the real timeout resolve the hang cleanly (kills the child,
            # releases the slot) instead of cancelling it out from under it.
            hang_response = await hang_task
            assert hang_response.status_code == 504
        finally:
            await _stop_request(hang_task)


@pytest.mark.asyncio
async def test_excess_concurrent_validations_return_503_immediately(monkeypatch):
    monkeypatch.setattr(runner, "WORKER_CMD", _SLEEP_FOREVER_CMD)
    monkeypatch.setattr(runner, "VALIDATION_TIMEOUT", 0.5)
    monkeypatch.setattr(runner, "MAX_CONCURRENT_VALIDATIONS", 1)
    monkeypatch.setattr(runner, "MAX_QUEUED_VALIDATIONS", 0)

    async with httpx.AsyncClient(transport=ASGITransport(app=web.app), base_url="http://test") as client:
        first_task = asyncio.create_task(_post_file(client, "/validate"))
        try:
            await _wait_until(lambda: runner._validation_slots_in_use == 1)

            started = asyncio.get_event_loop().time()
            second = await _post_file(client, "/validate")
            elapsed = asyncio.get_event_loop().time() - started

            assert second.status_code == 503
            assert "Wol is busy" in second.text
            assert elapsed < 1.0, "excess job should be rejected immediately, not queued"

            first_response = await first_task
            assert first_response.status_code == 504
        finally:
            await _stop_request(first_task)


@pytest.mark.asyncio
async def test_html_and_api_validation_use_the_same_runner(monkeypatch):
    calls: list[str] = []

    async def fake_runner(tmp_path, display_name, *, kind, base_uri=None):
        calls.append(kind)
        from askwol.models import ValidationReport
        return ValidationReport(file=display_name), ""

    monkeypatch.setattr(web, "run_isolated_validation", fake_runner)

    async with httpx.AsyncClient(transport=ASGITransport(app=web.app), base_url="http://test") as client:
        html_response = await _post_file(client, "/validate")
        api_response = await _post_file(client, "/api/validate")

    assert html_response.status_code == 200
    assert api_response.status_code == 200
    assert calls == ["validate", "validate_api"]


@pytest.mark.parametrize("path", ["/validate", "/api/validate"])
@pytest.mark.parametrize("program", [
    "import sys; sys.stderr.write('worker diagnostic probe\\n'); sys.exit(1)",
    "print('invalid worker output')",
    "print('{\"report\": {\"file\": null}}')",
    "print('{\"report\": {\"file\": \"x.ttl\"}, \"mermaid\": 42}')",
])
async def test_worker_failure_returns_500_and_releases_slot(monkeypatch, caplog, path, program):
    monkeypatch.setattr(runner, "WORKER_CMD", [sys.executable, "-c", program])
    outcomes = []
    monkeypatch.setattr(runner.usage, "job_finished", lambda request_id, **values: outcomes.append(values))
    async with httpx.AsyncClient(transport=ASGITransport(app=web.app), base_url="http://test") as client:
        response = await _post_file(client, path)
    assert response.status_code == 500
    assert "Something went wrong while validating" in response.text
    assert "Parse error" not in response.text
    assert runner._validation_slots_in_use == 0
    assert len(outcomes) == 1 and outcomes[0]["status"] == "500"
    if "worker diagnostic probe" in program:
        assert "worker diagnostic probe" in caplog.text
        assert "worker diagnostic probe" not in response.text


@pytest.mark.parametrize("path", ["/validate", "/api/validate"])
async def test_worker_spawn_failure_returns_500(monkeypatch, path):
    async def cannot_spawn(*args, **kwargs):
        raise OSError("worker unavailable")

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", cannot_spawn)
    async with httpx.AsyncClient(transport=ASGITransport(app=web.app), base_url="http://test") as client:
        response = await _post_file(client, path)
    assert response.status_code == 500
    assert "worker unavailable" not in response.text
    assert runner._validation_slots_in_use == 0
