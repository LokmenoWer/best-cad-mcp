import pytest

from src.cad_database import CADDatabase
from src.cad_understanding.analysis import _domain_scores, analyze_drawing_intent, summarize_drawing


@pytest.mark.parametrize("datum", ["A-B", "A-A", "E-E", "S-S"])
def test_datum_and_section_labels_do_not_change_the_domain(datum):
    entities = [
        {"type": "AcDbCircle"}, {"type": "AcDbCircle"}, {"type": "AcDbAlignedDimension"},
        {"type": "AcDbText", "geometry": {"text": "输出轴"}},
    ]
    baseline = _domain_scores(entities, [], [])
    assert baseline[0] == "mechanical"
    for count in range(1, 8):
        labels = [{"type": "AcDbText", "geometry": {"text": datum}}] * count
        assert _domain_scores(entities + labels, [], []) == baseline


@pytest.mark.parametrize("name, domain", [("A-WALL", "architecture"), ("e-power", "electrical"), ("S-BEAM", "structural")])
def test_discipline_prefixes_apply_only_to_the_start_of_a_layer_name(name, domain):
    inferred, ranks = _domain_scores([], [{"name": name}], [])
    assert inferred == domain
    assert ranks[0]["evidence_sources"][name[:2].lower()] == ["layer"]
    prefix_label = name[:2] + "X"
    other = [{"type": "AcDbBlockReference", "geometry": {"block_name": prefix_label}}]
    assert _domain_scores(other, [{"name": "X" + prefix_label}], [{"name": prefix_label}])[0] == "generic"


@pytest.mark.parametrize("label", ["斜齿圆柱齿轮", "轴承", "键槽", "Ø25H7", "H7/g6", "30h9", "100 H14"])
def test_single_circle_with_mechanical_annotation(label):
    entities = [{"type": "AcDbCircle"}, {"type": "AcDbMText", "properties": {"text_string": label}}]
    domain, ranks = _domain_scores(entities, [], [])
    assert domain == "mechanical"
    assert any("annotation" in origins for origins in ranks[0]["evidence_sources"].values())


def test_fit_codes_need_context_and_cannot_come_from_identifiers():
    assert _domain_scores([{"type": "AcDbText", "geometry": {"text": "H7"}}], [], [])[0] == "generic"
    entities = [{"type": "AcDbCircle", "handle": "F7", "layer": "H7"}]
    assert _domain_scores(entities, [], [{"name": "G6"}])[0] == "generic"
    entities.append({"type": "AcDbAlignedDimension", "geometry": '{"text_override":"<>H7"}'})
    assert _domain_scores(entities, [], [])[0] == "mechanical"


def test_repeated_evidence_is_counted_once_and_reports_every_source():
    entities = [{"type": "AcDbText", "layer": "M-GEAR", "geometry": {"text": "Gear Gear"}}] * 20
    domain, ranks = _domain_scores(entities, [{"name": "M-GEAR"}], [{"name": "gear"}])
    assert domain == "mechanical"
    assert ranks[0]["score"] == 1
    assert ranks[0]["evidence_sources"] == {"gear": ["layer", "block", "annotation"]}


def test_summary_and_intent_explain_ties_and_recalculate_after_a_hint(tmp_path):
    db = CADDatabase(str(tmp_path / "drawing.db"))
    db.configure_context(workspace_root=str(tmp_path), drawing_name="test.dwg")
    db.upsert_entity("11", "Text", "AcDbText", geometry={"text": "section"})
    summary = summarize_drawing(database=db)["data"]
    intent = analyze_drawing_intent(database=db)["data"]
    assert summary["inferred_domain"] == intent["inferred_domain"]
    assert summary["possible_domains"] == intent["ranked_domains"]
    assert summary["domain_score_margin"] == intent["domain_score_margin"] == 0
    hinted = analyze_drawing_intent(domain_hint="Electrical", database=db)["data"]
    assert hinted["inferred_domain"] == "electrical"
    assert hinted["domain_score_margin"] == 1
    first, second = hinted["ranked_domains"][:2]
    assert first["evidence_sources"]["user domain_hint"] == ["domain_hint"]
    assert first["relative_score"] == first["confidence"] == 1.0
    assert second["relative_score"] == second["confidence"] == 0.5
