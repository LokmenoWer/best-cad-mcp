"""Exercise the bilingual guide with real session IDs, SQLite scans and a simulated drawing."""
import asyncio
import inspect
import json
from pathlib import Path
import re

import pytest

from cad_samples import bind_design, circle, join_centers, line, polyline, scan, wire
from src import server
from src.cad_tools import utility_tools
from src.cad_understanding import plan, view_grounding, workflow
from src.cad_understanding.geometry_refs import GeometryRef, resolve_geometry_refs
from src.tool_catalog import AGENT_INSTRUCTIONS, AGENT_TOOLS

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def example():
    guide = (ROOT / "docs/reviewed-cad-plans.md").read_text(encoding="utf-8")
    blocks = re.findall(r"<!-- case ([a-z-]+) -->\s*```json\n(.*?)\n```", guide, re.DOTALL)
    assert len(blocks) == guide.count("```json") == len(dict(blocks))
    values = {key: json.loads(body) for key, body in blocks}

    def get(key, db, **replacements):
        context = {"dwg_example": db.get_context().drawing_id, "scan_example": db.get_scan_state().get("scan_id"),
                   **replacements}

        def fill(v):
            if isinstance(v, dict):
                return {k: fill(x) for k, x in v.items()}
            if isinstance(v, list):
                return [fill(x) for x in v]
            return context.get(v, v)
        return fill(values[key])
    return get


def test_help_opt_in_at_tail_and_available_under_agent():
    tails = {
        "compile_cad_workflow": [("patch", None), ("replan_from", None)],
        "list_spatial_annotations": [("include_validity", False)], "explain_entity": [("include_validity", False)],
    }
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    for name, tail in tails.items():
        signature = inspect.signature(getattr(server, name))
        assert [(p.name, p.default) for p in signature.parameters.values()][-len(tail):] == tail
        for arg, _ in tail:
            assert arg in tools[name].description
    assert all(key in tools["validate_cad_plan"].description for key in ("geometry_refs", "parameters", "derived"))
    assert all("reviewed_plan" in tools[key].description for key in ("dry_run_cad_plan", "execute_cad_plan"))
    assert "recovery" in tools["get_cad_plan_run"].description
    for name in ("draw_line", "draw_circle", "move_entity", "add_linear_dimension"):
        assert "ref_args" in str(utility_tools.plan_operation_help(name))
    assert "reviewed_plan" in AGENT_INSTRUCTIONS and "replan_from" in AGENT_INSTRUCTIONS
    assert not {t for t in tools.keys() - AGENT_TOOLS if re.search(rf"\b{t}\b", AGENT_INSTRUCTIONS)}
    for filename in ("README.md", "README.zh-CN.md"):
        text = (ROOT / filename).read_text(encoding="utf-8")
        assert "docs/reviewed-cad-plans.md" in text
        assert all(k in text for k in ("include_validity", "geometry_refs", "reviewed_plan", "replan_from"))


def test_old_reference_dimension_move_and_parameter_examples(example, native_drawing):
    scene = native_drawing
    db = scene.db
    join_centers(scene)
    old = wire("dry_run_cad_plan", **example("old", db))["data"]
    assert "reviewed_plan" not in old and "geometry" not in old
    args = example("join", db)
    data = wire("dry_run_cad_plan", **args)["data"]
    assert data["steps"][0]["args"] == old["steps"][0]["args"]
    for key in ("dimension", "move", "parameters", "read-length"):
        result = plan.dry_run_cad_plan(**example(key, db))
        assert result["ok"] and result["data"]["reviewed_plan"], result
    assert plan.dry_run_cad_plan(**example("parameters", db))["data"]["steps"][0]["args"]["radius"] == 390
    for key in ("bad-join", "bad-dimension", "bad-move", "bad-parameters", "bad-length"):
        assert not plan.validate_cad_plan(**example(key, db))["ok"]
    scan(db, [line("A1"), line("B2", (5, -5, 0), (5, 5, 0))])
    assert plan.dry_run_cad_plan(**example("cross", db))["data"]["steps"][0]["args"]["center_x"] == 5
    assert not plan.validate_cad_plan(**example("bad-cross", db))["ok"]
    assert not scene.writes and not scene.doc.HandleToObject.called


