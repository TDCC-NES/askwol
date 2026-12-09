from __future__ import annotations

import gzip
import json
import os
import time
from pathlib import Path

import pytest
from rdflib import Graph

from askwol import resolution_cache
from askwol.cache import OntologyCache
from askwol.models import NamespaceCheck, Status

URI = "http://example.org/vocab#"
VOCAB = '<http://example.org/vocab#Thing> a <http://www.w3.org/2002/07/owl#Class> .'
HOUR = 3600.0
DAY = 86400.0


@pytest.fixture(autouse=True)
def _resolution_cache_in_tmp_path(monkeypatch):
    for name in (
        "ASKWOL_CACHE",
        "ASKWOL_RESOLUTION_CACHE",
        "ASKWOL_RESOLUTION_CACHE_DIR",
        "ASKWOL_RESOLUTION_TTL",
        "ASKWOL_RESOLUTION_RETRY_TTL",
        "ASKWOL_RESOLUTION_MAX_ENTRIES",
        "ASKWOL_RESOLUTION_MAX_BYTES",
    ):
        monkeypatch.delenv(name, raising=False)


def _graph() -> Graph:
    graph = Graph()
    graph.parse(data=VOCAB, format="turtle")
    return graph


def _ok(uri: str = URI) -> NamespaceCheck:
    return NamespaceCheck(
        prefix="ex", uri=uri, status=Status.OK, http_status=200,
        content_type="text/turtle", is_valid_rdf=True, retrieved_url=uri,
    )


def _failed(uri: str = URI) -> NamespaceCheck:
    return NamespaceCheck(
        prefix="ex", uri=uri, status=Status.FAIL,
        error="Connection timed out",
    )


def _entries() -> list[Path]:
    return sorted(resolution_cache.cache_dir().glob("*.json.gz"))


def _entry() -> dict:
    paths = _entries()
    assert len(paths) == 1, paths
    return json.loads(gzip.decompress(paths[0].read_bytes()).decode("utf-8"))


def _rewrite(**changes: object) -> None:
    paths = _entries()
    assert len(paths) == 1, paths
    entry = json.loads(gzip.decompress(paths[0].read_bytes()).decode("utf-8"))
    entry.update(changes)
    paths[0].write_bytes(gzip.compress(json.dumps(entry).encode("utf-8")))


def test_a_resolution_and_its_graph_come_back():
    resolution_cache.store(URI, _ok(), _graph())

    found = resolution_cache.load(URI)

    assert found is not None
    resolution, graph = found
    assert resolution.model_dump() == _ok().model_dump()
    assert len(graph) == 1
    assert str(next(iter(graph))[0]) == "http://example.org/vocab#Thing"


def test_a_resolution_that_failed_comes_back_without_a_graph():
    resolution_cache.store(URI, _failed(), None)

    found = resolution_cache.load(URI)

    assert found is not None
    resolution, graph = found
    assert resolution.status == Status.FAIL
    assert resolution.error == _failed().error
    assert graph is None


def test_an_entry_holds_only_the_iri_its_resolution_and_the_graph():
    resolution_cache.store(URI, _ok(), _graph())

    assert set(_entry()) == {"uri", "version", "stored_at", "ttl", "resolution", "graph"}
    assert _entry()["uri"] == URI


def test_a_successful_resolution_is_kept_for_a_day():
    resolution_cache.store(URI, _ok(), _graph())
    assert _entry()["ttl"] == DAY

    _rewrite(stored_at=time.time() - DAY + 60)
    assert resolution_cache.load(URI) is not None

    _rewrite(stored_at=time.time() - DAY - 60)
    assert resolution_cache.load(URI) is None


def test_a_resolution_that_failed_is_kept_only_for_the_retry_time():
    resolution_cache.store(URI, _failed(), None)
    assert _entry()["ttl"] == HOUR

    _rewrite(stored_at=time.time() - HOUR + 60)
    assert resolution_cache.load(URI) is not None

    _rewrite(stored_at=time.time() - HOUR - 60)
    assert resolution_cache.load(URI) is None


