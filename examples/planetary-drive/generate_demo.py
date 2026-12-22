"""Build, plot and resize the P-018 study in an isolated AutoCAD drawing via MCP."""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import json
import logging
import math
import os
from pathlib import Path
import sys
import tempfile
import time

from mcp import Client
from model import CENTER, LAYERS, SPEC, bolt_centers, plate_plan

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts.verify_design_workflow import Session, require  # noqa: E402


class Drawing(Session):
    async def call(self, tool, **kwargs):
        if self.active is not None and tool != "get_document_info":
            await self.inspect()
        start = time.perf_counter()
        print(tool, kwargs.get("request_id", kwargs.get("variable_name", kwargs.get("name", ""))), flush=True)
        result = await super().call(tool, **kwargs)
        if time.perf_counter() - start > 1:
            print(f"  {time.perf_counter() - start:.2f} s", flush=True)
        return result

    async def open_blank(self, path):
        ready = await self.call("check_runtime_environment", check_autocad=True)
        require(ready["ok"], "Start AutoCAD first.")
        existing = {doc["name"] for doc in (await self.call("list_open_documents"))["documents"]}
        await self.client.get_prompt("precise_draw_from_spec")
        await self.call("create_new_drawing")
        info = await self.inspect()
        require(
            info["name"] not in existing and not info["full_name"] and info["entity_count"] == 0,
            "An empty unsaved document is required.",
        )
        require(info.get("units") == 4, "Use a metric millimetre template.")
        require((await self.call("get_active_space_info"))["active_space"] == 1, "Model space required.")
        await self.save_as(path, blank_name=info["name"])

    async def save_as(self, path, *, blank_name=None):
        require(not path.exists(), "Expected a new file.")
        if self.active is None:
            # No path is available to the usual guard until the first save.
            info = await self.inspect()
            require(
                blank_name and info["name"] == blank_name and not info["full_name"] and info["entity_count"] == 0,
                "The new blank drawing changed before the first save.",
            )
        await self.call("save_drawing", filepath=str(path))
        self.active = path.resolve()
        await self.inspect()

    async def configure(self):
        await self.inspect()
        for tool in ("get_layouts", "get_dimension_styles", "get_text_styles"):
            await self.call(tool)
        if "CENTER" not in str(await self.call("get_linetypes")).upper():
            await self.call("load_linetype", name="CENTER", filename="acadiso.lin")
        for name, (color, weight) in LAYERS.items():
            await self.call(
                "create_layer",
                name=name,
                color=color,
                lineweight=weight,
                linetype="CENTER" if name == "P-AXIS" else "Continuous",
            )
        await self.call("create_text_style", name="Orbit", font="arial.ttf", width=0.95)
        await self.call("set_current_text_style", name="Orbit")
        for key, value in {
            "LTSCALE": 0.22,
            "DIMTXT": 2.2,
            "DIMASZ": 1.8,
            "DIMEXE": 1.1,
            "DIMEXO": 0.7,
            "DIMDEC": 1,
            "DIMGAP": 0.7,
            "DIMTXSTY": "Orbit",
        }.items():
            await self.call("set_variable", variable_name=key, value=str(value))
        await self.call(
            "set_document_properties",
            title="ORBIT / P-018",
            author="best-cad-mcp",
            subject="Concept study of a planetary drive",
            comments="Illustrative geometry only",
        )

    async def scan(self):
        count = (await self.inspect())["entity_count"]
        result = await self.call("scan_all_entities", detail_level="standard")
        require(result["complete"] and result["saved"] == count, result)
        return count

    async def plot(self, path):
        await self.inspect()
        await self.call("zoom_extents")
        pdf = path.with_suffix(".pdf")
        await self.call(
            "export_pdf",
            filepath=str(pdf),
            paper_size="A1",
            landscape=True,
            plot_window=[0, 0, 420.5, 297],
            custom_scale=2.0,
            center_plot=True,
            fit_to_extents=False,
        )
        require(pdf.stat().st_size > 1000, "Empty plot.")

    async def record(self, path, bindings):
        ir = path.with_suffix(".json")
        await self.call("export_drawing_ir", filepath=str(ir), sections=["entities"], include_raw=True)
        snapshot = json.loads(ir.read_text("utf8"))
        items = snapshot["sections"]["entities"]["items"]
        require(len(items) == (await self.inspect())["entity_count"], "Incomplete entity list")
        entities = {item["handle"]: item for item in items}
        require(len(entities) == len(items) and all(entities), "Duplicate or missing entity handle.")
        (table,) = (item for item in items if item["entity_type"] == "AcDbTable")
        bom = await self.call("get_entity_properties", handle=table["handle"], table_cell_limit=60)
        require(bom["rows"] * bom["columns"] == len(bom["cells"]) and bom["next_cell_offset"] is None, bom)
        table["properties"]["native_cells"] = bom["cells"]
        for obj in (item for item in items if item["entity_type"] == "AcDbHatch"):
            hatch = await self.call("hatch_get_properties", handle=obj["handle"])
            obj["properties"]["native_hatch"] = hatch
        await self.call("export_dxf", filepath=str(path.with_suffix(".DXF")))
        native = {}
        for role, handle in sorted(bindings.items()):
            p = await self.call("get_entity_properties", handle=handle)
            p = p.get("properties", p)
            require(p["handle"] == handle and p["normal"] == [0, 0, 1] and p["layer"] == SPEC["layer"], role)
            native[role] = {"handle": p["handle"], "center": p["center"], "diameter": p["radius"] * 2}
        return entities, native


