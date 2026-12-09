"""Lightweight OWL reasoner checks for the current ontology graph only."""

from __future__ import annotations

from itertools import combinations, combinations_with_replacement

import reasonable
from rdflib import Graph, Literal, URIRef
from rdflib.collection import Collection
from rdflib.namespace import OWL, RDF, RDFS

from askwol.iri_utils import EXTERNAL_NAMESPACES, ontology_namespaces as _ontology_namespaces
from askwol.models import ReasonerCheck, ReasonerReport, Status

CLASS_TYPES = {OWL.Class, RDFS.Class}


def _members(graph: Graph, node: object) -> list[object] | None:
    if node is None:
        return None
    try:
        return list(Collection(graph, node))
    except (ValueError, TypeError):
        return None


def _restricted_classes(graph: Graph, expression: object) -> set[object]:
    classes = {expression}
    classes.update(graph.subjects(OWL.equivalentClass, expression))
    classes.update(graph.subjects(RDFS.subClassOf, expression))
    classes.update(graph.objects(expression, OWL.equivalentClass))
    return classes


def _intersection_members(graph: Graph, node: object, seen: set[object]) -> list[object]:
    members: list[object] = []
    for member in _members(graph, node) or []:
        if member in seen:
            continue
        seen.add(member)
        nested = graph.value(member, OWL.intersectionOf)
        if nested is None or isinstance(member, URIRef):
            members.append(member)
        if nested is not None:
            members.extend(_intersection_members(graph, nested, seen))
    return members


def intersection_subsumption(graph: Graph) -> list[tuple[object, object, object]]:
    derived: list[tuple[object, object, object]] = []
    for expression, node in graph.subject_objects(OWL.intersectionOf):
        members = _intersection_members(graph, node, set())
        for cls in _restricted_classes(graph, expression):
            if isinstance(cls, URIRef):
                derived.extend((cls, RDFS.subClassOf, member) for member in members)
    return derived


def _different_pairs(graph: Graph) -> set[tuple[object, object]]:
    pairs: set[tuple[object, object]] = set()
    for left, right in graph.subject_objects(OWL.differentFrom):
        if isinstance(left, URIRef) and isinstance(right, URIRef):
            pairs.add((left, right))
    for node in graph.subjects(RDF.type, OWL.AllDifferent):
        for predicate in (OWL.members, OWL.distinctMembers):
            for listed in graph.objects(node, predicate):
                uris = [item for item in _members(graph, listed) or [] if isinstance(item, URIRef)]
                pairs.update(combinations(uris, 2))
    return pairs


def _key_collisions(graph: Graph, different: set[tuple[object, object]]) -> list[str]:
    keyed: list[tuple[object, list[object]]] = []
    for cls, node in graph.subject_objects(OWL.hasKey):
        properties = _members(graph, node)
        if not properties or not all(isinstance(prop, URIRef) for prop in properties):
            continue
        keyed.append((cls, properties))
    if not keyed:
        return []
    found: set[str] = set()
    for left, right in different:
        for cls, properties in keyed:
            if (left, RDF.type, cls) not in graph or (right, RDF.type, cls) not in graph:
                continue
            if all(
                set(graph.objects(left, prop)) & set(graph.objects(right, prop))
                for prop in properties
            ):
                found.update((str(left), str(right)))
    return sorted(found)


def _cardinality_contradictions(graph: Graph, different: set[tuple[object, object]]) -> list[str]:
    found: set[str] = set()
    for predicate in (OWL.maxCardinality, OWL.maxQualifiedCardinality):
        for expression, limit in graph.subject_objects(predicate):
            prop = graph.value(expression, OWL.onProperty)
            if prop is None or not isinstance(limit, Literal):
                continue
            try:
                allowed = int(limit)
            except (TypeError, ValueError):
                continue
            if allowed not in (0, 1):
                continue
            on_class = graph.value(expression, OWL.onClass)
            if predicate == OWL.maxQualifiedCardinality and on_class is None:
                continue
            for cls in _restricted_classes(graph, expression):
                for individual in graph.subjects(RDF.type, cls):
                    if not isinstance(individual, URIRef):
                        continue
                    values = [
                        value for value in graph.objects(individual, prop)
                        if on_class is None or (value, RDF.type, on_class) in graph
                    ]
                    if allowed == 0 and values:
                        found.add(str(individual))
                    elif allowed == 1 and any(
                        (one, other) in different or (other, one) in different
                        for one, other in combinations(values, 2)
                    ):
                        found.add(str(individual))
    return sorted(found)


def _plural(count: int, singular: str, plural: str) -> str:
    return singular if count == 1 else plural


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
    for triple in intersection_subsumption(graph):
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

    different = _different_pairs(closure)
    key_collisions = _key_collisions(closure, different)
    cardinality_contradictions = _cardinality_contradictions(closure, different)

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
    if inconsistent_individuals and (key_collisions or cardinality_contradictions):
        overall_status = Status.FAIL
        overall_message = (
            "The current ontology has contradictions of more than one kind - see the rows below."
        )
    elif inconsistent_individuals:
        overall_status = Status.FAIL
        overall_message = (
            "The current ontology has inconsistent named individual(s) - see "
            "'Inconsistent individuals' below."
        )
    elif key_collisions or cardinality_contradictions:
        overall_status = Status.FAIL
        overall_message = (
            "The current ontology contradicts one of its own key or cardinality "
            "restrictions - see the rows below."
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
            "No findings from the selected contradiction checks. "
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

    if key_collisions:
        checks.append(
            ReasonerCheck(
                key="key_collisions",
                label="Key collisions",
                status=Status.FAIL,
                message=(
                    f"Found {len(key_collisions)} named "
                    f"{_plural(len(key_collisions), 'individual', 'individuals')} sharing every "
                    f"owl:hasKey value with an individual declared owl:differentFrom: "
                    f"{', '.join(key_collisions)}."
                ),
            )
        )
    else:
        checks.append(
            ReasonerCheck(
                key="key_collisions",
                label="Key collisions",
                status=Status.OK,
                message="No owl:hasKey value is shared by individuals declared owl:differentFrom.",
            )
        )

    if cardinality_contradictions:
        checks.append(
            ReasonerCheck(
                key="cardinality_contradictions",
                label="Cardinality contradictions",
                status=Status.FAIL,
                message=(
                    f"Found {len(cardinality_contradictions)} named "
                    f"{_plural(len(cardinality_contradictions), 'individual', 'individuals')} with more "
                    f"property values than a maximum cardinality restriction allows: "
                    f"{', '.join(cardinality_contradictions)}."
                ),
            )
        )
    else:
        checks.append(
            ReasonerCheck(
                key="cardinality_contradictions",
                label="Cardinality contradictions",
                status=Status.OK,
                message=(
                    "No named individual has more property values than a limit of zero or "
                    "one allows."
                ),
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
        consistent=(
            False
            if inconsistent_individuals or key_collisions or cardinality_contradictions
            else None
        ),
        inconsistent_individuals=inconsistent_individuals,
        key_collisions=key_collisions,
        cardinality_contradictions=cardinality_contradictions,
        unsatisfiable_classes=unsatisfiable_classes,
        checks=checks,
    )
