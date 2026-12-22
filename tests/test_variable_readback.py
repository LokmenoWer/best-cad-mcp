"""System variable writes must be typed, single-dispatch and confirmed in the original drawing."""

from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from src.cad_controller import CADController, to_variant_point
from src.cad_tools import file_tools
from src.document_scope import UndoGroup


@pytest.fixture
def cad(monkeypatch):
    controller = object.__new__(CADController)
    controller._ensure_connected = lambda: None
    controller.doc = Mock()
    controller.acad = SimpleNamespace(ActiveDocument=controller.doc, Documents=SimpleNamespace(Count=1))
    controller._undo_group = UndoGroup("example", controller.doc)
    monkeypatch.setattr(file_tools, "ctrl", controller)
    monkeypatch.setattr("src.cad_controller.time.sleep", lambda _: None)
    return controller


@pytest.mark.parametrize(
    "name,previous,requested,expected,actual",
    [
        ("CLAYER", "0", "01", "01", "01"),
        ("DIMPOST", "", "  1e3 ", "  1e3 ", "  1e3 "),
        ("DIMPOST", "<> mm", "", "", ""),
        ("USERS1", "A", "NaN", "NaN", "NaN"),
        ("dimtxsty", "Standard", "orbit", "orbit", "Orbit"),
        ("CECOLOR", "1", "bylayer", "bylayer", "BYLAYER"),
        ("USERI5", 0, "37.0", 37, 37),
        ("USERR5", 0.0, "32.625", 32.625, 32.625),
        ("LTSCALE", 0.22, "2", 2.0, 2.0),
        ("DIMLFAC", 1.0, "1.75", 1.75, 1.7500000000000002),
        ("FILEDIA", 1, "0", 0, 0),
        ("DIMTIX", False, "1", True, True),
        ("DIMTIX", True, "0.0", False, False),
        ("DIMTIX", True, "false", False, False),
    ],
)
def test_variable_type_and_readback_follow_original(cad, name, previous, requested, expected, actual):
    cad.doc.GetVariable.side_effect = [previous, actual]
    result = file_tools.set_variable(name, requested)
    assert result.ok and result == f"已设置 {name} = {actual}"
    assert cad.doc.method_calls == [call.GetVariable(name), call.SetVariable(name, expected), call.GetVariable(name)]
    assert type(cad.doc.SetVariable.call_args.args[1]) is type(expected)
    assert not cad._undo_group.wrote


@pytest.mark.parametrize(
    "original,requested",
    [
        (None, "1"),
        (RuntimeError("unknown variable"), "1"),
        (1, "1.1"),
        (1, "1.0000000000000001"),
        (1, "1e2000"),
        (1, "abc"),
        (1.0, "inf"),
        (1.0, "NaN"),
        (1.0, "1e900"),
        (1.0, "1e-900"),
        (False, "2"),
        (0, True),
        (0.0, False),
        ((1.0, 2.0), (3, float("nan"))),
    ],
)
def test_unknown_type_bad_number_or_bad_preflight_never_writes(cad, original, requested):
    cad.doc.GetVariable.side_effect = [original]
    result = cad.set_variable("TEST", requested)
    assert not result["success"]
    cad.doc.SetVariable.assert_not_called()


@pytest.mark.parametrize(
    "name,previous,requested,actual",
    [
        ("CLAYER", "0", "01", "1"),
        ("DIMPOST", "ABC", "abc", "ABC"),
        ("USERI5", 0, "1", True),
        ("LTSCALE", 1.0, "1.0000000000000002", 1.0),
        ("USERR5", 0.0, "32.625", float("nan")),
        ("USERR5", 0.0, "32.625", "32.625"),
        ("USERI5", 1, "2", None),
        ("USERI5", 1, "2", RuntimeError("read denied")),
    ],
)
def test_ignored_or_unverifiable_write_is_a_tool_error(cad, name, previous, requested, actual):
    cad.doc.GetVariable.side_effect = [previous, actual]
    result = file_tools.set_variable(name, requested)
    assert not result.ok and "未确认" in result
    cad.doc.SetVariable.assert_called_once()
    assert cad.doc.GetVariable.call_count == 2


def test_busy_retries_only_the_affected_read(cad):
    busy = RuntimeError(-2147418111, "RPC_E_CALL_REJECTED")
    cad.doc.GetVariable.side_effect = [busy, 1, busy, 2]
    assert file_tools.set_variable("DIMTMOVE", "2").ok
    assert cad.doc.GetVariable.call_count == 4
    cad.doc.SetVariable.assert_called_once_with("DIMTMOVE", 2)


@pytest.mark.parametrize("busy_on_write", [True, False])
def test_busy_write_or_persistent_read_error_is_never_replayed(cad, busy_on_write):
    busy = RuntimeError(-2147417846, "RPC_E_SERVERCALL_RETRYLATER")
    cad.doc.GetVariable.side_effect = [0, busy, busy]
    if busy_on_write:
        cad.doc.SetVariable.side_effect = busy
    result = file_tools.set_variable("USERI5", "37")
    assert not result.ok and "未确认" in result
    cad.doc.SetVariable.assert_called_once_with("USERI5", 37)
    assert cad.doc.GetVariable.call_count == (1 if busy_on_write else 3)


@pytest.mark.parametrize("switch_after_write", [True, False])
def test_focus_change_stops_reads_from_becoming_writes_to_a_different_drawing(cad, switch_after_write):
    other = Mock()

    def read(_):
        if bool(cad.doc.SetVariable.call_count) == switch_after_write:
            cad.acad.ActiveDocument = other
        return cad.doc.SetVariable.call_count

    cad.doc.GetVariable.side_effect = read
    result = file_tools.set_variable("USERI5", "1")
    assert not result.ok
    assert cad.doc.SetVariable.call_count == int(switch_after_write)
    other.SetVariable.assert_not_called()


def test_existing_direct_point_variant_is_checked_component_by_component(cad):
    cad.doc.GetVariable.side_effect = [(0.0, 0.0, 0.0), (1.0, 2.0, 3.0)]
    result = cad.set_variable("INSBASE", to_variant_point(1, 2, 3))
    assert result["success"]
    cad.doc.SetVariable.assert_called_once()
    sent = cad.doc.SetVariable.call_args.args[1]
    assert tuple(getattr(sent, "value", sent)) == (1.0, 2.0, 3.0)
