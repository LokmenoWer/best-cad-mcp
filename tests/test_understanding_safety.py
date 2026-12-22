"""A repair may rely only on native geometry in the active drawing and scan."""

from __future__ import annotations

import pytest

from src.cad_database import CADDatabase
from src.cad_understanding import constraints, semantic_graph, validators
from src.cad_understanding.dimension_binding import bind_dimension_to_geometry
from src.scan_state import ScanPage


@pytest.fixture
def db(tmp_path):
    database = CADDatabase(str(tmp_path / "geometry.sqlite"))
    database.activate_drawing("fixture.dwg", str(tmp_path / "fixture.dwg"))
    return database


def _publish(db, *rows):
    count = len(rows)
    assert (
        db.upsert_entities_batch(
            list(rows),
            derive_bbox=False,
            derive_topology=False,
            scan=ScanPage(count, 0, count, count, {}, "replace"),
        )
        == count
    )


def _line(handle, **geometry):
    return {"handle": handle, "type": "AcDbLine", "geometry": {"start": [0, 0, 0], "end": [10, 0, 0], **geometry}}


def _circle(handle, **geometry):
    return {
        "handle": handle,
        "type": "AcDbCircle",
        "geometry": {"center": [5, 0, 0], "radius": 5, "normal": [0, 0, 1], **geometry},
    }


def _issues(db, *checks):
    result = validators.validate_geometry(checks=list(checks), database=db)
    assert result["ok"], result
    return result["data"]["validation_report"]["issues"]


def _plan(db, issue_ids=None):
    result = validators.propose_repair_plan(issue_ids or [], db)
    assert result["ok"], result
    return result["data"]["plan"]


@pytest.mark.parametrize(
    "other",
    [
        _circle("B", center=[5, 0, 10]),
        _circle("B", normal=[0, 1, 0]),
        _circle("B", normal=[0, 0, -1]),
        _circle("B", radius=5.0000002),
        _circle("B", center=[5.0000001, 0, 0]),
        {**_circle("B"), "layer": "NOTES"},
        {**_circle("B"), "color": 1},
        {**_circle("B"), "linetype": "HIDDEN"},
        {**_circle("B"), "lineweight": 35},
    ],
)
def test_distinct_circles_are_never_delete_candidates(db, other):
    _publish(db, _circle("A"), other)
    assert not _issues(db, "duplicate_entities")
    assert not _plan(db)["steps"]


@pytest.mark.parametrize(
    "kind,geometry",
    [
        ("AcDbCircle", {}),
        ("AcDbCircle", {"center": [0, 0, 0], "radius": 5}),
        ("AcDbCircle", {"center": [0, 0], "radius": 5, "normal": [0, 0, 1]}),
        ("AcDbCircle", {"center": [0, 0, 0], "radius": 5, "normal": [0, 0]}),
        ("AcDbCircle", {"center": [0, 0, 0], "radius": 5, "normal": [0, 0, 0]}),
        ("AcDbCircle", {"center": [0, 0, 0], "radius": 0, "normal": [0, 0, 1]}),
        ("AcDbCircle", {"center": [0, 0, 0], "radius": True, "normal": [0, 0, 1]}),
        ("AcDbCircle", {"center": [0, 0, 0], "radius": float("inf"), "normal": [0, 0, 1]}),
        ("AcDbLine", {}),
        ("AcDbLine", {"length": 0}),
        ("AcDbLine", {"start": [0, 0], "end": [0, 0]}),
        ("AcDbLine", {"start": [0, 0, 0], "end": [0, 0, 0], "length": 10}),
        ("AcDbLine", {"start": [0, 0, 0], "end": [0, 0, 0], "length": 1e-10}),
        ("AcDbLine", {"start": [0, 0, 0], "end": [0, 0, 10**400]}),
        ("AcDbLine", {"start": [0, 0, 0], "end": [0, 0, False]}),
        ("AcDbLine", {"start": [0, 0, 0], "end": [0, 0, float("nan")]}),
        ("AcDbPolyline", {"start": [0, 0, 0], "end": [10, 0, 0]}),
        ("AcDbBlockReference", {}),
    ],
)
def test_matching_bounds_and_partial_geometry_do_not_prove_duplicates(db, kind, geometry):
    rows = [{"handle": h, "type": kind, "geometry": geometry, "bbox": [0, 0, 10, 10]} for h in ("A", "B")]
    _publish(db, *rows)
    assert not _issues(db, "duplicate_entities", "zero_length_lines", "overlapping_lines")
    assert not _plan(db)["steps"]


def test_lines_are_compared_in_three_dimensions(db):
    _publish(
        db,
        _line("A"),
        _line("B", start=[0, 0, 10], end=[10, 0, 10]),
        _line("C", start=[0, 0, 0], end=[0, 0, 10]),
        _line("D", start=[0.0001, 0, 20], end=[10, 0, 20]),
        {**_line("E"), "layer": "SECTION"},
    )
    assert not _issues(
        db, "zero_length_lines", "duplicate_entities", "overlapping_lines", "tiny_gaps_between_endpoints"
    )


