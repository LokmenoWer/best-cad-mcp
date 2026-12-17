"""Generate an A4 mechanical-detail showcase exclusively through best-cad-mcp.

This module is an MCP client, not an AutoCAD COM shortcut. All drawing changes
use validated, dry-run CADPlans; PDF and visual evidence come from AutoCAD.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import json
import os
import re
import shutil
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from src.console import configure_utf8_stdio  # noqa: E402

configure_utf8_stdio()

DEMO_DIR = Path(__file__).resolve().parent
PROMPT_PATH = DEMO_DIR / "prompt.md"
PLAN_PATH = DEMO_DIR / "cadplans.json"
REPORT_PATH = DEMO_DIR / "verification-report.json"
DWG_PATH = DEMO_DIR / "a4-flanged-hub-detail-local-showcase.dwg"
DXF_PATH = DEMO_DIR / "a4-flanged-hub-detail.DXF"
PDF_PATH = DEMO_DIR / "a4-flanged-hub-detail-showcase.pdf"
WMF_PATH = DEMO_DIR / "a4-flanged-hub-detail.wmf"
DOCS_IMAGE_DIR = ROOT / "docs" / "images"
CLEAN_IMAGE_PATH = DOCS_IMAGE_DIR / "a4-flanged-hub-detail.png"
OVERLAY_IMAGE_PATH = DOCS_IMAGE_DIR / "a4-flanged-hub-detail-overlay.png"

FAILURE_RE = re.compile(
    r"(^\s*ERROR\b|\bfailed\b|\bfailure\b|returned\s+false|失败|unknown tool|"
    r"no drawing|unable to connect|refused)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SheetSpec:
    """Current request's paper setup; model units remain independently mm."""

    size: str = "A4"
    orientation: str = "landscape"
    width_mm: float = 297.0
    height_mm: float = 210.0
    margin_left_mm: float = 20.0
    margin_right_mm: float = 10.0
    margin_bottom_mm: float = 10.0
    margin_top_mm: float = 10.0
    title_block_width_mm: float = 130.0
    title_block_height_mm: float = 35.0

    @property
    def frame_right_mm(self) -> float:
        return self.width_mm - self.margin_right_mm

    @property
    def frame_top_mm(self) -> float:
        return self.height_mm - self.margin_top_mm

    @property
    def title_left_mm(self) -> float:
        return self.frame_right_mm - self.title_block_width_mm

    @property
    def title_top_mm(self) -> float:
        return self.margin_bottom_mm + self.title_block_height_mm

    def validate(self) -> None:
        values = (
            self.width_mm,
            self.height_mm,
            self.margin_left_mm,
            self.margin_right_mm,
            self.margin_bottom_mm,
            self.margin_top_mm,
            self.title_block_width_mm,
            self.title_block_height_mm,
        )
        if not all(isinstance(value, (int, float)) and value > 0 for value in values):
            raise ValueError("Sheet dimensions and margins must be positive numbers.")
        if self.size != "A4" or self.orientation != "landscape":
            raise ValueError("This reproducible demo intentionally selects A4 landscape.")
        if (self.width_mm, self.height_mm) != (297.0, 210.0):
            raise ValueError("A4 landscape must be 297 x 210 mm.")
        if self.frame_right_mm <= self.margin_left_mm or self.frame_top_mm <= self.margin_bottom_mm:
            raise ValueError("Margins leave no usable frame.")
        if self.title_left_mm <= self.margin_left_mm or self.title_top_mm >= self.frame_top_mm:
            raise ValueError("Title block does not fit inside the frame.")


SHEET = SheetSpec()


def _step(
    step_id: str,
    op: str,
    args: dict[str, Any],
    *,
    save_as: str | None = None,
    depends_on: list[str] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "step_id": step_id,
        "op": op,
        "args": args,
        "writes": True,
        "depends_on": depends_on or [],
    }
    if save_as:
        variable = save_as if save_as.startswith("$") else f"${save_as}"
        item["save_as"] = variable
        item["postconditions"] = [{"type": "exists", "target": variable}]
    return item


def _plan(
    plan_id: str,
    description: str,
    steps: list[dict[str, Any]],
    *,
    variables: dict[str, Any] | None = None,
    constraints: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "plan_id": plan_id,
        "description": description,
        "units": "mm",
        "risk_level": "medium",
        "requires_confirmation": True,
        "variables": variables or {},
        "steps": steps,
        "constraints": constraints or [],
    }


