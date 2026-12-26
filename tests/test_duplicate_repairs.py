"""Score each redundant primitive once and protect shared hatch edges."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.cad_controller import CADController
from src.cad_database import CADDatabase
from src.cad_understanding.validators import get_validation_report, propose_repair_plan, validate_geometry


@pytest.fixture
def db(tmp_path):
    db = CADDatabase(str(tmp_path / "repair.db"))
    db.activate_drawing("test.dwg", str(tmp_path / "test.dwg"))
    return db


def line(db, handle, start=(0, 0, 0), end=(10, 0, 0), layer="0"):
    db.upsert_entity(handle, "Line", "AcDbLine", layer=layer, geometry={"start": start, "end": end})


def report(db, checks=None):
    result = validate_geometry(checks=checks, database=db)
    assert result["ok"], result
    return result["data"]["validation_report"]


@pytest.mark.parametrize("checks", [None, ["duplicate_entities"], ["overlapping_lines"]])
def test_duplicate_line_has_one_scored_issue_with_all_enabled_reasons(db, checks):
    line(db, "B", (10, 0, 0), (0, 0, 0))
    line(db, "A")
    result = report(db, checks)
    assert result["passed"] and result["score"] == 90
    assert result["issue_count"] == result["warning_count"] == 1
    (issue,) = result["issues"]
    reasons = checks or ["duplicate_entities", "overlapping_lines"]
    assert issue["issue_type"] == reasons[0]
    assert issue["handles"] == ["A", "B"]
    assert issue["evidence"]["reasons"] == reasons
    cached = get_validation_report(db)["data"]["validation_report"]
    assert cached["score"] == 90 and cached["issues"][0]["evidence"]["reasons"] == reasons


def test_three_identical_lines_cost_two_repairs_and_circle_has_one_reason(db):
    for handle in ("C", "A", "B"):
        line(db, handle)
    for handle in ("D", "E"):
        db.upsert_entity(handle, "Circle", "AcDbCircle",
                         geometry={"center": [1, 2, 0], "radius": 7, "normal": [0, 0, 1]})
    result = report(db, ["duplicate_entities", "overlapping_lines"])
    assert result["issue_count"] == 3 and result["score"] == 70
    assert [i["handles"] for i in result["issues"]] == [["A", "B"], ["A", "C"], ["D", "E"]]
    assert result["issues"][-1]["evidence"]["reasons"] == ["duplicate_entities"]
    plan = propose_repair_plan([], db)["data"]["plan"]
    assert [s["args"]["handle"] for s in plan["steps"]] == ["B", "C", "E"]
    assert plan["requires_confirmation"]


def test_opt_in_partial_overlaps_are_3d_review_only(db):
    line(db, "A", (0, 0, 0), (2, 4, 6))
    line(db, "B", (3, 6, 9), (1, 2, 3))
    line(db, "C", (3, 6, 9), (4, 8, 12))  # shared endpoint
    line(db, "D", (1, 2, 4), (3, 6, 10))  # different Z
    line(db, "E", (1, 2, 3), (3, 6, 9), layer="ALT")
    line(db, "F", (1, 2, 3), (1, 2, 5))  # intersection at one point
    assert report(db, ["duplicate_entities", "overlapping_lines"])["issues"] == []
    result = report(db, ["partial_line_overlaps"])
    assert result["review_count"] == 1 and result["score"] == 100
    (issue,) = result["issues"]
    assert issue["handles"] == ["A", "B"]
    assert issue["evidence"]["shared_segment"] == [[1, 2, 3], [2, 4, 6]]
    assert not propose_repair_plan([], db)["data"]["plan"]["steps"]


@pytest.mark.parametrize("geometry,allowed", [
    ({}, False),
    ({"associative": True, "boundary_handles": ["b"]}, False),
    ({"associative": True, "boundary_handles": ["A"]}, True),
    ({"associative": False}, True),
])
def test_hatch_boundaries_gate_duplicate_deletion(db, geometry, allowed):
    line(db, "A")
    line(db, "B")
    db.upsert_entity("H", "Hatch", "AcDbHatch", geometry=geometry)
    report(db)
    plan = propose_repair_plan([], db)["data"]["plan"]
    assert bool(plan["steps"]) is allowed
    if not allowed:
        assert "hatch" in plan["alternatives"][0]["reason"].lower()


def test_only_full_scan_requests_hatch_loop_handles(monkeypatch):
    edge = SimpleNamespace(ObjectName="AcDbLine", Handle="a")
    hatch = SimpleNamespace(ObjectName="AcDbHatch", Handle="H", Layer="0", Color=256, Linetype="ByLayer",
                            AssociativeHatch=True, NumberOfLoops=1, GetLoopAt=Mock(return_value=[edge]))
    doc = SimpleNamespace(ModelSpace=SimpleNamespace(Count=1, Item=lambda _: hatch))
    ctrl = object.__new__(CADController)
    ctrl.doc = doc
    ctrl.acad = SimpleNamespace(ActiveDocument=doc)
    ctrl._ensure_connected = lambda: None
    monkeypatch.setattr("src.cad_controller.win32com.client.Dispatch", lambda proxy: proxy)
    ctrl.scan_model_space(detail_level="standard", include_bounding_boxes=False)
    hatch.GetLoopAt.assert_not_called()
    result = ctrl.scan_model_space(detail_level="full", include_bounding_boxes=False)
    assert result["entities"][0]["boundary_handles"] == ["A"]
    hatch.GetLoopAt.side_effect = RuntimeError("Unavailable")
    incomplete = ctrl.scan_model_space(detail_level="full", include_bounding_boxes=False)
    assert "boundary_handles" not in incomplete["entities"][0]
    assert "Unavailable" in incomplete["warning"]
