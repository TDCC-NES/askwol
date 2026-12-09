"""Tests for running the local checks while the imports and namespaces are fetched."""

import asyncio
import threading
from pathlib import Path

import httpx
import pytest
import respx
from rdflib import Graph

from askwol import network, pipeline
from askwol.cache import OntologyCache
from askwol.pipeline import run_full_validation

BROKEN = Path(__file__).resolve().parent.parent / "html" / "ontologies" / "broken.ttl"
SHARED = "https://example.org/shared#"

SHARED_IMPORT_AND_PREFIX = f"""
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix shared: <{SHARED}> .
@prefix ex: <https://example.org/ont#> .

<https://example.org/ont> a owl:Ontology ;
    owl:imports <{SHARED}> .

ex:Thing a owl:Class ;
    rdfs:label "Thing" ;
    rdfs:comment "A thing." ;
    rdfs:subClassOf shared:Thing .

shared:Thing rdfs:comment "Annotated here, defined in the shared vocabulary." .
"""

SHARED_TURTLE = b"""
@prefix owl: <http://www.w3.org/2002/07/owl#> .
<https://example.org/shared#Thing> a owl:Class .
"""


@pytest.fixture
def public_dns(monkeypatch):
    monkeypatch.setattr(network.socket, "getaddrinfo", lambda *_args: [(2, 1, 6, "", ("93.184.216.34", 0))])


@pytest.fixture(autouse=True)
def overlapping(monkeypatch):
    """Keep the tests independent of ASKWOL_OVERLAP_FETCHES in the caller's shell."""
    monkeypatch.setattr(pipeline, "OVERLAP_FETCHES", True)


@pytest.fixture
def broken_cache():
    """Resolve the broken fixture's vocabularies without network access."""
    foaf = Graph().parse(data="""
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        <http://xmlns.com/foaf/0.1/Agent> a owl:Class .
        <http://xmlns.com/foaf/0.1/Person> a owl:Class .
    """, format="turtle")
    cache = OntologyCache()
    cache.put("http://xmlns.com/foaf/0.1/", foaf)
    for uri in (
        "http://w3id.org/askwol/broken/",
        "http://w3id.org/askwol/broken#",
        "http://nonexistent.invalid/broken-import/",
    ):
        cache.put(uri, None, error="404 - not found")
    return cache


def _count_threads(monkeypatch) -> list[str]:
    """Record every call the pipeline hands to a worker thread."""
    calls: list[str] = []
    real_to_thread = asyncio.to_thread

    async def counted(func, /, *args, **kwargs):
        calls.append(getattr(func, "__name__", repr(func)))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(pipeline.asyncio, "to_thread", counted)
    return calls


@pytest.mark.asyncio
async def test_local_checks_run_while_the_imports_are_still_in_flight(monkeypatch, broken_cache):
    finished = threading.Event()
    waited: list[bool] = []
    phases: list[str] = []
    counts: list[tuple[str, int, int]] = []
    real_checks = pipeline.run_local_checks
    real_imports = pipeline.check_import_targets

    def marked_checks(parsed, report, units):
        done = real_checks(parsed, report, units)
        finished.set()
        return done

    async def gated_imports(*args, **kwargs):
        waited.append(await asyncio.to_thread(finished.wait, 5.0))
        return await real_imports(*args, **kwargs)

    def report_units(done, total, _item):
        counts.append((phases[-1], done, total))

    monkeypatch.setattr(pipeline, "run_local_checks", marked_checks)
    monkeypatch.setattr(pipeline, "check_import_targets", gated_imports)

    report, _ = await run_full_validation(
        BROKEN, include_mermaid=False, cache=broken_cache, phase=phases.append, units=report_units,
    )

    assert waited == [True]
    assert report.imports is not None
    assert report.lang_tags is not None
    assert phases == ["parsing", "imports", "checks", "reasoner", "namespaces", "done"]
    assert [count for count in counts if count[0] == "imports"] == [
        ("imports", 0, 1), ("imports", 1, 1),
    ]
    checks = [count for count in counts if count[0] == "checks"]
    assert all(total == 11 for _, _, total in checks)
    assert checks[-1] == ("checks", 11, 11)