def _split_plan(plan: dict[str, Any], max_steps: int = 8) -> list[dict[str, Any]]:
    """Split a semantic phase into bounded transactions without stale handles."""
    source_steps = list(plan["steps"])
    if len(source_steps) <= max_steps:
        return [copy.deepcopy(plan)]
    parts: list[dict[str, Any]] = []
    for offset in range(0, len(source_steps), max_steps):
        chunk = copy.deepcopy(source_steps[offset:offset + max_steps])
        chunk_ids = {str(step["step_id"]) for step in chunk}
        for item in chunk:
            item["depends_on"] = [
                dependency for dependency in item.get("depends_on", [])
                if str(dependency) in chunk_ids
            ]
        parts.append(_plan(
            f"{plan['plan_id']}-batch-{len(parts) + 1:02d}",
            f"{plan['description']} (batch {len(parts) + 1})",
            chunk,
            variables=copy.deepcopy(plan.get("variables") or {}),
            constraints=copy.deepcopy(plan.get("constraints") or []),
        ))
    return parts


def build_sheet_plan(sheet: SheetSpec = SHEET) -> dict[str, Any]:
    sheet.validate()
    variables = {
        "sheet_width": sheet.width_mm,
        "sheet_height": sheet.height_mm,
        "frame_left": sheet.margin_left_mm,
        "frame_bottom": sheet.margin_bottom_mm,
        "frame_right": sheet.frame_right_mm,
        "frame_top": sheet.frame_top_mm,
        "title_left": sheet.title_left_mm,
        "title_top": sheet.title_top_mm,
    }
    layer_specs = [
        ("A4-BORDER", 7, "Continuous"),
        ("A4-OBJECT", 7, "Continuous"),
        ("A4-CENTER", 4, "CENTER"),
        ("A4-HATCH", 8, "Continuous"),
        ("A4-DIM", 7, "Continuous"),
        ("A4-TEXT", 7, "Continuous"),
        ("A4-NOTE", 5, "Continuous"),
    ]
    steps = [
        _step(f"layer_{index:02d}", "create_layer", {
            "name": name, "color": color, "linetype": linetype,
        })
        for index, (name, color, linetype) in enumerate(layer_specs, 1)
    ]
    steps.extend([
        _step("outer_sheet", "draw_rectangle", {
            "x1": 0.0, "y1": 0.0,
            "x2": "$sheet_width", "y2": "$sheet_height", "layer": "A4-BORDER",
        }, save_as="outer_sheet"),
        _step("inner_frame", "draw_rectangle", {
            "x1": "$frame_left", "y1": "$frame_bottom",
            "x2": "$frame_right", "y2": "$frame_top", "layer": "A4-BORDER",
        }, save_as="inner_frame"),
        _step("title_block", "draw_rectangle", {
            "x1": "$title_left", "y1": "$frame_bottom",
            "x2": "$frame_right", "y2": "$title_top", "layer": "A4-BORDER",
        }, save_as="title_block"),
        _step("title_rule_upper", "draw_line", {
            "start_x": "$title_left", "start_y": 38.0,
            "end_x": "$frame_right", "end_y": 38.0, "layer": "A4-BORDER",
        }),
        _step("title_rule_middle", "draw_line", {
            "start_x": "$title_left", "start_y": 28.0,
            "end_x": "$frame_right", "end_y": 28.0, "layer": "A4-BORDER",
        }),
        _step("title_rule_lower", "draw_line", {
            "start_x": "$title_left", "start_y": 19.0,
            "end_x": "$frame_right", "end_y": 19.0, "layer": "A4-BORDER",
        }),
        _step("sheet_title", "draw_text", {
            "text": "FLANGED HUB - A4 DETAIL", "insert_x": 162.0,
            "insert_y": 40.0, "height": 3.2, "layer": "A4-TEXT",
        }, save_as="sheet_title"),
        _step("title_number", "draw_text", {
            "text": "DWG: BCM-A4-001", "insert_x": 162.0,
            "insert_y": 31.0, "height": 2.5, "layer": "A4-TEXT",
        }),
        _step("title_demo", "draw_text", {
            "text": "DEMO - NOT FOR MANUFACTURE", "insert_x": 162.0,
            "insert_y": 22.0, "height": 2.3, "layer": "A4-NOTE",
        }),
        _step("title_units", "draw_text", {
            "text": "UNITS: mm  |  SCALE 1:1", "insert_x": 162.0,
            "insert_y": 13.0, "height": 2.3, "layer": "A4-TEXT",
        }),
        _step("title_revision", "draw_text", {
            "text": "REV A  |  THIRD ANGLE", "insert_x": 238.0,
            "insert_y": 31.0, "height": 2.2, "layer": "A4-TEXT",
        }),
    ])
    return _plan(
        "a4-sheet-v1",
        "Create the resolved A4 landscape frame and derived title block.",
        steps,
        variables=variables,
    )


