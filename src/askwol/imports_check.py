"""Check that declared owl:imports targets actually resolve.

Whether you *should* import a given vocabulary is a modelling judgement
call this tool does not second-guess. What is objectively checkable is
whether the imports you already declared are live: each declared IRI is
fetched over HTTP and parsed as RDF, exactly like the namespace check.
"""

from __future__ import annotations

from collections.abc import Callable

from rdflib import OWL, Graph, URIRef

from askwol.cache import OntologyCache
from askwol.models import ImportsCheck, ImportsReport, NamespaceCheck, Status
from askwol.resolver import (
    DEFAULT_TIMEOUT,
    NOT_HTTP_IMPORT,
    is_http_iri,
    resolve_all_namespaces,
)


def declared_imports(graph: Graph) -> list[str]:
    """Distinct owl:imports target IRIs, in the order they appear."""
    declared: list[str] = []
    seen: set[str] = set()
    for o in graph.objects(None, OWL.imports):
        if isinstance(o, URIRef):
            val = str(o).strip()
            if val and val not in seen:
                seen.add(val)
                declared.append(val)
    return declared


def skipped_imports(graph: Graph) -> ImportsReport:
    """The imports report for an offline run: every declared import, unresolved."""
    checks = [
        ImportsCheck(
            iri=iri,
            resolution=NamespaceCheck(prefix=iri, uri=iri, status=Status.SKIP, error="Resolution skipped"),
        )
        for iri in declared_imports(graph)
    ]
    return ImportsReport(status=Status.SKIP if checks else Status.OK, checks=checks)


def _not_retrievable(iri: str) -> NamespaceCheck:
    return NamespaceCheck(prefix=iri, uri=iri, status=Status.FAIL, error=NOT_HTTP_IMPORT)


async def check_imports(
    graph: Graph,
    cache: OntologyCache,
    timeout: float = DEFAULT_TIMEOUT,
    *,
    on_resolved: Callable[[str, str], None] | None = None,
) -> ImportsReport:
    """Resolve every declared owl:imports target and report broken ones."""
    return await check_import_targets(
        declared_imports(graph), cache, timeout=timeout, on_resolved=on_resolved,
    )


async def check_import_targets(
    declared: list[str],
    cache: OntologyCache,
    timeout: float = DEFAULT_TIMEOUT,
    on_resolved: Callable[[str, str], None] | None = None,
) -> ImportsReport:
    """Imports report for targets already read off graph."""
    if not declared:
        return ImportsReport(status=Status.OK, checks=[])

    retrievable: list[str] = []
    for iri in declared:
        if is_http_iri(iri):
            retrievable.append(iri)
        elif on_resolved is not None:
            on_resolved(iri, iri)
    resolutions: list[NamespaceCheck] = []
    if retrievable:
        resolutions = await resolve_all_namespaces(
            {iri: iri for iri in retrievable}, cache, timeout=timeout,
            use_known_terms=False, on_resolved=on_resolved,
        )
    for resolution in resolutions:
        if resolution.status in (Status.OK, Status.WARN) and resolution.is_valid_rdf is not True:
            resolution.status = Status.FAIL
            resolution.error = "Import did not provide parseable RDF."
        elif resolution.status == Status.OK and resolution.discovery_note:
            resolution.status = Status.WARN
            resolution.discovery_note += (
                " For owl:imports, confirm that the declared import URL serves RDF "
                "directly, by content negotiation, or by an HTTP redirect."
            )
    resolved = {r.uri: r for r in resolutions}
    checks = [
        ImportsCheck(iri=iri, resolution=resolved.get(iri) or _not_retrievable(iri))
        for iri in declared
    ]
    statuses = {c.resolution.status for c in checks}
    status = Status.FAIL if Status.FAIL in statuses else Status.WARN if Status.WARN in statuses else Status.OK
    return ImportsReport(status=status, checks=checks)
