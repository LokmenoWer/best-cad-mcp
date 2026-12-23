"""A COM property put can return normally without changing the drawing."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp import Client

from src import server
from src.cad_controller import CADController
from src.cad_tools import layer_tools, text_tools
from src.document_scope import document_scope
from src.operation_result import failure_message


class Native:
    def __init__(self, **properties):
        self.__dict__.update(values=properties, puts=[], ignored=set(), blocked=set(), unreadable=set())

    def __getattr__(self, key):
        if key not in self.values:
            raise AttributeError(key)
        if key in self.unreadable and key in self.puts:
            raise RuntimeError("lost readback")
        return self.values[key]

    def __setattr__(self, key, value):
        self.puts.append(key)
        if key in self.blocked:
            raise AttributeError("read-only property")
        if key not in self.ignored:
            self.values[key] = value


@pytest.fixture
def drawing(monkeypatch):
    layer = Native(Name="B", Lock=False, Freeze=False, LayerOn=True)
    doc = Native(
        Layers=SimpleNamespace(Item=lambda name: layer),
        ActiveTextStyle=Native(Name="Standard"),
        TextStyles=SimpleNamespace(Item=lambda name: Native(Name=name.upper())),
    )
    ctrl = object.__new__(CADController)
    ctrl.acad = SimpleNamespace(Documents=SimpleNamespace(Count=1), ActiveDocument=doc)
    ctrl._get_active_autocad = Mock(side_effect=AssertionError("Offline fixture must not attach to AutoCAD"))
    for tools in (layer_tools, text_tools):
        monkeypatch.setattr(tools, "ctrl", ctrl)
    return ctrl, doc, layer


def test_mcp_rejects_ignored_layer_and_style_writes(drawing, monkeypatch):
    _, doc, layer = drawing
    layer.ignored.update(("Lock", "Freeze", "LayerOn", "Name"))
    doc.ignored.add("ActiveTextStyle")
    monkeypatch.setattr(server.db, "mark_scan_stale", Mock())

    async def exercise():
        async with Client(server.mcp, mode="2026-07-28") as client:
            for tool, args, field in (
                ("lock_layer", {"name": "B"}, "Lock"),
                ("freeze_layer", {"name": "B"}, "Freeze"),
                ("turn_off_layer", {"name": "B"}, "LayerOn"),
                ("rename_layer", {"old_name": "B", "new_name": "Other"}, "Name"),
                ("set_current_text_style", {"name": "Notes"}, "ActiveTextStyle"),
            ):
                result = await client.call_tool(tool, args)
                assert result.is_error, result
                assert field in result.structured_content["result"]

    asyncio.run(exercise())
    assert layer.puts == ["Lock", "Freeze", "LayerOn", "Name"]
    assert doc.puts == ["ActiveTextStyle"]


@pytest.mark.parametrize(
    ("tool", "field"),
    [(layer_tools.thaw_layer, "Freeze"), (layer_tools.unlock_layer, "Lock"), (layer_tools.turn_on_layer, "LayerOn")],
)
def test_inverse_state_writes_require_a_readback(drawing, tool, field):
    _, _, layer = drawing
    layer.values.update(Freeze=-1, Lock=-1, LayerOn=0)
    layer.ignored.add(field)
    error = failure_message(tool("B"))
    assert field in error and "B" in error
    assert layer.puts == [field]


def test_state_change_stops_at_the_first_ignored_field_and_invalidates_the_scan(drawing):
    ctrl, _, layer = drawing
    layer.ignored.add("Lock")
    invalidate = Mock()
    with document_scope(invalidate):
        result = ctrl.set_layer_state("B", frozen=True, locked=True, on=False)
    assert not result["success"] and "Lock" in result["message"]
    assert layer.puts == ["Freeze", "Lock"]
    invalidate.assert_called_once()


def test_combined_state_change_checks_earlier_flags_again(drawing, monkeypatch):
    ctrl, _, layer = drawing
    put = Native.__setattr__

    def reset_lock(obj, key, value):
        put(obj, key, value)
        if key == "LayerOn":
            obj.values["Lock"] = False

    monkeypatch.setattr(Native, "__setattr__", reset_lock)
    result = ctrl.set_layer_state("B", locked=True, on=False)
    assert not result["success"] and "Lock" in result["message"]
    assert layer.puts == ["Lock", "LayerOn"]


@pytest.mark.parametrize("invalid", [None, "false", 2])
def test_unreadable_layer_flag_is_not_a_boolean(drawing, invalid):
    _, _, layer = drawing
    layer.values["LayerOn"] = invalid
    assert "LayerOn" in failure_message(layer_tools.turn_off_layer("B"))
    assert not layer.puts


@pytest.mark.parametrize("behavior", ["blocked", "unreadable"])
def test_failed_put_or_readback_never_retries_an_alias(drawing, behavior):
    _, doc, layer = drawing
    getattr(layer, behavior).update(("Name", "Lock"))
    getattr(doc, behavior).add("ActiveTextStyle")
    for result in (
        layer_tools.lock_layer("B"),
        layer_tools.rename_layer("B", "Other"),
        text_tools.set_current_text_style("Notes"),
    ):
        assert failure_message(result)
    assert layer.puts == ["Lock", "Name"]
    assert doc.puts == ["ActiveTextStyle"]


def test_existing_member_spelling_and_case_insensitive_names(drawing):
    ctrl, doc, layer = drawing
    layer.values.update(name=layer.values.pop("Name"), lock=layer.values.pop("Lock"))
    doc.values["activeTextStyle"] = doc.values.pop("ActiveTextStyle")
    assert ctrl.set_layer_state("B", locked=True)["state"] == {"frozen": False, "locked": True, "on": True}
    assert not failure_message(layer_tools.rename_layer("b", "Notes"))
    assert not failure_message(text_tools.set_current_text_style("Notes"))
    assert layer.name == "Notes" and layer.puts == ["lock", "name"]
    assert doc.activeTextStyle.Name == "NOTES" and doc.puts == ["activeTextStyle"]


def test_already_applied_changes_need_no_write(drawing):
    ctrl, doc, layer = drawing
    layer.values.update(Freeze=-1, Lock=1, LayerOn=0)
    with document_scope(Mock(side_effect=AssertionError("unexpected invalidation"))):
        assert ctrl.set_layer_state("B", frozen=True, locked=True, on=False)["success"]
        assert ctrl.rename_layer("B", "B")["success"]
        assert ctrl.set_current_text_style("standard")["success"]
    assert not layer.puts and not doc.puts


@pytest.mark.parametrize("error", [
    RuntimeError("call was rejected -2147418111"), RuntimeError("access denied -2147024891"),
    AttributeError("Layers.Item"),
])
def test_layer_lookup_failure_never_creates(drawing, monkeypatch, error):
    ctrl, doc, _ = drawing
    monkeypatch.setattr("src.cad_controller.time.sleep", lambda _: None)
    doc.Layers = Mock(Count=1)

    def lookup(key):
        if key == 0:
            return Native(Name="0")
        raise error

    doc.Layers.Item.side_effect = lookup
    assert not ctrl.create_layer("DIM")["success"]
    doc.Layers.Add.assert_not_called()


@pytest.mark.parametrize("names", [["0"], ["0", "Dim"], ["0", None], ["0", "0"], []])
def test_create_only_when_layer_absence_is_confirmed(drawing, names):
    ctrl, doc, _ = drawing
    layers = doc.Layers = Mock(Count=len(names))
    layers.Item.side_effect = [KeyError("DIM"), *(Native(Name=name) for name in names)]
    layers.Add.return_value = Native(Name="DIM", Color=7, Linetype="Continuous")
    result = ctrl.create_layer("DIM")
    assert result["success"] is (names in (["0"], ["0", "Dim"]))
    assert layers.Add.call_count == (1 if names == ["0"] else 0)


def test_ambiguous_layer_creation_invalidates_cache_without_repeating_add(drawing):
    ctrl, doc, _ = drawing
    layers = doc.Layers = Mock(Count=1)
    layers.Item.side_effect = [KeyError("DIM"), Native(Name="0")]
    layers.Add.side_effect = RuntimeError("call was rejected -2147418111")
    invalidate = Mock()
    with document_scope(invalidate):
        assert not ctrl.create_layer("DIM")["success"]
    invalidate.assert_called_once()
    layers.Add.assert_called_once_with("DIM")


def test_layer_lookup_retry_and_activation_readback_do_not_repeat_writes(drawing, monkeypatch):
    ctrl, doc, layer = drawing
    monkeypatch.setattr("src.cad_controller.time.sleep", lambda _: None)
    doc.values["ActiveLayer"] = Native(Name="0")
    busy = RuntimeError("call was rejected -2147418111")
    doc.Layers.Item = Mock(side_effect=[busy, layer])
    get = Native.__getattr__

    def read(obj, key):
        if obj is doc and key == "ActiveLayer" and doc.puts and "busy" not in doc.values:
            doc.values["busy"] = True
            raise busy
        return get(obj, key)

    monkeypatch.setattr(Native, "__getattr__", read)
    assert ctrl.set_current_layer("B")["success"]
    assert doc.Layers.Item.call_count == 2 and doc.puts == ["ActiveLayer"]
