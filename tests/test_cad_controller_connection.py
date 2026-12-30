from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from src.cad_controller import CADController


def _fresh_controller() -> CADController:
    CADController._instance = None
    return CADController()


def test_connect_falls_back_to_registered_versioned_progid():
    controller = _fresh_controller()
    application = MagicMock()
    application.Documents.Count = 1
    application.ActiveDocument = MagicMock()

    def get_active_object(prog_id: str):
        if prog_id == "AutoCAD.Application.23.1":
            return application
        raise OSError(f"not registered: {prog_id}")

    with patch.object(
        controller,
        "_autocad_prog_id_candidates",
        return_value=["AutoCAD.Application", "AutoCAD.Application.23.1"],
    ), patch(
        "src.cad_controller.win32com.client.GetActiveObject",
        side_effect=get_active_object,
        create=True,
    ) as get_active:
        assert controller.connect() is True

    assert controller.acad is application
    assert controller.doc is application.ActiveDocument
    assert [call.args[0] for call in get_active.call_args_list] == [
        "AutoCAD.Application",
        "AutoCAD.Application.23.1",
    ]


def test_autocad_progid_override_is_tried_first(monkeypatch):
    monkeypatch.setenv("CAD_MCP_AUTOCAD_PROGID", "AutoCAD.Application.23.1")
    candidates = CADController._autocad_prog_id_candidates()
    assert candidates[0] == "AutoCAD.Application.23.1"
    assert "AutoCAD.Application" in candidates


def test_registered_zero_minor_versions_precede_major_aliases(monkeypatch):
    registered = [
        "AutoCAD.Application.25.1", "AutoCAD.Application.25.0", "AutoCAD.Application.25",
        "AutoCAD.Application.24.0", "AutoCAD.Application.24", "AutoCAD.Application.23.0",
    ]

    def open_key(root, progid):
        if progid not in registered:
            raise FileNotFoundError(progid)
        return nullcontext()

    monkeypatch.setattr("src.cad_controller.winreg", SimpleNamespace(HKEY_CLASSES_ROOT=1, OpenKey=open_key))
    monkeypatch.delenv("CAD_MCP_AUTOCAD_PROGID", raising=False)
    candidates = CADController._autocad_prog_id_candidates
    assert candidates() == ["AutoCAD.Application", *registered]

    monkeypatch.setenv("CAD_MCP_AUTOCAD_PROGID", "AutoCAD.Application.24.0")
    assert candidates()[0] == "AutoCAD.Application.24.0"
    assert candidates().count("AutoCAD.Application.24.0") == 1


def test_has_document_refreshes_a_stale_cross_thread_proxy():
    controller = _fresh_controller()

    class StaleApplication:
        @property
        def Documents(self):
            raise RuntimeError("COM proxy belongs to another thread")

    live_application = MagicMock()
    live_application.Documents.Count = 1
    controller.acad = StaleApplication()

    def refresh():
        controller.acad = live_application
        controller.doc = MagicMock()

    with patch.object(controller, "_refresh_active_document", side_effect=refresh) as refresh_active:
        assert controller.has_document is True

    refresh_active.assert_called_once_with()


def _isolated_application(monkeypatch, document):
    controller = object.__new__(CADController)
    controller._initialized = False
    controller.__init__()
    controller.acad = SimpleNamespace(Documents=SimpleNamespace(Count=1), ActiveDocument=document)
    controller.doc = None
    monkeypatch.setattr(controller, "connect", MagicMock(side_effect=AssertionError("Unexpected reconnect")))
    return controller


@pytest.mark.parametrize("state", ["normal", "rejected", "empty", "busy", "unavailable"])
def test_snapshot_entry_handles_count_rejection_before_any_document_read(monkeypatch, state):
    document = SimpleNamespace(Name="owned.dwg")
    controller = _isolated_application(monkeypatch, document)
    controller.doc = SimpleNamespace(Name="stale.dwg")
    reads = MagicMock(side_effect=lambda: {"full_name": controller.doc.Name})
    monkeypatch.setattr(controller, "_document_snapshot", reads)
    idle = MagicMock(return_value=state != "busy")
    monkeypatch.setattr(controller, "_wait_quiescent", idle)
    hidden = AttributeError("<unknown>.Count")
    values = {
        "normal": [1],
        "rejected": [hidden, 1],
        "empty": [0],
        "busy": [hidden],
        "unavailable": [hidden, hidden],
    }[state]

    class Documents:
        pass

    lookup = PropertyMock(side_effect=values)
    Documents.Count = lookup
    controller.acad.Documents = Documents()
    if state in ("busy", "unavailable"):
        with pytest.raises(AttributeError, match="Count"):
            controller.get_document_info()
        assert controller.doc is None
    elif state == "empty":
        assert not controller.get_document_info()["success"]
        assert controller.doc is None
    else:
        assert controller.get_document_info() == {"full_name": "owned.dwg"}
        assert controller.doc is document
    assert lookup.call_count == len(values)
    assert idle.call_count == int(state not in ("normal", "empty"))
    assert reads.call_count == int(state in ("normal", "rejected"))
    controller.connect.assert_not_called()


@pytest.mark.parametrize("state", ["normal", "ignored", "timeout", "switched", "unreadable"])
def test_layout_switch_requires_same_document_and_native_layout_handle(monkeypatch, state):
    model = SimpleNamespace(Handle="A", Name="Model")
    target = SimpleNamespace(Handle="B", Name="Sheet")

    class Document:
        Layouts = SimpleNamespace(Item=MagicMock(return_value=target))
        current = model
        writes = 0

        @property
        def ActiveLayout(self):
            if state == "unreadable":
                raise AttributeError("<unknown>.ActiveLayout")
            return self.current

        @ActiveLayout.setter
        def ActiveLayout(self, layout):
            self.writes += 1
            if state != "ignored":
                self.current = layout

    document = Document()
    controller = _isolated_application(monkeypatch, document)

    def wait(timeout):
        if state == "switched":
            controller.acad.ActiveDocument = Document()
        return state != "timeout"

    monkeypatch.setattr(controller, "_wait_quiescent", wait)
    result = controller.set_active_layout("Sheet")
    assert result["success"] is (state == "normal")
    document.Layouts.Item.assert_called_once_with("Sheet")
    assert document.writes == 1
    controller.connect.assert_not_called()


def test_layout_lookup_can_repeat_but_a_failed_assignment_cannot(monkeypatch):
    target = SimpleNamespace(Handle="B", Name="Sheet")
    lookup = MagicMock(side_effect=[AttributeError("Layouts.Item"), target])

    class Document:
        Layouts = SimpleNamespace(Item=lookup)
        ActiveLayout = PropertyMock(side_effect=RuntimeError("call was rejected"))

    controller = _isolated_application(monkeypatch, Document())
    monkeypatch.setattr(controller, "_wait_quiescent", lambda timeout: True)
    assert not controller.set_active_layout("Sheet")["success"]
    assert lookup.call_count == 2
    Document.__dict__["ActiveLayout"].assert_called_once_with(target)