def build_front_plan() -> dict[str, Any]:
    cx, cy = 70.0, 125.0
    steps = [
        _step("front_outer", "draw_circle", {
            "center_x": cx, "center_y": cy, "radius": 40.0, "layer": "A4-OBJECT",
        }, save_as="front_outer"),
        _step("front_shoulder", "draw_circle", {
            "center_x": cx, "center_y": cy, "radius": 30.0, "layer": "A4-OBJECT",
        }),
        _step("front_bore", "draw_circle", {
            "center_x": cx, "center_y": cy, "radius": 15.0, "layer": "A4-OBJECT",
        }, save_as="front_bore"),
    ]
    for index, (dx, dy) in enumerate(((-24, -24), (-24, 24), (24, -24), (24, 24)), 1):
        steps.append(_step(f"front_hole_{index}", "draw_circle", {
            "center_x": cx + dx, "center_y": cy + dy, "radius": 4.0,
            "layer": "A4-OBJECT",
        }))
    steps.extend([
        _step("front_axis_h", "draw_line", {
            "start_x": 22.0, "start_y": cy, "end_x": 118.0, "end_y": cy,
            "layer": "A4-CENTER",
        }),
        _step("front_axis_v", "draw_line", {
            "start_x": cx, "start_y": 77.0, "end_x": cx, "end_y": 173.0,
            "layer": "A4-CENTER",
        }),
    ])
    return _plan(
        "a4-front-v1",
        "Draw the true-size flanged-hub front view and four-hole pattern.",
        steps,
        constraints=[
            {"type": "concentric", "handles": ["$front_outer", "$front_bore"]},
            {"type": "symmetric", "description": "Four holes are symmetric about both front-view axes."},
        ],
    )


def build_section_plan() -> dict[str, Any]:
    upper = [150, 165, 162, 165, 162, 150, 220, 150, 220, 135, 150, 135]
    lower = [150, 85, 162, 85, 162, 100, 220, 100, 220, 115, 150, 115]
    steps = [
        _step("section_upper", "draw_polyline", {
            "points": upper, "closed": True, "layer": "A4-OBJECT",
        }, save_as="section_upper"),
        _step("section_lower", "draw_polyline", {
            "points": lower, "closed": True, "layer": "A4-OBJECT",
        }, save_as="section_lower"),
        _step("hatch_upper", "add_hatch", {
            "pattern_name": "ANSI31", "associativity": True, "layer": "A4-HATCH",
        }, save_as="hatch_upper", depends_on=["section_upper"]),
        _step("hatch_upper_boundary", "hatch_add_boundary", {
            "handle": "$hatch_upper", "boundary_handles": ["$section_upper"],
        }, depends_on=["hatch_upper"]),
        _step("hatch_lower", "add_hatch", {
            "pattern_name": "ANSI31", "associativity": True, "layer": "A4-HATCH",
        }, save_as="hatch_lower", depends_on=["section_lower"]),
        _step("hatch_lower_boundary", "hatch_add_boundary", {
            "handle": "$hatch_lower", "boundary_handles": ["$section_lower"],
        }, depends_on=["hatch_lower"]),
        _step("section_axis", "draw_line", {
            "start_x": 142.0, "start_y": 125.0, "end_x": 228.0, "end_y": 125.0,
            "layer": "A4-CENTER",
        }),
    ]
    return _plan(
        "a4-section-v1",
        "Draw and hatch the aligned longitudinal section around the through bore.",
        steps,
    )


