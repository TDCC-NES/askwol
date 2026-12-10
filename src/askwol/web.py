"""FastAPI web application for the askwol ontology checker."""

from __future__ import annotations

import asyncio
import gzip
import ipaddress
import os
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from functools import lru_cache
from html import escape
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import FastAPI, File, Form, Query, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import ValidationError
from starlette.datastructures import MutableHeaders
from starlette.requests import ClientDisconnect
from starlette.staticfiles import StaticFiles

from askwol import progress, result_cache, usage
from askwol.agent_api import (
    ApiError,
    ApiValidationError,
    CompactValidationReport,
    OntologyContent,
    compact_report,
)
from askwol.branding import STATIC_DIR
from askwol.checks import render_checks_api_description
from askwol.example_ontologies import (
    EXAMPLE_URLS,
    SAMPLE_CACHE_KEY,
    SAMPLE_FILENAME,
    SAMPLE_URL_PATH,
    sample_ontology_path,
)
from askwol.input_utils import (
    RDF_FORMAT_SUFFIXES,
    InputError,
    input_diagnostic,
    select_rdf_format,
    validate_base_uri,
)
from askwol.input_utils import (
    github_raw_url as _github_raw_url,
)
from askwol.models import InputDiagnostic, Status, ValidationReport
from askwol.network import MAX_SOURCE_BYTES
from askwol.report_html import MERMAID_SRC, render_report
from askwol.resolver import NOT_HTTP_IMPORT, block_private_network_requests
from askwol.stats_web import create_stats_router
from askwol.templates import GUIDE_HTML, UPLOAD_HTML
from askwol.validation_runner import (
    BUSY_MESSAGE,
    ERROR_MESSAGE,
    MEMORY_MESSAGE,
    TIMEOUT_MESSAGE,
    ClientDisconnectedError,
    ValidationBusyError,
    ValidationExecutionError,
    ValidationMemoryError,
    ValidationTimeoutError,
    admit_validation_download,
    run_isolated_validation,
)
from askwol.validation_runner import (
    unless_client_disconnects as _unless_client_disconnects,
)
from askwol.web_utils import apply_prefix

# ASKWOL_ROOT_PATH is the reverse-proxy sub-path prefix (e.g. /askwol); empty
# for a root deployment.
ROOT_PATH = os.environ.get("ASKWOL_ROOT_PATH", "").rstrip("/")

# Generous cap for ontology uploads - real Turtle, RDF/XML, or JSON-LD files
# are almost always a few MB at most. Bounds memory and disk use against
# oversized or abusive uploads.
MAX_UPLOAD_SIZE = MAX_SOURCE_BYTES

# Shared per-IP throttle for validation, since each request can
# trigger many outbound HTTP fetches (namespaces, imports). In-memory only, so
# it resets on restart and is tracked per worker process - fine for abuse
# mitigation, not a strict global limit. Set ASKWOL_RATE_LIMIT=0 to disable.
RATE_LIMIT_WINDOW_SECONDS = 60
RATE_LIMIT_MAX_REQUESTS = int(os.environ.get("ASKWOL_RATE_LIMIT", "20"))

_rate_limit_lock = threading.Lock()
_rate_limit_buckets: dict[str, tuple[float, int]] = {}


def _is_trusted_proxy_peer(peer_ip: str | None) -> bool:
    """True if peer_ip is loopback, private, or link-local - i.e. could
    plausibly be our own reverse proxy rather than an arbitrary internet
    host. Only such peers are trusted to supply an accurate
    X-Forwarded-For header; anyone else could set that header to anything."""
    if not peer_ip:
        return False
    try:
        ip = ipaddress.ip_address(peer_ip)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def _client_ip(request: Request) -> str | None:
    """Best-effort real client IP, for usage tracking and rate limiting.

    `request.client.host` is the direct TCP peer. Behind the reverse proxy
    documented in docker-compose.yml, that peer is always the proxy itself
    (or the Docker gateway) - the same value for every visitor, which is
    why every event ends up with the same ip_hash on the stats page. When
    the peer is trusted (private or loopback), prefer the address the proxy
    appended to X-Forwarded-For: the rightmost entry is the one our own
    proxy added, while anything to its left could be forged by the
    original client and is ignored.
    """
    peer_ip = request.client.host if request.client else None
    if _is_trusted_proxy_peer(peer_ip):
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            candidate = forwarded.split(",")[-1].strip()
            try:
                ipaddress.ip_address(candidate)
            except ValueError:
                candidate = ""
            if candidate:
                return candidate
    return peer_ip


def _rate_limited(client_ip: str | None) -> bool:
    """True if client_ip has exceeded the per-window request budget."""
    if not client_ip or RATE_LIMIT_MAX_REQUESTS <= 0:
        return False
    now = time.monotonic()
    with _rate_limit_lock:
        if len(_rate_limit_buckets) > 10_000:
            cutoff = now - RATE_LIMIT_WINDOW_SECONDS
            for ip in [k for k, (start, _) in _rate_limit_buckets.items() if start < cutoff]:
                del _rate_limit_buckets[ip]
        window_start, count = _rate_limit_buckets.get(client_ip, (now, 0))
        if now - window_start >= RATE_LIMIT_WINDOW_SECONDS:
            window_start, count = now, 0
        count += 1
        _rate_limit_buckets[client_ip] = (window_start, count)
        return count > RATE_LIMIT_MAX_REQUESTS


