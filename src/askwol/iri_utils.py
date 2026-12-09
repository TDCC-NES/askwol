"""Shared IRI helpers used across the internal-term checks.

Splitting a URI into its namespace/local-name parts and recognising
well-known external vocabularies are needed by several checks
(definitions, internal terms, non-ontology terms, term inventory, reasoner
checks). This module is the single source of truth for both, so the
external-vocabulary allowlist only has to be updated in one place.
"""

from __future__ import annotations

from collections import Counter
from urllib.parse import urlsplit

from rdflib import Graph, URIRef
from rdflib.namespace import OWL, RDF

# Well-known vocabularies that are reused, not defined, by an ontology.
# Terms from these namespaces are excluded from "own namespace" checks
# (definition docs, internal terms, term inventory, ...) even when there
# is no owl:Ontology declaration to determine the ontology's own namespace.
EXTERNAL_NAMESPACES = (
    "http://www.w3.org/2002/07/owl#",
    "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "http://www.w3.org/2000/01/rdf-schema#",
    "http://www.w3.org/2001/XMLSchema#",
    "http://www.w3.org/XML/1998/namespace",
    "http://www.w3.org/2004/02/skos/core#",
    "http://www.w3.org/ns/prov#",
    "http://purl.org/dc/terms/",
    "http://purl.org/dc/elements/1.1/",
    "http://xmlns.com/foaf/0.1/",
    "https://schema.org/",
    "http://schema.org/",
    "http://www.w3.org/ns/shacl#",
    "http://www.w3.org/2006/time#",
    "http://www.w3.org/ns/dcat#",
    "http://www.opengis.net/ont/geosparql#",
    "http://wikiba.se/ontology#",
)


def namespace_of(uri: str) -> str:
    """Return the namespace part of a URI (up to and including # or the last /)."""
    if "#" in uri:
        return uri.rsplit("#", 1)[0] + "#"
    if "/" in uri:
        return uri.rsplit("/", 1)[0] + "/"
    return uri


def local_name(uri: str) -> str:
    """Return the local-name part of a URI (after # or the last /)."""
    if "#" in uri:
        return uri.rsplit("#", 1)[1]
    if "/" in uri:
        return uri.rstrip("/").rsplit("/", 1)[1]
    return uri


def is_external(uri: str) -> bool:
    """True if a URI belongs to one of the well-known EXTERNAL_NAMESPACES."""
    return any(uri.startswith(ns) for ns in EXTERNAL_NAMESPACES)


def ontology_stems(graph: Graph) -> set[str]:
    """Return each declared owl:Ontology subject's URI with any trailing
    "#"/"/" separator stripped, e.g. "http://example.org/onto" whether the
    subject was declared as that bare URI, "...onto#", or "...onto/".

    Unlike `ontology_namespaces`, this keeps each declared ontology distinct
    instead of merging them into one set, and never falls back to
    `namespace_of`'s broader path-stripping. Callers that need to build the
    hash and slash namespace candidates *per declared ontology* (e.g.
    iri_strategy.py, which must not let one base IRI's style contaminate
    another's) should use this instead.
    """
    return {
        str(s).rstrip("#/") for s in graph.subjects(RDF.type, OWL.Ontology) if isinstance(s, URIRef)
    }


_OBO_FILE_SUFFIXES = ("owl", "obo", "ttl", "rdf")


def _obo_term_namespace(graph: Graph, ontology_iri: str) -> str | None:
    """OBO term prefix of ontology IRI such as `.../rxno.owl`."""
    base, separator, filename = ontology_iri.rpartition("/")
    stem, dot, extension = filename.rpartition(".")
    if not separator or not dot or not stem or extension.lower() not in _OBO_FILE_SUFFIXES:
        return None
    candidate = f"{base}/{stem.upper()}_"
    for subject in graph.subjects():
        if isinstance(subject, URIRef) and str(subject).startswith(candidate):
            return candidate
    return None


def ontology_namespaces(graph: Graph, *, include_obo: bool = True) -> set[str]:
    """Infer conservative, separator-bounded term namespaces from ontology IRIs.

    Preserve an existing fragment or trailing slash namespace; otherwise try
    ``ontologyIRI#`` and ``ontologyIRI/``. An ontology IRI identifies an ontology,
    not its term namespace, so this heuristic deliberately excludes parent paths
    and bare string prefixes that would claim unrelated neighbouring resources.
    Keep the standalone SHACL targets in step with this rule.
    """
    namespaces: set[str] = set()
    for subject in graph.subjects(RDF.type, OWL.Ontology):
        if not isinstance(subject, URIRef):
            continue
        uri = str(subject)
        if "#" in uri:
            namespaces.add(uri.split("#", 1)[0] + "#")
        elif uri.endswith("/"):
            namespaces.add(uri)
        else:
            namespaces.update((uri + "#", uri + "/"))
        if include_obo:
            obo = _obo_term_namespace(graph, uri)
            if obo:
                namespaces.add(obo)
    return namespaces


def term_namespaces(graph: Graph) -> set[str]:
    """Namespaces this document's own terms sit in."""
    candidates = ontology_namespaces(graph)
    if not candidates:
        return candidates
    ontologies = {
        str(subject)
        for subject in graph.subjects(RDF.type, OWL.Ontology)
        if isinstance(subject, URIRef)
    }
    typed = {
        str(subject)
        for subject in graph.subjects(RDF.type, None, unique=True)
        if isinstance(subject, URIRef) and str(subject) not in ontologies
    }
    if not typed or any(uri.startswith(ns) for ns in candidates for uri in typed):
        return candidates
    own = [uri for uri in typed if not is_external(uri)]
    if not own:
        return candidates
    hosts = Counter(urlsplit(uri).netloc for uri in own)
    host = hosts.most_common(1)[0][0]
    return {namespace_of(uri) for uri in own if urlsplit(uri).netloc == host} or candidates