def build_annotation_plan() -> dict[str, Any]:
    diagonal = 40.0 / (2.0 ** 0.5)
    steps = [
        _step("dim_outer_diameter", "add_diametric_dimension", {
            "chord1_x": 70.0 - diagonal, "chord1_y": 125.0 + diagonal,
            "chord2_x": 70.0 + diagonal, "chord2_y": 125.0 - diagonal,
            "leader_length": 8.0, "layer": "A4-DIM",
        }, save_as="dim_outer_diameter"),
        _step("dim_outer_text", "set_dimension_text_override", {
            "handle": "$dim_outer_diameter", "text": "DIA 80",
        }, depends_on=["dim_outer_diameter"]),
        _step("dim_bore_diameter", "add_diametric_dimension", {
            "chord1_x": 55.0, "chord1_y": 125.0,
            "chord2_x": 85.0, "chord2_y": 125.0,
            "leader_length": 5.0, "layer": "A4-DIM",
        }, save_as="dim_bore_diameter"),
        _step("dim_bore_text", "set_dimension_text_override", {
            "handle": "$dim_bore_diameter", "text": "DIA 30",
        }, depends_on=["dim_bore_diameter"]),
        _step("dim_overall_length", "add_linear_dimension", {
            "x1": 150.0, "y1": 85.0, "x2": 220.0, "y2": 85.0,
            "text_x": 185.0, "text_y": 67.0, "layer": "A4-DIM",
        }, save_as="dim_overall_length"),
        _step("flange_callout", "add_mleader", {
            "text": "FLANGE THK 12",
            "points": [[156.0, 160.0, 0.0], [225.0, 185.0, 0.0]],
            "layer": "A4-DIM",
        }, save_as="flange_callout"),
        _step("hole_callout", "add_mleader", {
            "text": "4x DIA 8 THRU",
            "points": [[96.8, 151.8, 0.0], [125.0, 180.0, 0.0]],
            "layer": "A4-DIM",
        }, save_as="hole_callout"),
        _step("front_label", "draw_text", {
            "text": "FRONT VIEW", "insert_x": 54.0, "insert_y": 75.0,
            "height": 3.0, "layer": "A4-TEXT",
        }),
        _step("section_label", "draw_text", {
            "text": "SECTION A-A", "insert_x": 166.0, "insert_y": 75.0,
            "height": 3.0, "layer": "A4-TEXT",
        }),
        _step("notes_heading", "draw_text", {
            "text": "TECHNICAL NOTES", "insert_x": 25.0, "insert_y": 57.0,
            "height": 3.0, "layer": "A4-TEXT",
        }),
        _step("notes_body", "draw_mtext", {
            "text": "1. DEMO - NOT FOR MANUFACTURE.\\P2. BREAK SHARP EDGES.\\P3. VERIFY BORE ALIGNMENT BEFORE ASSEMBLY.",
            "insert_x": 25.0, "insert_y": 51.0, "width": 125.0,
            "height": 2.5, "layer": "A4-TEXT",
        }),
        _step("sheet_capability", "draw_text", {
            "text": "A4 LANDSCAPE / TRUE-SIZE MODEL / VALIDATED CADPLAN",
            "insert_x": 25.0, "insert_y": 190.0, "height": 3.0,
            "layer": "A4-NOTE",
        }),
    ]
    return _plan(
        "a4-annotations-v1",
        "Add real dimensions, leaders, view labels, and technical notes.",
        steps,
    )


def build_plans() -> list[dict[str, Any]]:
    return [build_sheet_plan(), build_front_plan(), build_section_plan(), build_annotation_plan()]


def _unwrap(result: Any) -> Any:
    structured = getattr(result, "structured_content", None) or {}
    if isinstance(structured, dict) and structured:
        payload = structured.get("result", structured)
    else:
        texts = [
            block.text for block in getattr(result, "content", [])
            if getattr(block, "type", None) == "text"
        ]
        payload = "\n".join(texts)
    if isinstance(payload, str):
        try:
            return json.loads(payload)
        except json.JSONDecodeError:
            return payload
    return payload


async def _call(
    client: Client,
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    allow_text_failure: bool = False,
) -> Any:
    print(f"MCP -> {name}", flush=True)
    result = await client.call_tool(name, arguments or {})
    payload = _unwrap(result)
    if getattr(result, "is_error", False):
        raise RuntimeError(f"{name} returned an MCP error: {payload}")
    if isinstance(payload, dict) and (
        payload.get("ok") is False or payload.get("success") is False
    ):
        raise RuntimeError(f"{name} failed: {payload}")
    if isinstance(payload, str) and not allow_text_failure and FAILURE_RE.search(payload):
        raise RuntimeError(f"{name} failed: {payload}")
    return payload


