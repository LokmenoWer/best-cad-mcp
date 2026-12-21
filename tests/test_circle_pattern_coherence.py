import math
from pathlib import Path

import pytest

from src.cad_database import CADDatabase
from src.cad_understanding import semantic_graph
from src.cad_understanding.semantic_graph import detect_semantic_objects, get_semantic_graph


def _database(tmp_path: Path) -> CADDatabase:
    database = CADDatabase(str(tmp_path / "cad.db"))
    database.configure_context(
        workspace_root=str(tmp_path),
        conversation_id="circle-patterns",
        thread_id="coherence",
        drawing_name="patterns.dwg",
        drawing_path=str(tmp_path / "patterns.dwg"),
    )
    return database


def _circle(database: CADDatabase, handle: str, center, radius: float = 5.0, *, layer="HOLES", z=0.0):
    x, y = center
    database.upsert_entity(
        handle,
        "Circle",
        "AcDbCircle",
        layer=layer,
        geometry={"center": [x, y, z], "radius": radius},
        bbox=(x - radius, y - radius, x + radius, y + radius),
        topology_detail="full",
    )


def _polar(angle_degrees, pitch_radius=40.0, origin=(0.0, 0.0)):
    angle = math.radians(angle_degrees)
    return origin[0] + pitch_radius * math.cos(angle), origin[1] + pitch_radius * math.sin(angle)


def _patterns(result):
    return [
        item
        for item in result["data"]["semantic_objects"]
        if item["object_type"] in {"bolt_circle_pattern", "hole_pattern"}
    ]


def test_remote_equal_radius_outlier_does_not_form_global_pattern(tmp_path):
    database = _database(tmp_path)
    _circle(database, "A", (0.0, 0.0))
    _circle(database, "B", (0.0, 20.0))
    _circle(database, "REMOTE", (1000.0, 0.0))

    result = detect_semantic_objects("mechanical", database=database)

    assert result["ok"], result
    assert _patterns(result) == []


def test_separate_regular_rows_become_distinct_local_patterns(tmp_path):
    database = _database(tmp_path)
    first = {"A0", "A1", "A2"}
    second = {"B0", "B1", "B2"}
    for index, x in enumerate((0.0, 20.0, 40.0)):
        _circle(database, f"A{index}", (x, 0.0))
        _circle(database, f"B{index}", (x + 500.0, 0.0))

    result = detect_semantic_objects("mechanical", database=database)
    groups = {frozenset(item["entity_handles"]) for item in _patterns(result)}

    assert groups == {frozenset(first), frozenset(second)}


def test_square_hole_grid_accepts_xyz_scan_points(tmp_path):
    database = _database(tmp_path)
    expected = {"BL", "TL", "BR", "TR"}
    for handle, center in {
        "BL": (-24.0, -24.0),
        "TL": (-24.0, 24.0),
        "BR": (24.0, -24.0),
        "TR": (24.0, 24.0),
    }.items():
        _circle(database, handle, center)

    result = detect_semantic_objects("mechanical", database=database)

    assert result["ok"], result
    pattern = next(item for item in _patterns(result) if set(item["entity_handles"]) == expected)
    assert pattern["object_type"] == "bolt_circle_pattern"
    assert pattern["properties"]["grid_spacing_deviation_ratio"] == 0.0
    assert pattern["properties"]["angular_step_degrees"] == pytest.approx(90.0)


def test_regular_bolt_circle_retains_radial_pattern(tmp_path):
    database = _database(tmp_path)
    expected = {"N", "E", "S", "W"}
    for handle, center in {
        "N": (0.0, 40.0),
        "E": (40.0, 0.0),
        "S": (0.0, -40.0),
        "W": (-40.0, 0.0),
    }.items():
        _circle(database, handle, center)

    result = detect_semantic_objects("mechanical", database=database)
    pattern = next(item for item in _patterns(result) if set(item["entity_handles"]) == expected)

    assert pattern["object_type"] == "bolt_circle_pattern"
    assert pattern["properties"]["radial_deviation_ratio"] <= 1e-9


