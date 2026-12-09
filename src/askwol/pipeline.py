"""Shared ontology validation pipeline.

The single place that parses a file and runs every check. Used by the
isolated worker process (``validate_worker.py``, spawned per request by the
web app) and directly by the CLI, so ``/validate``, ``/api/validate``, and
``askwol check`` can never drift into separate copies of the same logic.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Callable
from pathlib import Path

from rdflib import Literal, URIRef

from askwol.cache import OntologyCache
from askwol.definition_docs import check_definition_documentation
from askwol.imports_check import check_import_targets, declared_imports, skipped_imports
from askwol.input_utils import InputError, input_diagnostic
from askwol.internal_terms import check_internal_terms
from askwol.iri_scheme import check_iri_scheme
from askwol.iri_strategy import check_iri_strategy
from askwol.iri_utils import ontology_namespaces
from askwol.lang_tags import check_lang_tags
from askwol.license_check import check_license
from askwol.mermaid_diagram import build_mermaid
from askwol.metadata_validator import validate_ontology_metadata
from askwol.models import (
    InputDiagnostic,
    NamespaceCheck,
    NamespaceReport,
    Status,
    UnusedPrefix,
    ValidationReport,
)
from askwol.non_ontology_terms import check_non_ontology_terms
from askwol.parser import parse_ontology
from askwol.reasoner_checks import run_reasoner_checks
from askwol.resolver import DEFAULT_TIMEOUT, resolve_all_namespaces
from askwol.shacl_runner import shape_result_cache
from askwol.term_inventory import (
    check_datatypes,
    check_domains_ranges,
    check_term_inventory,
)
from askwol.term_validator import validate_terms

# Generous caps against pathological or oversized ontologies. Checked right
# after parsing, before any expensive check runs, so an oversized file fails
# fast instead of occupying a validation slot for the full job timeout.
MAX_TRIPLES = int(os.environ.get("ASKWOL_MAX_TRIPLES", "500000"))
MAX_NAMESPACES = int(os.environ.get("ASKWOL_MAX_NAMESPACES", "500"))
MAX_IMPORTS = int(os.environ.get("ASKWOL_MAX_IMPORTS", "200"))

OVERLAP_FETCHES = os.environ.get("ASKWOL_OVERLAP_FETCHES", "on").strip().lower() not in {
    "0", "off", "false", "no",
}

PhaseCallback = Callable[[str], None]


class OntologyTooLargeError(Exception):
    """Raised when a parsed ontology exceeds a configured size cap."""


def _noop_phase(_phase: str) -> None:
    pass


def _imported_definitions(graph, cache: OntologyCache) -> tuple[set[str], list[str]]:
    defined: set[str] = set()
    unresolved: list[str] = []
    for iri in declared_imports(graph):
        imported = cache.get(str(iri))
        if imported is None:
            unresolved.append(str(iri))
        else:
            defined.update(
                str(s) for s in imported.subjects(unique=True) if isinstance(s, URIRef)
            )
    return defined, unresolved


def _check_size_limits(parsed) -> None:
    if len(parsed.graph) > MAX_TRIPLES:
        raise OntologyTooLargeError(
            f"This ontology has {len(parsed.graph):,} triples, over the "
            f"{MAX_TRIPLES:,} limit. Try a smaller file."
        )
    if len(parsed.declared_prefixes) > MAX_NAMESPACES:
        raise OntologyTooLargeError(
            f"This ontology declares {len(parsed.declared_prefixes)} namespaces, "
            f"over the {MAX_NAMESPACES} limit."
        )
    if len(parsed.imports) > MAX_IMPORTS:
        raise OntologyTooLargeError(
            f"This ontology declares {len(parsed.imports)} owl:imports, "
            f"over the {MAX_IMPORTS} limit."
        )


def _skip_check(prefix: str, uri: str) -> NamespaceCheck:
    return NamespaceCheck(prefix=prefix, uri=uri, status=Status.SKIP, error="Resolution skipped")


def run_local_checks(parsed, report: ValidationReport) -> None:
    """Run every check that reads only the parsed ontology."""
    with shape_result_cache():
        report.lang_tags = check_lang_tags(parsed.graph, parsed.namespaces)
        report.ontology_metadata = validate_ontology_metadata(parsed.graph)
        report.license = check_license(parsed.graph)
        report.definition_docs = check_definition_documentation(parsed.graph)
        report.term_inventory = check_term_inventory(parsed.graph)
        report.domains_ranges = check_domains_ranges(parsed.graph)
        report.datatypes = check_datatypes(parsed.graph)
        report.iri_strategy = check_iri_strategy(parsed.graph)
        report.iri_scheme = check_iri_scheme(parsed.graph, parsed.namespaces)
        report.non_ontology_terms = check_non_ontology_terms(parsed.graph)


def _input_failure(report: ValidationReport, exc: Exception, source: str | Path) -> None:
    report.input_error = InputDiagnostic(**input_diagnostic(exc, source))
    # Preserve the legacy error list for existing clients and severity counts.
    report.parse_errors.append(report.input_error.message)


def _has_file_identifiers(graph) -> bool:
    for triple in graph:
        for term in triple:
            if isinstance(term, URIRef) and str(term).lower().startswith("file:"):
                return True
            if isinstance(term, Literal) and term.datatype and str(term.datatype).lower().startswith("file:"):
                return True
    return False


async def run_full_validation(
    source: str | Path,
    *,
    display_name: str | None = None,
    base_uri: str | None = None,
    format: str | None = None,
    include_mermaid: bool = True,
    skip_resolution: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
    cache: OntologyCache | None = None,
    phase: PhaseCallback = _noop_phase,
) -> tuple[ValidationReport, str]:
    """Parse and fully validate one ontology file.

    Args:
        source: Path to the ontology file to validate.
        display_name: Name shown in the report (e.g. the original URL or
            upload filename). Defaults to ``str(source)``.
        base_uri: The ontology's real published URI, for relative IRIs.
        format: Explicit RDF input syntax, overriding MIME/filename inference.
        include_mermaid: Whether to also build the class diagram.
        skip_resolution: Skip namespace/import HTTP resolution (offline mode).
        timeout: Per-HTTP-call timeout for source, context, namespace and import retrieval.
        cache: Ontology cache to reuse; a fresh one is created if omitted.
        phase: Called with a short phase name as the pipeline progresses,
            so a caller (e.g. the isolated worker) can report progress.

    Returns:
        The validation report and, if requested, a Mermaid diagram source.
    """
    cache = cache if cache is not None else OntologyCache()
    report = ValidationReport(file=display_name or str(source))

    phase("parsing")
    try:
        parse_options = {}
        if format is not None:
            parse_options["format"] = format
        if timeout != DEFAULT_TIMEOUT:
            parse_options["timeout"] = timeout
        parsed = parse_ontology(source, base_uri=base_uri, allow_network=not skip_resolution, **parse_options)
    except Exception as exc:  # noqa: BLE001 -- parser plugins expose several exception families.
        _input_failure(report, exc, source)
        return report, ""

    try:
        _check_size_limits(parsed)
    except OntologyTooLargeError as exc:
        _input_failure(report, InputError("resource_limit", str(exc)), source)
        return report, ""

    if _has_file_identifiers(parsed.graph):
        report.input_warnings.append(
            "Some RDF identifiers use file:// URIs and depend on a local or temporary file location. "
            "For resources intended to have published IRIs, declare an absolute @base (Turtle) or "
            "xml:base (RDF/XML), or supply --base-uri (CLI) or base_uri (API/upload)."
        )

    mermaid = build_mermaid(parsed.graph, parsed.namespaces) if include_mermaid else ""

    for pfx, uri in parsed.declared_prefixes.items():
        if pfx not in parsed.used_prefixes:
            report.unused_prefixes.append(UnusedPrefix(prefix=pfx, uri=uri))

    if skip_resolution:
        report.imports = skipped_imports(parsed.graph)
        phase("checks")
        run_local_checks(parsed, report)
        report.internal_terms = check_internal_terms(
            parsed.graph, set(), [], declared_imports(parsed.graph),
        )
        phase("reasoner")
        report.reasoner = run_reasoner_checks(parsed.graph)
        for prefix, uri in parsed.namespaces.items():
            report.namespaces.append(
                NamespaceReport(prefix=prefix, uri=uri, resolution=_skip_check(prefix, uri))
            )
        phase("done")
        return report, mermaid

    # Only resolve and report namespaces that have subject-position terms
    active_ns = {pfx: uri for pfx, uri in parsed.namespaces.items()
                 if parsed.terms_by_namespace.get(pfx)}

    if not OVERLAP_FETCHES:
        phase("imports")
        report.imports = await check_import_targets(
            declared_imports(parsed.graph), cache, timeout=timeout
        )
        phase("checks")
        run_local_checks(parsed, report)
        imported_terms, broken_imports = _imported_definitions(parsed.graph, cache)
        report.internal_terms = check_internal_terms(
            parsed.graph, imported_terms, broken_imports, [],
        )
        phase("reasoner")
        report.reasoner = run_reasoner_checks(parsed.graph)
        phase("namespaces")
        ns_checks = await resolve_all_namespaces(active_ns, cache, timeout=timeout)
    else:
        declared = declared_imports(parsed.graph)
        imported = set(declared)
        shared_ns = {pfx: uri for pfx, uri in active_ns.items() if uri in imported}
        separate_ns = {pfx: uri for pfx, uri in active_ns.items() if pfx not in shared_ns}
        phase("imports")
        fetching_imports = asyncio.create_task(
            check_import_targets(declared, cache, timeout=timeout)
        )
        fetching_namespaces = asyncio.create_task(
            resolve_all_namespaces(separate_ns, cache, timeout=timeout)
        )
        try:
            phase("checks")
            await asyncio.to_thread(run_local_checks, parsed, report)
            report.imports = await fetching_imports
            imported_terms, broken_imports = _imported_definitions(parsed.graph, cache)
            report.internal_terms = check_internal_terms(
                parsed.graph, imported_terms, broken_imports, [],
            )
            phase("reasoner")
            report.reasoner = await asyncio.to_thread(run_reasoner_checks, parsed.graph)
            phase("namespaces")
            ns_checks = await fetching_namespaces
            if shared_ns:
                ns_checks += await resolve_all_namespaces(shared_ns, cache, timeout=timeout)
        except BaseException:
            fetching_imports.cancel()
            fetching_namespaces.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.gather(fetching_imports, fetching_namespaces, return_exceptions=True)
            raise

    own_ns = ontology_namespaces(parsed.graph)
    ns_check_map = {c.uri: c for c in ns_checks}

    # Skip the ontology's own namespace: its terms are already covered by the
    # internal-terms and term-inventory checks, not "externally reused" terms.
    for prefix, uri in active_ns.items():
        ns_check = ns_check_map[uri]
        local_names = parsed.terms_by_namespace.get(prefix, set())
        term_checks = [] if uri in own_ns else validate_terms(prefix, uri, local_names, cache)
        report.namespaces.append(
            NamespaceReport(prefix=prefix, uri=uri, resolution=ns_check, terms=term_checks)
        )

    phase("done")
    return report, mermaid
