"""Offline regression coverage for AutoCAD preferences, SummaryInfo and drawing state."""

from __future__ import annotations

import errno
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.cad_controller import CADController
from src.cad_tools import advanced_tools, file_tools


def preferences():
    return SimpleNamespace(
        Application=SimpleNamespace(Visible=True),
        Display=SimpleNamespace(CursorSize=12, DisplayLayoutTabs=True),
        Drafting=SimpleNamespace(AutoSnapMarker=False, AutoSnapMarkerSize=8),
        Files=SimpleNamespace(SupportPath="support", AutoSavePath="autosave"),
        OpenSave=SimpleNamespace(AutoSaveInterval=8, CreateBackup=False, SavePreviewThumbnail=True),
        Output=SimpleNamespace(UseLastPlotSettings=False),
        Profiles=SimpleNamespace(ActiveProfile="Test"),
        Selection=SimpleNamespace(PickBoxSize=4, DisplayGrips=True),
        System=SimpleNamespace(
            BeepOnError=False, SingleDocumentMode=False, EnableStartupDialog=False, LoadAcadLspInAllDocuments=False
        ),
        User=SimpleNamespace(
            KeyboardPriority=1, KeyboardAccelerator=1, ADCInsertUnitsDefaultSource=4, ADCInsertUnitsDefaultTarget=4
        ),
    )


class Document:
    def __init__(self, path):
        self.FullName = str(path)
        self.Name, self.Path = path.name, str(path.parent)
        self.Saved, self.ReadOnly = True, False
        self.ActiveSpace = 1
        self.viewport_active = False
        self.viewport_queries = 0
        self.SummaryInfo = SimpleNamespace(Title="First", Author="MCP", Subject="Part", Keywords="test", Comments="")
        self.ActiveLayer = self.ActiveTextStyle = self.ActiveDimStyle = SimpleNamespace(Name="Default")
        self.ModelSpace = self.Blocks = self.Layers = self.TextStyles = self.DimStyles = SimpleNamespace(Count=1)
        self.Limits = (0, 0, 100, 60)
        self.GetVariable = MagicMock(side_effect={"INSUNITS": 4}.__getitem__)
        self.SetVariable = MagicMock()

    @property
    def MSpace(self):
        self.viewport_queries += 1
        if self.ActiveSpace != 0:
            raise RuntimeError("AutoCAD 2020 eNotApplicable on the model tab")
        return self.viewport_active


@pytest.fixture
def cad(tmp_path, monkeypatch):
    doc = Document(tmp_path / "drawing.dwg")
    ctrl = object.__new__(CADController)
    ctrl.doc = doc
    ctrl._ensure_connected = lambda: None
    ctrl.acad = SimpleNamespace(
        ActiveDocument=doc,
        Documents=SimpleNamespace(Count=1, Item=lambda _: doc),
        Preferences=preferences(),
        Caption="Test",
        FullName="acad.exe",
        Path="test",
        Version="test-version",
        LocaleId=2052,
        GetAcadState=lambda: SimpleNamespace(IsQuiescent=True),
    )
    monkeypatch.setattr(advanced_tools, "ctrl", ctrl)
    monkeypatch.setattr(file_tools, "ctrl", ctrl)
    monkeypatch.setattr(file_tools, "db", MagicMock())
    return ctrl


def test_all_summary_fields_round_trip_and_empty_string_clears_only_requested_fields(cad):
    fields = {"title": "Title", "subject": "Subject", "author": "Author", "keywords": "part,fit", "comments": "核查"}
    assert advanced_tools.set_document_properties(**fields).ok
    snapshot = json.loads(file_tools.get_document_info())
    assert {key: snapshot[key] for key in fields} == fields
    assert advanced_tools.set_document_properties(title="Revision C", keywords="").ok
    saved = cad.get_document_info()
    assert {key: saved[key] for key in fields} == {**fields, "title": "Revision C", "keywords": ""}


def test_summary_preflights_all_requested_properties_before_writing(cad):
    del cad.doc.SummaryInfo.Keywords
    result = cad.set_summary_info(Title="Unexpected", Keywords="unavailable")
    assert not result["success"] and cad.doc.SummaryInfo.Title == "First"
    assert not cad.set_summary_info(LastSavedBy="unexpected")["success"]
    assert not cad.set_summary_info()["success"]


