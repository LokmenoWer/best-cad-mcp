import pytest

from src.cad_database import CADDatabase
from src.cad_understanding.plan import dry_run_cad_plan, validate_cad_plan
from src.cad_understanding.validators import propose_repair_plan, validate_geometry


def make_db(tmp_path):
    db = CADDatabase(str(tmp_path / "cad.db"))
    db.configure_context(workspace_root=str(tmp_path), conversation_id="conv", thread_id="thread")
    return db


def test_validate_geometry_detects_basic_issues(tmp_path):
    db = make_db(tmp_path)
    db.upsert_entity(
        "Z1",
        "Line",
        "AcDbLine",
        geometry={"start": [0, 0, 0], "end": [0, 0, 0]},
        bbox=(0, 0, 0, 0),
    )
    for handle in ("D1", "D2"):
        db.upsert_entity(
            handle,
            "Line",
            "AcDbLine",
            geometry={"start": [1, 1, 0], "end": [5, 1, 0]},
            bbox=(1, 1, 5, 1),
        )
    db.upsert_entity(
        "P1",
        "Polyline",
        "AcDbPolyline",
        geometry={"vertices": [[0, 0, 0], [1, 0, 0], [1, 1, 0]], "closed": False},
        bbox=(0, 0, 1, 1),
    )

    result = validate_geometry(
        checks=["zero_length_lines", "duplicate_entities", "unclosed_polylines"],
        database=db,
    )
    issues = result["data"]["validation_report"]["issues"]
    types = {issue["issue_type"] for issue in issues}

    assert result["ok"] is True
    assert {"zero_length_lines", "duplicate_entities", "unclosed_polylines"}.issubset(types)


def test_validate_geometry_uses_bbox_when_scanned_geometry_has_zero_placeholders(tmp_path):
    db = make_db(tmp_path)
    db.upsert_entity(
        "L1",
        "Line",
        "AcDbLine",
        geometry={"length": 0.0},
        bbox=(0, 20, 140, 20),
    )
    db.upsert_entity(
        "C1",
        "Circle",
        "AcDbCircle",
        geometry={"radius": 0.0},
        bbox=(50, -95, 90, -55),
    )
    db.upsert_entity(
        "C2",
        "Circle",
        "AcDbCircle",
        geometry={"radius": 0.0},
        bbox=(60, -85, 80, -65),
    )

    result = validate_geometry(
        checks=["zero_length_lines", "duplicate_entities"],
        database=db,
    )
    issues = result["data"]["validation_report"]["issues"]

    assert issues == []


def test_proposed_repair_plan_can_be_validated_and_dry_run(tmp_path):
    db = make_db(tmp_path)
    db.upsert_entity(
        "Z1",
        "Line",
        "AcDbLine",
        geometry={"start": [0, 0, 0], "end": [0, 0, 0]},
        bbox=(0, 0, 0, 0),
    )

    validation = validate_geometry(checks=["zero_length_lines"], database=db)
    issue_id = validation["data"]["validation_report"]["issues"][0]["issue_id"]
    repair = propose_repair_plan([issue_id], database=db)
    plan = repair["data"]["plan"]
    plan_validation = validate_cad_plan(plan)
    dry_run = dry_run_cad_plan(plan)

    assert repair["ok"] is True
    assert plan["steps"][0]["op"] == "delete_entity"
    assert plan_validation["ok"] is True
    assert dry_run["ok"] is True
    assert dry_run["handles"] == ["Z1"]


def test_repair_uses_native_closed_boolean_and_is_executable(tmp_path):
    db = make_db(tmp_path)
    db.upsert_entity("P1", "Polyline", "AcDbPolyline",
                     geometry={"vertices": [[0, 0, 0], [1, 0, 0], [1, 1, 0]], "closed": False},
                     bbox=(0, 0, 1, 1))
    validate_geometry(checks=["unclosed_polylines"], database=db)
    plan = propose_repair_plan([], database=db, boundary_handles=["P1"])["data"]["plan"]
    assert dry_run_cad_plan(plan)["ok"]
    assert plan["steps"][0]["args"] == {"handle": "P1", "closed": True}
    assert plan["steps"][0]["postconditions"] == [{"type": "closed", "target": "P1", "value": True}]
    assert plan["preconditions"][0]["type"] == "open_boundary"


