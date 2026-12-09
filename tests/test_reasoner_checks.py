import pytest
from rdflib import Graph, Literal, Namespace
from rdflib.namespace import OWL, RDF, RDFS

from askwol.models import Status, ValidationReport
from askwol.reasoner_checks import run_reasoner_checks
from askwol.report import report_as_markdown

EX = Namespace("https://example.org/ont#")


def test_no_findings_do_not_establish_consistency():
    g = Graph()
    g.add((EX.ontology, RDF.type, OWL.Ontology))
    g.add((EX.Person, RDF.type, OWL.Class))
    g.add((EX.Person, RDFS.label, Literal("Person", lang="en")))

    report = run_reasoner_checks(g)

    assert report.consistent is None
    assert report.unsatisfiable_classes == []
    assert any(c.key == "ontology_consistency" and c.status == Status.OK for c in report.checks)

    keys = [c.key for c in report.checks]
    assert keys == [
        "ontology_consistency", "inconsistent_individuals", "key_collisions",
        "cardinality_contradictions", "unsatisfiable_classes",
    ]
    assert all(c.status == Status.OK for c in report.checks)
    assert report.inconsistent_individuals == []


def test_all_three_facets_always_present_when_unsatisfiable_class_only():
    g = Graph()
    g.add((EX.ontology, RDF.type, OWL.Ontology))
    g.add((EX.Cat, RDF.type, OWL.Class))
    g.add((EX.Dog, RDF.type, OWL.Class))
    g.add((EX.Cat, OWL.disjointWith, EX.Dog))
    g.add((EX.ImpossiblePet, RDF.type, OWL.Class))
    g.add((EX.ImpossiblePet, RDFS.subClassOf, EX.Cat))
    g.add((EX.ImpossiblePet, RDFS.subClassOf, EX.Dog))

    report = run_reasoner_checks(g)

    keys = {c.key: c.status for c in report.checks}
    assert {"ontology_consistency", "inconsistent_individuals", "unsatisfiable_classes"} <= set(keys)
    assert keys["inconsistent_individuals"] == Status.OK
    assert keys["unsatisfiable_classes"] == Status.WARN
    assert keys["ontology_consistency"] == Status.WARN

    assert "https://example.org/ont#ImpossiblePet" in report.unsatisfiable_classes
    assert any(c.key.startswith("unsatisfiable_class") and c.status == Status.WARN for c in report.checks)
    assert report.consistent is None


def test_disjoint_types_make_individual_inconsistent():
    g = Graph()
    g.add((EX.ontology, RDF.type, OWL.Ontology))
    g.add((EX.Cat, RDF.type, OWL.Class))
    g.add((EX.Dog, RDF.type, OWL.Class))
    g.add((EX.Cat, OWL.disjointWith, EX.Dog))
    g.add((EX.Fido, RDF.type, EX.Cat))
    g.add((EX.Fido, RDF.type, EX.Dog))

    report = run_reasoner_checks(g)

    assert report.consistent is False
    assert any("Fido" in item for item in report.inconsistent_individuals)
    assert any(c.key.startswith("inconsistent_individual") and c.status == Status.FAIL for c in report.checks)

    full = ValidationReport(file="example.ttl")
    full.reasoner = report

    md = report_as_markdown(full)
    assert "## Reasoner checks" in md
    assert "Logical findings" in md


def _graph(axioms: str) -> Graph:
    return Graph().parse(
        data="""
            @prefix : <https://example.org/ont#> .
            @prefix owl: <http://www.w3.org/2002/07/owl#> .
            @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
            : a owl:Ontology .
        """ + axioms,
        format="turtle",
    )


def test_self_disjoint_classes_and_their_subclasses_are_unsatisfiable():
    graph = _graph("""
        :A a owl:Class ; owl:disjointWith :A .
        :B a owl:Class ; rdfs:subClassOf :A .
        :C a owl:Class ; rdfs:subClassOf :B .
    """)
    original_triples = set(graph)

    report = run_reasoner_checks(graph)

    assert report.unsatisfiable_classes == [str(EX.A), str(EX.B), str(EX.C)]
    assert report.inconsistent_individuals == []
    assert report.consistent is None
    assert set(graph) == original_triples


def test_self_disjoint_membership_includes_inherited_types():
    report = run_reasoner_checks(_graph("""
        :A a owl:Class ; owl:disjointWith :A .
        :B a owl:Class ; rdfs:subClassOf :A .
        :direct a :A .
        :inherited a :B .
    """))

    assert report.inconsistent_individuals == [str(EX.direct), str(EX.inherited)]
    assert report.consistent is False