def test_the_configured_lifetime_also_limits_an_entry(monkeypatch):
    resolution_cache.store(URI, _ok(), _graph())
    _rewrite(stored_at=time.time() - 120)

    assert resolution_cache.load(URI) is not None

    monkeypatch.setenv("ASKWOL_RESOLUTION_TTL", "60")
    assert resolution_cache.load(URI) is None


def test_a_graph_over_the_size_limit_is_not_kept(monkeypatch):
    monkeypatch.setenv("ASKWOL_RESOLUTION_MAX_BYTES", "10")

    resolution_cache.store(URI, _ok(), _graph())

    assert _entries() == []
    assert resolution_cache.load(URI) is None


def test_nothing_is_kept_when_the_resolution_cache_is_off(monkeypatch):
    monkeypatch.setenv("ASKWOL_RESOLUTION_CACHE", "off")

    resolution_cache.store(URI, _ok(), _graph())

    assert _entries() == []
    assert resolution_cache.load(URI) is None


def test_nothing_is_kept_when_the_report_cache_is_off(monkeypatch):
    resolution_cache.store(URI, _ok(), _graph())
    monkeypatch.setenv("ASKWOL_CACHE", "off")

    assert resolution_cache.load(URI) is None
    resolution_cache.store("http://example.org/other#", _ok(), _graph())
    assert len(_entries()) == 1


def test_a_resolution_that_was_not_attempted_is_not_kept():
    skipped = NamespaceCheck(
        prefix="var", uri="urn:swrl:var#", status=Status.SKIP, error="Not an http(s) IRI",
    )

    resolution_cache.store("urn:swrl:var#", skipped, None)

    assert _entries() == []


def test_an_entry_written_by_another_version_is_ignored():
    resolution_cache.store(URI, _ok(), _graph())

    _rewrite(version="0.0.0-other")

    assert resolution_cache.load(URI) is None


def test_a_damaged_entry_is_ignored():
    resolution_cache.store(URI, _ok(), _graph())
    _entries()[0].write_bytes(b"not a gzip file")

    assert resolution_cache.load(URI) is None


def test_the_entries_written_longest_ago_are_dropped_first(monkeypatch):
    monkeypatch.setenv("ASKWOL_RESOLUTION_MAX_ENTRIES", "2")
    seen: set[Path] = set()
    for index, age in enumerate((300, 200, 100)):
        uri = f"http://example.org/v{index}#"
        resolution_cache.store(uri, _ok(uri), _graph())
        for path in set(_entries()) - seen:
            os.utime(path, (time.time() - age, time.time() - age))
            seen.add(path)

    assert len(_entries()) == 2
    assert resolution_cache.load("http://example.org/v0#") is None
    assert resolution_cache.load("http://example.org/v1#") is not None
    assert resolution_cache.load("http://example.org/v2#") is not None


def test_clear_removes_every_entry():
    resolution_cache.store(URI, _ok(), _graph())
    resolution_cache.store("http://example.org/other#", _ok("http://example.org/other#"), _graph())

    assert resolution_cache.clear() == 2
    assert _entries() == []


def test_one_ontology_cache_reads_what_another_wrote():
    OntologyCache(persist=True).put(URI, graph=_graph(), resolution=_ok())

    other = OntologyCache(persist=True)
    resolution = other.get_resolution(URI, "alias")

    assert resolution is not None
    assert resolution.prefix == "alias"
    assert resolution.status == Status.OK
    assert resolution.http_status == 200
    assert len(other.get(URI)) == 1


def test_a_cache_that_does_not_persist_neither_writes_nor_reads():
    OntologyCache().put(URI, graph=_graph(), resolution=_ok())
    assert _entries() == []

    resolution_cache.store(URI, _ok(), _graph())
    assert OntologyCache().get_resolution(URI, "ex") is None
    assert OntologyCache().get(URI) is None