@pytest.mark.parametrize("failure", ["ignored", "exception_before_write", "exception_after_write", "conflict"])
def test_summary_rolls_back_its_own_changes_and_reports_a_concurrent_edit(cad, failure):
    class Summary:
        Title = "First"
        value = "Original"

        @property
        def Keywords(self):
            return self.value

        @Keywords.setter
        def Keywords(self, value):
            if value == "Original":
                self.value = value
                return
            if failure == "ignored":
                return
            if failure == "exception_before_write":
                raise RuntimeError("write refused")
            if failure == "conflict":
                self.value = "Edited externally"
                return
            self.value = value
            raise RuntimeError("lost acknowledgement")

    summary = cad.doc.SummaryInfo = Summary()
    result = cad.set_summary_info(Title="Changed", Keywords="Requested")
    assert not result["success"] and summary.Title == "First"
    if failure == "conflict":
        assert summary.Keywords == "Edited externally" and "Inspect" in result["message"]
    else:
        assert summary.Keywords == "Original"


@pytest.mark.parametrize(
    ("category", "field", "attr"),
    [
        ("display", "cursor_size", "Display.CursorSize"),
        ("drafting", "auto_snap_marker", "Drafting.AutoSnapMarker"),
        ("files", "support_path", "Files.SupportPath"),
        ("opensave", "auto_save_interval", "OpenSave.AutoSaveInterval"),
        ("selection", "pick_box_size", "Selection.PickBoxSize"),
        ("system", "beep_on_error", "System.BeepOnError"),
        ("user", "keyboard_priority", "User.KeyboardPriority"),
    ],
)
def test_grouped_preferences_agree_with_direct_properties_including_false(cad, category, field, attr):
    info = json.loads(getattr(advanced_tools, f"get_preferences_{category}")())
    assert info[field] == cad.get_preference(attr)
    assert advanced_tools.get_preference(attr) == f"{attr} = {info[field]}"
    if category == "opensave":
        assert info["show_full_path_in_title"] is None
    cad.doc.GetVariable.assert_not_called()
    cad.doc.SetVariable.assert_not_called()


def test_generic_reader_includes_output_and_profiles(cad):
    assert cad.get_preference("output.UseLastPlotSettings") is False
    assert cad.get_preference("Profiles.ActiveProfile") == "Test"


@pytest.mark.parametrize(
    "path",
    [
        "Display.Unknown",
        "Missing.Value",
        "Application.Visible",
        "Display.Application",
        "Display._oleobj_",
        ".CursorSize",
        "Display",
        "Display.CursorSize.extra",
        "Profiles.DeleteProfile",
    ],
)
def test_invalid_preference_properties_cannot_report_success_or_mutate_the_host(cad, path):
    prefs = cad.acad.Preferences
    prefs.Display.Application = prefs.Application
    prefs.Profiles.DeleteProfile = MagicMock()
    assert not advanced_tools.get_preference(path).ok
    assert not advanced_tools.set_preference(path, "0").ok
    assert prefs.Application.Visible is True and prefs.Display.CursorSize == 12
    assert not hasattr(prefs.Display, "Unknown")
    prefs.Profiles.DeleteProfile.assert_not_called()


def test_preference_conversion_and_ignored_write_detection_use_only_a_fake_host(cad):
    assert advanced_tools.set_preference("Display.CursorSize", "28").ok
    assert cad.acad.Preferences.Display.CursorSize == 28
    assert advanced_tools.set_preference("System.BeepOnError", "true").ok
    assert cad.acad.Preferences.System.BeepOnError is True

    class IgnoringWrites:
        @property
        def CursorSize(self):
            return 28

        @CursorSize.setter
        def CursorSize(self, _):
            pass

    cad.acad.Preferences.Display = IgnoringWrites()
    result = advanced_tools.set_preference("Display.CursorSize", "56")
    assert not result.ok and "readback" in result


@pytest.mark.parametrize(
    ("space", "floating", "expected", "queries"),
    [
        (1, False, False, 0),
        (0, False, False, 1),
        (0, True, True, 1),
    ],
)
def test_mspace_is_queried_only_for_paper_space(cad, space, floating, expected, queries):
    cad.doc.ActiveSpace, cad.doc.viewport_active = space, floating
    info = json.loads(advanced_tools.get_active_space_info())
    assert info["active_space"] == space and info["mspace"] is expected
    assert cad.doc.viewport_queries == queries


