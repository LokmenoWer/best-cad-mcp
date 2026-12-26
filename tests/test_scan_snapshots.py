"""Invariant tests for replacing, continuing and refreshing drawing scans."""

from unittest.mock import Mock

import pytest

from src.cad_database import CADDatabase
from src.cad_tools import query_tools
from src.cad_understanding import ir_builder, validators
from src.operation_result import failure_message


@pytest.fixture
def scan(tmp_path, monkeypatch):
    db = CADDatabase(str(tmp_path / "test.db"))
    ctrl = Mock()
    ctrl.get_document_info.return_value = {"name": "test.dwg", "full_name": str(tmp_path / "test.dwg")}
    db.activate_drawing("test.dwg", str(tmp_path / "test.dwg"))
    monkeypatch.setattr(query_tools, "db", db)
    monkeypatch.setattr(query_tools, "ctrl", ctrl)
    return db, ctrl


def page(*handles, total=None, offset=0):
    total = len(handles) if total is None else total
    return {
        "success": True,
        "scanned": len(handles),
        "total_available": total,
        "truncated": offset + len(handles) < total,
        "offset": offset,
        "entities": [
            {"handle": h, "type": "AcDbLine", "bbox": [0, 0, 1, 1], "start": [0, 0, 0], "end": [1, 1, 0]}
            for h in handles
        ],
    }


@pytest.mark.parametrize("stale_a", [True, False])
def test_plan_preview_checks_the_live_drawing_scan_after_a_cache_switch(scan, tmp_path, stale_a):
    from src import server

    db, ctrl = scan
    ctrl.scan_model_space.return_value = page("A1")
    ctrl.preview_targets.return_value = ["A1"]
    for name, stale in (("B.dwg", not stale_a), ("A.dwg", stale_a)):
        ctrl.get_document_info.return_value = {"name": name, "full_name": str(tmp_path / name)}
        assert not failure_message(query_tools.scan_all_entities())
        if stale:
            db.mark_scan_stale()
    a_id = db.get_scan_drawing_id()
    assert a_id == db.get_context().drawing_id
    # get_document_info observes B without adopting B's handles for this thread.
    # The user then switches back to A in AutoCAD before requesting a display.
    db.configure_context(drawing_name="B.dwg", drawing_path=str(tmp_path / "B.dwg"))
    assert db.get_scan_drawing_id() == a_id
    assert db.get_context().drawing_id != a_id
    assert bool(db.get_scan_state().get("stale")) != stale_a
    plan = {"steps": [{"op": "delete_entity", "args": {"handle": "A1"}}]}
    result = server.dry_run_cad_plan(None, plan, target_display="show")
    assert result["ok"] is not stale_a, result
    assert db.get_context().drawing_id == a_id
    assert ctrl.preview_targets.call_count == int(not stale_a)


@pytest.mark.parametrize(
    "failure",
    [
        {"success": False, "message": "no drawing"},
        {"error": "busy"},
        {},
        {"entities": [{"error": "failed"}]},
        {"entities": [{"handle": ""}]},
        {"entities": [{"handle": "AC"}]},
        {**page("A"), "truncated": True},
        {**page("A"), "total_available": 1.5},
        {**page("A"), "total_available": True},
        page("A", " a "),
        page(None),
        page(24),
        page("A", "A"),
        {"entities": [], "total_available": 2, "scanned": 0},
    ],
)
def test_unsuccessful_scan_preserves_previous_snapshot(scan, failure):
    db, ctrl = scan
    ctrl.scan_model_space.return_value = page("FF")
    assert not failure_message(query_tools.scan_all_entities())
    before = db.get_scan_state()
    ctrl.scan_model_space.return_value = failure
    assert failure_message(query_tools.scan_all_entities())
    assert db.get_entity("FF")
    assert db.get_scan_state() == before


def test_topology_failure_rolls_back_replace_and_clear(scan, monkeypatch):
    db, ctrl = scan
    ctrl.scan_model_space.return_value = page("FF")
    query_tools.scan_all_entities()
    previous = db.get_scan_state()
    validators.validate_geometry(database=db)
    ctrl.scan_model_space.return_value = page("A")
    monkeypatch.setattr(db, "_replace_entity_topology_summary", Mock(side_effect=RuntimeError("failed")))
    assert failure_message(query_tools.scan_all_entities())
    assert db.get_entity("FF") and not db.get_entity("A")
    assert db.get_scan_state() == previous
    assert validators.get_validation_report(database=db)["data"]["validation_report"]["generated_at"]


