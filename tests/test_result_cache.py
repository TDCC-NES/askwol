from __future__ import annotations

import json
import os
import time
from pathlib import Path

import httpx
import pytest
import respx
from click.testing import CliRunner
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from askwol import cli, result_cache, web
from askwol.models import (
    ImportsCheck,
    ImportsReport,
    NamespaceCheck,
    NamespaceReport,
    Status,
    ValidationReport,
)
from askwol.example_ontologies import (
    EXAMPLE_ONTOLOGIES,
    SAMPLE_CACHE_KEY,
    SAMPLE_FILENAME,
    SAMPLE_LABEL,
    SAMPLE_URL_PATH,
    sample_ontology_path,
)
from askwol.templates import GUIDE_HTML, UPLOAD_HTML
from askwol.web_utils import apply_prefix
from starlette.requests import Request

EXAMPLE_URL = EXAMPLE_ONTOLOGIES[0].url
OWN_URL = "https://example.org/someones-own.ttl"
TURTLE = b'@prefix owl: <http://www.w3.org/2002/07/owl#> .\n<http://example.org/o> a owl:Ontology .\n'
DIGEST = "d" * 64


@pytest.fixture(autouse=True)
def _cache_in_tmp_path(monkeypatch, tmp_path):
    monkeypatch.setenv("ASKWOL_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("ASKWOL_CACHE", raising=False)
    monkeypatch.delenv("ASKWOL_CACHE_UPLOADS", raising=False)
    monkeypatch.delenv("ASKWOL_CACHE_UPLOAD_TTL", raising=False)
    monkeypatch.delenv("ASKWOL_CACHE_TTL", raising=False)
    monkeypatch.delenv("ASKWOL_CACHE_RETRY_TTL", raising=False)
    monkeypatch.delenv("ASKWOL_CACHE_MAX_ENTRIES", raising=False)


def _entry_file() -> Path:
    entries = sorted(result_cache.cache_dir().glob("*.json"))
    assert len(entries) == 1, entries
    return entries[0]


def _rewrite_entry(**changes: object) -> None:
    path = _entry_file()
    entry = json.loads(path.read_text(encoding="utf-8"))
    entry.update(changes)
    path.write_text(json.dumps(entry), encoding="utf-8")


def test_the_page_offers_exactly_the_listed_examples():
    for example in EXAMPLE_ONTOLOGIES:
        assert f'data-url="{example.url}"' in UPLOAD_HTML
        assert f">{example.label}</button>" in UPLOAD_HTML
    assert UPLOAD_HTML.count('class="example" data-url=') == len(EXAMPLE_ONTOLOGIES) + 1
    assert f'data-url="{SAMPLE_URL_PATH}">{SAMPLE_LABEL}</button>' in UPLOAD_HTML
    assert '<a class="example"' not in UPLOAD_HTML


def test_nothing_points_at_the_host_that_used_to_publish_the_sample():
    for page in (UPLOAD_HTML, GUIDE_HTML):
        assert "lod-4tu.tudelft.nl/ontologies/sample.ttl" not in page
    assert GUIDE_HTML.count('href="ontologies/sample.ttl"') == 2


def test_the_bundled_sample_is_readable():
    path = sample_ontology_path()
    assert path.is_file(), path
    assert "owl:Ontology" in path.read_text(encoding="utf-8")


def test_the_guide_link_to_the_sample_is_prefixed_behind_a_sub_path():
    assert 'href="/askwol/ontologies/sample.ttl"' in apply_prefix(GUIDE_HTML, "/askwol")


def _request(host: str = "testserver") -> Request:
    return Request({
        "type": "http", "method": "GET", "scheme": "http", "server": (host, 80),
        "path": "/", "root_path": "", "query_string": b"",
        "headers": [(b"host", host.encode())],
    })


def test_the_instances_own_sample_uri_is_recognised():
    request = _request()
    assert web._is_own_sample_url(request, "http://testserver/ontologies/sample.ttl")
    assert web._is_own_sample_url(request, "https://testserver/ontologies/sample.ttl")
    assert not web._is_own_sample_url(request, "http://elsewhere.example/ontologies/sample.ttl")
    assert not web._is_own_sample_url(request, OWN_URL)


def test_the_sample_uri_match_follows_the_sub_path(monkeypatch):
    monkeypatch.setattr(web, "ROOT_PATH", "/askwol")
    request = _request()
    assert web._is_own_sample_url(request, "http://testserver/askwol/ontologies/sample.ttl")
    assert not web._is_own_sample_url(request, "http://testserver/ontologies/sample.ttl")


def test_store_then_load_returns_the_report():
    result_cache.store(OWN_URL, "<p>report</p>", content_digest=DIGEST, root_path="")
    assert result_cache.load(OWN_URL, content_digest=DIGEST, root_path="").html == "<p>report</p>"


def test_a_document_that_changed_is_not_served_from_the_cache():
    result_cache.store(OWN_URL, "<p>report</p>", content_digest=DIGEST, root_path="")
    assert result_cache.load(OWN_URL, content_digest="e" * 64, root_path="") is None


def test_the_oldest_entries_are_dropped_past_the_limit(monkeypatch):
    monkeypatch.setenv("ASKWOL_CACHE_MAX_ENTRIES", "3")
    for index in range(5):
        url = f"https://example.org/{index}.ttl"
        result_cache.store(url, f"<p>{index}</p>", content_digest=DIGEST, root_path="")
        os.utime(result_cache._entry_path(url), (index, index))
    assert len(list(result_cache.cache_dir().glob("*.json"))) == 3
    assert result_cache.load("https://example.org/0.ttl", content_digest=DIGEST, root_path="") is None
    assert result_cache.load("https://example.org/4.ttl", content_digest=DIGEST, root_path="").html == "<p>4</p>"


def test_ordinary_url_reports_expire_after_one_day_by_default():
    result_cache.store(OWN_URL, "<p>report</p>", content_digest=DIGEST, root_path="")
    one_day_ago = time.time() - 24 * 60 * 60
    _rewrite_entry(stored_at=one_day_ago + 60)
    assert result_cache.load(OWN_URL, content_digest=DIGEST, root_path="") is not None
    _rewrite_entry(stored_at=one_day_ago - 60)
    assert result_cache.load(OWN_URL, content_digest=DIGEST, root_path="") is None


def test_an_entry_stored_with_a_ttl_is_validated_again_after_it():
    result_cache.store(
        EXAMPLE_URL, "<p>report</p>", content_digest=DIGEST, root_path="", ttl=3600,
    )
    _rewrite_entry(stored_at=time.time() - 3601)
    assert result_cache.load(EXAMPLE_URL, content_digest=DIGEST, root_path="") is None


def test_a_configured_ttl_expires_an_entry_stored_without_one(monkeypatch):
    result_cache.store(EXAMPLE_URL, "<p>report</p>", content_digest=DIGEST, root_path="")
    _rewrite_entry(stored_at=time.time() - 120)
    monkeypatch.setenv("ASKWOL_CACHE_TTL", "60")
    assert result_cache.load(EXAMPLE_URL, content_digest=DIGEST, root_path="") is None


def test_examples_expire_after_four_weeks_by_default():
    result_cache.store(EXAMPLE_URL, "<h1>Report</h1>", content_digest=DIGEST, root_path="")
    four_weeks_ago = time.time() - 28 * 24 * 60 * 60
    _rewrite_entry(stored_at=four_weeks_ago + 60)
    assert result_cache.load_example(EXAMPLE_URL, root_path="") is not None
    _rewrite_entry(stored_at=four_weeks_ago - 60)
    assert result_cache.load_example(EXAMPLE_URL, root_path="") is None


def test_an_entry_with_an_unreadable_ttl_uses_the_default():
    result_cache.store(OWN_URL, "<p>report</p>", content_digest=DIGEST, root_path="")
    _rewrite_entry(ttl="soon", stored_at=time.time() - 25 * 60 * 60)
    assert result_cache.load(OWN_URL, content_digest=DIGEST, root_path="") is None


def test_an_entry_from_another_version_is_ignored():
    result_cache.store(EXAMPLE_URL, "<p>report</p>", content_digest=DIGEST, root_path="")
    _rewrite_entry(version="0.0.0+other")
    assert result_cache.load(EXAMPLE_URL, content_digest=DIGEST, root_path="") is None


def test_an_entry_rendered_for_another_sub_path_is_ignored():
    result_cache.store(EXAMPLE_URL, "<p>report</p>", content_digest=DIGEST, root_path="")
    assert result_cache.load(EXAMPLE_URL, content_digest=DIGEST, root_path="/askwol") is None


def test_a_corrupt_entry_is_ignored():
    result_cache.store(EXAMPLE_URL, "<p>report</p>", content_digest=DIGEST, root_path="")
    _entry_file().write_text("{ truncated", encoding="utf-8")
    assert result_cache.load(EXAMPLE_URL, content_digest=DIGEST, root_path="") is None


def test_askwol_cache_off_turns_the_cache_off():
    result_cache.store(EXAMPLE_URL, "<p>report</p>", content_digest=DIGEST, root_path="")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ASKWOL_CACHE", "off")
        assert not result_cache.caching_enabled()
        assert result_cache.load(EXAMPLE_URL, content_digest=DIGEST, root_path="") is None
        result_cache.store("https://example.org/other.ttl", "<p>x</p>", content_digest=DIGEST, root_path="")
        assert len(list(result_cache.cache_dir().glob("*.json"))) == 1


def test_an_unreadable_ttl_falls_back_to_the_default():
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ASKWOL_CACHE_TTL", "soon")
        assert result_cache.ttl_seconds() == result_cache.DEFAULT_TTL_SECONDS


def test_clear_removes_every_entry():
    result_cache.store(EXAMPLE_URL, "<p>report</p>", content_digest=DIGEST, root_path="")
    assert result_cache.clear() == 1
    assert result_cache.load(EXAMPLE_URL, content_digest=DIGEST, root_path="") is None


@pytest.fixture
def url_client(monkeypatch):
    validated: list[str] = []
    status = {"code": 200}

    async def _no_dns_check(request):
        pass

    async def _run(tmp_path, source_name, base_uri=None):
        validated.append(source_name)
        Path(tmp_path).unlink(missing_ok=True)
        return web._Validated(
            HTMLResponse(f"<h1>report for {source_name}</h1>", status_code=status["code"]),
            status.get("ttl"),
        )

    monkeypatch.setattr(web, "block_private_network_requests", _no_dns_check)
    monkeypatch.setattr(web, "RATE_LIMIT_MAX_REQUESTS", 0)
    monkeypatch.setattr(web, "_run_validation", _run)
    return TestClient(web.app), validated, status


def _serve(content: bytes = TURTLE) -> httpx.Response:
    return httpx.Response(200, content=content, headers={"content-type": "text/turtle"})


@respx.mock
def test_any_url_is_validated_once_then_served_from_the_cache(url_client):
    client, validated, _ = url_client
    route = respx.get(OWN_URL).mock(return_value=_serve())
    first = client.get("/validate", params={"url": OWN_URL})
    second = client.get("/validate", params={"url": OWN_URL})
    assert first.status_code == 200
    assert second.text == first.text
    assert validated == [OWN_URL]
    assert route.call_count == 2
    assert second.headers["cache-control"] == "no-store"


@respx.mock
def test_unchanged_example_reuses_report_without_using_the_rate_limit(url_client, monkeypatch):
    client, validated, _ = url_client
    monkeypatch.setattr(web, "_rate_limit_buckets", {})
    monkeypatch.setattr(web, "RATE_LIMIT_MAX_REQUESTS", 1)
    route = respx.get(EXAMPLE_URL).mock(return_value=_serve())
    first = client.get("/validate", params={"url": EXAMPLE_URL})
    second = client.get("/validate", params={"url": EXAMPLE_URL})
    blocked = client.get("/validate", params={"url": OWN_URL})

    assert [first.status_code, second.status_code, blocked.status_code] == [200, 200, 429]
    assert "Cached report. Last checked" in second.text
    assert validated == [EXAMPLE_URL]
    assert route.call_count == 2
    assert [count for _, count in web._rate_limit_buckets.values()] == [2]


@respx.mock
def test_an_unchanged_example_is_not_rechecked_within_the_cooldown(url_client):
    client, validated, _ = url_client
    route = respx.get(EXAMPLE_URL).mock(return_value=_serve())
    visits = [client.get("/validate", params={"url": EXAMPLE_URL}) for _ in range(3)]

    assert [visit.status_code for visit in visits] == [200, 200, 200]
    assert "Cached report. Last checked" in visits[2].text
    assert validated == [EXAMPLE_URL]
    assert route.call_count == 2


@respx.mock
def test_a_cooldown_of_zero_rechecks_the_example_on_every_visit(url_client, monkeypatch):
    monkeypatch.setenv("ASKWOL_EXAMPLE_RECHECK", "0")
    client, validated, _ = url_client
    route = respx.get(EXAMPLE_URL).mock(return_value=_serve())
    for _ in range(3):
        client.get("/validate", params={"url": EXAMPLE_URL})

    assert validated == [EXAMPLE_URL]
    assert route.call_count == 3


@respx.mock
def test_a_recheck_sends_the_validators_and_accepts_not_modified(url_client, monkeypatch):
    monkeypatch.setenv("ASKWOL_EXAMPLE_RECHECK", "0")
    client, validated, _ = url_client
    sent: list[str | None] = []

    def _respond(request):
        sent.append(request.headers.get("if-none-match"))
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(
            200, content=TURTLE, headers={"content-type": "text/turtle", "etag": '"v1"'},
        )

    respx.get(EXAMPLE_URL).mock(side_effect=_respond)
    first = client.get("/validate", params={"url": EXAMPLE_URL})
    second = client.get("/validate", params={"url": EXAMPLE_URL})

    assert [first.status_code, second.status_code] == [200, 200]
    assert sent == [None, '"v1"']
    assert "Cached report. Last checked" in second.text
    assert second.headers[result_cache.REPORT_CACHE_HEADER] == "fresh"
    assert validated == [EXAMPLE_URL]


@respx.mock
def test_example_redirect_target_change_invalidates_the_report(url_client, monkeypatch):
    client, validated, _ = url_client
    monkeypatch.setenv("ASKWOL_EXAMPLE_RECHECK", "0")
    old_target = "https://example.org/old/ontology.ttl"
    new_target = "https://example.org/new/ontology.ttl"

    def redirect(target):
        return httpx.Response(302, headers={"location": target})

    def respond(request):
        if request.headers.get("if-none-match") == '"same"':
            return httpx.Response(304)
        return httpx.Response(
            200, content=TURTLE, headers={"content-type": "text/turtle", "etag": '"same"'},
        )

    entry = respx.get(EXAMPLE_URL).mock(side_effect=[redirect(old_target), redirect(old_target), redirect(new_target)])
    old = respx.get(old_target).mock(side_effect=respond)
    new = respx.get(new_target).mock(side_effect=respond)
    for _ in range(3):
        assert client.get("/validate", params={"url": EXAMPLE_URL}).status_code == 200

    assert validated == [EXAMPLE_URL, EXAMPLE_URL]
    assert all("if-none-match" not in call.request.headers for call in entry.calls)
    assert old.calls.last.request.headers["if-none-match"] == '"same"'
    assert "if-none-match" not in new.calls.last.request.headers
    assert json.loads(_entry_file().read_text(encoding="utf-8"))["final_url"] == new_target


@pytest.mark.parametrize("url", [OWN_URL, EXAMPLE_URL])
@respx.mock
def test_changed_rdf_format_invalidates_the_report(url_client, monkeypatch, url):
    client, validated, status = url_client
    monkeypatch.setenv("ASKWOL_EXAMPLE_RECHECK", "0")
    responses = [httpx.Response(
        200, content=TURTLE, headers={"content-type": "text/turtle", "etag": '"same"'},
    )]
    if url == EXAMPLE_URL:
        responses.append(httpx.Response(304, headers={"content-type": "application/rdf+xml"}))
    responses.append(httpx.Response(200, content=TURTLE, headers={"content-type": "application/rdf+xml"}))
    route = respx.get(url).mock(side_effect=responses)

    assert client.get("/validate", params={"url": url}).status_code == 200
    status["code"] = 422

    assert client.get("/validate", params={"url": url}).status_code == 422
    assert "if-none-match" not in route.calls.last.request.headers
    assert validated == [url, url]


@pytest.mark.parametrize(("limit", "expected_status", "validation_count"), [(2, 200, 2), (1, 429, 1)])
@respx.mock
def test_edited_example_needs_validation_on_the_next_visit(
    url_client, monkeypatch, limit, expected_status, validation_count,
):
    client, validated, _ = url_client
    monkeypatch.setattr(web, "_rate_limit_buckets", {})
    monkeypatch.setattr(web, "RATE_LIMIT_MAX_REQUESTS", limit)
    edited = TURTLE + b'<http://example.org/o> a <http://example.org/NewType> .\n'
    route = respx.get(EXAMPLE_URL).mock(side_effect=[_serve(), _serve(edited)])

    first = client.get("/validate", params={"url": EXAMPLE_URL})
    second = client.get("/validate", params={"url": EXAMPLE_URL})

    assert first.status_code == 200
    assert second.status_code == expected_status
    assert validated == [EXAMPLE_URL] * validation_count
    expected_content = edited if expected_status == 200 else TURTLE
    cached_entry = json.loads(_entry_file().read_text(encoding="utf-8"))
    assert cached_entry["content_digest"] == result_cache.digest(expected_content)
    assert route.call_count == 2


@respx.mock
def test_an_expired_example_still_serves_a_dated_report_during_an_outage(url_client, monkeypatch):
    client, validated, _ = url_client
    monkeypatch.setenv("ASKWOL_CACHE_TTL", "60")
    result_cache.store(EXAMPLE_URL, "<h1>Earlier report</h1>", content_digest=DIGEST, root_path="")
    _rewrite_entry(stored_at=1_700_000_000)
    route = respx.get(EXAMPLE_URL).mock(side_effect=httpx.ConnectError("source unavailable"))

    response = client.get("/validate", params={"url": EXAMPLE_URL})

    assert response.status_code == 200
    assert "<h1>Earlier report</h1>" in response.text
    assert "askwol could not reach this URL." in response.text
    assert "Last checked 2023-11-14 22:13 UTC" in response.text
    assert route.call_count == 1
    assert validated == []


@pytest.mark.parametrize(
    ("scenario", "exit_code", "cached_count", "example_message"),
    [
        ("success", 0, 2, "cached"),
        ("outage", 1, 1, "source unavailable, older report served"),
        ("write failure", 1, 0, "no fresh report in cache"),
    ],
)
@respx.mock
def test_warm_only_counts_fresh_reports(
    url_client, monkeypatch, tmp_path, scenario, exit_code, cached_count, example_message,
):
    client, validated, _ = url_client
    http_client = httpx.Client

    def request_app(request: httpx.Request) -> httpx.Response:
        response = client.get(str(request.url))
        return httpx.Response(response.status_code, headers=response.headers.items(), content=response.content)

    example = EXAMPLE_ONTOLOGIES[0]
    monkeypatch.setattr(cli, "EXAMPLE_ONTOLOGIES", (example,))
    monkeypatch.setattr(cli.httpx, "Client", lambda **kwargs: http_client(
        transport=httpx.MockTransport(request_app), **kwargs,
    ))
    source = respx.get(example.url).mock(return_value=_serve())
    if scenario == "outage":
        result_cache.store(example.url, "<h1>Earlier report</h1>", content_digest=DIGEST, root_path="")
        _rewrite_entry(stored_at=1_700_000_000)
        source.mock(side_effect=httpx.ConnectError("source unavailable"))
    elif scenario == "write failure":
        blocked_path = tmp_path / "file-in-place-of-cache-directory"
        blocked_path.write_text("")
        monkeypatch.setenv("ASKWOL_CACHE_DIR", str(blocked_path))

    runner = CliRunner()
    command = ["warm", "--wait", "0", "--retries", "0"]
    result = runner.invoke(cli.main, command, catch_exceptions=False)

    assert result.exit_code == exit_code, result.output
    assert f"{example.label} {example_message}" in " ".join(result.output.split())
    assert f"2 reports, {cached_count} cached" in result.output
    if scenario == "success":
        repeat = runner.invoke(cli.main, command, catch_exceptions=False)
        assert repeat.exit_code == 0, repeat.output
        assert "2 reports, 2 cached" in repeat.output
        assert source.call_count == 2
        assert validated == [example.url, SAMPLE_FILENAME]


@respx.mock
def test_a_corrected_ontology_is_validated_again(url_client):
    client, validated, _ = url_client
    respx.get(OWN_URL).mock(side_effect=[_serve(), _serve(TURTLE + b"\n")])
    client.get("/validate", params={"url": OWN_URL})
    client.get("/validate", params={"url": OWN_URL})
    assert validated == [OWN_URL, OWN_URL]


@respx.mock
def test_an_unsuccessful_report_is_not_cached(url_client):
    client, validated, status = url_client
    status["code"] = 422
    respx.get(OWN_URL).mock(return_value=_serve())
    client.get("/validate", params={"url": OWN_URL})
    client.get("/validate", params={"url": OWN_URL})
    assert validated == [OWN_URL, OWN_URL]


@pytest.fixture
def sample_client(monkeypatch):
    validated: list[str] = []
    status = {"code": 200}

    async def _run(tmp_path, source_name, base_uri=None):
        validated.append(source_name)
        Path(tmp_path).unlink(missing_ok=True)
        return web._Validated(
            HTMLResponse(f"<h1>report for {source_name}</h1>", status_code=status["code"]),
            status.get("ttl"),
        )

    monkeypatch.setattr(web, "RATE_LIMIT_MAX_REQUESTS", 0)
    monkeypatch.setattr(web, "_run_validation", _run)
    return TestClient(web.app), validated, status


def test_the_sample_file_is_served_from_askwol_itself(sample_client):
    client, _, _ = sample_client
    response = client.get("/ontologies/sample.ttl")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/turtle")
    assert "owl:Ontology" in response.text


def test_the_sample_is_validated_from_disk_then_cached(sample_client, monkeypatch):
    client, validated, _ = sample_client
    monkeypatch.setattr(web, "_rate_limit_buckets", {})
    monkeypatch.setattr(web, "RATE_LIMIT_MAX_REQUESTS", 1)
    first = client.get("/validate/sample")
    second = client.get("/validate/sample")
    linked = client.get("/validate", params={"url": "http://testserver/ontologies/sample.ttl"})

    assert first.status_code == 200
    assert second.status_code == linked.status_code == 200
    assert "Cached report. Last checked" in second.text
    assert linked.text == second.text
    assert validated == ["sample.ttl"]
    sample_digest = result_cache.digest(sample_ontology_path().read_bytes())
    assert result_cache.load(
        SAMPLE_CACHE_KEY, content_digest=sample_digest, root_path="",
    ).html == first.text


def test_an_unsuccessful_sample_report_is_not_cached(sample_client):
    client, validated, status = sample_client
    status["code"] = 422
    client.get("/validate/sample")
    client.get("/validate/sample")
    assert validated == ["sample.ttl", "sample.ttl"]


def test_an_uncached_sample_still_respects_the_rate_limit(sample_client, monkeypatch):
    client, validated, status = sample_client
    monkeypatch.setattr(web, "_rate_limit_buckets", {})
    monkeypatch.setattr(web, "RATE_LIMIT_MAX_REQUESTS", 1)
    status["code"] = 422

    assert client.get("/validate/sample").status_code == 422
    assert client.get("/validate/sample").status_code == 429
    assert validated == ["sample.ttl"]


@respx.mock
def test_submitting_the_instances_own_sample_uri_reads_the_file(sample_client):
    client, validated, _ = sample_client
    response = client.get("/validate", params={"url": "http://testserver/ontologies/sample.ttl"})
    assert response.status_code == 200
    assert validated == ["sample.ttl"]
    assert response.headers["cache-control"] == "no-store"


@pytest.fixture
def upload_client(monkeypatch):
    monkeypatch.setenv("ASKWOL_CACHE_UPLOADS", "on")
    validated: list[str] = []
    status = {"code": 200}

    async def _run(tmp_path, source_name, base_uri=None):
        validated.append(source_name)
        Path(tmp_path).unlink(missing_ok=True)
        return web._Validated(
            HTMLResponse(f"<p>report for {source_name}</p>", status_code=status["code"]),
            status.get("ttl"),
        )

    monkeypatch.setattr(web, "RATE_LIMIT_MAX_REQUESTS", 0)
    monkeypatch.setattr(web, "_run_validation", _run)
    return TestClient(web.app), validated, status


def _post(client: TestClient, content: bytes = TURTLE, name: str = "ontology.ttl"):
    return client.post("/validate", files={"file": (name, content, "text/turtle")})


def test_an_uploaded_file_is_validated_once_then_served_from_the_cache(upload_client):
    client, validated, _ = upload_client
    first = _post(client)
    second = _post(client)
    assert first.status_code == 200
    assert second.text == first.text
    assert validated == ["ontology.ttl"]


def test_a_changed_upload_is_validated_again(upload_client):
    client, validated, _ = upload_client
    _post(client)
    _post(client, TURTLE + b"\n")
    assert validated == ["ontology.ttl", "ontology.ttl"]


def test_the_same_bytes_under_another_name_are_validated_again(upload_client):
    client, validated, _ = upload_client
    _post(client)
    _post(client, name="other.ttl")
    assert validated == ["ontology.ttl", "other.ttl"]


def test_an_upload_with_another_base_uri_is_validated_again(upload_client):
    client, validated, _ = upload_client
    _post(client)
    client.post(
        "/validate",
        files={"file": ("ontology.ttl", TURTLE, "text/turtle")},
        data={"base_uri": "https://example.org/base/"},
    )
    assert validated == ["ontology.ttl", "ontology.ttl"]


def test_an_upload_with_another_rdf_format_is_validated_again(upload_client):
    client, validated, status = upload_client
    assert _post(client).status_code == 200
    status["code"] = 422

    response = client.post("/validate", files={"file": ("ontology.ttl", TURTLE, "application/rdf+xml")})

    assert response.status_code == 422
    assert validated == ["ontology.ttl", "ontology.ttl"]


def test_an_upload_entry_holds_the_checksum_and_no_file_content(upload_client):
    client, _, _ = upload_client
    _post(client)
    entry = json.loads(_entry_file().read_text(encoding="utf-8"))
    assert entry["content_digest"] == result_cache.digest(TURTLE)
    assert "owl:Ontology" not in json.dumps(entry)


def test_an_unsuccessful_upload_report_is_not_cached(upload_client):
    client, validated, status = upload_client
    status["code"] = 422
    _post(client)
    _post(client)
    assert validated == ["ontology.ttl", "ontology.ttl"]


def test_uploads_are_not_cached_unless_asked_for(upload_client, monkeypatch):
    client, validated, _ = upload_client
    monkeypatch.delenv("ASKWOL_CACHE_UPLOADS")
    assert not result_cache.uploads_cached()
    _post(client)
    _post(client)
    assert validated == ["ontology.ttl", "ontology.ttl"]
    assert list(result_cache.cache_dir().glob("*.json")) == []


def test_a_cached_upload_report_is_kept_only_briefly(upload_client):
    client, _, _ = upload_client
    _post(client)
    assert json.loads(_entry_file().read_text(encoding="utf-8"))["ttl"] == (
        result_cache.DEFAULT_UPLOAD_TTL_SECONDS
    )


def test_a_zero_upload_ttl_keeps_the_report_until_the_bytes_change(upload_client, monkeypatch):
    client, validated, _ = upload_client
    monkeypatch.setenv("ASKWOL_CACHE_UPLOAD_TTL", "0")
    _post(client)
    assert json.loads(_entry_file().read_text(encoding="utf-8"))["ttl"] == 0.0
    _rewrite_entry(stored_at=time.time() - 25 * 60 * 60)
    _post(client)
    assert validated == ["ontology.ttl"]


def test_an_upload_report_with_a_failed_fetch_is_kept_for_the_shorter_time(upload_client):
    client, _, status = upload_client
    status["ttl"] = 60.0
    _post(client)
    assert json.loads(_entry_file().read_text(encoding="utf-8"))["ttl"] == 60.0


def test_askwol_cache_off_also_stops_the_caching_of_uploads(monkeypatch):
    monkeypatch.setenv("ASKWOL_CACHE_UPLOADS", "on")
    monkeypatch.setenv("ASKWOL_CACHE", "off")
    assert not result_cache.uploads_cached()


def test_an_upload_key_covers_the_name_the_report_shows():
    first = result_cache.upload_key("ontology.ttl", DIGEST)
    assert first != result_cache.upload_key("other.ttl", DIGEST)
    assert first != result_cache.upload_key("ontology.ttl", "e" * 64)
    assert first != result_cache.upload_key("ontology.ttl", DIGEST, input_format="xml")
    assert "ontology.ttl" in first


def _report(*, namespace: Status | None = None, import_status: Status | None = None):
    def check(status: Status) -> NamespaceCheck:
        return NamespaceCheck(prefix="ex", uri="https://example.org/ns#", status=status)

    return ValidationReport(
        file="ontology.ttl",
        namespaces=[NamespaceReport(prefix="ex", uri="https://example.org/ns#",
                                    resolution=check(namespace))] if namespace else [],
        imports=ImportsReport(
            status=import_status,
            checks=[ImportsCheck(iri="https://example.org/imported", resolution=check(import_status))],
        ) if import_status else None,
    )


def test_a_report_whose_fetches_all_succeeded_is_kept_until_the_document_changes():
    assert web._cache_ttl_for(_report(namespace=Status.OK, import_status=Status.OK)) is None


def test_a_report_with_an_unreachable_namespace_is_validated_again_later():
    ttl = web._cache_ttl_for(_report(namespace=Status.FAIL))
    assert ttl == result_cache.DEFAULT_RETRY_TTL_SECONDS


def test_a_report_with_a_broken_import_is_validated_again_later():
    ttl = web._cache_ttl_for(_report(namespace=Status.OK, import_status=Status.FAIL))
    assert ttl == result_cache.DEFAULT_RETRY_TTL_SECONDS


def test_a_report_with_skipped_resolution_is_kept(monkeypatch):
    assert web._cache_ttl_for(_report(namespace=Status.SKIP, import_status=Status.SKIP)) is None


@respx.mock
def test_the_lifetime_of_a_report_reaches_its_cache_entry(url_client):
    client, _, status = url_client
    status["ttl"] = 3600.0
    respx.get(OWN_URL).mock(return_value=_serve())
    client.get("/validate", params={"url": OWN_URL})
    assert json.loads(_entry_file().read_text(encoding="utf-8"))["ttl"] == 3600.0
