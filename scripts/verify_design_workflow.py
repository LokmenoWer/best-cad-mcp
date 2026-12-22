"""Exercise real AutoCAD through MCP in a newly created drawing, then reopen and remeasure it."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import tempfile
import time
from pathlib import Path

from mcp import Client

ROOT = Path(__file__).resolve().parents[1]
SPEC = {
    "kind": "flange",
    "center": [100, 80],
    "layer": "M-FLANGE",
    "outer_diameter": 116,
    "hub_diameter": 54,
    "bore_diameter": 40,
    "pitch_diameter": 84,
    "count": 8,
    "hole_diameter": 9,
    "start_angle": 22.5,
}


def require(ok, message):
    if not ok:
        raise RuntimeError(str(message)[:1200])


class Session:
    def __init__(self, client):
        self.client = client
        self.active = None
        self.timeline = []

    async def call(self, tool, *, expect_error=False, **args):
        start = time.perf_counter()
        result = await self.client.call_tool(tool, args)
        self.timeline.append(
            {
                "tool": tool,
                "ms": round((time.perf_counter() - start) * 1000, 1),
                "is_error": bool(result.is_error),
                **({"expected_error": True} if expect_error else {}),
            }
        )
        structured = result.structured_content or {}
        payload = structured.get("result", result.content[0].text if result.content else "")
        if bool(result.is_error) != expect_error:
            if isinstance(payload, dict):
                data = payload.get("data", {})
                report = (
                    data.get("after_artifacts", {}).get("validation", {}).get("data", {}).get("validation_report", {})
                )
                violations = [item for item in report.get("issues", []) if item.get("severity") in {"high", "critical"}]
                detail = [
                    payload.get("message"),
                    data.get("snapshot", {}).get("export_message") if isinstance(data.get("snapshot"), dict) else None,
                    (payload.get("warnings") or [])[:2],
                    violations[:2],
                    data.get("phase"),
                    data.get("failed_step"),
                    data.get("failed_result"),
                    data.get("transaction_status"),
                    data.get("rollback_status"),
                    data.get("errors"),
                ]
            else:
                detail = payload
            raise RuntimeError(f"{tool}: {str(detail)[:1600]}")
        if tool == "scan_all_entities" and not expect_error:
            return structured["scan"]
        if isinstance(payload, str) and payload.lstrip().startswith("{"):
            payload = json.loads(payload)
        return payload

    async def inspect(self):
        info = await self.call("get_document_info")
        if self.active is not None:
            require(
                info.get("full_name") and Path(info["full_name"]).resolve() == self.active, "Active document changed."
            )
        return info

    async def execute(self, plan, request_id, *, reference=None):
        argument = reference if reference is not None else plan
        if reference is not None:
            require(set(reference) == {"workflow_ref"}, "Expected only a short workflow reference.")
            require((await self.call("validate_cad_plan", plan=reference))["ok"], "Reference validation failed")
        require((await self.call("validate_cad_plan", plan=plan))["ok"], "Plan validation failed")
        preview = await self.call("dry_run_cad_plan", plan=plan)
        require(preview["ok"] and len(preview["data"]["steps"]) == len(plan["steps"]), "Incomplete dry-run.")
        if reference is not None:
            actual = await self.call("dry_run_cad_plan", plan=reference)
            require(actual == preview, "The reference changed the proposed edit or guards.")
        await self.inspect()
        result = await self.call("execute_cad_plan", plan=argument, allow_modify=True, request_id=request_id)
        history = (await self.call("get_cad_plan_run", request_id=request_id))["data"]
        require(
            history["run"]["status"] == "completed" and history["run"]["completed_steps"] == len(plan["steps"]), history
        )
        require(all(c["ok"] for c in result["data"]["final_checks"]), "A design condition failed.")
        return result["data"]


async def verify_display(cad, plan, targets):
    """Verify AutoCAD accepted the exact display set with no DBMOD change."""
    await cad.inspect()
    expected = sorted(targets)
    before = await cad.call("get_variable", variable_name="DBMOD")
    require(before.startswith("DBMOD = "), before)
    for mode in ("show", "clear"):
        preview = await cad.call("dry_run_cad_plan", plan=plan, target_display=mode)
        require(preview["ok"], preview)
        require(preview["data"]["target_display"] == {"mode": mode, "handles": expected}, preview)
        require(await cad.call("get_variable", variable_name="DBMOD") == before, "Display changed DBMOD.")
    return {"handles": expected, "show_and_clear_accepted": True, "unchanged_dbmod": int(before.split("=")[1])}


def plan_sizes(plan, reference):
    """Count only the plan value as minified UTF-8 JSON. No protocol framing or model tokenizer."""

    def size(value):
        return len(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode())

    return {"inline_json_bytes": size(plan), "reference_json_bytes": size(reference), "identical_preview": True}


async def verify_rollback(cad: Session, bore: str) -> dict:
    # Deliberately conflict with a protected property on our own disposable drawing.
    plan = {
        "steps": [
            {
                "op": "scale_entity",
                "args": {
                    "handle": bore,
                    "base_point": [100, 80, 0],
                    "scale": 1.1,
                },
            }
        ],
        "preserve": [{"target": bore, "properties": ["circle"]}],
    }
    require((await cad.call("validate_cad_plan", plan=plan))["ok"], "Invalid protection probe.")
    require((await cad.call("dry_run_cad_plan", plan=plan))["ok"], "Probe preview failed.")
    await cad.inspect()
    request_id = "flange.protected"
    rejected = (
        await cad.call("execute_cad_plan", plan=plan, allow_modify=True, request_id=request_id, expect_error=True)
    )["data"]
    check = rejected["preservation_checks"][0]
    require(not check["ok"] and rejected["rollback_status"]["ok"], rejected)
    changed = check["actual"]["radius"]
    original = check["postcondition"]["value"]["radius"]
    require(abs(changed - 22) < 1e-6 and abs(original - 20) < 1e-6, check)
    # The command acknowledgement alone cannot establish that undo took effect.
    deadline = time.monotonic() + 8
    while True:
        try:
            props = await cad.call("get_entity_properties", handle=bore)
            restored = props.get("properties", props).get("radius")
            if restored is not None and abs(original - restored) < 1e-6:
                break
        except RuntimeError:
            if time.monotonic() >= deadline:
                raise
        require(time.monotonic() < deadline, "AutoCAD did not restore the protected bore.")
        await asyncio.sleep(0.2)
    await cad.inspect()
    history = (await cad.call("get_cad_plan_run", request_id=request_id))["data"]
    require(history["run"]["status"] == "rollback_requested", history)
    return {
        "before_radius_mm": original,
        "rejected_radius_mm": changed,
        "restored_radius_mm": restored,
        "status": history["run"]["status"],
    }


async def verify_document_identity(cad: Session, original: Path, copy: Path, design: dict, preview: dict) -> dict:
    """Exercise two actual files with identical entity IDs and geometry in an isolated workspace."""
    bore = design["bindings"]["bore"]
    edit = {"steps": [{"op": "scale_entity", "args": {"handle": bore, "scale": 1.1, "base_point": [100, 80, 0]}}]}
    require((await cad.call("validate_cad_plan", plan=edit))["ok"], "Invalid identity probe.")
    require((await cad.call("dry_run_cad_plan", plan=edit))["ok"], "Identity preview failed.")
    require((await cad.call("validate_cad_plan", plan=preview))["ok"], "Missing reviewed plan.")
    await cad.inspect()
    require(not copy.exists(), "The copy must be a new file.")
    await cad.call("save_drawing", filepath=str(copy))
    cad.active = copy.resolve()
    require((await cad.inspect())["entity_count"] == 11, "The copied file is incomplete.")
    scan = await cad.call("scan_all_entities", detail_level="standard")
    require(scan["complete"] and scan["saved"] == 11, scan)
    other = (await cad.call("compile_cad_workflow", spec=design["spec"]))["data"]
    require(other["bindings"] == design["bindings"] and other["binding_id"] != design["binding_id"], other)
    mismatched = await cad.call(
        "compile_cad_workflow",
        spec=SPEC,
        bindings=design["bindings"],
        binding_id=design["binding_id"],
        expect_error=True,
    )
    require(mismatched["data"]["status"] == "blocked", mismatched)
    wrong_display = await cad.call("dry_run_cad_plan", plan=preview, target_display="show", expect_error=True)
    require(wrong_display["data"]["error_code"] == "target_display_failed", wrong_display)
    wrong_plan = await cad.call(
        "execute_cad_plan", plan=preview, request_id="wrong.drawing", allow_modify=True, expect_error=True
    )
    require(wrong_plan["data"]["error_code"] == "drawing_changed", wrong_plan)
    absent = await cad.call("get_cad_plan_run", request_id="wrong.drawing", expect_error=True)
    require(absent["data"]["error_code"] == "run_not_found", absent)

    # Reconstruct a stale local cache selection while the copy is active in AutoCAD.
    await cad.inspect()
    await cad.call("activate_workspace_drawing", drawing_name=original.name, drawing_path=str(original))
    for attempt in range(2):
        if attempt:
            # A passive information read must not reauthorize the old handles.
            await cad.inspect()
        wrong_display = await cad.call("dry_run_cad_plan", plan=edit, target_display="show", expect_error=True)
        require(wrong_display["data"]["error_code"] == "target_display_failed", wrong_display)
        wrong_handle = await cad.call(
            "execute_cad_plan", plan=edit, request_id="wrong.handle", allow_modify=True, expect_error=True
        )
        require(wrong_handle["data"]["error_code"] == "drawing_changed", wrong_handle)
    await cad.inspect()
    props = await cad.call("get_entity_properties", handle=bore)
    require(abs(props.get("properties", props)["radius"] - 20) < 1e-6, props)
    return {
        "same_handle_count": len(other["bindings"]),
        "binding_reuse_blocked": True,
        "compiled_plan_blocked": True,
        "no_receipt_in_wrong_drawing": True,
        "target_display_rejected_in_copy": {"compiled": 1, "handwritten": 2},
        "stale_cache_handwritten_attempts_blocked": 2,
        "document_read_between_attempts": True,
        "copy_bore_radius_mm": props.get("properties", props)["radius"],
    }


async def verify(client, output: Path) -> dict:
    cad = Session(client)
    ready = await cad.call("check_runtime_environment", check_autocad=True)
    require(ready["ok"], "A running AutoCAD session is required.")
    before = await cad.call("list_open_documents")
    existing = {item["name"] for item in before["documents"]}
    await client.get_prompt("precise_draw_from_spec")
    await cad.call("create_new_drawing")
    info = await cad.inspect()
    require(
        info["name"] not in existing and not info["full_name"] and info["entity_count"] == 0,
        "A new, empty and unsaved DWG is required.",
    )
    space = await cad.call("get_active_space_info")
    require(space["active_space"] == 1, "Model space is required.")
    require(info.get("units") == 4, "Use an AutoCAD template with millimetre units.")
    await cad.call("save_drawing", filepath=str(output))
    cad.active = output.resolve()
    copy = output.with_name("same-handles.dwg")
    try:
        await cad.inspect()
        scan = await cad.call("scan_all_entities", detail_level="standard")
        require(scan["complete"] and scan["saved"] == 0, scan)
        initial = (await cad.call("compile_cad_workflow", spec=SPEC))["data"]
        require(initial["step_count"] == 11, initial)
        creation = await cad.execute(initial["plan"], "flange.create")
        handles = creation["bindings"]
        require(len(handles) == len(set(handles.values())) == 11, handles)
        repeat = (await cad.call("compile_cad_workflow", spec=SPEC))["data"]
        require(repeat["status"] == "satisfied" and repeat["plan"] is None and repeat["bindings"] == handles, repeat)
        duplicate = await cad.call(
            "execute_cad_plan", allow_modify=True, plan=initial["plan"], request_id="flange.create", expect_error=True
        )
        require(duplicate["data"]["error_code"] == "duplicate_request", duplicate)
        require(creation["binding_id"] == repeat["binding_id"], "Feature identity drifted.")
        # A fresh request ID cannot make a plan from an obsolete revision safe.
        await cad.inspect()
        expired = await cad.call(
            "execute_cad_plan", allow_modify=True, plan=initial["plan"], request_id="flange.expired", expect_error=True
        )
        require(expired["data"]["phase"] == "baseline" and expired["data"]["completed_steps"] == [], expired)
        require((await cad.inspect())["entity_count"] == 11, "An expired plan wrote to the drawing.")
        changed = {**SPEC, "hole_diameter": 10}
        delta = (
            await cad.call("compile_cad_workflow", spec=changed, bindings=handles, binding_id=creation["binding_id"])
        )["data"]
        require(delta["step_count"] == 8 and len(delta["changes"]["keep"]) == 3, delta)
        require(all(step["op"] == "scale_entity" for step in delta["plan"]["steps"]), "Unexpected write.")
        require(
            {item["target"] for item in delta["plan"]["preserve"]} == {handles[k] for k in ("rim", "hub", "bore")},
            "Missing preservation checks.",
        )
        short = await cad.call(
            "compile_cad_workflow", spec=changed, bindings=handles, binding_id=creation["binding_id"], compact=True
        )
        ref = short["data"]["plan"]
        displayed = await verify_display(cad, ref, [handles[key] for key in delta["changes"]["update"]])
        update = await cad.execute(delta["plan"], "flange.resize", reference=ref)
        require(update["bindings"] == handles, "A handle changed.")
        require(len(update["preservation_checks"]) == 3 and all(c["ok"] for c in update["preservation_checks"]), update)
        stale = await cad.call("dry_run_cad_plan", plan=ref, expect_error=True)
        require(stale["data"]["error_code"] == "workflow_ref_unavailable", stale)
        undo = await verify_rollback(cad, handles["bore"])
        restored = await cad.call("scan_all_entities", detail_level="standard")
        require(restored["complete"] and restored["saved"] == 11, restored)
        checked = (await cad.call("compile_cad_workflow", spec=changed))["data"]
        require(checked["status"] == "satisfied" and checked["bindings"] == handles, checked)
        await cad.call("zoom_extents")
        await cad.inspect()
        await cad.call("save_drawing")
        await cad.call("close_drawing", filepath=str(output))
        await cad.call("open_drawing", filepath=str(output))
        info = await cad.inspect()
        require(info["entity_count"] == 11, "Unexpected entity count after reopen.")
        page = await cad.call("scan_all_entities", max_entities=4, detail_level="standard")
        pages = [page["saved"]]
        while page["next_offset"] is not None:
            require(len(pages) < 4, "Continuation did not converge.")
            page = await cad.call(
                "scan_all_entities",
                max_entities=4,
                offset=page["next_offset"],
                scan_id=page["scan_id"],
                detail_level="standard",
            )
            pages.append(page["saved"])
        require(page["complete"] and pages == [4, 8, 11], pages)
        final = (await cad.call("compile_cad_workflow", spec=changed))["data"]
        require(final["status"] == "satisfied" and final["bindings"] == handles, final)
        # A save can change file revision. Reconcile the known design before proposing another edit.
        preview = (
            await cad.call(
                "compile_cad_workflow", spec=SPEC, bindings=final["bindings"], binding_id=final["binding_id"]
            )
        )["data"]
        require(preview["step_count"] == 8 and set(preview["changes"]["keep"]) == {"bore", "hub", "rim"}, preview)
        require((await cad.call("dry_run_cad_plan", plan=preview["plan"]))["ok"], "Reopened preview failed.")
        # Independent oracle: read the native diameter and center of every persisted entity.
        radii = {"rim": 58, "bore": 20, "hub": 27}
        errors = []
        for role, handle in handles.items():
            props = await cad.call("get_entity_properties", handle=handle)
            props = props.get("properties", props)
            if role.startswith("hole_"):
                index = int(role[-3:]) - 1
                angle = math.radians(22.5 + index * 45)
                expected = [100 + 42 * math.cos(angle), 80 + 42 * math.sin(angle)]
            else:
                expected = [100, 80]
            require("center" in props and "radius" in props, str(props)[:400])
            require(props.get("normal") == [0, 0, 1] and props.get("layer") == SPEC["layer"], props)
            errors.append(math.dist(props["center"], [*expected, 0]))
            errors.append(abs(props["radius"] - radii.get(role, 5)))
        require(max(errors) < 1e-6, errors)
        validation = await cad.call("validate_geometry")
        report = validation["data"]["validation_report"]
        require(report["passed"], report)
        identity = await verify_document_identity(cad, output, copy, final, preview["plan"])
        return {
            "cross_drawing": identity,
            "units": "mm",
            "kind": "flange",
            "initial_spec": SPEC,
            "final_spec": changed,
            "create_steps": initial["step_count"],
            "repeat_steps": repeat["step_count"],
            "duplicate_request_refused": True,
            "expired_plan_refused": True,
            "normal_and_layer_checked": True,
            "edit_steps": delta["step_count"],
            "target_display": displayed,
            "compact_resize": {**plan_sizes(delta["plan"], ref), "stale_reference_refused": True},
            "protection_probe": undo,
            "unchanged_features": delta["changes"]["keep"],
            "preserved_handles": len(handles),
            "bindings": handles,
            "saved_and_reopened": True,
            "reopened_reverse_preview_steps": preview["step_count"],
            "scan_pages_cumulative": pages,
            "native_max_error_mm": max(errors),
            "validation_passed": report["passed"],
            "issue_count": report["issue_count"],
            "issues": [{"type": issue["issue_type"], "severity": issue["severity"]} for issue in report["issues"]],
            "timeline": cad.timeline,
        }
    finally:
        opened = await cad.call("list_open_documents")
        for path in (output, copy):
            if any(item.get("full_name") and Path(item["full_name"]).resolve() == path for item in opened["documents"]):
                await cad.call("close_drawing", filepath=str(path), save=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", required=True, type=Path, help="A new output directory for the isolated DWG.")
    args = parser.parse_args()
    target = args.output_dir.resolve()
    target.mkdir(parents=True, exist_ok=False)
    sys.path.insert(0, str(ROOT))
    with tempfile.TemporaryDirectory(prefix="cad-mcp-live-") as tmp:
        os.environ.update(
            CAD_MCP_WORKSPACE_ROOT=tmp,
            CAD_MCP_LOG_PATH=str(Path(tmp) / "workflow.log"),
            CAD_MCP_TOOL_PROFILE="full",
            CAD_MCP_LOG_LEVEL="WARNING",
        )
        from src import server
        import logging

        async def run():
            async with Client(server.mcp, mode="2026-07-28", raise_exceptions=True) as client:
                return await verify(client, target / "flange.dwg")

        try:
            report = asyncio.run(run())
            report["version"] = server.mcp.version
            (target / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
            print(json.dumps({k: v for k, v in report.items() if k not in ("timeline", "bindings")}, indent=2))
        finally:
            logging.shutdown()


if __name__ == "__main__":
    main()