def test_application_info_and_idle_state_return_native_values(cad):
    assert json.loads(advanced_tools.get_application_info())["locale_id"] == 2052
    assert json.loads(advanced_tools.is_autocad_idle()) == {"is_quiescent": True, "is_loaded": True}
    cad.acad.GetAcadState = lambda: SimpleNamespace(IsQuiescent=False)
    assert not json.loads(advanced_tools.is_autocad_idle())["is_quiescent"]


def test_legacy_password_request_fails_without_echoing_input_or_saving(cad):
    cad.doc.Save = MagicMock()
    cad.doc.SaveAs = MagicMock()
    result = advanced_tools.set_drawing_password("dummy-unsupported-input")
    assert not result.ok and "2016" in result and "dummy-unsupported-input" not in result
    cad.doc.Save.assert_not_called()
    cad.doc.SaveAs.assert_not_called()


def test_lock_status_separates_open_document_from_file_lock_and_never_modifies_contents(cad, tmp_path):
    path = tmp_path / "drawing.dwg"
    path.write_bytes(b"owned test drawing")
    opened = cad.get_drawing_lock_status(path)
    assert opened["open_in_autocad"] and not opened["can_replace"] and not opened["locked"]
    assert opened["lock_source"] == "autocad_open_document" and opened["open_documents"][0]["active"]
    cad.acad.Documents.Count = 0
    assert cad.get_drawing_lock_status(path)["can_replace"]
    (tmp_path / "drawing.dwl2").write_text("lock marker", encoding="utf-8")
    closed = cad.get_drawing_lock_status(path)
    assert not closed["can_replace"] and not closed["open_in_autocad"] and closed["dwl_files"]
    assert path.read_bytes() == b"owned test drawing"


def test_unknown_os_error_or_missing_autocad_enumeration_never_authorizes_replacement(cad, tmp_path):
    path = tmp_path / "own.dwg"
    path.write_bytes(b"temporary")
    with patch("src.cad_controller.os.open", side_effect=OSError(errno.EIO, "I/O error")):
        state = cad.get_drawing_lock_status(path)
    assert not state["can_replace"] and state["lock_probe_error"]
    cad.list_open_documents = lambda: {"success": False, "documents": []}
    assert not cad.get_drawing_lock_status(path)["can_replace"]
    absent = cad.get_drawing_lock_status(tmp_path / "absent.dwg")
    assert not absent["exists"] and not absent["can_replace"]


def test_dependencies_group_image_instances_and_never_expand_an_external_dwg(cad):
    class External:
        Name, Path, IsXRef = "Source", "Source.dwg", True

        def __iter__(self):
            raise AssertionError("An external drawing must not be expanded")

    class Local(list):
        IsXRef = False

    cad.doc.TextStyles = [
        SimpleNamespace(Name="Notes", FontFile="simplex.shx", BigFontFile=""),
        SimpleNamespace(Name="Title", FontFile="simplex.shx", BigFontFile="bigfont.shx"),
    ]
    cad.doc.Blocks = [
        External(),
        Local(
            [
                SimpleNamespace(ObjectName="AcDbRasterImage", ImageFile="part.bmp", Handle="A"),
                SimpleNamespace(ObjectName="AcDbRasterImage", ImageFile="part.bmp", Handle="B"),
                SimpleNamespace(ObjectName="AcDbPdfReference", File="sheet.pdf", Handle="C"),
            ]
        ),
    ]
    rows = json.loads(advanced_tools.get_file_dependencies())
    groups = {row["type"]: row for row in rows}
    assert len(groups) == len(rows) == 5
    assert groups["image"]["sources"] == ["A", "B"]
    assert groups["font"]["sources"] == ["Notes", "Title"]
    assert groups["bigfont"]["sources"] == ["Title"]
    assert groups["xref"]["sources"] == ["Source"]
    assert groups["underlay"]["name"] == "sheet.pdf"


