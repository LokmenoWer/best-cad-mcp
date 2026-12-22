"""Selection scenarios for verify_autocad_capabilities.Check on a fresh, owned DWG."""

import json

from scripts.verify_design_workflow import require
from src.operation_result import output_handles


WINDOW = dict(x1=20, y1=15, x2=50, y2=45)
POLYGON = [20, 15, 50, 15, 50, 45, 20, 45]


async def _scene(cad):
    enclosed = await cad.circle(40, 36, 4)
    crossing = await cad.line(10, 20, 45, 20)
    outside = await cad.line(70, 40, 80, 50)
    await cad.invoke("zoom_window", x1=0, y1=0, x2=90, y2=60)
    return enclosed, crossing, outside


async def _selected(cad, tool, expected, name="MCP_TEMP_SS", **args):
    reply = await cad.invoke(tool, **args)
    require(set(output_handles(reply)) == set(expected), (tool, expected, reply))
    require(f"ss_name: {name}" in reply and f"count: {len(expected)}" in reply, reply)


async def selection_geometry(cad):
    enclosed, crossing, outside = await _scene(cad)
    before = await cad.invoke("get_current_selection", detail_level="minimal")
    require(before["source"] == "PickfirstSelectionSet" and before["count"] == 0, before)
    await _selected(cad, "select_by_window", [enclosed], **WINDOW)
    await _selected(cad, "select_by_crossing", [enclosed, crossing], **WINDOW)
    await _selected(cad, "select_by_fence", [crossing], "MCP_POLY_SS", points=[15, 10, 15, 30])
    await _selected(cad, "select_by_wpolygon", [enclosed], "MCP_POLY_SS", points=POLYGON)
    await _selected(cad, "select_by_cpolygon", [enclosed, crossing], "MCP_POLY_SS", points=POLYGON)
    xyz = [component for x, y in zip(POLYGON[::2], POLYGON[1::2]) for component in (x, y, 0)]
    await _selected(cad, "select_by_wpolygon", [enclosed], "MCP_POLY_SS", points=xyz, stride=3)
    await _selected(cad, "select_at_point", [crossing], "MCP_PT_SS", x=30, y=20)
    await cad.invoke("select_by_fence", points=[10, 20, 30], expect_error=True)
    await cad.invoke("select_by_cpolygon", points=[0, 0, 10, 0], expect_error=True)
    region = await cad.invoke("scan_entities_in_area", x_min=20, y_min=15, x_max=50, y_max=45)
    require(f"Handle:{enclosed}" in region and f"Handle:{crossing}" not in region, region)
    await _selected(cad, "select_all", [enclosed, crossing, outside])
    after = await cad.invoke("get_current_selection", detail_level="minimal")
    require(after["count"] == before["count"], after)
    require((await cad.inspect())["entity_count"] == 3, "Selection changed the drawing.")


async def selection_sets(cad):
    enclosed, crossing, outside = await _scene(cad)
    await _selected(cad, "select_by_window", [enclosed], **WINDOW)
    await cad.invoke("clear_selection_set", ss_name="MCP_TEMP_SS")
    # The emptied set still exists. An explicit erase of zero members changes nothing.
    await cad.invoke("erase_selection_entities", ss_name="MCP_TEMP_SS")
    require((await cad.inspect())["entity_count"] == 3, "Clear removed geometry or retained membership.")

    await _selected(cad, "select_by_window", [enclosed], **WINDOW)
    await cad.invoke("delete_selection_set", ss_name="MCP_TEMP_SS")
    await cad.invoke("erase_selection_entities", ss_name="MCP_TEMP_SS", expect_error=True)
    require((await cad.inspect())["entity_count"] == 3, "Delete erased drawing entities.")
    require((await cad.entity(enclosed))["radius"] == 4, "Delete altered the former member.")

    await _selected(cad, "select_by_window", [enclosed], **WINDOW)
    await cad.invoke("erase_selection_entities", ss_name="MCP_TEMP_SS")
    require((await cad.inspect())["entity_count"] == 2, "Erase did not remove exactly one entity.")
    await cad.invoke("delete_selection_set", ss_name="MCP_TEMP_SS")
    await _selected(cad, "select_all", [crossing, outside])


