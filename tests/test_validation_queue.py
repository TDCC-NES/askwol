"""Tests for the bounded FIFO queue on concurrent web validations."""

from __future__ import annotations

import asyncio
import sys
import textwrap
from contextlib import closing
from pathlib import Path

import httpx
import pytest
import respx
from httpx import ASGITransport

from askwol import progress, result_cache, usage, web
from askwol import validation_runner as runner
from askwol.example_ontologies import EXAMPLE_ONTOLOGIES

MINIMAL_TTL = (
    b"@prefix owl: <http://www.w3.org/2002/07/owl#> .\n"
    b"<http://example.org/test-ontology-minimal> a owl:Ontology .\n"
)

# Worker that waits for a gate file, so a test controls the slot release order.
_GATED_WORKER_SCRIPT = textwrap.dedent(
    """
    import json, pathlib, sys, time

    gate_dir = pathlib.Path(sys.argv[1])
    log_file = pathlib.Path(sys.argv[2])
    args = sys.argv[3:]
    name = args[args.index("--display-name") + 1]

    with log_file.open("a", encoding="utf-8") as f:
        f.write(name + "\\n")

    gate = gate_dir / (name + ".go")
    if (gate_dir / (name + ".wait")).exists():
        while not gate.exists():
            time.sleep(0.02)

    sys.stdout.write(json.dumps({"report": {"file": name}, "mermaid": ""}))
    """
)


def _gated_worker_cmd(gate_dir: Path, log_file: Path) -> list[str]:
    return [sys.executable, "-c", _GATED_WORKER_SCRIPT, str(gate_dir), str(log_file)]


@pytest.fixture(autouse=True)
def _clean_queue_state(monkeypatch):
    runner._validation_slots_in_use = 0
    runner._validation_queue.clear()
    runner._pending_downloads = 0
    progress._latest.clear()
    monkeypatch.setattr(runner, "DISCONNECT_POLL_SECONDS", 0.05)
    monkeypatch.setattr(web, "_rate_limit_buckets", {})
    yield
    runner._validation_slots_in_use = 0
    runner._validation_queue.clear()
    runner._pending_downloads = 0
    progress._latest.clear()


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=ASGITransport(app=web.app), base_url="http://test")


async def _wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "timed out waiting for condition"
        await asyncio.sleep(0.02)


def _started_names(log_file: Path) -> list[str]:
    if not log_file.exists():
        return []
    return [line for line in log_file.read_text(encoding="utf-8").splitlines() if line]


def _job_rows() -> list[dict]:
    usage._init()
    with closing(usage._connect()) as conn:
        rows = conn.execute(
            "SELECT source, outcome, status, duration_ms FROM validation_jobs ORDER BY rowid"
        ).fetchall()
    return [dict(r) for r in rows]


class _AsgiClient:
    """Minimal ASGI client whose connection can be cut on demand while queued."""

    def __init__(
        self,
        method: str,
        path: str,
        *,
        query: str = "",
        filename: str | None = None,
        client_ip: str = "127.0.0.1",
    ) -> None:
        body = b""
        headers = [(b"host", b"test")]
        if filename is not None:
            req = httpx.Request(method, f"http://test{path}", files={"file": (filename, MINIMAL_TTL, "text/turtle")})
            body = req.read()
            headers = [(k.lower(), v) for k, v in req.headers.raw]
        self.method, self.path, self.query, self.body, self.headers = method, path, query, body, headers
        self.client_ip = client_ip
        self.disconnect = asyncio.Event()
        self.sent: list[dict] = []
        self._body_delivered = False

    def scope(self) -> dict:
        return {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": self.method,
            "scheme": "http", "path": self.path, "raw_path": self.path.encode(),
            "query_string": self.query.encode(), "root_path": "", "headers": self.headers,
            "client": (self.client_ip, 50000), "server": ("test", 80),
        }

    async def receive(self) -> dict:
        if not self._body_delivered:
            self._body_delivered = True
            return {"type": "http.request", "body": self.body, "more_body": False}
        await self.disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: dict) -> None:
        self.sent.append(message)

    @property
    def status(self) -> int | None:
        return next((m["status"] for m in self.sent if m["type"] == "http.response.start"), None)

    def start(self) -> asyncio.Task:
        return asyncio.create_task(web.app(self.scope(), self.receive, self.send))


