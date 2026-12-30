"""AutoCAD file operations, with isolated COM fakes and only temporary output."""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
import os
from pathlib import Path
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pypdf import PdfWriter

from scripts.check_files import _check_raster_landmarks, import_owned_dxf
from src import cad_controller, cad_export
from src.cad_controller import CADController
from src.cad_database import CADDatabase
from src.cad_tools import advanced_tools, drawing_tools, file_tools
from src.cad_understanding import view_grounding
from src.operation_result import failure_message

pytestmark = pytest.mark.usefixtures("image_workspace")


def _sample_pdf():
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


PDF = _sample_pdf()
WMF = b"\xd7\xcd\xc6\x9a" + bytes(64)
BMP = struct.pack("<2sIII IiiHHIIiiII", b"BM", 58, 0, 54, 40, 1, 1, 1, 32, 0, 4, 0, 0, 0, 0) + bytes(4)
VARS = {"BACKGROUNDPLOT": 3, "FILEDIA": 1, "CMDDIA": 1}
DEVICE = "DWG To PDF.pc3"


@pytest.fixture
def cad(monkeypatch):
    ctrl = object.__new__(CADController)
    ctrl._initialized = False
    ctrl.__init__()
    variables = VARS.copy()
    layout = SimpleNamespace(
        ConfigName="original.pc3",
        CanonicalMediaName="ISO_A4",
        RefreshPlotDeviceInfo=Mock(),
        ModelType=True,
    )
    doc = SimpleNamespace(
        Name="original.dwg",
        ActiveLayout=layout,
        GetVariable=variables.__getitem__,
        SetVariable=variables.__setitem__,
        variables=variables,
        Plot=Mock(),
        PlotConfigurations=Mock(),
        ModelSpace=SimpleNamespace(Count=1, Item=Mock(return_value=object())),
        SelectionSets=Mock(),
        Regen=Mock(),
        Export=Mock(),
        SaveAs=Mock(),
    )
    ctrl.doc = doc
    ctrl.acad = SimpleNamespace(ActiveDocument=doc, Documents=SimpleNamespace(Count=1))
    ctrl._get_active_autocad = Mock(side_effect=AssertionError("Offline fixture must not attach to AutoCAD"))
    ctrl._wait_quiescent = lambda **_: True
    monkeypatch.setattr(cad_controller.win32com.client, "VARIANT", lambda kind, values: values)
    monkeypatch.setattr(file_tools, "ctrl", ctrl)
    monkeypatch.setattr(advanced_tools, "ctrl", ctrl)
    return ctrl


def assert_restored(cad):
    assert cad.doc.ActiveLayout.ConfigName == "original.pc3"
    assert cad.doc.variables == VARS
    cad.doc.Plot.PlotToDevice.assert_not_called()
    cad.doc.Plot.DisplayPlotPreview.assert_not_called()


@pytest.mark.parametrize("ext", ["dwg", "dxf", "dwt", "pdf", "cmd", "png"])
def test_image_route_cannot_reach_saveas_or_unrelated_formats(cad, tmp_path, ext):
    path = tmp_path / f"source.{ext}"
    path.write_bytes(b"user data")
    assert failure_message(file_tools.export_image(str(path)))
    assert failure_message(file_tools.export_view_image(str(path)))
    cad.doc.Export.assert_not_called()
    cad.doc.SaveAs.assert_not_called()
    assert path.read_bytes() == b"user data"


def test_failed_export_view_never_claims_visual_evidence(cad, monkeypatch):
    cad.doc.Export.side_effect = RuntimeError("export refused")
    monkeypatch.setattr(cad, "zoom_extents", Mock(return_value={"success": False, "message": "zoom refused"}))
    monkeypatch.setattr(cad, "regen", Mock())
    assert "zoom refused" in failure_message(file_tools.export_view_image("view.wmf", zoom_extents_first=True))
    cad.regen.assert_not_called()
    cad.doc.Export.assert_not_called()


def test_bmp_uses_private_wmf_and_leaves_existing_wmf_and_selection_sets_intact(cad, tmp_path, monkeypatch):
    destination = tmp_path / "part.BMP"
    sidecar = destination.with_suffix(".wmf")
    sidecar.write_bytes(b"user wmf")

    def export(name, extension, selection):
        assert extension == "WMF"
        assert selection is cad.doc.SelectionSets.Add.return_value
        Path(name + ".wmf").write_bytes(WMF)

    def render(source, target):
        assert source.read_bytes() == WMF
        assert source.parent != destination.parent and source != sidecar
        assert target.suffix.lower() == ".bmp"
        target.write_bytes(BMP)

    cad.doc.Export.side_effect = export
    monkeypatch.setattr(cad_export, "render_metafile", render)
    assert not failure_message(file_tools.export_image(str(destination)))
    assert destination.read_bytes().startswith(b"BM")
    assert sidecar.read_bytes() == b"user wmf"
    cad.doc.SelectionSets.Item.assert_not_called()
    cad.doc.SelectionSets.Add.return_value.Delete.assert_called_once_with()
    assert set(tmp_path.iterdir()) == {sidecar, destination}


def test_windows_renderer_keeps_file_paths_out_of_script(monkeypatch, tmp_path):
    source = tmp_path / "odd ' $ (drawing).wmf"
    target = tmp_path / "odd ' $ (drawing).bmp"
    source.write_bytes(WMF)
    monkeypatch.setattr(cad_export.shutil, "which", lambda _: "powershell.exe")

    def run(cmd, **kwargs):
        script = base64.b64decode(cmd[-1]).decode("utf-16-le")
        assert "ImageFormat]::Bmp" in script and source.name not in script and target.name not in script
        assert kwargs["env"]["CAD_MCP_METAFILE"] == str(source.resolve())
        assert kwargs["env"]["CAD_MCP_RASTER"] == str(target.absolute())
        target.write_bytes(BMP)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cad_export.subprocess, "run", run)
    cad_export.render_metafile(source, target)
    assert target.read_bytes().startswith(b"BM")


