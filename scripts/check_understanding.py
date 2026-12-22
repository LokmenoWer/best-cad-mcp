"""End-to-end drawing understanding checks for verify_autocad_capabilities.

The driver supplies one empty, saved millimetre DWG per case and a temporary
workspace. Readbacks use the native handles returned by the create tools.
Repair plans are inspected only. No proposed edits are executed here.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

from scripts.verify_design_workflow import require


async def _scan(cad, count):
    state = await cad.invoke("scan_all_entities", detail_level="full", topology_detail="full")
    require(state["complete"] and state["saved"] == count and not state["skipped"], state)
    return state


async def _data(cad, tool, **kwargs):
    result = await cad.invoke(tool, **kwargs)
    require(result["ok"] and isinstance(result["data"], dict), result)
    return result["data"]


def _handles(rows):
    return {row["handle"] for row in rows}


async def understanding_ir(cad):
    line = await cad.line(10, 10, 50, 10)
    circle = await cad.circle(30, 30, 5)
    expected = {line, circle}
    scan = await _scan(cad, 2)
    summary = await _data(cad, "summarize_drawing")
    require(summary["drawing"]["entity_count"] == 2, summary)
    intent = await _data(cad, "analyze_drawing_intent", domain_hint="mechanical")
    require(intent["entity_mix"] == {"AcDbLine": 1, "AcDbCircle": 1}, intent)
    require(
        any(
            row["domain"] == "mechanical" and "user domain_hint" in row["evidence"] for row in intent["ranked_domains"]
        ),
        intent,
    )
    hits = await _data(cad, "find_entities_by_description", query="circle", top_k=1)
    require(_handles(hits["candidates"]) == {circle}, hits)
    detail = await _data(cad, "explain_entity", handle=circle)
    item = detail["entity"]
    require(item["handle"] == circle and item["geometry"]["radius"] == 5, item)

    topology = await cad.invoke("get_topology_summary")
    require(_handles(topology) == expected, topology)
    edges = await cad.invoke("get_entity_topology", handle=line)
    require(edges["summary"]["entity_handle"] == line and edges["summary"]["length"] == 40, edges)
    require({r["relation_type"] for r in edges["relations"]} == {"starts_at", "ends_at"}, edges)
    require(any(p["primitive_type"] == "line" and p["length"] == 40 for p in edges["primitives"]), edges)

    first = (await _data(cad, "build_drawing_ir", entity_limit=1))["drawing_ir"]["sections"]["entities"]
    require(first["total"] == 2 and first["count"] == first["next_offset"] == 1, first)
    more = await _data(cad, "build_drawing_ir", entity_limit=1, entity_offset=first["next_offset"])
    last = more["drawing_ir"]["sections"]["entities"]
    require(last["next_offset"] is None and last["count"] == 1, last)
    require(_handles(first["items"] + last["items"]) == expected, [first, last])

    uri = "cad://drawing/current/ir/entities"
    resources = await _data(cad, "list_cad_resources")
    require(uri in resources["resources"], resources)
    resource = await _data(cad, "get_cad_resource", uri=uri)
    rows = resource["payload"]["drawing_ir"]["sections"]["entities"]["items"]
    require(resource["uri"] == uri and _handles(rows) == expected, rows)

    path = cad.path.with_suffix(".json")
    require(path.parent == cad.folder.resolve() and not path.exists(), path)
    receipt = await _data(cad, "export_drawing_ir", filepath=str(path))
    require(Path(receipt["filepath"]).resolve() == path and receipt["size_bytes"] == path.stat().st_size, receipt)
    require(receipt["scan"]["scan_id"] == scan["scan_id"], receipt)
    exported = json.loads(path.read_text(encoding="utf-8"))
    require(exported["schema_version"] == receipt["schema_version"], receipt)
    require(_handles(exported["sections"]["entities"]["items"]) == expected, exported["manifest"])
    # Export the same native scan in two files. A wrong ID must not replace either.
    args = {"sections": ["entities"], "entity_limit": 1, "expected_scan_id": scan["scan_id"]}
    combined = []
    for page_number in (1, 2):
        page_path = path.with_name(f"{path.stem}-page-{page_number}.json")
        require(not page_path.exists(), page_path)
        part = await _data(cad, "export_drawing_ir", filepath=str(page_path), **args)
        rows = json.loads(page_path.read_bytes())["sections"]["entities"]
        combined.extend(rows["items"])
        cursor = part["pages"]["entities"]["next_offset"]
        require(cursor == rows["next_offset"] == (1 if page_number == 1 else None), part)
        args["entity_offset"] = cursor
    require(combined == exported["sections"]["entities"]["items"], "Export pages changed the native record order.")
    previous = path.read_bytes()
    await cad.invoke("export_drawing_ir", filepath=str(path), expected_scan_id="expired", expect_error=True)
    require(path.read_bytes() == previous, "An expired scan replaced an existing export.")


async def understanding_semantics(cad):
    spec = dict(
        kind="bolt_circle", center=[100, 80], layer="0", pitch_diameter=84, hole_diameter=8, count=6, start_angle=30
    )
    preview = await _data(cad, "compile_cad_workflow", spec=spec, mode="create")
    require(preview["step_count"] == 6 and (await cad.inspect())["entity_count"] == 0, preview)
    # Construct the fixture independently of the compiler. The 330 to 30 degree
    # interval tests spacing across the wraparound at a nonzero layout center.
    holes = {}
    for index in range(6):
        angle = math.radians(30 + 60 * index)
        x, y = 100 + 42 * math.cos(angle), 80 + 42 * math.sin(angle)
        holes[f"hole_{index + 1:03d}"] = await cad.circle(x, y, 4, layer="0")
    await _scan(cad, 6)
    match = await _data(cad, "compile_cad_workflow", spec=spec)
    require(match["status"] == "satisfied" and match["plan"] is None and match["bindings"] == holes, match)
    detected = await _data(cad, "detect_semantic_objects", domain="mechanical")
    patterns = [obj for obj in detected["semantic_objects"] if obj["object_type"] == "bolt_circle_pattern"]
    require(len(patterns) == 1 and set(patterns[0]["entity_handles"]) == set(holes.values()), patterns)
    pattern = patterns[0]
    props = pattern["properties"]
    require(props["uniform_angular_spacing"] and props["count"] == 6, props)
    require(math.isclose(props["pitch_circle_diameter"], 84) and math.isclose(props["angular_step_degrees"], 60), props)
    require(math.dist(props["estimated_pattern_center"], [100, 80]) < 1e-6, props)
    graph = await _data(cad, "get_semantic_graph")
    require(pattern in graph["semantic_objects"], graph)
    found = await _data(
        cad, "find_semantic_objects", object_type="bolt_circle_pattern", handle=holes["hole_006"], top_k=1
    )
    require(found["semantic_objects"] and found["semantic_objects"][0]["object_id"] == pattern["object_id"], found)
    absent = await _data(cad, "find_semantic_objects", object_type="title_block", handle=holes["hole_006"])
    require(not absent["semantic_objects"], absent)

    deleted = await cad.invoke("clear_understanding_cache")
    require(deleted["cad_semantic_objects"] == len(graph["semantic_objects"]), deleted)
    cleared = await _data(cad, "get_semantic_graph")
    require(not cleared["semantic_objects"], cleared)
    still_matches = await _data(cad, "compile_cad_workflow", spec=spec)
    require(still_matches["bindings"] == holes and still_matches["step_count"] == 0, still_matches)
    require((await cad.inspect())["entity_count"] == 6, "Clearing derived data changed the drawing.")


async def understanding_constraints(cad):
    line = await cad.line(0, 0, 40, 0)
    aligned = await cad.add("add_linear_dimension", x1=0, y1=0, x2=40, y2=0, text_x=20, text_y=8)
    circle = await cad.circle(75, 30, 10)
    radial = await cad.add("add_radial_dimension", center_x=75, center_y=30, chord_x=85, chord_y=30)
    # A misleading override happens to equal the diameter of the measured circle.
    await cad.invoke("set_dimension_text_override", handle=radial, text="R20")
    measured = await cad.invoke("get_dimension_measurement", handle=radial)
    require(measured["text_override"] == "R20" and math.isclose(measured["measurement"], 10), measured)
    await _scan(cad, 4)
    await cad.invoke("bind_dimension_to_geometry", handle=circle, expect_error=True)
    single = (await _data(cad, "bind_dimension_to_geometry", handle=radial))["binding"]
    require(single["status"] == "bound" and single["best_target"]["handle"] == circle, single)
    require(single["text_value"] == 20 and math.isclose(single["best_target"]["actual"], 10), single)
    all_dims = await _data(cad, "bind_all_dimensions")
    linked = {b["dimension_handle"]: b["best_target"]["handle"] for b in all_dims["bindings"] if b["status"] == "bound"}
    require(linked == {aligned: line, radial: circle}, all_dims)
    extracted = await _data(cad, "extract_drawing_constraints")
    checked = await _data(cad, "check_drawing_constraints")
    require(
        {c["constraint_id"] for c in extracted["constraints"]} == {c["constraint_id"] for c in checked["constraints"]},
        checked,
    )
    require(
        any(
            set(row["target_handles"]) == {line, aligned} and row["status"] == "satisfied"
            for row in checked["constraints"]
        ),
        checked,
    )
    bad = (await _data(cad, "get_drawing_constraints", status="violated"))["constraints"]
    require(len(bad) == checked["status_counts"]["violated"] == 1, bad)
    require(bad[0]["constraint_type"] == "radius" and set(bad[0]["target_handles"]) == {circle, radial}, bad)
    plan = (await _data(cad, "propose_constraint_repair_plan", constraint_ids=[bad[0]["constraint_id"]]))["plan"]
    require(plan["requires_confirmation"] and plan["risk_level"] == "high" and len(plan["steps"]) == 1, plan)
    step = plan["steps"][0]
    require(step["op"] == "scale_entity" and step["args"]["handle"] == circle, step)
    require(math.isclose(step["args"]["scale"], 2) and step["args"]["base_point"] == [75, 30, 0], step)
    require((await cad.entity(circle))["radius"] == 10 and (await cad.inspect())["entity_count"] == 4, plan)


async def understanding_validation(cad):
    duplicates = {await cad.circle(40, 15, 4), await cad.circle(40, 15, 4)}
    # Equal XY endpoints on two different planes must never lead to deletion.
    low = await cad.line(0, 0, 20, 0)
    high = await cad.line(0, 0, 20, 0, start_z=10, end_z=10)
    await _scan(cad, 4)
    report = (await _data(cad, "validate_geometry", checks=["duplicate_entities"]))["validation_report"]
    require(report["issue_count"] == 1 and len(duplicates) == 2, report)
    issue = report["issues"][0]
    require(issue["issue_type"] == "duplicate_entities" and set(issue["handles"]) == duplicates, issue)
    cached = (await _data(cad, "get_validation_report"))["validation_report"]
    require(cached["issues"] == report["issues"] and cached["generated_at"] == report["generated_at"], cached)
    proposal = await _data(cad, "propose_repair_plan", issue_ids=[issue["issue_id"]])
    plan = proposal["plan"]
    require(plan["requires_confirmation"] and plan["risk_level"] == "high" and len(plan["steps"]) == 1, plan)
    step = plan["steps"][0]
    require(step["op"] == "delete_entity" and step["args"]["handle"] in duplicates, step)
    require(set(plan["affected_handles"]) == duplicates, plan)
    require((await cad.inspect())["entity_count"] == 4, "Proposing a repair changed the drawing.")
    for handle in duplicates:
        require((await cad.entity(handle))["radius"] == 4, handle)
    for handle, z in ((low, 0), (high, 10)):
        observed = await cad.entity(handle)
        require(observed["start_point"][2] == observed["end_point"][2] == z, observed)


CASES = {
    fn.__name__: fn
    for fn in (
        understanding_ir,
        understanding_semantics,
        understanding_constraints,
        understanding_validation,
    )
}