def _owl_message_html(message: str) -> str:
    """Render a validation failure message."""
    return (
        '<div style="text-align:center;padding:48px 20px;'
        "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif;\">"
        f'<p style="font-size:1.15rem;color:#3d6a4a;margin:18px 0 0;font-weight:600;">{escape(message)}</p>'
        "</div>"
    )


app = FastAPI(
    title="askwol",
    description=(
        "Validate OWL ontologies: namespace resolution, external term "
        "definitions (existence in remote vocabularies), internal term "
        "definitions (own-namespace terms are defined), label "
        "and comment documentation (SHACL), ontology metadata (SHACL), "
        "ontology-header licence recognition, language-tag "
        "consistency, unused prefix declarations, owl:imports "
        "resolution, IRI strategy consistency (hash vs slash), IRI scheme "
        "consistency (http vs https), term naming and inventory, domain and "
        "range declarations, recognised datatypes, non-ontology terms, and "
        "selected OWL RL/RDF checks for contradictory class memberships of named individuals "
        "and unsatisfiable internal classes. Imports are excluded from reasoning."
    ),
    version="0.3.0",
    root_path=ROOT_PATH,
)


@app.exception_handler(RequestValidationError)
async def request_validation_error(request: Request, exc: RequestValidationError):
    errors = exc.errors()
    if request.url.path.endswith("/api/validate"):
        for error in errors:
            if tuple(error["loc"]) == ("body", "file") and (
                error["type"] == "missing"
                or (isinstance(error.get("input"), str) and "://" in error["input"])
            ):
                error["msg"] = (
                    "Upload an RDF file in the 'file' field; this endpoint does not download source URLs. "
                    "For GitHub, select Raw and download the file contents first."
                )
                return JSONResponse({"detail": jsonable_encoder(errors)}, status_code=422)
    return await request_validation_exception_handler(request, exc)


