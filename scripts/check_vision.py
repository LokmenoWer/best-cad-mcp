"""Map known DWG geometry to real rendered pixels and test review/trace contracts.

The review and specification here are deterministic inputs, not outputs from
a language or vision model. No image is sent to any external service.
"""

from __future__ import annotations
import math
from pathlib import Path
from scripts.verify_design_workflow import require


async def _snapshot(cad):
    await cad.invoke("get_vision_capabilities")
    target = await cad.circle(45, 40, 10)
    away = await cad.circle(95, 50, 8)
    await cad.invoke("zoom_window", x1=0, y1=0, x2=130, y2=80)
    info = await cad.invoke("scan_all_entities", detail_level="full", capture_visual_geometry=True)
    require(info["complete"] and info["saved"] == 2, info)
    path = cad.path.with_suffix(".wmf")
    reports = await cad.images(
        "render_drawing_view",
        minimum=2,
        filepath=str(path),
        which="both",
        include_overlay=True,
        include_tiles=True,
        tile_size=1024,
        overlay_granularity="entity",
        max_dim=1024,
    )
    shot = reports[0]["data"]["snapshot"]
    sid = shot["snapshot_id"]
    require(set(shot["visible_handles"]) == {target, away}, shot["visible_handles"])
    await cad.images("get_snapshot_image", snapshot_id=sid, which="overlay", max_dim=768)
    visible = (await cad.invoke("get_visible_entities_in_view", snapshot_id=sid))["data"]
    require(set(visible["visible_handles"]) == {target, away}, visible["visible_handles"])
    mark = next(m for m in visible["overlay_items"] if m.get("handle") == target)
    center = (await cad.invoke("map_world_to_pixel", snapshot_id=sid, x=45, y=40))["data"]["pixel"]
    point = (await cad.invoke("map_pixel_to_world", snapshot_id=sid, x=center[0], y=center[1]))["data"]["world"]
    require(math.dist(point, [45, 40, 0]) < 1e-5, point)
    box = mark["pixel_bbox"]
    require(box[0] < center[0] < box[2] and box[1] < center[1] < box[3], (box, center))
    tile = next(
        t for t in shot["tiles"]
        if t["global_pixel_bbox"][0] <= center[0] <= t["global_pixel_bbox"][2]
        and t["global_pixel_bbox"][1] <= center[1] <= t["global_pixel_bbox"][3]
    )
    crops = await cad.images(
        "get_snapshot_image", minimum=2, snapshot_id=sid, which="both", tile_id=tile["tile_id"], max_dim=512,
    )
    require(crops[0]["data"]["local_to_global"] == tile["local_to_global"], "Tile mapping changed.")
    world = (await cad.invoke("map_pixel_region_to_world_bbox", snapshot_id=sid, bbox=box))["data"]["world_bbox"]
    require(bool(world), world)
    region = await cad.invoke("ground_vlm_region", snapshot_id=sid, bbox=box, top_k=1)
    require(region["data"]["candidates"][0]["handle"] == target, region["data"]["candidates"])
    bound = await cad.invoke("ground_vlm_overlay_id", snapshot_id=sid, overlay_id=mark["overlay_id"])
    require(bound["handles"] == [target], bound)
    return shot, mark, target


async def vision_review(cad):
    shot, mark, target = await _snapshot(cad)
    sid = shot["snapshot_id"]
    item = {
        "overlay_id": mark["overlay_id"],
        "issue_type": "missing_diameter_dimension",
        "semantic_type": "dimension_annotation",
        "severity": "low",
        "confidence": 0.95,
        "evidence": {"text": "The left circle has no diameter dimension."},
    }
    review = {"findings": [item]}
    await cad.invoke("validate_vlm_review_output", review=review, snapshot_id=sid)
    await cad.invoke("submit_vlm_review", review=review, snapshot_id=sid, source_model="fixture")
    results = (await cad.invoke("get_vlm_findings", snapshot_id=sid))["data"]["findings"]
    require(len(results) == 1 and results[0]["grounded_handles"] == [target], results)
    keys = [results[0]["finding_id"]]
    truth = [{"overlay_id": mark["overlay_id"], "issue_type": item["issue_type"], "expected_handles": [target]}]
    metrics = (await cad.invoke("evaluate_vlm_grounding", snapshot_id=sid, ground_truth=truth))["data"]["metrics"]
    require(metrics["handle_top1_accuracy"] == 1.0, metrics)
    fused = await cad.invoke("fuse_vlm_findings_into_semantic_graph", finding_ids=keys)
    require(fused["data"]["semantic_objects"][0]["source"] == "vlm:fixture", fused)
    await cad.invoke("analyze_engineering_drawing_stages", snapshot_id=sid)
    await cad.invoke("promote_vlm_finding_to_validation_issue", finding_ids=keys)
    require((await cad.inspect())["entity_count"] == 2, "Review mutated the drawing.")


async def vision_trace(cad):
    shot, mark, _ = await _snapshot(cad)
    source = Path(shot["vlm_image_path"])
    require(source.is_file() and source.resolve().parent == cad.folder.resolve(), source)
    prepared = await cad.invoke("prepare_image_trace", image_path=str(source))
    key = prepared["data"]["image_id"]
    await cad.images("get_trace_source_image", image_id=key, role="normalized", max_dim=768)
    box = mark["pixel_bbox"]
    center = [(box[i] + box[i + 2]) / 2 for i in range(2)]
    diameter = box[2] - box[0]
    spec = {
        "schema_version": "ImageDrawingSpec/v1",
        "domain": "mechanical",
        "units": "mm",
        "calibration_candidates": [
            {
                "id": "width",
                "value": 20,
                "pixel_distance": diameter,
                "confidence": 1,
                "evidence": {"text": "Known 20 mm diameter of left reference geometry"},
            }
        ],
        "features": [
            {
                "id": "bore",
                "kind": "hole",
                "confidence": 1,
                "pixel_bbox": box,
                "pixel_geometry": {"center": center, "radius": diameter / 2},
                "evidence": {"text": "One circular profile on the left"},
            }
        ],
        "geometry": [],
        "annotations": [],
        "relations": [],
        "tables": [],
        "uncertainties": [],
    }
    await cad.invoke("prepare_visual_semantic_context", image_id=key, spec=spec)
    await cad.invoke("validate_image_drawing_spec", image_id=key, spec=spec)
    await cad.invoke("submit_image_drawing_spec", image_id=key, spec=spec, source_model="fixture")
    compiled = await cad.invoke("compile_image_spec_to_cad_plan", image_id=key)
    plan = compiled["data"]["plan"]
    circles = [row for row in plan["steps"] if row["op"] == "draw_circle"]
    require(len(circles) == 1 and math.isclose(circles[0]["args"]["radius"], 10), circles)
    await cad.invoke("validate_image_fidelity_contract", spec=spec, cad_plan=plan)
    await cad.invoke("dry_run_cad_plan", plan=plan)
    require((await cad.inspect())["entity_count"] == 2, "Trace preview mutated the drawing.")


CASES = {fn.__name__: fn for fn in (vision_review, vision_trace)}
