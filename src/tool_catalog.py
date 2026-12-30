"""One source of descriptions, categories and effect hints for the registered tools."""

from __future__ import annotations

import inspect

from mcp.types import ToolAnnotations

AGENT_TOOLS = frozenset(
    """
recommend_cad_tools get_tool_help check_runtime_environment compile_cad_workflow get_cad_plan_run
get_document_info list_open_documents create_new_drawing open_drawing save_drawing export_pdf
get_current_selection get_entity_properties get_entity_statistics scan_all_entities execute_query
build_drawing_ir export_drawing_ir summarize_drawing explain_entity find_entities_by_description
detect_semantic_objects extract_drawing_constraints bind_all_dimensions validate_geometry
get_validation_report propose_repair_plan validate_cad_plan dry_run_cad_plan execute_cad_plan
draw_line draw_circle draw_rectangle draw_polyline draw_arc draw_text draw_mtext
move_entity copy_entity rotate_entity mirror_entity offset_entity delete_entities set_entity_properties
create_layer set_current_layer get_all_layers add_linear_dimension add_radial_dimension add_diametric_dimension
get_dimension_measurement set_dimension_text_override set_dimension_text_position
array_rectangular array_polar add_hatch insert_block create_block zoom_extents
render_drawing_view export_view_image_with_mapping view_image undo
""".split()
)

AGENT_INSTRUCTIONS = """
Closed-loop operating contract
Use recommend_cad_tools for a goal and the next action. Read get_tool_help("cadplan.draw_circle") for nested arguments.
Use compile_cad_workflow to compare named features with a complete scan. A satisfied design needs no writes.
For parameter changes reuse bindings and binding_id from the original drawing. With compact=true in reconcile mode,
pass data.plan unchanged to validation, full preview and execution. Check targets and preserved circles.
Use patch.update_fields to restrict diameter edits. Inspect annotation evidence with explain_entity(include_validity=true).
For geometry_refs with step ref_args or numeric parameters and derived, check read_handles and affected_handles.
When dry_run_cad_plan returns data.reviewed_plan, submit that exact object only after approval.
Use a fresh request_id. After a timeout confirm the original file with get_document_info, inspect get_cad_plan_run
and measure unconfirmed writes. A missing receipt never makes replay safe.
For a stopped failed design, rescan fully and use replan_from with run_id, stopped=true and the original bound goal.
For dimension labels check measurement, exact text_override and WCS text_position. Use <> for the measured value.
Check the active document before editing. Use get_current_selection for selected handles.
Scan existing drawings first. Continue with scan_id and offset=next_offset until complete.
Read build_drawing_ir pages by handle, layer or bbox. Check scan coverage and page offsets on export_drawing_ir.
Prefer named tools and native handles. Keep newly created handles separate from source handles.
For multi-step work use validate_cad_plan, dry_run_cad_plan and only then execute_cad_plan with
explicit write permission. Validate the result before save_drawing or export_pdf. Never repeat
a write after an uncertain response without checking the drawing. Never discard user work.
""".strip()


# The small profile should never direct an agent to a hidden top-level command.
AGENT_DESCRIPTIONS = {
    "draw_line": "Draw one straight segment. Use draw_rectangle for rectangles, draw_polyline for paths "
                 "and native dimension tools for measurements. Check get_tool_help for CADPlan operations.",
    "draw_polyline": "Draw a connected 2D path. Use draw_rectangle for rectangles and draw_arc for a circular arc.",
    "draw_text": "Draw single-line annotation text. Use add_linear_dimension, add_radial_dimension "
                 "or add_diametric_dimension for measured values.",
    "add_hatch": "Fill a closed outline. Pass boundary_handles for a complete native hatch in one call.",
    "get_current_selection": "Read the current PickFirst selection as stable handles and entity metadata. "
                             "Use the operator's existing selection without rebuilding it.",
}