def test_rectangular_grid_has_equal_radii_but_not_equal_angles(tmp_path):
    database = _database(tmp_path)
    for i, point in enumerate([(-40, -20), (-40, 20), (40, 20), (40, -20)]):
        _circle(database, f"A{i}", point)

    (pattern,) = _patterns(detect_semantic_objects("mechanical", database=database))
    assert pattern["object_type"] == "hole_pattern"
    props = pattern["properties"]
    assert props["radial_deviation_ratio"] == pytest.approx(0.0)
    assert props["grid_spacing_deviation_ratio"] == 0.0
    assert props["angular_spacing_deviation_ratio"] > 0.3
    assert props["uniform_angular_spacing"] is False
    assert props["angular_step_degrees"] is None
    assert props["pitch_circle_diameter"] is None


@pytest.mark.parametrize(
    "angles",
    [
        [0, 75, 180, 255],  # opposite pairs have exactly the same distance to the centroid
        [0, 0, 90, 90, 180, 180, 270, 270],  # duplicate holes
        [5, 65, 125, 185, 245],  # missing member across the wraparound
        [359, 0, 119, 120, 239, 240],  # three nearly coincident pairs
    ],
)
def test_incomplete_or_uneven_angular_samples_do_not_prove_a_bolt_circle(tmp_path, angles):
    database = _database(tmp_path)
    for i, angle in enumerate(angles):
        _circle(database, f"A{i}", _polar(angle))
    patterns = _patterns(detect_semantic_objects("mechanical", database=database))
    assert all(pattern["object_type"] != "bolt_circle_pattern" for pattern in patterns)


def test_radial_shift_with_correct_angles_cannot_qualify(tmp_path):
    database = _database(tmp_path)
    for i, angle in enumerate((0, 90, 180, 270)):
        _circle(database, f"A{i}", _polar(angle, 40 if i % 2 else 44))
    patterns = _patterns(detect_semantic_objects("mechanical", database=database))
    assert all(pattern["object_type"] != "bolt_circle_pattern" for pattern in patterns)


def test_angular_evidence_survives_translation_order_and_wrapping(tmp_path):
    database = _database(tmp_path)
    origin = (1900002.0, -450007.0)
    for i in (4, 2, 3, 0, 6, 5, 1):
        center = _polar(359.999 + i * 360 / 7, 34.5, origin)
        _circle(database, f"A{i}", center)

    detect_semantic_objects("mechanical", database=database)
    (pattern,) = _patterns(get_semantic_graph(database=database))
    assert pattern["object_type"] == "bolt_circle_pattern"
    props = pattern["properties"]
    assert props["estimated_pattern_center"] == pytest.approx(origin)
    assert props["pitch_circle_diameter"] == pytest.approx(69.0)
    assert props["angular_step_degrees"] == pytest.approx(360 / 7)
    assert props["uniform_angular_spacing"] is True
    assert props["angular_spacing_deviation_ratio"] < 1e-8
    assert props["evidence_handles"] == [f"A{i}" for i in range(7)]
    assert props["rule_name"] == "coherent_equal_radius_pattern"


@pytest.mark.parametrize("separate_by", ["layer", "elevation", "radius", "pitch"])
def test_concentric_arrays_keep_independent_membership(tmp_path, separate_by):
    database = _database(tmp_path)
    origin = (123, 37)
    for i in range(4):
        _circle(database, f"A{i}", _polar(90 * i, 28, origin))
        _circle(
            database,
            f"B{i}",
            _polar(90 * i, 47 if separate_by == "pitch" else 28, origin),
            layer="DRILL" if separate_by == "layer" else "HOLES",
            radius=3 if separate_by == "radius" else 5,
            z=12.0 if separate_by == "elevation" else 0.0,
        )

    patterns = _patterns(detect_semantic_objects("mechanical", database=database))
    assert len(patterns) == 2
    assert all(pattern["object_type"] == "bolt_circle_pattern" for pattern in patterns)
    assert {tuple(p["entity_handles"]) for p in patterns} == {
        tuple(f"{prefix}{i}" for i in range(4)) for prefix in ("A", "B")
    }


