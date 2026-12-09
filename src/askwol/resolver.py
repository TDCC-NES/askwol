"""Resolve namespace URIs via HTTP and cache the resulting RDF graphs."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable

import httpx
from rdflib import Graph

from askwol.cache import OntologyCache
from askwol.models import NamespaceCheck, Status
from askwol.network import (
    DEFAULT_TIMEOUT as DEFAULT_TIMEOUT,
    SSRFBlockedError as SSRFBlockedError,
    _is_unsafe_ip as _is_unsafe_ip,
    block_private_network_requests,
)
from askwol.rdf_io import parse_rdf_bytes
from askwol.result_cache import env_positive_number
from askwol.term_validator import KNOWN_TERMS


def _friendly_error(exc: httpx.HTTPError | httpx.InvalidURL) -> str:
    """Turn a raw httpx exception into a short, user-friendly message."""
    if isinstance(exc, SSRFBlockedError):
        return str(exc)
    if isinstance(exc, ValueError) or any(
        isinstance(error, httpx.InvalidURL) for error in (exc, exc.__cause__, exc.__context__)
    ):
        return "Invalid document URL  -  check the namespace or import URL and any server redirects"
    msg = str(exc)
    if "nodename nor servname" in msg or "Name or service not known" in msg:
        return "Server not found  -  the domain name could not be resolved"
    if isinstance(exc, httpx.TimeoutException) or "timed out" in msg.lower():
        return "Connection timed out  -  the server did not respond in time"
    if "Connection refused" in msg:
        return "Connection refused  -  the server is not accepting connections"
    if "SSL" in msg or "certificate" in msg.lower():
        return "SSL/TLS error  -  could not establish a secure connection"
    if isinstance(exc, httpx.TooManyRedirects) or "Too many redirects" in msg:
        return "Too many redirects  -  the server kept redirecting"
    return f"Could not connect to the server ({type(exc).__name__})"


def _friendly_http_status(code: int) -> str:
    """Return a user-friendly description for an HTTP error status code."""
    descriptions = {
        400: "Bad request",
        401: "Authentication required",
        403: "Access denied",
        404: "Not found  -  the namespace URL does not exist on this server",
        405: "Method not allowed",
        406: "Server cannot provide RDF for this namespace",
        408: "Request timed out",
        410: "Gone  -  the resource has been permanently removed",
        429: "Too many requests  -  try again later",
        500: "Internal server error",
        502: "Bad gateway",
        503: "Service unavailable  -  the server may be down for maintenance",
        504: "Gateway timeout",
    }
    desc = descriptions.get(code, "Server error")
    return f"HTTP {code}  -  {desc}"


# Namespace URIs whose servers don't support content negotiation.
# Maps the namespace (without fragment) to a direct RDF download URL.
NAMESPACE_REDIRECTS: dict[str, str] = {
    "http://www.opengis.net/ont/geosparql#":
        "https://raw.githubusercontent.com/opengeospatial/geosemantics-semantic-resources/"
        "refs/heads/main/resources/geosparql-swg/geosparql-1.1/ontologies/geo.ttl",
}

# Ordered list of Accept headers to try  -  most specific first
RDF_ACCEPT_HEADERS = [
    "text/turtle",
    "application/rdf+xml",
    "application/n-triples",
    "application/ld+json",
]

RDF_ACCEPT = ", ".join(
    f"{ct};q={1.0 - i * 0.1:.1f}" for i, ct in enumerate(RDF_ACCEPT_HEADERS)
)

MAX_CONCURRENT = 10

PROBE_TIMEOUT = env_positive_number("ASKWOL_PROBE_TIMEOUT", 10.0)

COMMON_NAMESPACES: tuple[str, ...] = (
    "http://www.w3.org/2004/02/skos/core#",
    "http://www.w3.org/2000/01/rdf-schema#",
    "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "http://www.w3.org/2002/07/owl#",
    "http://purl.org/dc/terms/",
    "http://purl.org/dc/elements/1.1/",
    "http://xmlns.com/foaf/0.1/",
    "http://www.w3.org/ns/prov#",
    "http://www.w3.org/ns/dcat#",
    "http://www.w3.org/ns/shacl#",
    "http://www.w3.org/ns/org#",
    "http://www.w3.org/ns/sosa/",
    "http://www.w3.org/ns/ssn/",
    "http://www.w3.org/2006/time#",
    "http://www.w3.org/2006/vcard/ns#",
    "https://schema.org/",
    "http://schema.org/",
    "http://www.opengis.net/ont/geosparql#",
    "http://purl.org/vocab/vann/",
    "http://qudt.org/schema/qudt/",
    "http://qudt.org/vocab/unit/",
    "http://www.geneontology.org/formats/oboInOwl#",
    "http://www.w3.org/2003/06/sw-vocab-status/ns#",
    "http://purl.org/ontology/bibo/",
    "http://www.w3.org/ns/adms#",
)

NOT_HTTP_IRI = "Not an http(s) IRI"
NOT_HTTP_IMPORT = NOT_HTTP_IRI


def is_http_iri(uri: str) -> bool:
    """Whether this IRI can be dereferenced."""
    return uri.lower().startswith(("http://", "https://"))


# Patterns to find RDF links in HTML responses
_LINK_RE = re.compile(
    r'<link[^>]+href=["\']([^"\']+)["\'][^>]*type=["\']'
    r'(application/rdf\+xml|text/turtle|application/n-triples|application/ld\+json)'
    r'["\']',
    re.IGNORECASE,
)
_LINK_RE_REV = re.compile(
    r'<link[^>]+type=["\']'
    r'(application/rdf\+xml|text/turtle|application/n-triples|application/ld\+json)'
    r'["\'][^>]*href=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
# Also look for <a> links to .ttl, .rdf, .owl, .nt, .jsonld files
_RDF_FILE_RE = re.compile(
    r'href=["\']([^"\']+\.(?:ttl|rdf|owl|nt|n3|jsonld))["\']',
    re.IGNORECASE,
)


async def resolve_namespace(
    prefix: str,
    uri: str,
    client: httpx.AsyncClient,
    cache: OntologyCache,
) -> NamespaceCheck:
    """Resolve a single namespace URI and try to parse its RDF content.

    Strategy:
    1. Request with RDF Accept headers
    2. If response is RDF, parse it
    3. If response is HTML, scan for <link> tags or .ttl/.rdf/.owl file links
    4. Try fetching each discovered RDF link
    """
    cached = cache.get_resolution(uri, prefix)
    if cached is not None:
        return cached

    if not is_http_iri(uri):
        result = NamespaceCheck(prefix=prefix, uri=uri, status=Status.SKIP, error=NOT_HTTP_IRI)
        cache.put(uri, graph=None, resolution=result)
        return result

    timeout = client.timeout.read

    # If we have a known redirect URL, try it first
    redirect_url = NAMESPACE_REDIRECTS.get(uri)
    if redirect_url:
        try:
            rdr_resp = await client.get(redirect_url, follow_redirects=True)
            if rdr_resp.status_code < 400:
                g, is_valid_rdf = _try_parse_rdf(
                    rdr_resp.content, base_uri=str(rdr_resp.url),
                    content_type=rdr_resp.headers.get("content-type", ""),
                    timeout=timeout,
                )
                if is_valid_rdf:
                    result = NamespaceCheck(
                        prefix=prefix, uri=uri, status=Status.OK,
                        http_status=rdr_resp.status_code,
                        content_type=rdr_resp.headers.get("content-type", ""),
                        is_valid_rdf=True,
                        retrieved_url=str(rdr_resp.url),
                        discovery_note=(
                            "RDF was retrieved from a configured alternative URL instead of the "
                            "requested URL. Other ontology tools may not use this alternative."
                        ),
                    )
                    cache.put(uri, graph=g, resolution=result)
                    return result
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            pass  # fall through to normal resolution

    try:
        resp = await client.get(
            uri,
            headers={"Accept": RDF_ACCEPT},
            follow_redirects=True,
        )
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        err = _friendly_error(exc)
        result = NamespaceCheck(prefix=prefix, uri=uri, status=Status.FAIL, error=err)
        cache.put(uri, graph=None, resolution=result)
        return result

    ct = resp.headers.get("content-type", "")

    if resp.status_code >= 400:
        err = _friendly_http_status(resp.status_code)
        result = NamespaceCheck(
            prefix=prefix, uri=uri, status=Status.FAIL,
            http_status=resp.status_code, content_type=ct, error=err,
            retrieved_url=str(resp.url),
        )
        cache.put(uri, graph=None, resolution=result)
        return result

    # Try to parse the response directly as RDF
    g, is_valid_rdf = _try_parse_rdf(
        resp.content, base_uri=str(resp.url), content_type=ct, timeout=timeout,
    )
    retrieved_url = str(resp.url)
    discovery_note = None

    # If that didn't work, the response is probably HTML  -  look for RDF links
    if not is_valid_rdf and "html" in ct.lower():
        rdf_urls = _extract_rdf_links(resp.text, str(resp.url))
        for rdf_url in rdf_urls:
            try:
                rdf_resp = await client.get(rdf_url, follow_redirects=True)
                if rdf_resp.status_code < 400:
                    g, is_valid_rdf = _try_parse_rdf(
                        rdf_resp.content, base_uri=str(rdf_resp.url),
                        content_type=rdf_resp.headers.get("content-type", ""),
                        timeout=timeout,
                    )
                    if is_valid_rdf:
                        retrieved_url = str(rdf_resp.url)
                        discovery_note = (
                            "This URL returned an HTML page. RDF was retrieved from a linked "
                            "document; other ontology tools may not follow these links."
                        )
                        break
            except (httpx.HTTPError, httpx.InvalidURL, ValueError):
                continue

    result = NamespaceCheck(
        prefix=prefix, uri=uri,
        status=Status.OK,
        http_status=resp.status_code, content_type=ct,
        is_valid_rdf=is_valid_rdf,
        retrieved_url=retrieved_url, discovery_note=discovery_note,
    )
    cache.put(uri, graph=g if is_valid_rdf else None, resolution=result)
    return result


def _try_parse_rdf(
    content: bytes, *, base_uri: str | None = None, content_type: str = "",
    timeout: float | None = DEFAULT_TIMEOUT,
) -> tuple[Graph, bool]:
    """Try parsing bytes as RDF in multiple formats. Returns (graph, success)."""
    g = Graph()
    rdflib_logger = logging.getLogger("rdflib")
    prev_level = rdflib_logger.level
    rdflib_logger.setLevel(logging.ERROR)
    try:
        for fmt in ("turtle", "xml", "json-ld", "nt"):
            # RDFLib's permissive RDF/XML parser can interpret ordinary HTML
            # as RDF. Still accept other RDF formats from mislabelled servers.
            if fmt == "xml" and "html" in content_type.lower():
                continue
            try:
                parse_rdf_bytes(g, content, format=fmt, base_uri=base_uri, timeout=timeout)
                return g, True
            except MemoryError:
                raise
            except Exception:
                g = Graph()  # reset on failure
                continue
    finally:
        rdflib_logger.setLevel(prev_level)
    return g, False


def _extract_rdf_links(html: str, base_url: str) -> list[str]:
    """Extract URLs to RDF files from an HTML page."""
    from urllib.parse import urljoin

    urls: list[str] = []
    seen: set[str] = set()

    def add_link(href: str) -> None:
        try:
            url = urljoin(base_url, href)
        except ValueError:
            return
        if url not in seen:
            urls.append(url)
            seen.add(url)

    # <link href="..." type="text/turtle">
    for match in _LINK_RE.finditer(html):
        add_link(match.group(1))

    # <link type="text/turtle" href="...">  (reversed attribute order)
    for match in _LINK_RE_REV.finditer(html):
        add_link(match.group(2))

    # <a href="something.ttl">
    for match in _RDF_FILE_RE.finditer(html):
        add_link(match.group(1))

    return urls


async def prefetch_namespaces(
    uris: list[str],
    *,
    timeout: float = PROBE_TIMEOUT,
) -> list[NamespaceCheck]:
    """Resolve these namespaces into disk cache."""
    cache = OntologyCache(persist=True)
    return await resolve_all_namespaces({uri: uri for uri in uris}, cache, timeout=timeout)


async def resolve_all_namespaces(
    namespaces: dict[str, str],
    cache: OntologyCache,
    timeout: float = DEFAULT_TIMEOUT,
    max_concurrent: int = MAX_CONCURRENT,
    *,
    use_known_terms: bool = True,
    on_resolved: Callable[[str, str], None] | None = None,
) -> list[NamespaceCheck]:
    """Resolve all namespace URIs concurrently, naming each prefix and URI to `on_resolved` as it settles."""
    sem = asyncio.Semaphore(max_concurrent)

    async def _limited(prefix: str, uri: str, client: httpx.AsyncClient) -> NamespaceCheck:
        async with sem:
            resolved = await resolve_namespace(prefix, uri, client, cache)
        if on_resolved is not None:
            on_resolved(prefix, uri)
        return resolved

    results: list[NamespaceCheck] = []
    to_resolve: list[tuple[str, str]] = []
    known_idx: dict[int, NamespaceCheck] = {}

    for i, (prefix, uri) in enumerate(namespaces.items()):
        if use_known_terms and uri in KNOWN_TERMS:
            known_idx[i] = NamespaceCheck(
                prefix=prefix, uri=uri, status=Status.OK,
                is_valid_rdf=False,
            )
            if on_resolved is not None:
                on_resolved(prefix, uri)
        else:
            to_resolve.append((prefix, uri))

    async with httpx.AsyncClient(
        timeout=timeout, event_hooks={"request": [block_private_network_requests]},
    ) as client:
        tasks = [
            _limited(prefix, uri, client)
            for prefix, uri in to_resolve
        ]
        resolved = await asyncio.gather(*tasks)

    resolved_iter = iter(resolved)
    for i, (_prefix, _uri) in enumerate(namespaces.items()):
        if i in known_idx:
            results.append(known_idx[i])
        else:
            results.append(next(resolved_iter))

    return results
