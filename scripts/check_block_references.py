"""Native block and external reference cases for verify_autocad_capabilities."""

from __future__ import annotations

import math

from scripts.verify_design_workflow import require
from src.operation_result import output_handles


def close(a, b):
    require(math.isclose(a, b, abs_tol=1e-6, rel_tol=0.0), (a, b))


async def define(cad, name, *handles, **kwargs):
    before = (await cad.inspect())["entity_count"]
    await cad.invoke("create_block", name=name, base_x=5, base_y=2, base_z=0, entity_handles=list(handles), **kwargs)
    require((await cad.inspect())["entity_count"] == before, "Defining a block changed the source geometry.")
    require(name in await cad.invoke("get_all_blocks"), "Missing block definition.")


async def blocks(cad):
    line, circle = await cad.line(5, 2, 15, 2), await cad.circle(10, 7, 2)
    await define(cad, "MCP_GEOMETRY", line, circle)
    for name, handles in (("MCP_GEOMETRY", [line]), ("BAD_SOURCE", [line, "FFFFF0"])):
        await cad.invoke(
            "create_block",
            name=name,
            base_x=0,
            base_y=0,
            base_z=0,
            entity_handles=handles,
            expect_error=True,
        )
    require((await cad.inspect())["entity_count"] == 2, "Failed definition created extra geometry.")
    ref = await cad.add("insert_block", name="MCP_GEOMETRY", x=50, y=20, x_scale=2, y_scale=2, rotation=90)
    reflected = await cad.add("insert_block", name="MCP_GEOMETRY", x=100, y=20, x_scale=-1)
    await cad.reopen()
    item = await cad.entity(ref)
    require(item["effective_name"] == "MCP_GEOMETRY", item)
    require(item["insertion_point"] == [50, 20, 0] and item["scale"] == [2, 2, 1], item)
    close(item["rotation"], math.pi / 2)
    close((await cad.entity(reflected))["scale"][0], -1)
    close((await cad.entity(circle))["radius"], 2)
    require((await cad.entity(line))["start_point"] == [5, 2, 0], "Source changed.")
    require((await cad.inspect())["entity_count"] == 4, "Expected two sources and two references.")


async def attributes(cad):
    line = await cad.line(5, 2, 25, 2)
    definitions = [
        {"tag": "part", "prompt": "Part number", "value": "A0", "x": 5, "y": 3, "height": 2},
        {"tag": "REV", "prompt": "Revision", "value": "00", "invisible": True, "y": 7},
        {"tag": "GROUP", "value": "A", "constant": True, "y": 10},
    ]
    await define(cad, "MCP_TAGS", line, attribute_definitions=definitions)
    ref = await cad.add(
        "insert_block_with_attributes",
        block_name="MCP_TAGS",
        x=20,
        y=30,
        attributes=[{"tag": "Part", "value": "A17"}, {"tag": "rev", "value": "02"}],
    )
    other = await cad.add("insert_block", name="MCP_TAGS", x=60, y=30)

    async def read(handle, expected, rev):
        response = await cad.invoke("get_block_attributes", handle=handle)
        values = {attr["tag"]: attr for attr in response["attributes"]}
        require(response["count"] == 3 and values["PART"]["value"] == expected, response)
        require(values["PART"]["prompt"] == "Part number", response)
        require(values["REV"]["invisible"] and values["REV"]["value"] == rev, response)
        require(values["GROUP"]["constant"] and values["GROUP"]["value"] == "A", response)

    await read(ref, "A17", "02")
    await cad.invoke("set_block_attribute", handle=ref, tag="part", value="零件 19")
    for tag in ("GROUP", "missing"):
        await cad.invoke("set_block_attribute", handle=ref, tag=tag, value="wrong", expect_error=True)
        await cad.invoke(
            "insert_block_with_attributes",
            block_name="MCP_TAGS",
            x=90,
            y=30,
            attributes=[{"tag": tag, "value": "wrong"}],
            expect_error=True,
        )
    await cad.invoke("get_block_attributes", handle=line, expect_error=True)
    require((await cad.inspect())["entity_count"] == 3, "Rejected tag assignments left extra references.")
    await cad.reopen()
    await read(ref, "零件 19", "02")
    await read(other, "A0", "00")


async def explode(cad):
    a, b = await cad.line(5, 2, 15, 2), await cad.circle(10, 7, 2)
    await define(cad, "MCP_EXPLODE", a, b)
    ref = await cad.add("insert_block", name="MCP_EXPLODE", x=45, y=22)
    poly = await cad.add("draw_polyline", points=[1, 35, 11, 35, 11, 45], closed=False)
    await cad.invoke("explode_block", handle=poly, expect_error=True)
    for tool, handle in (("explode_block", ref), ("explode_entity", poly)):
        response = await cad.invoke(tool, handle=handle)
        parts = output_handles(response)
        require(len(parts) == 2 and handle not in parts and "source_retained: False" in response, response)
        items = [await cad.entity(part) for part in parts]
        if handle == ref:
            by_kind = {item["object_name"]: item for item in items}
            require(by_kind["AcDbLine"]["start_point"] == [45, 22, 0], items)
            require(by_kind["AcDbCircle"]["center"] == [50, 27, 0], items)
        else:
            require(all(item["object_name"] == "AcDbLine" for item in items), items)
        await cad.invoke("get_entity_properties", handle=handle, expect_error=True)
    await cad.reopen()
    require((await cad.inspect())["entity_count"] == 6, "Expected two sources and four replacement objects.")


async def xrefs(cad):
    source = cad.path
    await cad.circle(0, 0, 4)
    await cad.invoke("save_drawing")
    await cad.finish()
    await cad.new("xref_host")
    ref = await cad.add(
        "attach_xref",
        filepath=str(source),
        insert_x=55,
        insert_y=23,
        scale=2,
        rotation=30,
    )
    item = await cad.entity(ref)
    require(item["insertion_point"] == [55, 23, 0] and item["scale"] == [2, 2, 2], item)
    close(item["rotation"], math.pi / 6)
    await cad.invoke("explode_block", handle=ref, expect_error=True)
    for action, status in ((None, "loaded"), ("unload_xref", "unloaded_or_unresolved"), ("reload_xref", "loaded")):
        if action:
            try:
                await cad.invoke(action, name=source.stem)
            except RuntimeError:
                await cad.invoke("get_xrefs")
                raise
        info = await cad.invoke("get_xrefs")
        require(source.name in info and f"state={status}" in info, info)
    await cad.reopen()
    require("state=loaded" in await cad.invoke("get_xrefs"), "Xref failed to load after reopening.")
    require((await cad.entity(ref))["block_name"] == source.stem, "The reference identity changed.")


CASES = {case.__name__: case for case in (blocks, attributes, explode, xrefs)}
