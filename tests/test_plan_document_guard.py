"""Exercise the public CADPlan routes with two simulated drawings sharing a handle."""

import asyncio
from types import SimpleNamespace

import pytest
from mcp import Client

from src import server
from src.cad_database import CADDatabase
from src.cad_tools import drawing_tools, edit_tools, file_tools, query_tools, text_tools
from src.cad_understanding import common, plan
from src.document_scope import check_document


def move(handle="A1"):
    return {"op": "move_entity", "args": {"handle": handle, "from_point": [0, 0], "to_point": [1, 0]}}


CREATE = {"op": "draw_circle", "save_as": "$new", "args": {"center_x": 0, "center_y": 0, "radius": 2}}
EXISTS = {"type": "exists", "target": "A1"}


class Drawings:
    def __init__(self, tmp_path):
        self.root = tmp_path
        self.documents = {"A.dwg": object(), "B.dwg": object()}
        self.active = "A.dwg"
        self.events = []
        self.fail_after_write = False

    def get_document_info(self):
        check_document(self.documents[self.active])
        return {"name": self.active, "full_name": str(self.root / self.active)}

    def scan_model_space(self, *args, **kwargs):
        self.events.append(("scan", self.active))
        entity = {"handle": "A1", "type": "AcDbCircle", "layer": "0", "center": [0, 0, 0], "radius": 5}
        return {"entities": [entity], "total_available": 1}

    def begin_undo_group(self, name):
        self.events.append(("begin", self.active))
        return {"success": True}

    def end_undo_group(self, name):
        self.events.append(("end", self.active))
        return {"success": True}

    def rollback_undo_group(self, name):
        self.events.append(("undo", self.active))
        return {"success": True, "undo": {"success": True}}

    def add_circle(self, *args):
        self.events.append(("create", self.active))
        return SimpleNamespace(Handle="F1", Layer="0")

    def move_entity(self, handle, start, end):
        check_document(self.documents[self.active])
        self.events.append(("move", self.active, handle))
        if self.fail_after_write:
            raise RuntimeError("Readback failed after native write")
        return {"success": True}

    def read_condition_value(self, handle, kind):
        assert kind == "exists"
        return handle in {"F1", "A1"}


@pytest.fixture
def drawings(tmp_path, monkeypatch):
    ctrl = Drawings(tmp_path)
    db = CADDatabase(str(tmp_path / "guard.sqlite"))
    for module in (query_tools, file_tools, drawing_tools, edit_tools, text_tools):
        monkeypatch.setattr(module, "ctrl", ctrl)
        monkeypatch.setattr(module, "db", db)
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(common, "get_database", lambda: db)
    return ctrl, db


def test_mcp_switch_blocks_first_dispatch_and_retry_until_rescan(drawings):
    ctrl, db = drawings

    async def exercise():
        async with Client(server.mcp, raise_exceptions=False, mode="2026-07-28") as client:
            request = {"plan": {"steps": [move()]}, "allow_modify": True, "request_id": "original"}
            assert not (await client.call_tool("scan_all_entities", {})).is_error
            assert not (await client.call_tool("dry_run_cad_plan", {"plan": request["plan"]})).is_error
            ctrl.active = "B.dwg"
            for _ in range(2):
                rejected = await client.call_tool("execute_cad_plan", request)
                assert rejected.is_error
                data = rejected.structured_content["result"]["data"]
                assert data["error_code"] == "drawing_changed" and not data["replay_allowed"]
                assert db.get_context().drawing_name == "A.dwg"
                assert ctrl.events == [("scan", "A.dwg")]
            assert not (await client.call_tool("scan_all_entities", {})).is_error
            reviewed = {**request, "request_id": "reviewed", "validate_after_plan": False}
            result = await client.call_tool("execute_cad_plan", reviewed)
            assert not result.is_error, result
            duplicate = await client.call_tool("execute_cad_plan", reviewed)
            assert duplicate.is_error
            assert duplicate.structured_content["result"]["data"]["error_code"] == "duplicate_request"
            receipt = await client.call_tool("get_cad_plan_run", {"request_id": "reviewed"})
            assert receipt.structured_content["result"]["data"]["run"]["status"] == "completed"

    asyncio.run(exercise())
    assert ctrl.events == [
        ("scan", "A.dwg"),
        ("scan", "B.dwg"),
        ("begin", "B.dwg"),
        ("move", "B.dwg", "A1"),
        ("end", "B.dwg"),
    ]