@pytest.mark.asyncio
async def test_queued_requests_run_in_fifo_order_and_report_positions(monkeypatch, tmp_path):
    log_file = tmp_path / "started.log"
    (tmp_path / "first.ttl.wait").write_text("")
    (tmp_path / "second.ttl.wait").write_text("")
    monkeypatch.setattr(runner, "WORKER_CMD", _gated_worker_cmd(tmp_path, log_file))
    monkeypatch.setattr(runner, "MAX_CONCURRENT_VALIDATIONS", 1)
    monkeypatch.setattr(runner, "MAX_QUEUED_VALIDATIONS", 2)
    monkeypatch.setattr(runner, "QUEUE_WAIT_SECONDS", 10.0)

    async with _client() as client:
        t1 = asyncio.create_task(
            client.post("/validate", files={"file": ("first.ttl", MINIMAL_TTL, "text/turtle")})
        )
        await _wait_until(lambda: _started_names(log_file) == ["first.ttl"])

        t2 = asyncio.create_task(
            client.post("/validate", files={"file": ("second.ttl", MINIMAL_TTL, "text/turtle")})
        )
        await _wait_until(lambda: len(runner._validation_queue) == 1)

        t3 = asyncio.create_task(
            client.post("/validate", files={"file": ("third.ttl", MINIMAL_TTL, "text/turtle")})
        )
        await _wait_until(lambda: len(runner._validation_queue) == 2)

        # Waiting users see their queue position.
        p2 = (await client.get("/validate/progress", params={"source": "second.ttl"})).json()
        p3 = (await client.get("/validate/progress", params={"source": "third.ttl"})).json()
        assert p2["state"] == "queued" and p2["position"] == 1
        assert p3["state"] == "queued" and p3["position"] == 2

        # A fourth request overflows the queue.
        started = asyncio.get_running_loop().time()
        overflow = await client.post("/validate", files={"file": ("fourth.ttl", MINIMAL_TTL, "text/turtle")})
        elapsed = asyncio.get_running_loop().time() - started
        assert overflow.status_code == 503
        assert "Wol is busy" in overflow.text
        assert elapsed < 0.5

        # Release the first job: second goes before third.
        (tmp_path / "first.ttl.go").write_text("")
        await _wait_until(lambda: _started_names(log_file) == ["first.ttl", "second.ttl"])
        p2_running = (await client.get("/validate/progress", params={"source": "second.ttl"})).json()
        p3_advanced = (await client.get("/validate/progress", params={"source": "third.ttl"})).json()
        assert p2_running["state"] == "running"
        assert p3_advanced["state"] == "queued" and p3_advanced["position"] == 1

        # Release the second job: third runs next.
        (tmp_path / "second.ttl.go").write_text("")
        r1, r2, r3 = await asyncio.gather(t1, t2, t3)

    assert [r1.status_code, r2.status_code, r3.status_code] == [200, 200, 200]
    assert _started_names(log_file) == ["first.ttl", "second.ttl", "third.ttl"]
    assert runner._validation_slots_in_use == 0
    assert len(runner._validation_queue) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/validate", "/api/validate", "/api/validate/content"])
async def test_queue_full_returns_503_immediately_for_all_endpoints(monkeypatch, tmp_path, endpoint):
    log_file = tmp_path / "started.log"
    (tmp_path / "hold.ttl.wait").write_text("")
    monkeypatch.setattr(runner, "WORKER_CMD", _gated_worker_cmd(tmp_path, log_file))
    monkeypatch.setattr(runner, "MAX_CONCURRENT_VALIDATIONS", 1)
    monkeypatch.setattr(runner, "MAX_QUEUED_VALIDATIONS", 1)
    monkeypatch.setattr(runner, "QUEUE_WAIT_SECONDS", 10.0)

    async with _client() as client:
        running = asyncio.create_task(
            client.post("/validate", files={"file": ("hold.ttl", MINIMAL_TTL, "text/turtle")})
        )
        await _wait_until(lambda: _started_names(log_file) == ["hold.ttl"])

        queued = asyncio.create_task(
            client.post("/validate", files={"file": ("wait.ttl", MINIMAL_TTL, "text/turtle")})
        )
        await _wait_until(lambda: len(runner._validation_queue) == 1)

        started = asyncio.get_running_loop().time()
        if endpoint == "/api/validate/content":
            rejected = await client.post(
                endpoint,
                json={"format": "turtle", "content": MINIMAL_TTL.decode()},
            )
        else:
            rejected = await client.post(
                endpoint, files={"file": ("extra.ttl", MINIMAL_TTL, "text/turtle")},
            )
        elapsed = asyncio.get_running_loop().time() - started

        assert rejected.status_code == 503
        assert elapsed < 0.5
        if endpoint.startswith("/api/"):
            assert rejected.json() == {"detail": runner.BUSY_MESSAGE}
        else:
            assert runner.BUSY_MESSAGE in rejected.text

        (tmp_path / "hold.ttl.go").write_text("")
        r_run, r_wait = await asyncio.gather(running, queued)
        assert [r_run.status_code, r_wait.status_code] == [200, 200]

    assert runner._validation_slots_in_use == 0
    assert len(runner._validation_queue) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/validate", "/api/validate"])