def test_incomplete_scan_geometry_is_disclosed_when_checking_duplicates(db):
    _publish(db, _circle("A", normal=None), _line("B"))
    result = validators.validate_geometry(["duplicate_entities"], database=db)
    assert result["ok"] and "skipped 1" in result["warnings"][0]
    assert not result["data"]["validation_report"]["issues"]


@pytest.mark.parametrize(
    "first,second",
    [
        (_circle("B"), _circle("A")),
        (_line("A"), _line("B", start=[10, 0, 0], end=[0, 0, 0])),
        (
            _line("A"),
            {"handle": "B", "type": "AcDbLine", "geometry": {"start_point": [0, 0, 0], "end_point": [10, 0, 0]}},
        ),
    ],
)
def test_pair_requires_confirmation_and_both_members_still_exist(db, first, second):
    _publish(db, first, second)
    (issue,) = _issues(db, "duplicate_entities")
    assert set(issue["handles"]) == {"A", "B"}
    plan = _plan(db, [issue["issue_id"]])
    (step,) = plan["steps"]
    assert step["op"] == "delete_entity" and step["args"]["handle"] in {"A", "B"}
    assert plan["requires_confirmation"] and plan["risk_level"] == "high"
    assert db.get_entity("A") and db.get_entity("B")


@pytest.mark.parametrize(
    "a,b",
    [
        (_circle("A"), _circle("B", normal=None)),
        (_circle("A", center=[5, 0]), _circle("B", center=[5, 0])),
        (_line("A"), _line("B", start=[0, 0, 1], end=[10, 0, 1])),
        (_line("A"), _circle("B")),
        (_circle("A"), _circle("C")),
        (_circle("C"), _circle("B")),
    ],
)
def test_old_cached_report_cannot_authorize_an_unverified_deletion(db, monkeypatch, a, b):
    _publish(db, a, b)
    issue = {"issue_id": "old", "issue_type": "duplicate_entities", "handles": ["A", "B"]}
    monkeypatch.setattr(validators, "latest_validation_report", lambda _: {"issues": [issue]})
    plan = _plan(db)
    assert not plan["steps"] and not plan["dry_run_available"]
    assert plan["alternatives"][0]["option"] == "manual_review"


def test_changed_scan_while_checking_targets_aborts_plan(db, monkeypatch):
    _publish(db, _circle("A"), _circle("B"))
    assert _issues(db, "duplicate_entities")
    read = validators._deletion_evidence

    def replace(database, issues):
        old = read(database, issues)
        _publish(database, _circle("A"), _circle("B", radius=50))
        return old

    monkeypatch.setattr(validators, "_deletion_evidence", replace)
    result = validators.propose_repair_plan([], db)
    assert not result["ok"] and "plan" not in result["data"]


def test_short_nonzero_line_needs_manual_review(db):
    _publish(db, _line("A", end=[0, 0, 5e-10]))
    assert _issues(db, "zero_length_lines")
    assert not _plan(db)["steps"]


@pytest.mark.parametrize("handle", ["AA", "BB", "CC", "404"])
def test_public_binding_requires_a_scanned_annotation(db, handle):
    # Names, layers and text can look like dimension metadata.
    _publish(
        db,
        _circle("AA"),
        {**_line("BB"), "name": "RadialDimension", "layer": "DIMENSION"},
        {"handle": "CC", "type": "AcDbText", "geometry": {"text": "R5", "measurement": 5, "center": [5, 0, 0]}},
    )
    result = bind_dimension_to_geometry(handle, db)
    assert not result["ok"]
    assert not result["handles"] and result["data"]["handle"] == handle


def test_valid_annotation_with_no_measured_geometry_stays_unbound(db):
    _publish(db, {"handle": "D1", "type": "AcDbAlignedDimension", "geometry": {"measurement": 10}})
    result = bind_dimension_to_geometry("D1", db)
    assert result["ok"] and result["data"]["binding"]["status"] == "unbound"


@pytest.mark.parametrize("scale", [1, 2])
def test_native_radius_beats_a_text_override_and_a_concentric_decoy(db, scale):
    _publish(
        db,
        _circle("A", radius=10),
        _circle("B", radius=20),
        {
            "handle": "D",
            "type": "AcDbRadialDimension",
            "layer": "DIAMETER",
            "geometry": {
                "measurement": 10 * scale,
                "linear_scale_factor": scale,
                "text_override": f"R{20 * scale}",
                "center": [5, 0, 0],
                "chord_point": [15, 0, 0],
            },
        },
    )
    bound = bind_dimension_to_geometry("D", db)["data"]["binding"]
    best = bound["best_target"]
    assert bound["status"] == "bound" and bound["dimension_type"] == "radial"
    assert best["handle"] == "A" and best["drawing_actual"] == 10
    assert best["actual"] == 10 * scale and best["expected"] == 20 * scale
    assert best["evidence"]["value_evidence"]["source"] == "measurement"
    result = constraints.extract_dimension_constraints(db)
    (row,) = result["data"]["constraints"]
    assert row["constraint_type"] == "radius" and row["status"] == "violated"
    assert set(row["target_handles"]) == {"D", "A"}
    proposal = constraints.propose_constraint_repair_plan(database=db)["data"]["plan"]
    if scale == 1:
        (step,) = proposal["steps"]
        assert step["args"]["handle"] == "A" and step["args"]["scale"] == 2
    else:
        assert not proposal["steps"]