class _NoindexOpenapiMiddleware:
    """Adds ``X-Robots-Tag: noindex`` to the OpenAPI JSON.

    A plain ASGI middleware on purpose, not ``@app.middleware("http")``:
    Starlette's BaseHTTPMiddleware hides the client's disconnect from
    ``request.is_disconnected()``, which the validation routes rely on to stop
    work that nobody is waiting for any more (see _unless_client_disconnects).
    """

    def __init__(self, asgi_app):
        self.app = asgi_app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        root_path = scope.get("root_path", "")
        if root_path and path.startswith(root_path + "/"):
            path = path[len(root_path):]
        if path != app.openapi_url:
            await self.app(scope, receive, send)
            return

        async def send_with_header(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["X-Robots-Tag"] = "noindex"
            await send(message)

        await self.app(scope, receive, send_with_header)


app.add_middleware(_NoindexOpenapiMiddleware)


MERMAID_BASE = str(Path(MERMAID_SRC).parent)
MERMAID_DIR = STATIC_DIR / Path(MERMAID_SRC).parent.name


class _CachedStaticFiles(StaticFiles):
    """Static files that browsers may keep for a week; the brand images rarely change."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "public, max-age=604800"
        return response


@lru_cache(maxsize=256)
def _mermaid_gzipped(name: str) -> bytes:
    return gzip.compress((MERMAID_DIR / name).read_bytes(), 6)


@app.get(f"{MERMAID_BASE}/{{name:path}}", include_in_schema=False)
async def mermaid_library(name: str, request: Request) -> Response:
    """The Mermaid build the reports draw their diagrams with."""
    wanted = (MERMAID_DIR / name).resolve()
    if wanted.suffix != ".mjs" or not wanted.is_file() or MERMAID_DIR.resolve() not in wanted.parents:
        return Response(status_code=404)
    headers = {"Cache-Control": "public, max-age=604800"}
    if "gzip" in request.headers.get("accept-encoding", ""):
        return Response(
            _mermaid_gzipped(name), media_type="text/javascript",
            headers={**headers, "Content-Encoding": "gzip", "Vary": "Accept-Encoding"},
        )
    return FileResponse(wanted, media_type="text/javascript", headers=headers)


app.mount("/static", _CachedStaticFiles(directory=STATIC_DIR), name="static")
app.include_router(create_stats_router(lambda: ROOT_PATH))


def _apply_prefix(html: str) -> str:
    return apply_prefix(html, ROOT_PATH)


class UploadTooLargeError(Exception):
    """Raised when an uploaded file exceeds MAX_UPLOAD_SIZE."""


async def _read_upload_capped(file: UploadFile) -> bytes:
    """Read an upload in chunks, aborting once it exceeds MAX_UPLOAD_SIZE."""
    chunks: list[bytes] = []
    total = 0
    while chunk := await file.read(1024 * 1024):
        total += len(chunk)
        if total > MAX_UPLOAD_SIZE:
            raise UploadTooLargeError(
                f"File exceeds the {MAX_UPLOAD_SIZE // (1024 * 1024)} MiB upload limit"
            )
        chunks.append(chunk)
    return b"".join(chunks)


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def index():
    return HTMLResponse(_apply_prefix(UPLOAD_HTML))


@app.get("/health", summary="Health check", tags=["system"])
async def health():
    return {"status": "ok"}


@app.get("/guide", response_class=HTMLResponse, include_in_schema=False)
async def guide():
    return HTMLResponse(_apply_prefix(GUIDE_HTML))


def _abandoned_response() -> Response:
    """Stand-in for the response of a request whose client has gone (499 is
    nginx's "client closed request"). There is nobody to deliver it to, and the
    request is deliberately not recorded as usage: the user never saw a result."""
    return Response(status_code=499)


@app.get("/validate", include_in_schema=False)
async def validate_get(request: Request, url: str | None = None):
    """Bookmarkable/shareable form of URL-based validation. `POST /validate`
    redirects here (Post/Redirect/Get) when given a URL, so the address bar
    ends up on a link that reproduces the same result for anyone it's shared
    with. Bare GETs with no `url` (e.g. an old bookmark) just go to the form."""
    if not url or not url.strip():
        return RedirectResponse(url="./", status_code=303)

    source = url.strip()
    started = time.perf_counter()
    client_ip = _client_ip(request)

    try:
        if _is_own_sample_url(request, source):
            response = await _sample_report(request, client_ip)
        else:
            response = await _url_report(request, source, client_ip)
    except ClientDisconnectedError:
        return _abandoned_response()

    usage.record(
        "validate",
        source=source,
        status=str(response.status_code),
        duration_ms=int((time.perf_counter() - started) * 1000),
        ip=client_ip,
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex"
    return response


@app.get("/ontologies/sample.ttl", include_in_schema=False)
async def sample_ontology_file():
    """Serve the bundled sample ontology."""
    return FileResponse(sample_ontology_path(), media_type="text/turtle")


def _is_own_sample_url(request: Request, url: str) -> bool:
    """True when this URL is this instance's own sample."""
    try:
        submitted = urlsplit(url)
    except ValueError:
        return False
    own = urlsplit(str(request.base_url))
    return (
        submitted.scheme in ("http", "https")
        and submitted.netloc == own.netloc
        and submitted.path == f"{ROOT_PATH}/{SAMPLE_URL_PATH}"
    )


async def _sample_report(request: Request, client_ip: str | None):
    """Validate the bundled sample, from the cache when unchanged."""
    content = sample_ontology_path().read_bytes()
    content_digest = result_cache.digest(content)
    cached = result_cache.load_example(
        SAMPLE_CACHE_KEY, content_digest=content_digest, root_path=ROOT_PATH,
    )
    if cached is not None:
        return _cached_report(cached.html, cached.stored_at)
    if _rate_limited(client_ip):
        return HTMLResponse(_apply_prefix(_owl_message_html(_RATE_LIMIT_MESSAGE)), status_code=429)

    async def produce() -> _Validated:
        cached = result_cache.load_example(
            SAMPLE_CACHE_KEY, content_digest=content_digest, root_path=ROOT_PATH,
        )
        if cached is not None:
            return _Validated(_cached_report(cached.html, cached.stored_at), None)
        with tempfile.NamedTemporaryFile(suffix=".ttl", delete=False) as tmp:
            tmp.write(content)
            tmp_path = Path(tmp.name)
        validated = await _run_validation(tmp_path, SAMPLE_FILENAME)
        _store_report(
            SAMPLE_CACHE_KEY, validated,
            content_digest=content_digest, ttl=validated.cache_ttl,
        )
        return validated

    with progress.track(client_ip, SAMPLE_FILENAME, steps=progress.UPLOAD_FLOW):
        validated = await _unless_client_disconnects(
            request, _validated_once(_shared_key(SAMPLE_CACHE_KEY, content_digest), produce),
        )
    return _report_response(validated)


@app.get("/validate/sample", include_in_schema=False)
async def validate_sample(request: Request):
    """Report on the sample ontology that ships with askwol."""
    started = time.perf_counter()
    client_ip = _client_ip(request)

    try:
        response = await _sample_report(request, client_ip)
    except ClientDisconnectedError:
        return _abandoned_response()

    usage.record(
        "validate",
        source=SAMPLE_FILENAME,
        status=str(response.status_code),
        duration_ms=int((time.perf_counter() - started) * 1000),
        ip=client_ip,
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex"
    return response


@app.post("/validate", include_in_schema=False)
async def validate(
    request: Request,
    file: UploadFile | None = File(None),
    url: str | None = Form(None),
    base_uri: str | None = Form(None),
    input_format: str | None = Form(None, alias="format"),
):
    """Validate an uploaded file directly, or (Post/Redirect/Get) redirect a
    submitted URL to its own GET /validate?url=... link - see validate_get."""
    if url and url.strip():
        query = urlencode({"url": url.strip()})
        return RedirectResponse(url=f"validate?{query}", status_code=303)

    started = time.perf_counter()
    client_ip = _client_ip(request)
    source: str | None = None
    kind = "validate"

    if _rate_limited(client_ip):
        source = "(rate limited)"
        response = HTMLResponse(
            "<p>Too many requests. Please wait a minute and try again.</p>",
            status_code=429,
        )
    elif file and file.filename:
        source = file.filename
        kind = "validate_upload"
        try:
            with progress.track(client_ip, source, steps=progress.UPLOAD_FLOW):
                response = await _unless_client_disconnects(
                    request, _validate_upload(file, base_uri=base_uri, input_format=input_format),
                )
        except ClientDisconnectedError:
            return _abandoned_response()
    else:
        source = "(no input)"
        response = HTMLResponse(
            '<p>Please provide an ontology URL or upload a file. '
            '<a href="./">Back to the form</a>.</p>',
            status_code=400,
        )

    usage.record(
        kind,
        source=source,
        status=str(response.status_code),
        duration_ms=int((time.perf_counter() - started) * 1000),
        ip=client_ip,
    )
    return response


@app.get("/validate/progress", include_in_schema=False)
async def validate_progress(request: Request, source: str = ""):
    """Current step of the caller's own running validation of `source`, polled
    by the form page while its /validate request is pending. Deliberately not
    rate limited (a poll per second per waiting user) and read-only: it only
    looks up this client's job in memory."""
    return JSONResponse(
        progress.snapshot(_client_ip(request), source),
        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"},
    )


def _github_url_guidance(url: str, raw_url: str) -> HTMLResponse:
    """Explain the correction in the existing, editable URL form."""
    notice = (
        '<div class="github-guidance" role="note" aria-labelledby="github-url-title">'
        '<h2 id="github-url-title">Use GitHub\u2019s raw file</h2>'
        '<p>This GitHub link opens an HTML file viewer. Ontology tools need the raw '
        'file contents.</p>'
        f'<p><a id="github-raw-url" href="{escape(raw_url)}" target="_blank" rel="noopener"><code>{escape(raw_url)}</code></a></p>'
        '<button type="button" class="chip" id="copy-raw-url">Copy raw URL</button>'
        ' <span id="copy-raw-status" class="input-help" role="status"></span>'
        '<p>Copy this raw URL, paste it into the <strong>Ontology URL</strong> box below, '
        'then click <strong>Ask Wol</strong>. '
        '<a href="guide#server-config">Learn more about ontology URLs</a>.</p>'
        '</div>'
    )
    html = UPLOAD_HTML.replace('<!-- github-url-guidance -->', notice).replace(
        'id="url-input" name="url"', f'id="url-input" name="url" value="{escape(url)}"',
    )
    html = html.replace('</body>', '''<script>
document.getElementById('copy-raw-url').addEventListener('click', async function() {
  const link = document.getElementById('github-raw-url');
  const status = document.getElementById('copy-raw-status');
  try {
    await navigator.clipboard.writeText(link.textContent);
    status.textContent = 'Raw URL copied';
  } catch {
    status.textContent = 'Copy unavailable. Select and copy the raw URL above.';
  }
});
</script></body>''')
    return HTMLResponse(_apply_prefix(html), status_code=415)


def _input_error_report(source: str, exc: Exception) -> ValidationReport:
    diagnostic = InputDiagnostic(**input_diagnostic(exc, source))
    return ValidationReport(file=source, parse_errors=[diagnostic.message], input_error=diagnostic)


DEFAULT_EXAMPLE_RECHECK_SECONDS = 60.0

_example_rechecks: dict[tuple[str, str, float], float] = {}


def _recheck_key(url: str, cached: result_cache.Cached) -> tuple[str, str, float]:
    return str(result_cache.cache_dir()), url, cached.stored_at


def _recheck_window() -> float:
    return max(0.0, result_cache.env_number("ASKWOL_EXAMPLE_RECHECK", DEFAULT_EXAMPLE_RECHECK_SECONDS))


def _recheck_due(url: str, cached: result_cache.Cached) -> bool:
    """True when this example may be checked against its source again."""
    window = _recheck_window()
    if window <= 0:
        return True
    last = _example_rechecks.get(_recheck_key(url, cached))
    return last is None or time.monotonic() - last >= window


def _note_recheck(url: str, cached: result_cache.Cached) -> None:
    """Remember when this entry was last checked against its source."""
    window = _recheck_window()
    if window <= 0:
        return
    now = time.monotonic()
    for key, checked in list(_example_rechecks.items()):
        if now - checked >= window:
            del _example_rechecks[key]
    _example_rechecks[_recheck_key(url, cached)] = now


def _cached_report(html: str, stored_at: float, *, stale: bool = False) -> HTMLResponse:
    checked_at = "Check date unavailable."
    try:
        if stored_at:
            checked = datetime.fromtimestamp(stored_at, timezone.utc)
            checked_at = f"Last checked {checked:%Y-%m-%d %H:%M UTC}."
    except (ValueError, OverflowError, OSError):
        pass
    message = "askwol could not reach this URL. " if stale else ""
    note = f'<p class="subtitle">{message}Cached report. {checked_at}</p>'
    return HTMLResponse(
        html.replace("</h1>", f"</h1>{note}", 1),
        headers={result_cache.REPORT_CACHE_HEADER: "stale" if stale else "fresh"},
    )


async def _url_report(request: Request, url: str, client_ip: str | None) -> HTMLResponse:
    example = url in EXAMPLE_URLS
    # Check the source of a fresh example before charging the validation budget.
    cached = result_cache.load_example(url, root_path=ROOT_PATH) if example else None
    if cached is None and _rate_limited(client_ip):
        return HTMLResponse(f"<p>{_RATE_LIMIT_MESSAGE}</p>", status_code=429)

    if cached is not None and not _recheck_due(url, cached):
        return _cached_report(cached.html, cached.stored_at)

    with progress.track(client_ip, url, steps=progress.URL_FLOW):
        if cached is not None:
            return await _unless_client_disconnects(
                request, _validate_url(url, rate_limit_ip=client_ip, cached=cached),
            )
        if example:
            async def refresh() -> _Validated:
                cached = result_cache.load_example(url, root_path=ROOT_PATH)
                if cached is not None:
                    return _Validated(_cached_report(cached.html, cached.stored_at), None)
                return _Validated(await _validate_url(url), None)

            validated = await _unless_client_disconnects(request, _validated_once(url, refresh))
            return _report_response(validated)
        return await _unless_client_disconnects(request, _validate_url(url))


def _html_input_error(source: str, exc: Exception, status_code: int = 422) -> HTMLResponse:
    return HTMLResponse(_apply_prefix(render_report(_input_error_report(source, exc))), status_code=status_code)


async def _fetch_source(url: str, cached: result_cache.Cached | None) -> _Source:
    """Fetch the document, sending the validators the cached report came with."""
    accept_header = (
        "text/turtle, application/rdf+xml;q=0.9, application/ld+json;q=0.8, "
        "application/n-triples;q=0.7, text/n3;q=0.6, */*;q=0.1"
    )

    validators: dict[str, str] = {}
    if cached is not None and cached.final_url is not None and cached.rdf_format is not None:
        if cached.etag:
            validators["If-None-Match"] = cached.etag
        if cached.last_modified:
            validators["If-Modified-Since"] = cached.last_modified

    async def add_validators(request: httpx.Request) -> None:
        # A redirect can copy these headers onto a request for a different resource.
        if cached is not None and str(request.url) == cached.final_url:
            request.headers.update(validators)
        else:
            for name in validators:
                request.headers.pop(name, None)

    async with httpx.AsyncClient(
        follow_redirects=True,
        timeout=30,
        event_hooks={"request": [block_private_network_requests, add_validators]},
    ) as client, client.stream("GET", url, headers={"Accept": accept_header}) as resp:
        final_url = str(resp.url)
        content_type = resp.headers.get("content-type")
        if resp.status_code == 304 and validators and cached is not None and final_url == cached.final_url:
            if not content_type:
                return _Source(None, cached.rdf_format, final_url)
            try:
                unchanged = select_rdf_format(final_url, content_type=content_type) == cached.rdf_format
            except InputError:
                unchanged = False
            if unchanged:
                return _Source(None, cached.rdf_format, final_url)
        else:
            resp.raise_for_status()
            rdf_format = select_rdf_format(final_url, content_type=content_type)
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes(1024 * 1024):
                total += len(chunk)
                if total > MAX_UPLOAD_SIZE:
                    raise _SourceTooLarge
                chunks.append(chunk)
            return _Source(
                b"".join(chunks), rdf_format, final_url,
                resp.headers.get("etag"), resp.headers.get("last-modified"),
            )

    # A 304 with new syntax metadata needs a full response.
    return await _fetch_source(url, None)


async def _validate_url(
    url: str, *, rate_limit_ip: str | None = None, cached: result_cache.Cached | None = None,
) -> HTMLResponse:
    try:
        raw_url = _github_raw_url(url)
        if raw_url:
            return _github_url_guidance(url, raw_url)
        parsed_url = urlsplit(url)
        _ = parsed_url.port
        if (parsed_url.scheme not in ("http", "https") or not parsed_url.hostname
                or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url)):
            raise ValueError("Enter an absolute http or https URL with a hostname.")
    except ValueError as exc:
        return _html_input_error(url, InputError("invalid_url", f"Invalid ontology URL: {exc}"), 400)

    fetch_key = f"{url}\n{cached.stored_at if cached is not None else ''}"

    async def download() -> _Source:
        if cached is not None:
            return await _fetch_source(url, cached)
        with admit_validation_download(kind="validate", source=url):
            return await _fetch_source(url, None)

    try:
        source = await _shared_once(_shared_fetches, fetch_key, download)
    except ValidationBusyError:
        return HTMLResponse(_apply_prefix(_owl_message_html(BUSY_MESSAGE)), status_code=503)
    except InputError as exc:
        return _html_input_error(url, exc, 415)
    except _SourceTooLarge:
        return HTMLResponse(
            f"<p>The URL response exceeds the "
            f"{MAX_UPLOAD_SIZE // (1024 * 1024)} MiB limit.</p>",
            status_code=413,
        )
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        kept = result_cache.load_stale(url, root_path=ROOT_PATH)
        if kept is not None:
            return _cached_report(kept.html, kept.stored_at, stale=True)
        return _html_input_error(url, exc)

    if source.content is None and cached is not None:
        _note_recheck(url, cached)
        return _cached_report(cached.html, cached.stored_at)

    content = source.content or b""
    rdf_format = source.rdf_format or "turtle"
    final_url, etag, last_modified = source.final_url, source.etag, source.last_modified
    content_digest = result_cache.digest(content)
    if url in EXAMPLE_URLS:
        if cached is None or not cached.matches_source(content_digest, final_url, rdf_format):
            cached = result_cache.load_example(url, content_digest=content_digest, root_path=ROOT_PATH)
        if cached is not None and cached.matches_source(content_digest, final_url, rdf_format):
            _note_recheck(url, cached)
            return _cached_report(cached.html, cached.stored_at)
        if _rate_limited(rate_limit_ip):
            return HTMLResponse(f"<p>{_RATE_LIMIT_MESSAGE}</p>", status_code=429)
    else:
        cached = result_cache.load(url, content_digest=content_digest, root_path=ROOT_PATH)
        if cached is not None and cached.matches_source(content_digest, final_url, rdf_format):
            return HTMLResponse(cached.html, headers={result_cache.REPORT_CACHE_HEADER: "fresh"})

    async def produce() -> _Validated:
        suffix = RDF_FORMAT_SUFFIXES[rdf_format]
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(content)
            tmp_path = Path(tmp.name)
        validated = await _run_validation(tmp_path, url, base_uri=final_url)
        _store_report(
            url, validated, content_digest=content_digest, ttl=validated.cache_ttl,
            etag=etag, last_modified=last_modified,
            final_url=final_url, rdf_format=rdf_format,
        )
        return validated

    key = _shared_key(url, content_digest, final_url, rdf_format)
    return _report_response(await _validated_once(key, produce))


def _upload_cache_ttl(report_ttl: float | None) -> float | None:
    """Shorter of the upload limit and the report's own TTL."""
    limits = [limit for limit in (report_ttl, result_cache.upload_ttl_seconds()) if limit and limit > 0]
    return min(limits) if limits else None


async def _validate_upload(
    file: UploadFile, *, base_uri: str | None = None, input_format: str | None = None,
) -> HTMLResponse:
    source = file.filename or "upload"
    try:
        content = await _read_upload_capped(file)
        if base_uri:
            base_uri = validate_base_uri(base_uri)
        rdf_format = select_rdf_format(source, content_type=file.content_type, format=input_format or None)
    except UploadTooLargeError as exc:
        return HTMLResponse(f"<p>{escape(str(exc))}.</p>", status_code=413)
    except ValueError as exc:
        return _html_input_error(source, exc)

    content_digest = result_cache.digest(content)
    key = (
        result_cache.upload_key(
            source, content_digest, base_uri=base_uri, input_format=rdf_format,
        )
        if result_cache.uploads_cached()
        else None
    )
    if key is not None:
        # The upload lifetime is stored on the entry itself.
        cached = result_cache.load(key, content_digest=content_digest, root_path=ROOT_PATH, default_ttl=0.0)
        if cached is not None:
            return HTMLResponse(cached.html, headers={result_cache.REPORT_CACHE_HEADER: "fresh"})

    async def produce() -> _Validated:
        suffix = RDF_FORMAT_SUFFIXES[rdf_format]
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(content)
            tmp_path = Path(tmp.name)
        validated = await _run_validation(tmp_path, source, base_uri=base_uri or None)
        if key is not None:
            _store_report(
                key, validated, content_digest=content_digest,
                ttl=_upload_cache_ttl(validated.cache_ttl),
            )
        return validated

    if key is None:
        return _report_response(await produce())
    return _report_response(
        await _validated_once(_shared_key(key, content_digest), produce)
    )


class _Validated(NamedTuple):
    """Rendered report and how long it may be cached."""

    response: HTMLResponse
    cache_ttl: float | None


class _Source(NamedTuple):
    """Fetched document, or no content when the source has not changed."""

    content: bytes | None
    rdf_format: str | None
    final_url: str
    etag: str | None = None
    last_modified: str | None = None


class _SourceTooLarge(Exception):
    pass


class _SharedValidation:
    """One running task and the number of requests waiting for it."""

    def __init__(self, task: asyncio.Task[Any]) -> None:
        self.task = task
        self.waiters = 0


_shared_validations: dict[str, _SharedValidation] = {}
_shared_fetches: dict[str, _SharedValidation] = {}


def _shared_key(key: str, *parts: str) -> str:
    return "\n".join((key, *parts))


async def _shared_once(
    registry: dict[str, _SharedValidation], key: str, produce: Callable[[], Awaitable[Any]],
) -> Any:
    """Share one running task between requests for the same key."""
    shared = registry.get(key)
    if shared is None:
        shared = _SharedValidation(asyncio.ensure_future(produce()))
        registry[key] = shared

        def _forget(task: asyncio.Task[Any]) -> None:
            if registry.get(key) is shared:
                del registry[key]
            if not task.cancelled():
                task.exception()

        shared.task.add_done_callback(_forget)
    shared.waiters += 1
    try:
        return await asyncio.shield(shared.task)
    finally:
        shared.waiters -= 1
        if shared.waiters <= 0 and not shared.task.done():
            if registry.get(key) is shared:
                del registry[key]
            shared.task.cancel()


async def _validated_once(
    key: str, produce: Callable[[], Awaitable[_Validated]],
) -> _Validated:
    """Share one validation between requests for the same document."""
    return await _shared_once(_shared_validations, key, produce)


def _report_response(validated: _Validated) -> HTMLResponse:
    """Copy the response so each caller can set its own headers."""
    response = validated.response
    return HTMLResponse(response.body, status_code=response.status_code, headers=response.headers)


def _store_report(
    key: str, validated: _Validated, *, content_digest: str, ttl: float | None,
    etag: str | None = None, last_modified: str | None = None,
    final_url: str | None = None, rdf_format: str | None = None,
) -> None:
    """Keep only a finished report."""
    if validated.response.status_code == 200:
        stored = result_cache.store(
            key, validated.response.body.decode("utf-8"),
            content_digest=content_digest, root_path=ROOT_PATH, ttl=ttl,
            etag=etag, last_modified=last_modified,
            final_url=final_url, rdf_format=rdf_format,
        )
        if stored:
            validated.response.headers[result_cache.REPORT_CACHE_HEADER] = "fresh"


def _cache_ttl_for(report: ValidationReport) -> float | None:
    """Retry TTL when a namespace or import could not be resolved."""
    unreachable = any(ns.resolution.status == Status.FAIL for ns in report.namespaces)
    broken_import = any(
        check.resolution.error != NOT_HTTP_IMPORT
        for check in (report.imports.broken if report.imports else [])
    )
    return result_cache.retry_ttl_seconds() if unreachable or broken_import else None


async def _run_validation(tmp_path: Path, source_name: str, base_uri: str | None = None) -> _Validated:
    try:
        try:
            report, mermaid = await run_isolated_validation(
                tmp_path, source_name, kind="validate", base_uri=base_uri,
            )
        except ValidationBusyError:
            return _Validated(
                HTMLResponse(_apply_prefix(_owl_message_html(BUSY_MESSAGE)), status_code=503), None,
            )
        except ValidationTimeoutError:
            return _Validated(
                HTMLResponse(_apply_prefix(_owl_message_html(TIMEOUT_MESSAGE)), status_code=504), None,
            )
        except ValidationMemoryError:
            return _Validated(
                HTMLResponse(_apply_prefix(_owl_message_html(MEMORY_MESSAGE)), status_code=413), None,
            )
        except ValidationExecutionError:
            return _Validated(
                HTMLResponse(_apply_prefix(_owl_message_html(ERROR_MESSAGE)), status_code=500), None,
            )
    finally:
        tmp_path.unlink(missing_ok=True)

    status_code = 422 if report.input_error or report.parse_errors else 200
    response = HTMLResponse(_apply_prefix(render_report(report, mermaid)), status_code=status_code)
    return _Validated(response, _cache_ttl_for(report))


_API_REPORT = ValidationReport | CompactValidationReport
_API_UPLOAD_LIMIT = (
    f"{MAX_UPLOAD_SIZE // (1024 * 1024)} MiB"
    if MAX_UPLOAD_SIZE % (1024 * 1024) == 0
    else f"{MAX_UPLOAD_SIZE:,} bytes"
)
_API_RESPONSES = {
    200: {"description": "Validation completed; inspect findings and check coverage"},
    422: {
        "model": _API_REPORT | ApiValidationError,
        "description": "Input or RDF parse-error report, or invalid request with a detail list",
    },
    413: {
        "model": ApiError,
        "description": f"Ontology file or JSON request exceeds the size limit of {_API_UPLOAD_LIMIT}, or needs more memory than allowed",
    },
    429: {"model": ApiError, "description": "Too many requests from this client"},
    503: {"model": ApiError, "description": "Too many concurrent validations; retry later"},
    504: {"model": ApiError, "description": "Validation exceeded its time limit"},
    500: {"model": ApiError, "description": "The validation worker failed"},
}
_COMPACT_QUERY = Query(
    False, description="Return findings, counts and execution coverage without detailed term inventories.",
)
_RATE_LIMIT_MESSAGE = "Too many requests. Please wait a minute and try again."


async def _api_validation_response(
    request: Request, content: bytes, source: str, suffix: str,
    *, compact: bool, base_uri: str | None = None,
) -> Response:
    """Both API inputs share isolation, cleanup and report selection."""
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(content)
        tmp_path = Path(tmp.name)
    try:
        try:
            report, _mermaid = await _unless_client_disconnects(
                request, run_isolated_validation(tmp_path, source, kind="validate_api", base_uri=base_uri),
            )
            result = compact_report(report) if compact else report
            return JSONResponse(result.model_dump(mode="json"), status_code=422 if report.input_error or report.parse_errors else 200)
        except ValidationBusyError:
            return JSONResponse({"detail": BUSY_MESSAGE}, status_code=503)
        except ValidationTimeoutError:
            return JSONResponse({"detail": TIMEOUT_MESSAGE}, status_code=504)
        except ValidationMemoryError:
            return JSONResponse({"detail": MEMORY_MESSAGE}, status_code=413)
        except ValidationExecutionError:
            return JSONResponse({"detail": ERROR_MESSAGE}, status_code=500)
        except ClientDisconnectedError:
            return _abandoned_response()
    finally:
        tmp_path.unlink(missing_ok=True)


def _record_api_response(response: Response, source: str, started: float, client_ip: str | None) -> Response:
    if response.status_code != 499:
        usage.record(
            "validate_api", source=source, status=str(response.status_code),
            duration_ms=int((time.perf_counter() - started) * 1000), ip=client_ip,
        )
    return response


@app.post(
    "/api/validate",
    response_model=_API_REPORT,
    summary="Validate an ontology file",
    description=(
        "Upload the raw RDF file in the `file` field. This endpoint does not download source URLs. "
        "For GitHub, select Raw and download the file contents first. "
        "Optional `format` selects the RDF syntax; `base_uri` resolves relative IRIs.\n\n"
        + render_checks_api_description()
    ),
    tags=["validation"],
    responses={**_API_RESPONSES, 400: {"model": ApiError, "description": "Malformed multipart upload"}},
)
async def validate_api(
    request: Request,
    file: UploadFile = File(..., description="OWL ontology file (Turtle, RDF/XML, JSON-LD, N-Triples, or N3)"),
    compact: bool = _COMPACT_QUERY,
    base_uri: str | None = Form(None),
    input_format: str | None = Form(None, alias="format"),
):
    """Validate a file through the same isolated runner as the HTML tool."""
    started = time.perf_counter()
    client_ip = _client_ip(request)
    source = file.filename or "upload"
    if _rate_limited(client_ip):
        response = JSONResponse({"detail": _RATE_LIMIT_MESSAGE}, status_code=429)
    else:
        try:
            content = await _read_upload_capped(file)
            if base_uri:
                base_uri = validate_base_uri(base_uri)
            rdf_format = select_rdf_format(source, content_type=file.content_type, format=input_format or None)
        except UploadTooLargeError as exc:
            response = JSONResponse({"detail": str(exc)}, status_code=413)
        except ValueError as exc:
            report = _input_error_report(source, exc)
            result = compact_report(report) if compact else report
            response = JSONResponse(result.model_dump(mode="json"), status_code=422)
        else:
            suffix = RDF_FORMAT_SUFFIXES[rdf_format]
            response = await _api_validation_response(
                request, content, source, suffix, compact=compact, base_uri=base_uri or None,
            )
    return _record_api_response(response, source, started, client_ip)


async def _read_content_capped(request: Request) -> bytes:
    """Bound the complete JSON envelope before decoding or parsing it."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_UPLOAD_SIZE:
            raise UploadTooLargeError(f"Request exceeds the {MAX_UPLOAD_SIZE // (1024 * 1024)} MiB size limit")
        chunks.append(chunk)
    return b"".join(chunks)


@app.post(
    "/api/validate/content",
    response_model=_API_REPORT,
    summary="Validate ontology content in a JSON request",
    description=(
        "Set `format` and provide `content` as RDF source text or, for JSON-LD, an object or array. "
        "Optional `base_uri` resolves relative IRIs. "
        f"The complete JSON request is limited to {_API_UPLOAD_LIMIT}.\n\n" + render_checks_api_description()
    ),
    tags=["validation"],
    responses={**_API_RESPONSES, 415: {"model": ApiError, "description": "Content-Type must be application/json"}},
    # Read the body ourselves so the limit applies before JSON parsing. The
    # request schema still comes from the same model used to validate it.
    openapi_extra={"requestBody": {
        "required": True,
        "content": {"application/json": {"schema": OntologyContent.model_json_schema()}},
    }},
)
async def validate_content_api(request: Request, compact: bool = _COMPACT_QUERY):
    """Accept generated RDF without requiring an agent to create a file."""
    started = time.perf_counter()
    client_ip = _client_ip(request)
    source = "ontology"
    if _rate_limited(client_ip):
        response = JSONResponse({"detail": _RATE_LIMIT_MESSAGE}, status_code=429)
    elif request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        response = JSONResponse({"detail": "Content-Type must be application/json"}, status_code=415)
    else:
        try:
            body = await _read_content_capped(request)
            ontology = OntologyContent.model_validate_json(body)
        except ClientDisconnect:
            return _abandoned_response()
        except UploadTooLargeError as exc:
            response = JSONResponse({"detail": str(exc)}, status_code=413)
        except ValidationError as exc:
            errors = exc.errors(include_url=False, include_context=False, include_input=False)
            for error in errors:
                if error["loc"] == ("url",):
                    error["msg"] = (
                        "Send RDF text or JSON-LD in 'content'; this endpoint does not download source URLs. "
                        "For GitHub, select Raw and download the file contents first."
                    )
                error["loc"] = ["body", *error["loc"]]
            response = JSONResponse({"detail": errors}, status_code=422)
        else:
            source += ontology.suffix
            response = await _api_validation_response(
                request, ontology.as_bytes(), source, ontology.suffix,
                compact=compact, base_uri=ontology.base_uri,
            )
    return _record_api_response(response, source, started, client_ip)