TOOL_DESCRIPTIONS = {
    "draw_line": (
        "Draw one straight line segment. LAST RESORT for composite shapes: "
        "use draw_rectangle for rectangles, draw_polygon for regular polygons, "
        "draw_mline for parallel wall lines, draw_spline for smooth curves, "
        "and dimension tools for measurements. Do not call draw_line repeatedly "
        "to fake a higher-level CAD object."
    ),
    "draw_circle": (
        "Draw one circle. For repeated holes or circular patterns, draw one "
        "circle and use array_polar instead of placing every circle manually."
    ),
    "draw_ellipse_arc": (
        "Draw a bounded AutoCAD ellipse entity for true elliptical arcs. Use "
        "this instead of approximating an elliptical curve with a polyline."
    ),
    "draw_rectangle": (
        "Preferred tool for any rectangle or square from two opposite corners. "
        "Use this instead of four draw_line calls or a hand-built closed "
        "polyline."
    ),
    "draw_polygon": (
        "Preferred tool for regular polygons such as triangles, pentagons, "
        "hexagons, and octagons. Use this instead of manually calculating and "
        "drawing each side."
    ),
    "draw_polyline": (
        "Draw a connected 2D path. Use this for real polylines. Prefer "
        "draw_rectangle for rectangles, draw_polygon for regular polygons, "
        "draw_spline for smooth curves, polyline_set_bulge for arc segments, "
        "and fillet_polyline/chamfer_polyline for all-corner edits."
    ),
    "draw_spline": (
        "Preferred tool for smooth free-form curves through fit points. Use this "
        "instead of approximating curves with many short draw_line segments."
    ),
    "draw_mline": (
        "Preferred tool for parallel multi-lines such as walls, roads, and "
        "double-line symbols. Use this instead of drawing separate offset lines."
    ),
    "insert_minsert_block": (
        "Preferred tool for AutoCAD MInsert block arrays: insert one block "
        "reference as a rectangular row/column array entity. Use this when the "
        "intent says MInsert or block array; do not compose insert_block plus "
        "array_rectangular unless separate editable instances are required."
    ),
    "draw_text": (
        "Draw single-line annotation text. Do NOT fake dimensions with text and "
        "lines; use add_linear_dimension, add_qdim, add_radial_dimension, or "
        "the other add_*_dimension tools."
    ),
    "draw_mtext": (
        "Draw multiline annotation text. Do NOT use this for measured dimensions; "
        "use the associative dimension tools instead."
    ),
    "copy_entity": (
        "Make a single duplicate of an entity. For repeated grids or circular "
        "patterns, prefer array_rectangular or array_polar instead of loops of "
        "copy_entity."
    ),
    "array_rectangular": (
        "Preferred one-call tool for a row/column grid of repeated entities "
        "(columns, holes, fixtures, symbols). Use this instead of repeated "
        "copy_entity calls."
    ),
    "array_polar": (
        "Preferred one-call tool for circular patterns such as bolt holes, gear "
        "teeth, radial spokes, or repeated symbols around a center. Use this "
        "instead of manually placing each copy."
    ),
    "add_qdim": (
        "Fast batch dimension tool. Use for multiple related entities when a "
        "continuous, baseline, ordinate, radius, diameter, or staggered dimension "
        "set is needed. Do not fake dimension chains with lines and text."
    ),
    "add_linear_dimension": (
        "Create a native aligned dimension. Optional feature_refs are two ordered {handle, snap} picks. "
        "Use start/end for lines or center/min/max for arcs and circles along the measured direction."
    ),
    "add_mleader": (
        "Preferred callout tool for an arrow leader with text. Use this instead of separate arrow lines plus draw_text."
    ),
    "add_table": (
        "Insert a native table for schedules, BOMs or parts. Use unmerge_title to split row zero, "
        "cell_alignment 1–9 for all cells (5 centers), or both. Inspect partial results before retrying."
    ),
    "create_block": (
        "Create a reusable block definition from existing entity handles. Use "
        "blocks for repeated components instead of duplicating raw geometry."
    ),
    "insert_block": (
        "Insert an existing block reference. Use this for reusable components "
        "instead of redrawing the component each time."
    ),
    "add_hatch": (
        "Fill a closed outline. Pass boundary_handles for a complete native hatch in one call. "
        "Legacy two-step plans can supply the outline with hatch_add_boundary."
    ),
    "draw_box": (
        "Create a true 3D box/cuboid solid at its WCS bounding box center. "
        "For a base at Z, set center_z = Z + height / 2."
    ),
    "draw_cylinder": (
        "Create a true 3D cylinder solid at its WCS bounding box center. "
        "For a base at Z, set center_z = Z + height / 2. Use solid_boolean for cylinder-cut holes."
    ),
    "fillet_polyline": (
        "Round all corners of a polyline in one operation. Use this instead of "
        "filleting each segment pair manually when the whole polyline is affected."
    ),
    "chamfer_polyline": (
        "Chamfer all corners of a polyline in one operation. Use this instead of "
        "editing each corner manually when the whole polyline is affected."
    ),
    "send_command": (
        "LAST RESORT raw AutoCAD command execution. Use only when no dedicated "
        "MCP tool covers the task after checking recommend_cad_tools/get_tool_help. "
        "Prefer validated named tools for drawing, editing, dimensioning, blocks, "
        "hatches, views, exports, and queries."
    ),
    "get_current_selection": (
        "Read-only PickFirst inspection: return the current AutoCAD implied "
        "selection as stable handles and entity metadata without modifying the "
        "DWG. Use when the operator says objects are already selected; do not "
        "rebuild the selection with send_command, temporary AutoLISP, or files."
    ),
    "delete_selection_set": (
        "Remove the named selection set. Every drawing entity remains in the drawing."
    ),
    "erase_selection_entities": (
        "Erase all drawing entities in the named selection set. Check the contents first."
    ),
    "clear_selection_set": (
        "Empty the selection and retain the named set and all drawing entities."
    ),
    "get_tool_help": (
        "Read the CAD MCP tool index. Use cadplan.draw_circle for an operation schema, a tool name for guidance, or "
        "without arguments for categories. For an intent like 'draw a floor plan' "
        "or 'make bolt holes', prefer recommend_cad_tools(intent)."
    ),
    "export_view_image": (
        "Vision-model verification tool: export the current AutoCAD view as a "
        "review image in an allowed output directory without modifying the DWG. Use whenever visual "
        "confirmation of the current drawing state would reduce ambiguity."
    ),
    "add_spatial_annotation": (
        "Store a model-private spatial label or pointer in SQLite only. Use for "
        "part names, semantic regions, entity/primitive references, and remembered "
        "view context without drawing helper geometry or writing XData. Confirm a rebound edge before updating its annotation_id."
    ),
    "list_spatial_annotations": (
        "List model-private spatial labels and pointers stored in SQLite. Use include_validity=true "
        "to inspect geometric evidence after scans. A rebound candidate requires explicit confirmation."
    ),
    "clear_spatial_annotations": (
        "Remove model-private spatial labels from SQLite only. This does not erase "
        "or modify any AutoCAD drawing entity."
    ),
    "recommend_cad_tools": (
        "Semantic router for this CAD MCP. Pass a short natural-language intent "
        "to find the intended operation. structuredContent.route also identifies the next action, "
        "any missing evidence, and applicable scan continuation arguments."
    ),
    "check_runtime_environment": (
        "Read-only preflight for this CAD MCP runtime. Checks Windows/Python, "
        "required Python modules, workspace writability, optional live AutoCAD "
        "COM connectivity, and visual review helpers. Call this before live "
        "CAD work so environment gaps become explicit instead of ad hoc."
    ),
    "restart_mcp": (
        "Request a soft MCP restart after this tool response is returned. "
        "Use this after updating the server code so the MCP host can launch a "
        "fresh process with the latest version."
    ),
    "view_image": (
        "SEE an image from a server-authorized input directory (CAD_MCP_IMAGE_INPUT_ROOTS). "
        "Returns the image as MCP image content so "
        "a vision-capable model perceives it in the tool result instead of only "
        "getting a path. Use for the source drawing in an image-trace workflow, a "
        "reference picture, or authorized PNG/JPG/WMF/BMP/TIFF (WMF and "
        "BMP/TIFF are auto-converted; large images are downscaled). This is how "
        "the model looks at a picture — do not guess at file contents from the path."
    ),
    "get_snapshot_image": (
        "SEE a verified view snapshot from this server session. Embeds the clean or numbered "
        "overlay image inline so the model can visually review the current "
        "drawing and ground VLM findings. snapshot_id defaults to the latest "
        "snapshot. Pair with ground_vlm_region/ground_vlm_overlay_id and confirm "
        "candidates with explain_entity. Echo the returned source_ref_template "
        "for pixels measured in an embedded/downscaled image."
    ),
    "render_drawing_view": (
        "Render the current AutoCAD view AND see it in one call: exports a mapped "
        "view snapshot (world/pixel/handle mapping, overlay IDs) and embeds the "
        "rendered image inline. The fastest way to verify drawing state after "
        "edits — perceive, act by handle, re-render, verify. Preferred over "
        "export_view_image_with_mapping when the model itself needs to look."
    ),
    "get_trace_source_image": (
        "SEE a prepared image-trace artifact (normalized, high_contrast, edges, or a real local crop selected by tile_id) "
        "for the active trace. Call after prepare_image_trace so the model looks "
        "at the real source it is copying before producing ImageDrawingSpec/v1. "
        "For dense point/line drawings, inspect the global image first and then "
        "request relevant tile IDs; echo the returned source_ref_template for "
        "observed-image coordinates instead of working blind from a path."
    ),
    "get_vision_capabilities": (
        "Report whether this server can show images to the model and which "
        "converters/Pillow are installed. Call once if unsure the model can see "
        "drawings; it lists the vision tools and the perceive→act→verify workflow."
    ),
}