@pytest.mark.parametrize("axioms", [
    ":x a owl:Nothing .",
    ":A a owl:Class ; rdfs:subClassOf owl:Nothing . :x a :A .",
    """
        :A a owl:Class ; rdfs:subClassOf :B .
        :B a owl:Class ; rdfs:subClassOf owl:Nothing .
        :x a :A .
    """,
])
def test_named_membership_in_nothing_is_a_contradiction(axioms):
    report = run_reasoner_checks(_graph(axioms))

    assert report.inconsistent_individuals == [str(EX.x)]
    assert report.consistent is False
    assert str(OWL.Nothing) not in report.unsatisfiable_classes


@pytest.mark.parametrize(("individual", "declaration"), [
    ("<https://external.example/person>", ""),
    (":punnedClass", ":punnedClass a owl:Class ."),
    (":punnedProperty", ":punnedProperty a owl:ObjectProperty ."),
])
def test_named_disjoint_memberships_are_not_hidden_by_iri_or_schema_role(individual, declaration):
    report = run_reasoner_checks(_graph(f"""
        :A a owl:Class ; owl:disjointWith :B .
        :B a owl:Class .
        {declaration}
        {individual} a :A, :B .
    """))
    iri = individual.strip("<>") if individual.startswith("<") else str(EX[individual[1:]])

    assert report.inconsistent_individuals == [iri]
    assert report.consistent is False


def test_separate_disjoint_branches_and_schema_declarations_are_not_contradictions():
    report = run_reasoner_checks(_graph("""
        :A a owl:Class ; owl:disjointWith :B .
        :B a owl:Class .
        :C a owl:Class ; rdfs:subClassOf :A .
        :D a owl:Class ; rdfs:subClassOf :B .
        :p a owl:ObjectProperty ; rdfs:domain :C ; rdfs:range :D .
        :x :p :y .
        :punned a owl:Class, :C .
    """))

    assert report.inconsistent_individuals == []
    assert report.unsatisfiable_classes == []
    assert report.consistent is None


def test_unchecked_contradictions_do_not_expand_the_selected_reasoning_checks():
    report = run_reasoner_checks(_graph(":x owl:sameAs :y ; owl:differentFrom :y ."))

    assert report.inconsistent_individuals == []
    assert report.unsatisfiable_classes == []
    assert report.consistent is None


INTERSECTION_SHAPES = {
    "equivalent_to_a_blank_intersection":
        ":Impossible a owl:Class ; owl:equivalentClass [ a owl:Class ; owl:intersectionOf ( :Cat :Dog ) ] .",
    "intersection_on_the_named_class":
        ":Impossible a owl:Class ; owl:intersectionOf ( :Cat :Dog ) .",
    "subclass_of_a_blank_intersection":
        ":Impossible a owl:Class ; rdfs:subClassOf [ a owl:Class ; owl:intersectionOf ( :Cat :Dog ) ] .",
    "three_members":
        ":Impossible a owl:Class ; owl:equivalentClass [ a owl:Class ; owl:intersectionOf ( :Cat :Dog owl:Thing ) ] .",
}

DISJOINT_HEAD = """@prefix : <https://example.org/ont#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
<https://example.org/ont> a owl:Ontology .
:Cat a owl:Class . :Dog a owl:Class . :Cat owl:disjointWith :Dog .
"""


@pytest.mark.parametrize("shape", sorted(INTERSECTION_SHAPES))
def test_a_class_intersecting_disjoint_classes_is_unsatisfiable(shape):
    g = Graph()
    g.parse(data=DISJOINT_HEAD + INTERSECTION_SHAPES[shape], format="turtle")

    report = run_reasoner_checks(g)

    assert report.unsatisfiable_classes == [str(EX.Impossible)]


def test_an_intersection_of_classes_that_are_not_disjoint_is_satisfiable():
    g = Graph()
    g.parse(data="""@prefix : <https://example.org/ont#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
<https://example.org/ont> a owl:Ontology .
:Cat a owl:Class . :Pet a owl:Class .
:HousePet a owl:Class ; owl:equivalentClass [ a owl:Class ; owl:intersectionOf ( :Cat :Pet ) ] .
""", format="turtle")

    report = run_reasoner_checks(g)

    assert report.unsatisfiable_classes == []
    assert report.consistent is None


KEY_HEAD = """@prefix : <https://example.org/ont#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
<https://example.org/ont> a owl:Ontology .
:Person a owl:Class ; owl:hasKey ( :ssn ) .
:ssn a owl:DatatypeProperty .
:alice a owl:NamedIndividual, :Person ; :ssn "123" .
:bob a owl:NamedIndividual, :Person ; :ssn "123" .
"""