def test_view_mapping_requires_actual_ink_at_all_six_control_points(monkeypatch):
    from contextlib import nullcontext

    image = pytest.importorskip("PIL.Image")
    ink = {(45, 65), (120, 45), (81, 25), (99, 25), (90, 34), (90, 16)}
    sampled = SimpleNamespace(width=140, height=100, load=lambda: None, getpixel=lambda xy: xy in ink)
    monkeypatch.setattr(image, "open", lambda _: nullcontext(sampled))
    transform = [[1, 0, 0], [0, -1, 100], [0, 0, 1]]
    assert _check_raster_landmarks("test.png", transform) == 0
    with pytest.raises(RuntimeError, match="No stroke"):
        _check_raster_landmarks("test.png", [[1, 0, -15], *transform[1:]])
    ink.remove((90, 16))
    with pytest.raises(RuntimeError, match="90, 84"):
        _check_raster_landmarks("test.png", transform)


@pytest.mark.parametrize("member", ["AutoCAD.Application.GetAcadState", "<unknown>.IsQuiescent"])
def test_busy_dispatch_can_temporarily_hide_only_the_required_idle_members(cad, monkeypatch, member):
    import time

    state = SimpleNamespace(IsQuiescent=True)
    cad.acad.GetAcadState = Mock(side_effect=[AttributeError(member), state])
    pause = Mock()
    monkeypatch.setattr(time, "sleep", pause)
    assert CADController._wait_quiescent(cad, timeout=2)
    assert cad.acad.GetAcadState.call_count == 2
    pause.assert_called_once()
    cad.acad.GetAcadState = Mock(side_effect=AttributeError("<unknown>.Unrelated"))
    assert not CADController._wait_quiescent(cad, timeout=2)
    cad.acad.GetAcadState.assert_called_once_with()
    pause.assert_called_once()


@pytest.mark.parametrize("error", [AttributeError("<unknown>.SummaryInfo"), RuntimeError("call was rejected")])
def test_snapshot_recovers_one_temporary_failure_on_the_same_drawing(cad, error):
    snapshot = {"full_name": "original.dwg", "entity_count": 1}
    cad._document_snapshot = Mock(side_effect=[error, snapshot])
    cad._wait_quiescent = Mock(return_value=True)
    assert cad.get_document_info() == snapshot
    assert cad._document_snapshot.call_count == 2
    cad._wait_quiescent.assert_called_once()
    cad.doc.Regen.assert_not_called()


@pytest.mark.parametrize("cause", ["unknown", "busy", "changed", "permanent"])
def test_snapshot_never_mistakes_an_unknown_member_or_different_drawing_for_recovery(cad, cause):
    member = "UnknownMember" if cause == "unknown" else "SummaryInfo"
    cad._document_snapshot = Mock(side_effect=AttributeError(f"<unknown>.{member}"))

    def idle(**_):
        if cause == "changed":
            cad.acad.ActiveDocument = SimpleNamespace(Name=cad.doc.Name)
        return cause != "busy"

    cad._wait_quiescent = Mock(side_effect=idle)
    message = cad.get_document_info()["error"]
    assert ("changed" if cause == "changed" else member) in message
    assert cad._document_snapshot.call_count == (2 if cause == "permanent" else 1)
    assert cad._wait_quiescent.call_count == (0 if cause == "unknown" else 1)


def test_view_export_waits_after_redraw_and_before_releasing_the_private_set(cad, tmp_path):
    events = []
    document = cad.doc
    cad._wait_quiescent = lambda **_: events.append("idle") or True
    document.Regen.side_effect = lambda scope: events.append(("regen", scope))
    document.ModelSpace.Item.side_effect = lambda index: events.append("read") or object()
    selection = document.SelectionSets.Add.return_value
    selection.Delete.side_effect = lambda: events.append("release")

    def export(name, extension, selected):
        assert selected is selection and extension == "WMF"
        events.append("export")
        Path(name + ".wmf").write_bytes(WMF)

    document.Export.side_effect = export
    target = tmp_path / "one.wmf"
    assert not failure_message(file_tools.export_view_image(str(target)))
    assert target.read_bytes() == WMF
    assert events == [("regen", 1), "idle", "read", "export", "idle", "release"]
    document.Export.assert_called_once()
    selection.Delete.assert_called_once()


@pytest.mark.parametrize("cause", ["busy", "switch"])
def test_cannot_collect_a_view_during_regen_or_after_a_switch(cad, tmp_path, cause):
    def ready(**kwargs):
        if cause == "switch":
            cad.acad.ActiveDocument = SimpleNamespace(Name="other.dwg")
            return True
        return False

    cad._wait_quiescent = ready
    target = tmp_path / "existing.wmf"
    target.write_bytes(b"keep")
    assert failure_message(file_tools.export_view_image(str(target)))
    assert target.read_bytes() == b"keep"
    cad.doc.Export.assert_not_called()
    cad.doc.SelectionSets.Add.assert_not_called()


@pytest.mark.parametrize("fmt", ["DXF", "WMF", "BMP"])
def test_selection_export_failure_preserves_destination_and_releases_only_own_set(cad, tmp_path, fmt):
    destination = tmp_path / f"existing.{fmt.lower()}"
    destination.write_bytes(b"keep")
    cad.doc.Export.side_effect = RuntimeError("refused")
    result = cad.export_drawing(str(destination), fmt)
    assert "refused" in failure_message(result)
    cad.doc.SelectionSets.Item.assert_not_called()
    cad.doc.SelectionSets.Add.return_value.Delete.assert_called_once_with()
    assert destination.read_bytes() == b"keep"
    assert list(tmp_path.iterdir()) == [destination]


