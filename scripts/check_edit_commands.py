"""Independent edit probes for the fresh, isolated drawings of verify_autocad_capabilities."""

import math

from scripts.verify_design_workflow import require
from src.operation_result import output_handles


def _close(actual, expected):
    require(math.isclose(actual, expected, abs_tol=1e-6, rel_tol=1e-6), (actual, expected))


async def _idle(cad):
    result = await cad.invoke("get_variable", variable_name="CMDACTIVE")
    require(result == "CMDACTIVE = 0", result)


async def _corner(cad, fillet):
    first, second = await cad.line(0, 0, 20, 0), await cad.line(20, 0, 20, 15)
    setting = "FILLETRAD" if fillet else "CHAMFERA"
    before = await cad.invoke("get_variable", variable_name=setting)
    if fillet:
        result = await cad.invoke("fillet_entities", handle1=first, handle2=second, radius=3)
    else:
        result = await cad.invoke("chamfer_entities", handle1=first, handle2=second, distance1=3, distance2=4)
    await _idle(cad)
    require(before == await cad.invoke("get_variable", variable_name=setting), "Corner setting leaked")
    _close((await cad.entity(first))["length"], 17)
    _close((await cad.entity(second))["length"], 12 if fillet else 11)
    handles = output_handles(result)
    require(len(handles) == 1, result)
    segment = await cad.entity(handles[0])
    _close(segment["radius"] if fillet else segment["length"], 3 if fillet else 5)


async def edit_fillet(cad):
    await _corner(cad, True)


async def edit_chamfer(cad):
    await _corner(cad, False)


async def edit_polyline(cad):
    for x, tool, args, expected in (
        (0, "chamfer_polyline", {"distance1": 2, "distance2": 2}, 192),
        (30, "fillet_polyline", {"radius": 2}, 200 - 4 * (4 - math.pi)),
    ):
        rect = await cad.add("draw_polyline", points=[x, 0, x + 20, 0, x + 20, 10, x, 10], closed=True)
        await cad.invoke(tool, handle=rect, **args)
        await _idle(cad)
        shape = await cad.entity(rect)
        require(shape["closed"] and len(shape["vertices"]) == 8, shape)
        _close(shape["area"], expected)


async def edit_trim_extend(cad):
    line = await cad.line(0, 0, 20, 0)
    edge = await cad.line(15, -10, 15, 10)
    limit = await cad.line(25, -10, 25, 10)
    await cad.invoke("trim_entity", trim_handle=line, cutting_handles=[edge])
    _close((await cad.entity(line))["length"], 15)
    await cad.invoke("extend_entity", extend_handle=line, boundary_handles=[limit])
    _close((await cad.entity(line))["length"], 25)
    for stable in (edge, limit):
        _close((await cad.entity(stable))["length"], 20)
    await _idle(cad)


async def edit_break(cad):
    line = await cad.line(0, 0, 20, 0)
    result = await cad.invoke("break_entity", handle=line, point1_x=5, point1_y=0, point2_x=8, point2_y=0)
    await _idle(cad)
    pieces = {line, *output_handles(result)}
    require(len(pieces) == 2, result)
    lengths = sorted([(await cad.entity(handle))["length"] for handle in pieces])
    _close(lengths[0], 5)
    _close(lengths[1], 12)
    line = await cad.line(0, 5, 20, 5)
    await cad.invoke("break_entity", handle=line, point1_x=10, point1_y=5)
    await _idle(cad)
    require((await cad.inspect())["entity_count"] == 4, "Single-point break failed")


async def edit_join(cad):
    a, b, c = await cad.line(), await cad.line(10, 0, 20, 0), await cad.line(20, 0, 30, 0)
    await cad.invoke("join_entities", handles=[a, b, c])
    await _idle(cad)
    require((await cad.inspect())["entity_count"] == 1, "Expected one joined line")
    _close((await cad.entity(a))["length"], 30)


async def edit_stretch(cad):
    line, untouched = await cad.line(), await cad.line(0, 4, 10, 4)
    await cad.invoke("zoom_center", center_x=5, center_y=0, height=30)
    await cad.invoke("stretch_entities", x1=12, y1=2, x2=8, y2=-2, from_x=0, from_y=0, to_x=5, to_y=0)
    await _idle(cad)
    _close((await cad.entity(line))["length"], 15)
    _close((await cad.entity(untouched))["length"], 10)


async def edit_lengthen(cad):
    line = await cad.line()
    for mode, value, end, left, right in (
        ("delta", 2, "end", 0, 12),
        ("percent", 150, "start", -6, 12),
        ("total", 10, "both", -2, 8),
    ):
        await cad.invoke("lengthen_entity", handle=line, mode=mode, value=value, end=end)
        geometry = await cad.entity(line)
        _close(geometry["start_point"][0], left)
        _close(geometry["end_point"][0], right)
    await _idle(cad)


async def edit_markers(cad):
    line = await cad.line(0, 0, 20, 0)
    await cad.invoke("divide_entity", handle=line, segments=4)
    await _idle(cad)
    require((await cad.inspect())["entity_count"] == 4, "Expected three division points")
    await cad.invoke("measure_entity", handle=line, length=6)
    await _idle(cad)
    require((await cad.inspect())["entity_count"] == 7, "Expected three measurement points")
    _close((await cad.entity(line))["length"], 20)


