"""Change, move and clear the P-018 bore label in an isolated AutoCAD copy.

Run with a new output directory and no user documents open. The conflicting
literal must roll back before any edited drawing is saved or plotted.
"""

from __future__ import annotations

import argparse
import asyncio
from hashlib import sha256
import json
import math
from pathlib import Path
import shutil
import tempfile
import time

from pypdf import PdfReader

from generate_demo import ROOT, require
from verify_continuation import process

DIM = "1EA"
BORE = "96"
MEASURE = 40.0
MOVED = [333.5, 179.64, 0.0]


def plotted_bore(pdf):
    """Locate the four cubic quarters of the actual bore on the A1 plot, independently of its label."""
    (page,) = PdfReader(pdf).pages
    ops = page.get_contents().operations
    (matrix,) = [args for args, op in ops if op == b"cm"]
    sx, xy, yx, sy, tx, ty = map(float, matrix)
    require(page.user_unit == 1 and not page.rotation and sx == sy and sx > 0 and xy == yx == 0, matrix)
    factor = 25.4 / 72
    for dimension, mm in ((page.mediabox.width, 841), (page.mediabox.height, 594)):
        require(abs(float(dimension) * factor - mm) < 0.2, "Unexpected paper size.")
    matches = []
    for i, (values, op) in enumerate(ops):
        if op != b"m" or [cmd for _, cmd in ops[i : i + 6]] != [b"m", b"c", b"c", b"c", b"c", b"S"]:
            continue
        east, north, west, south, end = [pair[-2:] for pair, _ in ops[i : i + 5]]
        if east != end or west[1] != east[1] or north[0] != south[0]:
            continue
        x = (north[0] * sx + tx) * factor
        y = (east[1] * sy + ty) * factor
        if math.dist((x, y), (679, 368)) < 0.3:
            width = (east[0] - west[0]) * sx * factor
            height = (north[1] - south[1]) * sy * factor
            if abs(width - 80) < 0.1 and abs(height - width) < 0.1:
                matches.append(round(width, 4))
    require(len(matches) == 1, f"Expected a single 80 mm bore path on paper, found {matches}.")
    return matches[0]


def check_pair(dim, bore, label, position):
    require(dim["handle"] == DIM and dim["entity_type"] == "AcDbDiametricDimension", dim)
    require(dim["text_override"] == label and math.dist(dim["text_position"], position) <= 1e-6, dim)
    require(dim["text_movement"] == 2 and math.dist(dim["normal"], [0, 0, 1]) <= 1e-6, dim)
    require(bore["handle"] == BORE and bore["object_name"] == "AcDbCircle", bore)
    require(bore["layer"] == "M-FLANGE" and math.dist(bore["center"], [339.5, 184, 0]) <= 1e-6, bore)
    diameter = 2 * bore["radius"]
    require(abs(diameter - MEASURE) <= 1e-6 and abs(dim["measurement"] - diameter) <= 1e-6, (dim, bore))
    return {
        "text_override": label,
        "text_position": dim["text_position"],
        "measurement_mm": dim["measurement"],
        "bore_diameter_mm": diameter,
    }


def label_plan(before, after, point):
    def check(kind, value):
        return {"target": DIM, "type": kind, "value": value}

    return {
        "preconditions": [check("measurement", MEASURE), check("text_override", before)],
        "steps": [
            {"op": "set_dimension_text_override", "args": {"handle": DIM, "text": after}},
            {
                "op": "set_dimension_text_position",
                "args": {"handle": DIM, "text_x": point[0], "text_y": point[1], "text_z": point[2]},
            },
        ],
        "preserve": [
            {"target": BORE, "properties": ["circle"]},
            {"target": DIM, "properties": ["measurement"]},
        ],
        "postconditions": [check("text_override", after), check("text_position", point)],
    }


async def measure(cad, text, position):
    info = await cad.inspect()
    require(info["units"] == 4 and info["entity_count"] == 525, info)
    dim = await cad.call("get_dimension_measurement", handle=DIM)
    bore = await cad.call("get_entity_properties", handle=BORE)
    return check_pair(dim, bore.get("properties", bore), text, position)