def test_valid_empty_scan_is_distinct_from_failure(scan):
    db, ctrl = scan
    db.upsert_entity("FF", "Line", "AcDbLine")
    ctrl.scan_model_space.return_value = page()
    assert not failure_message(query_tools.scan_all_entities())
    assert not db.get_entity("FF")
    assert db.get_scan_state()["complete"]


def test_ir_reports_reuse_without_changing_the_published_scan(scan):
    db, ctrl = scan
    ctrl.scan_model_space.return_value = page("A")
    fresh = ir_builder.build_drawing_ir(rescan=True, database=db)["quality"]["coverage"]["scan"]
    cached = ir_builder.build_drawing_ir(database=db)["quality"]["coverage"]["scan"]
    assert fresh["cache_hit"] is False and cached["cache_hit"] is True
    assert fresh["scan_id"] == cached["scan_id"]
    assert db.get_scan_state() == fresh
    db.mark_scan_stale()
    assert ir_builder.build_drawing_ir(database=db)["quality"]["coverage"]["scan"]["cache_hit"] is False
    ctrl.scan_model_space.assert_called_once()


def test_continuation_checks_identity_options_and_counts(scan):
    db, ctrl = scan
    ctrl.scan_model_space.return_value = page("A", total=2)
    result = query_tools.scan_all_entities(max_entities=1)
    state = db.get_scan_state()
    assert state["next_offset"] == 1
    assert not state["complete"] and state["scan_id"] in result
    assert not validators.validate_geometry(database=db)["ok"]
    ir = ir_builder.build_drawing_ir(database=db)
    assert ir["quality"]["scan_state"] == "scanned_with_gaps"
    assert ir["quality"]["coverage"]["scan"]["total_available"] == 2
    assert ir["manifest"]["warnings"]
    ctrl.scan_model_space.return_value = page("B", total=2, offset=1)
    resume = {"offset": 1, "scan_id": state["scan_id"]}
    assert failure_message(query_tools.scan_all_entities(offset=1, scan_id="old"))
    assert failure_message(query_tools.scan_all_entities(**resume, topology_detail="full"))
    ctrl.scan_model_space.return_value = page("B", total=3, offset=1)
    assert failure_message(query_tools.scan_all_entities(**resume))
    ctrl.scan_model_space.return_value = page("A", total=2, offset=1)
    assert failure_message(query_tools.scan_all_entities(**resume))
    assert db.get_scan_state() == state
    ctrl.scan_model_space.return_value = page("B", total=2, offset=1)
    assert not failure_message(query_tools.scan_all_entities(**resume))
    assert db.get_scan_state()["complete"]
    assert db.get_scan_state()["saved"] == 2
    assert db.get_entity("A") and db.get_entity("B")
    assert validators.validate_geometry(database=db)["ok"]
    assert failure_message(query_tools.scan_all_entities(**resume))
    db.activate_drawing("other")
    assert not db.get_scan_state()


def test_partial_handle_refresh_never_implies_full_coverage(scan):
    db, ctrl = scan
    ctrl.scan_model_space.return_value = page("A", "B")
    query_tools.scan_all_entities()
    ctrl.scan_model_space.return_value = page("B", total=2)
    ctrl.scan_model_space.return_value["entities"][0]["layer"] = "edited"
    result = query_tools.scan_all_entities(handles=["B"])
    assert not failure_message(result)
    assert ctrl.scan_model_space.call_args.kwargs["handles"] == ["B"]
    assert db.get_entity("B")["layer"] == "edited"
    assert db.get_entity("A")
    assert not db.get_scan_state()["complete"]
    assert not validators.validate_geometry(database=db)["ok"]


def test_local_geometry_edits_invalidate_scan_evidence(scan):
    db, ctrl = scan
    ctrl.scan_model_space.return_value = page("A")
    query_tools.scan_all_entities()
    assert db.get_scan_state()["complete"]
    db.invalidate_entity_geometry("A")
    assert db.get_scan_state()["stale"]
    assert not validators.validate_geometry(database=db)["ok"]


def test_scan_returns_the_committed_receipt_without_reading_another_snapshot(scan, monkeypatch):
    db, ctrl = scan
    ctrl.scan_model_space.return_value = page(" aa ", total=2)
    read_state = db.get_scan_state
    monkeypatch.setattr(db, "get_scan_state", Mock(side_effect=AssertionError("second read")))
    response = query_tools.scan_all_entities()
    assert not failure_message(response)
    assert response.fields["scan"] == read_state()
    assert response.fields["scan"]["next_offset"] == 1
    assert db.get_entity("AA")["handle"] == "AA"