@pytest.mark.parametrize("ext, data", [("dxf", b"0\nSECTION\n"), ("bmp", BMP[:-1])])
def test_partial_export_never_replaces_the_previous_file(ext, data, tmp_path):
    path = tmp_path / f"part.{ext}"
    path.write_bytes(b"previous")
    with pytest.raises(RuntimeError):
        with cad_export.staged_output(path) as stage:
            stage.write_bytes(data)
    assert path.read_bytes() == b"previous"


def test_existing_dwg_never_unlinked_by_mapping_failure(monkeypatch, tmp_path):
    target = tmp_path / "keep.dwg"
    previous = tmp_path / "keep_mapping.json"
    target.write_bytes(b"user drawing")
    previous.write_bytes(b"previous mapping")
    db = CADDatabase(str(tmp_path / "view.db"))
    monkeypatch.setattr(file_tools, "ctrl", SimpleNamespace(has_document=True))
    monkeypatch.setattr(view_grounding, "create_overlay_artifact", Mock(side_effect=AssertionError("stale overlay")))
    result = view_grounding.export_view_image_with_mapping(filepath=str(target), database=db)
    assert not result["ok"]
    assert result["data"]["snapshot"]["visual_evidence_generated"] is False
    assert target.read_bytes() == b"user drawing"
    assert previous.read_bytes() == b"previous mapping"


def test_failed_wmf_conversion_never_reuses_previous_png(tmp_path, monkeypatch):
    wmf, png = tmp_path / "view.wmf", tmp_path / "view.png"
    wmf.write_bytes(WMF)
    png.write_bytes(b"previous")
    monkeypatch.setattr(view_grounding, "_convert_wmf_to_png", lambda path: None)
    assert view_grounding._try_convert_wmf_to_raster(wmf) is None
    assert png.read_bytes() == b"previous"


@pytest.mark.parametrize("operation", ["pdf", "dwf", "plot"])
def test_driver_ignoring_config_name_never_receives_a_file_plot(cad, tmp_path, operation):
    class Unchanged:
        @property
        def ConfigName(self):
            return "original.pc3"

        @ConfigName.setter
        def ConfigName(self, value):
            pass

        def RefreshPlotDeviceInfo(self):
            pass

    cad.doc.ActiveLayout = Unchanged()
    target = tmp_path / ("plot.dwf" if operation == "dwf" else "plot.pdf")
    target.write_bytes(b"existing")
    if operation == "plot":
        result = cad.plot_to_file(str(target), DEVICE)
    else:
        result = cad.export_drawing(str(target), operation.upper())
    assert failure_message(result)
    cad.doc.Plot.PlotToFile.assert_not_called()
    assert target.read_bytes() == b"existing"
    assert_restored(cad)


def test_failed_background_plot_setting_refuses_dispatch(cad, tmp_path):
    cad.doc.SetVariable = lambda *_: None
    result = cad.plot_to_file(str(tmp_path / "plot.pdf"), DEVICE)
    assert "foreground" in failure_message(result)
    cad.doc.Plot.PlotToFile.assert_not_called()
    assert_restored(cad)


def test_dialog_state_belongs_to_the_document_that_was_captured(cad):
    original = cad.doc
    snapshot = cad._set_file_dialog_vars(0)
    assert snapshot == {"FILEDIA": 1, "CMDDIA": 1}
    cad.doc = cad.acad.ActiveDocument = Mock()
    assert not cad._restore_vars(snapshot)
    cad.doc.SetVariable.assert_not_called()
    assert original.variables == VARS


def test_already_suppressed_dialogs_need_no_writes(cad):
    cad.doc.variables.update(FILEDIA=0, CMDDIA=0)
    cad.doc.SetVariable = Mock()
    snapshot = cad._set_file_dialog_vars(0)
    assert snapshot == {"FILEDIA": 0, "CMDDIA": 0}
    assert not cad._restore_vars(snapshot)
    cad.doc.SetVariable.assert_not_called()


@pytest.mark.parametrize("failure", ["busy_before_restore", "busy_after_restore", "busy_during_readback"])
def test_busy_dialog_restore_rechecks_state_without_repeating_save(cad, tmp_path, monkeypatch, failure):
    doc = cad.doc
    target = tmp_path / "temporary.dwg"
    doc.FullName = str(target)
    doc.Saved = True
    doc.SaveAs.side_effect = lambda path: Path(path).write_bytes(b"DWG")
    cad._prepare_application_for_file_operation = Mock()
    monkeypatch.setattr(cad_controller.time, "sleep", Mock())
    busy = RuntimeError(-2147418111, "rejected by callee")
    writes = []

    def get(name):
        if name == "FILEDIA" and doc.SaveAs.called and not get.refused:
            if failure == "busy_before_restore" or (failure == "busy_during_readback" and writes):
                get.refused = True
                raise busy
        return doc.variables[name]

    def set_value(name, value):
        doc.variables[name] = value
        if doc.SaveAs.called:
            writes.append(name)
            if name == "FILEDIA" and failure == "busy_after_restore":
                raise busy

    get.refused = False
    doc.GetVariable = get
    doc.SetVariable = set_value
    result = cad.save_drawing(str(target))
    assert result["success"]
    doc.SaveAs.assert_called_once_with(str(target))
    cad_controller.time.sleep.assert_called_once()
    assert writes == ["FILEDIA", "CMDDIA"]
    assert_restored(cad)


def test_persistent_busy_dialog_read_does_not_guess_or_skip_remaining_settings(cad, monkeypatch):
    snapshot = cad._set_file_dialog_vars(0)
    monkeypatch.setattr(cad_controller.time, "sleep", Mock())
    calls = []

    def get(name):
        calls.append(name)
        if name == "FILEDIA":
            raise RuntimeError(-2147418111, "rejected by callee")
        return cad.doc.variables[name]

    cad.doc.GetVariable = get
    errors = cad._restore_vars(snapshot)
    assert len(errors) == 1 and errors[0].startswith("FILEDIA:")
    assert calls.count("FILEDIA") == 2
    assert cad.doc.variables == {**VARS, "FILEDIA": 0}


