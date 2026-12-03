"""Tests for the per-host http vs https IRI scheme check."""

from rdflib import Graph, URIRef
from rdflib.namespace import OWL, RDF

from askwol.iri_scheme import EXAMPLES_PER_SCHEME, check_iri_scheme
from askwol.models import Status


def test_skipped_with_no_http_iris():
    g = Graph()
    r = check_iri_scheme(g, {})
    assert r.status == Status.SKIP


def test_ok_when_each_host_uses_one_scheme():
    g = Graph()
    g.add((URIRef("https://example.org/A"), RDF.type, OWL.Class))
    g.add((URIRef("http://other.org/B"), RDF.type, OWL.Class))
    r = check_iri_scheme(g, {"ex": "https://example.org/", "ot": "http://other.org/"})
    assert r.status == Status.OK
    # Two custom hosts plus www.w3.org from RDF.type / OWL.Class predicates.
    assert r.total_hosts >= 2
    assert r.conflicts == []
    hosts = {h.host: h.scheme for h in r.hosts}
    assert hosts.get("example.org/") == "https"
    assert hosts.get("other.org/") == "http"


def test_warns_on_mixed_scheme_for_same_host():
    g = Graph()
    g.add((URIRef("https://example.org/A"), RDF.type, OWL.Class))
    g.add((URIRef("http://example.org/B"), RDF.type, OWL.Class))
    r = check_iri_scheme(g, {})
    assert r.status == Status.WARN
    assert len(r.conflicts) == 1
    c = r.conflicts[0]
    assert c.host == "example.org/"
    assert c.http_count >= 1 and c.https_count >= 1
    assert c.http_examples and c.https_examples
    # A conflicting host is excluded from the plain hosts list.
    assert all(h.host != "example.org/" for h in r.hosts)


def test_different_vocabularies_sharing_a_host_are_not_conflicts():
    """Regression: purl.org hosts many unrelated vocabularies under
    different paths. Different namespaces on the same host, even under
    different schemes, must not be flagged - only the SAME namespace path
    under both schemes counts as a conflict."""
    g = Graph()
    g.add((URIRef("http://purl.org/dc/terms/isReplacedBy"), RDF.type, OWL.AnnotationProperty))
    g.add((URIRef("http://purl.org/ontology/bibo/Article"), RDF.type, OWL.Class))
    g.add((URIRef("https://purl.org/ontology/modalia#Discipline"), RDF.type, OWL.Class))
    r = check_iri_scheme(g, {})
    assert r.status == Status.OK
    assert r.conflicts == []
    hosts = {h.host: h.scheme for h in r.hosts}
    assert hosts.get("purl.org/dc/terms/") == "http"
    assert hosts.get("purl.org/ontology/bibo/") == "http"
    assert hosts.get("purl.org/ontology/modalia#") == "https"


def test_same_namespace_path_under_both_schemes_is_still_a_conflict():
    """The narrower, path-aware grouping must still catch a genuine
    conflict: the SAME namespace referenced under both schemes."""
    g = Graph()
    g.add((URIRef("http://purl.org/dc/terms/isReplacedBy"), RDF.type, OWL.AnnotationProperty))
    g.add((URIRef("https://purl.org/dc/terms/relation"), RDF.type, OWL.AnnotationProperty))
    r = check_iri_scheme(g, {})
    assert r.status == Status.WARN
    assert len(r.conflicts) == 1
    assert r.conflicts[0].host == "purl.org/dc/terms/"


def test_namespace_contributes_to_host_grouping():
    g = Graph()
    g.add((URIRef("http://example.org/A"), RDF.type, OWL.Class))
    # The graph alone only sees http://example.org, but the bound namespace
    # introduces https://example.org which should trigger a conflict.
    r = check_iri_scheme(g, {"ex": "https://example.org/"})
    assert r.status == Status.WARN
    assert r.conflicts[0].host == "example.org/"


def test_host_comparison_is_case_insensitive():
    g = Graph()
    g.add((URIRef("https://Example.ORG/A"), RDF.type, OWL.Class))
    g.add((URIRef("http://example.org/B"), RDF.type, OWL.Class))
    r = check_iri_scheme(g, {})
    assert r.status == Status.WARN
    assert r.conflicts[0].host == "example.org/"


def test_the_examples_do_not_depend_on_the_order_the_graph_is_read_in():
    terms = [URIRef(f"https://example.org/T{index:02d}") for index in range(12)]
    forwards, backwards = Graph(), Graph()
    for term in terms:
        forwards.add((term, RDF.type, OWL.Class))
    for term in reversed(terms):
        backwards.add((term, RDF.type, OWL.Class))

    first = check_iri_scheme(forwards, {})
    second = check_iri_scheme(backwards, {})

    examples = {h.host: h.examples for h in first.hosts}["example.org/"]
    assert examples == [str(term) for term in terms[:EXAMPLES_PER_SCHEME]]
    assert {h.host: h.examples for h in second.hosts}["example.org/"] == examples
    assert {h.host: h.count for h in first.hosts}["example.org/"] == len(terms)
