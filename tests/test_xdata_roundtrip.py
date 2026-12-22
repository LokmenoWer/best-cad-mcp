"""Exercise the native XData array contract without an AutoCAD connection."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp import Client

from src import server
from src.cad_controller import CADController
from src.cad_tools import advanced_tools as tools
from src.document_scope import document_scope
from src.operation_result import failure_message


class Applications:
    def __init__(self):
        self.names = []
        self.Add = Mock(side_effect=self.add)

    @property
    def Count(self):
        return len(self.names)

    def Item(self, index):
        if isinstance(index, int):
            return SimpleNamespace(Name=self.names[index])
        if index not in self.names:
            raise KeyError(index)
        return SimpleNamespace(Name=index)

    def add(self, name):
        if name.upper() in self.names:
            raise RuntimeError("Duplicate application")
        self.names.append(name.upper())
        return self.Item(name.upper())


@pytest.fixture
def drawing(monkeypatch):
    apps = Applications()
    entity = SimpleNamespace(Handle="A1", GetXData=Mock(return_value=None))

    def put(codes, values):
        entity.GetXData.return_value = (codes, values)

    entity.SetXData = Mock(side_effect=put)
    doc = SimpleNamespace(
        HandleToObject=Mock(return_value=entity), RegisteredApplications=apps, GetVariable=Mock(return_value=1)
    )
    ctrl = object.__new__(CADController)
    ctrl.acad = SimpleNamespace(Documents=SimpleNamespace(Count=1), ActiveDocument=doc)
    ctrl._get_active_autocad = Mock(side_effect=AssertionError("Offline fixture must not attach to AutoCAD"))
    monkeypatch.setattr(tools, "ctrl", ctrl)
    monkeypatch.setattr("win32com.client.VARIANT", lambda vt, values: tuple(values))
    return ctrl, entity, apps


def pair(code, value):
    return {"code": code, "value": value}


def test_supported_codes_round_trip_in_order_and_keep_public_string_values(drawing):
    _, entity, apps = drawing
    data = [
        pair(1002, "{"),
        pair(1000, "承重墙"),
        pair(1000, "x" * 255),
        pair(1003, "0"),
        pair(1005, "A1"),
        pair(1002, "{"),
        pair(1040, "116.5"),
        pair(1041, 1),
        pair(1042, 2.5),
        pair(1070, -32768),
        pair(1070, "32767"),
        pair(1071, -(2**31)),
        pair(1071, 2**31 - 1),
        pair(1002, "}"),
        pair(1002, "}"),
    ]
    app = "Drawing-$01_data"
    assert not failure_message(tools.set_xdata("a1", app, data))
    apps.Add.assert_called_once_with(app)
    entity.GetXData.assert_called_once_with(app.upper())
    codes, values = entity.SetXData.call_args.args
    assert codes == (1001, *(p["code"] for p in data))
    assert values[7:14] == (116.5, 1.0, 2.5, -32768, 32767, -(2**31), 2**31 - 1)
    expected = [pair(c, str(v)) for c, v in zip(codes, values)]
    for query in (app, ""):
        result = json.loads(tools.get_xdata("A1", query))
        assert result == {"success": True, "count": len(expected), "xdata": expected}
        entity.GetXData.assert_called_with(query)


@pytest.mark.parametrize(
    ("code", "value"),
    [
        (1000.1, "name"),
        (1001, "OTHER"),
        (1000, "a\0b"),
        (1000, "x" * 256),
        (1000, None),
        (1000, []),
        (1002, "}"),
        (1002, "{"),
        (1002, "[]"),
        (1003, ""),
        (1005, "not-a-handle"),
        (1005, "1" * 17),
        (1040, "NaN"),
        (1041, float("inf")),
        (1042, True),
        (1070, 1.2),
        (1071, False),
        (1070, 32768),
        (1070, -32769),
        (1071, 2**31),
        (1071, -(2**31) - 1),
    ],
)
def test_invalid_records_never_register_or_touch_the_entity(drawing, code, value):
    ctrl, entity, apps = drawing
    bad = pair(code, value)
    assert failure_message(tools.set_xdata("A1", "APP", [bad]))
    assert not ctrl.set_xdata("A1", [pair(1001, "APP"), bad])["success"]
    apps.Add.assert_not_called()
    entity.SetXData.assert_not_called()


@pytest.mark.parametrize("app", ["", " ", " APP", "APP ", "X\0Y", "A" * 256, "A/B", "A*B", "A\\B"])
def test_invalid_application_name_never_registers(drawing, app):
    _, entity, apps = drawing
    assert failure_message(tools.create_registered_application(app))
    assert failure_message(tools.set_xdata("A1", app, [pair(1000, "val")]))
    apps.Add.assert_not_called()
    entity.SetXData.assert_not_called()


@pytest.mark.parametrize("app", ["DESIGNER-v2.1-124753", "工程测量", "Étage.1", "NEW ID", "A" * 32])
def test_extended_names_follow_drawing_on_creation_and_reuse_existing_spelling(drawing, app):
    ctrl, entity, apps = drawing
    extnames = ctrl.acad.ActiveDocument.GetVariable
    extnames.return_value = 0
    assert failure_message(tools.set_xdata("A1", app, [pair(1000, "墙")]))
    apps.Add.assert_not_called()
    entity.SetXData.assert_not_called()
    extnames.assert_called_once_with("EXTNAMES")

    extnames.return_value = 1
    assert not failure_message(tools.create_registered_application(app))
    extnames.side_effect = AssertionError("Existing names do not require registration checks.")
    assert not failure_message(tools.set_xdata("A1", app.lower(), [pair(1000, "墙")]))
    apps.Add.assert_called_once_with(app)
    codes, values = entity.SetXData.call_args.args
    assert codes == (1001, 1000) and values == (app.upper(), "墙")
    assert json.loads(tools.get_xdata("A1", app))["xdata"] == [pair(1001, app.upper()), pair(1000, "墙")]


@pytest.mark.parametrize(("registered", "requested"), [("STRASSE", "Straße"), ("K", "K")])
def test_case_fold_must_not_redirect_a_write_to_a_different_identifier(drawing, registered, requested):
    _, entity, apps = drawing
    apps.names.append(registered)
    assert failure_message(tools.set_xdata("A1", requested, [pair(1000, "wrong app")]))
    apps.Add.assert_not_called()
    entity.SetXData.assert_not_called()


def test_numeric_only_collection_prefers_exact_name_and_refuses_ambiguous_aliases(drawing):
    _, entity, apps = drawing
    apps.names.extend(["STRASSE", "Straße"])
    apps.Item = lambda index: SimpleNamespace(Name=apps.names[index])
    assert not failure_message(tools.set_xdata("A1", "Straße", [pair(1000, "exact")]))
    entity.GetXData.assert_called_once_with("Straße")
    assert failure_message(tools.set_xdata("A1", "strasse", [pair(1000, "ambiguous")]))
    entity.SetXData.assert_called_once()
    apps.Add.assert_not_called()


@pytest.mark.parametrize("text", ["墙" * 86, "É" * 255, "墙" * 255])
def test_com_may_accept_unicode_longer_than_255_utf8_bytes_but_truncation_is_an_error(drawing, text):
    _, entity, apps = drawing
    data = [pair(1000, text)]
    assert not failure_message(tools.set_xdata("A1", "APP", data))
    assert json.loads(tools.get_xdata("A1", "APP"))["xdata"] == [pair(1001, "APP"), *data]
    entity.GetXData.side_effect = [((1001, 1000), ("APP", text[:-1]))]
    assert "readback" in failure_message(tools.set_xdata("A1", "APP", data))
    assert entity.SetXData.call_count == 2
    apps.Add.assert_called_once_with("APP")


def test_1001_is_text_inside_a_nested_list_and_an_app_name_only_at_top_level(drawing):
    _, entity, apps = drawing
    codes = (1001, 1002, 1002, 1001, 1002, 1001, 1002)
    values = ("工程.V1", "{", "{", "metadata", "}", "", "}")
    entity.GetXData.return_value = codes, values
    rows = [pair(code, value) for code, value in zip(codes, values)]
    assert json.loads(tools.get_xdata("A1", "工程.v1"))["xdata"] == rows
    entity.GetXData.return_value = (*codes, 1001), (*values, "OTHER.APP")
    assert failure_message(tools.get_xdata("A1", "工程.v1"))
    assert json.loads(tools.get_xdata("A1"))["xdata"] == [*rows, pair(1001, "OTHER.APP")]
    apps.Add.assert_not_called()
    entity.SetXData.assert_not_called()


def test_missing_or_mismatched_target_and_empty_payload_prevent_registration(drawing):
    ctrl, entity, apps = drawing
    assert failure_message(tools.set_xdata("A1", "APP", []))
    assert failure_message(tools.set_xdata("not-a-handle", "APP", [pair(1070, 0)]))
    assert failure_message(tools.set_xdata("B1", "APP", [pair(1070, 0)]))
    assert not ctrl.get_xdata("B1")["success"]
    assert not ctrl.set_xdata("A1", [pair(1000, "missing header")])["success"]
    ctrl.doc.HandleToObject.return_value = None
    assert failure_message(tools.set_xdata("A1", "APP", [pair(1070, 0)]))
    apps.Add.assert_not_called()
    entity.SetXData.assert_not_called()


def test_reads_keep_empty_and_multi_application_results_and_do_not_filter_other_native_codes(drawing):
    _, entity, apps = drawing
    entity.GetXData.side_effect = [
        None,
        (None, None),
        ((1001, 1010, 1001, 1000), ("APP", (1.0, 2.0, 3.0), "OTHER", "Text")),
        ((1001,), ("OTHER",)),
    ]
    for _ in range(2):
        empty = json.loads(tools.get_xdata("A1"))
        assert empty["success"] and empty["count"] == 0 and not empty["xdata"]
    assert json.loads(tools.get_xdata("A1"))["xdata"] == [
        pair(1001, "APP"),
        pair(1010, "(1.0, 2.0, 3.0)"),
        pair(1001, "OTHER"),
        pair(1000, "Text"),
    ]
    assert failure_message(tools.get_xdata("A1", "APP"))
    apps.Add.assert_not_called()
    entity.SetXData.assert_not_called()


def test_unreadable_registration_lookup_does_not_create_an_application(drawing):
    _, entity, apps = drawing
    apps.names.append("APP")
    apps.Item = Mock(side_effect=RuntimeError("Access denied"))
    assert failure_message(tools.set_xdata("A1", "APP", [pair(1000, "test")]))
    apps.Add.assert_not_called()
    entity.SetXData.assert_not_called()


def test_lost_write_acknowledgement_is_never_replayed(drawing):
    _, entity, apps = drawing
    apps.names.append("APP")
    entity.SetXData.side_effect = RuntimeError("AutoCAD application is busy")
    assert "SetXData" in failure_message(tools.set_xdata("A1", "APP", [pair(1070, 3)]))
    entity.SetXData.assert_called_once()
    apps.Add.assert_not_called()


@pytest.mark.parametrize("behavior", ["ignored", "wrong_name", "exception", "changed_document"])
def test_registration_must_be_confirmed_before_setting(drawing, behavior):
    ctrl, entity, apps = drawing

    def register(name):
        if behavior == "exception":
            raise RuntimeError("AutoCAD application is busy")
        if behavior == "changed_document":
            ctrl.acad.ActiveDocument = SimpleNamespace()
        return SimpleNamespace(Name="OTHER" if behavior == "wrong_name" else name)

    apps.Add.side_effect = register
    assert "registration" in failure_message(tools.set_xdata("A1", "APP", [pair(1070, 3)]))
    apps.Add.assert_called_once_with("APP")
    entity.SetXData.assert_not_called()


@pytest.mark.parametrize(
    "readback",
    [
        None,
        ((1001, 1070), ("APP",)),
        ((1001, 1070), ("APP", 2, 3)),
        ((1001, 1070), ("WRONG", 2)),
        ((1001, 1070), ("APP", 3)),
        ((1001, 1071), ("APP", 2)),
        ((1001, 1070.5), ("APP", 2)),
        RuntimeError("AutoCAD application is busy"),
    ],
)
def test_unverified_write_is_a_failure_without_replay(drawing, readback):
    _, entity, apps = drawing
    apps.names.append("APP")
    entity.GetXData.side_effect = [readback]
    invalidate = Mock()
    with document_scope(invalidate):
        assert "readback" in failure_message(tools.set_xdata("A1", "app", [pair(1070, 2)]))
    apps.Add.assert_not_called()
    entity.SetXData.assert_called_once()
    entity.GetXData.assert_called_once_with("APP")
    invalidate.assert_called_once()


@pytest.mark.parametrize("app", ["P018", "工程.图层"])
def test_native_client_reuses_registered_name_and_refuses_coercion_and_unconfirmed_writes(drawing, monkeypatch, app):
    _, entity, apps = drawing
    monkeypatch.setattr(server.db, "mark_scan_stale", Mock())

    async def exercise():
        async with Client(server.mcp, mode="2026-07-28") as client:
            target = {"handle": "A1", "app_name": app}
            for invalid in [pair(1070, True), pair(1070, 2.5), pair(1000.2, "bad"), pair(1071, 2**31)]:
                result = await client.call_tool("set_xdata", {**target, "data_pairs": [invalid]})
                assert result.is_error
            apps.Add.assert_not_called()
            entity.SetXData.assert_not_called()
            assert not (await client.call_tool("create_registered_application", {"name": app})).is_error
            data = [
                pair(1000, "Housing"),
                pair(1000, "承重墙" * 30),
                pair(1040, 116.5),
                pair(1070, 18),
                pair(1071, 2**30),
            ]
            write = {**target, "data_pairs": data}
            assert not (await client.call_tool("set_xdata", write)).is_error
            result = await client.call_tool("get_xdata", target)
            assert not result.is_error
            assert json.loads(result.structured_content["result"])["xdata"] == [
                pair(1001, app),
                *(pair(p["code"], str(p["value"])) for p in data),
            ]
            entity.GetXData.side_effect = [None]
            assert (await client.call_tool("set_xdata", write)).is_error

    asyncio.run(exercise())
    apps.Add.assert_called_once_with(app)
    assert entity.SetXData.call_count == 2
