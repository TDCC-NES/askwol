import pytest
from rdflib import Graph, Literal, Namespace
from rdflib.namespace import DCTERMS, OWL, RDF, RDFS, SKOS

from askwol.definition_docs import check_definition_documentation
from askwol.models import Status, ValidationReport
from askwol.report import report_as_markdown

EX = Namespace("https://example.org/ont#")
EXT = Namespace("http://xmlns.com/foaf/0.1/")
OBO = Namespace("http://purl.obolibrary.org/obo/")


def test_internal_class_and_property_missing_docs_are_reported():
    g = Graph()
    g.add((EX["ontology"], RDF.type, OWL.Ontology))
    g.add((EX["Person"], RDF.type, OWL.Class))
    g.add((EX["knows"], RDF.type, OWL.ObjectProperty))
    g.add((EX["knows"], RDFS.label, Literal("knows", lang="en")))

    report = check_definition_documentation(g)

    assert report.total_definitions == 2
    assert len(report.issues) == 2
    assert any(i.term.endswith("Person") and "label" in i.missing and "comment" in i.missing for i in report.issues)
    assert any(i.term.endswith("knows") and i.missing == ["comment"] for i in report.issues)


def test_external_reused_terms_are_ignored():
    g = Graph()
    g.add((EX["ontology"], RDF.type, OWL.Ontology))
    g.add((EXT["Person"], RDF.type, OWL.Class))

    report = check_definition_documentation(g)

    assert report.total_definitions == 0
    assert report.issues == []


def test_obo_style_class_without_documentation_is_reported():
    obo = Namespace("http://purl.obolibrary.org/obo/")
    term = obo["RXNO_0000001"]
    g = Graph()
    g.add((obo["rxno.owl"], RDF.type, OWL.Ontology))
    g.add((term, RDF.type, OWL.Class))

    report = check_definition_documentation(g)

    assert report.total_definitions == 1
    assert report.with_label == report.with_comment == 0
    assert [(issue.term, issue.missing) for issue in report.issues] == [
        (str(term), ["label", "comment"]),
    ]


@pytest.mark.parametrize("properties", [[], [RDFS.label], [RDFS.label, RDFS.comment]])
def test_deprecated_terms_are_exempt_but_documentation_counts_remain_actual(properties):
    g = Graph()
    g.add((EX["ontology"], RDF.type, OWL.Ontology))
    g.add((EX["OldClass"], RDF.type, OWL.Class))
    g.add((EX["OldClass"], OWL.deprecated, Literal(True)))
    for prop in properties:
        g.add((EX["OldClass"], prop, Literal("Documentation", lang="en")))

    report = check_definition_documentation(g)

    assert report.total_definitions == 1
    assert report.issues == []
    check = report.checks[0]
    assert check.status == Status.OK
    assert check.has_label is (RDFS.label in properties)
    assert check.has_comment is (RDFS.comment in properties)
    assert report.with_label == int(RDFS.label in properties)
    assert report.with_comment == int(RDFS.comment in properties)
    assert report.documented_definitions == int(len(properties) == 2)
    assert check.deprecated == "owl:deprecated"


@pytest.mark.parametrize(
    "inverse_triple",
    [
        pytest.param((EX["hasChild"], OWL.inverseOf, EX["hasParent"]), id="forward"),
        pytest.param((EX["hasParent"], OWL.inverseOf, EX["hasChild"]), id="reverse"),
    ],
)
def test_inverse_exemption_works_in_either_assertion_direction(inverse_triple):
    g = Graph()
    g.add((EX["ontology"], RDF.type, OWL.Ontology))
    g.add((EX["hasParent"], RDF.type, OWL.ObjectProperty))
    g.add((EX["hasParent"], RDFS.label, Literal("has parent", lang="en")))
    g.add((EX["hasParent"], RDFS.comment, Literal("Relates a person to a parent.", lang="en")))
    g.add((EX["hasChild"], RDF.type, OWL.ObjectProperty))
    g.add((EX["hasChild"], RDFS.label, Literal("has child", lang="en")))
    g.add(inverse_triple)

    report = check_definition_documentation(g)

    assert report.issues == []
    child_check = next(c for c in report.checks if c.term.endswith("hasChild"))
    assert child_check.has_comment is True
    assert child_check.status == Status.OK


def test_inverse_property_still_flagged_when_partner_also_lacks_a_comment():
    g = Graph()
    g.add((EX["ontology"], RDF.type, OWL.Ontology))
    g.add((EX["hasParent"], RDF.type, OWL.ObjectProperty))
    g.add((EX["hasParent"], RDFS.label, Literal("has parent", lang="en")))
    g.add((EX["hasChild"], RDF.type, OWL.ObjectProperty))
    g.add((EX["hasChild"], RDFS.label, Literal("has child", lang="en")))
    g.add((EX["hasChild"], OWL.inverseOf, EX["hasParent"]))

    report = check_definition_documentation(g)

    assert any(i.term.endswith("hasParent") and i.missing == ["comment"] for i in report.issues)
    assert any(i.term.endswith("hasChild") and i.missing == ["comment"] for i in report.issues)


