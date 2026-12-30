"""Offline checks for the single-tool smoke harness. Never attach to AutoCAD."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from jsonschema import Draft202012Validator
from mcp.types import CallToolResult, TextContent

from scripts import verify_autocad_mcp_tools as smoke
from src.document_scope import DocumentChangedError, check_document


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setattr(smoke.pythoncom, "CoInitialize", lambda: None, raising=False)
    monkeypatch.setattr(smoke.pythoncom, "CoUninitialize", lambda: None, raising=False)
    monkeypatch.setattr(smoke, "_application", lambda: pytest.fail("Unexpected COM access"))
    monkeypatch.delenv(smoke._SCRATCH_ENV, raising=False)
    mkdtemp = smoke.tempfile.mkdtemp
    monkeypatch.setattr(smoke, "tempfile", SimpleNamespace(mkdtemp=lambda **kw: mkdtemp(dir=tmp_path, **kw)))


def test_sdk2_generated_arguments_match_published_schemas(monkeypatch, tmp_path, image_workspace):
    from src import server

    def prerequisite(name, args):
        if name == "add_hatch":
            assert args == {"boundary_handles": ["C"]}
            return "OK: bounded hatch\n  handle: F1"
        return {}

    monkeypatch.setattr(smoke, "_call_parent_tool", prerequisite)
    image = tmp_path / "fixture.png"
    image.write_bytes(smoke._FIXTURE_PNG)
    for name in ("_prime_view_for_mapping", "_prepare_view_snapshot", "_prepare_vlm_review", "_prepare_xref_fixture"):
        monkeypatch.setattr(smoke, name, lambda *a, **kw: None)
    context = {
        "base_x": 1000,
        "layer": "Verifier",
        "line": "A",
        "circle": "B",
        "polyline": "C",
        "inner_circle": "D",
        "dimension": "E",
        "handles": ["A", "B"],
        "image": str(image),
        "tmp": str(tmp_path),
        "stamp": 42,
        "selection_set": "owned",
    }
    samples = {}
    for tool in asyncio.run(smoke._list_tools()):
        args = smoke.args_for_tool(tool, context.copy())
        schema = tool.input_schema
        assert args.keys() <= schema["properties"].keys(), tool.name
        assert not list(Draft202012Validator(schema).iter_errors(args)), tool.name
        samples[tool.name] = args
    assert samples["maintain_database"] == {}
    assert samples["delete_selection_set"] == {"ss_name": "owned"}
    assert samples["add_continue_dimension"]["base_handle"] == "E"
    assert samples["draw_ellipse_arc"]["start_angle"] != samples["draw_ellipse_arc"]["end_angle"]
    assert samples["draw_donut"]["inner_radius"] < samples["draw_donut"]["outer_radius"]
    assert samples["draw_3d_face"]["x1"] != samples["draw_3d_face"]["x2"]
    assert samples["add_hatch"]["boundary_handles"] == ["C"]
    assert samples["hatch_add_boundary"] == {"handle": "F1", "boundary_handles": ["B"]}
    assert samples["hatch_add_inner_loop"] == {"handle": "F1", "inner_handles": ["D"]}
    assert samples["execute_cad_plan"]["request_id"] == samples["execute_cad_plan"]["plan"]["plan_id"]
    # Exercise the installed SDK's in-process interface on pure local operations.
    for name in ("get_tool_help", "compile_cad_workflow", "validate_cad_plan", "dry_run_cad_plan"):
        result = asyncio.run(server.mcp.call_tool(name, samples[name]))
        assert isinstance(result, CallToolResult)
        assert smoke._status_for_payload(name, smoke._extract_payload(result)) == "ok"
    image_reply = asyncio.run(server.mcp.call_tool("view_image", samples["view_image"]))
    assert smoke._status_for_payload("view_image", smoke._extract_payload(image_reply)) == "ok"
    assert any(item.type == "image" for item in image_reply.content)


@pytest.mark.parametrize(
    ("text", "structured", "error", "status"),
    [
        ("Rejected by policy", None, True, "error"),
        ("ignored", {"result": "looks fine"}, True, "error"),
        ("ignored", {"result": {"success": False}}, False, "semantic_error"),
        ("ignored", {"result": {"error": "bad handle"}}, False, "error"),
        ('{"success": false}', None, False, "error"),
        ("OK: notes\n  text: failed / 错误", None, False, "ok"),
        ("", None, False, "error"),
    ],
)
def test_sdk2_respects_error_flag_and_text_fallback(text, structured, error, status):
    reply = CallToolResult(content=[TextContent(type="text", text=text)], structured_content=structured, is_error=error)
    assert smoke._status_for_payload("draw_line", smoke._extract_payload(reply)) == status


def _doc(path=""):
    return SimpleNamespace(
        Name=Path(path).name if path else "Drawing2.dwg",
        FullName=str(path),
        ReadOnly=False,
        ModelSpace=SimpleNamespace(Count=0),
        SaveAs=Mock(),
        Close=Mock(),
    )


@pytest.mark.parametrize("problem", ["existing", "other_active", "saved", "nonempty"])
def test_scratch_creation_never_saves_unowned_drawing(monkeypatch, tmp_path, problem):
    old = _doc(tmp_path / "work.dwg")
    new = old if problem == "existing" else _doc()
    if problem == "saved":
        new.FullName = str(tmp_path / "someone-else.dwg")
    if problem == "nonempty":
        new.ModelSpace.Count = 1
    app = SimpleNamespace(
        Documents=SimpleNamespace(Count=1, Item=lambda i: old, Add=lambda: new),
        ActiveDocument=old if problem == "other_active" else new,
    )
    monkeypatch.setattr(smoke, "_application", lambda: app)
    with smoke._private_workspace(), pytest.raises(RuntimeError, match="ownership"):
        smoke._create_scratch()
    old.SaveAs.assert_not_called()
    new.SaveAs.assert_not_called()


def test_xref_close_failure_never_closes_active_document(monkeypatch):
    with smoke._private_workspace():
        doc, xref = _doc(smoke._scratch_path()), _doc()
        app = SimpleNamespace(ActiveDocument=doc)

        def add():
            app.ActiveDocument = xref
            return xref

        def close(save):
            app.ActiveDocument = doc
            raise RuntimeError("native close failed")

        app.Documents = SimpleNamespace(Count=1, Item=lambda i: doc, Add=add)
        xref.ModelSpace = Mock(Count=0)
        xref.Close = close
        monkeypatch.setattr(smoke, "_variant_point", lambda *coords: coords)
        path = smoke._scratch_path().parent / "fixture.dwg"
        path.write_bytes(b"existing")
        with pytest.raises(FileExistsError):
            smoke._create_xref_fixture(app, doc, path)
        assert path.read_bytes() == b"existing"
        with pytest.raises(RuntimeError, match="native close"):
            smoke._create_xref_fixture(app, doc, path.with_name("new.dwg"))
        doc.Close.assert_not_called()


def test_dispatch_pins_document_and_rejects_other_workspaces(monkeypatch, tmp_path):
    from src import server

    with smoke._private_workspace():
        path = smoke._scratch_path()
        doc = _doc(path)
        app = SimpleNamespace(ActiveDocument=doc)
        monkeypatch.setattr(smoke, "_application", lambda: app)
        db = SimpleNamespace(db_path=tmp_path / "existing.db", activate_drawing=Mock())
        monkeypatch.setattr(server, "db", db)

        async def dispatch(name, args):
            check_document(doc)
            with pytest.raises(DocumentChangedError):
                check_document(_doc(path))
            return CallToolResult(content=[], structured_content={"result": "OK"})

        monkeypatch.setattr(server.mcp, "call_tool", dispatch)
        with pytest.raises(RuntimeError, match="workspace"):
            asyncio.run(smoke._invoke("draw_line", {}))
        db.activate_drawing.assert_not_called()
        db.db_path = path.parent / ".cad_mcp" / "workspace.db"
        assert asyncio.run(smoke._invoke("draw_line", {})) == "OK"
        app.ActiveDocument = _doc(tmp_path / "work.dwg")
        for action in (smoke.setup_context, lambda: asyncio.run(smoke._invoke("draw_line", {}))):
            with pytest.raises(RuntimeError, match="Dispatch refused"):
                action()
        db.activate_drawing.assert_called_once_with(name=doc.Name, path=str(path))


@pytest.fixture
def driver(monkeypatch, tmp_path):
    async def list_tools():
        return [
            SimpleNamespace(name=name, input_schema={"properties": {}})
            for name in ("set_variable", "set_preference", "erase_selection_entities", "get_tool_help")
        ]

    monkeypatch.setattr(smoke, "_list_tools", list_tools)
    monkeypatch.setattr(smoke, "probe_existing_autocad", lambda: (True, "idle"))
    monkeypatch.setattr(smoke, "_create_scratch", Mock())
    monkeypatch.setattr(smoke, "setup_context", lambda: {"drawing_path": str(smoke._scratch_path())})
    monkeypatch.setattr(smoke.subprocess, "run", lambda *a, **kw: pytest.fail("Unexpected child process"))
    return tmp_path / "report.json"


def test_driver_isolates_child_skips_global_changes_and_propagates_failure(driver, monkeypatch):
    previous = os.environ["CAD_MCP_WORKSPACE_ROOT"]

    def child(command, *, env, **kwargs):
        assert command[-3] == "get_tool_help"
        assert json.loads(Path(command[-1]).read_text()) == {}
        root = Path(env["CAD_MCP_WORKSPACE_ROOT"])
        assert root != Path(previous) and root == Path(env[smoke._SCRATCH_ENV]).parent
        assert Path(env["CAD_MCP_LOG_PATH"]).parent == root
        return SimpleNamespace(stdout='{"tool": "get_tool_help", "status": "error"}', returncode=1)

    monkeypatch.setattr(smoke.subprocess, "run", child)
    assert smoke.run_driver(driver, None, 25) == 1
    assert os.environ["CAD_MCP_WORKSPACE_ROOT"] == previous
    rows = json.loads(driver.read_text())["results"]
    assert [row["status"] for row in rows] == ["skipped_global", "skipped_global", "skipped_destructive", "error"]
    assert smoke.run_driver(driver, None, 25) == 1
    smoke._create_scratch.assert_called_once()
    with pytest.raises(ValueError, match="selection"):
        smoke.run_driver(driver, None, 25, only=["get_tool_help"])


def test_driver_timeout_pauses_and_retries_only_matching_tool(driver, monkeypatch):
    command = {"output": driver, "limit": None, "timeout": 25, "only": ["get_tool_help"]}
    monkeypatch.setattr(smoke.subprocess, "run", Mock(side_effect=smoke.subprocess.TimeoutExpired("cmd", 25)))
    assert smoke.run_driver(**command) == 2
    first = json.loads(driver.read_text())["results"][0]
    assert first["status"] == "timeout"
    monkeypatch.setattr(
        smoke.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(stdout='{"tool":"get_tool_help", "status":"ok"}', returncode=0),
    )
    assert smoke.run_driver(**command) == 0
    rows = json.loads(driver.read_text())["results"]
    assert len(rows) == 1 and rows[0]["status"] == "ok"
    assert rows[0]["context"]["drawing_path"] != first["context"]["drawing_path"]


def test_invalid_selection_or_report_never_starts_a_run(driver):
    for limit, names in ((0, None), (None, []), (None, ["unknown"])):
        with pytest.raises(ValueError):
            smoke.run_driver(driver, limit, 25, only=names)
    driver.write_text("not a report")
    with pytest.raises(ValueError):
        smoke.run_driver(driver, None, 25)
    assert driver.read_text() == "not a report"
    smoke._create_scratch.assert_not_called()


@pytest.mark.parametrize("outcome", ["ok", "semantic_error"])
def test_manual_cli_calls_use_a_new_scratch_drawing(driver, monkeypatch, capsys, outcome):
    args = driver.with_name("args.json")
    args.write_text('{"tool_name":"draw_line"}')
    monkeypatch.setattr(smoke.sys, "argv", ["verify", "--call-one", "get_tool_help", "--args-file", str(args)])

    async def call_one(name, arguments):
        assert smoke._scratch_path().parent.parent == driver.parent
        assert arguments == {"tool_name": "draw_line"}
        return {"tool": name, "status": outcome}

    monkeypatch.setattr(smoke, "call_one", call_one)
    assert smoke.main() == (0 if outcome == "ok" else 1)
    assert json.loads(capsys.readouterr().out) == {"tool": "get_tool_help", "status": outcome}
    smoke._create_scratch.assert_called_once()


def test_manual_cli_rejects_risky_calls_without_opt_in(driver, monkeypatch, capsys):
    monkeypatch.setattr(smoke.sys, "argv", ["verify", "--call-one", "set_variable", "--args-file", str(driver)])
    assert smoke.main() == 1
    assert json.loads(capsys.readouterr().out)["status"] == "skipped_global"
    assert smoke.run_driver(driver, None, 25, only=["set_variable"]) == 1
    smoke._create_scratch.assert_not_called()


def test_setup_write_is_never_blindly_retried(driver, monkeypatch):
    setup = Mock(side_effect=RuntimeError("Partial setup"))
    monkeypatch.setattr(smoke, "setup_context", setup)
    assert smoke.run_driver(driver, None, 25, only=["get_tool_help"]) == 2
    assert json.loads(driver.read_text())["results"][0]["status"] == "paused_setup_failed"
    setup.assert_called_once()