@pytest.mark.parametrize("operation", ["save", "open"])
def test_restore_failure_after_successful_file_call_reports_partial_result_without_retry(cad, tmp_path, operation):
    original = cad.doc
    target = tmp_path / "file.dwg"
    cad._prepare_application_for_file_operation = Mock()

    def set_variable(name, value):
        if name == "FILEDIA" and value == 1:
            raise RuntimeError("restore refused")
        original.variables[name] = value

    original.SetVariable = set_variable
    if operation == "open":
        switched = Mock()
        cad.acad.Documents.Open = Mock()

        def confirm(path):
            cad.doc = cad.acad.ActiveDocument = switched
            return Path(path).name

        cad._confirm_open_document = confirm
        result = cad.open_drawing(str(target))
        cad.acad.Documents.Open.assert_called_once_with(str(target))
        switched.SetVariable.assert_not_called()
    else:
        original.FullName = str(target)
        original.Saved = True
        original.SaveAs.side_effect = lambda path: Path(path).write_bytes(b"DWG")
        result = cad.save_drawing(str(target))
        original.SaveAs.assert_called_once_with(str(target))
    assert result["success"] is False and result["operation_succeeded"] is True
    assert result["restoration_errors"] == ["FILEDIA: restore refused"]
    assert "Inspect before retrying" in failure_message(result)
    assert original.variables["CMDDIA"] == 1


@pytest.mark.parametrize("failure", ["timeout", "wrong_file", "dirty", "absent", "empty", "switched", "busy"])
def test_unconfirmed_save_never_repeats_or_publishes_target(cad, tmp_path, monkeypatch, failure):
    original = cad.doc
    original.FullName = str(tmp_path / "original.dwg")
    target = tmp_path / "output.dwg"
    cad._prepare_application_for_file_operation = Mock()
    cad._wait_quiescent = Mock(side_effect=[True, failure != "timeout"])
    monkeypatch.setattr(drawing_tools, "ctrl", cad)
    activate = Mock()
    monkeypatch.setattr(drawing_tools, "_activate_db_drawing", activate)
    monkeypatch.setattr(cad_controller.time, "sleep", lambda _: None)

    def save_as(path):
        if failure != "wrong_file":
            original.FullName = path
        if failure != "absent":
            Path(path).write_bytes(b"" if failure == "empty" else b"DWG")
        original.Saved = failure != "dirty"
        if failure == "switched":
            cad.acad.ActiveDocument = SimpleNamespace(FullName=path, Saved=True)
        if failure == "busy":
            # Reject the active drawing readback, leaving the original document
            # available to restore its dialog settings.
            monkeypatch.setattr(cad_controller, "same_document", Mock(side_effect=RuntimeError("application is busy")))

    original.SaveAs.side_effect = save_as
    result = drawing_tools.save_drawing(str(target))
    assert "Save unconfirmed" in result and "before retrying" in result
    original.SaveAs.assert_called_once_with(str(target))
    activate.assert_not_called()
    assert original.variables == VARS


def test_in_place_save_requires_a_real_filename_then_checks_saved_state(cad, tmp_path):
    cad._prepare_application_for_file_operation = Mock()
    cad.doc.FullName = ""
    cad.doc.Save = Mock()
    assert not cad.save_drawing()["success"]
    cad.doc.Save.assert_not_called()
    original = tmp_path / "original.dwg"
    original.write_bytes(b"DWG")
    cad.doc.FullName = str(original)
    cad.doc.Saved = False
    assert "unsaved changes" in cad.save_drawing()["message"]
    cad.doc.Save.assert_called_once_with()
    cad.doc.Saved = True
    result = cad.save_drawing()
    assert result["success"] and result["name"] == original.name
    cad.doc.SaveAs.assert_not_called()


def test_dwg_export_uses_the_same_save_verification(cad, tmp_path):
    cad._prepare_application_for_file_operation = Mock()
    target = tmp_path / "draft.dwg"
    cad.doc.Saved = True
    cad.doc.FullName = str(target)
    result = cad.export_drawing(str(target.with_suffix("")), "DWG")
    assert not result["success"] and "Missing or empty" in result["message"]
    cad.doc.SaveAs.assert_called_once_with(str(target))


def test_plot_detects_changed_document_without_writing_to_the_new_one(cad, tmp_path):
    target = tmp_path / "plot.pdf"
    target.write_bytes(b"previous")
    original, switched = cad.doc, Mock()

    def plot(path):
        Path(path).write_bytes(PDF)
        cad.acad.ActiveDocument = cad.doc = switched
        return True

    original.Plot.PlotToFile.side_effect = plot
    assert "Active document changed" in failure_message(cad.plot_to_file(str(target), DEVICE))
    assert original.variables == VARS
    assert original.ActiveLayout.ConfigName == "original.pc3"
    switched.SetVariable.assert_not_called()
    switched.Plot.PlotToFile.assert_not_called()
    assert target.read_bytes() == b"previous"


@pytest.mark.parametrize("kind", ["dropped", "exception"])
@pytest.mark.parametrize("operation", ["plot", "pdf", "dwf"])
def test_restore_failure_reports_all_fields_and_prevents_replacement(cad, tmp_path, monkeypatch, kind, operation):
    target = tmp_path / ("output.dwf" if operation == "dwf" else "output.pdf")
    target.write_bytes(b"last valid output")

    def set_variable(name, value):
        if name in {"FILEDIA", "BACKGROUNDPLOT"} and value:
            if kind == "exception":
                raise RuntimeError("could not restore")
            return
        cad.doc.variables[name] = value

    def plot(path, *_):
        Path(path).write_bytes(b"(DWF V06.00)" if operation == "dwf" else PDF)
        return True

    cad.doc.SetVariable = set_variable
    cad.doc.Plot.PlotToFile.side_effect = plot
    monkeypatch.setattr(cad_controller, "validate_pdf_export", lambda *a, **kw: {"ok": True})
    result = (
        cad.plot_to_file(str(target), DEVICE) if operation == "plot" else cad.export_drawing(str(target), operation)
    )
    error = failure_message(result)
    assert "FILEDIA" in error and "BACKGROUNDPLOT" in error
    assert cad.doc.variables["CMDDIA"] == 1
    assert cad.doc.ActiveLayout.ConfigName == "original.pc3"
    assert target.read_bytes() == b"last valid output"
    cad.doc.Plot.PlotToFile.assert_called_once()