@pytest.mark.asyncio
async def test_switching_the_overlap_off_fetches_before_checking_and_uses_no_threads(
    monkeypatch, broken_cache,
):
    monkeypatch.setattr(pipeline, "OVERLAP_FETCHES", False)
    threads = _count_threads(monkeypatch)
    order: list[str] = []
    real_checks = pipeline.run_local_checks
    real_imports = pipeline.check_import_targets

    def logged_checks(parsed, report, units):
        order.append("checks")
        return real_checks(parsed, report, units)

    async def logged_imports(*args, **kwargs):
        result = await real_imports(*args, **kwargs)
        order.append("imports")
        return result

    monkeypatch.setattr(pipeline, "run_local_checks", logged_checks)
    monkeypatch.setattr(pipeline, "check_import_targets", logged_imports)

    await run_full_validation(BROKEN, include_mermaid=False, cache=broken_cache)

    assert order == ["imports", "checks"]
    assert threads == []


@pytest.mark.asyncio
async def test_both_orders_report_the_same_findings(monkeypatch, broken_cache):
    monkeypatch.setattr(pipeline, "OVERLAP_FETCHES", True)
    overlapped, _ = await run_full_validation(
        BROKEN, include_mermaid=False, cache=broken_cache,
    )
    monkeypatch.setattr(pipeline, "OVERLAP_FETCHES", False)
    sequential, _ = await run_full_validation(
        BROKEN, include_mermaid=False, cache=broken_cache,
    )

    assert overlapped.model_dump() == sequential.model_dump()


@pytest.mark.asyncio
async def test_a_failing_check_cancels_the_fetches_it_started(monkeypatch, broken_cache):
    fetching = threading.Semaphore(0)
    cancelled: list[str] = []
    created: list[asyncio.Task] = []
    real_create_task = asyncio.create_task

    def hanging(name):
        async def fetch(*args, **kwargs):
            fetching.release()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.append(name)
                raise

        return fetch

    def failing_checks(parsed, report, _units):
        assert fetching.acquire(timeout=5.0)
        assert fetching.acquire(timeout=5.0)
        raise RuntimeError("check failed")

    def recording_create_task(coro, **kwargs):
        task = real_create_task(coro, **kwargs)
        created.append(task)
        return task

    monkeypatch.setattr(pipeline.asyncio, "create_task", recording_create_task)
    monkeypatch.setattr(pipeline, "run_local_checks", failing_checks)
    monkeypatch.setattr(pipeline, "check_import_targets", hanging("imports"))
    monkeypatch.setattr(pipeline, "resolve_all_namespaces", hanging("namespaces"))

    with pytest.raises(RuntimeError):
        await run_full_validation(BROKEN, include_mermaid=False, cache=broken_cache)

    assert len(created) == 2
    assert all(task.cancelled() for task in created)
    assert set(cancelled) == {"imports", "namespaces"}
    assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]


@pytest.mark.asyncio
@respx.mock
async def test_a_shared_import_and_prefix_is_fetched_once(tmp_path, public_dns):
    source = tmp_path / "shares.ttl"
    source.write_text(SHARED_IMPORT_AND_PREFIX)
    async def slow_fetch(request):
        await asyncio.sleep(0.05)
        return httpx.Response(
            200, content=SHARED_TURTLE, headers={"content-type": "text/turtle"},
        )

    route = respx.get(SHARED).mock(side_effect=slow_fetch)
    respx.get(url__startswith="https://example.org/ont").mock(
        return_value=httpx.Response(404),
    )

    report, _ = await run_full_validation(
        source, include_mermaid=False, cache=OntologyCache(),
    )

    assert report.imports is not None
    assert route.call_count == 1