def _execution_state(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    state = (payload.get("data") or {}).get("state") or {}
    return dict(state) if isinstance(state, dict) else {}


async def _run_plan(
    client: Client,
    plan: dict[str, Any],
) -> tuple[Any, dict[str, Any]]:
    failures: list[str] = []
    for attempt in range(1, 3):
        validation = await _call(client, "validate_cad_plan", {"plan": plan})
        dry_run = await _call(client, "dry_run_cad_plan", {"plan": plan})
        try:
            execution = await _call(client, "execute_cad_plan", {
                "plan": plan,
                "allow_modify": True,
                "transactional": True,
                "rollback_on_error": True,
                "validate_after_plan": False,
                "rescan_after_plan": False,
                "export_view_after_plan": False,
            })
            return execution, {
                "plan_id": plan["plan_id"],
                "step_count": len(plan["steps"]),
                "validation_ok": validation.get("ok") is True,
                "dry_run_ok": dry_run.get("ok") is True,
                "execution_ok": execution.get("ok") is True,
                "state": _execution_state(execution),
                "attempt": attempt,
                "prior_failures": failures,
            }
        except RuntimeError as exc:
            message = str(exc)
            failures.append(message)
            transient = "-2147418111" in message or "拒绝接收呼叫" in message
            rollback = "rollback_status" in message and "'ok': True" in message
            if attempt == 2 or not (transient and rollback):
                raise
            await asyncio.sleep(1.0)
            await _call(client, "is_autocad_idle", {}, allow_text_failure=True)
            await _call(client, "scan_all_entities", {
                "clear_db": True,
                "detail_level": "minimal",
                "topology_detail": "summary",
            })
    raise AssertionError("unreachable")


def _server_parameters() -> StdioServerParameters:
    env = dict(os.environ)
    env.update({
        "CAD_MCP_TOOL_PROFILE": "core",
        "CAD_MCP_TOOLS_INCLUDE": ",".join([
            "set_variable", "load_linetype", "set_document_properties",
            "get_active_space_info", "export_pdf", "export_dxf", "is_autocad_idle",
        ]),
        "CAD_MCP_WORKSPACE_ROOT": str(DEMO_DIR),
        "CAD_MCP_LOG_PATH": str(DEMO_DIR / "cad_mcp.log"),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    server_python = ROOT / ".venv" / "Scripts" / "python.exe"
    return StdioServerParameters(
        command=str(server_python if server_python.exists() else Path(sys.executable)),
        args=["-m", "src.server"],
        cwd=ROOT,
        env=env,
    )


def _pdf_metrics(path: Path) -> dict[str, Any]:
    """Read AutoCAD PDF MediaBox values without changing the deliverable."""
    data = path.read_bytes()
    boxes = re.findall(
        rb"/MediaBox\s*\[\s*([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s*\]",
        data,
    )
    page_count = len(re.findall(rb"/Type\s*/Page(?!s)\b", data))
    if not boxes:
        return {"page_count": page_count, "media_box_found": False}
    first = [float(value) for value in boxes[0]]
    width_pt = abs(first[2] - first[0])
    height_pt = abs(first[3] - first[1])
    return {
        "page_count": page_count,
        "media_box_found": True,
        "width_pt": width_pt,
        "height_pt": height_pt,
        "width_mm": width_pt * 25.4 / 72.0,
        "height_mm": height_pt * 25.4 / 72.0,
    }


def _scan_count(payload: Any) -> int | None:
    if isinstance(payload, dict):
        data = payload.get("data") or {}
        for key in ("entity_count", "scanned_count", "total_entities"):
            if isinstance(data.get(key), int):
                return data[key]
    match = re.search(r"Scanned\s+(\d+)/(\d+)\s+entities", str(payload))
    return int(match.group(1)) if match else None


def _validation_summary(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {"ok": False, "issue_count": None}
    report = (payload.get("data") or {}).get("validation_report") or {}
    return {
        "ok": payload.get("ok") is True,
        "passed": report.get("passed"),
        "issue_count": report.get("issue_count"),
        "score": report.get("score"),
        "issues": report.get("issues") or [],
    }


async def generate(*, force: bool) -> dict[str, Any]:
    outputs = [PLAN_PATH, REPORT_PATH, DWG_PATH, DXF_PATH, PDF_PATH, WMF_PATH, CLEAN_IMAGE_PATH]
    existing = [str(path) for path in outputs if path.exists()]
    if existing and not force:
        raise RuntimeError("Refusing to overwrite A4 demo outputs without --force:\n" + "\n".join(existing))
    DEMO_DIR.mkdir(parents=True, exist_ok=True)
    DOCS_IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    source_plans = build_plans()
    PLAN_PATH.write_text(json.dumps({
        "schema_version": "A4MechanicalDemoPlans/v1",
        "sheet_spec": asdict(SHEET),
        "plans": source_plans,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    report: dict[str, Any] = {
        "schema_version": "LiveCADDemoVerification/v1",
        "demo": "a4-flanged-hub-detail",
        "source_prompt": str(PROMPT_PATH.relative_to(ROOT)).replace("\\", "/"),
        "standard_basis": "generic mechanical drafting practice",
        "formal_compliance_claimed": False,
        "sheet_spec": asdict(SHEET),
        "phases": [],
        "exports": {},
    }
    async with Client(
        stdio_client(_server_parameters()),
        mode="2026-07-28",
        read_timeout_seconds=180,
    ) as client:
        prompt = await client.get_prompt("precise_draw_from_spec")
        prompt_text = prompt.messages[0].content.text
        if "Sheet And Layout Contract" not in prompt_text:
            raise RuntimeError("The active prompt lacks the adaptive sheet-layout contract.")
        report["mcp_protocol"] = client.protocol_version
        report["mcp_prompt"] = {
            "name": "precise_draw_from_spec",
            "sha256": hashlib.sha256(prompt_text.encode("utf-8")).hexdigest(),
            "sheet_contract_loaded": True,
        }
        report["preflight"] = await _call(client, "check_runtime_environment", {
            "check_autocad": True,
            "require_visual_export": True,
        })
        await _call(client, "create_new_drawing", {"template": "acadiso.dwt"})
        document = await _call(client, "get_document_info", {})
        if isinstance(document, dict) and document.get("error"):
            await _call(client, "create_new_drawing", {})
        for name, value in [
            ("INSUNITS", "4"), ("MEASUREMENT", "1"), ("LTSCALE", "1"),
            ("PSLTSCALE", "1"), ("DIMSCALE", "1"), ("DIMTXT", "2.5"),
            ("DIMASZ", "2.0"), ("TILEMODE", "1"),
        ]:
            await _call(client, "set_variable", {
                "variable_name": name, "value": value,
            }, allow_text_failure=True)
        await _call(client, "load_linetype", {
            "name": "CENTER", "filename": "acadiso.lin",
        }, allow_text_failure=True)
        await _call(client, "set_document_properties", {
            "title": "Flanged Hub - A4 Detail",
            "subject": "best-cad-mcp live AutoCAD A4 showcase",
            "author": "best-cad-mcp",
            "keywords": "MCP, AutoCAD, A4, CADPlan, mechanical detail",
            "comments": "DEMO - NOT FOR MANUFACTURE",
        }, allow_text_failure=True)
        report["document_before_plans"] = document
        report["active_space_before_plans"] = await _call(client, "get_active_space_info", {})

        state: dict[str, Any] = {}
        for source_plan in source_plans:
            for batch in _split_plan(source_plan):
                batch["variables"].update(state)
                execution, phase = await _run_plan(client, batch)
                state.update(_execution_state(execution))
                report["phases"].append(phase)

        scan = await _call(client, "scan_all_entities", {
            "clear_db": True,
            "detail_level": "minimal",
            "topology_detail": "summary",
            "capture_visual_geometry": True,
        })
        report["verification"] = {
            "entity_count": _scan_count(scan),
            "cad_ir": await _call(client, "build_drawing_ir", {
                "rescan": False, "profile": "agent", "include_raw": False,
                "sections": ["overview"],
            }),
            "intent": await _call(client, "analyze_drawing_intent", {"domain_hint": "mechanical"}),
            "semantics": await _call(client, "detect_semantic_objects", {"domain": "mechanical"}),
            "dimension_bindings": await _call(client, "bind_all_dimensions", {"tolerance": 0.001}),
            "constraints": await _call(client, "extract_drawing_constraints", {}),
            "constraint_check": await _call(client, "check_drawing_constraints", {"tolerance": 1e-6}),
        }
        geometry = await _call(client, "validate_geometry", {})
        report["verification"]["geometry"] = _validation_summary(geometry)
        report["exports"]["dwg"] = await _call(client, "save_drawing", {"filepath": str(DWG_PATH)})
        report["exports"]["dxf"] = await _call(client, "export_dxf", {"filepath": str(DXF_PATH)})
        await _call(client, "regen", {"which": "all"})
        await _call(client, "zoom_extents", {})
        report["exports"]["pdf"] = await _call(client, "export_pdf", {
            "filepath": str(PDF_PATH),
            "paper_size": SHEET.size,
            "landscape": SHEET.orientation == "landscape",
            "plot_window": [0.0, 0.0, SHEET.width_mm, SHEET.height_mm],
            "custom_scale": 1.0,
            "center_plot": False,
            "fit_to_extents": False,
        })
        report["exports"]["pdf_metrics"] = _pdf_metrics(PDF_PATH)
        visual = await _call(client, "export_view_image_with_mapping", {
            "filepath": str(WMF_PATH),
            "include_overlay": True,
            "include_entity_bboxes": True,
            "overlay_granularity": "adaptive",
            "overlay_style": "som",
            "include_tiles": False,
        })
        snapshot = (visual.get("data") or {}).get("snapshot") or {}
        clean_source = snapshot.get("vlm_image_path") or snapshot.get("clean_image_path")
        if not clean_source or not Path(clean_source).exists():
            raise RuntimeError(f"A4 visual export is not raster-ready: {snapshot}")
        shutil.copy2(clean_source, CLEAN_IMAGE_PATH)
        overlay_source = snapshot.get("overlay_image_path")
        if overlay_source and Path(overlay_source).exists():
            shutil.copy2(overlay_source, OVERLAY_IMAGE_PATH)
        report["visual_evidence"] = {
            "snapshot_id": snapshot.get("snapshot_id"),
            "vlm_ready": snapshot.get("vlm_ready"),
            "transform_confidence": snapshot.get("transform_confidence"),
            "clean_image": str(CLEAN_IMAGE_PATH),
            "overlay_image": str(OVERLAY_IMAGE_PATH) if OVERLAY_IMAGE_PATH.exists() else "",
            "limitations": snapshot.get("limitations") or [],
        }
        report["document_after_plans"] = await _call(client, "get_document_info", {})

    pdf_metrics = report["exports"]["pdf_metrics"]
    report["acceptance"] = {
        "all_bounded_phases_validated_dry_run_and_executed": all(
            phase["validation_ok"] and phase["dry_run_ok"] and phase["execution_ok"]
            for phase in report["phases"]
        ),
        "a4_sheet_spec": (SHEET.width_mm, SHEET.height_mm) == (297.0, 210.0),
        "pdf_single_page": pdf_metrics.get("page_count") == 1,
        "pdf_a4_landscape": (
            abs(pdf_metrics.get("width_mm", 0.0) - 297.0) <= 1.0
            and abs(pdf_metrics.get("height_mm", 0.0) - 210.0) <= 1.0
        ),
        "dwg_saved": DWG_PATH.exists() and DWG_PATH.stat().st_size > 0,
        "dxf_exported": DXF_PATH.exists() and DXF_PATH.stat().st_size > 0,
        "pdf_exported": PDF_PATH.exists() and PDF_PATH.stat().st_size > 0,
        "clean_png_exported": CLEAN_IMAGE_PATH.exists() and CLEAN_IMAGE_PATH.stat().st_size > 0,
        "geometry_zero_issues": report["verification"]["geometry"].get("issue_count") == 0,
    }
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="Create and modify one new AutoCAD demo drawing.")
    parser.add_argument("--force", action="store_true", help="Overwrite only this A4 demo's generated outputs.")
    options = parser.parse_args(argv)
    if not options.execute:
        print("No drawing was modified. Review prompt.md and rerun with --execute.", file=sys.stderr)
        return 2
    report = asyncio.run(generate(force=options.force))
    acceptance = report.get("acceptance", {})
    print(json.dumps({
        "ok": bool(acceptance) and all(acceptance.values()),
        "acceptance": acceptance,
        "report": str(REPORT_PATH),
    }, ensure_ascii=False, indent=2))
    return 0 if all(acceptance.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
