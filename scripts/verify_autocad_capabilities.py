"""Probe actual AutoCAD capabilities through a local MCP client.

Each case gets a fresh DWG under a new output directory. The driver never
activates or closes a pre-existing drawing. Two explicitly named fault cases
exercise recovery via the public tools with real AutoCAD objects and files.
Run only with an idle AutoCAD instance and a millimetre template.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import math
import os
from pathlib import Path
import sys
import tempfile
import time

from mcp import Client

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.verify_design_workflow import Session, require
from scripts.summarize_autocad_checks import CASE_REPORTS, report_digest
from scripts import (
    check_edit_commands,
    check_block_references,
    check_selection,
    check_document,
    check_files,
    check_native_variants,
    check_vision,
    check_workspace,
    check_understanding,
)
from src.operation_result import output_handles, failure_message


def close(a, b, tolerance=1e-6):
    if isinstance(a, (tuple, list)):
        require(len(a) == len(b), (a, b))
        for observed, expected in zip(a, b):
            close(observed, expected, tolerance)
    else:
        require(math.isclose(a, b, rel_tol=1e-6, abs_tol=tolerance), (a, b))


class Check(Session):
    """Record real replies, including the tool that stopped an individual case."""

    def __init__(self, client, folder):
        super().__init__(client)
        self.folder = folder
        self.path = None
        self.replies = []

    async def invoke(self, tool, *, expect_error=False, **kwargs):
        # Guard every operation against focus moving to a document we don't own.
        if self.active is not None:
            await self.inspect()
        entry = {"tool": tool, "outcome": "failed"}
        self.replies.append(entry)
        result = await self.call(tool, expect_error=expect_error, **kwargs)
        if isinstance(result, str) and result.lstrip().startswith("["):
            try:
                result = json.loads(result)
            except json.JSONDecodeError:
                pass
        entry["reply"] = str(result)[:2000]
        if not expect_error:
            problem = failure_message(result)
            require(not problem, f"{tool}: {problem}")
            if isinstance(result, dict):
                require(result.get("success") is not False and result.get("ok") is not False, result)
        entry["outcome"] = "refused" if expect_error else "returned"
        return result

    async def images(self, tool, minimum=1, **kwargs):
        """Validate the actual image bytes as well as all accompanying summaries."""
        from io import BytesIO
        from PIL import Image

        await self.inspect()
        started = time.perf_counter()
        entry = {"tool": tool, "outcome": "failed"}
        self.replies.append(entry)
        response = await self.client.call_tool(tool, kwargs)
        self.timeline.append(
            {"tool": tool, "ms": round((time.perf_counter() - started) * 1000, 1), "is_error": bool(response.is_error)}
        )
        summaries = []
        images = []
        for part in response.content:
            if part.type == "text":
                summaries.append(json.loads(part.text))
            elif part.type == "image":
                binary = base64.b64decode(part.data, validate=True)
                mime = getattr(part, "mime_type", None) or getattr(part, "mimeType", None)
                with Image.open(BytesIO(binary)) as image:
                    require(Image.MIME[image.format] == mime, mime)
                    image.load()
                    require(image.convert("L").getextrema()[0] != image.convert("L").getextrema()[1], "Blank image.")
                    images.append({"bytes": len(binary), "mime": mime, "size": list(image.size)})
        entry["reply"] = {"images": images, "summaries": len(summaries)}
        failures = [item for item in summaries if item.get("ok") is False]
        if response.is_error or failures or not summaries or len(images) < minimum:
            # The first 300 characters usually contain just a generic VLM message.
            # Keep the native export receipt in the private diagnostic transcript.
            entry["diagnostics"] = failures or summaries
            issue = (failures or summaries or [{}])[0]
            snapshot = (issue.get("data") or {}).get("snapshot") or {}
            raise RuntimeError(
                f"{tool}: {snapshot.get('export_message')}, {issue.get('warnings')}, "
                f"{issue.get('message')}, received {len(images)} images."
            )
        entry["outcome"] = "returned"
        return summaries

    async def add(self, tool, **kwargs):
        result = await self.invoke(tool, **kwargs)
        handles = output_handles(result)
        require(len(handles) == 1, f"{tool} expected one handle, received {result}")
        return handles[0]

    async def entity(self, handle):
        item = await self.invoke("get_entity_properties", handle=handle)
        return item.get("properties", item)

    async def new(self, name):
        paths = await self.call("list_open_documents")
        existing = {p["name"] for p in paths["documents"]}
        template = os.environ.get("CAD_MCP_STB_TEMPLATE") if name == "named_plot" else None
        if name == "named_plot" and not template:
            appdata = Path(os.environ["LOCALAPPDATA"]) / "Autodesk"
            template = next(
                (
                    str(p)
                    for p in sorted(
                        appdata.glob("AutoCAD */R*/*/Template/acadISO -Named Plot Styles.dwt"), reverse=True
                    )
                ),
                None,
            )
            require(template, "Provide a named plot style template with CAD_MCP_STB_TEMPLATE.")
        await self.call("create_new_drawing", **({"template": template} if template else {}))
        info = await self.inspect()
        require(info["name"] not in existing and not info["full_name"] and info["entity_count"] == 0, info)
        require(info.get("units") == 4, "Use a millimetre template.")
        self.path = (self.folder / (name + ".dwg")).resolve()
        require(not self.path.exists(), self.path)
        await self.call("save_drawing", filepath=str(self.path))
        self.active = self.path
        await self.inspect()

    async def finish(self):
        await self.inspect()
        await self.call("close_drawing", filepath=str(self.active))
        self.active = None

    async def reopen(self):
        await self.invoke("save_drawing")
        await self.finish()
        await self.call("open_drawing", filepath=str(self.path))
        self.active = self.path
        await self.inspect()

    async def line(self, x=0, y=0, end_x=10, end_y=0, **kwargs):
        return await self.add("draw_line", start_x=x, start_y=y, end_x=end_x, end_y=end_y, **kwargs)

    async def circle(self, x=0, y=0, r=5, **kwargs):
        return await self.add("draw_circle", center_x=x, center_y=y, radius=r, **kwargs)

    async def solid(self, shape, x, **kwargs):
        return await self.add("draw_" + shape, center_x=x, center_y=0, center_z=0, **kwargs)

    async def box(self, x):
        return await self.solid("box", x, length=10, width=10, height=10)

    async def region(self, x):
        handle = await self.circle(x, 0, 2)
        return await self.add("add_region", entity_handles=[handle])

    async def volume(self, handle, volume):
        data = await self.entity(handle)
        close(data["volume"], volume, 1e-4)
        return data


CASES = {
    **check_edit_commands.CASES,
    **check_block_references.CASES,
    **check_selection.CASES,
    **check_document.CASES,
    **check_files.CASES,
    **check_native_variants.CASES,
    **check_vision.CASES,
    **check_workspace.CASES,
    **check_understanding.CASES,
}


def case(fn):
    CASES[fn.__name__] = fn
    return fn


YZ_PLANE = dict(p1_x=0, p1_y=0, p1_z=0, p2_x=0, p2_y=1, p2_z=0, p3_x=0, p3_y=0, p3_z=1)


@case
async def interference(cad):
    first, second, third = await cad.box(0), await cad.box(5), await cad.box(30)
    box = await cad.volume(first, 1000)
    close(box["centroid"], [0, 0, 0])
    for target, create, expected in (
        (third, False, False),
        (second, False, True),
        (third, True, False),
        (second, True, True),
    ):
        result = await cad.invoke("check_interference", handle1=first, handle2=target, create_solid=create)
        require(result["interferes"] is expected, result)
        if create and expected:
            await cad.volume(result["interference_solid_handle"], 500)
        else:
            require((await cad.inspect())["entity_count"] == 3, "Unexpected interference solid")


@case
async def solids(cad):
    solids = [
        ("cone", dict(base_radius=3, height=6), 18 * math.pi),
        ("cylinder", dict(radius=3, height=6), 54 * math.pi),
        ("sphere", dict(radius=3), 36 * math.pi),
        ("torus", dict(torus_radius=5, tube_radius=2), 40 * math.pi**2),
        ("wedge", dict(length=4, width=6, height=5), 60),
        ("elliptical_cone", dict(major_radius=5, minor_radius=3, height=6), 30 * math.pi),
        ("elliptical_cylinder", dict(major_radius=5, minor_radius=3, height=6), 90 * math.pi),
        ("box", dict(length=6, width=4, height=10), 240),
    ]
    placed = {}
    for i, (kind, props, expected) in enumerate(solids):
        x, y, z = 20 * i + 3, -7, 15
        handle = await cad.add(f"draw_{kind}", center_x=x, center_y=y, center_z=z, color="red", **props)
        observed = await cad.volume(handle, expected)
        if "height" in props:
            height = props["height"]
            placed[handle] = (x, y, z, height)
            centroid = [x, y, z]
            if kind.endswith("cone"):
                centroid[2] -= height / 4
            elif kind == "wedge":
                centroid[0] -= props["length"] / 6
                centroid[2] -= height / 6
            close(observed["centroid"], centroid)
    await cad.reopen()
    for handle, (x, y, z, height) in placed.items():
        box = await cad.invoke("get_bounding_box", handle=handle)
        close([(a + b) / 2 for a, b in zip(box["min"], box["max"])], [x, y, z])
        close([box["min"][2], box["max"][2]], [z - height / 2, z + height / 2])


@case
async def split(cad):
    box = await cad.box(0)
    section = await cad.add("section_solid", handle=box, **YZ_PLANE)
    close((await cad.entity(section))["area"], 100)
    other = await cad.add("slice_solid", handle=box, **YZ_PLANE)
    require(other != box, "Expected separate halves")
    await cad.volume(box, 500)
    await cad.volume(other, 500)


@case
async def boolean(cad):
    first = await cad.box(0)
    second = await cad.box(5)
    await cad.invoke("solid_boolean", target_handle=first, tool_handle=second, operation="subtract")
    await cad.volume(first, 500)
    await cad.invoke(
        "rotate_3d", handle=first, axis_x1=0, axis_y1=0, axis_z1=0, axis_x2=0, axis_y2=0, axis_z2=1, angle=90
    )
    close((await cad.entity(first))["centroid"], [0, -2.5, 0])
    count = (await cad.inspect())["entity_count"]
    plane = dict(handle=first, p1_x=0, p1_y=0, p1_z=0, p2_x=1, p2_y=0, p2_z=0, p3_y=0)
    await cad.invoke("mirror_3d", **plane, p3_x=2, p3_z=0, expect_error=True)
    require((await cad.inspect())["entity_count"] == count, "Collinear points created a copy.")
    mirrored = await cad.add("mirror_3d", **plane, p3_x=0, p3_z=1)
    require(mirrored.upper() != first.upper(), "Mirror3D returned the source.")
    await cad.reopen()
    require((await cad.inspect())["entity_count"] == count + 1, "Expected one mirrored copy.")
    close((await cad.entity(first))["centroid"], [0, -2.5, 0])
    close((await cad.entity(mirrored))["centroid"], [0, 2.5, 0])


@case
async def regions(cad):
    circle = await cad.region(0)
    close((await cad.entity(circle))["area"], 4 * math.pi)
    solid = await cad.add("extrude_region", region_handle=circle, height=6)
    await cad.volume(solid, 24 * math.pi)
    path = await cad.line(20, 0, 20, 0, end_z=8)
    swept = await cad.add("extrude_region_along_path", region_handle=await cad.region(20), path_handle=path)
    await cad.volume(swept, 32 * math.pi)
    torus = await cad.add(
        "revolve_region",
        region_handle=await cad.region(45),
        axis_x=40,
        axis_y=0,
        axis_z=0,
        dir_x=0,
        dir_y=1,
        dir_z=0,
        angle=360,
    )
    await cad.volume(torus, 40 * math.pi**2)


@case
async def meshes(cad):
    pts = [0, 0, 0, 2, 0, 0, 2, 3, 1, 0, 3, 0]
    vertices = dict(x1=0, y1=0, z1=0, x2=2, y2=0, z2=0, x3=2, y3=3, z3=1)
    await cad.invoke("draw_3d_face", **vertices, y4=5, z4=0, expect_error=True)
    await cad.invoke("draw_3d_face", **vertices, x4=0, y4=5, expect_error=True)
    require((await cad.inspect())["entity_count"] == 0, "Incomplete vertex created a face.")
    for handle in (
        await cad.add("draw_3d_mesh", m_size=2, n_size=2, vertices=pts, color="blue"),
        await cad.add("draw_polyface_mesh", vertices=pts, face_list=[1, 2, 3, 4], color="cyan"),
    ):
        props = await cad.entity(handle)
        require(props.get("type"), props)
        await cad.invoke("get_bounding_box", handle=handle)
    triangle = await cad.add("draw_3d_face", **vertices)
    quad = await cad.add("draw_3d_face", **vertices, x4=0, y4=5, z4=0, color="red")
    await cad.reopen()
    for handle, y_max in ((triangle, 3), (quad, 5)):
        require((await cad.entity(handle))["type"] == "AcDbFace", handle)
        close((await cad.invoke("get_bounding_box", handle=handle))["max"], [2, y_max, 1])


@case
async def views(cad):
    await cad.line(3, 6, 22, 14)
    await cad.invoke("zoom_all")
    await cad.invoke("zoom_extents")
    await cad.invoke("zoom_window", x1=2, y1=4, x2=26, y2=18)
    await cad.invoke("zoom_previous")
    await cad.invoke("zoom_center", center_x=14, center_y=9, height=40)
    initial = await cad.invoke("get_current_view")
    await cad.invoke("zoom_scale", scale=2)
    view = await cad.invoke("get_current_view")
    close(view["height"], initial["height"] / 2)
    await cad.invoke("save_named_view", name="Reference")
    require("Reference" in str(await cad.invoke("get_named_views")), "View missing")
    await cad.invoke("pan", x_offset=10, y_offset=-5)
    shifted = await cad.invoke("get_current_view")
    require(shifted["center"] != view["center"], "Pan had no effect")
    await cad.invoke("restore_named_view", name="Reference")
    restored = await cad.invoke("get_current_view")
    close(view["height"], restored["height"])
    close(view["center"], restored["center"])
    await cad.invoke("delete_named_view", name="Reference")
    require("Reference" not in str(await cad.invoke("get_named_views")), "View still exists")


@case
async def ucs(cad):
    await cad.invoke("get_active_ucs")
    await cad.invoke(
        "create_ucs",
        origin_x=10,
        origin_y=20,
        origin_z=0,
        x_axis_x=11,
        x_axis_y=20,
        x_axis_z=0,
        y_axis_x=10,
        y_axis_y=21,
        y_axis_z=0,
        name="Offset",
    )
    require("Offset" in str(await cad.invoke("get_all_ucs")), "Missing UCS")
    await cad.invoke("set_active_ucs", name="Offset")
    active = await cad.invoke("get_active_ucs")
    close(active["origin"], [10, 20, 0])


@case
async def layouts(cad):
    await cad.invoke("create_layout", name="Sheet")
    require("Sheet" in str(await cad.invoke("get_layouts")), "Layout missing")
    await cad.invoke("set_active_layout", name="Sheet")
    space = await cad.invoke("get_active_space_info")
    require(space["active_space"] == 0, space)
    handle = await cad.add("add_viewport", center_x=100, center_y=70, width=90, height=60)
    await cad.invoke("set_viewport_properties", handle=handle, custom_scale=0.02, on=True, display_locked=True)
    all_views = await cad.invoke("get_viewports")
    vp = next(v for v in all_views if v["handle"] == handle)
    require(vp["display_locked"], vp)
    close(vp["custom_scale"], 0.02)


@case
async def polylines(cad):
    h = await cad.add("draw_polyline", points=[0, 0, 10, 0, 10, 10], closed=True)
    close((await cad.invoke("polyline_num_vertices", handle=h))["vertices"], 3)
    close((await cad.invoke("polyline_get_point_at_param", handle=h, param=2.5))["point"], [5, 5, 0])
    await cad.invoke("polyline_set_bulge", handle=h, index=0, bulge=1.0)
    close((await cad.invoke("polyline_get_bulge", handle=h, index=0))["bulge"], 1)
    close((await cad.invoke("polyline_get_point_at_param", handle=h, param=0.5))["point"], [5, -5, 0])
    require((await cad.invoke("polyline_get_segment_type", handle=h, index=0))["type"] == "arc", "Arc was lost")
    await cad.invoke("polyline_set_width", handle=h, seg_index=1, start_width=0.2, end_width=0.4)
    sw = await cad.invoke("polyline_get_width", handle=h, seg_index=1)
    close([sw["start_width"], sw["end_width"]], [0.2, 0.4])
    await cad.invoke("polyline_add_vertex", handle=h, index=2, x=15, y=3)
    close((await cad.invoke("polyline_num_vertices", handle=h))["vertices"], 4)
    close((await cad.invoke("polyline_get_point_at_param", handle=h, param=2))["point"], [15, 3, 0])
    await cad.invoke("polyline_constant_width", handle=h, width=0.25)
    close((await cad.invoke("polyline_constant_width", handle=h))["constant_width"], 0.25)
    space = await cad.add("draw_3d_polyline", points=[0, 0, 1, 2, 4, 3, 8, 6, 1], closed=False)
    close((await cad.entity(space))["vertices"][1], [2, 4, 3])
    close((await cad.invoke("polyline_get_point_at_param", handle=space, param=1.25))["point"], [3.5, 4.5, 2.5])
    await cad.invoke("polyline_get_segment_type", handle=space, index=2, expect_error=True)
    for tool, params in (
        ("polyline_set_bulge", dict(index=0, bulge=0.25)),
        ("polyline_get_bulge", dict(index=0)),
        ("polyline_set_width", dict(seg_index=0, start_width=1, end_width=2)),
        ("polyline_get_width", dict(seg_index=0)),
        ("polyline_add_vertex", dict(index=0, x=1, y=2)),
        ("polyline_constant_width", dict(width=1)),
    ):
        await cad.invoke(tool, handle=space, expect_error=True, **params)
    await cad.invoke("polyline_add_vertex", handle=h, index=-1, x=7, y=14)
    close((await cad.invoke("polyline_get_point_at_param", handle=h, param=4))["point"], [7, 14, 0])


@case
async def colors(cad):
    h = await cad.line(color="red")
    close((await cad.entity(h))["color"], 1)
    await cad.invoke("set_entity_properties", handle=h, color=4, linetype_scale=1.5, lineweight=35, visible=True)
    item = await cad.entity(h)
    close([item["color"], item["linetypescale"], item["lineweight"]], [4, 1.5, 35])
    for mode in (40, "ByBlock", "ByLayer"):
        await cad.invoke("set_entity_transparency", handle=h, transparency=mode)
        value = (await cad.entity(h))["entity_transparency"]
        require(str(value).lower() == str(mode).lower(), value)
    await cad.invoke("set_entity_transparency", handle=h, transparency=91, expect_error=True)
    await cad.invoke("highlight_entity", handle=h, color=5)
    close((await cad.entity(h))["color"], 5)
    h2 = await cad.circle(30)
    await cad.invoke("highlight_entities", handles=[h, h2], color=1)
    close((await cad.entity(h2))["color"], 1)
    await cad.invoke("reset_entity_color", handle=h, original_color=4)
    close((await cad.entity(h))["color"], 4)
    await cad.invoke("set_entity_truecolor", handle=h, red=22, green=91, blue=155)
    require((await cad.entity(h))["true_color"] == dict(red=22, green=91, blue=155), "RGB readback failed")


@case
async def target_display(cad):
    left, right = await cad.circle(10), await cad.circle(50)
    await cad.invoke("set_entity_truecolor", handle=left, red=22, green=91, blue=155)
    await cad.invoke("zoom_window", x1=0, y1=-10, x2=60, y2=10)
    await cad.reopen()
    await cad.invoke("scan_all_entities", detail_level="standard", derive_topology=False)
    plan = {
        "steps": [
            {"op": "scale_entity", "args": {"handle": h, "base_point": [x, 0, 0], "scale": 1.1}}
            for h, x in ((left, 10), (right, 50))
        ]
    }
    baseline = await cad.invoke("get_variable", variable_name="DBMOD")
    for mode in ("show", "clear"):
        result = await cad.invoke("dry_run_cad_plan", plan=plan, target_display=mode)
        require(result["data"]["target_display"] == {"mode": mode, "handles": sorted((left, right))}, result)
        data = await cad.entity(left)
        require(data["true_color"] == dict(red=22, green=91, blue=155), data)
        close(data["radius"], 5)
        close((await cad.entity(right))["radius"], 5)
        require(await cad.invoke("get_variable", variable_name="DBMOD") == baseline, "Display dirtied the drawing.")
    # Only preview this deletion. The single variable has to reach both the
    # resolved argument list and the temporary native selection.
    mixed = {
        "variables": {"other": right},
        "steps": [plan["steps"][0], {"op": "delete_entities", "args": {"handles": "$other"}}],
    }
    for mode in ("show", "clear"):
        result = await cad.invoke("dry_run_cad_plan", plan=mixed, target_display=mode)
        require(result["data"]["steps"][1]["args"]["handles"] == [right], result)
        require(result["data"]["target_display"]["handles"] == sorted((left, right)), result)
    require(await cad.invoke("get_variable", variable_name="DBMOD") == baseline, "Mixed preview changed DBMOD.")
    close((await cad.entity(right))["radius"], 5)
    plan["steps"][1]["args"]["handle"] = "FFFFFF"
    await cad.invoke("dry_run_cad_plan", plan=plan, target_display="show", expect_error=True)


@case
async def hatches(cad):
    edge = await cad.add("draw_rectangle", x1=0, y1=0, x2=40, y2=25)
    hole = await cad.circle(12, 14, 4)
    h = await cad.add("add_hatch", pattern_name="ANSI31", boundary_handles=[edge], color="red")
    await cad.invoke("hatch_add_inner_loop", handle=h, inner_handles=[hole])
    await cad.invoke("hatch_set_properties", handle=h, pattern_scale=1.25, pattern_angle=-30, hatch_style=0)
    await cad.invoke("hatch_set_properties", handle=h, pattern_scale=2, pattern_double=True, expect_error=True)
    unchanged = await cad.invoke("hatch_get_properties", handle=h)
    close(math.remainder(unchanged["pattern_angle"] + 30, 360), 0)
    close(unchanged["pattern_scale"], 1.25)
    await cad.invoke("hatch_set_properties", handle=h, pattern_angle=375)
    data = await cad.invoke("hatch_get_properties", handle=h)
    close(math.remainder(data["pattern_angle"] - 15, 360), 0)
    close(data["pattern_scale"], 1.25)
    close(data["area"], 1000 - 16 * math.pi)
    shape = await cad.invoke("compute_effective_area", handles=[h], chord_tolerance=0.002)
    require(not shape["errors"] and not any("hatch loop" in str(x) for x in shape["warnings"]), shape)
    close(shape["effective_union_area"], 1000 - 16 * math.pi, 0.1)
    require(data["number_of_loops"] == 2 and data["pattern_name"] == "ANSI31", data)
    await cad.invoke("hatch_set_gradient", handle=h, gradient_type=9, expect_error=True)
    data = await cad.invoke("hatch_get_properties", handle=h)
    require(data["pattern_name"] == "ANSI31" and not data["gradient"], data)
    await cad.invoke("hatch_set_gradient", handle=h, gradient_type=1, color1="cyan", color2="red")
    await cad.invoke("hatch_set_properties", handle=h, pattern_angle=45, expect_error=True)
    await cad.reopen()
    data = await cad.invoke("hatch_get_properties", handle=h)
    require(data["gradient_name"] == "CYLINDER" and data["number_of_loops"] == 2, data)
    close(data["gradient_color1"], [0, 255, 255])
    close(data["gradient_color2"], [255, 0, 0])


@case
async def fault_gradient_readback(cad):
    """Report a failed check after a real conversion to exercise SetPattern on rollback."""
    from unittest.mock import patch
    from src import hatch_gradient

    edge = await cad.add("draw_rectangle", x1=0, y1=0, x2=40, y2=25)
    h = await cad.add("add_hatch", pattern_name="ANSI31", boundary_handles=[edge])
    await cad.invoke("hatch_set_properties", handle=h, pattern_scale=1.25, pattern_angle=15)
    original = hatch_gradient.describe
    converted = []

    def fail_after_readback(hatch):
        observed = original(hatch)
        converted.append(observed["gradient_name"])
        raise RuntimeError("Injected gradient verification failure")

    with patch.object(hatch_gradient, "describe", fail_after_readback):
        error = await cad.invoke(
            "hatch_set_gradient", handle=h, gradient_type=1, color1="cyan", color2="red", expect_error=True
        )
    require(converted == ["CYLINDER"] and "Injected gradient verification failure" in str(error), error)
    require("restoration unconfirmed" not in str(error), error)
    await cad.reopen()
    restored = await cad.invoke("hatch_get_properties", handle=h)
    require(restored["pattern_name"] == "ANSI31" and not restored["gradient"], restored)
    require(restored["number_of_loops"] == 1 and restored["associative"], restored)
    close([restored[k] for k in ("pattern_scale", "pattern_angle", "area")], [1.25, 15, 1000])


@case
async def hatch_compound(cad):
    outer = await cad.add("draw_rectangle", x1=0, y1=0, x2=40, y2=25)
    additional = await cad.add("draw_rectangle", x1=50, y1=0, x2=60, y2=10)
    edges = [
        await cad.line(8, 5, 18, 5),
        await cad.line(18, 5, 18, 10),
        await cad.line(18, 10, 8, 10),
        await cad.line(8, 10, 8, 5),
    ]
    hatch = await cad.add("add_hatch", pattern_name="ANSI31", boundary_handles=[outer])

    async def check(loops, area):
        props = await cad.invoke("hatch_get_properties", handle=hatch)
        require(props["number_of_loops"] == loops and props["associative"], props)
        close(props["area"], area)
        geometry = await cad.invoke("compute_effective_area", handles=[hatch])
        require(not geometry["errors"] and not any("hatch loop" in str(w) for w in geometry["warnings"]), geometry)
        close(geometry["effective_union_area"], area)
        require((await cad.inspect())["entity_count"] == 7, "Appending a boundary created unrelated objects.")

    await cad.invoke("hatch_add_inner_loop", handle=hatch, inner_handles=edges[:-1], expect_error=True)
    await check(1, 1000)
    hole = await cad.invoke("hatch_add_inner_loop", handle=hatch, inner_handles=edges)
    require("islands: 1" in hole and "count: 4" in hole and "loop_count: 2" in hole, hole)
    await check(2, 950)
    await cad.invoke("hatch_add_inner_loop", handle=hatch, inner_handles=edges, expect_error=True)
    added = await cad.invoke("hatch_add_boundary", handle=hatch, boundary_handles=[additional])
    require("loop_count: 3" in added and output_handles(added) == [hatch], added)
    await check(3, 1050)
    await cad.reopen()
    await check(3, 1050)


@case
async def legacy_hatch(cad):
    import re

    edge = await cad.circle()
    pending = await cad.invoke("add_hatch", pattern_name="ANSI32")
    code = re.search(r"pending-hatch:[\w-]+", str(pending))
    require(code and (await cad.inspect())["entity_count"] == 1, pending)
    h = await cad.add("hatch_add_boundary", handle=code.group(0), boundary_handles=[edge])
    data = await cad.invoke("hatch_get_properties", handle=h)
    close(data["area"], 25 * math.pi)


@case
async def layers(cad):
    name = "Verification"
    await cad.invoke("load_linetype", name="CENTER", filename="acadiso.lin")
    require("CENTER" in str(await cad.invoke("get_linetypes")).upper(), "Linetype missing")
    await cad.invoke("create_layer", name=name, color=4, linetype="CENTER", lineweight=25)
    await cad.invoke("set_current_layer", name=name)
    h = await cad.line()
    require((await cad.entity(h))["layer"] == name, "Layer assignment failed")
    await cad.invoke("set_current_layer", name="0")
    for tool in ("lock_layer", "unlock_layer", "turn_off_layer", "turn_on_layer", "freeze_layer", "thaw_layer"):
        await cad.invoke(tool, name=name)
    for layer in ("InitiallyOff", "FrozenOn", "Visible"):
        await cad.invoke("create_layer", name=layer)
    await cad.invoke("turn_off_layer", name="InitiallyOff")
    await cad.invoke("freeze_layer", name="FrozenOn")
    original = await cad.invoke("get_all_layers")
    await cad.invoke("isolate_layer", name=name)
    require((await cad.inspect())["active_layer"] == name, "Isolated layer is not active.")
    isolated = await cad.invoke("get_all_layers")
    for layer, state in (("InitiallyOff", "关闭"), ("FrozenOn", "冻结"), ("Visible", "关闭"), (name, "正常")):
        require(any(layer in line and line.endswith(f"[{state}]") for line in isolated.splitlines()), isolated)
    await cad.invoke("unisolate_layers")
    require((await cad.inspect())["active_layer"] == "0", "Original active layer was not restored.")
    require(await cad.invoke("get_all_layers") == original, "Layer state did not survive isolation.")
    await cad.invoke("rename_layer", old_name=name, new_name="Checked")
    require((await cad.entity(h))["layer"] == "Checked", "Renamed layer missing")
    await cad.invoke("create_layer", name="Unused")
    await cad.invoke("delete_layer", name="Unused")
    layers = str(await cad.invoke("get_all_layers"))
    require("Checked" in layers and "Unused" not in layers, layers)


@case
async def links(cad):
    h = await cad.circle()
    await cad.invoke(
        "add_hyperlink", handle=h, url="https://example.org/drawing", description="Drawing", named_location="A1"
    )
    info = await cad.invoke("get_hyperlinks", handle=h)
    require(info["count"] == 1 and info["hyperlinks"][0]["named_location"] == "A1", info)
    await cad.invoke("remove_hyperlink", handle=h, index=0)
    close((await cad.invoke("get_hyperlinks", handle=h))["count"], 0)
    await cad.invoke("get_extension_dictionary", handle=h)
    require((await cad.entity(h))["has_extension_dictionary"], "Missing extension dictionary")
    names = await cad.invoke("get_dictionaries")
    for expected in ("ACAD_GROUP", "ACAD_LAYOUT", "ACAD_MATERIAL", "ACAD_MLINESTYLE"):
        require(str(names).count(expected) == 1, names)


@case
async def data(cad):
    h = await cad.circle()
    groups = {
        "P018": [(1000, "Housing"), (1040, 116.5), (1070, 18)],
        "P018.V2": [(1000, "承重墙"), (1070, -32768), (1070, 32767), (1071, -(2**31)), (1071, 2**31 - 1)],
    }
    for app, records in groups.items():
        await cad.invoke("create_registered_application", name=app)
        require(app in str(await cad.invoke("get_registered_applications")), "XData application missing")
        empty = await cad.invoke("get_xdata", handle=h, app_name=app)
        require(empty["count"] == 0 and empty["xdata"] == [], empty)
        pairs = [{"code": code, "value": value} for code, value in records]
        await cad.invoke("set_xdata", handle=h, app_name=app, data_pairs=pairs)
    await cad.reopen()
    all_rows = (await cad.invoke("get_xdata", handle=h))["xdata"]
    for app, records in groups.items():
        data = await cad.invoke("get_xdata", handle=h, app_name=app)
        expected = [{"code": code, "value": str(value)} for code, value in [(1001, app), *records]]
        require(data["count"] == len(expected) and data["xdata"] == expected, data)
        start = all_rows.index(expected[0])
        require(all_rows[start : start + len(expected)] == expected, all_rows)


@case
async def materials(cad):
    name = "Bronze"
    await cad.invoke("create_material", name=name, description="Case test")
    require(name in str(await cad.invoke("get_materials")), "Material missing")
    await cad.invoke("set_active_material", material_name=name)
    h = await cad.box(0)
    await cad.invoke("set_entity_material", handle=h, material_name=name)
    require((await cad.entity(h)).get("material") == name, "Material readback failed")


@case
async def groups(cad):
    a, b = await cad.circle(), await cad.circle(20)
    for invalid in ([], [a, a], [a, "FFFEEA"]):
        await cad.invoke("create_group", name="Rejected", handles=invalid, expect_error=True)
    require("Rejected" not in str(await cad.invoke("get_all_groups")), "Incomplete group left behind.")
    await cad.invoke("create_group", name="Pair", handles=[b, a])
    require("Pair" in str(await cad.invoke("get_all_groups")), "Group missing")


@case
async def primitives(cad):
    arc = await cad.add("draw_arc", center_x=0, center_y=0, radius=4, start_angle=10, end_angle=110, color="green")
    circle = await cad.circle(14, 0, 3, color="yellow")
    ellipse = await cad.add("draw_ellipse", center_x=30, center_y=0, major_x=5, major_y=0, radius_ratio=0.6)
    partial = await cad.add(
        "draw_ellipse_arc",
        center_x=42,
        center_y=0,
        major_x=5,
        major_y=0,
        radius_ratio=0.4,
        start_angle=0,
        end_angle=90,
        color="magenta",
    )
    polygon = await cad.add("draw_polygon", center_x=20, center_y=20, sides=6, radius=4, start_angle=30)
    spline = await cad.add("draw_spline", fit_points=[0, 20, 0, 2, 24, 0, 4, 20, 0, 6, 23, 0], color="red")
    point = await cad.add("draw_point", x=3, y=3, z=2)
    annulus = output_handles(await cad.invoke("draw_donut", center_x=40, center_y=20, inner_radius=2, outer_radius=5))
    require(len(annulus) == 2, "Expected inner and outer circles")
    await cad.reopen()
    for h, kind in (
        (arc, "Arc"),
        (circle, "Circle"),
        (ellipse, "Ellipse"),
        (partial, "Ellipse"),
        (polygon, "Polyline"),
        (spline, "Spline"),
        (point, "Point"),
    ):
        props = await cad.entity(h)
        require(kind in props["type"], props)
    close((await cad.entity(circle))["radius"], 3)


def check_direction(actual, expected, *, bidirectional=False):
    require(actual and len(actual) == 3 and all(map(math.isfinite, actual)), actual)
    length = math.hypot(*actual)
    require(length > 0, actual)
    sign = -1 if bidirectional and sum(a * b for a, b in zip(actual, expected)) < 0 else 1
    close([sign * v / length for v in actual], [v / math.hypot(*expected) for v in expected])


@case
async def spline_tangents(cad):
    requests = [
        {"start_tangent": [0, 3, 0]},
        {"end_tangent": [3, 0, 0]},
        {"start_tangent": [0, 3, 0], "end_tangent": [3, 0, 0]},
    ]
    checks = []
    for i, tangents in enumerate(requests):
        x = 20 * i
        points = [x, 0, 0, x + 2, 4, 0, x + 4, 0, 0, x + 6, 3, 0]
        handle = await cad.add("draw_spline", fit_points=points, **tangents)
        checks.append((handle, points, tangents))
    await cad.reopen()
    for handle, points, tangents in checks:
        props = await cad.entity(handle)
        close(props["fit_points"], [points[i : i + 3] for i in range(0, len(points), 3)])
        for name, requested in tangents.items():
            check_direction(props[name], requested)


@case
async def rays(cad):
    a = await cad.add(
        "draw_ray", origin_x=10, origin_y=-8, origin_z=7, direction_x=3, direction_y=4, direction_z=-2, color="green"
    )
    b = await cad.add(
        "draw_xline", point1_x=-2, point1_y=5, point1_z=7, point2_x=4, point2_y=2, point2_z=3, color="blue"
    )
    c = await cad.add("draw_mline", points=[0, 0, 10, 0, 20, 5], color="red")
    await cad.invoke("draw_ray", origin_x=10, origin_y=0, direction_x=0, expect_error=True)
    await cad.invoke("draw_xline", point1_x=4, point1_y=2, point2_x=4, point2_y=2, expect_error=True)
    require((await cad.inspect())["entity_count"] == 3, "Invalid inputs created construction geometry.")
    await cad.reopen()
    for handle, kind, base, vector in (
        (a, "AcDbRay", [10, -8, 7], [3, 4, -2]),
        (b, "AcDbXline", [-2, 5, 7], [6, -3, -4]),
    ):
        props = await cad.entity(handle)
        require(props["type"].lower() == kind.lower(), props)
        close(props["base_point"], base)
        check_direction(props["direction_vector"], vector, bidirectional=handle == b)
    require((await cad.entity(c))["type"].lower() == "acdbmline", "Multiline missing after reopen")


@case
async def tracing(cad):
    a = await cad.add("draw_2d_solid", p1_x=0, p1_y=0, p2_x=0, p2_y=8, p3_x=10, p3_y=0, p4_x=10, p4_y=8, color="red")
    b = await cad.add("draw_trace", points=[20, 0, 20, 2, 30, 0, 30, 2], color="blue")
    for h in (a, b):
        require((await cad.entity(h))["type"] in ("AcDbTrace", "AcDbSolid"), h)
        await cad.invoke("get_bounding_box", handle=h)


@case
async def mleader(cad):
    tol = await cad.add("draw_tolerance", text="0.02", insert_x=50, insert_y=30)
    require((await cad.entity(tol))["type"] == "AcDbFcf", tol)
    leader = await cad.add(
        "add_mleader",
        text="Detail A",
        points=[[0, 0, 0], [12, 8, 0], [22, 8, 0]],
        text_height=2,
        arrow_size=1.5,
        landing_length=3,
        text_direction="left_to_right",
    )
    data = await cad.entity(leader)
    require("Leader" in data["type"], data)


@case
async def mask(cad):
    start = (await cad.inspect())["entity_count"]
    await cad.invoke("draw_wipeout", p1_x=0, p1_y=0, p2_x=12, p2_y=0, p3_x=12, p3_y=6, p4_x=0, p4_y=6)
    close((await cad.inspect())["entity_count"], start + 1)
    require(str(await cad.invoke("get_variable", variable_name="CMDACTIVE")).endswith("= 0"), "Unfinished command")


@case
async def shx(cad):
    await cad.invoke("load_linetype", name="ZIGZAG", filename="acadiso.lin")
    symbol = await cad.add("add_shape", shape_name="ZIG", x=10, y=10)
    require((await cad.entity(symbol))["type"] == "AcDbShape", symbol)


@case
async def multiple_insert(cad):
    base = await cad.circle(r=1)
    await cad.invoke("create_block", name="Bore", base_x=0, base_y=0, base_z=0, entity_handles=[base])
    grid = await cad.add(
        "insert_minsert_block", block_name="Bore", x=20, y=25, rows=3, cols=4, row_spacing=15, col_spacing=20
    )
    data = await cad.entity(grid)
    require(data["type"] == "AcDbMInsertBlock", data)
    # Four columns and three rows span (60,30) between extreme circle centers.
    # The insertion point alone cannot distinguish swapped rows and columns.
    await cad.reopen()
    await cad.invoke("regen")
    box = await cad.invoke("get_bounding_box", handle=grid)
    close(box["min"], [19, 24, 0])
    close(box["max"], [81, 56, 0])
    data = await cad.entity(grid)
    close([data[k] for k in ("rows", "cols", "row_spacing", "col_spacing")], [3, 4, 15, 20])
    block = await cad.add("insert_block", name="Bore", x=250, y=25)
    label = await cad.add("draw_mtext", text="BASE", insert_x=310, insert_y=25, width=40)
    targets = {grid: [20, 25, 0], block: [250, 25, 0], label: [310, 25, 0]}
    for handle, anchor in targets.items():
        # Anchor coordinates alone cannot tell if AutoCAD applied these edits.
        await cad.invoke("rotate_entity", handle=handle, base_point=anchor, angle=90)
        if handle != label:
            await cad.invoke("scale_entity", handle=handle, base_point=anchor, scale=2)
    await cad.reopen()
    for handle, anchor in targets.items():
        saved = await cad.entity(handle)
        close(saved["insertion_point"], anchor)
        close(saved["rotation"], math.pi / 2)
        if handle != label:
            close(saved["scale"], [2, 2, 2])
    box = await cad.invoke("get_bounding_box", handle=grid)
    close(box["min"], [-42, 23, 0])
    close(box["max"], [22, 147, 0])
    grid = await cad.add(
        "insert_minsert_block", block_name="Bore", x=20, y=120, rows=2, cols=2, row_spacing=15.25, col_spacing=-20.75
    )
    await cad.reopen()
    data = await cad.entity(grid)
    close([data[k] for k in ("rows", "cols", "row_spacing", "col_spacing")], [2, 2, 15.25, -20.75])
    box = await cad.invoke("get_bounding_box", handle=grid)
    close(box["min"], [-1.75, 119, 0])
    close(box["max"], [21, 136.25, 0])
    single = await cad.add("insert_minsert_block", block_name="Bore", x=320, y=145)
    single_data = await cad.entity(single)
    require(single_data.get("rows") == single_data.get("cols") == 1, single_data)
    item = await cad.add("insert_minsert_block", block_name="Bore", x=250, y=155, cols=2, col_spacing=0.125)
    await cad.reopen()
    data = await cad.entity(item)
    close(data["col_spacing"], 0.125)
    box = await cad.invoke("get_bounding_box", handle=item)
    close(box["max"], [251.125, 156, 0])


@case
async def arrays(cad):
    hole = await cad.circle(10, 0, 1)
    await cad.invoke("array_polar", handle=hole, count=1, fill_angle=360, center_x=0, center_y=0, expect_error=True)
    await cad.invoke(
        "array_rectangular", handle=hole, rows=1, columns=1, row_spacing=5, column_spacing=6, expect_error=True
    )
    close((await cad.inspect())["entity_count"], 1)
    polar = await cad.invoke("array_polar", handle=hole, count=4, fill_angle=360, center_x=0, center_y=0)
    close((await cad.inspect())["entity_count"], 4)
    require(len(output_handles(polar)) == 3, polar)
    peg = await cad.circle(30, 0, 1.5)
    grid = await cad.invoke("array_rectangular", handle=peg, rows=3, columns=2, row_spacing=5, column_spacing=6)
    require(len(output_handles(grid)) == 5, grid)
    close((await cad.inspect())["entity_count"], 10)
    await cad.invoke("delete_entities", handles=output_handles(polar) + output_handles(grid))
    await cad.invoke("delete_entity", handle=peg)
    close((await cad.inspect())["entity_count"], 1)


@case
async def transform(cad):
    h = await cad.circle(2, 0, 3)
    await cad.invoke("move_entity", handle=h, from_point=[2, 0, 0], to_point=[12, 0, 0])
    await cad.invoke("rotate_entity", handle=h, base_point=[0, 0, 0], angle=90)
    await cad.invoke("scale_entity", handle=h, base_point=[0, 12, 0], scale=2)
    close((await cad.entity(h))["center"], [0, 12, 0])
    close((await cad.entity(h))["radius"], 6)
    c = await cad.add("copy_entity", handle=h, from_point=[0, 0], to_point=[20, 0])
    close((await cad.entity(c))["center"], [20, 12, 0])
    mirror = await cad.add("mirror_entity", handle=c, line_start=[0, 0, 0], line_end=[0, 1, 0])
    close((await cad.entity(mirror))["center"], [-20, 12, 0])
    offset = await cad.add("offset_entity", handle=mirror, distance=1)
    close((await cad.entity(offset))["radius"], 7)
    await cad.invoke("transform_entity", handle=h, matrix=[[1, 0, 0, 4], [0, 1, 0, 4], [0, 0, 1, 0], [0, 0, 0, 1]])
    close((await cad.entity(h))["center"], [4, 16, 0])


@case
async def math_tools(cad):
    a, b = await cad.line(0, 0, 1, 0), await cad.line(2, 1, 2, 2)
    for option, count in ((0, 0), (3, 1)):
        result = await cad.invoke("intersect_with", handle1=a, handle2=b, extend_option=option)
        close(result["count"], count)
    close(result["points"][0], [2, 0, 0])
    for tool, args, text in (
        ("polar_point", dict(x=3, y=1, z=0, angle_deg=90, distance=5), "6.0000"),
        ("translate_coordinates", dict(x=3, y=4, z=1), "4.0000"),
        ("angle_from_xaxis", dict(x1=0, y1=0, x2=0, y2=10), "90.0000"),
        ("angle_to_real", dict(angle_str="45"), "0.785398"),
        ("angle_to_string", dict(angle_rad=math.pi / 4), "45"),
        ("distance_to_real", dict(dist_str="12.5"), "12.500000"),
        ("real_to_string", dict(value=12.5), "12.5"),
        ("measure_distance", dict(x1=0, y1=0, x2=3, y2=4), "5.0000"),
    ):
        value = await cad.invoke(tool, **args)
        require(text in value, (tool, value))


@case
async def typeface(cad):
    name = "OrbitFace"
    face = await cad.invoke("create_text_style", name=name, font="Arial", height=2.5, width=0.8)
    require("SetFont: Arial" in face, face)
    shx = await cad.invoke("create_text_style", name="OrbitStroke", font="romans.shx", height=2)
    require("FontFile:" in shx, shx)
    await cad.invoke("set_current_text_style", name=name)
    word = await cad.add("draw_text", text="P-018", insert_x=4, insert_y=12, height=2.5)
    await cad.reopen()
    styles = await cad.invoke("get_text_styles")
    stroke = next((line for line in styles.splitlines() if "OrbitStroke " in line), "")
    require("romans" in stroke.casefold() and "高度:2.0" in stroke, stroke or styles)
    row = next((line for line in styles.splitlines() if "OrbitFace " in line), "")
    require("arial" in row.casefold() and "高度:2.5" in row and "宽度:0.8" in row, row or styles)
    data = await cad.entity(word)
    require(data["style_name"] == name and data["text_string"] == "P-018", data)
    close(data["height"], 2.5)


@case
async def table(cad):
    name = "Orbit"
    await cad.invoke("create_text_style", name=name, font="arial.ttf", width=0.95)
    await cad.invoke("set_current_text_style", name=name)
    require(name in str(await cad.invoke("get_text_styles")), "Missing font")
    h = await cad.add("add_table", insert_x=0, insert_y=100, rows=4, columns=2, row_height=9, column_width=30)
    await cad.invoke("edit_table_cell", table_handle=h, row=4, col=0, text="Outside", expect_error=True)
    initial = await cad.invoke("edit_table_cell", table_handle=h, row=2, col=0, text="01", auto_row_height=False)
    require("cell_text_matches: True" in initial and "auto_row_height_supported:" in initial, initial)
    if "auto_row_height_supported: False" in initial:
        require("layout_warnings:" in initial, initial)
        await cad.invoke("format_table", table_handle=h, auto_row_height=True, expect_error=True)
    await cad.invoke("edit_table_cell", table_handle=h, row=2, col=1, text="PCD 84")
    for value in ("01", ""):
        await cad.invoke("edit_table_cell", table_handle=h, row=3, col=0, text=value)
    await cad.invoke("edit_table_cell", table_handle=h, row=3, col=1, text="参考 <>±0.1")
    formatted = await cad.invoke(
        "format_table",
        table_handle=h,
        title_text_height=3,
        header_text_height=2.5,
        data_text_height=2,
        column_widths=[20, 35],
        row_heights=[10, 9, 8, 8],
        auto_row_height=False,
        cell_margin_horizontal=1,
        cell_margin_vertical=0.5,
    )
    require("column_width_matches: True" in formatted and "row_height_matches: True" in formatted, formatted)
    require("skipped_text_heights: []" in formatted, formatted)
    for row, value in enumerate(("TITLE4", "HEADER4")):
        await cad.invoke("edit_table_cell", table_handle=h, row=row, col=0, text=value)
    short = await cad.add("add_table", insert_x=80, insert_y=100, rows=2, columns=2, row_height=9, column_width=30)
    for row, value in enumerate(("TITLE2", "HEADER2")):
        await cad.invoke("edit_table_cell", table_handle=short, row=row, col=0, text=value)
    receipt = await cad.invoke(
        "format_table", table_handle=short, title_text_height=2.5, header_text_height=2, data_text_height=3.5,
        row_heights=[9, 9], cell_margin_vertical=0,
    )
    require("skipped_text_heights: ['data']" in receipt and "absent row types: data" in receipt, receipt)
    await cad.reopen()
    before = await cad.invoke("get_variable", variable_name="DBMOD")
    rejected = await cad.invoke(
        "format_table", table_handle=short, data_text_height=4, column_widths=[50], expect_error=True
    )
    require("No matching table rows" in rejected, rejected)
    require(await cad.invoke("get_variable", variable_name="DBMOD") == before == "DBMOD = 0", before)
    page = await cad.invoke("get_entity_properties", handle=h, table_cell_limit=3, table_cell_offset=4)
    require(page["cells"][0]["text"] == "01", page)
    require(page["next_cell_offset"] == 7 and page["cells"][1]["text"] == "PCD 84", page)
    require(page["cells"][2]["text"] == "", page)
    last = await cad.invoke("get_entity_properties", handle=h, table_cell_limit=1, table_cell_offset=7)
    require(last["cells"][0]["text"] == "参考 <>±0.1", last)
    await cad.invoke("get_entity_properties", handle=h, table_cell_limit=257, expect_error=True)
    await _check_table_graphics(cad, short, h)


async def _check_table_graphics(cad, short, full):
    """Measure display text after saving, closing, reopening and exporting both tables."""
    import ezdxf

    output = cad.folder / "table-heights.dxf"
    require(not output.exists(), "Expected a new export path.")
    await cad.invoke("export_dxf", filepath=str(output))
    drawing = ezdxf.readfile(output)
    checks = {}
    for handle, expected in (
        (short, {"TITLE2": 2.5, "HEADER2": 2.0}),
        (full, {"TITLE4": 3.0, "HEADER4": 2.5, "PCD 84": 2.0}),
    ):
        table = drawing.entitydb[handle]
        block = drawing.blocks[table.dxf.geometry]
        found = {}
        for text in block.query("MTEXT"):
            key = text.plain_text()
            if key in expected:
                require(key not in found, f"Duplicate table label {key}")
                found[key] = text.dxf.char_height
        require(found.keys() == expected.keys(), found)
        for key, value in expected.items():
            close(found[key], value)
        checks[handle] = found
    report = {"reopened": True, "display_heights_mm": checks, "skipped_data_row": short, "unchanged_dbmod": 0}
    (cad.folder / "table.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


@case
async def fault_missing_setcellvalue(cad):
    """Simulate an older binding. Only the capability probe changes. SetText and GetText are native."""
    from unittest.mock import patch
    from src.cad_controller import CADController

    original = CADController._table_target
    hidden = []

    class LegacyBinding:
        def __init__(self, table):
            self._table = table

        def __getattr__(self, name):
            if name == "SetCellValue":
                hidden.append(name)
                raise AttributeError(name)
            return getattr(self._table, name)

    def legacy_target(controller, handle):
        table, rows, columns = original(controller, handle)
        return LegacyBinding(table), rows, columns

    h = await cad.add("add_table", insert_x=0, insert_y=100, rows=4, columns=2, row_height=9, column_width=30)
    with patch.object(CADController, "_table_target", legacy_target):
        reply = await cad.invoke("edit_table_cell", table_handle=h, row=2, col=0, text="参考 <>±0.1")
    require(hidden == ["SetCellValue"] and "cell_text_matches: True" in reply, reply)
    await cad.reopen()
    page = await cad.invoke("get_entity_properties", handle=h, table_cell_limit=1, table_cell_offset=4)
    require(page["cells"][0]["text"] == "参考 <>±0.1", page)


@case
async def named_plot(cad):
    h = await cad.line()
    await cad.invoke("set_entity_plot_style", handle=h, plot_style="Normal")
    await cad.reopen()
    data = await cad.entity(h)
    require(data["plot_style_name"].casefold() == "normal", data)


@case
async def foreign_text_group(cad):
    """Hold the undo mark in one DWG and try to edit a second owned DWG."""
    target = cad.path
    handle = await cad.add("draw_text", text="guard-40", insert_x=0, insert_y=10, color="green")
    await cad.invoke("save_drawing")
    await cad.finish()
    await cad.new("undo-owner")
    owner = cad.path
    await cad.invoke("begin_undo_group", name="first")
    try:
        await cad.call("open_drawing", filepath=str(target))
        cad.active = target
        await cad.inspect()
        before = await cad.invoke("get_variable", variable_name="DBMOD")
        matches = await cad.invoke("find_text", pattern="guard-", highlight_color=0)
        require(output_handles(matches) == [handle], matches)
        recolor = await cad.invoke("find_text", pattern="guard-", highlight_color=2, expect_error=True)
        update = await cad.invoke("replace_text", find="guard-", replace="changed-", expect_error=True)
        for reply in (recolor, update):
            require("undo group" in str(reply).casefold(), reply)
        after = await cad.invoke("get_variable", variable_name="DBMOD")
        require(before == after, (before, after))
        require("guard-40" in await cad.invoke("find_text", pattern="guard-", highlight_color=0), matches)
    finally:
        if cad.active == target:
            await cad.finish()
            cad.active = owner
        await cad.invoke("end_undo_group", name="first")
    require((await cad.inspect())["entity_count"] == 0, "Undo group changed the owner drawing.")
    target.with_suffix(".json").write_text(
        json.dumps({"target": handle, "dbmod_before": before, "dbmod_after": after,
                    "readable": True, "refused": ["find_text(highlight)", "replace_text"]}, indent=2) + "\n",
        encoding="utf-8",
    )


@case
async def undo_groups(cad):
    a = await cad.line()
    for name in ("undo", "redo"):
        await cad.invoke(name, count=-1, expect_error=True)
    await cad.invoke("begin_undo_group", name="discard")
    await cad.circle(10)
    await cad.circle(20)
    require((await cad.inspect())["entity_count"] == 3, "Group did not write.")
    await cad.invoke("rollback_undo_group", name="discard")
    require((await cad.inspect())["entity_count"] == 1, "Group did not roll back.")
    close((await cad.entity(a))["length"], 10)
    await cad.invoke("begin_undo_group", name="retain")
    b = await cad.circle(5, 5)
    await cad.invoke("end_undo_group", name="retain")
    require((await cad.inspect())["entity_count"] == 2, "Group did not commit.")
    await cad.invoke("undo")
    require((await cad.inspect())["entity_count"] == 1, "Group did not undo.")
    await cad.invoke("redo")
    require((await cad.inspect())["entity_count"] == 2, "Group did not redo.")
    close((await cad.entity(b))["center"], [5, 5, 0])


@case
async def maintenance(cad):
    a = await cad.line()
    await cad.invoke("purge_drawing")
    await cad.invoke("audit_drawing")
    await cad.invoke("regen")
    await cad.invoke("send_command", command="_.REGEN\n")
    require((await cad.inspect())["entity_count"] == 1, "Entity count changed.")
    close((await cad.entity(a))["length"], 10)


@case
async def footprints(cad):
    handles = [await cad.add("draw_rectangle", x1=x, y1=0, x2=x + 20, y2=10) for x in [0, 10]]
    far = await cad.circle(100, 100, 10)
    await cad.invoke("get_current_view")
    await cad.invoke("regen")
    await cad.invoke("scan_entities_in_area", x_min=-1, y_min=-1, x_max=31, y_max=11)
    await cad.invoke("zoom_window", x1=-10, y1=-10, x2=50, y2=30)
    area = await cad.invoke("scan_entities_in_area", x_min=-1, y_min=-1, x_max=31, y_max=11)
    require(all(h in str(area) for h in handles) and far not in str(area), area)
    effective = await cad.invoke("get_effective_entities", expand_blocks=True, handles=handles)
    require(len(effective["entities"]) == 2, effective)
    result = await cad.invoke("compute_effective_area", expand_blocks=True, handles=handles, unit_to_meters=0.001)
    close(result["raw_sum_area"], 400)
    close(result["effective_union_area"], 300)
    close(result["overlap_area"], 100)


@case
async def snapshots(cad):
    await cad.line()
    await cad.circle()
    await cad.invoke("scan_all_entities", detail_level="full")
    stats = await cad.invoke("get_entity_statistics")
    require("2" in str(stats) and "Circle" in str(stats) and "Line" in str(stats), stats)
    await cad.invoke("create_snapshot", name="marker_two")
    snaps = await cad.invoke("get_snapshots")
    require("marker_two" in str(snaps), snaps)


@case
async def journal_hatch(cad):
    edge = await cad.circle()
    plan = {
        "steps": [
            {
                "step_id": "fill",
                "op": "add_hatch",
                "args": {"pattern_name": "ANSI32"},
                "save_as": "$h",
                "postconditions": [{"type": "exists", "target": "$h"}],
                "expect": {"entity_type": "AcDbHatch"},
            },
            {
                "step_id": "boundary",
                "op": "hatch_add_boundary",
                "args": {"handle": "$h", "boundary_handles": [edge]},
                "depends_on": ["fill"],
                "save_as": "$filled",
                "postconditions": [{"type": "exists", "target": "$filled"}],
            },
        ]
    }
    data = await cad.execute(plan, "legacy-hatch-001")
    require((await cad.inspect())["entity_count"] == 2, data)
    await cad.invoke("execute_cad_plan", plan=plan, allow_modify=True, request_id="legacy-hatch-001", expect_error=True)
    require((await cad.inspect())["entity_count"] == 2, "Repeated hatch was created.")


@case
async def legacy_polyline(cad):
    # Release 12 POLYLINE / VERTEX records, independent of the current PLINETYPE.
    path = cad.folder / "old-path.dxf"
    rows = [
        "0",
        "SECTION",
        "2",
        "HEADER",
        "9",
        "$ACADVER",
        "1",
        "AC1009",
        "0",
        "ENDSEC",
        "0",
        "SECTION",
        "2",
        "ENTITIES",
        "0",
        "POLYLINE",
        "8",
        "0",
        "66",
        "1",
        "70",
        "0",
        "10",
        "0",
        "20",
        "0",
        "30",
        "0",
    ]
    for x, y in [(0, 0), (10, 0), (10, 8)]:
        rows.extend(["0", "VERTEX", "8", "0", "10", str(x), "20", str(y), "30", "0", "70", "0"])
    rows.extend(["0", "SEQEND", "8", "0", "0", "ENDSEC", "0", "EOF"])
    with path.open("x", encoding="ascii", newline="\r\n") as stream:
        stream.write("\n".join(rows) + "\n")
    opened = await check_files.import_owned_dxf(cad, path)
    require(opened["entity_count"] == 1, opened)
    hits = output_handles(await cad.invoke("select_all"))
    require(len(hits) == 1, hits)
    h = hits[0]
    data = await cad.entity(h)
    require(data["type"] in ("AcDb2dPolyline", "AcDbPolyline"), data)
    await cad.invoke("polyline_set_bulge", handle=h, index=0, bulge=0.5)
    close((await cad.invoke("polyline_get_point_at_param", handle=h, param=0.5))["point"], [5, -2.5, 0])
    await cad.invoke("polyline_set_width", handle=h, seg_index=1, start_width=0.1, end_width=0.4)
    sw = await cad.invoke("polyline_get_width", handle=h, seg_index=1)
    close([sw["start_width"], sw["end_width"]], [0.1, 0.4])
    if data["type"] == "AcDb2dPolyline":
        await cad.invoke("polyline_add_vertex", handle=h, index=0, x=1, y=0, expect_error=True)


@case
async def print_refusals(cad):
    # Never select a real printer. An absolute PC3 file that does not exist
    # must be rejected before AutoCAD can fall back to another destination.
    missing = cad.folder / "no-such-plotter.pc3"
    require(not missing.exists(), "Unexpected plotter file.")
    refused = await cad.invoke("plot_to_device", plot_config=str(missing), expect_error=True)
    require("PC3" in str(refused), refused)
    refused = await cad.invoke("plot_preview", preview_type=-1, expect_error=True)
    require("preview_type" in str(refused), refused)
    require((await cad.inspect())["entity_count"] == 0, "Print guard changed the drawing.")


async def run_checks(client, folder, selected, *, view_pairs=1, text_pairs=1, localized_fonts=False):
    base = Session(client)
    ready = await base.call("check_runtime_environment", check_autocad=True)
    require(ready["ok"], "Running AutoCAD required.")
    await client.get_prompt("precise_draw_from_spec")
    results = {}
    for name in selected:
        cad = Check(client, folder)
        start = time.perf_counter()
        row = results[name] = {"checks": cad.replies, "ok": False}
        print("START", name, flush=True)
        try:
            await cad.new(name)
            if name == "files_view":
                await check_files.files_view(cad, pairs=view_pairs)
            elif name == "selection_text":
                await check_selection.selection_text(cad, pairs=text_pairs)
            else:
                await CASES[name](cad)
            if name == "typeface" and localized_fonts:
                await check_document.localized_typefaces(cad)
            row["objects"] = (await cad.inspect())["entity_count"]
        except Exception as exc:
            row["error"] = str(exc)[:1000]
            print("FAILED", name, str(exc)[:350], flush=True)
            if cad.active is None:
                # An ambiguous creation failure may already have opened a drawing.
                # Leave it untouched instead of opening more files in this session.
                raise
        finally:
            try:
                if cad.active is not None:
                    await cad.finish()
                if "objects" in row:
                    row["ok"] = True
                    print("PASS", name, flush=True)
            except Exception as exc:
                row["cleanup_error"] = str(exc)[:1000]
                print("FAILED", name, "cleanup", str(exc)[:350], flush=True)
                raise
            finally:
                row["elapsed_ms"] = round((time.perf_counter() - start) * 1000, 2)
                row["timeline"] = cad.timeline
                (folder / "checks.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf8")
    return results


def write_manifest(folder, version, results, *, localized_fonts=False):
    """Publish per-case outcomes, including an interrupted run's failed cleanup."""
    # Keep private workstation paths and drawing metadata out of the public manifest.
    manifest = {"version": version, "setup": ["check_runtime_environment"], "cases": {}}
    for name, row in results.items():
        manifest["cases"][name] = {
            "passed": row["ok"],
            "calls": len(row["timeline"]),
            "tools": sorted({x["tool"] for x in row["timeline"] if not x["is_error"]}),
            "refusals": sorted(
                {x["tool"] for x in row["timeline"] if x["is_error"] and x.get("expected_error") is True}
            ),
        }
        if row["ok"] and name in CASE_REPORTS and (name != "typeface" or localized_fonts):
            manifest["cases"][name]["report_sha256"] = report_digest(folder / CASE_REPORTS[name][0])
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--cases", nargs="+", choices=CASES, default=list(CASES))
    parser.add_argument("--view-pairs", type=int, default=1, help="Repeat direct and mapped exports in files_view.")
    parser.add_argument("--text-pairs", type=int, default=1, help="Repeat highlight/replace in selection_text.")
    parser.add_argument("--localized-fonts", action="store_true", help="Also verify six installed Chinese typefaces.")
    options = parser.parse_args()
    if options.localized_fonts and "typeface" not in options.cases:
        parser.error("--localized-fonts requires typeface.")
    if options.view_pairs < 1 or (options.view_pairs != 1 and "files_view" not in options.cases):
        parser.error("--view-pairs must be positive and requires files_view.")
    if options.text_pairs < 1 or (options.text_pairs != 1 and "selection_text" not in options.cases):
        parser.error("--text-pairs must be positive and requires selection_text.")
    folder = options.output_dir.resolve()
    folder.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="cad-capabilities-") as tmp:
        os.environ.update(
            CAD_MCP_WORKSPACE_ROOT=tmp,
            CAD_MCP_IMAGE_INPUT_ROOTS=str(folder),
            CAD_MCP_IMAGE_OUTPUT_ROOTS=str(folder),
            CAD_MCP_LOG_PATH=str(Path(tmp) / "capabilities.log"),
            CAD_MCP_TOOL_PROFILE="full",
            CAD_MCP_TOOLS_INCLUDE="",
            CAD_MCP_TOOLS_EXCLUDE="",
            CAD_MCP_LOG_LEVEL=os.getenv("CAD_MCP_PROBE_LOG_LEVEL", "WARNING"),
        )
        from src import server

        async def run():
            async with Client(server.mcp, mode="2026-07-28", raise_exceptions=True, read_timeout_seconds=300) as client:
                return await run_checks(
                    client,
                    folder,
                    options.cases,
                    view_pairs=options.view_pairs,
                    text_pairs=options.text_pairs,
                    localized_fonts=options.localized_fonts,
                )

        try:
            results = asyncio.run(run())
        except Exception:
            # A failed teardown leaves the last completed timeline on disk.
            # Retain that failure for the next run without concealing the original exception.
            checks = folder / "checks.json"
            if checks.is_file():
                try:
                    write_manifest(
                        folder, server.mcp.version, json.loads(checks.read_bytes()), localized_fonts=options.localized_fonts
                    )
                except Exception:
                    logging.exception("Unable to recover a partial capability manifest.")
            raise
        finally:
            logging.shutdown()
        write_manifest(folder, server.mcp.version, results, localized_fonts=options.localized_fonts)
        return 0 if all(r["ok"] for r in results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
