"""Recheck feature spans on a new scan without carrying over the source workspace."""

import asyncio
import json

import pytest

from src.cad_database import CADDatabase
from src.cad_understanding.constraints import (
    check_constraint_satisfaction,
    extract_drawing_constraints,
    get_constraints,
)
from src.cad_understanding.dimension_binding import bind_all_dimensions
from src.scan_state import ScanPage


PICKS = {
    "D1": [{"handle": "A", "snap": "start"}, {"handle": "B", "snap": "end"}],
    "D2": [{"handle": "A", "snap": "start"}, {"handle": "C", "snap": "max"}],
}


def drawing(original=False):
    rows = [
        {"handle": "A", "type": "AcDbLine", "geometry": {"start": [0, 3], "end": [2, 3]}},
        {"handle": "B", "type": "AcDbLine", "geometry": {"start": [8, 3], "end": [10, 3]}},
        {"handle": "C", "type": "AcDbArc", "geometry": {
            "center": [18, 4], "radius": 2, "normal": [0, 0, 1],
            "start_angle": 270, "end_angle": 90, "angle_unit": "degree",
        }},
    ]
    for handle, span, factor in (("D1", 10, 1), ("D2", 20, 0.5)):
        geometry = {
            "extension_line_1_point": [0, 0], "extension_line_2_point": [span, 0],
            "measurement": 10, "linear_scale_factor": factor,
        }
        if original:
            geometry.update(feature_refs=PICKS[handle], planned_dimension_line_point=[5, -5])
        rows.append({"handle": handle, "type": "AcDbAlignedDimension", "geometry": geometry})
    if not original:
        rows.append({"handle": "F", "type": "AcDbText", "geometry": {"text": "Title"}})
    return rows


def scan(tmp_path, name, rows):
    db = CADDatabase(str(tmp_path / f"{name}.db"))
    db.configure_context(workspace_id=name, drawing_name=f"{name}.dwg")
    count = len(rows)
    db.upsert_entities_batch(rows, scan=ScanPage(count, 0, count, count, {}, "replace"))
    return db


@pytest.fixture
def snapshot(tmp_path):
    original = scan(tmp_path, "original", drawing(original=True))
    result = bind_all_dimensions(original)
    assert result["data"]["status_counts"] == {"bound": 2}
    snapshot = json.loads(json.dumps(result["data"]["reference_snapshot"]))
    assert snapshot["feature_refs_by_handle"] == PICKS
    return snapshot


def test_feature_snapshot_round_trip_through_constraints(tmp_path, snapshot):
    db = scan(tmp_path, "copy", drawing())
    before = bind_all_dimensions(db)
    assert before["data"]["status_counts"].get("bound", 0) == 0
    assert "reference_snapshot" not in before["data"]
    result = bind_all_dimensions(db, reference_snapshot=snapshot)
    assert result["data"]["reference_snapshot"] == snapshot
    assert result["data"]["status_counts"] == {"bound": 2}
    first, second = [row["best_target"] for row in result["data"]["bindings"]]
    assert first["drawing_actual"] == first["actual"] == second["actual"] == 10
    assert second["drawing_actual"] == 20 and second["linear_scale_factor"] == 0.5
    assert extract_drawing_constraints(db, detail="summary", reference_snapshot=snapshot)["ok"]
    checked = check_constraint_satisfaction(database=db)
    dims = [item for item in checked["data"]["constraints"] if item["source"].startswith("dimension:")]
    assert len(dims) == 2 and all(item["status"] == "satisfied" for item in dims)
    assert bind_all_dimensions(db) == before


def test_mcp_round_trips_a_reference_table_and_rejects_a_changed_snapshot(tmp_path, monkeypatch):
    from mcp import Client

    from src import server
    from src.cad_understanding import common

    db = scan(tmp_path, "mcp", drawing())
    monkeypatch.setattr(common, "get_database", lambda: db)

    async def run():
        async with Client(server.mcp, mode="2026-07-28", raise_exceptions=True) as client:
            bound = await client.call_tool("bind_all_dimensions", {"feature_refs_by_handle": PICKS})
            assert not bound.is_error
            snapshot = bound.structured_content["result"]["data"]["reference_snapshot"]
            extracted = await client.call_tool(
                "extract_drawing_constraints", {"detail": "summary", "reference_snapshot": snapshot},
            )
            assert not extracted.is_error
            assert set(extracted.structured_content["result"]["data"]["status_counts"]) == {"satisfied"}
            snapshot["fingerprint"] = "changed"
            rejected = await client.call_tool("bind_all_dimensions", {"reference_snapshot": snapshot})
            assert rejected.is_error
            assert rejected.structured_content["result"]["data"]["error_code"] == "invalid_dimension_references"

    asyncio.run(run())