def test_two_unrelated_layers_do_not_complete_each_others_pattern(tmp_path):
    database = _database(tmp_path)
    for i in range(4):
        _circle(database, f"A{i}", _polar(90 * i), layer="PART" if i % 2 else "REFERENCE")
    assert not _patterns(detect_semantic_objects("mechanical", database=database))


def test_linear_pattern_has_undefined_angular_evidence(tmp_path):
    database = _database(tmp_path)
    for i in range(3):
        _circle(database, f"A{i}", (i * 20.0, 0.0))
    (pattern,) = _patterns(detect_semantic_objects("mechanical", database=database))
    assert pattern["object_type"] == "hole_pattern"
    assert pattern["properties"]["angular_spacing_deviation_ratio"] is None
    assert pattern["properties"]["uniform_angular_spacing"] is None
    assert pattern["properties"]["angular_step_degrees"] is None
    assert pattern["properties"]["linear_spacing_deviation_ratio"] == 0.0


def test_partial_concentric_group_cannot_be_split_into_confident_arrays(tmp_path):
    database = _database(tmp_path)
    for i, angle in enumerate((0, 90, 180, 270)):
        _circle(database, f"A{i}", _polar(angle, 28))
    for i, angle in enumerate((0, 75, 180, 255)):
        _circle(database, f"B{i}", _polar(angle, 47))
    patterns = _patterns(detect_semantic_objects("mechanical", database=database))
    assert all(pattern["object_type"] != "bolt_circle_pattern" for pattern in patterns)


def test_generic_domain_keeps_geometry_without_assigning_bolt_semantics(tmp_path):
    database = _database(tmp_path)
    for i in range(6):
        _circle(database, f"A{i}", _polar(30 + 60 * i), layer="HOLES" if i % 2 else "holes")
    (pattern,) = _patterns(detect_semantic_objects("generic", database=database))
    assert pattern["object_type"] == "hole_pattern"
    assert pattern["properties"]["count"] == 6
    assert pattern["properties"]["uniform_angular_spacing"] is True
    assert pattern["properties"]["pitch_circle_diameter"] == pytest.approx(80.0)
    assert pattern["properties"]["angular_step_degrees"] == pytest.approx(60.0)


def test_large_complete_circle_does_not_need_pairwise_search(monkeypatch):
    def unexpected(*args):
        pytest.fail("A complete circle should only require one angular sort")

    monkeypatch.setattr(semantic_graph, "_spatial_circle_components", unexpected)
    monkeypatch.setattr(semantic_graph, "_linear_pattern_quality", unexpected)
    count = 1024
    members = [
        {
            "handle": f"{i + 1:X}",
            "layer": "DRILL",
            "geometry": {"center": _polar(183.4 + 360 * i / count, 3000.0), "radius": 4.0},
        }
        for i in range(count)
    ]
    (pattern,) = semantic_graph._detect_circle_patterns(members, "mechanical")
    assert pattern["properties"]["count"] == count
    assert pattern["properties"]["angular_step_degrees"] == pytest.approx(360 / count)


def test_a_single_misplaced_hole_cannot_hide_in_a_large_array():
    count = 96
    members = [
        {
            "handle": f"{i + 1:X}",
            "layer": "DRILL",
            "geometry": {"center": _polar(360 * i / count + (0.1 if i == 0 else 0.0), 300.0), "radius": 4.0},
        }
        for i in range(count)
    ]
    assert not semantic_graph._detect_circle_patterns(members, "mechanical")
