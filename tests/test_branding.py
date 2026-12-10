"""Wollie, the hand-drawn owl, replaces the previously hotlinked illustration.

The pages must not depend on a third-party image host, every image they
reference must really be served by the app, and the favicon must be on every
kind of page (the app's pages and a report rendered on its own).
"""

from __future__ import annotations

import re
import struct
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from askwol import branding, web
from askwol.models import ValidationReport
from askwol.pipeline import run_full_validation
from askwol.report_html import render_report


@pytest.fixture
def client():
    return TestClient(web.app)


def _png_size(data: bytes) -> tuple[int, int]:
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    return struct.unpack(">II", data[16:24])


@pytest.mark.parametrize("path", ["/", "/guide"])
def test_every_static_asset_a_page_references_is_served(client, path):
    response = client.get(path)
    assert response.status_code == 200
    html = response.text
    names = set(re.findall(r'(?:src|href)="static/([^"]+)"', html))
    assert {"wollie-h1.png", "wollie-touch-180.png"} <= names
    for name in names:
        response = client.get(f"/static/{name}")
        assert response.status_code == 200, name
        assert response.headers["content-type"] == "image/png"
        assert "max-age" in response.headers["cache-control"]
        _png_size(response.content)


@pytest.mark.parametrize("path", ["/", "/guide"])
def test_social_card_image_is_wollie_at_a_usable_size(client, path):
    html = client.get(path).text
    url = re.search(r'<meta property="og:image" content="([^"]+)"', html).group(1)
    assert url.endswith("/askwol/static/wollie-og.png")
    name = url.rsplit("/", 1)[1]
    assert _png_size(client.get(f"/static/{name}").content) == (1200, 630)
    assert 'og:image:width" content="1200"' in html
    assert 'og:image:height" content="630"' in html


def test_favicon_is_embedded_on_every_kind_of_page(client, monkeypatch):
    monkeypatch.setenv("ASKWOL_STATS_TOKEN", "t")
    landing = Path(__file__).resolve().parents[1] / "html" / "index.html"
    icons = branding.FAVICON_LINK.splitlines()
    assert 'sizes="32x32" media="(min-resolution: 1.5dppx)"' in icons[0]
    assert 'sizes="16x16"' in icons[1] and "media=" not in icons[1]
    pages = {
        "landing": landing.read_text(encoding="utf-8"),
        "home": client.get("/").text,
        "guide": client.get("/guide").text,
        "stats": client.get("/stats", params={"token": "t"}).text,
        "report": render_report(ValidationReport(file="x.ttl")),
    }
    for name, html in pages.items():
        assert re.findall(r'<link rel="icon"[^>]+>', html) == icons, name


def test_stats_logo_is_prefixed_behind_a_sub_path(client, monkeypatch):
    monkeypatch.setenv("ASKWOL_STATS_TOKEN", "t")
    monkeypatch.setattr(web, "ROOT_PATH", "/askwol")
    html = client.get("/stats", params={"token": "t"}).text
    assert '<img src="/askwol/static/wollie-h1.png"' in html
    assert client.get("/static/wollie-h1.png").status_code == 200


def test_static_urls_are_prefixed_behind_a_sub_path(client, monkeypatch):
    monkeypatch.setattr(web, "ROOT_PATH", "/askwol")
    html = client.get("/").text
    assert 'src="/askwol/static/wollie-h1.png"' in html
    assert 'href="/askwol/static/wollie-touch-180.png"' in html
    # the absolute social-card URL must not be rewritten
    assert 'content="https://lod-4tu.tudelft.nl/askwol/static/wollie-og.png"' in html


async def _validate_in_process(tmp_path, display_name, *, kind, base_uri=None):
    """Validate without a worker process, since this test is about the page's assets."""
    return await run_full_validation(
        tmp_path, display_name=display_name, base_uri=base_uri, skip_resolution=True,
    )


@pytest.mark.parametrize("root_path", ["", "/askwol"])
def test_report_loads_mermaid_from_the_app(root_path, monkeypatch):
    monkeypatch.setattr(web, "ROOT_PATH", root_path)
    monkeypatch.setattr(web, "RATE_LIMIT_MAX_REQUESTS", 0)
    monkeypatch.setattr(web, "run_isolated_validation", _validate_in_process)
    ontology = b"""\
@prefix : <urn:askwol:example:> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
: a owl:Ontology .
:Example a owl:Class .
"""

    with TestClient(web.app, root_path=root_path) as client:
        report = client.post(
            f"{root_path}/validate", files={"file": ("example.ttl", ontology, "text/turtle")},
        )
        assert report.status_code == 200
        preload = re.search(r'<link rel="modulepreload" href="([^"]+)">', report.text)
        assert preload is not None
        module_url = preload.group(1)
        assert module_url.startswith(f"{root_path}/static/")
        module = client.get(module_url)
        assert module.status_code == 200
        assert module.headers["content-type"].startswith("text/javascript")


def test_static_route_cannot_read_files_outside_its_folder(client):
    assert client.get("/static/../web.py").status_code == 404
    assert client.get("/static/%2e%2e/web.py").status_code == 404