def test_layout_restore_ignored_by_driver_is_not_reported_as_a_success(cad, tmp_path):
    class Layout:
        ConfigName = "original.pc3"
        use_new_media = False

        @property
        def CanonicalMediaName(self):
            return "other" if self.use_new_media else "original"

        @CanonicalMediaName.setter
        def CanonicalMediaName(self, value):
            pass

        def RefreshPlotDeviceInfo(self):
            pass

    layout = cad.doc.ActiveLayout = Layout()
    target = tmp_path / "plot.pdf"

    def plot(path):
        layout.use_new_media = True
        Path(path).write_bytes(PDF)
        return True

    cad.doc.Plot.PlotToFile.side_effect = plot
    assert "CanonicalMediaName" in failure_message(cad.plot_to_file(str(target), DEVICE))
    assert not target.exists()
    assert_restored(cad)


@pytest.mark.parametrize(
    ("unconfigured", "paper"), [("无", "ISO_A3"), ("None", "ISO_A3"), ("", "ISO_A3"), ("original.pc3", "")]
)
def test_localized_or_empty_media_layout_restored_by_native_copy(cad, tmp_path, unconfigured, paper):
    class Setup:
        ModelType = True
        PlotType = 0
        UseStandardScale = True

        def __init__(self):
            self._name = unconfigured
            self._paper = paper
            self.Delete = Mock()

        @property
        def ConfigName(self):
            return self._name

        @ConfigName.setter
        def ConfigName(self, name):
            assert name != unconfigured, "The empty device is not settable."
            self._name, self._paper = name, "ANSI_A"

        @property
        def CanonicalMediaName(self):
            return self._paper

        def RefreshPlotDeviceInfo(self):
            pass

        def CopyFrom(self, source):
            self._name = source.ConfigName
            self._paper = source.CanonicalMediaName

    layout = cad.doc.ActiveLayout = Setup()
    backup = cad.doc.PlotConfigurations.Add.return_value = Setup()
    cad.doc.Plot.PlotToFile.side_effect = lambda path: Path(path).write_bytes(PDF) > 0
    result = cad.plot_to_file(str(tmp_path / "plot.pdf"), DEVICE)
    assert result["success"], result
    assert (layout.ConfigName, layout.CanonicalMediaName) == (unconfigured, paper)
    cad.doc.PlotConfigurations.Add.assert_called_once()
    assert cad.doc.PlotConfigurations.Add.call_args.args[1] is True
    backup.Delete.assert_called_once_with()
    assert cad.doc.variables == VARS


@pytest.mark.parametrize(
    ("accepted", "data"),
    [(False, PDF), (True, None), (True, b""), (True, b"wrong format"), (True, b"%PDF-1.7\npartial")],
)
def test_file_plot_never_accepts_false_or_incomplete_output(cad, tmp_path, accepted, data):
    target = tmp_path / "plot.pdf"
    target.write_bytes(b"previous")

    def plot(path):
        assert cad.doc.ActiveLayout.ConfigName == DEVICE
        assert not any(cad.doc.variables.values())
        if data is not None:
            Path(path).write_bytes(data)
        return accepted

    cad.doc.Plot.PlotToFile.side_effect = plot
    assert failure_message(advanced_tools.plot_to_file(str(target), DEVICE))
    assert target.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [target]
    cad.doc.Plot.PlotToFile.assert_called_once()
    assert_restored(cad)


def test_plot_retries_only_file_publication_when_windows_temporarily_locks_output(cad, tmp_path, monkeypatch):
    target = tmp_path / "plot.pdf"
    target.write_bytes(b"previous")
    cad.doc.Plot.PlotToFile.side_effect = lambda path: Path(path).write_bytes(PDF) > 0
    real_replace = Path.replace
    attempts = []

    def locked(path, destination):
        attempts.append(path)
        if len(attempts) < 3:
            assert target.read_bytes() == b"previous"
            exc = PermissionError("Windows driver is releasing the file")
            exc.winerror = 32
            raise exc
        return real_replace(path, destination)

    monkeypatch.setattr(Path, "replace", locked)
    monkeypatch.setattr(cad_export.time, "sleep", lambda _: None)
    result = cad.plot_to_file(str(target), DEVICE)
    assert result["success"] and target.read_bytes() == PDF
    assert len(attempts) == 3
    cad.doc.Plot.PlotToFile.assert_called_once()
    assert_restored(cad)


@pytest.mark.skipif(os.name != "nt", reason="Real Windows sharing semantics")
def test_reader_holding_a_completed_pdf_gets_a_copy_and_exact_retained_path(cad, tmp_path, monkeypatch):
    target = tmp_path / "published.pdf"
    target.write_bytes(b"previous version")
    readers = []

    def plot(path):
        source = Path(path)
        source.write_bytes(PDF)
        readers.append(source.open("rb"))
        return True

    cad.doc.Plot.PlotToFile.side_effect = plot
    monkeypatch.setattr(cad_export.time, "sleep", lambda _: None)
    try:
        result = cad.plot_to_file(str(target), DEVICE)
        assert result["success"] and target.read_bytes() == PDF
        assert result["retained_files"] == [readers[0].name]
        assert readers[0].name in result["message"]
        assert readers[0].read() == PDF
        cad.doc.Plot.PlotToFile.assert_called_once()
        assert_restored(cad)
    finally:
        for reader in readers:
            reader.close()