FIELDS = ("entity_type", "layer", "geometry", "properties", "color", "linetype", "visible")
FIXED = {"rim": SPEC["outer_diameter"], "hub": SPEC["hub_diameter"], "bore": SPEC["bore_diameter"]}
HOLES = {f"hole_{i:03d}": center for i, center in enumerate(bolt_centers(), 1)}
NEW_DIAMETER = 10


def check_bindings(bindings):
    require(set(bindings) == FIXED.keys() | HOLES.keys(), "Incomplete cover bindings.")
    require(all(bindings.values()) and len(set(bindings.values())) == len(bindings), "Duplicate or empty handle.")


def check_resize(plan, handles, original):
    """Require one scale about each measured hole center before dispatching any edit."""
    remaining = {handles[role]: original[role]["center"] for role in HOLES}
    for step in plan["steps"]:
        args = step["args"]
        require(step["op"] == "scale_entity" and args.get("handle") in remaining, step)
        require(args["base_point"] == remaining.pop(args["handle"]), step)
        require(math.isclose(args["scale"], NEW_DIAMETER / SPEC["hole_diameter"], rel_tol=1e-12), step)
    require(not remaining, "The resize plan skipped a hole.")


def expected_counts(steps):
    """Expand the sheet plan independently of the scan. A polar array includes its seed."""
    created = {
        "draw_line": "AcDbLine",
        "draw_circle": "AcDbCircle",
        "draw_polyline": "AcDbPolyline",
        "draw_arc": "AcDbArc",
        "draw_text": "AcDbText",
        "add_linear_dimension": "AcDbAlignedDimension",
        "add_diametric_dimension": "AcDbDiametricDimension",
        "add_hatch": "AcDbHatch",
        "add_table": "AcDbTable",
    }
    counts = Counter(AcDbCircle=len(HOLES) + len(FIXED))
    aliases = {}
    for step in steps:
        op, args = step["op"], step["args"]
        if op == "array_polar":
            counts[aliases[args["handle"]]] += args["count"] - 1
        elif op in created:
            counts[created[op]] += 1
            if "save_as" in step:
                aliases[step["save_as"]] = created[op]
        else:
            require(op in {"format_table", "edit_table_cell", "set_dimension_text_position"}, op)
    return counts


