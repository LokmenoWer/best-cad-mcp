import math
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.cad_controller import CADController
from src.cad_utils import lisp_handent, lisp_number, lisp_point, lisp_quoted


def _controller() -> CADController:
    """Build a controller without touching the process-wide COM singleton."""
    ctrl = object.__new__(CADController)
    ctrl._initialized = True
    ctrl.acad = None
    ctrl.doc = None
    return ctrl


def _record_edit(doc, sent, kind, count):
    """Simulate the native objects created by the validated, non-interactive command."""
    doc.GetVariable.return_value = 0
    doc.ModelSpace.Count = 2
    doc.HandleToObject.return_value = SimpleNamespace(ObjectName="AcDbLine", StartPoint=(0, 0, 0), EndPoint=(5, 0, 0))
    doc.ModelSpace.Item.side_effect = lambda i: SimpleNamespace(Handle=f"F{i}", ObjectName=kind)

    def run(lisp, wait=True):
        sent.append(lisp)
        doc.ModelSpace.Count += count
        return {"success": True}

    return run


def test_lisp_handle_rejects_breakout_characters():
    with pytest.raises(ValueError):
        lisp_handent('AB"); (command "ERASE" "ALL")')


def test_lisp_number_rejects_non_finite_and_code():
    assert lisp_number("1.25", "radius") == "1.25"
    assert lisp_number(4, "segments") == "4"
    with pytest.raises(ValueError):
        lisp_number(float("nan"), "radius")
    with pytest.raises(ValueError):
        lisp_number(math.inf, "radius")
    with pytest.raises(ValueError):
        lisp_number('1); (command "ERASE")', "radius")


@pytest.mark.parametrize(
    "value",
    [
        1.2345678901234567,
        -1.2345678901234567,
        1000000.000001,
        "1000000.000002",
        1.2345678901234567e-18,
        1.2345678901234567e18,
    ],
)
def test_lisp_number_preserves_float_precision(value):
    assert float(lisp_number(value)) == float(value)


def test_lisp_point_keeps_nearby_large_coordinates_distinct():
    first = (1000000.000001, -2000000.000001, 0)
    second = (1000000.000002, -2000000.000002, 0)
    assert lisp_point(first) != lisp_point(second)
    for point in (first, second):
        assert tuple(map(float, lisp_point(point)[6:-1].split())) == point


def test_lisp_point_and_quoted_text_are_literals():
    assert lisp_point([1, 2, 3], "point") == "(list 1 2 3)"
    assert lisp_quoted('block"name', "block_name") == 'block\\"name'
    with pytest.raises(ValueError):
        lisp_quoted("bad\nname", "block_name")


def test_fillet_does_not_send_an_injected_handle(monkeypatch):
    ctrl = _controller()
    monkeypatch.setattr(ctrl, "_ensure_connected", lambda: None)
    acad = MagicMock()
    acad.Documents.Count = 1
    doc = MagicMock()
    acad.ActiveDocument = doc
    ctrl.acad = acad
    ctrl.doc = doc
    sent = []
    monkeypatch.setattr(ctrl, "run_lisp", _record_edit(doc, sent, "AcDbArc", 1))
    rejected = ctrl.fillet('ABC"); (command "ERASE")', "10", 1)
    assert rejected["success"] is False
    assert sent == []

    accepted = ctrl.fillet("ab", "10", 1.25)
    assert accepted["success"] is True
    assert sent
    assert '(handent "AB")' in sent[0]
    assert '(handent "10")' in sent[0]
    assert 'FILLETRAD" 1.25' in sent[0]
    assert "ERASE" not in sent[0]


def test_divide_escapes_block_names_before_send(monkeypatch):
    ctrl = _controller()
    monkeypatch.setattr(ctrl, "_ensure_connected", lambda: None)
    acad = MagicMock()
    acad.Documents.Count = 1
    doc = MagicMock()
    acad.ActiveDocument = doc
    ctrl.acad = acad
    ctrl.doc = doc
    sent = []
    monkeypatch.setattr(ctrl, "run_lisp", _record_edit(doc, sent, "AcDbBlockReference", 3))
    rejected = ctrl.divide("AA", 4, "bad\nname")
    assert rejected["success"] is False
    assert sent == []

    accepted = ctrl.divide("aa", 4, 'bolt"mark')
    assert accepted["success"] is True
    assert '(handent "AA")' in sent[0]
    assert 'bolt\\"mark' in sent[0]
