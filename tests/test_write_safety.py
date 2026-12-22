"""Regression cases for document ownership, write receipts and MCP failures."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from mcp import Client

from src import server
from src.cad_controller import CADController
from src.cad_tools import drawing_tools, edit_tools, file_tools, hatch_tools, query_tools
from src.cad_understanding import plan
from src.cad_utils import format_success
from src.document_scope import DocumentChangedError, UndoGroup, UnsavedDrawings, document_scope, same_document
from src.operation_result import failure_message


@pytest.fixture
def cad(monkeypatch):
    # Keep all controller state local even when test_all_interfaces has patched the singleton.
    ctrl = object.__new__(CADController)
    ctrl._initialized = False
    ctrl.__init__()
    ctrl.doc = MagicMock(Name="A.dwg", FullName="A.dwg")
    ctrl.acad = SimpleNamespace(Documents=SimpleNamespace(Count=1), ActiveDocument=ctrl.doc)
    monkeypatch.setattr(ctrl, "_get_active_autocad", lambda: ctrl.acad)
    monkeypatch.setattr(ctrl, "_wait_quiescent", lambda **kwargs: True)
    monkeypatch.setattr("time.sleep", lambda _: None)
    for module in (drawing_tools, edit_tools, file_tools, hatch_tools, query_tools):
        monkeypatch.setattr(module, "ctrl", ctrl)
    for module in (drawing_tools, edit_tools, query_tools):
        monkeypatch.setattr(module, "db", MagicMock())
    return ctrl


def test_copy_bound_to_new_handle_only(cad):
    cad.copy_entity = MagicMock(return_value={"success": True, "new_handle": "B2"})
    edit_tools.db.get_entity.return_value = None
    cad.delete_entities = MagicMock(return_value={"success": True, "deleted": ["B2"], "failed": []})
    result = plan.execute_cad_plan(
        {
            "steps": [
                {"op": "copy_entity", "args": {"handle": "A1"}, "save_as": "$copy"},
                {"op": "delete_entities", "args": {"handles": ["$copy"]}},
            ]
        },
        allow_modify=True,
        transactional=False,
        validate_after_plan=False,
    )
    assert result["ok"], result
    assert result["data"]["state"] == {"copy": "B2"}
    assert result["data"]["results"][0]["outputs"]["source_handles"] == ["A1"]
    cad.delete_entities.assert_called_once_with(["B2"])


@pytest.mark.parametrize(
    ("result", "handles"),
    [
        ("OK: copy\n  new_handle: F1\n  source_handle: A1", ["F1"]),
        ("OK: array\n  handles: ['FF', 'A2', 'FF']", ["FF", "A2"]),
        ("Created line handle: 123", ["123"]),
        ("Created 12 entities from handleless shape", []),
        ("ERROR: failed to copy handle: C7", []),
        ({"new_handle": "F1", "handle": "A1", "source_handle": "A1"}, ["F1"]),
        ({"handles": ["A1"], "data": {"new_handles": ["F1", "F2"]}}, ["F1", "F2"]),
        (format_success("text\nhandle: A1\nfailed", handle="F1"), ["F1"]),
    ],
)
def test_output_handles_are_not_scraped_from_source_or_user_text(result, handles):
    assert plan.parse_tool_result_handles(result) == handles


def test_busy_after_add_must_not_create_second_circle(cad):
    class Circle:
        Layer = "0"
        reads = 0

        @property
        def Handle(self):
            self.reads += 1
            if self.reads == 1:
                raise RuntimeError("application is busy")
            return "CA"

    cad.doc.ModelSpace.AddCircle.return_value = Circle()
    result = plan.execute_cad_plan(
        {
            "steps": [
                {"op": "draw_circle", "args": {"center_x": 1, "center_y": 1, "radius": 5}},
            ]
        },
        allow_modify=True,
        transactional=False,
        validate_after_plan=False,
    )
    cad.doc.ModelSpace.AddCircle.assert_called_once()
    assert result["ok"], result
    assert result["handles"] == ["CA"]


def test_save_retry_never_writes_another_document(cad, tmp_path):
    first = cad.doc
    values = {"FILEDIA": 1, "CMDDIA": 1}
    first.GetVariable.side_effect = values.__getitem__
    first.SetVariable.side_effect = values.__setitem__
    second = MagicMock(Name="B.dwg", FullName="B.dwg")

    def switch_document(_):
        cad.acad.ActiveDocument = second
        raise RuntimeError("application is busy")

    first.SaveAs.side_effect = switch_document
    result = cad.save_drawing(str(tmp_path / "A-copy.dwg"))
    assert not result["success"]
    first.SaveAs.assert_called_once()
    second.SaveAs.assert_not_called()
    second.SetVariable.assert_not_called()
    assert first.SetVariable.call_count == 4
    assert values == {"FILEDIA": 1, "CMDDIA": 1}


def test_unsaved_drawing_ids_keep_wrappers_but_never_recycle_a_name():
    ids = UnsavedDrawings()
    first = SimpleNamespace(Name="Drawing1.dwg", _oleobj_=object())
    alias = SimpleNamespace(Name=first.Name, _oleobj_=first._oleobj_)
    other = SimpleNamespace(Name=first.Name, _oleobj_=object())
    key = ids.identify(first)
    assert ids.identify(other) != key
    assert ids.identify(alias) == key
    assert UnsavedDrawings().identify(first) != key
    ids.discard(alias)
    assert ids.identify(first) != key
    assert not same_document(SimpleNamespace(_oleobj_=None), SimpleNamespace(_oleobj_=None))
    with pytest.raises(DocumentChangedError):
        ids.identify(None)
    for _ in range(17):
        ids.identify(object())
    assert len(ids._recent) == 16


def test_same_name_untitled_document_cannot_inherit_a_scan_or_request(cad, tmp_path, monkeypatch):
    from src.cad_database import CADDatabase
    from src.cad_understanding.run_history import PlanRun, get_cad_plan_run
    from src.cad_understanding.validators import validate_geometry

    database = CADDatabase(str(tmp_path / "untitled.db"))
    for module in (file_tools, query_tools, drawing_tools):
        monkeypatch.setattr(module, "db", database)
    first = cad.doc
    second = MagicMock()
    first.Name = second.Name = "Drawing1.dwg"
    first.FullName = second.FullName = ""
    # Recycle the AutoCAD name and startup directory, but use two native documents.
    first.Path = second.Path = str(tmp_path)
    a = cad.get_document_info()
    drawing_tools._activate_db_drawing(a["name"], unsaved_drawing_id=a["unsaved_drawing_id"])
    key = database.get_context().drawing_id
    query_tools._sync_db_active_drawing(expected_drawing_id=key)
    run = PlanRun.start(database, {"plan_id": "a", "steps": [{"op": "draw_circle"}]}, "req-untitled")
    run.finish({"ok": False, "data": {}})

    cad.acad.ActiveDocument = second
    b = cad.get_document_info()
    assert b["unsaved_drawing_id"] != key
    assert not validate_geometry(checks=["duplicate_entities"], database=database, active_document=b)["ok"]
    with pytest.raises(DocumentChangedError):
        query_tools._sync_db_active_drawing(expected_drawing_id=key)
    assert database.get_context().drawing_id == key
    assert file_tools._sync_db_drawing_from_info(b)
    assert not get_cad_plan_run(database=database, request_id="req-untitled")["ok"]
    cad.acad.ActiveDocument = first
    query_tools._sync_db_active_drawing(expected_drawing_id=key)
    assert get_cad_plan_run(database=database, request_id="req-untitled")["ok"]


def test_begin_failure_does_not_execute_or_undo(cad):
    cad.doc.StartUndoMark.side_effect = RuntimeError("not available")
    result = plan.execute_cad_plan(
        {
            "steps": [
                {"op": "draw_line", "args": {"start_x": 0, "start_y": 0, "end_x": 1, "end_y": 1}},
            ]
        },
        allow_modify=True,
        validate_after_plan=False,
    )
    assert not result["ok"]
    assert not result["data"]["transaction_status"]["ok"]
    cad.doc.ModelSpace.AddLine.assert_not_called()
    cad.doc.SendCommand.assert_not_called()


def test_undo_requires_ownership_and_a_successful_end(cad):
    assert not cad.rollback_undo_group()["success"]
    cad.doc.SendCommand.assert_not_called()
    assert cad.begin_undo_group()["success"]
    cad.doc.EndUndoMark.side_effect = RuntimeError("busy")
    assert not cad.rollback_undo_group()["success"]
    cad.doc.SendCommand.assert_not_called()


def test_undo_cannot_cross_documents(cad):
    first = cad.doc
    assert cad.begin_undo_group()["success"]
    second = MagicMock(Name="B.dwg", FullName="B.dwg")
    cad.acad.ActiveDocument = second
    assert not cad.rollback_undo_group()["success"]
    second.EndUndoMark.assert_not_called()
    second.SendCommand.assert_not_called()
    first.SendCommand.assert_not_called()


def test_empty_group_and_failed_first_write_never_undo_previous_user_edit(cad):
    cad.doc.ModelSpace.AddCircle.side_effect = ValueError("invalid radius")
    result = plan.execute_cad_plan(
        {
            "steps": [
                {"op": "draw_circle", "args": {"center_x": 0, "center_y": 0, "radius": 2}},
            ]
        },
        allow_modify=True,
        validate_after_plan=False,
    )
    assert not result["ok"]
    cad.doc.EndUndoMark.assert_called_once()
    cad.doc.SendCommand.assert_not_called()


def test_failure_without_rollback_still_closes_group(cad):
    cad.doc.ModelSpace.AddCircle.side_effect = ValueError("not supported")
    result = plan.execute_cad_plan(
        {
            "steps": [
                {"op": "draw_circle", "args": {"center_x": 0, "center_y": 0, "radius": 2}},
            ]
        },
        allow_modify=True,
        validate_after_plan=False,
        rollback_on_error=False,
    )
    assert not result["ok"]
    cad.doc.EndUndoMark.assert_called_once()
    cad.doc.SendCommand.assert_not_called()


def test_mcp_reports_false_success_and_empty_handles(cad):
    cad.acad.Documents.Count = 0

    async def run():
        async with Client(server.mcp, mode="2026-07-28") as client:
            for tool, params in [
                ("draw_line", {"start_x": 0, "start_y": 0, "end_x": 2, "end_y": 3}),
                ("save_drawing", {}),
                ("delete_entities", {"handles": ["A1"]}),
            ]:
                result = await client.call_tool(tool, params)
                assert result.is_error, tool
                assert "No drawing" in result.content[0].text, result
            with patch.object(
                drawing_tools, "draw_text", return_value=format_success("已绘制文字 '失败: ERROR'", handle="B2")
            ):
                result = await client.call_tool("draw_text", {"text": "失败: ERROR", "insert_x": 1, "insert_y": 2})
                assert not result.is_error

    asyncio.run(run())
    drawing_tools.db.upsert_entity.assert_not_called()


@pytest.mark.parametrize("failing_action", ["create_layer", "set_current_layer"])
def test_failed_layer_preparation_never_draws_on_previous_layer(cad, failing_action):
    cad.create_layer = MagicMock(return_value={"success": True})
    cad.set_current_layer = MagicMock(return_value={"success": True})
    getattr(cad, failing_action).return_value = {"success": False, "message": "layer locked"}
    result = drawing_tools.draw_line(0, 1, 1, 0, layer="WALL")
    assert "layer locked" in failure_message(result)
    cad.doc.ModelSpace.AddLine.assert_not_called()
    if failing_action == "create_layer":
        cad.set_current_layer.assert_not_called()


def test_document_proxies_are_not_interchangeable_by_filename(cad):
    a, b = (SimpleNamespace(FullName="drawing.dwg") for _ in range(2))
    assert a == b and not same_document(a, b)
    first = cad.doc
    cad.acad.ActiveDocument = MagicMock(Name="A.dwg", FullName="A.dwg")
    with pytest.raises(DocumentChangedError):
        cad._get_entity("AC")
    first.HandleToObject.assert_not_called()
    cad.acad.ActiveDocument.HandleToObject.assert_not_called()


def test_copy_cannot_move_source_when_new_handle_is_invalid(cad):
    obj = cad.doc.HandleToObject.return_value
    obj.Copy.return_value = SimpleNamespace(Handle="ac")
    assert failure_message(edit_tools.copy_entity("AC", [0, 0, 0], [5, 5, 0]))
    obj.Copy.assert_called_once()
    obj.Move.assert_not_called()


@pytest.mark.parametrize("invalid_output", [None, (), (SimpleNamespace(Handle="A1"),)])
def test_missing_or_source_only_offset_is_a_failure(cad, invalid_output):
    entity = cad.doc.HandleToObject.return_value
    entity.Offset.return_value = invalid_output
    assert failure_message(edit_tools.offset_entity("A1", 2))
    entity.Offset.assert_called_once()


@pytest.mark.parametrize("collection", ["tuple", "com"])
def test_array_receipt_reads_native_handles_once_and_excludes_source(cad, collection):
    outputs = tuple(SimpleNamespace(Handle=h) for h in ("A1", "A2", "A3"))
    if collection == "com":
        outputs = SimpleNamespace(Count=len(outputs), Item=outputs.__getitem__)
    entity = cad.doc.HandleToObject.return_value
    entity.ArrayPolar.return_value = outputs
    result = edit_tools.array_polar("A1", 3, 360, 0, 0)
    assert plan.parse_tool_result_handles(result) == ["A2", "A3"]
    entity.ArrayPolar.assert_called_once()


@pytest.mark.parametrize("polar", [False, True])
@pytest.mark.parametrize(
    ("returned", "confirmed"),
    [
        (["A2"], ["A2"]),
        (["A2", "a2", "A3"], ["A2", "A3"]),
        (["A2", "A3", "A4"], ["A2", "A3", "A4"]),
        (["A2", "", "A3"], ["A2", "A3"]),
        (["A1"], []),
        ([], []),
    ],
)
def test_array_failure_keeps_partial_handles_without_binding_them(cad, polar, returned, confirmed):
    entity = cad.doc.HandleToObject.return_value
    method = entity.ArrayPolar if polar else entity.ArrayRectangular
    method.return_value = tuple(SimpleNamespace(Handle=h) for h in returned)
    stale = MagicMock()
    cad._undo_group = UndoGroup("copies", cad.doc)
    with document_scope(invalidate=stale):
        result = (
            edit_tools.array_polar("A1", 3, 360, 0, 0) if polar else edit_tools.array_rectangular("A1", 1, 3, 10, 20)
        )
    assert failure_message(result) and failure_message(str(result))
    assert result.fields["new_handles"] == confirmed and result.fields["source_handle"] == "A1"
    assert str(confirmed) in result
    assert not plan.parse_tool_result_handles(result) and not plan.parse_tool_result_handles(str(result))
    assert cad._undo_group.wrote is bool(confirmed)
    stale.assert_called_once()
    method.assert_called_once()


def test_array_com_collection_failure_retains_every_confirmed_handle(cad):
    entity = cad.doc.HandleToObject.return_value
    item = MagicMock(side_effect=[SimpleNamespace(Handle="A2"), RuntimeError("item unavailable")])
    entity.ArrayRectangular.return_value = SimpleNamespace(Count=5, Item=item)
    result = cad.array_rectangular("A1", 2, 3, 10, 20)
    assert not result["success"] and result["expected_new_count"] == 5
    assert result["new_handles"] == ["A2"] and "item unavailable" in result["message"]
    entity.ArrayRectangular.assert_called_once()
    assert item.call_count == 2


def test_one_item_array_fails_before_activex(cad):
    entity = cad.doc.HandleToObject.return_value
    assert failure_message(edit_tools.array_polar("A1", 1, 360, 0, 0))
    assert failure_message(edit_tools.array_rectangular("A1", 1, 1, 10, 20))
    entity.ArrayPolar.assert_not_called()
    entity.ArrayRectangular.assert_not_called()


@pytest.mark.parametrize("action", ["copy", "polar", "donut", "closed"])
def test_partial_mutation_warrants_one_undo_on_readback_failure(cad, action):
    entity = cad.doc.HandleToObject.return_value
    if action == "copy":
        entity.Copy.return_value = SimpleNamespace(Handle="")
        step = {"op": "copy_entity", "args": {"handle": "A1"}}
    elif action == "polar":
        entity.ArrayPolar.return_value = (SimpleNamespace(Handle="A2"), SimpleNamespace(Handle=""))
        step = {
            "op": "array_polar",
            "args": {"handle": "A1", "count": 3, "fill_angle": 360, "center_x": 1, "center_y": 1},
        }
    elif action == "donut":
        cad.doc.ModelSpace.AddCircle.side_effect = [SimpleNamespace(Handle="A2"), RuntimeError("outer failed")]
        step = {"op": "draw_donut", "args": {"center_x": 0, "center_y": 0, "inner_radius": 2, "outer_radius": 4}}
    else:

        class ChangedButUnreadable:
            @property
            def Closed(self):
                return False

            @Closed.setter
            def Closed(self, value):
                self.changed = True

        cad.doc.HandleToObject.return_value = ChangedButUnreadable()
        step = {"op": "set_entity_properties", "args": {"handle": "A1", "closed": True}}
    result = plan.execute_cad_plan({"steps": [step]}, allow_modify=True, validate_after_plan=False)
    assert not result["ok"], result
    cad.doc.EndUndoMark.assert_called_once()
    cad.doc.SendCommand.assert_called_once_with("U\n")
    assert query_tools.db.mark_scan_stale.called


def test_hatch_requires_every_boundary_and_a_successful_append(cad):
    hatch = SimpleNamespace(ObjectName="AcDbHatch")
    entities = {"AF": hatch, "B1": object()}
    cad._get_entity = MagicMock(side_effect=entities.get)
    cad.hatch_boundary = MagicMock(return_value={"success": False, "message": "boundary failed"})
    assert failure_message(hatch_tools.hatch_add_boundary("AF", ["B1", "B2"]))
    cad.hatch_boundary.assert_not_called()
    assert failure_message(hatch_tools.hatch_add_boundary("AF", ["B1"])) == "boundary failed"


def test_variable_failure_is_not_wrapped_as_a_normal_value(cad):
    cad.doc.GetVariable.side_effect = RuntimeError("unsupported")
    assert "unsupported" in failure_message(file_tools.get_variable("UNKNOWN"))


def test_open_waits_for_active_path_instead_of_repeating_the_open(cad, tmp_path):
    target = str(tmp_path / "one" / "same.dwg")
    original = cad.doc
    requested = SimpleNamespace(Name="same.dwg", FullName=target, ModelSpace=SimpleNamespace(Count=1))
    other = SimpleNamespace(Name="same.dwg", FullName=str(tmp_path / "two" / "same.dwg"))
    application = MagicMock()
    cad.acad = application
    cad._ensure_connected = MagicMock()
    cad._prepare_application_for_file_operation = MagicMock()
    cad._set_file_dialog_vars = MagicMock(return_value={})
    cad._restore_vars = MagicMock(return_value=[])
    from unittest.mock import PropertyMock

    type(application).ActiveDocument = PropertyMock(
        side_effect=[original, AttributeError("Open.Name"), other, requested, requested]
    )
    result = cad.open_drawing(target)
    assert result["success"] and cad.doc is requested
    application.Documents.Open.assert_called_once_with(target)


def test_open_readback_does_not_accept_another_drawing_with_same_basename(cad, tmp_path):
    cad.doc.FullName = str(tmp_path / "other" / "A.dwg")
    with pytest.raises(RuntimeError, match="active path"):
        cad._confirm_open_document(str(tmp_path / "A.dwg"), timeout=0)


def test_rejected_state_reads_do_not_count_as_idle(cad):
    get_state = MagicMock(
        side_effect=[
            RuntimeError(-2147418111, "call rejected"),
            SimpleNamespace(IsQuiescent=False),
            SimpleNamespace(IsQuiescent=True),
        ]
    )
    cad.acad.GetAcadState = get_state
    assert CADController._wait_quiescent(cad, timeout=1)
    assert get_state.call_count == 3


def test_missing_state_or_nonretryable_error_cannot_prove_idle(cad):
    cad.acad.GetAcadState = MagicMock(side_effect=[SimpleNamespace(), RuntimeError("access denied")])
    assert not CADController._wait_quiescent(cad, timeout=1)
    assert not CADController._wait_quiescent(cad, timeout=1)
    assert cad.acad.GetAcadState.call_count == 2
