"""Explicit, typed geometry sources resolved in a single read-only scan."""
from contextlib import contextmanager
import json
import math
from unittest.mock import Mock

import pytest

from cad_samples import circle, line, polyline, ref, scan
from src.cad_understanding import geometry_refs as refs, view_grounding, workflow


def resolve(db, **sources):
    result = refs.resolve_geometry_refs(json.loads(json.dumps(sources)), database=db)
    assert result["ok"], result
    assert json.loads(json.dumps(result, allow_nan=False)) == result
    return result["data"]["results"]


def test_sources_and_units_share_one_sqlite_snapshot_no_native_calls(native_drawing, monkeypatch):
    db = native_drawing.db
    scan(db, [circle("c1"), line("B2"), polyline()])
    bindings = {"hole_1": "c1"}
    sources = {
        "a": ref(db, "C1"), "b": ref(db, "C1", "radius"),
        "identity": ref(db, snap="entity", feature="hole_1", bindings=bindings,
                        binding_id=workflow.feature_binding_id(db, bindings)),
        "end": ref(db, "b2", "end", "AcDbLine"),
        "edge": ref(db, "a1", "start", "AcDbPolyline", primitive_key="E2"),
        "length": ref(db, "b2", "length", "AcDbLine"),
    }
    assert refs.GeometryRef.model_validate(sources["a"]).model_dump(exclude_none=True) == sources["a"]
    connect = db._conn
    with connect() as conn:
        before = list(conn.iterdump())
    opened = []

    @contextmanager
    def counted():
        with connect() as conn:
            opened.append(conn)
            yield conn
            assert conn.total_changes == 0

    monkeypatch.setattr(db, "_conn", counted)
    live = Mock(side_effect=AssertionError("Unexpected live read"))
    monkeypatch.setattr(native_drawing.ctrl, "get_document_info", live)
    results = resolve(db, **sources)
    assert len(opened) == 1
    assert [(results[n]["value_kind"], results[n]["value"]) for n in sources] == [
        ("point", [30, 40, 0]), ("length", 5), ("handle", "C1"),
        ("point", [10, 0, 0]), ("point", [10, 10, 0]), ("length", 10)]
    assert results["edge"]["source"]["primitive_key"] == "e2"
    assert results["a"]["evidence"]["normal"] == [0, 0, 1]
    with connect() as conn:
        assert list(conn.iterdump()) == before
    live.assert_not_called()
    assert not native_drawing.doc.HandleToObject.called and not native_drawing.writes


@pytest.mark.parametrize("change", [
    {"handle": None}, {"snap": None}, {"expected_type": None}, {"kind": "geometry"},
    {"version": True}, {"version": 1.0}, {"version": "1"}, {"version": 2}, {"handle": "$future"},
    {"annotation_id": "memory"}, {"feature": "hole_1"}, {"overlay_id": "E001"},
    {"primitive_key": "e2", "handle": None}, {"axis": [1, 0]}, {"snap": "min"},
    {"snap": "max", "axis": [0, 0]}, {"snap": "min", "axis": [True, 0]},
    {"snap": "max", "axis": [math.inf, 1]}, {"label": "hole"}, {"scan_id": ""}, {"workspace_id": "x"},
])
def test_malformed_sources_are_located(cad_cache, change):
    scan(cad_cache, [circle()])
    source = {**ref(cad_cache, "C1"), **change}
    source = {k: v for k, v in source.items() if v is not None}
    result = refs.resolve_geometry_refs({"a": source}, database=cad_cache)
    assert not result["ok"] and result["data"]["errors"][0]["path"].startswith("geometry_refs.a")
    json.dumps(result, allow_nan=False)


