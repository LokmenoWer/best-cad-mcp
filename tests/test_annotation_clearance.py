"""Text clearance is checked against finite strokes and swept curves in XY."""

import math

import pytest

from src.cad_database import CADDatabase
from src.cad_understanding.annotation_boxes import annotation_crossings
from src.cad_understanding.ir_builder import build_drawing_ir
from src.cad_understanding.validators import get_validation_report, validate_geometry


def _entity(handle, kind, **geometry):
    return {"handle": handle, "type": f"AcDb{kind}", "geometry": geometry}


def _crossings(entities, box):
    warnings = []
    hits = list(annotation_crossings(entities, [box], warnings))
    assert not warnings
    return [hit[0] for hit in hits]


def test_hole_mouth_arc_and_centerline_inside_dimension_text():
    box = {"bbox": [162, 216.7, 172, 220.4], "handles": ["F1"]}
    arc = _entity("A1", "Arc", center=[165, 245, 0], radius=25, start_angle=0.284, end_angle=5.999)
    line = _entity("B1", "Line", start=[160, 220, 0], end=[175, 220, 0])
    assert _crossings([arc], box) == ["A1"]
    assert _crossings([line], box) == ["B1"]
    assert _crossings([arc, line], box) == ["A1", "B1"]


@pytest.mark.parametrize("bounds,hit", [
    ([-1, -1, 1, 1], False),  # circle encloses the text
    ([-6, -6, 6, 6], True),   # circle is inside the text
    ([5, -1, 6, 1], False),   # external tangency
    ([3, 4, 6, 7], False),    # corner touch
    ([-3, -4, 3, 4], False),  # four corners on the circumference
    ([2.9, 3.9, 3.1, 4.1], True),
])
def test_circle_outline_only(bounds, hit):
    circle = _entity("C", "Circle", center=[0, 0], radius=5, normal=[0, 0, -1])
    assert bool(_crossings([circle], {"bbox": bounds})) == hit


@pytest.mark.parametrize("angles,bounds,hit", [
    ({"start_angle": 350, "end_angle": 10, "angle_unit": "degree"}, [4.99, -0.03, 5.1, 0.03], True),
    ({"start_angle": 350, "end_angle": 10, "angle_unit": "degree"}, [-6, -1, -4, 1], False),
    ({"start_angle": -0.1, "end_angle": 0.1}, [4, -1, 6, 1], True),  # arc entirely inside
    ({"start_angle": -1, "end_angle": 1}, [5, -1, 6, 1], False),  # tangent
    ({"start_angle": 0, "end_angle": 1}, [4, -1, 6, 0], False),  # endpoint on edge
    ({"start_angle": 0, "end_angle": math.pi}, [2.999999, 3.999999, 3.000001, 4.000001], True),
    ({"start_parameter": 6.0, "end_parameter": 0.2, "parameter_unit": "radian",
      "start_angle": 90, "end_angle": 180, "angle_unit": "degree"}, [4.9, -0.1, 5.1, 0.1], True),
])
def test_arc_sweep_clipped_to_open_box(angles, bounds, hit):
    arc = _entity("A", "Arc", center=[0, 0], radius=5, **angles)
    assert bool(_crossings([arc], {"bbox": bounds})) == hit


def test_vertical_text_uses_its_own_clearance_and_allows_a_broken_centerline():
    box = {"bbox": [4, -5, 6, 5], "handles": ["f1"]}
    strokes = [
        _entity("F1", "Circle", center=[5, 0], radius=1),
        _entity("B1", "Line", start=[-10, 0], end=[4, 0]),
        _entity("B2", "Line", start=[6, 0], end=[10, 0]),
    ]
    assert not _crossings(strokes, box)
    strokes.append(_entity("B3", "Line", start=[0, 4.5], end=[10, 4.5]))
    assert _crossings(strokes, box) == ["B3"]


@pytest.fixture
def db(tmp_path):
    database = CADDatabase(str(tmp_path / "clearance.db"))
    database.configure_context(workspace_root=str(tmp_path), drawing_name="plate.dwg")
    return database