_ADDITIONAL_DESCRIPTIONS = {
    "build_drawing_ir": (
        "Read CAD-IR v2 overview + 50 entities by default. Filter by native handles, layer or intersecting "
        "bbox [xmin,ymin,xmax,ymax]. Follow entity_offset. For sections=['topology'] page primitive_offset "
        "and relation_offset independently. Use export_drawing_ir to save pages as JSON."
    ),
    "summarize_drawing": (
        "Summarize the scanned drawing from structured metadata. Use with "
        "CAD-IR, semantic objects, constraints, and validation evidence "
        "instead of guessing from primitive counts."
    ),
    "detect_semantic_objects": (
        "Detect domain-level objects such as parts, holes, walls, labels, "
        "tables, dimensions, and drawing regions from scanned metadata. "
        "Use before simplifying complex drawings into generic geometry."
    ),
    "extract_drawing_constraints": (
        "Cache geometric and dimensional constraints. Optionally pass new feature_refs_by_handle "
        "or the reference_snapshot from bind_all_dimensions before checking constraints."
    ),
    "bind_all_dimensions": (
        "Bind scanned dimensions. Supply feature_refs_by_handle with two ordered {handle, snap} picks "
        "per aligned dimension. Save data.reference_snapshot for verified reuse after reopening a copy."
    ),
    "check_drawing_constraints": (
        "Check extracted constraints against current geometry and report violations for repair planning."
    ),
    "validate_geometry": (
        "Validate scanned geometry, annotations, layers, blocks and constraints. Supply actual text "
        "annotation_boxes for clearance. Inspect validation_report.coverage.annotation_overlap. "
        "Request partial_line_overlaps explicitly for unscored review."
    ),
    "export_view_image_with_mapping": (
        "Export a clean view, overlay, pixel/world mapping, visible-handle "
        "index, and optional tiles in a configured output directory. "
        "Offline WMF mapping has no fresh image. Check visual_evidence_generated."
    ),
    "analyze_engineering_drawing_stages": (
        "Analyze engineering drawing layout stages: views, sections, "
        "annotations, title blocks, BOM-like tables, VLM evidence, and "
        "semantic reconciliation."
    ),
    "propose_repair_plan": (
        "Propose repairs without modifying the DWG. Empty issue_ids selects all issues. "
        "Only explicitly confirmed boundary_handles can receive closure steps."
    ),
    "propose_constraint_repair_plan": (
        "Create a guarded CADPlan from violated drawing constraints. It "
        "proposes repairs only and does not modify the DWG. Regenerate old radius or diameter proposals "
        "to check the original center, radius, layer and observed normal."
    ),
    "validate_cad_plan": (
        "Validate a CADPlan's schema, dependencies, operation bindings, "
        "safety rules and postconditions. Pass a short workflow plan unchanged. "
        "Dimension checks include measurement, text_override and text_position. Optional geometry_refs "
        "with step ref_args, parameters and derived compile into native arguments. Preview before execution."
    ),
    "dry_run_cad_plan": (
        "Dry-run a CADPlan offline. Check read_handles, affected_handles and guards. If returned, keep "
        "data.reviewed_plan for approved execution. Optional target_display temporarily highlights edit targets."
    ),
    "execute_cad_plan": (
        "Execute a validated CADPlan only with explicit allow_modify=True. "
        "Pass the unchanged reviewed_plan when supplied by preview and a fresh request_id. After a timeout confirm the original "
        "drawing with get_document_info and check get_cad_plan_run. "
        "Inspect rollback status and rescan before continuing after failure."
    ),
    "execute_query": (
        "Run a scoped, bounded read-only SQL query over scanned CAD "
        "metadata. Use after scan_all_entities to filter, count, and "
        "analyze drawing entities."
    ),
    "execute_sql_query": ("Alias for execute_query: run a read-only SQL query over scanned CAD metadata."),
    "get_all_tables": ("List tables available in the CAD metadata database."),
    "get_table_schema": ("Show the column schema for a CAD metadata database table."),
    "get_dimension_styles": (
        "List dimension styles in the active AutoCAD document. Requires AutoCAD to be running with an open drawing."
    ),
}