def test_no_cross_scope_candidates_or_stale_fallback(cad_cache, tmp_path):
    db = cad_cache
    scan(db, [circle()])
    source = ref(db, "C1")
    db.upsert_spatial_annotation("mark", annotation_id="memo", entity_handle="C1")
    private = ref(db, annotation_id="memo")
    db.configure_context(thread_id="other")
    result = resolve(db, plain=source, private=private)
    assert result["plain"]["status"] == "valid"
    assert result["private"]["status"] == "missing" and result["private"]["candidates"] == []
    db.mark_scan_stale()
    assert resolve(db, a=source)["a"]["status"] == "stale"
    scan(db, [circle()], more=1)
    assert resolve(db, a=ref(db, "C1"))["a"]["status"] == "stale"
    scan(db, [circle(x=80)])
    assert resolve(db, a=source)["a"]["status"] == "stale"
    db.activate_drawing("other.dwg", str(tmp_path / "other.dwg"))
    scan(db, [circle()])
    other = resolve(db, a={**source, "scan_id": db.get_scan_state()["scan_id"]})["a"]
    assert other["status"] == "missing" and not other["candidates"] and "value" not in other


def test_type_topology_and_bindings_fail_closed(cad_cache):
    db = cad_cache
    scan(db, [circle(), polyline()], detail="summary")
    rejected = resolve(
        db, wrong=ref(db, "C1", "start", "AcDbLine"), missing=ref(db, "AB"),
        feature=ref(db, feature="hole", bindings={"hole": "C1"}, binding_id="changed"),
        edge=ref(db, "A1", "end", "AcDbPolyline", primitive_key="e2"),
        invalid=ref(db, "A1", "radius", "AcDbPolyline"),
    )
    assert rejected["missing"]["status"] == "missing"
    assert all("value" not in item for item in rejected.values())
    assert "full" in rejected["edge"]["reason"].lower()
    scan(db, [circle("C1"), circle("c1")])
    assert resolve(db, a=ref(db, "C1"))["a"]["status"] == "ambiguous"


@pytest.mark.parametrize("unit", ["degree", "radian"])
def test_curve_extrema_use_sweep_units_and_xy_normal(cad_cache, unit):
    db = cad_cache
    arc = {**circle(), "type": "AcDbArc"}
    start, end = (270, 90) if unit == "degree" else (1.5*math.pi, math.pi/2)
    arc["geometry"].update(start_angle=start, end_angle=end, angle_unit=unit)
    scan(db, [arc])
    pick = ref(db, "C1", "max", "AcDbArc", axis=[2, 0])
    result = resolve(db, hi=pick, lo={**pick, "snap": "min"}, radius=ref(db, "C1", "radius", "AcDbArc"))
    assert result["hi"]["value"] == [35, 40, 0] and result["radius"]["value"] == 5
    assert result["lo"]["status"] == "stale" and "sweep" in result["lo"]["reason"]
    for key, value in [("normal", [0, 0, -1]), ("normal", [0, 1, 0]), ("normal", None), ("angle_unit", None)]:
        changed = {**arc, "geometry": {**arc["geometry"], key: value}}
        pick["scan_id"] = scan(db, [changed])
        assert "value" not in resolve(db, a=pick)["a"]


@pytest.mark.parametrize(("a", "b", "c", "d", "point", "reason"), [
    ([0, 0], [10, 0], [4, -1], [4, 1], [4, 0, 0], ""),
    ([0, 0], [10, 0], [10, 0], [10, 1], [10, 0, 0], ""),
    ([0, 0], [10, 0], [12, 0], [10, 0], [10, 0, 0], ""),
    ([0, 0], [10, 0], [11, -1], [11, 1], None, "outside"),
    ([0, 0], [10, 0], [0, 1], [10, 1], None, "parallel"),
    ([0, 0], [10, 0], [9, 0], [15, 0], None, "overlap"),
    ([0, 0], [0, 0], [1, 0], [2, 0], None, "zero"),
    ([0, 0, 1], [2, 0, 1], [1, -1], [1, 1], None, "XY"),
    ([0, 0], [1e19, 0], [1, -1], [1, 1], None, "range"),
    ([0, 0], [math.inf, 0], [1, -1], [1, 1], None, "finite"),
])
def test_unique_finite_segment_intersection(cad_cache, a, b, c, d, point, reason):
    db = cad_cache
    scan(db, [line("A", a, b), line("B", c, d)], detail="none")
    result = resolve(db, cross=ref(db, snap="intersection", kind=None, intersection=["left", "right"]),
                     left=ref(db, "A", "entity", "AcDbLine"), right=ref(db, "B", "entity", "AcDbLine"))
    cross = result["cross"]
    if point:
        assert cross["status"] == "valid" and cross["value"] == point
    else:
        assert "value" not in cross and reason.lower() in cross["reason"].lower()