@pytest.mark.parametrize("vertices,declared", [
    ([[211, 272, 0], [203, 272, 0]], True),
    ([[0, 1, 0], [1, 0, 0], [2, 1, 0]], False),
    ([[0, 0, 0], [5, 0, 0], [5, 5, 0], [0, 5, 0]], False),
    ([[0, 0, 0], [1, 0, 0], [2, 0, 0]], True),
    ([[0, 0, 0], [3, 2, 0], [0, 2, 0], [1, 0, 0]], True),
])
def test_open_symbols_and_unconfirmed_profiles_stay_in_review(tmp_path, vertices, declared):
    from src.cad_understanding.validators import get_validation_report

    db = make_db(tmp_path)
    db.upsert_entity("1294", "Polyline", "AcDbPolyline", layer="DIM",
                     geometry={"vertices": vertices, "closed": False, "bulges": [0] * (len(vertices) - 1)})
    validate_geometry(checks=["unclosed_polylines"], database=db)
    report = get_validation_report(db)["data"]["validation_report"]
    assert report["passed"] and report["score"] == 100
    assert report["review_count"] == report["issue_count"] == 1 and report["error_count"] == 0
    plan = propose_repair_plan([], db, boundary_handles=["1294"] if declared else None)["data"]["plan"]
    assert not plan["steps"] and plan["alternatives"][0]["option"] == "manual_review"


def test_native_boundary_changed_after_proposal_stops_execution(tmp_path, monkeypatch):
    from src.cad_tools import query_tools
    from src.cad_understanding.plan import execute_cad_plan
    from src.cad_understanding.plan_verification import check_condition

    db = make_db(tmp_path)
    geometry = {"vertices": [[0, 0, 0], [5, 0, 0], [5, 5, 0]], "closed": False}
    db.upsert_entity("A", "Polyline", "AcDbPolyline", layer="OUT", geometry=geometry)
    validate_geometry(checks=["unclosed_polylines"], database=db)
    plan = propose_repair_plan([], db, boundary_handles=["A"])["data"]["plan"]
    native = {"handle": "A", "type": "AcDbPolyline", "layer": "OUT", "bulges": [0, 0], **geometry}
    monkeypatch.setattr(query_tools.ctrl, "scan_model_space", lambda **kwargs: {"entities": [native]})
    assert check_condition(plan["preconditions"][0])["ok"]
    native["vertices"][2][1] = 3
    result = execute_cad_plan(plan, allow_modify=True, validate_after_plan=False)
    assert not result["ok"] and result["data"]["phase"] == "preconditions"


def test_boundary_changed_after_report_is_not_closed(tmp_path):
    db = make_db(tmp_path)
    for height in (5, 3):
        db.upsert_entity("A", "Polyline", "AcDbPolyline",
                         geometry={"vertices": [[0, 0, 0], [5, 0, 0], [5, height, 0]], "closed": False})
        if height == 5:
            validate_geometry(checks=["unclosed_polylines"], database=db)
    assert not propose_repair_plan([], db, boundary_handles=["A"])["data"]["plan"]["steps"]


def test_missing_dimensions_are_manual_review_only(tmp_path, monkeypatch):
    from src.cad_understanding import validators

    db = make_db(tmp_path)
    report = {"issues": [{"issue_id": "I1", "issue_type": "missing_dimensions", "handles": ["A1"]}]}
    monkeypatch.setattr(validators, "latest_validation_report", lambda _: report)
    plan = propose_repair_plan([], database=db)["data"]["plan"]
    assert not plan["steps"] and not plan["dry_run_available"]
    assert plan["alternatives"][0]["option"] == "manual_review"


@pytest.mark.parametrize("x,hits", [(192, True), (197, False), (194, False)])
def test_dimension_line_crosses_frame_interior_only(tmp_path, x, hits):
    db = make_db(tmp_path)
    db.upsert_entity("D", "Dimension", "AcDbAlignedDimension", geometry={
        "extension_line_1_point": [150, 165], "extension_line_2_point": [150, 315],
        "dimension_line_point": [x, 240], "text_position": [197 if hits else 192, 240],
    })
    db.upsert_entity("F", "Line", "AcDbLine", geometry={"start": [180, 285], "end": [180, 293]})
    db.upsert_entity("L", "Line", "AcDbLine", geometry={"start": [210, 279], "end": [194, 290]})
    boxes = [{"bbox": [165, 285, 194, 293], "handles": ["F"]}]
    result = validate_geometry(["annotation_overlap"], db, annotation_boxes=boxes)
    report = result["data"]["validation_report"]
    assert report["passed"] is not hits and report["issue_count"] == int(hits)
    if hits:
        assert report["issues"][0]["handles"] == ["D", "F"]
        assert report["issues"][0]["actual"]["crossing_handle"] == "D"
        assert not propose_repair_plan([], db)["data"]["plan"]["steps"]


def test_text_alone_cannot_locate_dimension_line(tmp_path):
    db = make_db(tmp_path)
    db.upsert_entity("D", "Dimension", "AcDbAlignedDimension", geometry={
        "extension_line_1_point": [150, 165], "extension_line_2_point": [150, 315], "text_position": [192, 240],
    })
    result = validate_geometry(["annotation_overlap"], db, annotation_boxes=[{"bbox": [165, 285, 194, 293]}])
    assert not result["handles"] and "skipped 1" in result["warnings"][0]