def test_inverse_exemption_does_not_cover_a_missing_label():
    g = Graph()
    g.add((EX["ontology"], RDF.type, OWL.Ontology))
    g.add((EX["hasParent"], RDF.type, OWL.ObjectProperty))
    g.add((EX["hasParent"], RDFS.label, Literal("has parent", lang="en")))
    g.add((EX["hasParent"], RDFS.comment, Literal("Relates a person to a parent.", lang="en")))
    g.add((EX["hasChild"], RDF.type, OWL.ObjectProperty))
    g.add((EX["hasChild"], OWL.inverseOf, EX["hasParent"]))

    report = check_definition_documentation(g)

    assert any(i.term.endswith("hasChild") and i.missing == ["label"] for i in report.issues)


def test_markdown_report_includes_labels_and_comments_sections():
    g = Graph()
    g.add((EX["ontology"], RDF.type, OWL.Ontology))
    g.add((EX["Person"], RDF.type, OWL.Class))
    g.add((EX["Person"], RDFS.label, Literal("Person", lang="en")))

    full = ValidationReport(file="example.ttl")
    full.definition_docs = check_definition_documentation(g)

    md = report_as_markdown(full)
    assert "## Labels" in md
    assert "## Comments" in md
    assert "| Term | Type | Label |" in md
    assert "| Term | Type | Comment |" in md
    assert "| `Person` | Class | ok |" in md
    assert "| `Person` | Class | recommendation: missing |" in md


def _ontology_with(term, triples):
    g = Graph()
    g.add((EX["ontology"], RDF.type, OWL.Ontology))
    g.add((term, RDF.type, OWL.Class))
    for predicate, value in triples:
        g.add((term, predicate, value))
    return g


def test_skos_pref_label_counts_as_a_label():
    g = _ontology_with(EX["Person"], [
        (SKOS.prefLabel, Literal("Person", lang="en")),
        (RDFS.comment, Literal("A human being.", lang="en")),
    ])

    report = check_definition_documentation(g)

    assert report.with_label == 1
    assert report.issues == []


@pytest.mark.parametrize("secondary", [SKOS.altLabel, SKOS.hiddenLabel])
def test_secondary_skos_labels_are_not_a_label(secondary):
    g = _ontology_with(EX["Person"], [
        (secondary, Literal("Person", lang="en")),
        (RDFS.comment, Literal("A human being.", lang="en")),
    ])

    report = check_definition_documentation(g)

    assert report.with_label == 0
    assert [i.missing for i in report.issues] == [["label"]]


@pytest.mark.parametrize("definition", [OBO["IAO_0000115"], SKOS.definition, DCTERMS.description])
def test_alternative_definition_properties_count_as_a_definition(definition):
    g = _ontology_with(EX["Person"], [
        (RDFS.label, Literal("Person", lang="en")),
        (definition, Literal("A human being.", lang="en")),
    ])

    report = check_definition_documentation(g)

    assert report.with_comment == 1
    assert report.issues == []


@pytest.mark.parametrize(
    ("value", "definition"),
    [
        pytest.param(Literal(" \t"), SKOS.definition, id="blank"),
        pytest.param(EX["illustration"], DCTERMS.description, id="iri"),
    ],
)
def test_blank_or_non_literal_alternatives_do_not_count(value, definition):
    person = EX["Person"]
    g = _ontology_with(person, [(SKOS.prefLabel, value), (definition, value)])

    report = check_definition_documentation(g)

    assert [issue.missing for issue in report.issues] == [["label", "comment"]]

    g.add((person, SKOS.prefLabel, Literal("Person", lang="en")))
    g.add((person, definition, Literal("A human being.", lang="en")))

    assert check_definition_documentation(g).issues == []


@pytest.mark.parametrize(
    ("definition", "comments"),
    [
        pytest.param(Literal("Relates a person to a friend.", lang="en"), 2, id="text"),
        pytest.param(Literal(""), 0, id="blank"),
    ],
)
def test_inverse_partner_satisfies_the_comment_check_with_text(definition, comments):
    g = Graph()
    g.add((EX["ontology"], RDF.type, OWL.Ontology))
    for name in ("hasFriend", "friendOf"):
        g.add((EX[name], RDF.type, OWL.ObjectProperty))
        g.add((EX[name], RDFS.label, Literal(name, lang="en")))
    g.add((EX["hasFriend"], OWL.inverseOf, EX["friendOf"]))
    g.add((EX["friendOf"], SKOS.definition, definition))

    report = check_definition_documentation(g)

    assert report.with_comment == comments
    assert len(report.missing_comment) == 2 - comments