def tool_category(name: str) -> str:
    if name.startswith(("prepare_image", "validate_image", "submit_image", "compile_image", "get_trace_source")):
        return "Image trace to CAD"
    if name in {
        "view_image",
        "get_snapshot_image",
        "render_drawing_view",
        "get_vision_capabilities",
        "prepare_visual_semantic_context",
    }:
        return "Visual grounding and engineering review"
    if name.startswith(("get_entity", "get_all_tables", "get_table_schema", "scan_", "select_")) or name in {
        "compute_effective_area",
        "get_effective_entities",
        "get_current_selection",
        "find_text",
    }:
        return "Query, selection, help"
    if name in {
        "build_drawing_ir",
        "export_drawing_ir",
        "summarize_drawing",
        "explain_entity",
        "find_entities_by_description",
        "analyze_drawing_intent",
        "detect_semantic_objects",
        "get_semantic_graph",
        "find_semantic_objects",
        "extract_drawing_constraints",
        "check_drawing_constraints",
        "get_drawing_constraints",
        "bind_dimension_to_geometry",
        "bind_all_dimensions",
        "validate_geometry",
        "get_validation_report",
        "list_cad_resources",
        "get_cad_resource",
    }:
        return "CAD understanding"
    if name in {
        "export_view_image_with_mapping",
        "get_visible_entities_in_view",
        "map_pixel_to_world",
        "map_world_to_pixel",
        "map_pixel_region_to_world_bbox",
        "ground_vlm_region",
        "ground_vlm_overlay_id",
        "validate_vlm_review_output",
        "submit_vlm_review",
        "get_vlm_findings",
        "fuse_vlm_findings_into_semantic_graph",
        "evaluate_vlm_grounding",
        "promote_vlm_finding_to_validation_issue",
        "analyze_engineering_drawing_stages",
    }:
        return "Visual grounding and engineering review"
    if name in {
        "propose_constraint_repair_plan",
        "propose_repair_plan",
        "validate_cad_plan",
        "dry_run_cad_plan",
        "execute_cad_plan",
        "compile_cad_workflow",
        "get_cad_plan_run",
    }:
        return "CADPlan planning and repair"
    if name == "export_view_image":
        return "Vision verification"
    if name in {"add_spatial_annotation", "list_spatial_annotations", "clear_spatial_annotations"}:
        return "Model-private spatial annotations"
    if name in {
        "create_new_drawing",
        "open_drawing",
        "save_drawing",
        "close_drawing",
        "get_document_info",
        "list_open_documents",
        "get_drawing_lock_status",
        "import_dxf",
    } or name.startswith("export_"):
        return "Document and export"
    if name.startswith(
        (
            "draw_box",
            "draw_cone",
            "draw_cylinder",
            "draw_sphere",
            "draw_torus",
            "draw_wedge",
            "draw_elliptical",
            "draw_3d",
            "add_region",
            "extrude_",
            "revolve_",
            "solid_",
            "check_interference",
            "slice_solid",
            "section_solid",
            "rotate_3d",
            "mirror_3d",
            "transform_entity",
            "intersect_with",
            "get_bounding_box",
        )
    ):
        return "3D solids and surfaces"
    if name.startswith(("draw_", "insert_minsert", "insert_minert", "add_shape")):
        return "Drawing primitives and entities"
    if name.startswith("polyline_"):
        return "Polyline operations"
    if (
        name.endswith("_entity")
        or name.endswith("_entities")
        or name
        in {
            "copy_entity",
            "move_entity",
            "rotate_entity",
            "mirror_entity",
            "scale_entity",
            "offset_entity",
            "array_rectangular",
            "array_polar",
            "explode_entity",
            "fillet_entities",
            "chamfer_entities",
            "trim_entity",
            "extend_entity",
            "break_entity",
            "join_entities",
            "stretch_entities",
            "lengthen_entity",
            "divide_entity",
            "measure_entity",
            "align_entities",
            "fillet_polyline",
            "chamfer_polyline",
        }
    ):
        return "Editing and transforms"
    if "dimension" in name or name in {"add_qdim", "set_text_alignment", "set_text_properties"}:
        return "Dimensions"
    if name.startswith(
        (
            "create_layer",
            "delete_layer",
            "rename_layer",
            "freeze_layer",
            "thaw_layer",
            "lock_layer",
            "unlock_layer",
            "turn_",
            "set_current_layer",
            "get_all_layers",
            "isolate_layer",
            "unisolate",
        )
    ):
        return "Layers"
    if name.endswith("_context"):
        return "Workspace and cache"
    if "text" in name or "leader" in name or "table" in name:
        return "Text and annotation"
    if "block" in name or "xref" in name or "attribute" in name:
        return "Blocks, xrefs, attributes"
    if "hatch" in name:
        return "Hatch and fill"
    if name.startswith(
        (
            "scan_",
            "select_",
            "highlight_",
            "reset_",
            "get_entity",
            "execute_",
            "get_all_tables",
            "get_table_schema",
            "get_topology_summary",
            "get_tool_help",
            "recommend_cad_tools",
        )
    ):
        return "Query, selection, help"
    if name.startswith(
        (
            "zoom_",
            "pan",
            "get_current_view",
            "get_layout",
            "set_active_layout",
            "create_layout",
            "save_named_view",
            "restore_named_view",
            "get_named_views",
            "delete_named_view",
            "add_viewport",
            "get_viewports",
            "set_viewport",
        )
    ):
        return "Views and layouts"
    if name.startswith(("plot_", "get_plot")):
        return "Plotting"
    if name.startswith(
        (
            "create_ucs",
            "get_all_ucs",
            "set_active_ucs",
            "get_active_ucs",
            "translate_coordinates",
            "polar_point",
            "angle_from_xaxis",
            "angle_to_",
            "distance_to_",
            "real_to_",
        )
    ):
        return "Coordinates and units"
    if name.startswith(
        (
            "add_hyperlink",
            "get_hyperlinks",
            "remove_hyperlink",
            "get_xdata",
            "set_xdata",
            "create_registered",
            "get_registered",
            "get_dictionaries",
            "create_material",
            "get_materials",
            "set_entity_material",
            "set_active_material",
            "load_linetype",
            "get_linetypes",
        )
    ):
        return "Metadata, materials, linetypes"
    return "System and utilities"