async def verify_conflict(cad, start):
    """The default validator should catch a plausible label on the wrong bore."""
    request = "bore.conflict"
    plan = label_plan("", "42 ±0.1", start)
    require((await cad.call("dry_run_cad_plan", plan=plan))["ok"], "Invalid conflict probe.")
    rejected = await cad.call(
        "execute_cad_plan", plan=plan, allow_modify=True, request_id=request, expect_error=True
    )
    data = rejected["data"]
    report = data["after_artifacts"]["validation"]["data"]["validation_report"]
    conflicts = [
        issue for issue in report["issues"]
        if issue["issue_type"] == "dimension_value_mismatch" and set(issue["handles"]) == {DIM, BORE}
    ]
    require(len(conflicts) == 1 and data["rollback_status"]["ok"], conflicts)
    issue = conflicts[0]
    require(issue["expected"] == 42 and issue["actual"] == MEASURE and issue["severity"] == "high", issue)
    deadline = time.monotonic() + 10
    while True:
        try:
            restored = await measure(cad, "", start)
            break
        except RuntimeError:
            if time.monotonic() >= deadline:
                raise
            await asyncio.sleep(0.2)
    history = (await cad.call("get_cad_plan_run", request_id=request))["data"]["run"]
    require(history["status"] == "rollback_requested", history)
    return {
        "attempted_text": plan["steps"][0]["args"]["text"],
        "issue": {k: issue[k] for k in ("issue_type", "severity", "handles", "expected", "actual")},
        "receipt": history["status"],
        "native_readback_after_undo": restored,
    }


async def run(cad, path):
    require((await cad.call("check_runtime_environment", check_autocad=True))["ok"], "Start AutoCAD first.")
    require((await cad.call("is_autocad_idle"))["is_quiescent"], "Finish the current command first.")
    require((await cad.call("list_open_documents"))["count"] == 0, "Use an empty session.")
    await cad.call("open_drawing", filepath=str(path))
    cad.active = path
    require((await cad.call("get_active_space_info"))["active_space"] == 1, "Model space required.")
    start = [345.5, 188.36, 0.0]
    states = [
        ("original", "", start),
        ("literal", "40 ±0.1", start),
        ("reference", "REF <>", MOVED),
        ("cleared", "", start),
    ]
    last = ""
    observed = {}
    for stage, label, position in states:
        if stage == "literal":
            require(await cad.scan() == 525, "Expected a complete scan.")
            conflict = await verify_conflict(cad, start)
        if stage != "original":
            require(await cad.scan() == 525, "Expected a complete scan.")
            result = await cad.execute(label_plan(last, label, position), "bore." + stage)
            checks = result["preservation_checks"]
            require(len(checks) == 2 and all(item["ok"] for item in checks), checks)
            require(len(result["final_checks"]) == 2, "Missing text or position check.")
            await measure(cad, label, position)
            await cad.call("save_drawing")
            await cad.call("close_drawing", filepath=str(path))
            cad.active = None
            # Preserve this closed file for the independent DWG display check.
            with path.open("rb") as source, path.with_name(f"test-only-{stage}.dwg").open("xb") as saved:
                shutil.copyfileobj(source, saved)
            await cad.call("open_drawing", filepath=str(path))
            cad.active = path
        observed[stage] = await measure(cad, label, position)
        pdf = path.with_name(stage + ".pdf")
        await cad.plot(pdf)
        observed[stage]["plotted_diameter_mm_at_2_to_1"] = plotted_bore(pdf)
        last = label
    return observed, conflict


async def verify(folder, workspace):
    original = Path(__file__).with_name("orbit-10.dwg")
    evidence = json.loads((ROOT / "docs/evidence/v1.10.0/native-dwg.json").read_bytes())
    digest = evidence["cover"]["sha256"][original.name]
    path = folder / "annotation-test.dwg"
    with original.open("rb") as src, path.open("xb") as dest:
        shutil.copyfileobj(src, dest)
    require(sha256(path.read_bytes()).hexdigest() == digest, "Unexpected P-018 source.")
    async with process(workspace) as cad:
        observed, conflict = await run(cad, path)
        await cad.call("close_drawing", filepath=str(path))
    require(sha256(original.read_bytes()).hexdigest() == digest, "Original changed.")
    return {
        "source_sha256": digest,
        "dimension_handle": DIM,
        "bore_handle": BORE,
        "method": "Read the original and each saved, closed and reopened edit. Plot each state with AutoCAD.",
        "conflict": conflict,
        "observations": observed,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    folder = parser.parse_args().output_dir.resolve()
    folder.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="bore-check-") as tmp:
        result = asyncio.run(verify(folder, Path(tmp)))
    with (folder / "report.json").open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    print("Verified three saved label edits against the original bore.")


if __name__ == "__main__":
    main()
