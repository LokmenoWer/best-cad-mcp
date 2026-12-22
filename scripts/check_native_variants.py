"""Additional end-to-end cases found by comparing native method returns to source locations."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path

from scripts.check_files import _PDF, _plot_vars, _require_device, _scene
from scripts.verify_design_workflow import require
from src.cad_tools.pdf_validation import validate_pdf_export
from src.operation_result import output_handles


async def _rotated_ucs(cad):
    await cad.invoke(
        "create_ucs",
        origin_x=10,
        origin_y=20,
        origin_z=0,
        x_axis_x=10,
        x_axis_y=21,
        x_axis_z=0,
        y_axis_x=9,
        y_axis_y=20,
        y_axis_z=0,
        name="Rotated",
    )
    await cad.invoke("set_active_ucs", name="Rotated")


async def rotated_view(cad):
    await cad.line(3, 6, 22, 14)
    await _rotated_ucs(cad)
    await cad.invoke("regen", which="active")
    await cad.invoke("zoom_center", center_x=14, center_y=9, height=40)
    original = await cad.invoke("get_current_view")
    await cad.invoke("save_named_view", name="RotatedWindow")
    (record,) = [v for v in await cad.invoke("get_named_views") if v["name"] == "RotatedWindow"]
    require(math.dist(record["target"], [0, 0, 0]) < 1e-6, record)
    require(math.dist(record["center"], [14, 9]) < 1e-6, record)
    await cad.invoke("pan", x_offset=13, y_offset=-7)
    shifted = await cad.invoke("get_current_view")
    expected = [a + b for a, b in zip(original["center"], (13, -7))]
    require(math.dist(expected, shifted["center"][:2]) < 1e-6, (original, shifted))
    await cad.invoke("restore_named_view", name="RotatedWindow")
    restored = await cad.invoke("get_current_view")
    require(math.dist(original["center"], restored["center"]) < 1e-6, (original, restored))
    require(math.isclose(original["height"], restored["height"]), (original, restored))
    await cad.reopen()
    await cad.invoke("zoom_center", center_x=115, center_y=28, height=160)
    await cad.invoke("restore_named_view", name="RotatedWindow")
    reopened = await cad.invoke("get_current_view")
    require(math.dist(reopened.get("wcs", reopened)["center"], [14, 9, 0]) < 1e-6, reopened)
    require(math.isclose(original["height"], reopened["height"]), reopened)
    require((await cad.inspect())["entity_count"] == 1, "View operations changed geometry.")
    return_data = {
        "original": original,
        "stored": record,
        "panned": shifted,
        "restored": restored,
        "reopened": reopened,
    }
    cad.path.with_suffix(".json").write_text(json.dumps(return_data, indent=2) + "\n", encoding="utf-8")


async def rotated_mapping(cad):
    from scripts.check_files import _check_raster_landmarks, _scan

    handles = await _scene(cad)
    await _rotated_ucs(cad)
    await cad.invoke("zoom_center", center_x=88, center_y=66, height=90)
    await _scan(cad, 2)
    path = cad.path.with_suffix(".wmf")
    view = await cad.invoke("get_current_view")
    require(math.dist(view["wcs"]["center"], [88, 66, 0]) < 1e-6, view)
    result = await cad.invoke("export_view_image_with_mapping", filepath=str(path), include_overlay=False)
    snapshot = result["data"]["snapshot"]
    require(snapshot["mapping_view_source"] == "current_autocad_view", snapshot["mapping_view_source"])
    require(snapshot["transform_confidence"] == "normal", snapshot["limitations"])
    distance = _check_raster_landmarks(Path(snapshot["vlm_image_path"]), snapshot["world_to_pixel"])
    require(set(snapshot["visible_handles"]) == handles, snapshot["visible_handles"])
    report = {"camera": view, "landmarks": 6, "max_distance_px": distance, "mapping": snapshot["world_to_pixel"]}
    cad.path.with_suffix(".json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


async def _follow_ucs(cad, *, bottom=False):
    from scripts.check_files import _check_raster_landmarks, _scan

    handles = await _scene(cad)
    # This circle is above the frame in display coordinates but inside the
    # axis-aligned world envelope of the oblique frame.
    extra = await cad.circle(40, 130, 1) if not bottom else None
    await cad.invoke("save_named_view", name="Unrotated")
    await cad.invoke("set_variable", variable_name="UCSFOLLOW", value="1")
    await cad.invoke(
        "create_ucs", name="Follow", origin_x=0, origin_y=0, origin_z=0,
        x_axis_x=-1 if bottom else 4, x_axis_y=0 if bottom else 3, x_axis_z=0,
        y_axis_x=0 if bottom else -3, y_axis_y=1 if bottom else 4, y_axis_z=0,
    )
    await cad.invoke("set_active_ucs", name="Follow")
    await cad.invoke("regen", which="active")
    await cad.invoke("zoom_center", center_x=88, center_y=66, height=124)
    await _scan(cad, 2 if bottom else 3)
    path = cad.path.with_suffix(".wmf")
    view = await cad.invoke("get_current_view")
    reply = await cad.invoke("export_view_image_with_mapping", filepath=str(path), include_overlay=False)
    snap = reply["data"]["snapshot"]
    require(snap["mapping_view_source"] == "current_autocad_view", snap["mapping_view_source"])
    actual = view.get("wcs", view)
    require(math.dist(actual["center"], [88, 66, 0]) < 1e-6, view)
    if bottom:
        require(actual["direction"][2] < 0, view)
    else:
        require(abs(math.sin(view["twist"])) > 0.5, view)
    error = _check_raster_landmarks(Path(snap["vlm_image_path"]), snap["world_to_pixel"])
    require(set(snap["visible_handles"]) == handles, snap["visible_handles"])
    report = {
        "camera": view, "landmarks": 6, "max_distance_px": error, "mapping": snap["world_to_pixel"],
        "visible": sorted(snap["visible_handles"]), "outside": extra, "confidence": snap["transform_confidence"],
    }
    await cad.invoke("set_variable", variable_name="UCSFOLLOW", value="0")
    name = "FollowedWindow" if bottom else "端盖 斜视图"
    await cad.invoke("save_named_view", name=name)
    await cad.invoke("pan", x_offset=13, y_offset=-7)
    if not bottom:
        await cad.invoke("save_named_view", name=name, expect_error=True)
    (stored,) = [v for v in await cad.invoke("get_named_views") if v["name"] == name]
    report["name"] = stored["name"]
    for phase in ("restored", "reopened"):
        if phase == "reopened":
            await cad.reopen()
            await cad.invoke("zoom_center", center_x=24, center_y=17, height=42)
        await cad.invoke("restore_named_view", name="Unrotated")
        reset = await cad.invoke("get_current_view")
        require(abs(math.remainder(reset["twist"], 2 * math.pi)) < 1e-6, reset)
        require(reset.get("wcs", reset)["direction"][2] > 0, reset)
        report[f"before_{phase}"] = reset
        await cad.invoke("restore_named_view", name=name)
        restored = await cad.invoke("get_current_view")
        world = restored.get("wcs", restored)
        require(math.dist(world["center"], actual["center"]) < 1e-6, restored)
        require(math.dist(world["direction"], actual["direction"]) < 1e-6, restored)
        require(math.isclose(restored["height"], view["height"]), restored)
        require(abs(math.remainder(restored["twist"] - view["twist"], 2 * math.pi)) < 1e-6, restored)
        report[phase] = restored
    cad.path.with_suffix(".json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


async def twisted_mapping(cad):
    await _follow_ucs(cad)


async def bottom_mapping(cad):
    await _follow_ucs(cad, bottom=True)


async def empty_view(cad):
    from PIL import Image, ImageChops
    from scripts.check_files import _scan

    handles = await _scene(cad)
    await _scan(cad, 2)
    for index, (x, y, height) in enumerate(((90, 75, 36), (950, 950, 40))):
        await cad.invoke("zoom_center", center_x=x, center_y=y, height=height)
        path = cad.folder / f"view-{index}.wmf"
        reply = await cad.invoke("export_view_image_with_mapping", filepath=str(path), include_overlay=False)
        snap = reply["data"]["snapshot"]
        require(snap["mapping_view_source"] == "current_autocad_view", snap["mapping_view_source"])
        with Image.open(snap["vlm_image_path"]) as image:
            rgb = image.convert("RGB")
            bbox = ImageChops.difference(rgb, Image.new("RGB", rgb.size, rgb.getpixel((0, 0)))).getbbox()
        if index == 0:
            (visible,) = snap["visible_handles"]
            require(bbox and visible in handles and (await cad.entity(visible))["type"] == "AcDbCircle", visible)
        else:
            require(not bbox and snap["visible_handles"] == [] and not snap["overlay_items"], "False visible geometry.")


async def minimum_heights(cad):
    table = await cad.add("add_table", insert_x=0, insert_y=100, rows=4, columns=2, row_height=9, column_width=30)
    written = await cad.invoke("edit_table_cell", table_handle=table, row=2, col=1, text="01", minimum_row_height=18)
    require("cell_text_matches: True" in written, written)
    formatted = await cad.invoke("format_table", table_handle=table, minimum_row_height=14)
    heights = next(line for line in formatted.splitlines() if "actual_row_heights:" in line)
    measured = json.loads(heights.split(":", 1)[1])
    require(len(measured) == 4 and min(measured) >= 14 and measured[2] >= 18, measured)
    await cad.reopen()
    page = await cad.invoke("get_entity_properties", handle=table, table_cell_offset=5, table_cell_limit=1)
    require(page["cells"][0]["text"] == "01", page)
    height = (await cad.invoke("get_bounding_box", handle=table))["height"]
    require(abs(height - sum(measured)) < 0.01, (height, measured))


async def partial_scan(cad):
    await cad.line()
    h = await cad.add("draw_polyline", points=[2, 10, 12, 10, 12, 20], closed=True)
    await cad.invoke("polyline_set_bulge", handle=h, index=0, bulge=1.0)
    scan = await cad.invoke(
        "scan_all_entities", handles=[h], clear_db=False, detail_level="standard", derive_topology=False
    )
    require(not scan["complete"] and scan["saved"] == 1, scan)
    arc = await cad.invoke("polyline_get_bulge", handle=h, index=0)
    require(arc["bulge"] == 1.0, arc)
    await cad.invoke("load_linetype", name="CENTER", filename="acadiso.lin")
    await cad.invoke("load_linetype", name="CENTER", filename="acadiso.lin")
    require("CENTER" in str(await cad.invoke("get_linetypes")).upper(), "Missing linetype.")


async def sampled_selection(cad):
    hole = await cad.circle(10, 10, 1)
    original = await cad.invoke("select_all")
    require(output_handles(original) == [hole], original)
    grid = await cad.invoke("array_rectangular", handle=hole, rows=25, columns=41, row_spacing=5, column_spacing=6)
    expected = {hole, *output_handles(grid)}
    require(len(expected) == 1025, len(expected))
    sample = await cad.invoke("select_all")
    require("count: 1025" in sample and "selected: False" in sample and "truncated: True" in sample, sample)
    require(len(set(output_handles(sample))) == 20 and set(output_handles(sample)) <= expected, sample)
    require((await cad.inspect())["entity_count"] == 1025, "Sampled selection changed the drawing.")


async def absolute_pdf_config(cad):
    # Only the standard PDF file driver. Never dispatch PlotToDevice or use the current printer.
    profile = Path(os.environ["APPDATA"]) / "Autodesk/AutoCAD 2020/R23.1"
    configured = os.getenv("CAD_MCP_PDF_PC3")
    candidates = [Path(configured)] if configured else list(profile.glob(f"*/Plotters/{_PDF}"))
    require(len(candidates) == 1, "Set CAD_MCP_PDF_PC3 to your installed DWG To PDF.pc3 file.")
    device = candidates[0].resolve(strict=True)
    require(device.name.casefold() == _PDF.casefold() and device.is_file(), "Expected DWG To PDF.pc3.")
    await _scene(cad)
    await _require_device(cad, _PDF)
    state = await _plot_vars(cad)
    path = cad.path.with_suffix(".pdf")
    require(not path.exists(), "Unexpected PDF.")
    await cad.invoke("plot_to_file", filepath=str(path), plot_config=str(device))
    report = validate_pdf_export(path)
    require(report["ok"], report)
    require(await _plot_vars(cad) == state, "PDF file plotting changed dialog or plot settings.")


CASES = {
    case.__name__: case
    for case in (
        rotated_view,
        rotated_mapping,
        twisted_mapping,
        bottom_mapping,
        empty_view,
        minimum_heights,
        partial_scan,
        sampled_selection,
        absolute_pdf_config,
    )
}
