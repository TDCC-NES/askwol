"""Check that internal classes and properties have labels and comments.

Label and comment presence (including the owl:inverseOf exemption) is
checked by running the ontology through pyshacl against
shapes/definition_documentation.ttl; this module gathers the candidate terms
(for the total/type-per-term summary) and folds the SHACL results in.
"""

from __future__ import annotations

from rdflib import Graph, URIRef
from rdflib.namespace import OWL, RDF, RDFS

from askwol.deprecation import deprecation_marker
from askwol.iri_utils import is_external as _is_external, local_name as _local_name, ontology_namespaces as _ontology_namespaces
from askwol.models import DefinitionDocumentationCheck, DefinitionDocumentationIssue, DefinitionDocumentationReport, Status
from askwol.shacl_runner import run_shapes

_SHAPES_FILE = "definition_documentation.ttl"

CLASS_TYPES = {
    OWL.Class,
    RDFS.Class,
}

PROPERTY_TYPES = {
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
}


def check_definition_documentation(graph: Graph) -> DefinitionDocumentationReport:
    """Check internal classes and properties for labels and comments."""

    candidates: dict[URIRef, str] = {}
    for subject, rdf_type in graph.subject_objects(RDF.type):
        if not isinstance(subject, URIRef):
            continue
        if rdf_type in CLASS_TYPES:
            candidates[subject] = "Class"
        elif rdf_type in PROPERTY_TYPES:
            candidates[subject] = "Property"

    ontology_namespaces = _ontology_namespaces(graph)

    # Index SHACL violations by focus node and shape name ("Label"/"Comment").
    # A term absent from this map for a given name satisfied that shape.
    violations: dict[str, dict[str, str]] = {}
    for result in run_shapes(graph, _SHAPES_FILE):
        if result.name in ("Label", "Comment"):
            violations.setdefault(result.focus_node, {})[result.name] = result.message

    checks: list[DefinitionDocumentationCheck] = []
    issues: list[DefinitionDocumentationIssue] = []
    total = 0
    documented = 0

    for subject, term_type in sorted(candidates.items(), key=lambda item: str(item[0])):
        uri = str(subject)
        if ontology_namespaces:
            # The ontology's own namespace wins, even when it is a well-known
            # vocabulary (e.g. validating FOAF itself). Only terms outside the
            # own namespace are treated as reused/external.
            if not any(uri.startswith(ns) for ns in ontology_namespaces):
                continue
        elif _is_external(uri):
            # No owl:Ontology declaration: fall back to excluding well-known vocabularies.
            continue

        total += 1
        marker = deprecation_marker(graph, subject)
        node_violations = violations.get(uri, {})
        has_label = "Label" not in node_violations
        has_comment = "Comment" not in node_violations
        if marker:
            documented += int(has_label and has_comment)
            checks.append(
                DefinitionDocumentationCheck(
                    term=uri,
                    display_name=_local_name(uri),
                    term_type=term_type,
                    has_label=has_label,
                    has_comment=has_comment,
                    status=Status.OK,
                    message="Deprecated; documentation recommendations are waived.",
                    deprecated=marker,
                )
            )
            continue

        missing: list[str] = []
        if not has_label:
            missing.append("label")
        if not has_comment:
            missing.append("comment")

        if missing:
            names = {"label": "a label", "comment": "a comment"}
            message = "Missing " + " and ".join(names[item] for item in missing) + "."
            issues.append(
                DefinitionDocumentationIssue(
                    term=uri,
                    display_name=_local_name(uri),
                    term_type=term_type,
                    missing=missing,
                    message=message,
                )
            )
            checks.append(
                DefinitionDocumentationCheck(
                    term=uri,
                    display_name=_local_name(uri),
                    term_type=term_type,
                    has_label=has_label,
                    has_comment=has_comment,
                    status=Status.WARN,
                    message=message,
                )
            )
        else:
            documented += 1
            checks.append(
                DefinitionDocumentationCheck(
                    term=uri,
                    display_name=_local_name(uri),
                    term_type=term_type,
                    has_label=True,
                    has_comment=True,
                    status=Status.OK,
                    message="Complete.",
                )
            )

    return DefinitionDocumentationReport(
        total_definitions=total,
        documented_definitions=documented,
        checks=checks,
        issues=issues,
    )
