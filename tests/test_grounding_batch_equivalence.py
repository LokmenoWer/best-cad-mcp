"""Compare batched primitive lookup and per-region scoring with independent single-handle reads."""

from contextlib import contextmanager
import json
from unittest.mock import patch

import pytest

from src.cad_database import CADDatabase
from src.cad_understanding import view_grounding as view

MATRIX = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
EXTENT = (0, 0, 300, 200)


@pytest.fixture
def db(tmp_path):
    database = CADDatabase(str(tmp_path / "views.db"))
    database.configure_context(workspace_root=str(tmp_path), drawing_name="first.dwg", thread_id="test")
    database.upsert_entity(
        "B", "Line", "AcDbLine", geometry={"start": [10, 20, 0], "end": [70, 55, 0]}, topology_detail="full"
    )
    database.upsert_entity(
        "10", "Circle", "AcDbCircle", geometry={"center": [40, 44, 0], "radius": 15}, topology_detail="summary"
    )
    database.upsert_entity(
        "2",
        "Polyline",
        "AcDbPolyline",
        geometry={"vertices": [[15, 12, 0], [45, 65, 0], [100, 15, 0]]},
        topology_detail="full",
    )
    return database


def _encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _single_reads(database, handles):
    return {handle: database.get_entity_topology(handle)["primitives"] for handle in handles if handle}


def _snapshot(db, granularity="both"):
    handles, boxes = view._visible_entity_bboxes(db, EXTENT, MATRIX)
    overlay, primitives, semantic, entities = view._overlay_items_for_granularity(
        db, handles, boxes, EXTENT, MATRIX, granularity
    )
    return {
        "snapshot_id": "S",
        "image": {"width": 300, "height": 200},
        "world_to_pixel": MATRIX,
        "pixel_to_world": MATRIX,
        "entity_screen_bboxes": boxes,
        "overlay_items": overlay,
        "entity_overlay_items": entities,
        "semantic_overlay_items": semantic,
        "primitive_overlay_items": primitives,
    }


def test_scoped_batch_matches_single_handle_fields_after_drawing_switch(db):
    handles = ["B", "2", "10", "B", "missing", "", None]
    expected = _single_reads(db, handles)
    actual = view._primitives_by_handle(db, handles)
    assert set(actual) == {"B", "2"}
    for handle in expected:
        assert _encode(actual.get(handle, [])) == _encode(expected[handle])
    db.configure_context(drawing_name="second.dwg")
    assert view._primitives_by_handle(db, handles) == {}
    db.upsert_entity(
        "B", "Line", "AcDbLine", geometry={"start": [155, 30, 0], "end": [160, 60, 0]}, topology_detail="full"
    )
    other = view._primitives_by_handle(db, handles)
    assert set(other) == {"B"} and other["B"] != actual["B"]
    assert _encode(other["B"]) == _encode(db.get_entity_topology("B")["primitives"])
    db.configure_context(drawing_name="first.dwg")
    assert _encode(view._primitives_by_handle(db, handles)) == _encode(actual)


def test_empty_batch_opens_no_database_connection(db):
    with patch.object(db, "_conn", side_effect=AssertionError("Unnecessary database read")):
        assert view._primitives_by_handle(db, []) == {}
        assert view._primitives_by_handle(db, ["", None]) == {}
        assert view._build_primitive_overlay_items(db, [], EXTENT, MATRIX) == []


@contextmanager
def _count_reads(db):
    connect = db._conn
    sql = []

    @contextmanager
    def traced():
        with connect() as conn:
            conn.set_trace_callback(sql.append)
            yield conn

    with patch.object(db, "_conn", traced):
        yield sql


def test_batched_reader_is_independent_of_sqlite_parameter_limit(db):
    with _count_reads(db) as statements:
        result = view._primitives_by_handle(db, ["missing-" + str(i) for i in range(1200)] + ["2", "2", "B"])
    assert set(result) == {"2", "B"}
    assert len(statements) == 1
    assert "cad_geometry_primitives" in statements[0]
    assert "cad_geometry_relations" not in statements[0]