@pytest.mark.parametrize(
    "text,kind,actual,status",
    [
        ("R10", "radius", 10, "satisfied"),
        ("R20", "radius", 10, "violated"),
        ("20", "radius", 10, "violated"),
        ("Ø20", "diameter", 20, "satisfied"),
        ("4×%%c20", "diameter", 20, "satisfied"),
    ],
)
def test_text_only_radius_uses_diameter_only_when_explicit(db, text, kind, actual, status):
    _publish(
        db,
        _circle("A", radius=10),
        {
            "handle": "D",
            "type": "AcDbRadialDimension",
            "geometry": {"associated_handles": ["A"], "text_override": text},
        },
    )
    (row,) = constraints.extract_dimension_constraints(db)["data"]["constraints"]
    assert (row["constraint_type"], row["actual"], row["status"]) == (kind, actual, status)


@pytest.mark.parametrize(
    "text", ["%%c.5", "Ø.5", "⌀.5", "∅.5", "4x%%c.50", "4× ø .50", "REF ∅.5", r"\U+2205.5", r"{\H0.7x;Ø.5}"]
)
def test_legacy_subunit_diameter_never_doubles_the_hole(db, text):
    _publish(
        db,
        _circle("A", radius=0.25),
        {
            "handle": "D",
            "type": "AcDbRadialDimension",
            "geometry": {"associated_handles": ["A"], "text_override": text},
        },
    )
    (row,) = constraints.extract_dimension_constraints(db)["data"]["constraints"]
    assert (row["constraint_type"], row["actual"], row["status"]) == ("diameter", 0.5, "satisfied")
    assert not constraints.propose_constraint_repair_plan(database=db)["data"]["plan"]["steps"]


@pytest.mark.parametrize(
    "native,measurement,text,literal,expected,status",
    [
        ("Radial", 10, "Ø20", 20, 10, "satisfied"),
        ("Radial", 10, "REF ∅20", 20, 10, "satisfied"),
        ("Diametric", 20, r"\A1;REF R10", 10, 20, "satisfied"),
        ("Radial", 10, "4×%%C20", 20, 10, "satisfied"),
        ("Diametric", 20, "R10", 10, 20, "satisfied"),
        ("Radial", 10, "Ø30", 30, 15, "violated"),
        ("Diametric", 20, "R15", 15, 30, "violated"),
        ("Radial", 10, "R<> ±0.1", None, 10, "satisfied"),
        ("Diametric", 20, "4×%%c<> +0.2", None, 20, "satisfied"),
        ("Radial", 10, "REF 23 <>", None, 10, "satisfied"),
    ],
)
def test_native_circle_and_override_compare_like_quantities(db, native, measurement, text, literal, expected, status):
    _publish(
        db,
        _circle("A", radius=10),
        _circle("B", radius=20),
        {
            "handle": "D",
            "type": f"AcDb{native}Dimension",
            "geometry": {
                "measurement": measurement,
                "text_override": text,
                "center": [5, 0, 0],
                "chord_point": [15, 0, 0],
            },
        },
    )
    bound = bind_dimension_to_geometry("D", db)["data"]["binding"]
    assert bound["text_value"] == literal and bound["dimension_type"] == native.lower()
    target = bound["best_target"]
    assert (target["handle"], target["actual"], target["expected"]) == ("A", measurement, expected)
    (row,) = constraints.extract_dimension_constraints(db)["data"]["constraints"]
    assert (row["actual"], row["value"], row["status"]) == (measurement, expected, status)
    steps = constraints.propose_constraint_repair_plan(database=db)["data"]["plan"]["steps"]
    if status == "satisfied":
        assert not steps
    else:
        (step,) = steps
        assert step["args"]["handle"] == "A" and step["args"]["scale"] == 1.5


def test_semantic_type_and_label_restrict_a_handle_query(db):
    _publish(db, _circle("A"))
    semantic_graph.detect_semantic_objects("mechanical", database=db)

    def hits(**filters):
        result = semantic_graph.find_semantic_objects(handle="A", domain="mechanical", database=db, **filters)
        assert result["ok"]
        return result["data"]["semantic_objects"]

    (hole,) = hits(object_type="hole")
    assert hole["object_type"] == "hole"
    assert hits(object_type="hole", label_query=hole["label"].upper())
    assert not hits(object_type="bolt_circle_pattern")
    assert not hits(label_query="nonexistent")
    assert not hits(object_type="hole", label_query="nonexistent")
    assert not hits(object_type="title_block", label_query=hole["label"])
