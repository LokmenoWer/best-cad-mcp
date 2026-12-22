"""Exercise a failed third hole check, replace the MCP process, and finish the P-018 edit.

Requires a running desktop AutoCAD. Only a fresh copy of the published original
is opened. The deliberate failure disables automatic undo on that copy only.
No process is killed. Leave the desktop idle until both clients finish.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from hashlib import sha256
import json
import math
from pathlib import Path
import shutil
import sys
import tempfile

from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client

from generate_demo import Drawing, HOLES, NEW_DIAMETER, ROOT, SPEC, check_bindings, check_resize, compare, require
from scripts.verify_design_workflow import plan_sizes, verify_display

START = "orbit.stop-after-three"
FINISH = "orbit.complete-remaining"
TARGET = {**SPEC, "hole_diameter": NEW_DIAMETER}
EXPECTED = 525


@asynccontextmanager
async def process(workspace):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "src.server"],
        cwd=ROOT,
        env={
            "CAD_MCP_WORKSPACE_ROOT": str(workspace),
            "CAD_MCP_LOG_PATH": str(workspace / "server.log"),
            "CAD_MCP_TOOL_PROFILE": "full",
            "CAD_MCP_CONVERSATION_ID": "p018",
            "CAD_MCP_THREAD_ID": "continuation",
            "PYTHONUTF8": "1",
        },
    )
    async with Client(stdio_client(params), mode="2026-07-28", read_timeout_seconds=240) as client:
        yield Drawing(client)


def interrupted_request(plan):
    """Use a false postcondition so the third change has no success receipt."""
    probe = deepcopy(plan)
    steps = probe["steps"]
    require(len(steps) == 8, "Expected eight independent edits.")
    third = steps[2]
    original = next(c for c in probe["preconditions"] if c["target"] == third["args"]["handle"])
    require(original["type"] == "circle" and original["value"]["radius"] == 4.5, original)
    third["postconditions"] = [deepcopy(original)]
    return {"plan": probe, "request_id": START, "allow_modify": True, "rollback_on_error": False}


def check_receipt(data):
    run, steps = data["run"], data["steps"]
    require(run["status"] == "failed" and run["completed_steps"] == 2, run)
    require(run["needs_rescan"] and not run["replay_allowed"], run)
    states = [step["status"] for step in steps]
    require(states == ["read_back", "read_back", "unconfirmed", *(["not_started"] * 5)], states)
    return states


def check_remainder(plan, original, finished):
    """An acknowledged write and a physically completed write need not coincide."""
    expected = {step["args"]["handle"]: step for step in original["steps"]}
    require(len(finished) == 3 and set(finished) <= expected.keys(), finished)
    pending = set(expected) - set(finished)
    steps = plan["steps"]
    require(len(steps) == len(pending) == 5, "Expected exactly five remaining scales.")
    for step in steps:
        handle = step["args"]["handle"]
        require(step["op"] == "scale_entity" and handle in pending, step)
        require(step["args"] == expected[handle]["args"], step)
        pending.remove(handle)
    require(not pending, pending)


def check_missing_bindings(result):
    require(
        isinstance(result, dict)
        and result.get("data", {}).get("status") == "blocked"
        and "Unmatched circles" in result.get("message", ""),
        result,
    )


async def inspect_holes(cad, bindings, old):
    finished = []
    for name in HOLES:
        handle = bindings[name]
        item = await cad.call("get_entity_properties", handle=handle)
        geometry = item.get("properties", item)
        require(geometry["handle"] == handle and geometry["center"] == old[name]["center"], geometry)
        radius = geometry["radius"]
        if math.isclose(radius, 5, rel_tol=0, abs_tol=1e-8):
            finished.append(handle)
        else:
            require(math.isclose(radius, 4.5, rel_tol=0, abs_tol=1e-8), geometry)
    return finished


async def start(cad, path):
    ready = await cad.call("check_runtime_environment", check_autocad=True)
    require(ready["ok"], "A running, idle AutoCAD desktop is required.")
    require((await cad.call("is_autocad_idle"))["is_quiescent"], "Finish the current command first.")
    require((await cad.call("list_open_documents"))["count"] == 0, "Use an empty AutoCAD session.")
    await cad.call("open_drawing", filepath=str(path))
    cad.active = path
    info = await cad.inspect()
    require(info["units"] == 4 and info["entity_count"] == EXPECTED, "Unexpected template or model.")
    require((await cad.call("get_active_space_info"))["active_space"] == 1, "Model space required.")
    require(await cad.scan() == EXPECTED, "Incomplete baseline.")
    baseline = (await cad.call("compile_cad_workflow", spec=SPEC))["data"]
    require(baseline["status"] == "satisfied", baseline)
    refs = {k: baseline[k] for k in ("bindings", "binding_id")}
    bindings = refs["bindings"]
    check_bindings(bindings)
    original = await cad.record(path.with_name("initial.dwg"), bindings)
    edit = (await cad.call("compile_cad_workflow", spec=TARGET, **refs))["data"]["plan"]
    check_resize(edit, bindings, original[1])
    display = await verify_display(cad, edit, [bindings[name] for name in HOLES])
    request = interrupted_request(edit)
    plan = request["plan"]
    require((await cad.call("validate_cad_plan", plan=plan))["ok"], "Plan validation failed.")
    require((await cad.call("dry_run_cad_plan", plan=plan))["ok"], "Preview failed.")
    result = (await cad.call("execute_cad_plan", expect_error=True, **request))["data"]
    require(result["failed_step"]["step_id"] == plan["steps"][2]["step_id"], result)
    require(result["postconditions"][-1]["ok"] is False and not result["rollback_status"], result)
    require(result["transaction_status"]["end"]["ok"], result)
    return refs, original, request, display


async def finish(cad, path, refs, original, request, display):
    require((await cad.call("check_runtime_environment", check_autocad=True))["ok"], "Reconnect failed.")
    require((await cad.call("is_autocad_idle"))["is_quiescent"], "AutoCAD is not idle.")
    cad.active = path
    require((await cad.inspect())["entity_count"] == EXPECTED, "Unexpected active document.")
    bindings = refs["bindings"]
    history = (await cad.call("get_cad_plan_run", request_id=START))["data"]
    states = check_receipt(history)
    actual = await inspect_holes(cad, bindings, original[1])
    require(actual == [s["args"]["handle"] for s in request["plan"]["steps"][:3]], actual)
    repeat = await cad.call("execute_cad_plan", expect_error=True, **request)
    require(repeat["data"]["error_code"] == "duplicate_request", repeat)
    require(await inspect_holes(cad, bindings, original[1]) == actual, "Duplicate altered the drawing.")
    stale = await cad.call("compile_cad_workflow", spec=SPEC, expect_error=True)
    require(stale["data"]["status"] == "blocked", stale)
    require(await cad.scan() == EXPECTED, "Rescan failed.")
    blocked = await cad.call("compile_cad_workflow", spec=TARGET, expect_error=True)
    check_missing_bindings(blocked)
    delta = (await cad.call("compile_cad_workflow", spec=TARGET, **refs))["data"]
    check_remainder(delta["plan"], request["plan"], actual)
    keep = [bindings[role] for role in delta["changes"]["keep"]]
    require(len(keep) == 6 and set(actual) <= set(keep), keep)
    require({p["target"] for p in delta["plan"]["preserve"]} == set(keep), "Missing protection for kept circles.")
    ref = (await cad.call("compile_cad_workflow", spec=TARGET, compact=True, **refs))["data"]["plan"]
    remaining_display = await verify_display(cad, ref, [bindings[name] for name in delta["changes"]["update"]])
    outcome = await cad.execute(delta["plan"], FINISH, reference=ref)
    checks = outcome["preservation_checks"]
    require(len(checks) == len(keep) and all(c["ok"] for c in checks), checks)
    await cad.call("save_drawing")
    await cad.call("close_drawing", filepath=str(path))
    cad.active = None
    await cad.call("open_drawing", filepath=str(path))
    cad.active = path
    require(await cad.scan() == EXPECTED, "Incomplete final scan.")
    final = (await cad.call("compile_cad_workflow", spec=TARGET))["data"]
    require(final["status"] == "satisfied" and final["step_count"] == 0 and final["bindings"] == bindings, final)
    new = await cad.record(path.with_name("finished.dwg"), bindings)
    diff = compare(original, new, bindings)
    return {
        "mechanism": "Fail the postcondition after scale 3, close the MCP process and connect from a new one.",
        "rollback_on_error": False,
        "recorded_steps": states,
        "radius_5_before_resume": actual,
        "duplicate_request_refused": True,
        "stale_scan_refused": True,
        "unbound_request_refused": True,
        "resumed_handles": [s["args"]["handle"] for s in delta["plan"]["steps"]],
        "target_display": {"initial": display, "resume": remaining_display},
        "compact_resume": plan_sizes(delta["plan"], ref),
        "protected_during_resume": sorted(keep),
        "reopened_steps": final["step_count"],
        "verified": {key: diff[key] for key in ("entities", "unchanged", "changed", "max_hole_center_shift_mm")},
    }


async def verify(folder, workspace):
    original = Path(__file__).with_name("orbit-09.dwg")
    evidence = json.loads((ROOT / "docs/evidence/v1.10.0/native-dwg.json").read_bytes())
    fingerprint = evidence["cover"]["sha256"][original.name]
    path = folder / "recovery.dwg"
    with original.open("rb") as src, path.open("xb") as dest:
        shutil.copyfileobj(src, dest)
    require(sha256(path.read_bytes()).hexdigest() == fingerprint, "Unexpected P-018 source.")
    async with process(workspace) as first:
        saved = await start(first, path)
    async with process(workspace) as second:
        result = await finish(second, path, *saved)
        await second.call("close_drawing", filepath=str(path))
    require(sha256(original.read_bytes()).hexdigest() == fingerprint, "Original file changed.")
    return {"source_sha256": fingerprint, **result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    folder = parser.parse_args().output_dir.resolve()
    folder.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="orbit-resume-") as tmp:
        result = asyncio.run(verify(folder, Path(tmp)))
    with (folder / "report.json").open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(result, indent=2) + "\n")
    print("Verified the third write before applying the remaining five.")


if __name__ == "__main__":
    main()