async def test_queue_timeout_returns_503_and_leaves_slot_healthy(monkeypatch, tmp_path, endpoint):
    log_file = tmp_path / "started.log"
    (tmp_path / "hold.ttl.wait").write_text("")
    monkeypatch.setattr(runner, "WORKER_CMD", _gated_worker_cmd(tmp_path, log_file))
    monkeypatch.setattr(runner, "MAX_CONCURRENT_VALIDATIONS", 1)
    monkeypatch.setattr(runner, "MAX_QUEUED_VALIDATIONS", 2)
    monkeypatch.setattr(runner, "QUEUE_WAIT_SECONDS", 0.2)

    async with _client() as client:
        running = asyncio.create_task(
            client.post("/validate", files={"file": ("hold.ttl", MINIMAL_TTL, "text/turtle")})
        )
        await _wait_until(lambda: _started_names(log_file) == ["hold.ttl"])

        started = asyncio.get_running_loop().time()
        timed_out = await client.post(
            endpoint, files={"file": ("slow-wait.ttl", MINIMAL_TTL, "text/turtle")},
        )
        elapsed = asyncio.get_running_loop().time() - started

        assert timed_out.status_code == 503
        assert elapsed >= 0.15
        assert len(runner._validation_queue) == 0
        assert runner._validation_slots_in_use == 1

        (tmp_path / "hold.ttl.go").write_text("")
        assert (await running).status_code == 200

        # Next request succeeds now the slot is free.
        after = await client.post(endpoint, files={"file": ("after.ttl", MINIMAL_TTL, "text/turtle")})
        assert after.status_code == 200

    assert _started_names(log_file) == ["hold.ttl", "after.ttl"]
    rejected_rows = [row for row in _job_rows() if row["outcome"] == "rejected"]
    assert len(rejected_rows) == 1
    assert rejected_rows[0]["status"] == "503"
    assert rejected_rows[0]["duration_ms"] >= 150


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/validate", "/api/validate"])
async def test_disconnect_drops_queued_request_and_advances_next_waiter(monkeypatch, tmp_path, endpoint):
    log_file = tmp_path / "started.log"
    (tmp_path / "first.ttl.wait").write_text("")
    monkeypatch.setattr(runner, "WORKER_CMD", _gated_worker_cmd(tmp_path, log_file))
    monkeypatch.setattr(runner, "MAX_CONCURRENT_VALIDATIONS", 1)
    monkeypatch.setattr(runner, "MAX_QUEUED_VALIDATIONS", 2)
    monkeypatch.setattr(runner, "QUEUE_WAIT_SECONDS", 10.0)

    first = _AsgiClient("POST", endpoint, filename="first.ttl")
    t1 = first.start()
    await _wait_until(lambda: _started_names(log_file) == ["first.ttl"])

    second = _AsgiClient("POST", endpoint, filename="second.ttl", client_ip="203.0.113.2")
    t2 = second.start()
    await _wait_until(lambda: len(runner._validation_queue) == 1)

    third = _AsgiClient("POST", endpoint, filename="third.ttl", client_ip="203.0.113.3")
    t3 = third.start()
    await _wait_until(lambda: len(runner._validation_queue) == 2)

    if endpoint == "/validate":
        assert progress.snapshot("203.0.113.3", "third.ttl")["position"] == 2

    # Second client leaves while queued.
    second.disconnect.set()
    await asyncio.wait_for(t2, timeout=5.0)
    assert second.status == 499
    assert len(runner._validation_queue) == 1
    if endpoint == "/validate":
        assert progress.snapshot("203.0.113.2", "second.ttl") == {"state": "waiting"}
        assert progress.snapshot("203.0.113.3", "third.ttl")["position"] == 1

    # Release first: third takes the slot.
    (tmp_path / "first.ttl.go").write_text("")
    await asyncio.wait_for(asyncio.gather(t1, t3), timeout=5.0)

    assert first.status == 200
    assert third.status == 200
    assert _started_names(log_file) == ["first.ttl", "third.ttl"]
    assert runner._validation_slots_in_use == 0
    assert len(runner._validation_queue) == 0
    # Disconnected request is not recorded as a usage event.
    assert usage.events_count() == 2