async def selection_query_color(cad):
    target = await cad.line(color="green")
    other = await cad.circle(30, 0, 4, color="blue")
    scan = await cad.invoke("scan_all_entities", detail_level="standard", derive_topology=False)
    require(scan["complete"] and scan["saved"] == 2, scan)
    await cad.invoke("highlight_query_results", sql_query="SELECT layer FROM cad_entities", expect_error=True)
    await cad.invoke(
        "highlight_query_results",
        sql_query=f"SELECT handle FROM cad_entities WHERE handle='{target}'",
        color=2,
    )
    require((await cad.entity(target))["color"] == 2, "Query highlight missed the requested line.")
    require((await cad.entity(other))["color"] == 5, "Query highlight altered another entity.")
    await cad.invoke("reset_entity_color", handle=target, original_color=3)
    require((await cad.entity(target))["color"] == 3, "Original ACI was not restored.")
    await cad.invoke("highlight_entity", handle=target, color=257, expect_error=True)
    require((await cad.entity(target))["color"] == 3, "Invalid ACI changed the line.")


async def selection_text(cad, pairs=1):
    label = await cad.add("draw_text", text="part-40", insert_x=0, insert_y=25, color="green")
    note = await cad.add("draw_mtext", text="part-41", insert_x=0, insert_y=12, width=40, color="blue")
    other = await cad.add("draw_text", text="keep-42", insert_x=0, insert_y=0, color="red")
    preview = await cad.invoke("find_text", pattern="part-", highlight_color=0)
    require(set(output_handles(preview)) == {label, note}, preview)
    require((await cad.entity(label))["color"] == 3, "Read-only text search changed the label.")
    await cad.invoke("find_text", pattern="part-", highlight_color=257, expect_error=True)
    require((await cad.entity(note))["color"] == 5, "An invalid index changed the note.")
    source, target = "part-", "valve-"

    async def check_labels(prefix, color):
        for handle, suffix in ((label, "40"), (note, "41")):
            item = await cad.entity(handle)
            require(item["text_string"] == prefix + suffix and item["color"] == color, item)
        unchanged = await cad.entity(other)
        require(unchanged["color"] == 1 and unchanged["text_string"] == "keep-42", unchanged)

    for index in range(pairs):
        color = 2 if index % 2 == 0 else 4
        highlighted = await cad.invoke("find_text", pattern=source, highlight_color=color)
        require(set(output_handles(highlighted)) == {label, note}, highlighted)
        for handle in (label, note):
            require((await cad.entity(handle))["color"] == color, "Text color was not retained.")
        await cad.invoke("replace_text", find=source, replace=target)
        await check_labels(target, color)
        source, target = target, source
    await cad.reopen()
    await check_labels(source, color)
    require((await cad.inspect())["entity_count"] == 3, "A temporary search selection erased geometry.")
    result = {
        "pairs": pairs, "verified_changes": 2 * pairs, "protected_checks": pairs + 1,
        "reopened": {handle: (await cad.entity(handle))["text_string"] for handle in (label, note, other)},
    }
    cad.path.with_suffix(".json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


async def selection_viewport(cad):
    handles = {await cad.add("draw_rectangle", x1=x, y1=0, x2=x + 20, y2=10) for x in (0, 10)}
    area = dict(x_min=-1, y_min=-1, x_max=31, y_max=11)
    window = dict(x1=-1, y1=-1, x2=31, y2=11)
    await cad.invoke("zoom_window", x1=9990, y1=9990, x2=10040, y2=10020)
    before = await cad.invoke("get_current_view")
    for tool, arguments in (("scan_entities_in_area", area), ("select_by_window", window)):
        reply = await cad.invoke(tool, **arguments)
        require("warning:" in reply and "viewport edge" in reply, reply)
        if tool == "select_by_window":
            require("ss_name: MCP_TEMP_SS" in reply and "count:" in reply, reply)
    after = await cad.invoke("get_current_view")
    for key in ("center", "height", "width", "target", "twist"):
        require(before[key] == after[key], (before, after))
    await cad.invoke("zoom_window", x1=-10, y1=-10, x2=50, y2=30)
    await cad.invoke("regen")
    visible = await cad.invoke("scan_entities_in_area", **area)
    require("warning:" not in visible and all(f"Handle:{h}" in visible for h in handles), visible)
    selected = await cad.invoke("select_by_window", **window)
    require("warning:" not in selected and set(output_handles(selected)) == handles, selected)
    require((await cad.inspect())["entity_count"] == 2, "Viewport checks changed the drawing.")


CASES = {
    fn.__name__: fn
    for fn in (selection_geometry, selection_sets, selection_query_color, selection_text, selection_viewport)
}
