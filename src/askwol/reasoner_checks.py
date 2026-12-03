"""Lightweight OWL reasoner checks for the current ontology graph only."""

from __future__ import annotations

from itertools import combinations, combinations_with_replacement

import reasonable
from rdflib import Graph, URIRef
from rdflib.collection import Collection
from rdflib.namespace import OWL, RDF, RDFS

from askwol.iri_utils import EXTERNAL_NAMESPACES, ontology_namespaces as _ontology_namespaces
from askwol.models import ReasonerCheck, ReasonerReport, Status

CLASS_TYPES = {OWL.Class, RDFS.Class}


def _is_internal(uri: str, ontology_namespaces: set[str]) -> bool:
    if ontology_namespaces:
        # Own namespace wins even when it is a well-known vocabulary.
        return any(uri.startswith(ns) for ns in ontology_namespaces)
    return not any(uri.startswith(ns) for ns in EXTERNAL_NAMESPACES)


def _disjoint_pairs(graph: Graph) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()

    for left, right in graph.subject_objects(OWL.disjointWith):
        if isinstance(left, URIRef) and isinstance(right, URIRef):
            pairs.add((str(left), str(right)))
            pairs.add((str(right), str(left)))

    for node in graph.subjects(RDF.type, OWL.AllDisjointClasses):
        members = graph.value(node, OWL.members)
        if members is None:
            continue
        uris = [item for item in Collection(graph, members) if isinstance(item, URIRef)]
        for left, right in combinations(uris, 2):
            pairs.add((str(left), str(right)))
            pairs.add((str(right), str(left)))

    return pairs


def _contradictory_classes(classes: set[str], disjoint: set[tuple[str, str]]) -> bool:
    """Whether membership in these named classes is impossible."""
    return str(OWL.Nothing) in classes or any(
        (left, right) in disjoint
        for left, right in combinations_with_replacement(sorted(classes), 2)
    )


def owl_rl_closure(graph: Graph) -> Graph:
    """Copy of `graph` with OWL 2 RL entailments added."""
    closure = Graph()
    for triple in graph:
        closure.add(triple)
    reasoner = reasonable.PyReasoner()
    reasoner.from_graph(closure)
    for triple in reasoner.reason():
        closure.add(triple)
    return closure


def run_reasoner_checks(graph: Graph) -> ReasonerReport:
    """Check selected named-class contradictions using OWL RL/RDF closure.

    This intentionally does not follow owl:imports. It reasons only over the
    triples present in the uploaded ontology. Individual findings cover named
    resources, including punned schema terms, regardless of their namespace.
    Passing these checks does not establish consistency or OWL 2 DL conformance.
    """
    closure = owl_rl_closure(graph)

    ontology_namespaces = _ontology_namespaces(closure)
    disjoint = _disjoint_pairs(closure)

    inconsistent_individuals: list[str] = []
    seen_individuals = sorted(
        {
            subject
            for subject in closure.subjects(RDF.type)
            if isinstance(subject, URIRef)
        },
        key=str,
    )
    for individual in seen_individuals:
        types = {str(obj) for obj in closure.objects(individual, RDF.type) if isinstance(obj, URIRef)}
        if _contradictory_classes(types, disjoint):
            inconsistent_individuals.append(str(individual))

    unsatisfiable_classes: list[str] = []
    named_classes = sorted(
        {
            subject
            for subject, rdf_type in closure.subject_objects(RDF.type)
            if isinstance(subject, URIRef) and rdf_type in CLASS_TYPES and _is_internal(str(subject), ontology_namespaces)
        },
        key=str,
    )
    for cls in named_classes:
        superclasses = {str(cls)}
        superclasses.update(str(obj) for obj in closure.objects(cls, RDFS.subClassOf) if isinstance(obj, URIRef))
        if _contradictory_classes(superclasses, disjoint):
            unsatisfiable_classes.append(str(cls))

    # "Reasoning scope" is metadata about how the check is run (already shown
    # in the section subtitle), not a check result. Don't list it as a check.
    checks: list[ReasonerCheck] = []

    # Facet 1: overall rollup verdict (the more severe of the two facets below).
    if inconsistent_individuals:
        overall_status = Status.FAIL
        overall_message = (
            "The current ontology has inconsistent named individual(s) - see "
            "'Inconsistent individuals' below."
        )
    elif unsatisfiable_classes:
        overall_status = Status.WARN
        overall_message = (
            "The current ontology has unsatisfiable named class(es) - see "
            "'Unsatisfiable classes' below."
        )
    else:
        overall_status = Status.OK
        overall_message = (
            "No findings from the selected disjoint-class and owl:Nothing checks. "
            "Consistency is not established."
        )
    checks.append(
        ReasonerCheck(
            key="ontology_consistency",
            label="Logical findings",
            status=overall_status,
            message=overall_message,
        )
    )

    # Facet 2: inconsistent individuals, always its own row.
    if inconsistent_individuals:
        checks.append(
            ReasonerCheck(
                key="inconsistent_individuals",
                label="Inconsistent individuals",
                status=Status.FAIL,
                message=f"Found {len(inconsistent_individuals)} inconsistent named individual(s): {', '.join(inconsistent_individuals)}.",
            )
        )
    else:
        checks.append(
            ReasonerCheck(
                key="inconsistent_individuals",
                label="Inconsistent individuals",
                status=Status.OK,
                message="No disjoint-class or owl:Nothing contradictions detected among named individuals.",
            )
        )

    # Facet 3: unsatisfiable classes, always its own row (with a summary row
    # even when unsatisfiable classes are found, for symmetry with facet 2).
    if unsatisfiable_classes:
        checks.append(
            ReasonerCheck(
                key="unsatisfiable_classes",
                label="Unsatisfiable classes",
                status=Status.WARN,
                message=f"Found {len(unsatisfiable_classes)} unsatisfiable named class(es): {', '.join(unsatisfiable_classes)}.",
            )
        )
    else:
        checks.append(
            ReasonerCheck(
                key="unsatisfiable_classes",
                label="Unsatisfiable classes",
                status=Status.OK,
                message="No unsatisfiable named classes detected by these checks.",
            )
        )

    return ReasonerReport(
        scoped_to_current_ontology=True,
        imports_followed=False,
        consistent=False if inconsistent_individuals else None,
        inconsistent_individuals=inconsistent_individuals,
        unsatisfiable_classes=unsatisfiable_classes,
        checks=checks,
    )
