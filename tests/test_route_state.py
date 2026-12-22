"""Offline end-to-end checks for stateful discovery and nested operation contracts."""

import asyncio
from contextlib import contextmanager
import inspect
import json

from mcp import Client
import pytest

from src import server
from src.cad_database import CADDatabase
from src.cad_tools import utility_tools
from src.cad_understanding.common import store_validation_report
from src.cad_understanding.plan_contract import SAFE_PLAN_OPS, argument_model
from src.operation_result import OperationText
from src.scan_state import ScanPage
from src.tool_catalog import AGENT_TOOLS
from src.tool_routing import ToolRouter

OPTIONS = {
    "detail_level": "full",
    "include_bounding_boxes": False,
    "capture_visual_geometry": False,
    "derive_topology": False,
    "topology_detail": "none",
}
RESTART = {"clear_db": True, "clear_annotations": False, "clear_understanding": False, "offset": 0}


@pytest.fixture
def router(monkeypatch):
    index = ToolRouter()
    index.routes.update(utility_tools._router.routes)
    index.disabled.update(utility_tools._router.disabled)
    monkeypatch.setattr(utility_tools, "_router", index)
    monkeypatch.delenv("CAD_MCP_TOOLS_EXCLUDE", raising=False)
    return index


@pytest.fixture
def db(tmp_path, monkeypatch):
    local = CADDatabase(str(tmp_path / "route.db"))
    local.configure_context(
        workspace_root=str(tmp_path),
        drawing_name="test.dwg",
        thread_id="one",
        conversation_id="conversation",
    )
    monkeypatch.setattr(utility_tools, "db", local)
    return local


def _complete_scan(db):
    db.upsert_entities_batch([], scan=ScanPage(0, 0, 0, 0, OPTIONS, "replace"))
    assert db.get_scan_state()["complete"]


def _publish(db, count):
    report = {"generated_at": "2026-01-01", "issue_count": count, "passed": not count}
    assert store_validation_report(db, report, expected_scan=db.get_scan_state())


def _route(intent, state="auto"):
    receipt = utility_tools.recommend_cad_tools(intent, drawing_state=state)
    assert isinstance(receipt, OperationText) and receipt.ok
    return receipt.fields["route"]


def test_continuation_uses_the_saved_capture_options_and_never_dispatches(monkeypatch):
    scan = ScanPage(12, 0, 3, 3, OPTIONS, "replace", "page-one").advance({})
    monkeypatch.setattr(utility_tools.db, "get_scan_state", lambda: scan)
    monkeypatch.setattr(server.query_tools, "scan_all_entities", lambda **kwargs: pytest.fail("Scan dispatched"))
    for intent in ["下一步", "生成修复方案", "compile_cad_workflow", "find duplicate lines", "get_entity_statistics"]:
        route = _route(intent)
        assert route["drawing_state"] == "partial" and route["stage"] == "scan"
        assert route["missing_evidence"] == ["complete_scan"]
        assert route["next_action"] == {
            "tool": "scan_all_entities",
            "arguments": {**RESTART, **OPTIONS, "scan_id": "page-one", "offset": 3},
        }
    assert _route("重新扫描")["next_action"]["arguments"] == RESTART
    assert _route("按句柄局部刷新")["missing_evidence"] == ["target_handles"]
    assert _route("复制所选对象")["next_action"] == {"tool": "get_current_selection", "arguments": {}}


@pytest.mark.parametrize(
    "change",
    [
        {"mode": "merge"},
        {"mode": "handles"},
        {"next_offset": None},
        {"total_available": 2},
        {"truncated": False},
        {"saved": 2},
        {"skipped": 1},
        {"scan_id": ""},
        {"stale": True},
        {"options": {}},
        {"options": {**OPTIONS, "detail_level": "unknown"}},
        {"options": {**OPTIONS, "derive_topology": 1}},
        {"options": {**OPTIONS, "clear_annotations": True}},
    ],
)
def test_cannot_resume_inconsistent_partial_scan(monkeypatch, change):
    page = ScanPage(12, 0, 3, 3, OPTIONS, "replace").advance({})
    monkeypatch.setattr(utility_tools.db, "get_scan_state", lambda: {**page, **change})
    route = _route("validate_geometry")
    assert route["target_tool"] == "validate_geometry"
    assert route["next_action"] == {"tool": "scan_all_entities", "arguments": RESTART}


def test_repair_advice_tracks_report_revision_thread_and_coverage(db):
    intent = "生成修复方案"
    assert _route(intent)["stage"] == "scan"
    _complete_scan(db)
    assert _route(intent)["next_action"] == {"tool": "validate_geometry", "arguments": {}}
    with db._conn() as conn:
        assert not db._table_exists(conn, "cad_validation_reports")
    _publish(db, 1)
    assert _route(intent)["next_action"] == {"tool": "propose_repair_plan", "arguments": {"issue_ids": []}}
    db.configure_context(thread_id="two")
    assert _route(intent)["missing_evidence"] == ["current_validation_report"]
    _publish(db, 0)
    assert _route(intent)["next_action"] == {"tool": "get_validation_report", "arguments": {}}
    db.configure_context(thread_id="one")
    assert _route(intent)["stage"] == "ready"
    _complete_scan(db)
    assert _route(intent)["stage"] == "validate"
    db.mark_scan_stale()
    assert _route(intent)["drawing_state"] == "stale" and _route(intent)["stage"] == "scan"