def test_busy_probe_does_not_touch_modal_document(cad):
    from src.cad_tools import utility_tools

    app = cad.acad
    app.Documents = SimpleNamespace()  # pywin32 can mask the rejected Count call as AttributeError.
    app.GetAcadState = lambda: SimpleNamespace(IsQuiescent=False)
    app.Visible = True
    cad.acad = None
    cad._get_active_autocad = MagicMock(return_value=app)
    assert cad.get_acad_state() == {"is_quiescent": False, "is_loaded": True}
    assert cad.get_app_info()["caption"] == "Test"
    assert cad.acad is None
    assert not cad.connect()
    assert cad.last_com_error["category"] == "temporarily_busy"
    assert "waiting for input" in cad.get_document_info()["message"]
    with patch.object(utility_tools, "ctrl", cad):
        check = utility_tools.check_runtime_environment(check_autocad=True)
    issue = next(row for row in check["data"]["blockers"] if row["name"] == "autocad_com_live")
    assert "busy" in issue["detail"] and "is_autocad_idle" in str(issue)


def test_unavailable_application_does_not_report_a_missing_method_on_none(cad):
    cad.acad = None
    cad._get_active_autocad = MagicMock(side_effect=RuntimeError("Operation unavailable"))
    assert cad.get_acad_state()["error_category"] == "not_running"
    assert "Operation unavailable" in cad.get_app_info()["error"]


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        ((), []),
        (
            [r"C:\private\插件.arx", r"\\network\folder\addin.dbx", "tools/other.arx", "standalone.arx"],
            ["插件.arx", "addin.dbx", "other.arx", "standalone.arx"],
        ),
    ],
)
def test_application_info_enumerates_only_filenames_on_explicit_request_without_opening_a_drawing(cad, names, expected):
    app = cad.acad
    app.ListArx = MagicMock(return_value=names)
    app.LoadArx, app.UnloadArx = MagicMock(), MagicMock()
    app.Documents = None
    cad.acad = None
    cad._ensure_connected = MagicMock(side_effect=AssertionError("Should not connect to a drawing"))
    cad._get_active_autocad = MagicMock(return_value=app)
    plain = json.loads(advanced_tools.get_application_info())
    assert "arx_count" not in plain and "arx_modules" not in plain
    app.ListArx.assert_not_called()
    expanded = json.loads(advanced_tools.get_application_info(include_arx=True))
    assert expanded == {**plain, "arx_modules": expected, "arx_count": len(expected)}
    assert cad._get_active_autocad.call_count == 2
    app.ListArx.assert_called_once_with()
    app.LoadArx.assert_not_called()
    app.UnloadArx.assert_not_called()
    cad._ensure_connected.assert_not_called()


@pytest.mark.parametrize("invalid", [None, "one.arx", (None,), (42,), ("private/",), ("",), ("a\nb",)])
def test_unreadable_module_inventory_is_an_error_not_an_empty_list(cad, invalid):
    cad.acad.ListArx = MagicMock(return_value=invalid)
    result = json.loads(advanced_tools.get_application_info(include_arx=True))
    assert "ListArx" in result["error"] and "private" not in result["error"]
    assert "arx_count" not in result and "arx_modules" not in result


def test_busy_application_retries_only_module_enumeration(cad, monkeypatch):
    monkeypatch.setattr("src.cad_controller.time.sleep", lambda _: None)
    cad.acad.ListArx = MagicMock(side_effect=[RuntimeError(-2147418111, "busy"), ("example.arx",)])
    assert cad.list_arx() == ["example.arx"]
    assert cad.acad.ListArx.call_count == 2


def test_mcp_reports_arx_failure_without_exposing_module_paths_or_accepting_string_opt_ins(cad):
    import asyncio
    from mcp import Client
    from src import server

    cad.acad.ListArx = MagicMock(side_effect=RuntimeError(r"C:\private\module.arx"))

    async def run():
        async with Client(server.mcp, mode="2026-07-28") as client:
            for value in ("false", "true", 1):
                result = await client.call_tool("get_application_info", {"include_arx": value})
                assert result.is_error
            cad.acad.ListArx.assert_not_called()
            result = await client.call_tool("get_application_info", {"include_arx": True})
            assert result.is_error and "ListArx" in str(result) and "private" not in str(result)
            cad.acad.ListArx.assert_called_once_with()

    asyncio.run(run())