def _report(db, boxes, checks=None):
    result = validate_geometry(checks, db, annotation_boxes=boxes)
    assert result["ok"]
    report = result["data"]["validation_report"]
    return report, report["coverage"]["annotation_overlap"]


def test_coverage_distinguishes_missing_disabled_checked_and_incomplete(db):
    boxes = [{"bbox": [0, 0, 1, 1]}]
    db.upsert_entity("C", "Circle", "AcDbCircle", geometry={"center": [0, 0], "radius": 2})
    assert _report(db, None)[1]["status"] == "missing_input"
    assert _report(db, [], ["annotation_overlap"])[1]["status"] == "missing_input"
    assert _report(db, boxes, ["zero_length_lines"])[1]["status"] == "disabled"
    report, coverage = _report(db, boxes)
    assert report["passed"] and coverage["status"] == "passed"
    assert coverage["checked_by_type"] == {"circle": 1}
    assert coverage["hit_count"] == 0 and coverage["box_count"] == 1

    db.upsert_entity("E", "Ellipse", "AcDbEllipse", geometry={})
    assert _report(db, boxes)[1]["status"] == "partial"
    db.upsert_entity("A", "Arc", "AcDbArc", geometry={"center": [0, 0], "radius": 1,
                                                     "start_angle": 0, "end_angle": math.pi})
    report, coverage = _report(db, boxes, ["annotation_overlap"])
    assert not report["passed"] and coverage["status"] == "failed"
    assert coverage["checked_by_type"] == {"arc": 1, "circle": 1}
    assert coverage["unsupported_by_type"] == {"ellipse": 1}
    assert coverage["hit_count"] == report["issue_count"] == 1
    assert report["issues"][0]["evidence"]["curve"]["sweep"] == math.pi
    cached = get_validation_report(db)["data"]["validation_report"]
    assert cached["coverage"] == report["coverage"]
    ir = build_drawing_ir(database=db, sections=["validation"])
    assert ir["sections"]["validation"]["coverage"] == report["coverage"]


def test_unsupported_and_unreliable_geometry_is_reported(db):
    db.upsert_entity("S", "Spline", "AcDbSpline", geometry={})
    db.upsert_entity("A", "Arc", "AcDbArc", geometry={"center": [0, 0], "radius": 2})
    db.upsert_entity("C", "Circle", "AcDbCircle", geometry={"center": [0, 0], "radius": 2, "normal": [0, 1, 0]})
    result = validate_geometry(["annotation_overlap"], db, annotation_boxes=[{"bbox": [-3, -3, 3, 3]}])
    assert not result["handles"] and any("skipped 2" in warning for warning in result["warnings"])
    coverage = result["data"]["validation_report"]["coverage"]["annotation_overlap"]
    assert coverage["status"] == "unsupported"
    assert coverage["skipped_by_type"] == {"circle": 1, "arc": 1}
    assert coverage["unsupported_by_type"] == {"spline": 1}


def test_existing_scoped_validation_cache_can_store_coverage(db):
    with db._conn() as conn:
        conn.execute("""CREATE TABLE cad_validation_reports (
            report_id TEXT, passed INTEGER, score REAL, issue_count INTEGER, issues TEXT, recommended_next_tools TEXT,
            generated_at TEXT, scan_id TEXT, workspace_id TEXT, drawing_id TEXT, conversation_id TEXT, thread_id TEXT,
            PRIMARY KEY (workspace_id, drawing_id, conversation_id, thread_id, report_id))""")
        conn.execute("INSERT INTO cad_validation_reports (report_id, score) VALUES ('old', 85)")
    _report(db, None)
    with db._conn() as conn:
        assert tuple(conn.execute(
            "SELECT score, coverage FROM cad_validation_reports WHERE report_id = 'old'"
        ).fetchone()) == (85, "{}")
    cached = get_validation_report(db)["data"]["validation_report"]
    assert cached["coverage"]["annotation_overlap"]["status"] == "missing_input"