def test_locked_destination_rejects_publication_without_damage_or_redispatch(cad, tmp_path, monkeypatch):
    target = tmp_path / "protected.pdf"
    target.write_bytes(b"user data")
    cad.doc.Plot.PlotToFile.side_effect = lambda path: Path(path).write_bytes(PDF) > 0

    def locked(path, destination):
        exc = PermissionError("destination busy")
        exc.winerror = 32
        raise exc

    monkeypatch.setattr(Path, "replace", locked)
    monkeypatch.setattr(cad_export.time, "sleep", lambda _: None)
    assert "destination busy" in failure_message(cad.plot_to_file(str(target), DEVICE))
    assert target.read_bytes() == b"user data"
    cad.doc.Plot.PlotToFile.assert_called_once()
    assert_restored(cad)


def test_plot_to_file_respects_absolute_pc3_and_driver_generated_extensions(cad, tmp_path):
    config = tmp_path / "configured.pc3"
    config.write_bytes(b"mock")

    def plot(path, plotter):
        assert Path(plotter) == config
        assert cad.doc.ActiveLayout.ConfigName == "original.pc3"
        Path(path + ".plt").write_bytes(b"HP-GL plot")
        return True

    cad.doc.Plot.PlotToFile.side_effect = plot
    result = cad.plot_to_file(str(tmp_path / "plot"), str(config))
    assert result["success"] and result["files"] == [str(tmp_path / "plot.plt")]
    assert_restored(cad)


def test_plot_to_file_keeps_layout_outputs_and_rejects_existing_generated_names(cad, tmp_path):
    def plot(path):
        for layout in ("Layout1", "Layout2"):
            Path(path).with_name("original-" + layout + ".pdf").write_bytes(PDF)
        return True

    cad.doc.Plot.PlotToFile.side_effect = plot
    result = cad.plot_to_file(str(tmp_path / "plot.pdf"), DEVICE)
    assert result["success"] and set(map(Path, result["files"])) == set(tmp_path.glob("*.pdf"))
    assert len(result["files"]) == 2
    protected = tmp_path / "original-Layout2.pdf"
    protected.write_bytes(b"previous")
    assert not cad.plot_to_file(str(tmp_path / "plot.pdf"), DEVICE)["success"]
    assert protected.read_bytes() == b"previous"
    cad.doc.Plot.SetLayoutsToPlot.assert_not_called()
    assert_restored(cad)


def test_pdf_validation_failure_does_not_replace_last_good_pdf(cad, tmp_path, monkeypatch):
    target = tmp_path / "drawing.pdf"
    target.write_bytes(b"last good version")
    cad.doc.Plot.PlotToFile.side_effect = lambda path, *_: Path(path).write_bytes(PDF) > 0
    monkeypatch.setattr(cad_controller, "validate_pdf_export", lambda *a, **kw: {"ok": False, "errors": ["clipped"]})
    result = cad.export_drawing(str(target), "PDF")
    assert not result["success"] and result["validation"]["errors"] == ["clipped"]
    assert target.read_bytes() == b"last good version"
    cad.doc.Plot.PlotToFile.assert_called_once()
    assert_restored(cad)


def test_plot_configuration_failure_never_returns_partial_success(cad):
    first = SimpleNamespace(
        Name="A",
        ConfigName=DEVICE,
        CanonicalMediaName="A3",
        PlotType=1,
        StyleSheet="one.ctb",
        CenterPlot=False,
        PlotRotation=0,
    )
    cad.doc.PlotConfigurations.Count = 2
    cad.doc.PlotConfigurations.Item.side_effect = [first, RuntimeError("readback refused")]
    assert "readback refused" in failure_message(advanced_tools.get_plot_configurations())


@pytest.mark.parametrize("tool", ["get_plot_devices", "get_plot_style_tables", "get_plot_configurations"])
def test_disconnected_plot_queries_propagate_receipt(cad, tool):
    cad.acad.Documents.Count = 0
    assert failure_message(getattr(advanced_tools, tool)())


@pytest.fixture
def plotter(cad):
    layout = cad.doc.ActiveLayout
    layout.Name = "Model"
    layout.GetPlotDeviceNames = Mock(
        return_value=[
            "无",
            "original.pc3",
            "Default Windows System Printer.pc3",
            DEVICE,
            "Selected printer",
        ]
    )
    return cad


@pytest.mark.parametrize("layout", ["", " ", "Layout1", "model", 1, ["Model"]])
def test_file_plot_refuses_a_different_layout_before_changing_any_settings(plotter, tmp_path, layout):
    target = tmp_path / "previous.pdf"
    target.write_bytes(b"existing")
    doc = plotter.doc
    doc.SetVariable = Mock()
    result = advanced_tools.plot_to_file(str(target), DEVICE, layout_name=layout)
    assert "layout_name" in failure_message(result)
    assert target.read_bytes() == b"existing"
    doc.SetVariable.assert_not_called()
    doc.Plot.SetLayoutsToPlot.assert_not_called()
    doc.Plot.PlotToFile.assert_not_called()
    assert_restored(plotter)


@pytest.mark.parametrize("config", ["", DEVICE, "absolute"])
def test_single_layout_uses_one_bstr_array_and_only_the_file_route(plotter, tmp_path, monkeypatch, config):
    target = tmp_path / "plot.pdf"
    doc = plotter.doc
    doc.ActiveLayout.Name = "成品 01"
    variant = Mock(side_effect=lambda kind, values: values)
    monkeypatch.setattr(cad_controller.win32com.client, "VARIANT", variant)
    if config == "absolute":
        file = tmp_path / DEVICE
        file.write_bytes(b"test")
        config = str(file)

    def write(path, *args):
        doc.Plot.SetLayoutsToPlot.assert_called_once_with(["成品 01"])
        variant.assert_any_call(cad_controller.pythoncom.VT_ARRAY | cad_controller.pythoncom.VT_BSTR, ["成品 01"])
        assert args == ((config,) if os.path.isabs(config) else ())
        assert doc.ActiveLayout.ConfigName == (DEVICE if config == DEVICE else "original.pc3")
        Path(path).write_bytes(PDF)
        return True

    doc.Plot.PlotToFile.side_effect = write
    assert not failure_message(advanced_tools.plot_to_file(str(target), config, "成品 01"))
    assert target.read_bytes() == PDF
    doc.Plot.PlotToFile.assert_called_once()
    assert_restored(plotter)