def test_scan_count_delta_uses_complete_historical_counts_even_after_edits(scan):
    db, ctrl = scan
    ctrl.scan_model_space.return_value = page()
    initial = query_tools.scan_all_entities().fields["scan"]
    assert initial["drawing_id"] == db.get_context().drawing_id
    assert initial["cache_hit"] is False
    assert initial["previous_scan_id"] is initial["previous_entity_count"] is initial["entity_count_delta"] is None
    db.upsert_entity("A", "Line", "AcDbLine")
    assert db.get_scan_state()["stale"]
    ctrl.scan_model_space.return_value = page("A", "B")
    response = query_tools.scan_all_entities()
    added = response.fields["scan"]
    assert added["previous_scan_id"] == initial["scan_id"]
    assert added["previous_entity_count"] == 0
    assert added["entity_count_delta"] == 2
    assert "cache_hit=False" in response and "entity_count_delta=2" in response
    same = query_tools.scan_all_entities().fields["scan"]
    assert same["scan_id"] != added["scan_id"] and same["cache_hit"] is False
    assert same["entity_count_delta"] == 0
    ctrl.scan_model_space.return_value = page("A")
    assert query_tools.scan_all_entities().fields["scan"]["entity_count_delta"] == -1


def test_scan_pages_keep_previous_revision_until_publication(scan):
    db, ctrl = scan
    ctrl.scan_model_space.return_value = page("A")
    initial = query_tools.scan_all_entities().fields["scan"]
    resume = {}
    for offset, handle in enumerate("ABC"):
        ctrl.scan_model_space.return_value = page(handle, total=3, offset=offset)
        result = query_tools.scan_all_entities(max_entities=1, **resume).fields["scan"]
        assert result["previous_scan_id"] == initial["scan_id"]
        assert result["previous_entity_count"] == 1
        assert result["entity_count_delta"] == (2 if offset == 2 else None)
        resume = {"scan_id": result["scan_id"], "offset": result["next_offset"]}
    assert result == db.get_scan_state()


@pytest.mark.parametrize("options, partial_page", [
    ({"clear_db": False}, page("B")),
    ({"handles": ["B"]}, page("B")),
    ({}, page("B", total=2)),
    ({}, page("B", None)),
])
def test_partial_scans_never_supply_or_claim_count_deltas(scan, options, partial_page):
    db, ctrl = scan
    ctrl.scan_model_space.return_value = page("A", "B")
    query_tools.scan_all_entities()
    ctrl.scan_model_space.return_value = partial_page
    partial = query_tools.scan_all_entities(**options).fields["scan"]
    assert not partial["complete"] and partial["entity_count_delta"] is None
    db.mark_scan_stale()
    ctrl.scan_model_space.return_value = page("A")
    current = query_tools.scan_all_entities().fields["scan"]
    assert current["previous_scan_id"] == partial["scan_id"]
    assert current["previous_entity_count"] is current["entity_count_delta"] is None


def test_scan_history_is_scoped_to_workspace_and_drawing(scan, tmp_path):
    db, ctrl = scan
    ctrl.scan_model_space.return_value = page("A", "B")
    first = query_tools.scan_all_entities().fields["scan"]
    original = ctrl.get_document_info.return_value
    ctrl.get_document_info.return_value = {"name": "other.dwg", "full_name": str(tmp_path / "other.dwg")}
    second = query_tools.scan_all_entities().fields["scan"]
    assert second["drawing_id"] != first["drawing_id"]
    assert second["previous_scan_id"] is second["entity_count_delta"] is None
    ctrl.get_document_info.return_value = original
    db.configure_context(workspace_id="different")
    third = query_tools.scan_all_entities().fields["scan"]
    assert third["drawing_id"] == first["drawing_id"]
    assert third["previous_scan_id"] is third["entity_count_delta"] is None


def test_missing_validation_report_never_claims_a_passing_score(scan):
    db, ctrl = scan
    ctrl.scan_model_space.return_value = page("BA")
    query_tools.scan_all_entities()
    ir = ir_builder.build_drawing_ir(database=db)
    validation = ir["quality"]["coverage"]["validation"]
    assert not validation["has_report"]
    assert validation["passed"] is None and validation["score"] is None
    assert ir["sections"]["validation"]["passed"] is None