@pytest.mark.parametrize(
    "batch",
    [
        {"steps": [move("$existing")], "variables": {"existing": "A1"}},
        {"steps": [{"op": "delete_entities", "args": {"handles": "$source"}}], "variables": {"source": ["A1"]}},
        {"steps": [CREATE, {"op": "delete_entities", "args": {"handles": ["$new", "A1"]}}]},
        {"steps": [{"op": "edit_table_cell", "args": {"table_handle": "A1", "row": 0, "col": 0, "text": "x"}}]},
        {"steps": [CREATE], "preconditions": [EXISTS]},
        {"steps": [CREATE], "preserve": [{"target": "A1", "properties": ["radius"]}]},
        {"steps": [CREATE], "bindings": {"reference": "A1"}},
        {"steps": [CREATE], "postconditions": [EXISTS]},
        {"steps": [{**CREATE, "postconditions": [EXISTS]}]},
    ],
)
def test_stale_scan_still_guards_existing_references(drawings, batch):
    ctrl, db = drawings
    assert query_tools.scan_all_entities().ok
    db.mark_scan_stale()
    ctrl.active = "B.dwg"
    result = server.execute_cad_plan(None, batch, allow_modify=True, validate_after_plan=False)
    assert not result["ok"] and result["data"]["error_code"] == "drawing_changed"
    assert ctrl.events == [("scan", "A.dwg")]


def test_replaced_file_in_the_same_location_requires_a_new_scan(drawings):
    ctrl, db = drawings
    path = ctrl.root / ctrl.active
    path.write_bytes(b"before")
    assert query_tools.scan_all_entities().ok
    previous = db.get_context()
    path.write_bytes(b"replacement with new handles")
    result = server.execute_cad_plan(None, {"steps": [move()]}, allow_modify=True)
    assert result["data"]["error_code"] == "drawing_changed" and db.get_context() == previous
    assert ctrl.events == [("scan", "A.dwg")]


def test_native_handle_without_a_scan_remains_usable(drawings):
    ctrl, db = drawings
    db.activate_drawing(ctrl.active)
    ctrl.active = "B.dwg"
    result = server.execute_cad_plan(None, {"steps": [move()]}, allow_modify=True, validate_after_plan=False)
    assert result["ok"] and ("move", "B.dwg", "A1") in ctrl.events


def test_plan_local_outputs_can_be_used_after_switch(drawings):
    ctrl, _ = drawings
    assert query_tools.scan_all_entities().ok
    ctrl.active = "B.dwg"
    batch = {
        "steps": [CREATE, move("$new")],
        "bindings": {"new": "$new"},
        "postconditions": [{"type": "exists", "target": ["$new"]}],
    }
    result = server.execute_cad_plan(None, batch, allow_modify=True, validate_after_plan=False)
    assert result["ok"] and result["data"]["bindings"] == {"new": "F1"}
    assert ("move", "B.dwg", "F1") in ctrl.events


def test_native_failure_on_same_drawing_is_never_replayed(drawings):
    ctrl, _ = drawings
    assert query_tools.scan_all_entities().ok
    ctrl.fail_after_write = True
    options = {"allow_modify": True, "validate_after_plan": False, "request_id": "once"}
    result = server.execute_cad_plan(None, {"steps": [move()]}, **options)
    assert not result["ok"] and not result["data"]["replay_allowed"]
    retry = server.execute_cad_plan(None, {"steps": [move()]}, **options)
    assert retry["data"]["error_code"] == "duplicate_request"
    assert ctrl.events.count(("move", "A.dwg", "A1")) == 1
    assert ctrl.events.count(("undo", "A.dwg")) == 1


def test_static_preview_and_unrecorded_python_calls_never_probe_com(drawings, monkeypatch):
    ctrl, _ = drawings
    assert query_tools.scan_all_entities().ok
    monkeypatch.setattr(ctrl, "get_document_info", lambda: pytest.fail("unexpected active document probe"))
    batch = {"steps": [move()]}
    assert plan.dry_run_cad_plan(batch)["ok"]
    assert plan.execute_cad_plan(batch, allow_modify=True, transactional=False, validate_after_plan=False)["ok"]