def test_direct_picks_validate_every_pair_and_do_not_fall_back(tmp_path, snapshot):
    db = scan(tmp_path, "copy", drawing())
    supplied = {k.lower(): v for k, v in PICKS.items()}
    assert bind_all_dimensions(db, feature_refs_by_handle=supplied)["data"]["reference_snapshot"] == snapshot
    supplied["d2"] = [PICKS["D2"][0], {"handle": "C", "snap": "min"}]
    data = bind_all_dimensions(db, feature_refs_by_handle=supplied)["data"]
    assert data["status_counts"] == {"bound": 1, "unbound": 1}
    assert "outside the arc sweep" in data["bindings"][1]["warnings"][0]
    assert data["reference_snapshot"]["feature_refs_by_handle"] == {"D1": PICKS["D1"]}
    assert extract_drawing_constraints(db, feature_refs_by_handle=supplied)["data"]["status_counts"]["unknown"] == 1


@pytest.mark.parametrize("change", ["type", "endpoint", "moved", "scale", "measurement", "origin", "other", "map"])
def test_stale_snapshot_fails_before_replacing_constraint_evidence(tmp_path, snapshot, change):
    rows = drawing()
    a, b, c, d1, d2, _ = rows
    if change == "type":
        c["type"] = "AcDbCircle"  # The same extremum would still match.
    elif change == "endpoint":
        b["geometry"]["start"] = [7, 3]
    elif change == "moved":
        a["geometry"].update(start=[0, 5], end=[2, 5])  # Still meets the extension line.
    elif change == "scale":
        d2["geometry"].update(linear_scale_factor=1, measurement=20)
    elif change == "measurement":
        d2["geometry"]["measurement"] = 9
    elif change == "origin":
        d1["geometry"].update(extension_line_1_point=[0, 1], extension_line_2_point=[10, 1])
    elif change == "other":
        rows.append({"type": "AcDbLine", "handle": "E", "geometry": {"start": [0, 0], "end": [10, 0]}})
    else:
        snapshot["feature_refs_by_handle"]["D1"][0]["snap"] = "end"
    db = scan(tmp_path, "changed", rows)
    assert extract_drawing_constraints(db)["ok"]
    before = get_constraints(database=db)
    for operation in (bind_all_dimensions, extract_drawing_constraints):
        result = operation(db, reference_snapshot=snapshot)
        assert not result["ok"] and "fingerprint" in result["message"]
        assert result["data"]["error_code"] == "invalid_dimension_references"
    assert get_constraints(database=db) == before


@pytest.mark.parametrize("refs", [
    {}, {"D1": []}, {"D1": PICKS["D1"], "d1": PICKS["D1"]}, {"A": PICKS["D1"]},
    {"D3": PICKS["D1"]}, {"D1": [None, None]},
])
def test_bad_input_is_never_ignored(tmp_path, refs):
    db = scan(tmp_path, "bad", drawing())
    assert not bind_all_dimensions(db, feature_refs_by_handle=refs)["ok"]


def test_reject_mixed_or_incomplete_reference_checks(tmp_path, snapshot):
    db = scan(tmp_path, "incomplete", drawing())
    assert not bind_all_dimensions(db, feature_refs_by_handle=PICKS, reference_snapshot=snapshot)["ok"]
    assert not bind_all_dimensions(db, reference_snapshot={})["ok"]
    db.mark_scan_stale()
    assert not bind_all_dimensions(db, reference_snapshot=snapshot)["ok"]
    assert not bind_all_dimensions(db, feature_refs_by_handle=PICKS)["ok"]


def test_no_portable_reference_without_a_complete_scan_receipt(tmp_path, snapshot):
    db = CADDatabase(str(tmp_path / "legacy.db"))
    db.upsert_entities_batch(drawing(original=True))
    result = bind_all_dimensions(db)
    assert result["data"]["status_counts"] == {"bound": 2}
    assert "reference_snapshot" not in result["data"]
    assert bind_all_dimensions(db, feature_refs_by_handle=PICKS)["ok"]
    assert not bind_all_dimensions(db, reference_snapshot=snapshot)["ok"]


def test_loose_tolerance_does_not_export_an_unusable_snapshot(tmp_path):
    rows = drawing()
    rows[3]["geometry"]["measurement"] = 10.01
    db = scan(tmp_path, "loose", rows)
    result = bind_all_dimensions(db, tolerance=0.1, feature_refs_by_handle=PICKS)
    assert result["data"]["status_counts"] == {"bound": 2}
    assert any("omitted 1" in warning for warning in result["warnings"])
    snapshot = result["data"]["reference_snapshot"]
    assert snapshot["feature_refs_by_handle"] == {"D2": PICKS["D2"]}
    assert extract_drawing_constraints(db, reference_snapshot=snapshot)["ok"]
