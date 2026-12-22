"""Test dimension leaders in a private DWG and verify the resulting DXF linework.

Requires the dev extra, an idle AutoCAD session and zero open drawings.
All reads and edits in AutoCAD pass through a public MCP client.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
from pathlib import Path
import re
import sys
import tempfile

import ezdxf
from mcp import Client

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from scripts.verify_dimension_edits import Drawing, check_measurement  # noqa: E402
from scripts.verify_design_workflow import require  # noqa: E402

ALIGNED = "AcDbAlignedDimension"


class Probe(Drawing):
    async def zero_docs(self):
        idle = await self.call("is_autocad_idle")
        require(idle.get("is_loaded") and idle.get("is_quiescent"), "AutoCAD is not idle.")
        docs = await self.call("list_open_documents")
        require(
            docs.get("success") and docs["count"] == 0 and docs["documents"] == [],
            "Requires zero open drawings. No existing drawing may be used.",
        )

    async def guard(self):
        require(self.active is not None, "Probe DWG not registered.")
        docs = await self.call("list_open_documents")
        require(docs["count"] == len(docs["documents"]) == 1, "Isolated session changed.")
        own = docs["documents"][0]
        require(
            own["active"]
            and not own["read_only"]
            and own["full_name"]
            and Path(own["full_name"]).resolve() == self.active,
            "Active drawing changed.",
        )
        await self.idle()
        return await self.inspect()

    async def edit(self, tool, **kwargs):
        await self.guard()
        return await self.call(tool, **kwargs)

    async def number(self, name):
        reply = await self.call("get_variable", variable_name=name)
        return int(str(reply).split(" = ")[-1].strip())

    async def explain(self, handle):
        scan = await self.call("scan_all_entities", detail_level="standard")
        require(scan.get("complete"), "Incomplete scan.")
        result = await self.call("explain_entity", handle=handle)
        require(result["ok"], "Could not explain the dimension.")


def native_geometry(path, sample):
    drawing = ezdxf.readfile(path)
    dim = drawing.entitydb.get(sample["handle"])
    require(dim is not None and dim.dxftype() == "DIMENSION", "Native dimension missing from exported DXF.")
    data = dim.dxf
    kind = data.dimtype & 7
    require(kind == (1 if sample["entity_type"] == ALIGNED else 0), "DXF dimension type mismatch.")
    a, b, anchor = (list(p) for p in (data.defpoint2, data.defpoint3, data.defpoint))
    angle = math.atan2(b[1] - a[1], b[0] - a[0]) if kind == 1 else math.radians(data.get("angle", 0))
    distance = -(anchor[0] - a[0]) * math.sin(angle) + (anchor[1] - a[1]) * math.cos(angle)
    movement = dim.override().get("dimtmove", 0)
    require(movement == sample["text_movement"], f"DXF DIMTMOVE was {movement}.")
    # Report actual native block segments for visual inspection of the generated leader.
    segments = [[list(e.dxf.start), list(e.dxf.end)] for e in dim.virtual_entities() if e.dxftype() == "LINE"]
    return {
        "file": path.name,
        "type": kind,
        "mode": movement,
        "style": data.dimstyle,
        "extension_1": a,
        "extension_2": b,
        "anchor": anchor,
        "line_angle_rad": angle,
        "line_distance": distance,
        "text": data.get("text", ""),
        "segments": segments,
    }


async def export_geometry(cad, report, phase, sample):
    path = cad.active.with_name(f"{phase}.DXF")
    require(not path.exists(), "Refusing to replace an export.")
    await cad.edit("export_dxf", filepath=str(path))
    await cad.guard()
    observed = native_geometry(path, sample)
    evidence = report.setdefault("dxf", {})
    evidence[phase] = observed
    if phase != "before":
        base = evidence["before"]
        for name in ("extension_1", "extension_2"):
            require(math.dist(base[name], observed[name]) <= 1e-6, f"{phase} changed {name}.")
        for name in ("line_distance", "line_angle_rad"):
            require(abs(base[name] - observed[name]) <= 1e-6, f"{phase} changed {name}.")
        require(abs(base["anchor"][2] - observed["anchor"][2]) <= 1e-6, "Dimension elevation changed.")
        require(base["style"] == observed["style"], "Dimension style changed.")


async def exercise(cad, report, original):
    handle = original["handle"]
    expected_document_mode = report["source"]["DIMTMOVE"]
    observations = report["observations"] = {}
    override = "set_dimension_text_override"
    position = "set_dimension_text_position"

    async def read(phase, mode, expected_text, point=None):
        await cad.guard()
        state = await cad.read(handle)
        observations[phase] = state
        check_measurement(state, original)
        require(state["entity_type"] == ALIGNED and state["style_name"] == original["style_name"], state)
        require(state["text_movement"] == mode and state["text_override"] == expected_text, state)
        require(state["linear_scale_factor"] == original["linear_scale_factor"], state)
        require(await cad.number("DIMTMOVE") == expected_document_mode, "The document override changed.")
        if point is not None:
            require(math.dist(state["text_position"], point) <= 1e-6, state)
        return state

    async def write(phase, tool, mode, repeat=False, **kwargs):
        await cad.explain(handle)
        if repeat:
            await cad.edit("save_drawing")
            before = await cad.number("DBMOD")
        reply = str(await cad.edit(tool, handle=handle, **kwargs))
        report.setdefault("receipts", {})[phase] = reply
        require(re.search(rf"(?m)^\s*text_movement:\s*{mode}\s*$", reply), reply)
        require(re.search(rf"(?m)^\s*existing:\s*{repeat}\s*$", reply), reply)
        if repeat:
            after = await cad.number("DBMOD")
            report.setdefault("no_write", {})[phase] = {"DBMOD_before": before, "DBMOD_after": after}
            require((before & 1) == 0 and (after & 1) == 0, "A repeated request dirtied the DWG database.")
        print(phase, mode, "unchanged" if repeat else "edited", flush=True)

    point_1 = [112, 31, 0]
    point_2 = [125, 43, 0]
    title = "REF <>"
    await read("before", original["text_movement"], original["text_override"])
    await export_geometry(cad, report, "before", original)

    async def set_position(phase, point, mode, title, *, repeat=False, **optional):
        await write(phase, position, mode, repeat, text_x=point[0], text_y=point[1], text_z=point[2], **optional)
        state = await read(phase, mode, title, point)
        if not repeat:
            await export_geometry(cad, report, phase, state)
            report.setdefault("movement_sequence", []).append(state["text_movement"])

    # Create an independent label with a leader. Verify the default on another actual move.
    await set_position("leader_created", point_1, 1, original["text_override"], with_leader=True)
    await write("override", override, 1, text=title)
    state = await read("override", 1, title, point_1)
    await export_geometry(cad, report, "override", state)
    await write("clear", override, 1, text="")
    await read("clear", 1, "", point_1)
    await write("clear_again", override, 1, True, text="")
    await read("clear_again", 1, "", point_1)
    await write("restore_reference", override, 1, text=title)
    await read("restore_reference", 1, title, point_1)
    await set_position("leader_preserved", point_2, 1, title)
    await set_position("repeat_true", point_2, 1, title, repeat=True, with_leader=True)
    await set_position("leader_removed", point_2, 2, title, with_leader=False)
    await set_position("repeat_false", point_2, 2, title, repeat=True, with_leader=False)
    await set_position("leader_restored", point_2, 1, title, with_leader=True)
    await set_position("repeat_default", point_2, 1, title, repeat=True)
    require(report["movement_sequence"] == [1, 1, 2, 1], report["movement_sequence"])
    await cad.edit("save_drawing")
    path = cad.active
    await cad.edit("close_drawing", filepath=str(path), save=False)
    await cad.zero_docs()
    await cad.call("open_drawing", filepath=str(path))
    reopened = await read("reopened", 1, title, point_2)
    await export_geometry(cad, report, "reopened", reopened)
    report["reopened"] = True
    check_segments(report)


def check_segments(report):
    # The baseline is horizontal and y=10. The only geometry crossing halfway
    # from it to the elevated label should be a leader in its dimension block.
    geometries = report["dxf"]
    observations = report["observations"]
    require(abs(geometries["before"]["anchor"][1] - 10) <= 1e-6, "Unexpected dimension line position.")
    for name, data in geometries.items():
        if name == "before":
            continue
        anchor_y = data["anchor"][1]
        text = observations[name]["text_position"]
        middle = (anchor_y + text[1]) / 2
        crossing = [
            segment
            for segment in data["segments"]
            if min(p[1] for p in segment) <= middle <= max(p[1] for p in segment)
        ]
        data["leader_segments_crossing_mid_height"] = crossing
        data["expected_text_wcs"] = text
        data["leader_visible"] = bool(crossing)
    issues = [
        name for name, data in geometries.items() if name != "before" and data["leader_visible"] != (data["mode"] == 1)
    ]
    report["leader_graphics"] = {"checked": True, "mismatches": issues}
    require(
        not issues, f"Cannot confirm visible leader line geometry in DXF(s) {issues}. Inspect the attached exports."
    )


async def verify(cad, path, report):
    ready = await cad.call("check_runtime_environment", check_autocad=True)
    require(ready.get("ok") is True, "Running AutoCAD required.")
    await cad.zero_docs()
    await cad.client.get_prompt("precise_draw_from_spec")
    require(not path.exists(), "DWG path already exists.")
    await cad.zero_docs()
    await cad.call("create_new_drawing")
    info = await cad.inspect()
    listed = await cad.call("list_open_documents")
    require(listed["count"] == 1 and len(listed["documents"]) == 1, "Expected exactly one new drawing.")
    created = listed["documents"][0]
    require(created["active"] and created["name"] == info["name"] and not created["full_name"], "Not a new drawing.")
    require(not info["full_name"] and info["entity_count"] == 0 and not path.exists(), "Expected blank DWG.")
    await cad.idle()
    await cad.call("save_drawing", filepath=str(path))
    cad.active = path.resolve()
    report["dwg"] = path.name
    try:
        await cad.guard()
        report["source"] = {
            "DIMTMOVE": await cad.number("DIMTMOVE"),
            "style": (await cad.inspect())["active_dim_style"],
        }
        handle = await cad.add("add_linear_dimension", x1=0, y1=0, x2=80, y2=0, text_x=40, text_y=10)
        sample = report["tested_sample"] = await cad.read(handle)
        require(sample["entity_type"] == ALIGNED, sample)
        require(sample["text_movement"] in (0, 1, 2), sample)
        require(math.isclose(sample["measurement"], 80 * sample["linear_scale_factor"]), sample)
        print("native aligned handle", handle, "initial TextMovement", sample["text_movement"], flush=True)
        await exercise(cad, report, sample)
        report["status"] = "passed"
    finally:
        opened = await cad.call("list_open_documents")
        if any(d.get("full_name") and Path(d["full_name"]).resolve() == cad.active for d in opened["documents"]):
            await cad.edit("close_drawing", filepath=str(path), save=False)
        await cad.zero_docs()
        report["closed"] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", required=True, type=Path, help="A new directory outside the repository")
    target = parser.parse_args().output_dir.resolve()
    require(REPO != target and REPO not in target.parents, "Use a new directory outside the repository.")
    target.mkdir(parents=True, exist_ok=False)
    report = {"status": "failed", "closed": False, "failures": {}}
    with tempfile.TemporaryDirectory(prefix="cad-mcp-mode1-test-") as tmp:
        os.environ.update(
            CAD_MCP_WORKSPACE_ROOT=tmp,
            CAD_MCP_LOG_PATH=str(Path(tmp) / "probe.log"),
            CAD_MCP_TOOL_PROFILE="full",
            CAD_MCP_TOOLS_INCLUDE="",
            CAD_MCP_TOOLS_EXCLUDE="",
        )
        from src import server

        async def run():
            async with Client(server.mcp, mode="2026-07-28", raise_exceptions=True) as client:
                cad = Probe(client)
                report["timeline"] = cad.timeline
                await verify(cad, target / "leader-toggle.dwg", report)

        try:
            asyncio.run(run())
        except Exception as exc:
            report["status"] = "failed"
            report["failures"]["session"] = str(exc)[:1600]
        finally:
            logging.shutdown()
            report["ok"] = report["status"] == "passed" and report["closed"] and report.get("reopened", False)
            (target / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("ok", "status", "closed", "failures")}, ensure_ascii=False))
    return 0 if report["ok"] else 1 if report["status"] == "failed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