def test_two_different_individuals_sharing_a_key_value_are_reported():
    g = Graph()
    g.parse(data=KEY_HEAD + ":alice owl:differentFrom :bob .", format="turtle")

    report = run_reasoner_checks(g)

    assert report.key_collisions == [str(EX.alice), str(EX.bob)]
    assert report.consistent is False
    assert any(c.key == "key_collisions" and c.status == Status.FAIL for c in report.checks)


def test_a_shared_key_value_without_a_difference_assertion_is_not_reported():
    g = Graph()
    g.parse(data=KEY_HEAD, format="turtle")

    report = run_reasoner_checks(g)

    assert report.key_collisions == []


def test_a_key_of_two_properties_needs_both_values_to_match():
    g = Graph()
    g.parse(data="""@prefix : <https://example.org/ont#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
<https://example.org/ont> a owl:Ontology .
:Person a owl:Class ; owl:hasKey ( :ssn :born ) .
:alice a :Person ; :ssn "123" ; :born "1990" .
:bob a :Person ; :ssn "123" ; :born "1991" .
:alice owl:differentFrom :bob .
""", format="turtle")

    report = run_reasoner_checks(g)

    assert report.key_collisions == []


def test_an_empty_key_list_reports_nothing():
    g = Graph()
    g.parse(data="""@prefix : <https://example.org/ont#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
<https://example.org/ont> a owl:Ontology .
:Person a owl:Class ; owl:hasKey ( ) .
:alice a :Person . :bob a :Person .
:alice owl:differentFrom :bob .
""", format="turtle")

    report = run_reasoner_checks(g)

    assert report.key_collisions == []


def test_a_value_for_a_property_forbidden_by_a_restriction_is_reported():
    g = Graph()
    g.parse(data="""@prefix : <https://example.org/ont#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<https://example.org/ont> a owl:Ontology .
:hasParent a owl:ObjectProperty .
:Orphan a owl:Class ; owl:equivalentClass [
    a owl:Restriction ; owl:onProperty :hasParent ;
    owl:maxCardinality "0"^^xsd:nonNegativeInteger ] .
:kim a owl:NamedIndividual, :Orphan ; :hasParent :sam .
""", format="turtle")

    report = run_reasoner_checks(g)

    assert report.cardinality_contradictions == [str(EX.kim)]
    assert report.consistent is False
    assert any(c.key == "cardinality_contradictions" and c.status == Status.FAIL for c in report.checks)


ONE_PARENT = """@prefix : <https://example.org/ont#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
<https://example.org/ont> a owl:Ontology .
:hasMother a owl:ObjectProperty .
:OneMother a owl:Class ; rdfs:subClassOf [
    a owl:Restriction ; owl:onProperty :hasMother ; owl:maxCardinality 1 ] .
:kim a owl:NamedIndividual, :OneMother ; :hasMother :first, :second .
"""


def test_two_values_past_a_limit_of_one_are_reported_when_declared_different():
    g = Graph()
    g.parse(data="@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
                 + ONE_PARENT + ":first owl:differentFrom :second .", format="turtle")

    report = run_reasoner_checks(g)

    assert report.cardinality_contradictions == [str(EX.kim)]


def test_two_values_past_a_limit_of_one_are_not_reported_when_they_may_be_one_thing():
    g = Graph()
    g.parse(data="@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n" + ONE_PARENT, format="turtle")

    report = run_reasoner_checks(g)

    assert report.cardinality_contradictions == []


QUALIFIED = """@prefix : <https://example.org/ont#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<https://example.org/ont> a owl:Ontology .
:Cat a owl:Class .
:hasPet a owl:ObjectProperty .
:CatFree a owl:Class ; owl:equivalentClass [
    a owl:Restriction ; owl:onProperty :hasPet ; owl:onClass :Cat ;
    owl:maxQualifiedCardinality "0"^^xsd:nonNegativeInteger ] .
:kim a owl:NamedIndividual, :CatFree ; :hasPet :tiddles .
"""


def test_a_qualified_limit_of_zero_counts_only_values_of_that_class():
    with_cat = Graph()
    with_cat.parse(data=QUALIFIED + ":tiddles a :Cat .", format="turtle")
    without_cat = Graph()
    without_cat.parse(data=QUALIFIED, format="turtle")

    assert run_reasoner_checks(with_cat).cardinality_contradictions == [str(EX.kim)]
    assert run_reasoner_checks(without_cat).cardinality_contradictions == []


def test_the_new_findings_carry_their_own_rules():
    g = Graph()
    g.parse(data=KEY_HEAD + ":alice owl:differentFrom :bob .", format="turtle")

    rules = {finding.rule.value for finding in run_reasoner_checks(g).findings()}

    assert rules == {"reasoner.key-collision"}


