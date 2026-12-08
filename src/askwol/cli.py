"""CLI entry point for the ontology checker."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from urllib.parse import urlencode

import click
import httpx
from rich.console import Console
from rich.markup import escape

from askwol.example_ontologies import EXAMPLE_ONTOLOGIES, SAMPLE_LABEL, SAMPLE_VALIDATE_PATH
from askwol.input_utils import RDF_FORMAT_SUFFIXES, github_raw_url, validate_base_uri
from askwol.models import Status
from askwol.pipeline import run_full_validation
from askwol.report import print_report, report_as_json, report_as_markdown
from askwol.result_cache import REPORT_CACHE_HEADER, caching_enabled
from askwol.resolution_cache import cache_dir, enabled
from askwol.resolution_cache import load as load_resolution
from askwol.resolver import COMMON_NAMESPACES, PROBE_TIMEOUT, prefetch_namespaces


class _OntologyFile(click.Path):
    def convert(self, value, param, ctx):
        if isinstance(value, str) and "://" in value:
            try:
                raw_url = github_raw_url(value)
            except ValueError:
                raw_url = None
            message = "This command accepts a local file, not a URL. Download the raw ontology file, then run askwol check FILE."
            if raw_url:
                message += f" GitHub's file viewer returns HTML; use this raw URL: {raw_url}"
            self.fail(message, param, ctx)
        return super().convert(value, param, ctx)


def _base_uri_option(ctx, param, value):
    if value is None:
        return None
    try:
        return validate_base_uri(value)
    except ValueError as exc:
        raise click.BadParameter(str(exc), ctx=ctx, param=param) from exc


@click.group()
def main() -> None:
    """Check OWL ontologies."""


@main.command()
@click.argument("file", type=_OntologyFile(exists=True, dir_okay=False, readable=True, path_type=Path))
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["text", "json", "markdown"]),
    default="text",
    help="Report output format.",
)
@click.option("--input-format", type=click.Choice(list(RDF_FORMAT_SUFFIXES)), help="RDF syntax; otherwise inferred from the filename.")
@click.option("--base-uri", callback=_base_uri_option, help="Absolute base IRI for relative identifiers; does not download a URL.")
@click.option(
    "-o", "--output",
    type=click.Path(path_type=Path),
    default=None,
    help="Write report to file instead of stdout.",
)
@click.option("--timeout", type=click.FloatRange(min=0, min_open=True), default=30.0, help="HTTP timeout in seconds, including JSON-LD contexts.")
@click.option(
    "--skip-resolution",
    is_flag=True,
    default=False,
    help="Skip HTTP resolution (offline mode).",
)
def check(
    file: Path, output_format: str, output: Path | None, timeout: float,
    skip_resolution: bool, input_format: str | None, base_uri: str | None,
) -> None:
    """Check a local ontology file."""
    console = Console(stderr=True)
    console.print(f"Checking [bold]{escape(str(file))}[/bold] …")

    options = {}
    if input_format:
        options["format"] = input_format
    if base_uri:
        options["base_uri"] = base_uri
    try:
        report, _mermaid = asyncio.run(
            run_full_validation(
                file, include_mermaid=False, skip_resolution=skip_resolution, timeout=timeout,
                **options,
            )
        )
    except Exception as exc:
        raise click.ClickException("Validation could not complete. " + (str(exc).strip() or type(exc).__name__)) from exc

    if output_format == "json":
        result = report_as_json(report)
    elif output_format == "markdown":
        result = report_as_markdown(report)
    else:
        result = None

    if output:
        if result is None:
            with output.open("w", encoding="utf-8") as stream:
                print_report(report, Console(file=stream, color_system=None))
        else:
            output.write_text(result, encoding="utf-8")
        console.print(f"Report written to [bold]{escape(str(output))}[/bold]")
    elif result is not None:
        click.echo(result)
    else:
        print_report(report)

    sys.exit(1 if report.has_errors else 0)


@main.command()
@click.argument("namespaces", nargs=-1)
@click.option(
    "--timeout",
    type=click.FloatRange(min=0, min_open=True),
    default=PROBE_TIMEOUT,
    help="HTTP timeout in seconds for each lookup.",
)
def prefetch(namespaces: tuple[str, ...], timeout: float) -> None:
    """Cache common vocabularies in advance."""
    console = Console()
    if not caching_enabled():
        console.print(
            "All caching is off. Set [bold]ASKWOL_CACHE=on[/bold]."
        )
        sys.exit(1)
    if not enabled():
        console.print(
            "Resolution cache is off. Set [bold]ASKWOL_RESOLUTION_CACHE=on[/bold]."
        )
        sys.exit(1)

    targets = list(namespaces) or list(COMMON_NAMESPACES)
    results = asyncio.run(prefetch_namespaces(targets, timeout=timeout))

    kept = 0
    failed = 0
    for check in results:
        if check.status == Status.OK and check.is_valid_rdf:
            if load_resolution(check.uri) is None:
                outcome = "[yellow]not kept[/yellow]"
            else:
                kept += 1
                outcome = "[green]cached[/green]"
        elif check.status == Status.SKIP:
            outcome = "[yellow]skipped[/yellow]"
        elif check.status == Status.OK:
            failed += 1
            outcome = "[yellow]no RDF[/yellow]"
        else:
            failed += 1
            outcome = f"[red]{escape(check.error or 'failed')}[/red]"
        console.print(f"  {escape(check.uri)}  {outcome}")
    console.print(
        f"{len(results)} {'vocabulary' if len(results) == 1 else 'vocabularies'}, "
        f"{kept} cached in [bold]{escape(str(cache_dir()))}[/bold]"
    )
    sys.exit(1 if failed else 0)


BUSY_WAIT_SECONDS = 15.0
RATE_LIMIT_WAIT_SECONDS = 60.0
DEFAULT_SERVICE_URL = "http://127.0.0.1:8000"


def _service_ready(client: httpx.Client, health_url: str, wait: float) -> bool:
    """True once askwol answers health check within `wait` seconds."""
    deadline = time.monotonic() + wait
    while True:
        try:
            if client.get(health_url, timeout=5).status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)


@main.command()
@click.argument("urls", nargs=-1)
@click.option(
    "--from",
    "url_file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="More URLs to warm, one per line, # for comment.",
)
@click.option(
    "--base-url",
    default=DEFAULT_SERVICE_URL,
    show_default=True,
    help="Base URL of askwol to warm.",
)
@click.option(
    "--wait",
    type=click.FloatRange(min=0),
    default=60,
    show_default=True,
    help="Seconds to wait for askwol to start.",
)
@click.option(
    "--timeout",
    type=click.FloatRange(min=0, min_open=True),
    default=420,
    show_default=True,
    help="Seconds one validation may take.",
)
@click.option(
    "--retries",
    type=click.IntRange(min=0),
    default=8,
    show_default=True,
    help="Times to retry one example when askwol is busy.",
)
def warm(
    urls: tuple[str, ...], url_file: Path | None, base_url: str, wait: float,
    timeout: float, retries: int,
) -> None:
    """Validate example ontologies to cache their reports."""
    console = Console()
    root = base_url.rstrip("/")
    targets = [
        (example.label, f"{root}/validate?{urlencode({'url': example.url})}")
        for example in EXAMPLE_ONTOLOGIES
    ]
    targets.append((SAMPLE_LABEL, f"{root}/{SAMPLE_VALIDATE_PATH}"))

    extra = list(urls)
    if url_file is not None:
        extra += [
            line.strip()
            for line in url_file.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
    seen = {example.url for example in EXAMPLE_ONTOLOGIES}
    for url in extra:
        if url in seen:
            continue
        seen.add(url)
        targets.append((url, f"{root}/validate?{urlencode({'url': url})}"))

    failures = 0
    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        if not _service_ready(client, f"{root}/health", wait):
            console.print(
                f"[red]No answer[/red] from [bold]{escape(root)}[/bold] "
                f"within {wait:.0f}s, so nothing was warmed."
            )
            sys.exit(1)
        for label, url in targets:
            for attempt in range(retries + 1):
                started = time.monotonic()
                cache_status = None
                try:
                    response = client.get(url)
                    status = str(response.status_code)
                    cache_status = response.headers.get(REPORT_CACHE_HEADER)
                except httpx.HTTPError as exc:
                    status = type(exc).__name__
                taken = time.monotonic() - started
                if status not in {"503", "429"} or attempt == retries:
                    break
                time.sleep(RATE_LIMIT_WAIT_SECONDS if status == "429" else BUSY_WAIT_SECONDS)
            if status == "200" and cache_status == "fresh":
                outcome = f"[green]cached[/green] in {taken:.2f}s"
            else:
                failures += 1
                if status == "200":
                    status = (
                        "source unavailable, older report served"
                        if cache_status == "stale" else "no fresh report in cache"
                    )
                outcome = f"[red]{escape(status)}[/red] after {taken:.2f}s"
            console.print(f"  {escape(label[:56]):<58} {outcome}")
    console.print(
        f"{len(targets)} {'report' if len(targets) == 1 else 'reports'}, "
        f"{len(targets) - failures} cached"
    )
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