_READ_ONLY = frozenset(
    """
    hatch_get_properties is_autocad_idle intersect_with measure_distance
    polar_point translate_coordinates angle_from_xaxis angle_to_real angle_to_string
    distance_to_real real_to_string polyline_num_vertices
""".split()
)
# Even when a tool only returns data, a request may replace scan data or create an AutoCAD object.
_MAY_WRITE = frozenset(
    """
    build_drawing_ir get_extension_dictionary bind_all_dimensions bind_dimension_to_geometry
    prepare_visual_semantic_context
""".split()
)
_DESTRUCTIVE = frozenset(
    """
    save_drawing close_drawing purge_drawing audit_drawing replace_text undo redo rollback_undo_group
    execute_cad_plan erase_selection_entities send_command restart_mcp maintain_database
    clear_understanding_cache clear_spatial_annotations scan_all_entities build_drawing_ir
    plot_to_file plot_to_device solid_boolean slice_solid trim_entity break_entity join_entities
    mirror_entity mirror_3d fillet_entities chamfer_entities fillet_polyline chamfer_polyline
    move_entity rotate_entity rotate_3d scale_entity stretch_entities lengthen_entity align_entities
    extend_entity transform_entity edit_table_cell format_table rename_layer
""".split()
)


def tool_annotations(name: str, supplied: ToolAnnotations | None) -> ToolAnnotations:
    """Fill all hints. Never infer read-only access for unknown operations."""
    read = name.startswith(("get_", "list_", "polyline_get_")) or name in _READ_ONLY
    if supplied is not None and supplied.read_only_hint is not None:
        read = supplied.read_only_hint
    read = read and name not in _MAY_WRITE
    destructive = (
        name in _DESTRUCTIVE
        or (name != "delete_selection_set" and name.startswith(("delete_", "export_", "explode_", "remove_", "set_")))
        or bool(supplied and supplied.destructive_hint)
    )
    return ToolAnnotations(
        readOnlyHint=read,
        destructiveHint=not read and destructive,
        idempotentHint=read,
        openWorldHint=name in {"send_command", "plot_to_device", "attach_xref", "reload_xref"},
    )


def tool_description(name: str, fn, explicit: str | None = None) -> str:
    """Use authored guidance first, then the English summary next to the implementation."""
    authored = explicit or TOOL_DESCRIPTIONS.get(name) or _ADDITIONAL_DESCRIPTIONS.get(name)
    if authored:
        return authored
    doc = inspect.getdoc(fn) or ""
    summary = " ".join(doc.split("\n\n", 1)[0].split())
    if not summary:
        raise ValueError(f"Missing tool description for {name}")
    return summary