XSD_BOOLEAN = "<http://www.w3.org/2001/XMLSchema#boolean>"


def test_a_datatype_qualified_limit_is_not_treated_as_unqualified():
    g = _graph("""
        :ages a owl:DatatypeProperty .
        :NoAge a owl:Class ; owl:equivalentClass [
            a owl:Restriction ; owl:onProperty :ages ;
            owl:maxQualifiedCardinality 0 ;
            owl:onDataRange <http://www.w3.org/2001/XMLSchema#integer> ] .
        :kim a :NoAge ; :ages "unknown" .
    """)

    assert run_reasoner_checks(g).cardinality_contradictions == []


def test_a_key_listing_a_property_expression_is_skipped():
    g = _graph("""
        :Person a owl:Class ; owl:hasKey ( :ssn [ owl:inverseOf :parentOf ] ) .
        :alice a :Person ; :ssn "123" .
        :bob a :Person ; :ssn "123" .
        :alice owl:differentFrom :bob .
    """)

    assert run_reasoner_checks(g).key_collisions == []


def test_a_malformed_key_list_is_ignored():
    g = _graph("""
        :Person a owl:Class ; owl:hasKey :notAList .
        :alice a :Person . :bob a :Person .
        :alice owl:differentFrom :bob .
    """)

    assert run_reasoner_checks(g).key_collisions == []


def test_a_boolean_limit_is_ignored():
    g = _graph(f"""
        :hasParent a owl:ObjectProperty .
        :Odd a owl:Class ; owl:equivalentClass [
            a owl:Restriction ; owl:onProperty :hasParent ;
            owl:maxCardinality "0"^^{XSD_BOOLEAN} ] .
        :kim a :Odd ; :hasParent :sam .
    """)

    assert run_reasoner_checks(g).cardinality_contradictions == []


def test_an_individual_typed_on_an_anonymous_restriction_is_checked():
    g = _graph("""
        :hasParent a owl:ObjectProperty .
        :kim a [ a owl:Restriction ; owl:onProperty :hasParent ; owl:maxCardinality 0 ] ;
            :hasParent :sam .
    """)

    assert run_reasoner_checks(g).cardinality_contradictions == [str(EX.kim)]


def test_a_restriction_inside_an_intersection_is_checked():
    g = _graph("""
        :Child a owl:Class .
        :hasParent a owl:ObjectProperty .
        :Foundling a owl:Class ; owl:equivalentClass [ a owl:Class ; owl:intersectionOf (
            :Child [ a owl:Restriction ; owl:onProperty :hasParent ; owl:maxCardinality 0 ] ) ] .
        :kim a :Foundling ; :hasParent :sam .
    """)

    assert run_reasoner_checks(g).cardinality_contradictions == [str(EX.kim)]


def test_a_nested_intersection_subsumes_every_member():
    g = _graph("""
        :Cat a owl:Class . :Dog a owl:Class . :Cat owl:disjointWith :Dog .
        :Impossible a owl:Class ; owl:equivalentClass [ a owl:Class ; owl:intersectionOf (
            :Cat [ a owl:Class ; owl:intersectionOf ( :Dog ) ] ) ] .
    """)

    assert run_reasoner_checks(g).unsatisfiable_classes == [str(EX.Impossible)]


def test_the_markdown_summary_names_a_key_collision():
    g = _graph("""
        :Person a owl:Class ; owl:hasKey ( :ssn ) .
        :alice a :Person ; :ssn "123" .
        :bob a :Person ; :ssn "123" .
        :alice owl:differentFrom :bob .
    """)
    full = ValidationReport(file="example.ttl")
    full.reasoner = run_reasoner_checks(g)

    md = report_as_markdown(full)

    assert "| Contradictions | detected |" in md
    assert full.reasoner.contradiction_summary() == "2 key collisions"


def test_the_summary_counts_agree_with_the_findings():
    g = _graph("""
        :hasParent a owl:ObjectProperty .
        :Orphan a owl:Class ; owl:equivalentClass [
            a owl:Restriction ; owl:onProperty :hasParent ; owl:maxCardinality 0 ] .
        :kim a :Orphan ; :hasParent :sam .
    """)

    assert run_reasoner_checks(g).contradiction_summary() == "1 cardinality contradiction"


def test_a_named_class_in_an_intersection_is_kept_when_it_has_its_own_members():
    g = _graph("""
        :A a owl:Class ; owl:disjointWith :B .
        :B a owl:Class ; owl:intersectionOf ( :X :Y ) .
        :C a owl:Class ; owl:equivalentClass [ a owl:Class ; owl:intersectionOf ( :A :B ) ] .
    """)

    assert run_reasoner_checks(g).unsatisfiable_classes == [str(EX.C)]