def test_discovery_reads_only_required_local_scalars(db, monkeypatch):
    _complete_scan(db)
    _publish(db, 7)
    statements = []
    connect = db._conn

    @contextmanager
    def traced():
        with connect() as conn:
            conn.set_trace_callback(statements.append)
            yield conn

    monkeypatch.setattr(db, "_conn", traced)
    assert _route("draw_circle", "new")["stage"] == "prepare"
    assert not statements
    assert _route("draw_circle")["target_tool"] == "draw_circle"
    assert len(statements) == 1 and statements[0].startswith("SELECT scan_state")
    statements.clear()
    assert _route("propose_repair_plan")["stage"] == "ready"
    assert len(statements) <= 3 and statements[-1].startswith("SELECT issue_count ")
    assert not any("SELECT *" in s or "cad_entities" in s or "issues" in s for s in statements)


@pytest.mark.parametrize(
    ("goal", "state", "disabled"),
    [
        ("生成修复方案", "partial", "scan_all_entities"),
        ("生成修复方案", "unscanned", "validate_geometry"),
        ("生成修复方案", "scanned", "validate_geometry"),
        ("复制所选对象", "new", "get_current_selection"),
        ("execute_cad_plan", "scanned", "dry_run_cad_plan"),
        ("draw_circle", "new", "get_tool_help"),
        ("SEND_COMMAND", "new", "send_command"),
        ("undo", "new", "undo"),
    ],
)
def test_blocked_actions_do_not_leak_unavailable_tools(router, goal, state, disabled):
    router.disable(disabled)
    receipt = router.recommend(goal, 8, state)
    route = receipt.fields["route"]
    assert route["stage"] == "blocked" and route["next_action"] is None
    assert disabled not in str(receipt).casefold()
    assert disabled not in json.dumps(route).casefold()
    assert disabled not in router.help(disabled).casefold()


@pytest.mark.parametrize("compact", [True, False])
def test_every_named_goal_yields_a_registered_action_with_valid_arguments(router, compact):
    if compact:
        for name in router.routes.keys() - AGENT_TOOLS:
            router.disable(name)
    for goal in router.routes:
        for state in ["new", "unscanned", "partial", "stale", "scanned"]:
            receipt = router.recommend(goal, 1, state)
            route = receipt.fields["route"]
            assert route["target_tool"] == goal and route["candidates"] == [goal]
            assert router.visible(receipt)
            action = route["next_action"]
            assert action["tool"] in router.routes
            assert action["tool"] not in {"execute_cad_plan", "send_command", "delete_entities"}
            inspect.signature(getattr(server, action["tool"])).bind(None, **action["arguments"])


def test_distinguishes_preparation_execution_recovery_and_unknown_goal(router):
    assert _route("法兰设计", "new")["missing_evidence"] == ["design_spec"]
    assert _route("执行计划", "new")["next_action"]["arguments"] == {"tool_name": "validate_cad_plan"}
    for intent in ("执行计划超时", "inspect interrupted plan", "上次计划"):
        assert _route(intent, "new")["next_action"] == {"tool": "get_cad_plan_run", "arguments": {}}
    assert _route("unrelated-unknown-request", "new")["stage"] == "unmatched"
    assert _route("", "new")["next_action"] is None


@pytest.mark.parametrize("compact", [True, False])
def test_flange_creation_and_design_changes_have_distinct_evidence(router, compact):
    if compact:
        for name in router.routes.keys() - AGENT_TOOLS:
            router.disable(name)
    create = [
        "生成一个法兰",
        "画一个八孔法兰",
        "绘制有八个安装孔的法兰",
        "生成法兰并标注孔径",
        "Generate a flange",
        "Create a flange with 8 mounting holes",
        "design an eight-hole flange",
    ]
    edit = [
        "把 8 个安装孔从 Ø9 改成 Ø10，孔心不动。外缘、轮毂和中心孔都保留。",
        "把螺栓孔从9改到10，保持原孔心",
        "改安装孔直径",
        "修改8个孔的直径",
        "平移孔阵列但孔径不变",
        "调整安装孔的孔位，孔径不变",
        "把指定图层的孔径从9改为10",
        "Enlarge the eight mounting holes from Ø9 to Ø10. Keep their centers fixed. Leave the rim, hub and bore alone.",
        "Resize mounting holes",
        "Resize holes on layer M-HOLES",
        "Change the holes from 9 mm to 10 mm at fixed centers",
        "modify hole diameter",
        "Move the hole grid 10 mm while keeping diameters",
    ]
    for intent in create + edit:
        first = router.recommend(intent, 1, "unscanned").fields["route"]
        assert first["target_tool"] == "compile_cad_workflow", intent
        assert first["next_action"]["tool"] == "scan_all_entities"
        route = router.recommend(intent, 1, "scanned").fields["route"]
        assert route["next_action"] == {"tool": "get_tool_help", "arguments": {"tool_name": "compile_cad_workflow"}}
        assert route["missing_evidence"] == (
            ["design_spec", "bindings", "binding_id"] if intent in edit else ["design_spec"]
        )