def test_snapshot_needs_unique_live_overlay_and_current_scan(synthetic_view, cad_cache, tmp_path):
    db = cad_cache
    scan(db, [circle()])
    snapshot = view_grounding.export_view_image_with_mapping(str(tmp_path / "fresh.png"), database=db)["data"]["snapshot"]
    pick = ref(db, snapshot_id=snapshot["snapshot_id"], overlay_id="e001")
    assert resolve(db, a=pick)["a"]["value"] == [30, 40, 0]
    assert resolve(db, a={**pick, "overlay_id": "E099"})["a"]["status"] == "missing"
    pick["scan_id"] = scan(db, [circle()])
    assert "value" not in resolve(db, a=pick)["a"]
    snapshot["overlay_items"] *= 2
    view_grounding._store_snapshot(db, snapshot)
    assert "value" not in resolve(db, a=pick)["a"]


def test_scan_replaced_between_coverage_and_entity_reads_is_never_mixed(cad_cache, monkeypatch):
    db = cad_cache
    scan(db, [circle(), circle("C2", x=50)])
    old = {"a": ref(db, "C1"), "b": ref(db, "C2")}
    read = db._read_scan_state

    def publish_after_read(conn):
        state = read(conn)
        monkeypatch.setattr(db, "_read_scan_state", read)
        scan(db, [circle(x=10), circle("C2", x=20)])
        return state

    monkeypatch.setattr(db, "_read_scan_state", publish_after_read)
    snapshot = resolve(db, **old)
    assert [snapshot[n]["value"][0] for n in old] == [30, 50]
    assert all(item["status"] == "stale" for item in resolve(db, **old).values())


def test_native_primitive_keys_and_current_overlay_uniqueness(synthetic_view, cad_cache, tmp_path):
    from src.cad_understanding import image_evidence
    from src.cad_understanding.common import current_scope

    db = cad_cache
    scan_id = scan(db, [circle(), line("A")])
    picked = resolve(db, a=ref(db, "A", "end", "AcDbLine", primitive_key="e0"),
                     c=ref(db, "C1", "radius", primitive_key="c0"))
    assert picked["a"]["value"] == [10, 0, 0] and picked["c"]["value"] == 5
    snapshot = view_grounding.export_view_image_with_mapping(str(tmp_path / "duplicate.png"), database=db)["data"]["snapshot"]
    pick = ref(db, snapshot_id=snapshot["snapshot_id"], overlay_id="E001")
    scope = current_scope(db)
    key = image_evidence.snapshot_key(snapshot)
    files = image_evidence.lookup(scope, "snapshot", key)
    for items in ([snapshot["overlay_items"][0]]*2, [{**snapshot["overlay_items"][0], "handles": ["C1", "A"]}]):
        snapshot["overlay_items"] = items
        view_grounding._store_snapshot(db, snapshot)
        image_evidence.register(scope, "snapshot", key, files,
                                overlay_stamp=image_evidence.overlay_stamp(snapshot, scan_id))
        item = resolve(db, a=pick)["a"]
        assert item["status"] == "ambiguous" and "value" not in item


def test_reject_nonsegment_intersection_and_unsupported_targets(cad_cache):
    db = cad_cache
    scan(db, [circle(), line(), {**circle("C3"), "type": "AcDbSpline"}])
    result = resolve(db, a=ref(db, "A1", "entity", "AcDbLine"), b=ref(db, "C1", "radius"),
                     c=ref(db, snap="intersection", kind=None, intersection=["a", "b"]),
                     d=ref(db, "C3", "entity", "AcDbSpline"))
    assert all(result[name]["status"] == "stale" for name in ("c", "d"))
    assert not refs.resolve_geometry_refs({"p": ref(db, snap="intersection", kind=None, intersection=["p", "p"])}, db)["ok"]
