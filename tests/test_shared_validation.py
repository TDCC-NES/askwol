from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.responses import HTMLResponse

from askwol import result_cache, web
from askwol.example_ontologies import EXAMPLE_ONTOLOGIES

OWN_URL = "https://example.org/shared.ttl"
TURTLE = b'@prefix owl: <http://www.w3.org/2002/07/owl#> .\n<http://example.org/o> a owl:Ontology .\n'
OTHER_TURTLE = TURTLE + b'<http://example.org/o2> a owl:Ontology .\n'
DELAY = 0.1


@pytest.fixture
def shared(monkeypatch):
    monkeypatch.setenv("ASKWOL_CACHE_UPLOADS", "on")
    validated: list[str] = []
    status = {"code": 200}

    async def _no_dns_check(request):
        pass

    async def _run(tmp_path, source_name, base_uri=None):
        validated.append(source_name)
        index = len(validated)
        await asyncio.sleep(DELAY)
        Path(tmp_path).unlink(missing_ok=True)
        return web._Validated(
            HTMLResponse(
                f"<p>report {index} for {source_name}</p>", status_code=status["code"],
            ),
            status.get("ttl"),
        )

    monkeypatch.setattr(web, "block_private_network_requests", _no_dns_check)
    monkeypatch.setattr(web, "RATE_LIMIT_MAX_REQUESTS", 0)
    monkeypatch.setattr(web, "_run_validation", _run)
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=web.app), base_url="http://testserver",
    )
    return client, validated, status


def _serve(content: bytes = TURTLE) -> httpx.Response:
    return httpx.Response(200, content=content, headers={"content-type": "text/turtle"})


def _upload(content: bytes = TURTLE, name: str = "onto.ttl") -> dict:
    return {"file": (name, content, "text/turtle")}


def _entries() -> list[Path]:
    return sorted(result_cache.cache_dir().glob("*.json"))


@pytest.mark.asyncio
@respx.mock
async def test_requests_for_the_same_url_share_one_validation(shared):
    client, validated, _ = shared
    route = respx.get(OWN_URL).mock(return_value=_serve())

    async with client:
        responses = await asyncio.gather(
            *[client.get("/validate", params={"url": OWN_URL}) for _ in range(5)]
        )

    assert [r.status_code for r in responses] == [200] * 5
    assert len({r.text for r in responses}) == 1
    assert validated == [OWN_URL]
    assert route.call_count == 1
    assert len(_entries()) == 1


@pytest.mark.asyncio
@respx.mock
async def test_requests_for_an_expired_example_share_one_refresh(shared, monkeypatch):
    client, validated, _ = shared
    monkeypatch.setenv("ASKWOL_CACHE_TTL", "60")
    url = EXAMPLE_ONTOLOGIES[0].url
    result_cache.store(url, "<h1>Earlier report</h1>", content_digest=result_cache.digest(TURTLE), root_path="")
    path, = _entries()
    entry = json.loads(path.read_text(encoding="utf-8"))
    entry["stored_at"] -= 120
    path.write_text(json.dumps(entry), encoding="utf-8")
    route = respx.get(url).mock(return_value=_serve())

    async with client:
        responses = await asyncio.gather(*[client.get("/validate", params={"url": url}) for _ in range(5)])
        assert route.call_count == 1
        cached = await client.get("/validate", params={"url": url})

    assert [r.status_code for r in responses] == [200] * 5
    assert "Earlier report" not in cached.text
    assert validated == [url]
    assert route.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_concurrent_rechecks_share_one_conditional_request(shared, monkeypatch):
    monkeypatch.setenv("ASKWOL_EXAMPLE_RECHECK", "0")
    client, validated, _ = shared
    url = EXAMPLE_ONTOLOGIES[0].url
    route = respx.get(url).mock(return_value=_serve())

    async with client:
        first = await client.get("/validate", params={"url": url})
        responses = await asyncio.gather(*[client.get("/validate", params={"url": url}) for _ in range(5)])

    assert first.status_code == 200
    assert [r.status_code for r in responses] == [200] * 5
    assert len({r.text for r in responses}) == 1
    assert validated == [url]
    assert route.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_requests_for_an_edited_example_share_one_validation(shared):
    client, validated, _ = shared
    url = EXAMPLE_ONTOLOGIES[0].url
    result_cache.store(url, "<h1>Earlier report</h1>", content_digest=result_cache.digest(TURTLE), root_path="")
    respx.get(url).mock(return_value=_serve(OTHER_TURTLE))

    async with client:
        responses = await asyncio.gather(*[client.get("/validate", params={"url": url}) for _ in range(5)])

    assert [r.status_code for r in responses] == [200] * 5
    assert len({r.text for r in responses}) == 1
    assert validated == [url]