@pytest.mark.parametrize("outputs", [("original-Other.pdf",), ("original-Model.pdf", "original-Other.pdf")])
def test_explicit_layout_refuses_unexpected_driver_outputs_before_publication(plotter, tmp_path, outputs):
    def plot(path):
        for name in outputs:
            Path(path).with_name(name).write_bytes(PDF)
        return True

    plotter.doc.Plot.PlotToFile.side_effect = plot
    result = plotter.plot_to_file(str(tmp_path / "plot.pdf"), DEVICE, layout_name="Model")
    assert "unexpected layout" in failure_message(result)
    assert not list(tmp_path.iterdir())
    assert_restored(plotter)


def test_explicit_layout_accepts_single_matching_driver_generated_name(plotter, tmp_path):
    def plot(path):
        Path(path).with_name("original-Model.pdf").write_bytes(PDF)
        return True

    plotter.doc.Plot.PlotToFile.side_effect = plot
    result = plotter.plot_to_file(str(tmp_path / "plot.pdf"), DEVICE, layout_name="Model")
    generated = tmp_path / "original-Model.pdf"
    assert result["success"] and result["files"] == [str(generated)] and generated.read_bytes() == PDF
    assert_restored(plotter)


@pytest.mark.parametrize("change", ["false", "error", "layout", "renamed", "document", "device"])
@pytest.mark.parametrize("destination", ["file", "device"])
def test_plot_destination_changes_and_rejected_layout_selection_never_dispatch(plotter, tmp_path, change, destination):
    doc = plotter.doc
    target = tmp_path / "test.pdf"
    original = doc.ActiveLayout

    def select(names):
        assert names == ["Model"]
        if change == "false":
            return False
        if change == "error":
            raise RuntimeError("Selection failed")
        if change == "layout":
            doc.ActiveLayout = SimpleNamespace(Name="Model", ConfigName=DEVICE)
        if change == "renamed":
            original.Name = "other"
        if change == "document":
            plotter.acad.ActiveDocument = SimpleNamespace(Name=doc.Name)
        if change == "device":
            original.ConfigName = "unrequested"

    doc.Plot.SetLayoutsToPlot.side_effect = select
    if destination == "file":
        result = advanced_tools.plot_to_file(str(target), DEVICE, layout_name="Model")
    else:
        result = advanced_tools.plot_to_device(DEVICE)
    assert failure_message(result) and not target.exists()
    doc.Plot.SetLayoutsToPlot.assert_called_once()
    doc.Plot.PlotToFile.assert_not_called()
    doc.Plot.PlotToDevice.assert_not_called()
    assert original.ConfigName == "original.pc3"


def test_low_level_plot_configuration_uses_string_array_without_dispatch(plotter, monkeypatch):
    variant = Mock(side_effect=lambda kind, values: values)
    monkeypatch.setattr(cad_controller.win32com.client, "VARIANT", variant)
    names = ["Model", "图纸 02"]
    assert plotter.set_plot_configs(names)["success"]
    variant.assert_called_once_with(cad_controller.pythoncom.VT_ARRAY | cad_controller.pythoncom.VT_BSTR, names)
    assert not plotter.set_plot_configs(["Model", ""])["success"]
    plotter.doc.Plot.SetLayoutsToPlot.assert_called_once_with(names)
    plotter.doc.Plot.PlotToFile.assert_not_called()
    assert_restored(plotter)


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"plot_config": " "},
        {"plot_config": DEVICE, "use_current_device": True},
        {"use_current_device": 1},
        {"plot_config": "printer\0"},
        {"plot_config": None},
    ],
)
def test_ambiguous_or_missing_device_opt_in_refused_even_without_com(cad, kwargs):
    cad._ensure_connected = Mock(side_effect=AssertionError("Unexpected COM access"))
    assert failure_message(advanced_tools.plot_to_device(**kwargs))
    cad._ensure_connected.assert_not_called()


@pytest.mark.parametrize("config", ["Missing.pc3", "None", "无", "Default Windows System Printer.pc3"])
def test_missing_or_default_device_has_no_fallback_or_configuration_writes(plotter, config):
    doc = plotter.doc
    doc.SetVariable = Mock()
    assert failure_message(advanced_tools.plot_to_device(config))
    assert_restored(plotter)
    doc.SetVariable.assert_not_called()
    doc.Plot.SetLayoutsToPlot.assert_not_called()
    doc.PlotConfigurations.Add.assert_not_called()


def test_devices_with_ambiguous_case_are_never_selected(plotter):
    plotter.doc.ActiveLayout.GetPlotDeviceNames.return_value = [DEVICE, DEVICE.upper()]
    assert failure_message(advanced_tools.plot_to_device(DEVICE))
    assert_restored(plotter)


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"plot_config": DEVICE.lower()}, DEVICE),
        ({"use_current_device": True}, "original.pc3"),
        ({"plot_config": "Selected printer"}, "Selected printer"),
    ],
)
def test_explicit_device_checked_then_submitted_once_for_only_the_current_layout(plotter, args, expected):
    doc = plotter.doc

    def accept():
        assert doc.ActiveLayout.ConfigName == expected
        assert doc.variables["BACKGROUNDPLOT"] == 0
        doc.Plot.SetLayoutsToPlot.assert_called_once_with(["Model"])
        return True

    doc.Plot.PlotToDevice.side_effect = accept
    receipt = advanced_tools.plot_to_device(**args)
    assert not failure_message(receipt) and expected in receipt
    doc.Plot.PlotToDevice.assert_called_once_with()
    doc.Plot.PlotToFile.assert_not_called()
    assert doc.variables == VARS and doc.ActiveLayout.ConfigName == "original.pc3"