@pytest.mark.asyncio
@respx.mock
async def test_url_validation_skips_download_when_queue_is_full(monkeypatch, tmp_path):
    log_file = tmp_path / "started.log"
    (tmp_path / "hold.ttl.wait").write_text("")
    monkeypatch.setattr(runner, "WORKER_CMD", _gated_worker_cmd(tmp_path, log_file))
    monkeypatch.setattr(runner, "MAX_CONCURRENT_VALIDATIONS", 1)
    monkeypatch.setattr(runner, "MAX_QUEUED_VALIDATIONS", 1)
    monkeypatch.setattr(runner, "QUEUE_WAIT_SECONDS", 10.0)

    async def allow_test_host(_request):
        return None

    monkeypatch.setattr(web, "block_private_network_requests", allow_test_host)

    url = "https://example.org/ontology.ttl"
    burst_started = asyncio.Event()
    release_burst = asyncio.Event()
    fetch_calls = 0

    async def gated_fetch(_request):
        nonlocal fetch_calls
        fetch_calls += 1
        burst_started.set()
        await release_burst.wait()
        return httpx.Response(200, content=MINIMAL_TTL, headers={"content-type": "text/turtle"})

    route = respx.get(url).mock(side_effect=gated_fetch)

    async with _client() as client:
        hold = asyncio.create_task(
            client.post("/validate", files={"file": ("hold.ttl", MINIMAL_TTL, "text/turtle")})
        )
        await _wait_until(lambda: _started_names(log_file) == ["hold.ttl"])

        filler = asyncio.create_task(
            client.post("/validate", files={"file": ("filler.ttl", MINIMAL_TTL, "text/turtle")})
        )
        await _wait_until(lambda: len(runner._validation_queue) == 1)

        # Queue full: 503 with no download.
        full_resp = await client.get("/validate", params={"url": url})
        assert full_resp.status_code == 503
        assert fetch_calls == 0

        # One queue spot open: a download can start, and another URL is refused before fetching.
        (tmp_path / "filler.ttl.wait").write_text("")
        (tmp_path / "hold.ttl.go").write_text("")
        assert (await hold).status_code == 200
        await _wait_until(lambda: _started_names(log_file) == ["hold.ttl", "filler.ttl"])

        admitted = asyncio.create_task(client.get("/validate", params={"url": url}))
        await asyncio.wait_for(burst_started.wait(), timeout=5.0)
        assert runner._pending_downloads == 1

        overflow = await client.get("/validate", params={"url": "https://example.org/overflow.ttl"})
        assert overflow.status_code == 503
        assert fetch_calls == 1

        release_burst.set()
        await _wait_until(lambda: len(runner._validation_queue) == 1)
        assert runner._pending_downloads == 0

        (tmp_path / "filler.ttl.go").write_text("")
        filler_resp, url_resp = await asyncio.gather(filler, admitted)
        assert [filler_resp.status_code, url_resp.status_code] == [200, 200]
        assert fetch_calls == 1
        assert route.call_count == 1

    assert runner._validation_slots_in_use == 0
    assert len(runner._validation_queue) == 0
    assert runner._pending_downloads == 0
    rejected_rows = [row for row in _job_rows() if row["outcome"] == "rejected"]
    assert len(rejected_rows) == 2


@pytest.mark.asyncio
@respx.mock
async def test_cached_online_example_rechecks_even_when_queue_is_full(monkeypatch):
    monkeypatch.setattr(runner, "MAX_CONCURRENT_VALIDATIONS", 1)
    monkeypatch.setattr(runner, "MAX_QUEUED_VALIDATIONS", 0)
    runner._validation_slots_in_use = 1
    monkeypatch.setenv("ASKWOL_EXAMPLE_RECHECK", "0")

    async def allow_test_host(_request):
        return None

    monkeypatch.setattr(web, "block_private_network_requests", allow_test_host)
    url = EXAMPLE_ONTOLOGIES[0].url
    result_cache.store(
        url, "<h1>Example report</h1>", content_digest=result_cache.digest(MINIMAL_TTL),
        root_path=web.ROOT_PATH, etag='"v1"', final_url=url, rdf_format="turtle",
    )
    route = respx.get(url).mock(return_value=httpx.Response(304))

    async with _client() as client:
        response = await client.get("/validate", params={"url": url})

    assert response.status_code == 200
    assert response.headers[result_cache.REPORT_CACHE_HEADER] == "fresh"
    assert "Cached report. Last checked" in response.text
    assert route.calls.last.request.headers["if-none-match"] == '"v1"'
    assert runner._validation_slots_in_use == 1
    assert not runner._validation_queue