async def edit_align(cad):
    line = await cad.line()
    pairs = [[[0, 0, 0], [5, 5, 0]], [[10, 0, 0], [5, 25, 0]]]
    await cad.invoke("align_entities", handles=[line], points=pairs)
    await _idle(cad)
    geometry = await cad.entity(line)
    _close(math.dist(geometry["start_point"], pairs[0][1]), 0)
    _close(math.dist(geometry["end_point"], pairs[1][1]), 0)


async def edit_curve_modes(cad):
    arc = await cad.add("draw_arc", center_x=0, center_y=0, radius=10, start_angle=0, end_angle=90)
    await cad.invoke("lengthen_entity", handle=arc, mode="total", value=10, end="end")
    await _idle(cad)
    curve = await cad.entity(arc)
    _close(curve["arc_length"], 10)
    _close(math.dist(curve["start_point"], [10, 0, 0]), 0)
    poly = await cad.add("draw_polyline", points=[30, 0, 40, 0, 40, 10], closed=False)
    await cad.invoke("lengthen_entity", handle=poly, mode="delta", value=4, end="both")
    await _idle(cad)
    result = await cad.entity(poly)
    _close(result["length"], 24)
    _close(result["vertices"][0][0], 28)
    _close(result["vertices"][-1][1], 12)


async def edit_align_modes(cad):
    line = await cad.line()
    await cad.invoke("align_entities", handles=[line], points=[[0, 0, 0, 5, 7, 3]])
    await _idle(cad)
    _close(math.dist((await cad.entity(line))["start_point"], [5, 7, 3]), 0)
    pairs = [[[5, 7, 3], [0, 0, 0]], [[15, 7, 3], [0, 0, 10]], [[5, 17, 3], [0, 10, 0]]]
    await cad.invoke("align_entities", handles=[line], points=pairs)
    await _idle(cad)
    result = await cad.entity(line)
    _close(math.dist(result["start_point"], [0, 0, 0]), 0)
    _close(math.dist(result["end_point"], [0, 0, 10]), 0)


async def edit_block_markers(cad):
    marker = await cad.circle(r=0.35)
    name = "MCP_TICK"
    await cad.invoke("create_block", name=name, base_x=0, base_y=0, base_z=0, entity_handles=[marker])
    line = await cad.line(0, 5, 20, 5)
    for operation, args, positions in (
        ("divide_entity", {"segments": 4}, [5, 10, 15]),
        ("measure_entity", {"length": 6}, [6, 12, 18]),
    ):
        result = await cad.invoke(operation, handle=line, block_name=name, **args)
        await _idle(cad)
        refs = [await cad.entity(handle) for handle in output_handles(result)]
        require(len(refs) == 3 and all(ref["block_name"] == name for ref in refs), result)
        for point, x in zip(sorted(ref["insertion_point"] for ref in refs), positions):
            _close(math.dist(point, [x, 5, 0]), 0)


async def edit_refusals(cad):
    """An invalid request must not consume even the valid members of its selection."""
    a, b = await cad.line(), await cad.line(0, 5, 10, 5)
    before = {handle: await cad.entity(handle) for handle in (a, b)}
    for operation, args in (
        ("trim_entity", dict(trim_handle=a, cutting_handles=[b])),
        ("extend_entity", dict(extend_handle=a, boundary_handles=[b])),
        ("fillet_entities", dict(handle1=a, handle2="FFFFF0", radius=1)),
        ("chamfer_entities", dict(handle1=a, handle2=b, distance1=-1, distance2=2)),
        ("join_entities", dict(handles=[a, a])),
        ("break_entity", dict(handle=a, point1_x=2, point1_y=0, point2_x=4)),
        ("lengthen_entity", dict(handle=a, mode="delta", value=-12)),
        ("divide_entity", dict(handle=a, segments=1)),
        ("measure_entity", dict(handle=a, length=0)),
        ("align_entities", dict(handles=[a, "FFFFF0"], points=[[[0, 0], [4, 0]]])),
        ("fillet_polyline", dict(handle=a, radius=1)),
        ("chamfer_polyline", dict(handle=b, distance1=1, distance2=1)),
        ("stretch_entities", dict(x1=0, y1=0, x2=0, y2=1, from_x=0, from_y=0, to_x=3, to_y=0)),
    ):
        await cad.invoke(operation, expect_error=True, **args)
    await _idle(cad)
    require((await cad.inspect())["entity_count"] == 2, "A rejected edit changed the entity count")
    for handle, original in before.items():
        actual = await cad.entity(handle)
        for key in ("start_point", "end_point", "length", "layer", "color"):
            require(actual[key] == original[key], (key, actual[key], original[key]))


CASES = {
    fn.__name__: fn
    for fn in (
        edit_fillet,
        edit_chamfer,
        edit_polyline,
        edit_trim_extend,
        edit_break,
        edit_join,
        edit_stretch,
        edit_lengthen,
        edit_markers,
        edit_align,
        edit_curve_modes,
        edit_align_modes,
        edit_block_markers,
        edit_refusals,
    )
}
