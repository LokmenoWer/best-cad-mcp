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


class DimStyle:
    """The ActiveX style has CopyFrom but exposes no dimension-variable properties."""

    __slots__ = ("Name", "Handle", "owner", "settings", "block_scale", "refuse_delete")

    def __init__(self, owner, name, settings):
        self.owner = owner
        self.Name = name
        self.Handle = f"D{len(owner.styles) + 1}"
        self.settings = settings.copy()
        self.block_scale = self.refuse_delete = False

    def CopyFrom(self, source):
        if isinstance(source, StyleDocument):
            self.settings = source.variables.copy()
            return
        assert isinstance(source, (DimStyle, Probe))
        if not self.block_scale or isinstance(source, DimStyle):
            self.settings = source.settings.copy()

    def Delete(self):
        if self.refuse_delete:
            raise RuntimeError("Style in use")
        self.owner.styles.remove(self)


class Probe:
    def __init__(self, owner):
        self.owner = owner
        self.Handle = f"C{len(owner.created) + 1}"
        self.StyleName = owner.active.Name
        owner.created.append(self)
        owner.probes.append(self)

    @property
    def StyleName(self):
        return self._name

    @StyleName.setter
    def StyleName(self, name):
        self._name = name
        self.settings = self.owner.Item(name).settings.copy()

    @property
    def TextHeight(self):
        return self.settings["DIMTXT"]

    @property
    def ArrowheadSize(self):
        return self.settings["DIMASZ"]

    @property
    def LinearScaleFactor(self):
        return self.settings["DIMLFAC"]

    @LinearScaleFactor.setter
    def LinearScaleFactor(self, value):
        self.settings["DIMLFAC"] = value

    def Update(self):
        pass

    def Delete(self):
        if self.owner.block_probe_cleanup:
            raise RuntimeError("Locked")
        self.owner.probes.remove(self)


class StyleDocument:
    def __init__(self):
        self.probes, self.created, self.styles, self.activations = [], [], [], []
        self.block_scale = self.block_probe_cleanup = self.refuse_delete = False
        self.variables = {"DIMLFAC": 8.0, "DIMTXT": 2.5}
        self.ActiveLayer = SimpleNamespace(Lock=False)
        self.DimStyles = self
        self.ModelSpace = SimpleNamespace(AddDimAligned=lambda *_: Probe(self))
        self.active = self.Add("Original")
        self.source = self.Add("Source")
        self.source.settings.update(DIMLFAC=2.0, DIMTXT=4.0)
        self.variables.update(DIMLFAC=1.75, DIMTXT=3.75)
        self.SetVariable = MagicMock(side_effect=AssertionError("Do not change document overrides"))

    @property
    def ActiveDimStyle(self):
        return self.active

    @ActiveDimStyle.setter
    def ActiveDimStyle(self, style):
        self.activations.append(style.Name)
        self.active = style
        self.variables = style.settings.copy()

    @property
    def Count(self):
        return len(self.styles)

    def GetVariable(self, name):
        return self.variables[name]

    def Item(self, key):
        if isinstance(key, int):
            return self.styles[key]
        return next(style for style in self.styles if style.Name == key)

    def Add(self, name):
        style = DimStyle(self, name, self.variables)
        style.block_scale = self.block_scale
        style.refuse_delete = self.refuse_delete
        self.styles.append(style)
        return style


@pytest.fixture
def styles(monkeypatch):
    monkeypatch.setattr("src.cad_controller.to_variant_point", lambda *point: point)
    doc = StyleDocument()
    return doc, controller_for(doc)


def test_copy_dimension_style_preserves_source_settings_and_current_overrides(styles):
    doc, ctrl = styles
    result = ctrl.copy_dim_style("source", "OneToTwo")
    assert result["success"], result
    assert result["style"]["linear_scale_factor"] is None
    assert doc.Item("OneToTwo").settings == {"DIMLFAC": 2.0, "DIMTXT": 4.0}
    assert doc.variables == {"DIMLFAC": 1.75, "DIMTXT": 3.75}
    assert not doc.activations and not doc.created
    doc.SetVariable.assert_not_called()


def test_explicit_document_source_verifies_overrides_without_reserving_style_names(styles):
    doc, ctrl = styles
    doc.Add("@document").settings["DIMTXT"] = 2.0
    doc.variables.update(DIMTXT=4.5, DIMASZ=4.3)
    assert ctrl.copy_dim_style("@document", "Named")["success"]
    assert doc.Item("Named").settings["DIMTXT"] == 2.0
    result = ctrl.copy_dim_style(new_name="Assembly", source="document", linear_scale_factor=2)
    assert result["success"] and result["style"]["text_height"] == 4.5 and result["style"]["arrow_size"] == 4.3
    assert doc.Item("Assembly").settings == {**doc.variables, "DIMLFAC": 2}
    assert not doc.activations and not doc.probes and doc.variables["DIMLFAC"] == 1.75
    assert not ctrl.copy_dim_style("Source", "Conflicting", source="document")["success"]
    assert doc.Count == 5


