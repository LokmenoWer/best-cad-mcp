"""Rank only the tools the running MCP server actually registered."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from typing import Any, Dict, List

from .operation_result import OperationText
from .route_state import design_intent, next_route
from .tool_aliases import ALIASES
from .tool_catalog import tool_category


WORKFLOW_PLAYBOOKS = [
    {
        "name": "Existing or complex drawing understanding",
        "keywords": [
            "understand",
            "inspect",
            "analyze",
            "existing drawing",
            "complex drawing",
            "engineering drawing",
            "assembly drawing",
            "section view",
            "detail view",
            "title block",
            "gd&t",
            "tolerance",
            "bom",
            "drawing intent",
            "理解",
            "分析",
            "复杂图纸",
            "工程图",
            "装配图",
            "剖视图",
            "明细表",
            "标题栏",
        ],
        "steps": [
            "inspect document, active space, units, and a visual baseline when useful",
            "scan_all_entities(topology_detail='summary'); escalate to full only after local handle evidence is insufficient",
            "build_drawing_ir(sections=['overview', 'entities'] for orientation and handle lookup)",
            "summarize_drawing",
            "analyze_drawing_intent",
            "detect_semantic_objects(domain='mechanical' or another suitable domain)",
            "bind_all_dimensions -> extract_drawing_constraints -> check_drawing_constraints",
            "validate_geometry",
            "render_drawing_view when the model must see; export_view_image_with_mapping with tiles when grounding is needed",
        ],
        "fidelity": [
            "Keep uncertain semantics explicit; do not collapse views, dimensions, BOMs, title blocks, or section/detail views into generic linework.",
            "Use CAD-IR resources and semantic graph evidence before editing or summarizing a dense drawing.",
        ],
    },
    {
        "name": "New complex drawing from specification",
        "keywords": [
            "draw from spec",
            "generate drawing",
            "create drawing",
            "complex",
            "assembly",
            "mechanical drawing",
            "floor plan",
            "layout",
            "bom",
            "parts list",
            "section",
            "exploded",
            "3d",
            "solid",
            "from specification",
            "复杂",
            "绘制",
            "生成",
            "装配",
            "机械图",
            "爆炸图",
            "剖面",
            "三维",
        ],
        "steps": [
            "inspect units, model-space true size, viewport/paper/annotation scales, layers, and styles",
            "recommend_cad_tools(intent) to identify purpose-built tools",
            "define plan-external acceptance criteria, then create CADPlan with variables, layers, save_as handles, dependencies, step expect metadata, and executable postconditions",
            "validate_cad_plan -> dry_run_cad_plan",
            "execute_cad_plan with allow_modify=True and transactional=True when permission is present",
            "scan_all_entities -> build_drawing_ir -> bind/check -> validate_geometry -> render_drawing_view",
        ],
        "fidelity": [
            "Use blocks/arrays for repeated components, CAD tables for BOMs, dimensions for measurements, hatches for sections, and solids/booleans for 3D intent.",
            "If no exposed tool can preserve a requested feature, state the limitation instead of silently simplifying it.",
        ],
    },
    {
        "name": "Validation-led repair",
        "keywords": [
            "repair",
            "fix",
            "validate",
            "issue",
            "constraint violation",
            "dimension mismatch",
            "geometry problem",
            "修复",
            "校验",
            "约束",
            "尺寸错误",
            "问题",
        ],
        "steps": [
            "capture structured and visual before-state evidence",
            "validate_geometry",
            "bind_all_dimensions -> extract_drawing_constraints -> check_drawing_constraints when design intent matters",
            "explain_entity; use one direct handle edit for a simple target, otherwise propose a repair CADPlan",
            "validate_cad_plan -> dry_run_cad_plan",
            "execute when modification permission is present",
            "scan_all_entities -> rebind/recheck -> validate_geometry -> fresh visual review",
        ],
        "fidelity": [
            "Repair by handle and preserve blocks, associative dimensions, layers, hatches, and annotations when possible.",
            "Do not delete and redraw complex regions unless the plan states why that is the least destructive repair.",
        ],
    },
    {
        "name": "VLM visual review and grounding",
        "keywords": [
            "visual",
            "vlm",
            "screenshot",
            "overlay",
            "ground",
            "grounding",
            "pixel",
            "review",
            "view image",
            "视觉",
            "截图",
            "叠加",
            "定位",
            "审查",
        ],
        "steps": [
            "export_view_image_with_mapping(include_overlay=True, overlay_granularity='both')",
            "validate_vlm_review_output before trusting model JSON",
            "submit_vlm_review to ground overlay IDs or bboxes to handles",
            "get_vlm_findings -> fuse_vlm_findings_into_semantic_graph when findings identify semantic objects",
            "analyze_engineering_drawing_stages for layout/annotation reconciliation",
        ],
        "fidelity": [
            "VLM findings are hypotheses until grounded to handles or primitive candidates.",
            "Do not draw helper labels into the DWG for visual grounding.",
        ],
    },
    {
        "name": "Copy mechanical drawing from one image",
        "keywords": [
            "copy drawing",
            "trace image",
            "image to cad",
            "image-to-cad",
            "draw from image",
            "single image",
            "mechanical image",
            "one image",
            "blueprint image",
            "抄图",
            "图片转cad",
            "一张图片",
            "机械图还原",
            "图像抄图",
        ],
        "steps": [
            "prepare_image_trace(image_path, domain='mechanical')",
            "Agent-side VLM uses copy_drawing_from_image prompt to emit ImageDrawingSpec/v1 JSON",
            "validate_image_drawing_spec -> submit_image_drawing_spec",
            "compile_image_spec_to_cad_plan -> validate_image_fidelity_contract",
            "validate_cad_plan -> dry_run_cad_plan before any execution",
            "execute only when permission is present, then scan -> validate -> fresh mapped visual diff",
        ],
        "fidelity": [
            "Do not simplify chamfers, fillets, holes, slots, hatches, dimensions, tables, or patterns into plain rectangles, loose lines, or text.",
            "Unclear image details must be reported as uncertainties instead of silently guessed.",
        ],
    },
]


CURATED_ROUTES = [
    {
        "category": "Selection inspection",
        "tool": "get_current_selection",
        "use": "Read the operator's current AutoCAD PickFirst selection as handles and entity metadata without modifying the DWG.",
        "avoid": "Do not rebuild the implied selection with send_command, temporary AutoLISP, or a new selection set.",
        "keywords": [
            "current selection",
            "selected entity",
            "already selected",
            "pickfirst",
            "implied selection",
            "当前选择",
            "已选中",
            "选中的对象",
        ],
    },
    {
        "category": "Understanding",
        "tool": "build_drawing_ir",
        "use": "Build CAD-IR v2, a structured drawing index for complex drawings, handle lookup, resources, and downstream validation.",
        "avoid": "Do not summarize or edit a dense drawing from primitive counts alone.",
        "keywords": [
            "cad-ir",
            "drawing ir",
            "structured index",
            "complex drawing",
            "understand drawing",
            "handle lookup",
            "工程图",
            "复杂图纸",
            "结构化索引",
        ],
    },
    {
        "category": "Understanding",
        "tool": "summarize_drawing",
        "use": "Summarize scanned drawing metadata after CAD-IR and semantic extraction.",
        "avoid": "Do not infer drawing purpose from a small sample of entities.",
        "keywords": ["summary", "summarize", "overview", "drawing summary", "概览", "总结"],
    },
    {
        "category": "Understanding",
        "tool": "detect_semantic_objects",
        "use": "Detect domain-level objects such as parts, holes, labels, dimensions, tables, views, and drawing regions.",
        "avoid": "Do not flatten meaningful CAD objects into anonymous lines and text.",
        "keywords": [
            "semantic",
            "part",
            "assembly",
            "hole",
            "view",
            "title block",
            "bom",
            "gdt",
            "gd&t",
            "语义",
            "零件",
            "装配",
            "孔",
            "标题栏",
        ],
    },
    {
        "category": "Understanding",
        "tool": "extract_drawing_constraints",
        "use": "Extract geometric and dimensional constraints such as alignment, symmetry, spacing, and measurement intent.",
        "avoid": "Do not move or redraw constrained geometry before checking design intent.",
        "keywords": [
            "constraint",
            "constraints",
            "alignment",
            "symmetry",
            "spacing",
            "design intent",
            "约束",
            "对齐",
            "对称",
            "间距",
        ],
    },
    {
        "category": "Understanding",
        "tool": "bind_all_dimensions",
        "use": "Bind dimension entities to likely geometry handles before validation, repair, or explanation.",
        "avoid": "Do not treat dimension text as unconnected annotation when associative binding is needed.",
        "keywords": ["bind dimensions", "dimension binding", "dimensioned", "measurement", "尺寸绑定", "尺寸关联"],
    },
    {
        "category": "Understanding",
        "tool": "check_drawing_constraints",
        "use": "Check extracted constraints against current geometry and report violations.",
        "avoid": "Do not repair design-intent issues without checking the active constraint set.",
        "keywords": ["check constraints", "constraint violation", "violated", "约束检查", "违反约束"],
    },
    {
        "category": "Validation",
        "tool": "validate_geometry",
        "use": "Validate geometry, layers, blocks, annotations, dimensions, and constraints before and after changes.",
        "avoid": "Do not rely on visual appearance alone after a complex edit.",
        "keywords": ["validate", "validation", "geometry check", "quality", "校验", "验证", "质量"],
    },
    {
        "category": "Visual grounding",
        "tool": "render_drawing_view",
        "use": "Render the current AutoCAD view and SEE it inline (export + image content in one call) so a vision-capable model can verify drawing state after edits.",
        "avoid": "Do not edit blind; do not add visible helper geometry to inspect the drawing.",
        "keywords": [
            "see drawing",
            "look at",
            "render view",
            "verify visually",
            "screenshot",
            "show me",
            "view image",
            "perceive",
            "看",
            "查看",
            "渲染",
            "可视化",
            "确认",
        ],
    },
    {
        "category": "Visual grounding",
        "tool": "view_image",
        "use": "Show any local image (source drawing to copy, reference, exported PNG/WMF) to the model as inline image content.",
        "avoid": "Do not guess at an image's contents from its file path.",
        "keywords": [
            "see image",
            "view file",
            "source image",
            "reference image",
            "look at picture",
            "open image",
            "图片",
            "查看图像",
            "参考图",
        ],
    },
    {
        "category": "Visual grounding",
        "tool": "export_view_image_with_mapping",
        "use": "Export clean image, overlay, pixel/world mapping, visible handles, and optional tiles for dense visual review (path-only; pair with get_snapshot_image to actually see it).",
        "avoid": "Do not use visible helper geometry to label or ground model observations.",
        "keywords": [
            "visual mapping",
            "overlay",
            "pixel",
            "world mapping",
            "tiles",
            "view image",
            "grounding",
            "视觉",
            "叠加",
            "像素",
            "定位",
        ],
    },
    {
        "category": "Engineering review",
        "tool": "analyze_engineering_drawing_stages",
        "use": "Analyze layout segmentation, annotations, title blocks, BOM-like tables, VLM parsing, and semantic reconciliation.",
        "avoid": "Do not simplify engineering sheets to one model-space outline when views and annotations carry meaning.",
        "keywords": [
            "engineering drawing",
            "assembly drawing",
            "section view",
            "detail view",
            "bom",
            "title block",
            "annotation detection",
            "工程图",
            "装配图",
            "剖视图",
            "标题栏",
            "明细表",
        ],
    },
    {
        "category": "VLM grounding",
        "tool": "validate_vlm_review_output",
        "use": "Validate VLM JSON before grounding or persisting findings.",
        "avoid": "Do not trust unvalidated VLM prose or malformed JSON as drawing evidence.",
        "keywords": ["vlm json", "validate vlm", "review output", "视觉模型", "审查输出"],
    },
    {
        "category": "VLM grounding",
        "tool": "submit_vlm_review",
        "use": "Ground VLM overlay IDs or pixel bboxes to CAD handles and persist evidence.",
        "avoid": "Do not convert VLM findings into repairs before grounding candidates are inspected.",
        "keywords": ["submit vlm", "ground findings", "overlay id", "bbox", "VLM定位", "候选句柄"],
    },
    {
        "category": "VLM grounding",
        "tool": "fuse_vlm_findings_into_semantic_graph",
        "use": "Fuse grounded VLM findings into the semantic graph as evidence-bearing hypotheses.",
        "avoid": "Do not overwrite lower-level CAD evidence with unreviewed visual hypotheses.",
        "keywords": ["fuse vlm", "semantic graph", "visual semantics", "语义图", "融合"],
    },
    {
        "category": "Image trace",
        "tool": "prepare_image_trace",
        "use": "Prepare one external mechanical drawing image for Agent-side VLM extraction, including normalized image and tile index.",
        "avoid": "Do not ask a VLM to freehand CAD without a prepared image trace context.",
        "keywords": [
            "copy drawing",
            "trace image",
            "image to cad",
            "image trace",
            "single image",
            "抄图",
            "图片转cad",
            "一张图片",
        ],
    },
    {
        "category": "Image trace",
        "tool": "prepare_visual_semantic_context",
        "use": "Build VLM-friendly artifacts and an open-vocabulary component hypothesis contract before asking a vision model to identify mechanical parts.",
        "avoid": "Do not force exact part names from a partial or sectioned view without evidence and missing_evidence.",
        "keywords": [
            "recognize component",
            "visual semantic context",
            "component hypotheses",
            "VLM part recognition",
            "open vocabulary",
            "零件识别",
            "视觉语义",
        ],
    },
    {
        "category": "Image trace",
        "tool": "validate_image_drawing_spec",
        "use": "Validate ImageDrawingSpec/v1 JSON before storing or compiling it into CADPlan.",
        "avoid": "Do not compile unvalidated VLM JSON or prose into CAD operations.",
        "keywords": ["image drawing spec", "validate image spec", "ImageDrawingSpec", "抄图校验"],
    },
    {
        "category": "Image trace",
        "tool": "submit_image_drawing_spec",
        "use": "Store validated Agent-side VLM extraction and calibration evidence in SQLite.",
        "avoid": "Do not lose the source VLM evidence before visual diff or repair iterations.",
        "keywords": ["submit image spec", "store image trace", "calibration candidates", "抄图规格"],
    },
    {
        "category": "Image trace",
        "tool": "compile_image_spec_to_cad_plan",
        "use": "Compile ImageDrawingSpec/v1 to a guarded CADPlan without modifying the DWG.",
        "avoid": "Do not directly draw from pixels without CADPlan validation and dry-run.",
        "keywords": ["compile image spec", "image to cadplan", "trace to cadplan", "抄图计划"],
    },
    {
        "category": "Image trace",
        "tool": "validate_image_fidelity_contract",
        "use": "Reject CADPlans that silently downgrade chamfers, fillets, holes, slots, dimensions, tables, hatches, or patterns.",
        "avoid": "Do not accept a plain rectangle for a chamfered or filleted shape.",
        "keywords": ["fidelity", "no simplification", "chamfer", "fillet", "feature fidelity", "保真", "倒角", "圆角"],
    },
    {
        "category": "CADPlan",
        "tool": "validate_cad_plan",
        "use": "Validate CADPlan schema, dependencies, tool bindings, safety, and postconditions before execution.",
        "avoid": "Do not execute a multi-step plan before validation.",
        "keywords": ["cadplan", "plan validation", "validate plan", "multi-step", "计划校验"],
    },
    {
        "category": "CADPlan",
        "tool": "dry_run_cad_plan",
        "use": "Dry-run a CADPlan to inspect planned operations and handle bindings without modifying AutoCAD.",
        "avoid": "Do not skip dry-run for multi-step generation or repair.",
        "keywords": ["dry run", "dry-run", "preview plan", "cadplan", "试运行", "预演"],
    },
    {
        "category": "CADPlan",
        "tool": "execute_cad_plan",
        "use": "Execute a validated CADPlan with allow_modify=True when modification permission is already present; otherwise obtain it first.",
        "avoid": "Do not execute automatically or without transactional safeguards for complex changes.",
        "keywords": ["execute plan", "execute cadplan", "transactional", "allow_modify", "执行计划"],
    },
    {
        "category": "Repair planning",
        "tool": "propose_repair_plan",
        "use": "Propose a CADPlan for selected validation or VLM issues without modifying the DWG.",
        "avoid": "Do not manually patch validation issues when a proposed plan can preserve intent.",
        "keywords": ["repair plan", "fix issue", "validation issue", "repair drawing", "修复计划", "修复问题"],
    },
    {
        "category": "Repair planning",
        "tool": "propose_constraint_repair_plan",
        "use": "Propose a CADPlan for violated constraints without modifying the DWG.",
        "avoid": "Do not repair a constraint violation without exposing the intended constraint change.",
        "keywords": ["constraint repair", "violated constraint", "repair constraint", "约束修复"],
    },
    {
        "category": "2D drawing",
        "tool": "draw_rectangle",
        "use": "Draw any rectangle or square from two opposite corners.",
        "avoid": "Do not draw rectangles as four draw_line calls.",
        "keywords": ["rectangle", "rect", "square", "box outline", "矩形", "正方形"],
    },
    {
        "category": "2D drawing",
        "tool": "draw_polygon",
        "use": "Draw regular triangles, pentagons, hexagons, octagons, and other equal-sided polygons.",
        "avoid": "Do not build regular polygons from repeated line segments.",
        "keywords": ["polygon", "triangle", "hexagon", "octagon", "regular", "多边形", "三角形", "六边形", "八边形"],
    },
    {
        "category": "2D drawing",
        "tool": "draw_mline",
        "use": "Draw parallel multi-lines such as walls, roads, or double-line symbols.",
        "avoid": "Do not fake walls with two offset draw_line calls.",
        "keywords": ["wall", "walls", "parallel line", "double line", "mline", "墙", "墙体", "平行线", "双线"],
    },
    {
        "category": "2D drawing",
        "tool": "draw_spline",
        "use": "Draw smooth free-form curves through fit points.",
        "avoid": "Do not approximate smooth curves with many short lines.",
        "keywords": ["spline", "smooth curve", "freeform", "curve", "样条", "曲线", "平滑"],
    },
    {
        "category": "2D drawing",
        "tool": "draw_donut",
        "use": "Draw a ring, washer, gasket, or filled annulus.",
        "avoid": "Do not draw a ring as separate circles unless hatch/fill behavior is intentional.",
        "keywords": ["donut", "ring", "washer", "gasket", "annulus", "圆环", "垫圈"],
    },
    {
        "category": "Polyline detailing",
        "tool": "polyline_set_bulge",
        "use": "Make a polyline segment into a true arc segment.",
        "avoid": "Do not approximate arc segments with many short line segments.",
        "keywords": ["bulge", "arc segment", "curved polyline", "圆弧段", "凸度"],
    },
    {
        "category": "Polyline detailing",
        "tool": "fillet_polyline",
        "use": "Round all corners of one polyline in one operation.",
        "avoid": "Do not fillet each corner manually when the whole polyline should be rounded.",
        "keywords": [
            "fillet polyline",
            "round all corners",
            "rounded rectangle",
            "polyline fillet",
            "圆角矩形",
            "多段线圆角",
        ],
    },
    {
        "category": "Polyline detailing",
        "tool": "chamfer_polyline",
        "use": "Chamfer all corners of one polyline in one operation.",
        "avoid": "Do not chamfer each corner manually when the whole polyline should be beveled.",
        "keywords": ["chamfer polyline", "bevel all corners", "多段线倒角", "倒角"],
    },
    {
        "category": "Editing",
        "tool": "move_entity",
        "use": "Move existing geometry by handle.",
        "avoid": "Do not delete and redraw geometry just to reposition it.",
        "keywords": ["move", "reposition", "shift", "移动", "平移"],
    },
    {
        "category": "Editing",
        "tool": "mirror_entity",
        "use": "Mirror existing geometry across a line.",
        "avoid": "Do not redraw a flipped copy by hand.",
        "keywords": ["mirror", "symmetry", "reflect", "镜像", "对称"],
    },
    {
        "category": "Editing",
        "tool": "offset_entity",
        "use": "Create a parallel or concentric copy at a distance.",
        "avoid": "Do not redraw an offset line, circle, wall, or boundary manually.",
        "keywords": ["offset", "parallel copy", "concentric", "偏移", "等距", "同心"],
    },
    {
        "category": "Editing",
        "tool": "array_rectangular",
        "use": "Create a row/column grid of repeated entities.",
        "avoid": "Do not use loops of copy_entity for grids.",
        "keywords": [
            "array",
            "grid",
            "rows",
            "columns",
            "repeated",
            "rectangular array",
            "阵列",
            "矩形阵列",
            "行列",
            "网格",
        ],
    },
    {
        "category": "Editing",
        "tool": "array_polar",
        "use": "Create a circular/radial pattern around a center point.",
        "avoid": "Do not place bolt holes, teeth, spokes, or radial copies one by one.",
        "keywords": [
            "polar array",
            "circular pattern",
            "bolt holes",
            "gear teeth",
            "spokes",
            "radial",
            "环形阵列",
            "圆周阵列",
            "螺栓孔",
            "齿轮",
            "辐条",
        ],
    },
    {
        "category": "Editing",
        "tool": "fillet_entities",
        "use": "Round the corner between two selected edges/entities.",
        "avoid": "Do not draw a tangent arc manually for a normal fillet.",
        "keywords": ["fillet", "round corner", "radius corner", "圆角", "倒圆"],
    },
    {
        "category": "Editing",
        "tool": "chamfer_entities",
        "use": "Bevel the corner between two selected edges/entities.",
        "avoid": "Do not trim and redraw bevels manually.",
        "keywords": ["chamfer", "bevel", "倒角"],
    },
    {
        "category": "Editing",
        "tool": "trim_entity",
        "use": "Cut an entity back to one or more cutting boundaries.",
        "avoid": "Do not manually calculate and redraw shortened geometry.",
        "keywords": ["trim", "cut to boundary", "修剪", "裁剪"],
    },
    {
        "category": "Editing",
        "tool": "extend_entity",
        "use": "Extend an entity to one or more boundary entities.",
        "avoid": "Do not redraw a longer version of existing geometry.",
        "keywords": ["extend", "extend to boundary", "延伸"],
    },
    {
        "category": "Blocks",
        "tool": "create_block",
        "use": "Turn repeated geometry into a reusable block definition.",
        "avoid": "Do not duplicate complex components as raw geometry when reuse is expected.",
        "keywords": ["block", "component", "symbol", "reuse", "块", "图块", "组件", "符号"],
    },
    {
        "category": "Blocks",
        "tool": "insert_block",
        "use": "Place an instance of an existing block.",
        "avoid": "Do not redraw a known component instance by hand.",
        "keywords": ["insert block", "place block", "block reference", "插入块", "图块参照"],
    },
    {
        "category": "Blocks",
        "tool": "insert_minsert_block",
        "use": "Insert a block as a rectangular MInsert block array entity.",
        "avoid": "Do not compose insert_block plus array_rectangular when a single MInsert entity is intended.",
        "keywords": [
            "minsert",
            "m insert",
            "block array",
            "rectangular block array",
            "insert_minsert_block",
            "MInsert",
            "图块阵列",
            "矩形图块阵列",
        ],
    },
    {
        "category": "Hatch and fill",
        "tool": "add_hatch",
        "use": "Create hatch/fill, then add boundaries with hatch_add_boundary.",
        "avoid": "Do not imitate fill with dense parallel lines.",
        "keywords": ["hatch", "fill", "section fill", "material fill", "填充", "剖面线", "图案"],
    },
    {
        "category": "Dimensions",
        "tool": "add_qdim",
        "use": "Create multiple related dimensions quickly from entity handles.",
        "avoid": "Do not build dimension chains from text and lines.",
        "keywords": [
            "qdim",
            "quick dimension",
            "batch dimension",
            "dimension",
            "dimensions",
            "dimension chain",
            "快速标注",
            "批量标注",
            "尺寸链",
        ],
    },
    {
        "category": "Dimensions",
        "tool": "add_linear_dimension",
        "use": "Create an associative linear/aligned distance dimension.",
        "avoid": "Do not write measured distances as draw_text.",
        "keywords": [
            "linear dimension",
            "distance dimension",
            "length dimension",
            "dimension",
            "dimensions",
            "尺寸",
            "线性标注",
            "长度标注",
        ],
    },
    {
        "category": "Dimensions",
        "tool": "add_radial_dimension",
        "use": "Create a radius dimension for circles/arcs.",
        "avoid": "Do not annotate radius as plain text.",
        "keywords": ["radius dimension", "radial dimension", "半径标注", "R标注"],
    },
    {
        "category": "Dimensions",
        "tool": "add_diametric_dimension",
        "use": "Create a diameter dimension for circles/arcs.",
        "avoid": "Do not annotate diameter as plain text.",
        "keywords": ["diameter dimension", "diametric dimension", "直径标注", "直径"],
    },
    {
        "category": "Annotation",
        "tool": "add_mleader",
        "use": "Create a modern callout leader with text.",
        "avoid": "Do not draw arrow lines and separate text manually for normal callouts.",
        "keywords": ["leader", "callout", "note arrow", "mleader", "引线", "多重引线", "标注说明"],
    },
    {
        "category": "Annotation",
        "tool": "add_table",
        "use": "Create a CAD table for schedules, BOMs, part lists, or notes.",
        "avoid": "Do not build tables from many lines and text entities.",
        "keywords": ["table", "schedule", "bom", "parts list", "表格", "材料表", "明细表"],
    },
    {
        "category": "3D solids",
        "tool": "draw_box",
        "use": "Create a true 3D box solid.",
        "avoid": "Do not draw a 3D box as a wireframe of lines.",
        "keywords": ["3d box", "cuboid", "solid box", "盒子", "长方体", "立方体"],
    },
    {
        "category": "3D solids",
        "tool": "draw_cylinder",
        "use": "Create a true 3D cylinder solid.",
        "avoid": "Do not draw cylinders as circles plus lines.",
        "keywords": ["cylinder", "hole cutter", "柱体", "圆柱"],
    },
    {
        "category": "3D solids",
        "tool": "add_region",
        "use": "Convert closed 2D curves into a region before extrusion or revolve.",
        "avoid": "Do not extrude loose open curves.",
        "keywords": ["region", "closed profile", "profile", "面域", "轮廓"],
    },
    {
        "category": "3D solids",
        "tool": "extrude_region",
        "use": "Create a 3D solid by extruding a region.",
        "avoid": "Do not model extrusions as wireframes.",
        "keywords": ["extrude", "extrusion", "拉伸", "挤出"],
    },
    {
        "category": "3D solids",
        "tool": "revolve_region",
        "use": "Create a revolved solid from a region and axis.",
        "avoid": "Do not approximate revolved solids with meshes unless required.",
        "keywords": ["revolve", "lathe", "shaft", "vase", "旋转面域", "回转体", "回转"],
    },
    {
        "category": "3D solids",
        "tool": "solid_boolean",
        "use": "Union, subtract, or intersect 3D solids.",
        "avoid": "Do not manually redraw cut or merged solids.",
        "keywords": ["boolean", "subtract", "union", "intersect", "cut hole", "布尔", "差集", "并集", "交集", "开孔"],
    },
    {
        "category": "Query",
        "tool": "scan_all_entities",
        "use": "Scan an existing drawing into SQLite before analysis or edits. Default scans are lightweight but still derive topology summaries; use topology_detail='full' for primitive/relation topology.",
        "avoid": "Do not edit an unknown existing drawing without surveying handles first.",
        "keywords": ["scan", "survey", "inspect drawing", "existing drawing", "扫描", "识别", "现有图纸"],
    },
    {
        "category": "Query",
        "tool": "execute_query",
        "use": "Run read-only SQL over scanned CAD metadata to filter, count, and analyze entities.",
        "avoid": "Do not manually inspect many entities when SQL can filter them; do not use it for writes.",
        "keywords": ["sql", "query", "filter", "count", "statistics", "查询", "统计", "筛选"],
    },
    {
        "category": "Query",
        "tool": "get_topology_summary",
        "use": "Inspect derived point/line/curve/surface/solid counts for scanned entities.",
        "avoid": "Do not parse geometry JSON manually when topology summaries answer the relationship question.",
        "keywords": ["topology", "point", "line", "surface", "face", "点", "线", "面", "拓扑", "关系"],
    },
    {
        "category": "Query",
        "tool": "get_entity_topology",
        "use": "Inspect one entity's derived primitives and relations such as starts_at, ends_at, bounded_by.",
        "avoid": "Do not infer endpoints or boundaries from raw JSON when this tool can return them directly.",
        "keywords": ["topology", "entity topology", "relations", "bounded", "端点", "边界", "关系"],
    },
    {
        "category": "Vision verification",
        "tool": "export_view_image",
        "use": "Export the current AutoCAD view as a model-facing review image artifact without modifying the DWG.",
        "avoid": "Do not rely only on database scans when a vision-capable model needs to verify the visible drawing state.",
        "keywords": [
            "vision",
            "visual check",
            "image export",
            "view image",
            "screenshot",
            "verify drawing",
            "export image",
            "visual",
            "review",
        ],
    },
    {
        "category": "Spatial annotations",
        "tool": "add_spatial_annotation",
        "use": "Add a hidden SQLite-only label for an entity, primitive, point, bbox, area, view, or group.",
        "avoid": "Do not draw helper labels, create hidden layers, or write XData when the mark is only for model reasoning.",
        "keywords": [
            "annotate",
            "mark",
            "空间标记",
            "spatial mark",
            "label entity",
            "pointer",
            "private label",
            "hidden mark",
            "mark part",
        ],
    },
    {
        "category": "Spatial annotations",
        "tool": "list_spatial_annotations",
        "use": "Retrieve hidden SQLite-only labels that help the model remember drawing parts and spatial intent.",
        "avoid": "Do not rescan or visually inspect when the needed model-private mark is already stored.",
        "keywords": ["list annotations", "spatial marks", "private labels", "pointers", "model context"],
    },
    {
        "category": "Spatial annotations",
        "tool": "clear_spatial_annotations",
        "use": "Remove hidden SQLite-only labels without touching the AutoCAD drawing.",
        "avoid": "Do not erase DWG geometry when only model-private context should be cleared.",
        "keywords": ["clear annotations", "delete marks", "remove labels", "spatial marks"],
    },
    {
        "category": "System",
        "tool": "check_runtime_environment",
        "use": "Run a preflight that reports required Python, Windows, AutoCAD COM, workspace, and visual review capabilities.",
        "avoid": "Do not start live CAD edits when required preflight checks are failing.",
        "keywords": ["preflight", "doctor", "environment", "runtime", "dependencies", "autocad com", "install check"],
    },
    {
        "category": "System",
        "tool": "send_command",
        "use": "Raw AutoCAD command only when no dedicated MCP tool fits.",
        "avoid": "Do not use send_command for normal drawing/editing/dimensioning covered by named tools.",
        "keywords": ["raw command", "autocad command", "send command", "命令行", "原生命令"],
    },
]

_CURATED_BY_NAME = {entry["tool"]: entry for entry in CURATED_ROUTES}


def _score_keywords(intent: str, keywords: List[str]) -> int:
    query = intent.lower()
    score = 0
    for keyword in keywords:
        kw = keyword.lower()
        if kw and kw in query:
            score += 6
    return score


def _recommended_workflow_playbooks(intent: str) -> List[Dict[str, Any]]:
    scored = [(_score_keywords(intent, playbook["keywords"]), playbook) for playbook in WORKFLOW_PLAYBOOKS]
    matches = [
        playbook for score, playbook in sorted(scored, key=lambda item: (-item[0], item[1]["name"])) if score > 0
    ]
    query = intent.lower()
    words = set(query.replace("_", " ").replace("-", " ").replace(",", " ").split())
    asks_understanding = (
        bool({"understand", "inspect", "analyze"} & words)
        or "review existing" in query
        or "理解" in query
        or "分析" in query
    )
    asks_creation = (
        bool({"draw", "create", "generate"} & words)
        or "from spec" in query
        or "from specification" in query
        or "绘制" in query
        or "生成" in query
        or "画一个" in query
        or "创建" in query
    )
    asks_repair = bool({"repair", "fix"} & words) or "修复" in query
    asks_image_trace = (
        "image to cad" in query
        or "image-to-cad" in query
        or "trace image" in query
        or "draw from image" in query
        or "copy drawing" in query
        or "抄图" in query
        or "图片转cad" in query
        or "一张图片" in query
    )
    if asks_image_trace:
        image_matches = [
            playbook for playbook in matches if playbook["name"] == "Copy mechanical drawing from one image"
        ]
        if image_matches:
            return image_matches
    if asks_repair and not asks_creation:
        repair_matches = [playbook for playbook in matches if playbook["name"] == "Validation-led repair"]
        if repair_matches:
            return repair_matches
    if asks_understanding and not asks_creation:
        understanding_matches = [
            playbook
            for playbook in matches
            if playbook["name"]
            in {
                "Existing or complex drawing understanding",
                "VLM visual review and grounding",
            }
        ]
        if understanding_matches:
            return understanding_matches
    if asks_creation and not asks_understanding:
        creation_matches = [
            playbook for playbook in matches if playbook["name"] == "New complex drawing from specification"
        ]
        if creation_matches:
            return creation_matches
    return matches


_TOOLS_IN_TEXT = re.compile(r"(?<![a-z0-9_])[a-z][a-z0-9_]*")
_CJK_PHRASE = re.compile(r"[\u3400-\u9fff]{2,}")
_WORDS = re.compile(r"[a-z0-9]+")
_GENERIC_WORDS = frozenset("a an by is the in for to of it on at my and with please autocad cad dwg this that".split())
_EXPLICIT_ONLY = {"restart_mcp", "send_command", "set_drawing_password", "erase_selection_entities"}
_STATES = {"new", "unscanned", "scanned", "stale", "partial"}
_STATE_TOOLS = {
    "new": ("create_new_drawing", "draw_rectangle", "validate_cad_plan"),
    "unscanned": ("scan_all_entities", "get_document_info"),
    "partial": ("scan_all_entities", "build_drawing_ir"),
    "stale": ("scan_all_entities", "get_current_selection"),
    "scanned": ("build_drawing_ir", "summarize_drawing", "validate_geometry"),
}


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"[-_/，。、,;:!?？]+", " ", text)
    text = re.sub(r"\b(?:a|an|the|please|my|this|that)\b", " ", text)
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"(?<=[\u3400-\u9fff]) | (?=[\u3400-\u9fff])", "", text)
    return re.sub(
        r"一个|一条|一张|一下|帮我|给我|请把|绘制|画出", lambda m: "画" if m[0] in {"绘制", "画出"} else "", text
    ).strip()


def _phrase(query: str, phrase: str) -> bool:
    if not phrase or phrase not in query:
        return False
    if _CJK_PHRASE.search(phrase):
        return True
    return re.search(r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])", query) is not None


def _avoid_hint(name: str, hints) -> str:
    if hints.read_only_hint:
        return "Check the active drawing and scan coverage before relying on cached data."
    if hints.destructive_hint:
        return "Confirm the target and scope first. Inspect the result before any retry."
    if name.startswith(("add_", "draw_", "insert_")):
        return "Check drawing units and layer. Keep any returned native handles for later edits."
    return "Verify the active document and arguments before changing CAD state."


def _route_score(entry: dict, query: str, words: set[str], state: str) -> int:
    name = entry["tool"]
    if query == entry["phrase"]:
        return 1000
    if _phrase(query, entry["phrase"]):
        return 600 + len(entry["phrase"])
    if name == "compile_cad_workflow":
        action = design_intent(query)
        if action == "other":
            return 0
        if action:
            return 500
    matched = [keyword for keyword in entry["terms"] if _phrase(query, keyword)]
    if name in _EXPLICIT_ONLY and not matched:
        return 0
    score = 0
    if matched:
        longest = max(len(term) for term in matched)
        score = 60 + min(longest, 32) * 4 + min(len(matched), 4) * 3
        if query in matched:
            score += 100
    if words:
        shared = entry["words"] & words
        if shared and (
            len(shared) > 1 or shared - {"draw", "add", "get", "set", "entity", "drawing", "create", "tool"}
        ):
            score += 9 * len(shared)
        if not score and not entry["destructive"] and len(words & entry["description_words"]) >= 3:
            score = len(words & entry["description_words"])
    if score and name in _STATE_TOOLS[state]:
        score += 3
    return score


class ToolRouter:
    """An index derived from enabled tools, with explicit workflow and synonym overrides."""

    def __init__(self):
        self.routes: dict[str, dict] = {}
        self.disabled: set[str] = set()

    def disable(self, name: str) -> None:
        self.disabled.add(name)
        self.routes.pop(name, None)

    def register(self, name: str, description: str, hints, doc: str) -> None:
        self.disabled.discard(name)
        curated = _CURATED_BY_NAME.get(name, {})
        keywords = list(curated.get("keywords", []))
        keywords.extend(ALIASES.get(name, "").split("|"))
        # Index the action in Chinese documentation, excluding explanatory examples.
        first = next((line for line in doc.splitlines() if _CJK_PHRASE.search(line)), "")
        first = first.split("（", 1)[0].split("。", 1)[0]
        keywords.extend(kw for kw in _CJK_PHRASE.findall(first) if 4 <= len(kw) <= 18)
        phrase = _normalize(name)
        self.routes[name] = {
            "tool": name,
            "read_only": bool(hints.read_only_hint),
            "destructive": bool(hints.destructive_hint),
            "category": tool_category(name),
            "use": curated.get("use", description),
            "avoid": curated.get("avoid", _avoid_hint(name, hints)),
            "keywords": list(dict.fromkeys([name, phrase, *filter(None, keywords)])),
            "terms": tuple(dict.fromkeys(_normalize(k) for k in keywords if len(k) > 1)),
            "phrase": phrase,
            "words": frozenset(_WORDS.findall(phrase)) - _GENERIC_WORDS,
            "description_words": frozenset(_WORDS.findall(description.lower())) - _GENERIC_WORDS,
        }

    def available(self, names: list[str]) -> list[str]:
        return [name for name in names if name.partition("(")[0] in self.routes]

    def visible(self, text: str) -> bool:
        return not self.disabled or self.disabled.isdisjoint(_TOOLS_IN_TEXT.findall(text.casefold()))

    def rank(self, intent: str, state: str) -> list[str]:
        if state not in _STATES:
            raise ValueError(f"Unknown drawing_state. Choose auto or one of {', '.join(sorted(_STATES))}.")
        raw = intent.strip().casefold()
        query = _normalize(intent)
        words = set(_WORDS.findall(query)) - _GENERIC_WORDS
        if raw in self.disabled or raw.replace(" ", "_") in self.disabled:
            return []
        if raw in self.routes:
            return [raw]
        if query in {"从哪里开始", "下一步", "开始处理图纸", "where to start", "next step"}:
            return [name for name in _STATE_TOOLS[state] if name in self.routes]
        scores = {
            name: score
            for name, entry in self.routes.items()
            if (score := _route_score(entry, query, words, state)) > 0
        }
        # Removing a selection set must never fall back to erasing geometry,
        # including when the current tool profile hides selection management.
        if re.search(r"(?:删除|移除|清空)(?:指定|该|这个|当前)?选(?:择)?集|\b(?:delete|remove|clear|empty) (?:named )?selection set\b", query):
            for erase in ("delete_entity", "delete_entities"):
                scores.pop(erase, None)
        # A single delete is also valid input for the batch API in the compact profile.
        if (
            "delete_entity" not in self.routes
            and "delete_entities" in self.routes
            and ("删除实体" in query or "删除对象" in query or "delete entity" in query)
        ):
            scores["delete_entities"] = 500
        return sorted(scores, key=lambda name: (-scores[name], name))

    def help(self, tool_name: str | None) -> str:
        if not tool_name:
            return "\n".join([f"Registered CAD tools: {len(self.routes)}", *sorted(self.routes)])
        entry = self.routes.get(tool_name.strip())
        if not entry:
            return (
                "Tool is not registered. Call get_tool_help() to list enabled tools."
                if "get_tool_help" in self.routes
                else "Tool is not registered."
            )
        lines = [f"Tool: {entry['tool']}", f"Category: {entry['category']}"]
        for label, key in (("Use when", "use"), ("Avoid", "avoid")):
            if self.visible(entry[key]):
                lines.append(f"{label}: {entry[key]}")
        lines.append(f"Keywords: {', '.join(k for k in entry['keywords'] if self.visible(k))}")
        return "\n".join(lines)

    def recommend(
        self,
        intent: str,
        max_results: int,
        state: str,
        *,
        scan: dict | None = None,
        issue_count: Callable[[], int | None] | None = None,
    ) -> OperationText:
        intent = (intent or "").strip()
        limit = max(1, min(int(max_results), 20))
        names = self.rank(intent, state)[:limit] if intent else []
        hidden = not self.visible(intent) or intent.casefold().replace(" ", "_") in self.disabled
        route = next_route(names, intent, state, self.routes, scan=scan, issue_count=issue_count, disabled=hidden)
        if not intent:
            return OperationText("Provide a short CAD task in Chinese or English.", route=route)
        header = "Recommended CAD MCP tools" if hidden else f"Recommended CAD MCP tools for: {intent}"
        lines = [header, f"Drawing state: {state}"]
        playbooks = _recommended_workflow_playbooks(intent)[:2]
        if playbooks:
            lines.extend(["", "Workflow route:"])
            for playbook in playbooks:
                lines.append(f"- {playbook['name']}")
                lines.extend(f"  -> {step}" for step in playbook["steps"] if self.visible(step))
                lines.extend(f"  Fidelity: {guard}" for guard in playbook["fidelity"] if self.visible(guard))
        lines.extend(["", "Tool matches:"])
        if not names:
            lines.append(
                "No direct match in this profile. Check get_tool_help for available operations."
                if "get_tool_help" in self.routes
                else "No direct match in this profile."
            )
        for idx, name in enumerate(names, 1):
            entry = self.routes[name]
            lines.append(f"{idx}. {name} [{entry['category']}]")
            if self.visible(entry["use"]):
                lines.append(f"   Use: {entry['use']}")
            if self.visible(entry["avoid"]):
                lines.append(f"   Avoid: {entry['avoid']}")
        guards = {
            "new": "Check units and layer names before drawing. Dry-run multi-step plans first.",
            "unscanned": "For an existing drawing use scan_all_entities before relying on cached data.",
            "partial": "Only resume a contiguous replacement with its scan_id, offset=next_offset and original options.",
            "stale": "The drawing changed. Refresh scan_all_entities before validating or repairing.",
            "scanned": "Use build_drawing_ir pages for inspection. Refresh after any external edits.",
        }
        if route["stage"] == "blocked":
            lines.append("A required capability is unavailable in this profile.")
        elif self.visible(guards[state]):
            lines.extend(["", "Workflow guards:", "- " + guards[state]])
        if action := route["next_action"]:
            lines.append(f"- Suggested next tool: {action['tool']} ({route['stage']}).")
        lines.append("- Keep native handles. Check the active drawing before writes.")
        return OperationText("\n".join(lines), route=route)