@pytest.mark.asyncio
@respx.mock
async def test_slow_url_download_does_not_hold_validation_slot(monkeypatch, tmp_path):
    log_file = tmp_path / "started.log"
    monkeypatch.setattr(runner, "WORKER_CMD", _gated_worker_cmd(tmp_path, log_file))
    monkeypatch.setattr(runner, "MAX_CONCURRENT_VALIDATIONS", 1)
    monkeypatch.setattr(runner, "MAX_QUEUED_VALIDATIONS", 1)
    monkeypatch.setattr(runner, "QUEUE_WAIT_SECONDS", 10.0)

    async def allow_test_host(_request):
        return None

    monkeypatch.setattr(web, "block_private_network_requests", allow_test_host)

    slow_url = "https://example.org/slow.ttl"
    fast_url = "https://example.org/fast.ttl"
    slow_started = asyncio.Event()
    release_slow = asyncio.Event()

    async def slow_fetch(_request):
        slow_started.set()
        await release_slow.wait()
        return httpx.Response(200, content=MINIMAL_TTL, headers={"content-type": "text/turtle"})

    respx.get(slow_url).mock(side_effect=slow_fetch)
    respx.get(fast_url).mock(
        return_value=httpx.Response(200, content=MINIMAL_TTL, headers={"content-type": "text/turtle"})
    )

    async with _client() as client:
        slow_task = asyncio.create_task(client.get("/validate", params={"url": slow_url}))
        await asyncio.wait_for(slow_started.wait(), timeout=5.0)
        assert runner._pending_downloads == 1
        assert runner._validation_slots_in_use == 0

        # Both an upload and a fast URL validate while the slow download is stalled.
        upload_resp = await client.post("/validate", files={"file": ("fast.ttl", MINIMAL_TTL, "text/turtle")})
        assert upload_resp.status_code == 200
        fast_url_resp = await client.get("/validate", params={"url": fast_url})
        assert fast_url_resp.status_code == 200

        # Disconnecting during a stalled download releases its download admission.
        leaving_url = "https://example.org/leaving.ttl"
        leaving_started = asyncio.Event()
        never = asyncio.Event()

        async def leaving_fetch(_request):
            leaving_started.set()
            await never.wait()
            return httpx.Response(200, content=MINIMAL_TTL, headers={"content-type": "text/turtle"})

        respx.get(leaving_url).mock(side_effect=leaving_fetch)
        leaving = _AsgiClient("GET", "/validate", query="url=https%3A%2F%2Fexample.org%2Fleaving.ttl")
        t_leave = leaving.start()
        await asyncio.wait_for(leaving_started.wait(), timeout=5.0)
        assert runner._pending_downloads == 2
        leaving.disconnect.set()
        await asyncio.wait_for(t_leave, timeout=5.0)
        assert leaving.status == 499
        assert runner._pending_downloads == 1

        release_slow.set()
        assert (await slow_task).status_code == 200

    assert runner._validation_slots_in_use == 0
    assert len(runner._validation_queue) == 0
    assert runner._pending_downloads == 0


