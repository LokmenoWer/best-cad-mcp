"""Exercise dimension and text edits through MCP inside one newly created disposable drawing."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import re
import sys
import tempfile
from pathlib import Path

from mcp import Client

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.verify_design_workflow import Session, require


class Drawing(Session):
    async def edit(self, tool, **kwargs):
        await self.inspect()
        return await self.call(tool, **kwargs)

    async def add(self, tool, **kwargs):
        result = await self.edit(tool, **kwargs)
        if isinstance(result, dict) and result.get("handle"):
            return result["handle"]
        receipt = re.search(r"(?mi)^\s*handle:\s*([0-9A-F]+)\s*$", str(result))
        require(receipt, f"{tool} did not return a native handle. {result}")
        return receipt.group(1)

    async def read(self, handle):
        info = await self.call("get_dimension_measurement", handle=handle)
        require(info["handle"] == handle and math.isfinite(info["measurement"]), info)
        return info

    async def entity(self, handle):
        info = await self.call("get_entity_properties", handle=handle)
        return info.get("properties", info)

    async def idle(self):
        active = await self.call("get_variable", variable_name="CMDACTIVE")
        require(str(active).strip().endswith("= 0"), active)


def check_measurement(record, original):
    require(record["entity_type"] == original["entity_type"], record)
    require(math.isclose(record["measurement"], original["measurement"], abs_tol=1e-6, rel_tol=0), record)
    for field in (
        "extension_line_1_point",
        "extension_line_2_point",
        "center",
        "chord_point",
        "normal",
        "extension_line_1_start",
        "extension_line_2_start",
        "angle_vertex",
    ):
        if field in original:
            require(math.dist(record[field], original[field]) < 1e-6, record)


async def check_edits(cad, name, handle, report):
    original = await cad.read(handle)
    require(math.dist(original["normal"], [0, 0, 1]) < 1e-6, original)
    if name == "3point_angular":
        require(math.dist(original["angle_vertex"], [50, 70, 0]) < 1e-6, original)
    if name == "angular":
        require(all(f"extension_line_{i}_start" in original for i in (1, 2)), original)
    for override in ("参考 REF <>", "42 ±0.1", ""):
        await cad.edit("set_dimension_text_override", handle=handle, text=override)
        measured = await cad.read(handle)
        check_measurement(measured, original)
        require(measured["text_override"] == override, measured)
    original_x, original_y, z = measured["text_position"]
    destination = [original_x + 1.75, original_y + 2, z]
    final_override = "" if name == "aligned" else "REF <>"
    if final_override:
        await cad.edit("set_dimension_text_override", handle=handle, text=final_override)
    await cad.edit(
        "set_dimension_text_position",
        handle=handle,
        text_x=destination[0],
        text_y=destination[1],
        text_z=destination[2],
    )
    updated = await cad.read(handle)
    check_measurement(updated, original)
    require(updated["text_movement"] == 2 and math.dist(updated["text_position"], destination) < 1e-6, updated)
    require(updated["text_override"] == final_override, updated)
    report["dimensions"][name] = {"before": original, "after": updated}


async def check_text(cad, report):
    text = await cad.add("draw_text", text="OLD-TEXT", insert_x=15, insert_y=115)
    mtext = await cad.add("draw_mtext", text="OLD-MTEXT", insert_x=65, insert_y=115, width=40)
    await cad.edit("set_text_alignment", handle=text, alignment=10, align_x=25, align_y=119)
    aligned = await cad.entity(text)
    require(aligned["alignment"] == 10 and math.dist(aligned["alignment_point"], [25, 119, 0]) < 1e-6, aligned)
    await cad.edit("set_text_alignment", handle=text, alignment=0, align_x=16, align_y=115)
    await cad.edit("set_text_properties", handle=text, oblique_angle=-12, scale_factor=0.9)
    await cad.edit("set_text_alignment", handle=mtext, alignment=10, align_x=65, align_y=115)
    await cad.edit("set_text_properties", handle=mtext, style_name=(await cad.entity(mtext))["style_name"])
    await cad.edit("set_text_properties", handle=text, text="EDIT-ONE")
    require((await cad.entity(mtext))["text_string"] == "OLD-MTEXT", "Unrelated MTEXT changed.")
    await cad.edit("set_text_properties", handle=mtext, text="EDIT-TWO")
    require((await cad.entity(text))["text_string"] == "EDIT-ONE", "Unrelated TEXT changed.")
    require((await cad.entity(mtext))["text_string"] == "EDIT-TWO", "MTEXT content mismatch.")
    await cad.edit("set_text_properties", handle=text, text="OLD-TEXT")
    await cad.edit("set_text_properties", handle=mtext, text="OLD-MTEXT")
    await cad.edit("replace_text", find="OLD-", replace="NEW-")
    for tool, kwargs in [
        ("get_dimension_measurement", {"handle": text}),
        ("set_dimension_text_override", {"handle": text, "text": "NO"}),
        ("set_dimension_text_position", {"handle": mtext, "text_x": 0, "text_y": 0}),
        ("set_text_properties", {"handle": mtext, "scale_factor": 2}),
        ("set_text_alignment", {"handle": mtext, "alignment": 5}),
        ("replace_text", {"find": "", "replace": "NO"}),
        ("add_continue_dimension", {"x": 10, "y": 0, "base_handle": text}),
    ]:
        await cad.edit(tool, expect_error=True, **kwargs)
        report["refusals"].append(tool)
    report["text"] = {"single": text, "multi": mtext}


async def check_styles(cad, report):
    async def snapshot():
        info = await cad.inspect()
        state = {k: info[k] for k in ("active_dim_style", "entity_count")}
        for key in ("DIMLFAC", "DIMTXT"):
            raw = await cad.call("get_variable", variable_name=key)
            state[key] = float(raw.split(" = ")[-1])
        return state

    original = await snapshot()
    source = original["active_dim_style"]
    scaled, cloned, editable = "MCP_NATIVE_SCALE_2", "MCP_NATIVE_COPY", "MCP_NATIVE_EDIT"
    facts = report["styles"] = {"source": original}
    await cad.edit("set_variable", variable_name="DIMLFAC", value="1.75")
    await cad.edit("set_variable", variable_name="DIMTXT", value="3.75")
    overlaid = facts["with_overrides"] = await snapshot()
    require(overlaid["DIMLFAC"] == 1.75 and overlaid["DIMTXT"] == 3.75, overlaid)
    listing = await cad.call("get_dimension_styles")
    require(source in listing and "including overrides" in listing, listing)
    require(await snapshot() == overlaid, "Reading styles changed the current style or its overrides.")
    await cad.edit("copy_dimension_style", source_name=source, new_name=scaled, linear_scale_factor=2)
    require(await snapshot() == overlaid, "Copying a style changed the document or left temporary geometry.")
    await cad.edit("copy_dimension_style", source_name=scaled, new_name=cloned)
    await cad.edit("copy_dimension_style", source_name=source, new_name=editable)
    facts["listing"] = await cad.call("get_dimension_styles")
    require(scaled in facts["listing"] and cloned in facts["listing"], facts["listing"])
    for name, factor in ((cloned, 3), ("MCP_INVALID_SCALE", 0)):
        await cad.edit(
            "copy_dimension_style",
            source_name=source,
            new_name=name,
            linear_scale_factor=factor,
            expect_error=True,
        )
    require(await snapshot() == overlaid, "Copying or rejecting a style lost overrides or left temporary objects.")
    facts["preserved_overrides"] = True
    facts["handles"] = {}
    for index, (name, scale) in enumerate(((scaled, None), (cloned, None), (editable, 3))):
        state = await snapshot()
        await cad.edit("set_current_dimension_style", name=name, linear_scale_factor=scale)
        expected = scale or 2
        active = await snapshot()
        require(active["active_dim_style"] == name and active["DIMLFAC"] == expected, active)
        require(active["entity_count"] == state["entity_count"], active)
        require(active["DIMTXT"] == original["DIMTXT"], active)
        y = 145 + index * 15
        handle = await cad.add("add_linear_dimension", x1=0, y1=y, x2=12, y2=y, text_x=6, text_y=y + 6)
        native = await cad.read(handle)
        require(native["style_name"] == name and native["linear_scale_factor"] == expected, native)
        require(math.isclose(native["measurement"], 12 * expected), native)
        facts["handles"][handle] = {"style_name": name, "linear_scale_factor": expected}
    await cad.edit("set_current_dimension_style", name=source)
    restored = await snapshot()
    require(restored == {**original, "entity_count": original["entity_count"] + 3}, restored)
    facts["restored"] = restored


async def check_leaders(cad, report):
    leaders = report["leaders"] = {}
    for index, note in enumerate(("DETAIL A", None)):
        x = 95 + index * 35
        handle = await cad.add("add_leader", points=[[x, 135], [x + 7, 141], [x + 14, 141]], annotation=note)
        leader = await cad.entity(handle)
        require(leader["leader_type"] == 2, leader)
        if note:
            require(leader["annotation_type"] == "AcDbMText", leader)
            entity = await cad.entity(leader["annotation_handle"])
            require(entity["text_string"] == note, entity)
        else:
            require(not leader["annotation_handle"], leader)
        leaders[handle] = note


async def check_saved_styles(cad, report):
    for handle, expected in report["styles"]["handles"].items():
        native = await cad.read(handle)
        require(native["style_name"] == expected["style_name"], native)
        require(native["linear_scale_factor"] == expected["linear_scale_factor"], native)
        require(math.isclose(native["measurement"], 12 * expected["linear_scale_factor"]), native)
    for handle, note in report["leaders"].items():
        leader = await cad.entity(handle)
        require(leader["leader_type"] == 2, leader)
        if note:
            entity = await cad.entity(leader["annotation_handle"])
            require(entity["text_string"] == note, entity)
        else:
            require(not leader["annotation_handle"], leader)
    report["styles"]["reopened"] = True


async def check_qdim(cad, report):
    cases = report["qdim"] = {}
    for index, mode in enumerate(("continuous", "staggered", "baseline", "ordinate", "radius", "diameter")):
        y = 210 + index * 42
        if mode in {"radius", "diameter"}:
            selection = [
                await cad.add("draw_circle", center_x=x, center_y=y, radius=radius) for x, radius in ((6, 4), (24, 6))
            ]
        else:
            selection = [
                await cad.add("draw_line", start_x=a, start_y=y, end_x=b, end_y=y) for a, b in ((5, 21), (21, 42))
            ]
        try:
            before = await cad.inspect()
            result = await cad.edit(
                "add_qdim",
                entity_handles=selection,
                dimension_type=mode,
                placement_x=20,
                placement_y=y + 13,
            )
            match = re.search(r"(?mi)^\s*handles:\s*\[(.*?)\]\s*$", str(result))
            require(match, result)
            handles = re.findall(r"['\"]([0-9A-Fa-f]+)['\"]", match.group(1))
            after = await cad.inspect()
            require(handles and after["entity_count"] == before["entity_count"] + len(handles), result)
            created = [await cad.read(handle) for handle in handles]
            cases[mode] = created
            if mode in {"radius", "diameter"}:
                expected = [4, 6] if mode == "radius" else [8, 12]
                actual = sorted(round(d["measurement"] / d["linear_scale_factor"], 6) for d in created)
                require(actual == expected, created)
            if mode == "continuous":
                actual = sorted(round(d["measurement"] / d["linear_scale_factor"], 6) for d in created)
                require(actual == [16, 21], created)
        except Exception as exc:
            report["failures"][f"qdim_{mode}"] = str(exc)[:1000]
        # Stop on any outstanding prompt before attempting another command.
        await cad.idle()
    for mode, handles in (("datum", selection), ("continuous", [report["chain"]["base"]])):
        await cad.edit("add_qdim", entity_handles=handles, dimension_type=mode, expect_error=True)
        await cad.idle()
    report["refusals"].extend(["qdim_datum", "qdim_existing_dimension"])


async def check_saved_qdim(cad, report):
    for entries in report["qdim"].values():
        for recorded in entries:
            check_measurement(await cad.read(recorded["handle"]), recorded)
    report["qdim_reopened"] = True


async def verify(cad: Drawing, path: Path, report: dict, *, styles=False, qdim=False):
    ready = await cad.call("check_runtime_environment", check_autocad=True)
    require(ready["ok"], "AutoCAD must be running.")
    prior = await cad.call("list_open_documents")
    await cad.call("create_new_drawing")
    info = await cad.inspect()
    require(info["name"] not in {d["name"] for d in prior["documents"]}, "No new drawing.")
    require(not info["full_name"] and info["entity_count"] == 0 and not path.exists(), "Expected a new empty drawing.")
    await cad.call("save_drawing", filepath=str(path))
    cad.active = path.resolve()
    try:
        await cad.inspect()
        await cad.idle()
        await cad.edit("add_baseline_dimension", x=10, y=0, expect_error=True)
        report["refusals"].append("no_predecessor")
        base = await cad.add("add_linear_dimension", x1=0, y1=0, x2=40, y2=0, text_x=20, text_y=8)
        extension = await cad.add("add_continue_dimension", x=60, y=0)
        await cad.idle()
        baseline = await cad.add("add_baseline_dimension", x=70, y=0, base_handle=base)
        await cad.idle()
        chain_y = []
        for handle, distance in ((base, 40), (extension, 20), (baseline, 70)):
            native = await cad.read(handle)
            require(math.isclose(native["measurement"], distance * native["linear_scale_factor"]), native)
            chain_y.append(native["text_position"][1])
        spacing, scale = [
            float((await cad.call("get_variable", variable_name=name)).split(" = ")[-1])
            for name in ("DIMDLI", "DIMSCALE")
        ]
        report["chain"] = {
            "base": base,
            "continued": extension,
            "baseline": baseline,
            "idle_after_each": True,
            "text_y": chain_y,
            "expected_offset": spacing * (scale or 1.0),
        }
        require(math.isclose(chain_y[0], chain_y[1], abs_tol=1e-6), report["chain"])
        require(math.isclose(chain_y[2] - chain_y[0], spacing * (scale or 1.0), abs_tol=1e-6), report["chain"])
        await cad.edit("set_dimension_text_override", handle=base, text="A" * 257, expect_error=True)
        await cad.edit("set_text_alignment", handle=base, alignment=0, expect_error=True)
        report["refusals"].extend(["oversize_override", "dimension_as_text"])
        dimensions = [
            ("aligned", {}),
            ("rotated", dict(x1=0, y1=30, x2=35, y2=34, text_x=17, text_y=42, rotation=0)),
            ("radial", dict(center_x=70, center_y=35, chord_x=80, chord_y=35, leader_length=5)),
            ("diametric", dict(chord1_x=100, chord1_y=35, chord2_x=120, chord2_y=35, leader_length=5)),
            ("ordinate", dict(x=145, y=35, leader_end_x=149, leader_end_y=46, use_x_axis=True)),
            ("angular", dict(center_x=0, center_y=70, x1=20, y1=70, x2=0, y2=90, text_x=10, text_y=80)),
            (
                "3point_angular",
                dict(vertex_x=50, vertex_y=70, ref1_x=70, ref1_y=70, ref2_x=50, ref2_y=90, text_x=60, text_y=80),
            ),
            (
                "arc",
                dict(center_x=100, center_y=70, start_x=115, start_y=70, end_x=100, end_y=85, text_x=115, text_y=85),
            ),
        ]
        for name, args in dimensions:
            try:
                handle = base if not args else await cad.add(f"add_{name}_dimension", **args)
                await check_edits(cad, name, handle, report)
            except Exception as exc:
                report["failures"][name] = str(exc)[:1000]
            await cad.idle()
        try:
            await check_text(cad, report)
        except Exception as exc:
            report["failures"]["text"] = str(exc)[:1000]
        if qdim:
            await check_qdim(cad, report)
        if styles:
            for key, check in (("styles", check_styles), ("leaders", check_leaders)):
                try:
                    await check(cad, report)
                except Exception as exc:
                    report["failures"][key] = str(exc)[:1000]
                await cad.idle()
        await cad.edit("save_drawing")
        await cad.edit("close_drawing", filepath=str(path))
        await cad.call("open_drawing", filepath=str(path))
        await cad.inspect()
        for name, entry in report["dimensions"].items():
            try:
                saved = await cad.read(entry["before"]["handle"])
                check_measurement(saved, entry["before"])
                require(saved["text_override"] == entry["after"]["text_override"], saved)
                require(math.dist(saved["text_position"], entry["after"]["text_position"]) < 1e-6, saved)
                entry["reopened"] = saved
            except Exception as exc:
                report["failures"][f"reopen_{name}"] = str(exc)[:1000]
        if report.get("text"):
            single, multi = [await cad.entity(h) for h in report["text"].values()]
            require(single["text_string"] == "NEW-TEXT" and single["alignment"] == 0, single)
            require(math.dist(single["insertion_point"], [16, 115, 0]) < 1e-6, single)
            require(math.isclose(single["scale_factor"], 0.9), single)
            require(abs(math.remainder(single["oblique_angle"] + math.radians(12), math.tau)) < 1e-8, single)
            require(multi["text_string"] == "NEW-MTEXT" and multi["attachment_point"] == 5, multi)
            require(math.dist(multi["insertion_point"], [65, 115, 0]) < 1e-6, multi)
            report["text_reopened"] = True
        if qdim:
            await check_saved_qdim(cad, report)
        if styles and not report["failures"]:
            await check_saved_styles(cad, report)
        report["reopened"] = True
    finally:
        opened = await cad.call("list_open_documents")
        if any(d.get("full_name") and Path(d["full_name"]).resolve() == cad.active for d in opened["documents"]):
            await cad.call("close_drawing", filepath=str(path), save=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", required=True, type=Path, help="A new directory for this test DWG and report.")
    parser.add_argument("--styles", action="store_true", help="Also check named styles, overrides and leaders.")
    parser.add_argument("--qdim", action="store_true", help="Also exercise all six model-space QDIM modes.")
    args = parser.parse_args()
    target = args.output_dir.resolve()
    target.mkdir(parents=True, exist_ok=False)
    report = {"dimensions": {}, "refusals": [], "failures": {}}
    with tempfile.TemporaryDirectory(prefix="cad-mcp-dimension-test-") as tmp:
        os.environ.update(
            CAD_MCP_WORKSPACE_ROOT=tmp,
            CAD_MCP_LOG_PATH=str(Path(tmp) / "check.log"),
            CAD_MCP_TOOL_PROFILE="full",
            CAD_MCP_TOOLS_INCLUDE="",
            CAD_MCP_TOOLS_EXCLUDE="",
        )
        from src import server

        report["version"] = server.mcp.version

        async def run():
            async with Client(server.mcp, mode="2026-07-28", raise_exceptions=True) as client:
                cad = Drawing(client)
                report["timeline"] = cad.timeline
                await verify(cad, target / "dimensions.dwg", report, styles=args.styles, qdim=args.qdim)

        try:
            asyncio.run(run())
        except Exception as exc:
            report["failures"]["session"] = str(exc)[:1000]
        finally:
            logging.shutdown()
            report["ok"] = not report["failures"] and report.get("reopened", False)
            (target / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(
            json.dumps({"ok": report["ok"], "dimensions": list(report["dimensions"]), "failures": report["failures"]})
        )
        return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
