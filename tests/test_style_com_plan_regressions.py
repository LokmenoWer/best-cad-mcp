import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from mcp import Client

from src import server
from src.cad_controller import CADController
from src.cad_tools import dimension_tools
from src.cad_understanding import plan as plan_module
from src.com_errors import classify_com_error


def controller_for(doc):
    acad = SimpleNamespace(Documents=SimpleNamespace(Count=1), ActiveDocument=doc)
    controller = object.__new__(CADController)
    controller.doc = doc
    controller.acad = acad
    controller._ensure_connected = lambda: None
    return controller


def test_copy_dimension_style_explicitly_restores_and_reads_back_dimlfac():
    source = SimpleNamespace(Name="Source", Handle="DS1", LinearScaleFactor=2.0)
    copied = MagicMock()
    copied.Name = "OneToTwo"
    copied.Handle = "DS2"
    copied.LinearScaleFactor = 1.0

    styles = MagicMock()
    styles.Item.side_effect = lambda name: {"Source": source, "OneToTwo": copied}[name]
    styles.Add.side_effect = lambda _name: setattr(copied, "LinearScaleFactor", 2.0) or copied
    doc = MagicMock()
    doc.DimStyles = styles

    result = controller_for(doc).copy_dim_style("Source", "OneToTwo")

    assert result["success"] is True
    assert result["style"]["linear_scale_factor"] == 2.0
    assert copied.LinearScaleFactor == 2.0
    doc.SetVariable.assert_called_once_with("DIMLFAC", 2.0)
    styles.Add.assert_called_once_with("OneToTwo")


def test_copy_dimension_style_rejects_readback_mismatch():
    source = SimpleNamespace(Name="Source", Handle="DS1", LinearScaleFactor=2.0)
    copied = MagicMock()
    copied.Name = "Broken"
    copied.Handle = "DS2"
    type(copied).LinearScaleFactor = property(lambda self: 1.0, lambda self, value: None)
    styles = MagicMock()
    styles.Item.side_effect = lambda name: source if name == "Source" else copied
    styles.Add.return_value = copied
    doc = MagicMock()
    doc.DimStyles = styles

    result = controller_for(doc).copy_dim_style("Source", "Broken")

    assert result["success"] is False
    assert "readback" in result["message"]


def test_new_dimension_returns_native_measurement_style_and_scale_readback():
    with patch.object(dimension_tools, "ctrl") as ctrl:
        ctrl.add_dimension_linear.return_value = {"handle": "DIM1"}
        ctrl.get_dimension_properties.return_value = {
            "success": True,
            "handle": "DIM1",
            "measurement": 50.0,
            "text_override": "",
            "style_name": "OneToTwo",
            "linear_scale_factor": 2.0,
        }

        result = dimension_tools.add_linear_dimension(0, 0, 25, 0, 12.5, 5)

    assert "ERROR" not in result
    assert "50" in result
    assert "OneToTwo" in result
    assert "linear_scale_factor" in result


def test_new_dimension_rejects_measurement_readback_mismatch():
    with patch.object(dimension_tools, "ctrl") as ctrl:
        ctrl.add_dimension_linear.return_value = {"handle": "DIM1"}
        ctrl.get_dimension_properties.return_value = {
            "success": True,
            "handle": "DIM1",
            "measurement": 25.0,
            "text_override": "",
            "style_name": "OneToTwo",
            "linear_scale_factor": 2.0,
        }

        result = dimension_tools.add_linear_dimension(0, 0, 25, 0, 12.5, 5)

    assert "ERROR" in result
    assert "readback mismatch" in result


def test_new_radial_dimension_returns_native_measurement_and_scale_readback():
    with patch.object(dimension_tools, "ctrl") as ctrl:
        ctrl.add_dimension_radial.return_value = {"handle": "RAD1"}
        ctrl.get_dimension_properties.return_value = {
            "success": True, "handle": "RAD1", "measurement": 50.0,
            "text_override": "", "style_name": "OneToTwo",
            "linear_scale_factor": 2.0,
        }

        result = dimension_tools.add_radial_dimension(0, 0, 25, 0)

    assert "ERROR" not in result
    assert "measurement" in result
    assert "50" in result
    assert "OneToTwo" in result
    assert "linear_scale_factor" in result


