"""Small complete synthetic scans and actual in-process MCP client calls."""
import asyncio

from mcp import Client

from src.scan_state import ScanPage


def scan(db, rows, *, more=0, detail="full", **kwargs):
    n = len(rows)
    page = ScanPage(n + more, 0, n, n, {}, "replace")
    assert db.upsert_entities_batch(rows, scan=page, topology_detail=detail, **kwargs) == n
    return db.get_scan_state()["scan_id"]


def circle(handle="C1", x=30, y=40, r=5, layer="0"):
    return {"handle": handle, "type": "AcDbCircle", "layer": layer,
            "geometry": {"center": [x, y, 0], "radius": r, "normal": [0, 0, 1]},
            "bbox": [x-r, y-r, x+r, y+r]}


def line(handle="A1", start=(0, 0, 0), end=(10, 0, 0)):
    return {"handle": handle, "type": "AcDbLine", "layer": "0",
            "geometry": {"start_point": list(start), "end_point": list(end)}}


def polyline(vertices=None, handle="A1", **extra):
    return {"handle": handle, "type": "AcDbPolyline", "layer": "0",
            "geometry": {"vertices": vertices or [[0, 0], [10, 0], [10, 10], [0, 10]],
                         "normal": [0, 0, 1], "closed": True, **extra}}


def ref(db, handle=None, snap="center", kind="AcDbCircle", **fields):
    return {"kind": "geometry_ref", "version": 1, "drawing_id": db.get_context().drawing_id,
            "scan_id": db.get_scan_state()["scan_id"], "snap": snap,
            **({"handle": handle} if handle else {}), **({"expected_type": kind} if kind else {}), **fields}


def wire(name, *, success=True, **arguments):
    from src import server

    async def invoke():
        async with Client(server.mcp, mode="2026-07-28", raise_exceptions=True) as client:
            return await client.call_tool(name, arguments)

    result = asyncio.run(invoke())
    assert result.is_error is not success, result.content
    payload = result.structured_content["result"]
    assert payload["ok"] is success, payload
    return payload


def join_centers(scene):
    scene.circle("A1", 0, 0)
    scene.circle("B2", 20, 10)
    db = scene.db
    scan(db, [circle("A1", 0, 0), circle("B2", 20, 10)])
    return {"plan_id": "join-centers", "geometry_refs": {"a": ref(db, "A1"), "b": ref(db, "B2")},
            "steps": [{"step_id": "join", "op": "draw_line", "args": {}, "ref_args": {"start": "a", "end": "b"}}]}


BOLT = {"kind": "bolt_circle", "layer": "0", "center": [0, 0], "count": 2, "pitch_diameter": 84,
        "start_angle": 0, "hole_diameter": 9}
PATCH = {"update_fields": ["hole_diameter"], "on_external_change": "preserve"}


def design_rows(spec):
    from src.cad_understanding import workflow

    data = workflow.compile_cad_workflow(spec, mode="create")["data"]
    return [circle(f"A{i:X}", a["center_x"], a["center_y"], a["radius"], a["layer"])
            for i, a in enumerate([s["args"] for s in data["plan"]["steps"]], 1)]


def bind_design(db, spec=BOLT):
    from src.cad_understanding import workflow

    rows = design_rows(spec)
    scan(db, rows)
    data = workflow.compile_cad_workflow(spec, database=db)["data"]
    assert data["status"] == "satisfied"
    return rows, {k: data[k] for k in ("bindings", "binding_id")}