def test_document_style_mismatch_cleans_up_probe_and_destination(styles, monkeypatch):
    doc, ctrl = styles
    doc.variables["DIMASZ"] = 3.0
    monkeypatch.setattr(Probe, "TextHeight", property(lambda _: 999))
    result = ctrl.copy_dim_style(new_name="Broken", source="document")
    assert not result["success"] and "DIMTXT readback mismatch" in result["message"]
    assert not doc.probes and not doc.activations and doc.Count == 2


def test_copy_dimension_style_rejects_readback_mismatch(styles):
    doc, ctrl = styles
    doc.block_scale = True
    result = ctrl.copy_dim_style("Source", "Broken", linear_scale_factor=3)
    assert not result["success"] and "readback mismatch" in result["message"]
    assert len(doc.created) == 2 and not doc.probes
    assert doc.Count == 2 and not doc.activations
    assert doc.source.settings["DIMLFAC"] == 2.0


def test_listing_styles_never_creates_geometry_or_conflates_saved_and_effective_values(styles):
    doc, ctrl = styles
    actual, source = ctrl.get_dim_styles()
    assert actual["active"] and not source["active"]
    assert all(item["linear_scale_factor"] is None for item in (actual, source))
    assert "document_values_including_overrides" not in source
    assert actual["document_values_including_overrides"]["DIMLFAC"] == 1.75
    assert actual["document_values_including_overrides"]["DIMTXT"] == 3.75
    with patch.object(dimension_tools, "ctrl", ctrl):
        listing = dimension_tools.get_dimension_styles()
    assert "DIMLFAC=null" in listing and "including overrides" in listing
    assert not doc.activations and not doc.created and doc.Count == 2
    doc.SetVariable.assert_not_called()


def test_active_style_scale_change_preserves_target_text_height(styles):
    doc, ctrl = styles
    result = ctrl.set_current_dim_style("source", linear_scale_factor=3.0)
    assert result["success"], result
    assert doc.activations == ["Source"]
    assert doc.variables == {"DIMLFAC": 3.0, "DIMTXT": 4.0}
    assert doc.source.settings == doc.variables
    assert doc.Item("Original").settings == {"DIMLFAC": 8.0, "DIMTXT": 2.5}
    assert len(doc.created) == 2 and not doc.probes


@pytest.mark.parametrize(("new_name", "scale"), [
    ("SOURCE", 2), (" ", 2), ("Target", 0), ("Target", -1), ("Target", float("nan")), ("Target", float("inf")),
])
def test_copy_refuses_bad_scale_or_duplicate_before_writing(styles, new_name, scale):
    doc, ctrl = styles
    result = ctrl.copy_dim_style("Source", new_name, linear_scale_factor=scale)
    assert not result["success"]
    assert not doc.activations and not doc.created and doc.Count == 2
    assert doc.variables == {"DIMLFAC": 1.75, "DIMTXT": 3.75}


def test_copy_dim_style_refuses_a_locked_active_layer_and_removes_destination(styles):
    doc, ctrl = styles
    doc.ActiveLayer.Lock = True
    result = ctrl.copy_dim_style("Source", "Locked", linear_scale_factor=3)
    assert not result["success"] and "Unlock" in result["message"]
    assert not doc.activations and not doc.created and doc.Count == 2


def test_copy_dim_style_reports_both_cleanup_failures(styles):
    doc, ctrl = styles
    doc.block_probe_cleanup = doc.refuse_delete = True
    result = ctrl.copy_dim_style("Source", "Partial", linear_scale_factor=3)
    assert not result["success"]
    assert "temporary dimension C1" in result["message"]
    assert "newly created style Partial" in result["message"]
    assert not doc.activations and len(doc.probes) == 1 and doc.Count == 3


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


def test_copy_style_sets_scale_when_add_does_not_inherit_it(styles):
    doc, ctrl = styles
    result = ctrl.copy_dim_style("Source", "Scaled", linear_scale_factor=3.0)
    assert result["success"], result
    assert result["style"]["linear_scale_factor"] == 3.0
    assert result["style"]["linear_scale_factor_source"] == "dimension_readback"
    assert doc.Item("Scaled").settings == {"DIMLFAC": 3.0, "DIMTXT": 4.0}
    assert doc.variables == {"DIMLFAC": 1.75, "DIMTXT": 3.75}
    assert len(doc.created) == 2 and not doc.probes and not doc.activations
    doc.SetVariable.assert_not_called()