@pytest.mark.parametrize("receipt", [False, 0, None, "True", RuntimeError("call interrupted")])
def test_unconfirmed_or_failed_device_job_is_never_retried(plotter, receipt):
    send = plotter.doc.Plot.PlotToDevice
    if isinstance(receipt, Exception):
        send.side_effect = receipt
    else:
        send.return_value = receipt
    result = plotter.plot_to_device(DEVICE)
    assert failure_message(result) and result["dispatch_attempted"]
    send.assert_called_once_with()
    assert plotter.doc.variables == VARS
    assert plotter.doc.ActiveLayout.ConfigName == "original.pc3"


def test_device_accepted_but_settings_not_restored_requires_queue_inspection(plotter):
    plotter.doc.Plot.PlotToDevice.return_value = True
    plotter._restore_vars = Mock(return_value=["FILEDIA"])
    result = plotter.plot_to_device(DEVICE)
    assert "Inspect the plot queue" in failure_message(result)
    assert result["accepted"] is True
    plotter.doc.Plot.PlotToDevice.assert_called_once_with()


def test_device_disappearing_before_submit_never_receives_a_job(plotter):
    plotter.doc.ActiveLayout.GetPlotDeviceNames.side_effect = [[DEVICE], ["other"]]
    assert failure_message(advanced_tools.plot_to_device(DEVICE))
    assert_restored(plotter)


def test_native_layout_switch_before_submit_prevents_device_dispatch(plotter):
    layout = plotter.doc.ActiveLayout
    plotter.doc.Plot.SetLayoutsToPlot.side_effect = lambda _: setattr(layout, "Name", "unexpected")
    assert failure_message(advanced_tools.plot_to_device(DEVICE))
    assert_restored(plotter)


def test_absolute_pc3_must_match_installed_file_with_no_namesake_fallback(plotter, tmp_path):
    installed = tmp_path / "installed"
    installed.mkdir()
    plotter.acad.Preferences = SimpleNamespace(Files=SimpleNamespace(PrinterConfigPath=str(installed)))
    for directory in (tmp_path, installed):
        (directory / DEVICE).write_bytes(b"example PC3")
    assert failure_message(advanced_tools.plot_to_device(str(tmp_path / DEVICE)))
    assert_restored(plotter)
    plotter.doc.Plot.PlotToDevice.return_value = True
    assert not failure_message(advanced_tools.plot_to_device(str(installed / DEVICE)))
    plotter.doc.Plot.PlotToDevice.assert_called_once_with()


@pytest.mark.parametrize("invalid", [-1, 2, True, False, 0.0, "1", None])
def test_invalid_preview_modes_rejected_before_touching_com(cad, invalid):
    cad._ensure_connected = Mock(side_effect=AssertionError("Unexpected COM access"))
    assert failure_message(advanced_tools.plot_preview(invalid))
    cad._ensure_connected.assert_not_called()
    cad.doc.Plot.DisplayPlotPreview.assert_not_called()


@pytest.mark.parametrize("mode", [0, 1])
def test_interactive_preview_uses_activex_enum_and_accepts_void_return(cad, mode):
    cad.doc.Plot.DisplayPlotPreview.return_value = None
    assert not failure_message(advanced_tools.plot_preview(mode))
    cad.doc.Plot.DisplayPlotPreview.assert_called_once_with(mode)
    cad.doc.Plot.PlotToDevice.assert_not_called()
    cad.doc.Plot.PlotToFile.assert_not_called()


def test_preview_batch_mode_failure_is_reported(cad):
    cad.doc.Plot.DisplayPlotPreview.side_effect = RuntimeError("E_FAIL")
    assert "E_FAIL" in failure_message(advanced_tools.plot_preview(1))


def test_mcp_does_not_coerce_ambiguous_input_into_printing_or_preview(plotter):
    from mcp import Client
    from src import server

    async def run():
        async with Client(server.mcp, mode="2026-07-28") as client:
            for tool, arguments in (
                ("plot_to_device", {}),
                ("plot_to_device", {"use_current_device": 1}),
                ("plot_to_device", {"use_current_device": "true"}),
                ("plot_to_device", {"plot_config": "Missing.pc3"}),
                ("plot_preview", {"preview_type": True}),
                ("plot_preview", {"preview_type": "1"}),
                ("plot_preview", {"preview_type": 2}),
            ):
                receipt = await client.call_tool(tool, arguments)
                assert receipt.is_error, (tool, arguments)

    asyncio.run(run())
    plotter.doc.Plot.SetLayoutsToPlot.assert_not_called()
    assert_restored(plotter)


def test_dxf_probe_refuses_to_save_or_close_when_focus_moves_to_an_existing_drawing(tmp_path):
    original = tmp_path / "owned.dwg"
    source = tmp_path / "owned.dxf"
    source.write_bytes(b"fixture")
    docs = [{"name": original.name, "full_name": str(original)}, {"name": "User.dwg", "full_name": ""}]
    fresh = {"name": "Drawing2.dwg", "full_name": ""}
    cad = SimpleNamespace(
        active=original,
        path=original,
        folder=tmp_path,
        invoke=AsyncMock(
            side_effect=["saved", {"data": {"name": fresh["name"], "entity_count": 1, "source_path": str(source)}}]
        ),
        call=AsyncMock(
            side_effect=[
                {"success": True, "documents": docs},
                {"success": True, "documents": docs + [fresh]},
                docs[1],
            ]
        ),
    )
    with pytest.raises(RuntimeError, match="lost focus"):
        asyncio.run(import_owned_dxf(cad, source))
    assert [call.args[0] for call in cad.invoke.await_args_list] == ["save_drawing", "import_dxf"]
    assert [call.args[0] for call in cad.call.await_args_list] == [
        "list_open_documents",
        "list_open_documents",
        "get_document_info",
    ]
    assert cad.active == original
