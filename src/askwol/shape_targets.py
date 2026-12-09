"""Focus nodes for askwol's SHACL shapes, selected in Python."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from rdflib import Graph, URIRef
from rdflib.namespace import OWL, RDF, RDFS, SKOS

from askwol.iri_utils import is_external, ontology_namespaces

CLASS_TYPES = (OWL.Class, RDFS.Class)

PROPERTY_TYPES = (
    RDF.Property,
    OWL.ObjectProperty,
    OWL.DatatypeProperty,
    OWL.AnnotationProperty,
    OWL.FunctionalProperty,
    OWL.InverseFunctionalProperty,
    OWL.TransitiveProperty,
    OWL.SymmetricProperty,
    OWL.AsymmetricProperty,
    OWL.ReflexiveProperty,
    OWL.IrreflexiveProperty,
)


def _typed(graph: Graph, types: Iterable[URIRef]) -> set[URIRef]:
    """Every IRI the graph types as one of these."""
    return {
        subject
        for rdf_type in types
        for subject in graph.subjects(RDF.type, rdf_type)
        if isinstance(subject, URIRef)
    }


def _own(graph: Graph, nodes: set[URIRef]) -> set[URIRef]:
    """Nodes in the document's own term namespaces, or every non-external node when it declares no ontology."""
    namespaces = ontology_namespaces(graph)
    if namespaces:
        return {node for node in nodes if any(str(node).startswith(ns) for ns in namespaces)}
    return {node for node in nodes if not is_external(str(node))}


def internal_terms(graph: Graph) -> set[URIRef]:
    """Classes and properties the document defines itself."""
    return _own(graph, _typed(graph, CLASS_TYPES + PROPERTY_TYPES))


def internal_classes(graph: Graph) -> set[URIRef]:
    """Classes the document defines itself."""
    return _own(graph, _typed(graph, CLASS_TYPES))


def internal_properties(graph: Graph) -> set[URIRef]:
    """Properties of any kind the document defines itself."""
    return _own(graph, _typed(graph, PROPERTY_TYPES))


def internal_object_properties(graph: Graph) -> set[URIRef]:
    """Object properties the document defines itself."""
    return _own(graph, _typed(graph, (OWL.ObjectProperty,)))


def internal_datatype_properties(graph: Graph) -> set[URIRef]:
    """Datatype properties the document defines itself."""
    return _own(graph, _typed(graph, (OWL.DatatypeProperty,)))


def internal_typed_properties(graph: Graph) -> set[URIRef]:
    """Object and datatype properties the document defines itself."""
    return _own(graph, _typed(graph, (OWL.ObjectProperty, OWL.DatatypeProperty)))


def internal_concepts(graph: Graph) -> set[URIRef]:
    """SKOS concepts the document defines itself, and none where it declares no ontology."""
    if not ontology_namespaces(graph):
        return set()
    return _own(graph, _typed(graph, (SKOS.Concept,)))


SELECTORS: dict[str, Callable[[Graph], set[URIRef]]] = {
    "https://w3id.org/askwol/shapes/DocumentationTermTarget": internal_terms,
    "https://w3id.org/askwol/shapes/NonOntologyConceptTarget": internal_concepts,
    "https://w3id.org/askwol/shapes/inventory/ClassTarget": internal_classes,
    "https://w3id.org/askwol/shapes/inventory/PropertyTarget": internal_properties,
    "https://w3id.org/askwol/shapes/inventory/ObjectPropertyTarget": internal_object_properties,
    "https://w3id.org/askwol/shapes/inventory/DatatypePropertyTarget": internal_datatype_properties,
    "https://w3id.org/askwol/shapes/inventory/PropertyOnlyTarget": internal_typed_properties,
}
