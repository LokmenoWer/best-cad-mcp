import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src import server
from src.cad_controller import CADController
from src.cad_database import CADDatabase
from src.cad_tools import query_tools
from src.cad_understanding.analysis import explain_entity
from src.console import configure_utf8_stdio
from src.doctor import main as doctor_main


def controller_for_entity(entity):
    doc = SimpleNamespace(HandleToObject=lambda _handle: entity)
    acad = SimpleNamespace(Documents=SimpleNamespace(Count=1), ActiveDocument=doc)
    controller = object.__new__(CADController)
    controller.doc = doc
    controller.acad = acad
    controller._ensure_connected = lambda: None
    return controller


def test_lineweight_write_is_read_back_and_classified_explicit():
    entity = SimpleNamespace(Lineweight=-1, Update=lambda: None)
    controller = controller_for_entity(entity)

    result = controller.set_entity_properties("L1", lineweight=25)

    assert result["success"] is True
    assert result["native_readback"]["lineweight"] == 25
    assert result["native_readback"]["lineweight_mode"] == "explicit"
    assert entity.Lineweight == 25


def test_lineweight_write_failure_is_not_success():
    entity = MagicMock()
    entity.Lineweight = -1
    type(entity).Lineweight = property(lambda self: -1, lambda self, value: (_ for _ in ()).throw(RuntimeError("read only")))

    result = controller_for_entity(entity).set_entity_properties("L1", lineweight=50)

    assert result["success"] is False
    assert result["changed"] == {}
    assert result["errors"]


def test_lineweight_persists_through_scan_and_explain(tmp_path):
    db = CADDatabase(str(tmp_path / "cad.db"))
    db.configure_context(workspace_root=str(tmp_path), conversation_id="conv", thread_id="thread")
    entity = SimpleNamespace(
        ObjectName="AcDbLine", Handle="L1", Layer="OUTLINE", Color=256,
        Linetype="ByLayer", Lineweight=50,
        StartPoint=(0.0, 0.0, 0.0), EndPoint=(25.0, 0.0, 0.0), Length=25.0,
    )
    model_space = MagicMock()
    model_space.Count = 1
    model_space.Item.return_value = entity
    doc = SimpleNamespace(ModelSpace=model_space)
    acad = SimpleNamespace(Documents=SimpleNamespace(Count=1), ActiveDocument=doc)
    controller = object.__new__(CADController)
    controller.doc = doc
    controller.acad = acad
    controller._ensure_connected = lambda: None

    with patch("src.cad_controller.win32com.client.Dispatch", return_value=entity):
        scanned = controller.scan_model_space(
            detail_level="minimal", include_bounding_boxes=False,
            capture_visual_geometry=False,
        )
    record = query_tools._scan_entity_record(scanned["entities"][0])
    db.upsert_entities_batch([record])
    explained = explain_entity("L1", database=db)

    assert record["lineweight"] == 50
    assert record["properties"]["lineweight_mode"] == "explicit"
    assert explained["data"]["entity"]["lineweight"] == 50
    assert explained["data"]["entity"]["properties"]["lineweight_mode"] == "explicit"


def test_create_layer_sets_and_reads_back_lineweight():
    layer = SimpleNamespace(Name="OUTLINE", Lineweight=-1)
    layers = MagicMock()
    layers.Item.return_value = layer
    doc = SimpleNamespace(Layers=layers)
    acad = SimpleNamespace(Documents=SimpleNamespace(Count=1), ActiveDocument=doc)
    controller = object.__new__(CADController)
    controller.doc = doc
    controller.acad = acad
    controller._ensure_connected = lambda: None

    result = controller.create_layer("OUTLINE", lineweight=50)

    assert result["success"] is True
    assert result["lineweight"] == 50
    assert result["lineweight_mode"] == "explicit"
    assert layer.Lineweight == 50


def test_console_and_json_logs_preserve_chinese_paths(tmp_path):
    configure_utf8_stdio()
    formatter = server._JSONLogFormatter()
    record = logging.LogRecord(
        "doctor", logging.ERROR, __file__, 1,
        "中文路径 %s", ("C:/图纸/提交版.dwg",), None,
    )

    output = formatter.format(record)
    payload = json.loads(output)

    assert "C:/图纸/提交版.dwg" in output
    assert "\\u56fe" not in output
    assert payload["message"] == "中文路径 C:/图纸/提交版.dwg"
    assert payload["level"] == "ERROR"


def test_doctor_json_output_preserves_chinese_path(capsys):
    result = {
        "ok": True,
        "message": "运行正常",
        "data": {"checks": [{"name": "路径", "detail": "C:/图纸/提交版.dwg", "ok": True}]},
        "warnings": [],
    }
    with patch("src.doctor.utility_tools.check_runtime_environment", return_value=result):
        exit_code = doctor_main(["--json"])

    output = capsys.readouterr().out
    assert exit_code == 0
    assert "C:/图纸/提交版.dwg" in output
    assert "运行正常" in output


def test_default_tool_profile_is_core(monkeypatch):
    monkeypatch.delenv("CAD_MCP_TOOL_PROFILE", raising=False)

    assert server._tool_profile() == "core"


def test_property_edit_persists_native_lineweight_into_explain(tmp_path):
    from src.cad_tools import edit_tools

    db = CADDatabase(str(tmp_path / "edit.db"))
    db.configure_context(workspace_root=str(tmp_path), conversation_id="conv", thread_id="thread")
    db.upsert_entity(
        "L1", "Line", "AcDbLine", geometry={
            "start": [0, 0, 0], "end": [25, 0, 0], "length": 25,
        }, bbox=(0, 0, 25, 0), lineweight=-1,
    )
    controller = MagicMock()
    controller.set_entity_properties.return_value = {
        "success": True,
        "message": "updated",
        "changed": {"lineweight": 50},
        "native_readback": {"lineweight": 50, "lineweight_mode": "explicit"},
    }

    with patch.object(edit_tools, "ctrl", controller), patch.object(edit_tools, "db", db):
        result = edit_tools.set_entity_properties("L1", lineweight=50)
    explained = explain_entity("L1", database=db)

    assert "native_readback" in result
    assert explained["data"]["entity"]["lineweight"] == 50
    assert explained["data"]["entity"]["properties"]["lineweight_mode"] == "explicit"
    assert explained["data"]["entity"]["bbox"]["max"] == [25.0, 0.0]