def check_native_content(entities, steps):
    (table,) = (item for item in entities.values() if item["entity_type"] == "AcDbTable")
    (layout,) = (s["args"] for s in steps if s["op"] == "add_table")
    cells = table["properties"]["native_cells"]
    positions = {(row, col) for row in range(layout["rows"]) for col in range(layout["columns"])}
    observed = {(cell["row"], cell["col"]): cell["text"] for cell in cells}
    require(len(cells) == len(positions) and observed.keys() == positions, "Incomplete parts table.")
    for step in steps:
        if step["op"] == "edit_table_cell":
            args = step["args"]
            key = args["row"], args["col"]
            require(observed[key] == args["text"], f"Unexpected parts table value at {key}.")
    hatches = [obj for obj in entities.values() if obj["entity_type"] == "AcDbHatch"]
    for obj in hatches:
        hatch = obj["properties"]["native_hatch"]
        require(hatch["area"] > 0 and hatch["number_of_loops"] == 1 and hatch["associative"], hatch)
    return {"table_cells": len(cells), "hatches": len(hatches)}


def compare(before, after, bindings, plate=None):
    check_bindings(bindings)
    steps = (plate or plate_plan())["steps"]
    a, before_native = before
    b, after_native = after
    require(set(a) == set(b), "The set of handles changed.")
    require(before_native.keys() == after_native.keys() == bindings.keys(), "Unexpected native feature set.")
    counts = Counter(item["entity_type"] for item in a.values())
    require(counts == expected_counts(steps), f"Sheet plan and native counts disagree. {counts}")
    checks = check_native_content(a, steps)
    require(check_native_content(b, steps) == checks, "Native checks differ.")
    changed = set()
    for handle, first in a.items():
        last = b[handle]
        require(first["handle"] == last["handle"] == handle, handle)
        require(all(field in first and field in last for field in FIELDS), f"Missing fields on {handle}.")
        if any(first[field] != last[field] for field in FIELDS):
            changed.add(handle)
    require(changed == {bindings[name] for name in HOLES}, f"Unexpected changed handles {sorted(changed)}.")
    records = []
    for role, handle in sorted(bindings.items()):
        first, last = before_native[role], after_native[role]
        require(first["handle"] == last["handle"] == handle, role)
        center = [*HOLES.get(role, CENTER), 0]
        for snapshot, obj, diameter in ((a, first, SPEC["hole_diameter"]), (b, last, NEW_DIAMETER)):
            target = FIXED.get(role, diameter)
            require(math.dist(center, obj["center"]) < 1e-7 and abs(obj["diameter"] - target) < 1e-7, role)
            item = snapshot[handle]
            geometry = item["geometry"]
            require(item["entity_type"] == "AcDbCircle" and item["layer"] == SPEC["layer"], role)
            require(geometry["normal"] == [0, 0, 1] and geometry["center"] == obj["center"], role)
            require(geometry["radius"] * 2 == obj["diameter"], role)
        if role in HOLES:
            expected = {**a[handle], "geometry": {**a[handle]["geometry"], "radius": b[handle]["geometry"]["radius"]}}
            require(all(expected[field] == b[handle][field] for field in FIELDS), f"Non-radius change on {handle}.")
        records.append(
            {
                "feature": role,
                "handle": handle,
                "center_before_mm": first["center"],
                "center_after_mm": last["center"],
                "diameter_before_mm": first["diameter"],
                "diameter_after_mm": last["diameter"],
            }
        )
    return {
        "entities": len(a),
        "native_checks": checks,
        "max_hole_center_shift_mm": max(
            math.dist(r["center_before_mm"], r["center_after_mm"]) for r in records if r["feature"] in HOLES
        ),
        "counts": dict(sorted(counts.items())),
        "compared_fields": list(FIELDS),
        "unchanged": len(a) - len(changed),
        "changed": sorted(changed),
        "handles_added": len(b.keys() - a.keys()),
        "handles_removed": len(a.keys() - b.keys()),
        "native_readback": records,
    }