def test_new_diametric_dimension_rejects_native_measurement_mismatch():
    with patch.object(dimension_tools, "ctrl") as ctrl:
        ctrl.add_dimension_diametric.return_value = {"handle": "DIA1"}
        ctrl.get_dimension_properties.return_value = {
            "success": True, "handle": "DIA1", "measurement": 37.0,
            "text_override": "", "style_name": "OneToTwo",
            "linear_scale_factor": 2.0,
        }

        result = dimension_tools.add_diametric_dimension(-18.5, 0, 18.5, 0)

    assert "ERROR" in result
    assert "readback mismatch" in result
    assert "expected=74" in result


@pytest.mark.parametrize(
    ("error", "category", "retryable"),
    [
        (RuntimeError("-2147221021: operation unavailable"), "not_running", False),
        (RuntimeError("-2147418111: callee rejected the call"), "temporarily_busy", True),
        (RuntimeError("-2147418111: modal dialog is open"), "modal_dialog", False),
        (RuntimeError("license checkout failed"), "license", False),
        (RuntimeError("-2147024891: access denied"), "permission", False),
        (RuntimeError("ordinary step failure"), "step_error", False),
    ],
)
def test_com_error_classification(error, category, retryable):
    result = classify_com_error(error)

    assert result["category"] == category
    assert result["retryable"] is retryable


def busy_plan():
    return {
        "plan_id": "busy-retry",
        "steps": [{
            "step_id": "s1",
            "op": "draw_line",
            "args": {"start_x": 0, "start_y": 0, "end_x": 25, "end_y": 0},
        }],
    }


def test_plan_never_replays_a_write_after_an_ambiguous_busy_error(monkeypatch):
    calls = []
    sleeps = []

    def sometimes_busy(**_kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("-2147418111: call was rejected by callee")
        return "Created line handle: L1"

    monkeypatch.setattr(plan_module, "_tool_dispatch", lambda: {"draw_line": sometimes_busy})
    monkeypatch.setattr("time.sleep", sleeps.append)

    result = plan_module.execute_cad_plan(
        busy_plan(), allow_modify=True, transactional=False, validate_after_plan=False
    )

    assert result["ok"] is False
    assert len(calls) == 1
    assert sleeps == []
    assert result["data"]["com_retry"]["attempt_count"] == 1
    assert result["data"]["com_retry"]["retried"] is False
    assert result["data"]["com_error"]["category"] == "temporarily_busy"


def test_plan_does_not_retry_real_step_failure(monkeypatch):
    calls = []
    sleeps = []

    def failing(**_kwargs):
        calls.append(1)
        return {"ok": False, "message": "ordinary step failure"}

    monkeypatch.setattr(plan_module, "_tool_dispatch", lambda: {"draw_line": failing})
    monkeypatch.setattr("time.sleep", sleeps.append)

    result = plan_module.execute_cad_plan(
        busy_plan(), allow_modify=True, transactional=False, validate_after_plan=False
    )

    assert result["ok"] is False
    assert len(calls) == 1
    assert sleeps == []
    assert result["data"]["com_error"]["category"] == "step_error"


def test_native_mcp_marks_failed_plan_as_protocol_error():
    async def call():
        async with Client(server.mcp, mode="2026-07-28") as client:
            return await client.call_tool("execute_cad_plan", {
                "plan": busy_plan(),
                "allow_modify": False,
                "validate_after_plan": False,
            })

    result = asyncio.run(call())
    payload = result.structured_content["result"]

    assert result.is_error is True
    assert payload["ok"] is False
    assert "allow_modify" in payload["message"]


def test_copy_style_directly_sets_scale_when_add_does_not_inherit_it():
    source = SimpleNamespace(Name="Standard", Handle="DS1", LinearScaleFactor=2.0)

    class CopiedStyle:
        Name = "OneToTwo"
        Handle = "DS2"

        def __init__(self):
            self.scale = 1.0

        @property
        def LinearScaleFactor(self):
            return self.scale

        @LinearScaleFactor.setter
        def LinearScaleFactor(self, value):
            self.scale = float(value)

    copied = CopiedStyle()
    styles = MagicMock()
    styles.Item.side_effect = lambda name: source if name == "Standard" else copied
    styles.Add.return_value = copied
    doc = MagicMock()
    doc.DimStyles = styles

    result = controller_for(doc).copy_dim_style("Standard", "OneToTwo")

    assert result["success"] is True, result
    doc.SetVariable.assert_called_once_with("DIMLFAC", 2.0)
    assert result["style"]["linear_scale_factor"] == 2.0
