"""Ontologies offered as examples on main page."""

from __future__ import annotations

from pathlib import Path
from typing import NamedTuple


class ExampleOntology(NamedTuple):
    """Example button: label shown and URL it fills in."""

    label: str
    url: str


EXAMPLE_ONTOLOGIES: tuple[ExampleOntology, ...] = (
    ExampleOntology("FOAF", "http://xmlns.com/foaf/spec/index.rdf"),
    ExampleOntology("PROV-O", "https://www.w3.org/ns/prov.ttl"),
    ExampleOntology("Time", "https://www.w3.org/2006/time"),
    ExampleOntology(
        "GeoSPARQL",
        "https://raw.githubusercontent.com/opengeospatial/geosemantics-semantic-resources"
        "/refs/heads/main/resources/geosparql-swg/geosparql-1.1/ontologies/geo.ttl",
    ),
    ExampleOntology("Wine", "https://www.w3.org/TR/owl-guide/wine.rdf"),
    ExampleOntology("CIDOC CRM", "https://cidoc-crm.org/rdfs/7.1.3/CIDOC_CRM_v7.1.3.rdfs"),
)
EXAMPLE_URLS = frozenset(example.url for example in EXAMPLE_ONTOLOGIES)

SAMPLE_LABEL = "sample ontology"
SAMPLE_FILENAME = "sample.ttl"
SAMPLE_URL_PATH = f"ontologies/{SAMPLE_FILENAME}"
SAMPLE_VALIDATE_PATH = "validate/sample"
SAMPLE_CACHE_KEY = "askwol:sample"

_PACKAGED_SAMPLE = Path(__file__).parent / "ontologies" / SAMPLE_FILENAME
_CHECKOUT_SAMPLE = Path(__file__).resolve().parents[2] / "html" / "ontologies" / SAMPLE_FILENAME


def sample_ontology_path() -> Path:
    """Bundled sample ontology, from wheel or checkout."""
    return _PACKAGED_SAMPLE if _PACKAGED_SAMPLE.is_file() else _CHECKOUT_SAMPLE