async def build(cad, folder):
    before = folder / "orbit-09.dwg"
    after = folder / "orbit-10.dwg"
    await cad.open_blank(before)
    await cad.configure()
    await cad.scan()
    initial = (await cad.call("compile_cad_workflow", spec=SPEC))["data"]
    require(initial["step_count"] == len(FIXED) + len(HOLES), initial)
    creation = await cad.execute(initial["plan"], "orbit.cover")
    handles = creation["bindings"]
    check_bindings(handles)
    plate = plate_plan()
    await cad.execute(plate, "orbit.sheet")
    await cad.plot(before)
    await cad.call("save_drawing")
    await cad.scan()
    old = await cad.record(before, handles)
    check = (await cad.call("compile_cad_workflow", spec=SPEC))["data"]
    require(check["status"] == "satisfied" and check["bindings"] == handles, check)
    target = {**SPEC, "hole_diameter": NEW_DIAMETER}
    change = (await cad.call("compile_cad_workflow", spec=target, bindings=handles, binding_id=check["binding_id"]))[
        "data"
    ]
    require(change["step_count"] == len(HOLES) and set(change["changes"]["keep"]) == FIXED.keys(), change)
    plan = change["plan"]
    check_resize(plan, handles, old[1])
    require({p["target"] for p in plan["preserve"]} == {handles[role] for role in FIXED}, "Protection incomplete.")
    compact = await cad.call(
        "compile_cad_workflow", spec=target, bindings=handles, binding_id=check["binding_id"], compact=True
    )
    update = await cad.execute(plan, "orbit.resize", reference=compact["data"]["plan"])
    require(
        update["bindings"] == handles
        and len(update["preservation_checks"]) == len(FIXED)
        and all(c["ok"] for c in update["preservation_checks"]),
        "Preservation failed.",
    )
    await cad.save_as(after)
    await cad.call("close_drawing", filepath=str(after))
    cad.active = None
    await cad.call("open_drawing", filepath=str(after))
    cad.active = after
    await cad.inspect()
    await cad.plot(after)
    await cad.scan()
    repeat = (await cad.call("compile_cad_workflow", spec=target))["data"]
    require(repeat["status"] == "satisfied" and repeat["step_count"] == 0 and repeat["bindings"] == handles, repeat)
    new = await cad.record(after, handles)
    report = compare(old, new, handles, plate)
    report.update(
        {
            "units": "mm",
            "plate_steps": len(plate["steps"]),
            "create_steps": initial["step_count"],
            "edit_steps": len(plan["steps"]),
            "protected": sorted(FIXED),
            "reopen_steps": repeat["step_count"],
            "reopen_status": repeat["status"],
        }
    )
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True, help="A new directory")
    folder = parser.parse_args().output_dir.resolve()
    folder.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="orbit-mcp-") as tmp:
        os.environ.update(
            CAD_MCP_WORKSPACE_ROOT=tmp,
            CAD_MCP_LOG_PATH=str(Path(tmp) / "orbit.log"),
            CAD_MCP_TOOL_PROFILE="full",
            CAD_MCP_LOG_LEVEL="WARNING",
        )
        from src import server

        async def run():
            async with Client(
                server.mcp, mode="2026-07-28", raise_exceptions=True, read_timeout_seconds=1800
            ) as client:
                cad = Drawing(client)
                try:
                    return await build(cad, folder)
                finally:
                    try:
                        if cad.active is not None:
                            await cad.call("close_drawing", filepath=str(cad.active))
                    finally:
                        (folder / "timeline.json").write_text(json.dumps(cad.timeline, indent=2), encoding="utf8")

        try:
            report = asyncio.run(run())
            report.update({"server_version": server.mcp.version})
            (folder / "verification.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
            print(report["entities"], "entities checked")
        finally:
            logging.shutdown()


if __name__ == "__main__":
    main()
