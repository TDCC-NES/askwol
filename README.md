# askwol

Check OWL ontologies during modelling and before publication. Get a report on namespaces, terms, metadata, documentation, and selected logical issues, plus an interactive class diagram in the web app.

[![Licence: MIT](https://img.shields.io/badge/Licence-MIT-blue.svg)](https://github.com/TDCC-NES/askwol/blob/main/LICENSE)
[![PyPI](https://img.shields.io/pypi/v/askwol)](https://pypi.org/project/askwol/)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![Tests](https://github.com/TDCC-NES/askwol/actions/workflows/tests.yml/badge.svg)](https://github.com/TDCC-NES/askwol/actions/workflows/tests.yml)

**[Try online](https://askwol.net)** · **[Publishing guide](https://lod-4tu.tudelft.nl/askwol/guide)**

<p align="center">
  <img src="https://raw.githubusercontent.com/TDCC-NES/askwol/main/docs/screenshot.png" alt="askwol web UI screenshot" width="720">
</p>

Supported formats: Turtle (`.ttl`), RDF/XML (`.rdf`, `.owl`), JSON-LD (`.jsonld`), N-Triples (`.nt`), and N3 (`.n3`). See the [full list of checks](https://lod-4tu.tudelft.nl/askwol/#what-do-you-get); each report section links to the matching guide entry.

Findings count individual issues, not checks:

| Severity | Meaning |
| --- | --- |
| **Error** | A parsing failure or a detected logical or structural problem. |
| **Warning** | A likely mistake or interoperability problem. |
| **Recommendation** | A publishing convention, such as metadata, licensing, or documentation. |

Reasoning uses the submitted document without imports. Passing these checks does not establish overall consistency or complete OWL conformance.

## Install

Python **3.12+** is required. For the CLI only, install with [pipx](https://pipx.pypa.io/stable/):

```bash
pipx install askwol
```

For local development, the web app, and the Python API (macOS/Linux):

```bash
git clone https://github.com/TDCC-NES/askwol.git
cd askwol
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
```

## Run locally

Run from the repository folder containing `pyproject.toml`, using the virtual environment above:

```bash
ASKWOL_ROOT_PATH= PYTHONPATH=src .venv/bin/python -m uvicorn \
  askwol.web:app --reload --reload-dir src --port 8000
```

Open the [checker](http://127.0.0.1:8000/), [guide](http://127.0.0.1:8000/guide), or [API docs](http://127.0.0.1:8000/docs). Python changes reload automatically; refresh the browser to see them. Stop with **Ctrl+C**.

## CLI

```bash
askwol check ontology.ttl
askwol check ontology.ttl --format json
askwol check ontology.ttl --format markdown -o report.md
askwol check ontology.ttl --skip-resolution
askwol check ontology.data --input-format turtle --base-uri https://example.org/ontology
askwol warm
askwol prefetch
askwol prefetch http://xmlns.com/foaf/0.1/ --timeout 20
```

For a source install, use `.venv/bin/askwol` instead of `askwol`.

- The CLI accepts local files. Download the raw RDF first when starting with a URL; a GitHub `/blob/` URL is an HTML file viewer.
- `--input-format turtle` selects the RDF input syntax. `--format` selects the report output format.
- `--base-uri https://example.org/ontology` supplies a base IRI for relative identifiers; it does not download a URL. An explicit `@base` or `xml:base` in the document is respected.
- `--timeout 60` sets the HTTP timeout in seconds, including remote JSON-LD contexts (default: `30`).
- `--skip-resolution` disables network access, including remote JSON-LD contexts; local checks and reasoning still run when parsing succeeds.
- Exit code `0` means no errors; `1` means errors were found. Warnings and recommendations do not change the exit code.
- `askwol warm` validates the example ontologies through a running service so their reports are cached, and exits `1` if an example could not be cached.
- `askwol prefetch` caches the vocabularies reports resolve most often, or the namespaces named on the command line, and exits `1` if one could not be fetched.

## API

Upload a file to the running app for a JSON report:

```bash
curl -F "file=@ontology.ttl" http://127.0.0.1:8000/api/validate
```

Both HTTP API endpoints accept RDF contents, rather than source URLs. For GitHub, select **Raw** and download the file contents first. Optional multipart fields select the syntax and base IRI:

```bash
curl -F "file=@ontology.data" -F "format=turtle" \
  -F "base_uri=https://example.org/ontology" http://127.0.0.1:8000/api/validate
```

Alternatively, POST JSON to `/api/validate/content` with `format`, `content` (RDF text, or a JSON-LD object/array), and optional `base_uri`. Add `?compact=true` to either endpoint for findings and execution coverage without term inventories.

JSON includes `severity_summary` with finding counts and `has_errors`. Input failures return HTTP `422`, with an `input_error` containing a stable `code`, an explanatory `message`, and optional `suggested_url` and `guide_url`. Parse diagnostics also include the selected `format`, a short `detail`, and `guidance`, with one-based `line` and `column` values when known. A `source` URL identifies a remote JSON-LD context when its origin is known. Full reports retain `parse_errors` for compatibility. Ontology checks are skipped when input fails. Invalid request envelopes instead return a `detail` list. Per-check `status` values (`ok`, `warn`, `fail`, `skip`) describe outcomes, not severity. `/health` reports service availability.

All interfaces reject HTML file viewers, even if their filenames end in `.owl`. Format selection uses an explicit input format, then a recognized content type, then the filename extension. Unknown local filenames default to Turtle; URLs need a recognized content type or RDF extension. `input_warnings` provides separate, unscored source guidance when identifiers resolve to `file://` locations. Supply the intended base IRI or declare it in the document to make relative identifiers independent of temporary upload paths. The web upload form has the same optional settings.

Reports disclose the actual RDF retrieval URL when namespace or import resolution discovers RDF through an HTML link or a known alternative. Imports that require this discovery receive a warning because other ontology tools may not follow it.

To run the same checks from Python:

```python
import asyncio
from askwol.pipeline import run_full_validation

report, _ = asyncio.run(run_full_validation("ontology.ttl", include_mermaid=False))
print(report.model_dump_json(indent=2))
```

## Docker

From the repository root, build and start the app, or rebuild after changes:

```bash
docker compose up -d --build --force-recreate
```

The app is available at http://127.0.0.1:8000/. Logs: `docker compose logs -f askwol`. Stop: `docker compose down`.

For automatic reloading during development:

```bash
cp docker-compose.override.yml.example docker-compose.override.yml
docker compose up --build
```

Keep that development override off production servers. The supplied production configuration uses **one web worker**, binds to `127.0.0.1:8000`, and persists usage data in `./data/`.

On a server, clone the repository, start the app, and warm the example cache:

```bash
docker compose up -d --build --force-recreate && docker compose exec -T askwol askwol warm
```

The warm command waits for the app to become healthy and prepares the example reports. It names any example it could not cache and exits with an error. The cache is stored in `./data/cache/`.

Put an HTTPS reverse proxy in front of the app. For example, with Caddy:

```caddy
askwol.example.com {
    encode zstd gzip
    request_body { max_size 25MB }
    reverse_proxy 127.0.0.1:8000
}
```

For updates, run `git pull`, then repeat the server deployment command above.

### Serving under a sub-path

For a deployment at `/askwol/`, put this in the repository's `.env` file:

```dotenv
ASKWOL_ROOT_PATH=/askwol
```

The reverse proxy must strip the prefix before forwarding. With Caddy:

```caddy
server.example.com {
    handle_path /askwol/* {
        reverse_proxy 127.0.0.1:8000
    }
}
```

## Configuration

Native Python runs read environment variables, not `.env` files. Docker Compose forwards `ASKWOL_ROOT_PATH` and `ASKWOL_STATS_TOKEN` from `.env`; add other overrides under the service's `environment` in a Compose override file. Restart native runs or recreate Compose containers after changing settings.

| Variable | Default | Purpose |
| --- | --- | --- |
| `ASKWOL_RATE_LIMIT` | `20` | Validation requests per client IP per minute, per worker; `0` disables. |
| `ASKWOL_CACHE_TTL` | 4 weeks for examples, 24 hours for other URLs | Report cache lifetime in seconds. A source change or an expired report triggers validation. |
| `ASKWOL_EXAMPLE_RECHECK` | `60` | Seconds before an example source is checked again; `0` checks on every visit. |
| `ASKWOL_CACHE` | `on` | Set to `off` to turn every cache off. |
| `ASKWOL_CACHE_DIR` | `data/cache` | Report cache directory; Docker uses `/data/cache`. |
| `ASKWOL_CACHE_RETRY_TTL` | `3600` | Seconds a report stays valid when a namespace or import could not be resolved. |
| `ASKWOL_CACHE_MAX_ENTRIES` | `200` | Reports kept on disk; the least recently used are dropped first. |
| `ASKWOL_CACHE_UPLOADS` | `off` | Set to `on` to cache reports for uploaded files. |
| `ASKWOL_CACHE_UPLOAD_TTL` | `3600` | Seconds a report for an uploaded file stays valid. |
| `ASKWOL_RESOLUTION_CACHE` | `on` | Set to `off` to turn off the vocabulary cache alone. |
| `ASKWOL_RESOLUTION_CACHE_DIR` | `resolutions` under `ASKWOL_CACHE_DIR` | Vocabulary cache directory. |
| `ASKWOL_RESOLUTION_TTL` | `86400` | Seconds a resolved vocabulary stays valid. |
| `ASKWOL_RESOLUTION_RETRY_TTL` | `3600` | Seconds a failed resolution stays valid before it is tried again. |
| `ASKWOL_RESOLUTION_MAX_ENTRIES` | `500` | Vocabularies kept on disk; the least recently used are dropped first. |
| `ASKWOL_RESOLUTION_MAX_BYTES` | `4000000` | Largest vocabulary kept, serialised as N-Triples. |
| `ASKWOL_PROBE_TIMEOUT` | `10` | Default timeout in seconds for each lookup `askwol prefetch` makes. |
| `ASKWOL_VALIDATION_TIMEOUT` | `300` | Maximum seconds per web job. |
| `ASKWOL_MAX_CONCURRENT_VALIDATIONS` | `2` | Concurrent web jobs per worker. |
| `ASKWOL_MAX_QUEUED_VALIDATIONS` | `2` | Waiting web jobs per worker; `0` disables queueing. |
| `ASKWOL_QUEUE_WAIT` | `30` | Maximum seconds a queued web job waits for a slot. |
| `ASKWOL_MAX_TRIPLES` | `500000` | Maximum triples per ontology. |
| `ASKWOL_MAX_NAMESPACES` | `500` | Maximum declared prefixes per ontology. |
| `ASKWOL_WORKER_MEMORY_MB` | 80% of the container's limit shared between concurrent jobs, else `2048` | Memory one validation may allocate, enforced on Linux; `0` disables the cap. A job that needs more is refused with 413. |
| `ASKWOL_MAX_IMPORTS` | `200` | Maximum declared imports per ontology. |
| `ASKWOL_OVERLAP_FETCHES` | `on` | Set to `off` to run the network fetches and the local checks one after another rather than at the same time. |
| `ASKWOL_USAGE_DB` | `data/usage.db` | Usage database path; Docker uses `/data/usage.db`. |
| `ASKWOL_USAGE_DISABLED` | unset | Set to `1` to disable usage tracking. |
| `ASKWOL_STATS_TOKEN` | unset | Enables access to usage statistics. |

Web uploads, API JSON request bodies and ontology URL downloads (including Python URL retrieval) default to **25 MiB**. Set `ASKWOL_MAX_SOURCE_BYTES` to override the limit in bytes. Local CLI/Python files have no byte cap and share the ontology size caps above. Requests to private/internal network addresses are blocked. Web jobs run in isolated subprocesses: timeouts return `504`, and requests rejected when the queue is full or the wait times out return `503`. Set the proxy timeout above the job timeout and enforce a proxy upload limit. The CLI runs without the web job timeout or concurrency limit.

A client disconnect cancels its job when the reverse proxy forwards the disconnect. Cancelled requests do not count as usage.

### Usage tracking

A local SQLite database records timestamps, source URLs or filenames, HTTP statuses, durations, and IP hashes salted with a per-database secret. No cookies or third-party tracking services are used.

Set `ASKWOL_STATS_TOKEN` to a long random value (generate one with `openssl rand -hex 32`) and apply it as described above. `/stats` is the HTML dashboard; `/api/stats` returns JSON. Authenticate with `?token=YOUR_TOKEN`, including on localhost. Totals and daily counts cover all recorded activity; average duration uses the last 30 days.

## Tests

After the source installation above, run from the repository root:

```bash
.venv/bin/python -m pytest tests/ -q
```

For manual checks, upload [`sample.ttl`](https://github.com/TDCC-NES/askwol/blob/main/html/ontologies/sample.ttl) or [`broken.ttl`](https://github.com/TDCC-NES/askwol/blob/main/html/ontologies/broken.ttl) through the local app. Contribution guidelines: [CONTRIBUTING.md](https://github.com/TDCC-NES/askwol/blob/main/CONTRIBUTING.md).

## Why askwol?

The name plays on OWL and [“Wol,” Owl's misspelled name](https://lists.w3.org/Archives/Public/www-webont-wg/2002Sep/0301.html) in *Winnie-the-Pooh*: ask Owl for a second opinion on your ontology. Wollie, to friends.

## Licence

[MIT](https://github.com/TDCC-NES/askwol/blob/main/LICENSE).