def test_one_distinct_handle_uses_the_scoped_primitive_index(db):
    with _count_reads(db) as statements:
        actual = view._primitives_by_handle(db, ["2", "2", "2"])
    assert _encode(actual) == _encode(_single_reads(db, ["2"]))
    assert len(statements) == 1
    assert "json_each" not in statements[0] and "cad_geometry_relations" not in statements[0]
    db.configure_context(drawing_name="second.dwg")
    assert view._primitives_by_handle(db, ["2"]) == {}


def test_overlay_json_and_ids_match_single_reads_with_repeated_and_missing_handles(db):
    boxes = view._visible_entity_bboxes(db, EXTENT, MATRIX)[1]
    handles = ["B", "10", "2", "B", "missing"]

    def build():
        return view._overlay_items_for_granularity(db, handles, boxes, EXTENT, MATRIX, "all")

    with patch.object(view, "_primitives_by_handle", _single_reads):
        expected = build()
    with _count_reads(db) as statements:
        actual = build()
    assert _encode(actual) == _encode(expected)
    assert sum("cad_geometry_primitives" in sql for sql in statements) == 1
    ids = [item["overlay_id"] for item in actual[1]]
    assert ids[:3] == ["E001.P01", "E001.P02", "E001.P03"]
    assert ids[-3:] == ["E004.P01", "E004.P02", "E004.P03"]
    assert not any(i.startswith("E002") or i.startswith("E005") for i in ids)


def _slow_region(db, box):
    """Re-score every mark with single-handle topology reads as the reference."""
    single_candidate = view._candidate_from_overlay_item

    def fresh(*args, **kwargs):
        kwargs.pop("primitive_evidence", None)
        return single_candidate(*args, **kwargs)

    with patch.object(view, "_candidate_from_overlay_item", fresh):
        return view.ground_vlm_region("S", box, top_k=2, database=db)


@pytest.mark.parametrize("granularity", ["entity", "primitive", "both", "legacy"])
def test_region_complete_json_matches_per_mark_reads_and_preserves_ties(db, granularity):
    snapshot = _snapshot(db, granularity)
    if granularity == "legacy":
        snapshot["overlay_items"] = []
        snapshot.pop("entity_overlay_items")
    else:
        snapshot["overlay_items"] += snapshot["overlay_items"][:1]
    view._store_snapshot(db, snapshot)
    box = [30, 30, 50, 54]
    expected = _slow_region(db, box)
    with (
        _count_reads(db) as statements,
        patch.object(view, "_primitive_candidates", wraps=view._primitive_candidates) as score,
    ):
        actual = view.ground_vlm_region("S", box, top_k=2, database=db)
    assert actual["ok"] and actual["data"]["candidates"]
    assert _encode(actual) == _encode(expected)
    assert score.call_count == 3
    assert sum("cad_geometry_primitives" in sql for sql in statements) == 1
    assert not any("cad_geometry_relations" in sql for sql in statements)
    assert len(actual["handles"]) == len(set(actual["handles"]))


def test_results_not_reused_across_queries_or_topology_replacements(db):
    snapshot = _snapshot(db)
    view._store_snapshot(db, snapshot)
    box = [8, 16, 13, 25]
    other_box = [65, 50, 76, 65]
    first = view.ground_vlm_region("S", box, database=db)
    second = view.ground_vlm_region("S", other_box, database=db)
    assert first["data"]["recommended_candidate"]["handle"] == "B"
    assert second["data"]["recommended_candidate"]["handle"] == "B"
    assert (
        first["data"]["candidates"][0]["candidate_primitives"]
        != second["data"]["candidates"][0]["candidate_primitives"]
    )
    db.upsert_entity(
        "B", "Line", "AcDbLine", geometry={"start": [10, 20, 0], "end": [70, 55, 0]}, topology_detail="summary"
    )
    refreshed = view.ground_vlm_region("S", box, top_k=2, database=db)
    assert _encode(refreshed) == _encode(_slow_region(db, box))
    assert any(
        "Primitive topology is unavailable" in warning
        for item in refreshed["data"]["candidates"]
        if item["handle"] == "B"
        for warning in item["limitations"]
    )
