"""Tests for the focus nodes askwol selects in place of its SPARQL targets."""

from pathlib import Path

import pytest
from rdflib import Graph, URIRef
from rdflib.namespace import SH

from askwol import shacl_runner
from askwol.shacl_runner import _load_shapes_graph, run_shapes
from askwol.shape_targets import SELECTORS, internal_concepts, internal_terms

ONTOLOGIES = Path(__file__).resolve().parent.parent / "html" / "ontologies"
SHAPES_FILES = (
    "definition_documentation.ttl",
    "non_ontology_terms.ttl",
    "term_inventory.ttl",
)

OBO_STYLE = """
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix skos: <http://www.w3.org/2004/02/skos/core#> .
@prefix obo: <http://purl.obolibrary.org/obo/> .

<http://purl.obolibrary.org/obo/test.owl> a owl:Ontology .

obo:TEST_0000001 a owl:Class ;
    rdfs:label "Reaction" .

obo:TEST_0000002 a owl:ObjectProperty ;
    rdfs:label "has outcome" .

obo:TEST_0000003 a skos:Concept .
"""

NO_ONTOLOGY = """
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix skos: <http://www.w3.org/2004/02/skos/core#> .
@prefix ex: <https://example.org/vocab#> .

ex:Solvent a skos:Concept ;
    skos:prefLabel "Solvent" .

ex:Thing a owl:Class .

<http://wikiba.se/ontology#Example> a owl:Class .
owl:exampleObjectProperty a owl:ObjectProperty .
owl:exampleDatatypeProperty a owl:DatatypeProperty .
"""


def _sparql_targets(shapes_file: str) -> dict[URIRef, str]:
    """Each named SPARQL target in a shapes file that Python now selects for."""
    shapes_graph = _load_shapes_graph(shapes_file)
    targets = {}
    for target in shapes_graph.subjects(predicate=None, object=SH.SPARQLTarget):
        if not isinstance(target, URIRef) or str(target) not in SELECTORS:
            continue
        select = shapes_graph.value(target, SH.select)
        if select is not None:
            targets[target] = str(select)
    return targets


def _asked_of_sparql(data_graph: Graph, select: str) -> set[URIRef]:
    """Focus nodes the shape's own SPARQL target selects."""
    return {
        row["this"]
        for row in data_graph.query(select)
        if isinstance(row["this"], URIRef)
    }


@pytest.mark.parametrize("ontology", ["sample.ttl", "broken.ttl"])
@pytest.mark.parametrize("shapes_file", SHAPES_FILES)
def test_each_selector_matches_the_shape_it_replaces(shapes_file, ontology):
    data_graph = Graph().parse(ONTOLOGIES / ontology, format="turtle")
    targets = _sparql_targets(shapes_file)
    assert targets, f"no named SPARQL target found in {shapes_file}"
    for target, select in targets.items():
        selected = SELECTORS[str(target)](data_graph)
        assert selected == _asked_of_sparql(data_graph, select), target


@pytest.mark.parametrize("data", [OBO_STYLE, NO_ONTOLOGY], ids=["obo", "no-ontology"])
@pytest.mark.parametrize("shapes_file", SHAPES_FILES)
def test_selectors_keep_existing_namespace_rules(shapes_file, data):
    graph = Graph().parse(data=data, format="turtle")
    for target, select in _sparql_targets(shapes_file).items():
        assert SELECTORS[str(target)](graph) == _asked_of_sparql(graph, select), target


def test_an_obo_document_selects_its_own_terms():
    data_graph = Graph().parse(data=OBO_STYLE, format="turtle")
    selected = internal_terms(data_graph)

    assert {str(node) for node in selected} == {
        "http://purl.obolibrary.org/obo/TEST_0000001",
        "http://purl.obolibrary.org/obo/TEST_0000002",
    }

    _target, select = next(iter(_sparql_targets("definition_documentation.ttl").items()))
    assert _asked_of_sparql(data_graph, select) == selected


def test_every_selector_is_covered_by_the_drift_test():
    matched = {str(target) for f in SHAPES_FILES for target in _sparql_targets(f)}
    assert matched == set(SELECTORS)


def test_concepts_need_a_declared_ontology():
    data_graph = Graph().parse(data=NO_ONTOLOGY, format="turtle")
    assert internal_concepts(data_graph) == set()


def test_nothing_selected_skips_the_validator(monkeypatch):
    data_graph = Graph().parse(data=NO_ONTOLOGY, format="turtle")

    def refuse(*args, **kwargs):
        raise AssertionError("pyshacl ran with nothing to validate")

    monkeypatch.setattr(shacl_runner, "validate", refuse)

    assert run_shapes(data_graph, "non_ontology_terms.ttl") == []