def test_source_examples_use_real_private_receipts(example, synthetic_view, cad_cache, tmp_path):
    db = cad_cache
    scan(db, [circle()])
    snapshot = view_grounding.export_view_image_with_mapping(str(tmp_path / "guide.png"), database=db)["data"]["snapshot"]
    overlay = example("overlay", db, snapshot_example=snapshot["snapshot_id"])
    assert resolve_geometry_refs({"c": overlay}, db)["data"]["results"]["c"]["value"] == [30, 40, 0]
    scan(db, [polyline()])
    db.upsert_spatial_annotation("top edge", "primitive", "top", entity_handle="A1", primitive_key="e2")
    for key in ("edge", "annotation"):
        source = example(key, db)
        assert resolve_geometry_refs({"e": source}, db)["data"]["results"]["e"]["value"] == [10, 10, 0]
    assert wire("explain_entity", **example("validity", db))["data"]["related_annotations"][0]["validity"]["status"] == "valid"
    for bad in example("bad-sources", db):
        with pytest.raises(ValueError):
            GeometryRef.model_validate(bad)
    _, identity = bind_design(db)
    item = example("feature", db, binding_example=identity["binding_id"])
    assert resolve_geometry_refs({"f": item}, db)["data"]["results"]["f"]["value"] == [42, 0, 0]


def test_patch_confirmed_state_and_safe_replan_examples(example, native_drawing):
    scene, db = native_drawing, native_drawing.db
    rows, identity = bind_design(db)
    for row in rows:
        scene.circle(row["handle"], *row["geometry"]["center"][:2], r=4.5)
    ids = {"binding_example": identity["binding_id"]}
    args = example("patch", db, **ids)
    data = wire("compile_cad_workflow", **args)["data"]
    ids["state_example"] = data["patch"]["current_state"]
    confirmed = example("confirmed", db, **ids)
    assert workflow.compile_cad_workflow(database=db, **confirmed)["ok"]
    for key in ("bad-patch", "bad-confirmed"):
        assert not workflow.compile_cad_workflow(database=db, **example(key, db, **ids))["ok"]
    scene.entities["A2"].ScaleEntity.side_effect = RuntimeError("no final receipt")
    stopped = plan.execute_cad_plan(data["plan"], allow_modify=True, request_id="docs", validate_after_plan=False,
                                    rollback_on_error=False)
    assert not stopped["ok"] and len(scene.writes) == 1
    ids["run_example"] = stopped["data"]["run_id"]
    rows[0]["geometry"]["radius"] = 5
    scan(db, rows)
    remaining = wire("compile_cad_workflow", **example("replan", db, **ids))["data"]
    assert remaining["step_count"] == 1 and remaining["plan"]["steps"][0]["args"]["handle"] == "A2"
    assert "reviewed_plan" in wire("dry_run_cad_plan", plan=remaining["plan"])["data"]
    assert not workflow.compile_cad_workflow(database=db, **example("bad-replan", db, **ids))["ok"]
    assert len(scene.writes) == 1


def test_agent_workflow_and_description_recommendations_match_real_registrations(tmp_path):
    import os
    import subprocess
    import sys

    script = """
import json
import runpy

# A fresh interpreter needs the suite's offline COM stubs on hosts without pywin32.
runpy.run_path("tests/conftest.py")

from src import server
print(json.dumps({"workflow":server.cad_workflow_guide(),
                  "descriptions":{t.name:t.description for t in server._registered_tools()}}))
"""
    env = {**os.environ, "CAD_MCP_TOOL_PROFILE": "agent", "CAD_MCP_TOOLS_INCLUDE": "",
           "CAD_MCP_TOOLS_EXCLUDE": "", "CAD_MCP_RUN_LIVE": "0", "CAD_MCP_LOG_LEVEL": "CRITICAL",
           "CAD_MCP_WORKSPACE_ROOT": str(tmp_path), "CAD_MCP_LOG_PATH": str(tmp_path/"test.log")}
    output = subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=env, capture_output=True,
                            text=True, encoding="utf-8", timeout=60)
    assert output.returncode == 0, output.stderr
    payload = json.loads(output.stdout.strip().splitlines()[-1])
    descriptions = payload["descriptions"]
    assert set(descriptions) == AGENT_TOOLS
    names = {t.name for t in server._registered_tools()} | set(server._DISABLED_TOOL_NAMES)
    for name, body in {"workflow": payload["workflow"], **descriptions}.items():
        assert not (set(re.findall(r"\b[a-z_]+\b", body)) & (names - AGENT_TOOLS)), name
    assert "include_validity" in payload["workflow"] and "replan_from" in payload["workflow"]
