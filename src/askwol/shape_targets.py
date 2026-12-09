"""Focus nodes for askwol's SHACL shapes, selected in Python."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from rdflib import Graph, URIRef
from rdflib.namespace import OWL, RDF, RDFS, SKOS

from askwol.iri_utils import EXTERNAL_NAMESPACES, ontology_namespaces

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

# The standalone SHACL targets include Wikibase when there is no declared ontology.
EXTERNAL_SHAPE_NAMESPACES = tuple(
    ns for ns in EXTERNAL_NAMESPACES if ns != "http://wikiba.se/ontology#"
)


def _typed(graph: Graph, types: Iterable[URIRef]) -> set[URIRef]:
    """Every IRI the graph types as one of these."""
    return {
        subject
        for rdf_type in types
        for subject in graph.subjects(RDF.type, rdf_type)
        if isinstance(subject, URIRef)
    }


def _in_namespaces(nodes: set[URIRef], namespaces: set[str]) -> set[URIRef]:
    return {node for node in nodes if any(str(node).startswith(ns) for ns in namespaces)}


def _own(
    graph: Graph,
    nodes: set[URIRef],
    *,
    include_obo: bool = False,
    exclude_external: bool = True,
) -> set[URIRef]:
    """Select own terms, with the shape's fallback for documents without an ontology IRI."""
    namespaces = ontology_namespaces(graph, include_obo=include_obo)
    if namespaces:
        return _in_namespaces(nodes, namespaces)
    if exclude_external:
        return {node for node in nodes if not str(node).startswith(EXTERNAL_SHAPE_NAMESPACES)}
    return nodes


def internal_terms(graph: Graph) -> set[URIRef]:
    """Classes and properties the document defines itself."""
    return _own(graph, _typed(graph, CLASS_TYPES + PROPERTY_TYPES), include_obo=True)


def internal_classes(graph: Graph) -> set[URIRef]:
    """Classes the document defines itself."""
    return _own(graph, _typed(graph, CLASS_TYPES))


def internal_properties(graph: Graph) -> set[URIRef]:
    """Properties of any kind the document defines itself."""
    return _own(graph, _typed(graph, PROPERTY_TYPES))


def internal_object_properties(graph: Graph) -> set[URIRef]:
    """Object properties the document defines itself."""
    return _own(graph, _typed(graph, (OWL.ObjectProperty,)), exclude_external=False)


def internal_datatype_properties(graph: Graph) -> set[URIRef]:
    """Datatype properties the document defines itself."""
    return _own(graph, _typed(graph, (OWL.DatatypeProperty,)), exclude_external=False)


def internal_typed_properties(graph: Graph) -> set[URIRef]:
    """Object and datatype properties the document defines itself."""
    return _own(graph, _typed(graph, (OWL.ObjectProperty, OWL.DatatypeProperty)), exclude_external=False)


def internal_concepts(graph: Graph) -> set[URIRef]:
    """SKOS concepts the document defines itself, and none where it declares no ontology."""
    namespaces = ontology_namespaces(graph, include_obo=False)
    return _in_namespaces(_typed(graph, (SKOS.Concept,)), namespaces)


SELECTORS: dict[str, Callable[[Graph], set[URIRef]]] = {
    "https://w3id.org/askwol/shapes/DocumentationTermTarget": internal_terms,
    "https://w3id.org/askwol/shapes/NonOntologyConceptTarget": internal_concepts,
    "https://w3id.org/askwol/shapes/inventory/ClassTarget": internal_classes,
    "https://w3id.org/askwol/shapes/inventory/PropertyTarget": internal_properties,
    "https://w3id.org/askwol/shapes/inventory/ObjectPropertyTarget": internal_object_properties,
    "https://w3id.org/askwol/shapes/inventory/DatatypePropertyTarget": internal_datatype_properties,
    "https://w3id.org/askwol/shapes/inventory/PropertyOnlyTarget": internal_typed_properties,
}