@pytest.mark.asyncio
@respx.mock
async def test_url_downloads_while_busy_then_queues_and_validates(monkeypatch, tmp_path):
    log_file = tmp_path / "started.log"
    (tmp_path / "hold.ttl.wait").write_text("")
    monkeypatch.setattr(runner, "WORKER_CMD", _gated_worker_cmd(tmp_path, log_file))
    monkeypatch.setattr(runner, "MAX_CONCURRENT_VALIDATIONS", 1)
    monkeypatch.setattr(runner, "MAX_QUEUED_VALIDATIONS", 1)
    monkeypatch.setattr(runner, "QUEUE_WAIT_SECONDS", 10.0)

    async def allow_test_host(_request):
        return None

    monkeypatch.setattr(web, "block_private_network_requests", allow_test_host)

    url = "https://example.org/queued.ttl"
    route = respx.get(url).mock(
        return_value=httpx.Response(200, content=MINIMAL_TTL, headers={"content-type": "text/turtle"})
    )

    async with _client() as client:
        hold = asyncio.create_task(
            client.post("/validate", files={"file": ("hold.ttl", MINIMAL_TTL, "text/turtle")})
        )
        await _wait_until(lambda: _started_names(log_file) == ["hold.ttl"])

        # Admitted URL downloads while the slot is busy, then queues for validation.
        queued_url = asyncio.create_task(client.get("/validate", params={"url": url}))
        await _wait_until(lambda: len(runner._validation_queue) == 1)
        assert route.call_count == 1
        assert runner._pending_downloads == 0
        snap = (await client.get("/validate/progress", params={"source": url})).json()
        assert snap["state"] == "queued" and snap["position"] == 1

        (tmp_path / "hold.ttl.go").write_text("")
        hold_resp, url_resp = await asyncio.gather(hold, queued_url)
        assert [hold_resp.status_code, url_resp.status_code] == [200, 200]
        assert route.call_count == 1

        # Queued URL whose wait expires returns 503 and leaves capacity intact.
        (tmp_path / "hold2.ttl.wait").write_text("")
        hold2 = asyncio.create_task(
            client.post("/validate", files={"file": ("hold2.ttl", MINIMAL_TTL, "text/turtle")})
        )
        await _wait_until(lambda: _started_names(log_file) == ["hold.ttl", url, "hold2.ttl"])
        monkeypatch.setattr(runner, "QUEUE_WAIT_SECONDS", 0.2)
        uncached_url = "https://example.org/timeout.ttl"
        timeout_route = respx.get(uncached_url).mock(
            return_value=httpx.Response(200, content=MINIMAL_TTL, headers={"content-type": "text/turtle"})
        )
        timed_out = await client.get("/validate", params={"url": uncached_url})
        assert timed_out.status_code == 503
        assert timeout_route.call_count == 1
        assert len(runner._validation_queue) == 0
        assert runner._pending_downloads == 0

        (tmp_path / "hold2.ttl.go").write_text("")
        assert (await hold2).status_code == 200

    assert runner._validation_slots_in_use == 0
    assert len(runner._validation_queue) == 0
    assert runner._pending_downloads == 0


def test_queued_progress_is_shared_across_worker_processes():
    ip = "203.0.113.10"
    with progress.track(ip, "a.ttl", steps=progress.UPLOAD_FLOW):
        progress.report_queued(2)
        progress._latest.clear()  # simulate poll landing on another worker process
        assert progress.snapshot(ip, "a.ttl") == {
            "state": "queued",
            "position": 2,
            "steps": len(progress.UPLOAD_FLOW),
            "label": "Queued (position 2): waiting for a free validation slot",
        }
        progress.report_queued(1)
        progress._latest.clear()
        assert progress.snapshot(ip, "a.ttl")["position"] == 1
        progress.report("parsing")
        progress._latest.clear()
        assert progress.snapshot(ip, "a.ttl") == {
            "state": "running",
            "step": 1,
            "steps": len(progress.UPLOAD_FLOW),
            "label": progress.LABELS["parsing"],
        }


@pytest.mark.asyncio
async def test_same_tick_handoff_and_cancellation_passes_slot_without_leaking(monkeypatch):
    monkeypatch.setattr(runner, "MAX_CONCURRENT_VALIDATIONS", 1)
    monkeypatch.setattr(runner, "MAX_QUEUED_VALIDATIONS", 2)
    monkeypatch.setattr(runner, "QUEUE_WAIT_SECONDS", 5.0)

    runner._validation_slots_in_use = 1
    t_first = asyncio.create_task(runner._acquire_validation_slot())
    await _wait_until(lambda: len(runner._validation_queue) == 1)
    t_second = asyncio.create_task(runner._acquire_validation_slot())
    await _wait_until(lambda: len(runner._validation_queue) == 2)

    # Hand the slot to t_first, then cancel it before the loop runs it.
    runner._release_validation_slot()
    t_first.cancel()

    with pytest.raises(asyncio.CancelledError):
        await t_first
    # t_first forwards the slot to t_second rather than leaking it.
    await asyncio.wait_for(t_second, timeout=1.0)
    assert runner._validation_slots_in_use == 1
    assert len(runner._validation_queue) == 0

    runner._release_validation_slot()
    assert runner._validation_slots_in_use == 0


def test_home_page_progress_script_handles_queued_state():
    assert "p.state === 'queued'" in web.UPLOAD_HTML
    assert "renderQueued()" in web.UPLOAD_HTML