@pytest.mark.asyncio
async def test_requests_for_the_same_upload_share_one_validation(shared):
    client, validated, _ = shared

    async with client:
        responses = await asyncio.gather(
            *[client.post("/validate", files=_upload()) for _ in range(5)]
        )
        again = await client.post("/validate", files=_upload())

    assert [r.status_code for r in responses] == [200] * 5
    assert len({r.text for r in responses}) == 1
    assert again.text == responses[0].text
    assert validated == ["onto.ttl"]
    assert len(_entries()) == 1


@pytest.mark.asyncio
async def test_requests_for_the_sample_share_one_validation(shared):
    client, validated, _ = shared

    async with client:
        responses = await asyncio.gather(*[client.get("/validate/sample") for _ in range(4)])

    assert [r.status_code for r in responses] == [200] * 4
    assert len({r.text for r in responses}) == 1
    assert len(validated) == 1


@pytest.mark.asyncio
async def test_two_different_documents_are_validated_separately(shared):
    client, validated, _ = shared

    async with client:
        first, second = await asyncio.gather(
            client.post("/validate", files=_upload()),
            client.post("/validate", files=_upload(OTHER_TURTLE)),
        )

    assert len(validated) == 2
    assert first.text != second.text


@pytest.mark.asyncio
async def test_each_upload_is_validated_on_its_own_when_uploads_are_not_cached(
    shared, monkeypatch,
):
    client, validated, _ = shared
    monkeypatch.setenv("ASKWOL_CACHE_UPLOADS", "off")

    async with client:
        responses = await asyncio.gather(
            *[client.post("/validate", files=_upload()) for _ in range(3)]
        )

    assert [r.status_code for r in responses] == [200] * 3
    assert len(validated) == 3
    assert _entries() == []


@pytest.mark.asyncio
async def test_a_report_that_is_not_kept_is_shared_all_the_same(shared):
    client, validated, status = shared
    status["code"] = 503

    async with client:
        responses = await asyncio.gather(
            *[client.post("/validate", files=_upload()) for _ in range(4)]
        )

    assert [r.status_code for r in responses] == [503] * 4
    assert validated == ["onto.ttl"]
    assert _entries() == []


@pytest.mark.asyncio
async def test_nothing_is_left_behind_once_the_report_is_out(shared):
    client, _, _ = shared

    async with client:
        await asyncio.gather(*[client.post("/validate", files=_upload()) for _ in range(3)])

    await asyncio.sleep(0)
    assert web._shared_validations == {}


def _counting_produce(finished: list[int], *, seconds: float = DELAY):
    async def produce() -> web._Validated:
        finished.append(0)
        await asyncio.sleep(seconds)
        finished[-1] = 1
        return web._Validated(HTMLResponse("<p>shared report</p>"), None)

    return produce


@pytest.mark.asyncio
async def test_the_work_goes_on_for_the_requests_that_are_still_waiting():
    finished: list[int] = []
    produce = _counting_produce(finished)

    first = asyncio.ensure_future(web._validated_once("shared", produce))
    second = asyncio.ensure_future(web._validated_once("shared", produce))
    await asyncio.sleep(DELAY / 4)
    first.cancel()
    validated = await second

    with contextlib.suppress(asyncio.CancelledError):
        await first
    assert finished == [1]
    assert validated.response.body == b"<p>shared report</p>"
    assert web._shared_validations == {}


@pytest.mark.asyncio
async def test_the_work_stops_when_the_last_request_goes_away():
    finished: list[int] = []
    produce = _counting_produce(finished)

    only = asyncio.ensure_future(web._validated_once("alone", produce))
    await asyncio.sleep(DELAY / 4)
    only.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await only

    await asyncio.sleep(DELAY * 2)
    assert finished == [0]
    assert web._shared_validations == {}