@pytest.mark.parametrize(
    ("intent", "tool"),
    [
        ("沿圆周均布12个螺栓孔", "array_polar"),
        ("array 12 bolt holes on a circle", "array_polar"),
        ("矩形孔阵列", "array_rectangular"),
        ("draw a hole grid", "array_rectangular"),
        ("标注安装孔直径", "add_diametric_dimension"),
        ("给孔标注孔径", "add_diametric_dimension"),
        ("dimension hole diameter", "add_diametric_dimension"),
        ("修改实体颜色", "set_entity_properties"),
    ],
)
def test_ordinary_arrays_and_dimensions_keep_their_specialized_tools(router, intent, tool):
    assert router.rank(intent, "scanned")[0] == tool


def test_compiler_does_not_claim_assembly_annotation_or_property_changes(router):
    for intent in (
        "绘制法兰联轴器装配图",
        "生成三维法兰",
        "移动安装孔的尺寸标注",
        "修改孔的颜色",
        "draw a 3D flange",
        "draw dimensions on the flange",
        "move the dimension for the mounting holes",
        "change the hole diameter annotation",
    ):
        assert "compile_cad_workflow" not in router.rank(intent, "scanned")
    router.disable("compile_cad_workflow")
    result = router.recommend("生成法兰", 8, "scanned")
    assert "compile_cad_workflow" not in str(result) + json.dumps(result.fields)


def test_nested_contract_matches_every_live_signature_even_in_compact_profile(router):
    for name in router.routes.keys() - AGENT_TOOLS:
        router.disable(name)
    assert "draw_donut" not in router.routes
    for op in SAFE_PLAN_OPS:
        receipt = utility_tools.plan_operation_help(op)
        assert receipt.ok and "nested CADPlan operation" in receipt
        contract = receipt.fields["plan_operation"]
        assert contract["op"] == op
        assert contract["input_schema"] == argument_model(op).model_json_schema()
        assert contract["save_as_allowed"] is (contract["output_cardinality"] != "none")
        assert {"circle", "center", "start_point", "end_point", "exists"} <= set(contract["postconditions"])
        assert set(contract["preserve_properties"]) == set(contract["postconditions"]) - {"exists"}
        assert "preconditions" in receipt and "preserve" in receipt


@pytest.mark.parametrize(
    ("name", "inputs", "output"),
    [
        ("draw_circle", {}, "one"),
        ("draw_donut", {}, "many"),
        ("offset_entity", {"handle": "one"}, "many"),
        ("format_table", {"table_handle": "one"}, "one"),
        ("delete_entities", {"handles": "many"}, "none"),
        ("create_block", {"entity_handles": "many"}, "none"),
        ("add_hatch", {"boundary_handles": "many"}, "one"),
        ("hatch_add_boundary", {"handle": "one", "boundary_handles": "many"}, "one"),
    ],
)
def test_contract_identifies_handle_shapes(name, inputs, output):
    contract = utility_tools.plan_operation_help(name).fields["plan_operation"]
    assert contract["handle_inputs"] == inputs
    assert contract["output_cardinality"] == output


def test_operation_lookup_is_exact_and_respects_exclusions(router, monkeypatch):
    monkeypatch.setenv("CAD_MCP_TOOLS_EXCLUDE", "draw_line,draw_circle copy_entity")
    for name in ["draw_line", "draw_circle", "copy_entity", "SEND_COMMAND", "draw_", "DRAW_RECTANGLE", "../", ""]:
        receipt = utility_tools.plan_operation_help(name)
        assert not receipt.ok and not receipt.fields
    router.disable("execute_cad_plan")
    router.disable("validate_cad_plan")
    assert utility_tools.plan_operation_help("draw_rectangle").ok
    router.disable("dry_run_cad_plan")
    assert not utility_tools.plan_operation_help("draw_rectangle").ok


def test_native_discovery_preserves_text_and_exposes_one_contract(router, db):
    async def exercise():
        async with Client(server.mcp, mode="2026-07-28", raise_exceptions=True) as client:
            goal = await client.call_tool("recommend_cad_tools", {"intent": "生成修复方案"})
            help_result = await client.call_tool("get_tool_help", {"tool_name": "cadplan.draw_circle"})
            invalid = await client.call_tool("get_tool_help", {"tool_name": "cadplan.send_command"})
            return goal, help_result, invalid

    goal, help_result, invalid = asyncio.run(exercise())
    assert not goal.is_error and not help_result.is_error and invalid.is_error
    assert "1. propose_repair_plan" in goal.structured_content["result"]
    assert goal.structured_content["route"]["stage"] == "scan"
    assert "draw_circle" in help_result.structured_content["result"]
    contract = help_result.structured_content["plan_operation"]
    assert set(contract["input_schema"]["required"]) == {"center_x", "center_y", "radius"}
    assert "draw_line" not in json.dumps(help_result.structured_content)
