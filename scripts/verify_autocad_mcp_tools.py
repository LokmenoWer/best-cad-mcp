"""Diagnose individual tools through the SDK's in-process server API.

Use an idle, dedicated AutoCAD session. Each run creates a scratch DWG and
private workspace, retained for inspection. Do not switch drawings mid-run.
The driver calls tools in separate processes with generated sample arguments.
An OK result only means the smoke call returned. Use verify_autocad_capabilities.py
for scenario checks, native readback, and release evidence.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pythoncom
import win32com.client

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.cad_utils import com_set
from src.document_scope import document_scope, same_document
from src.operation_result import failure_message, output_handles

SKIP_TOOL_REASONS = {
    # Document/application lifecycle.
    "create_new_drawing": (
        "skipped_lifecycle",
        "Creates and activates a new DWG document; verify in an isolated document-lifecycle batch.",
    ),
    "open_drawing": (
        "skipped_lifecycle",
        "Opens and activates another DWG document; verify in an isolated document-lifecycle batch.",
    ),
    "save_drawing": (
        "skipped_lifecycle",
        "Writes/renames the active drawing; verify in an isolated document-lifecycle batch.",
    ),
    "close_drawing": (
        "skipped_lifecycle",
        "Closes the active document and can interrupt the user's AutoCAD session.",
    ),
    "restart_mcp": (
        "skipped_lifecycle",
        "Restarts the MCP server rather than validating a CAD operation.",
    ),
    "set_drawing_password": (
        "skipped_lifecycle",
        "Changes document security/global file state.",
    ),
    # Raw or interactive command paths can leave AutoCAD waiting for input.
    "send_command": (
        "skipped_interactive",
        "Raw AutoCAD command escape hatch; correctness depends on a fully closed command string.",
    ),
    "select_on_screen": (
        "skipped_interactive",
        "Calls SelectOnScreen and must wait for a human selection in AutoCAD.",
    ),
    "stretch_entities": (
        "skipped_precondition",
        "Crossing selection depends on the current view and can affect fixtures from earlier calls.",
    ),
    "add_shape": (
        "skipped_precondition",
        "Requires a shape name loaded in the drawing's shape table.",
    ),
    "set_entity_plot_style": (
        "skipped_precondition",
        "Requires an STB/named plot-style drawing; the active DWG may be in CTB color-dependent plot style mode.",
    ),
    # Plot/preview/device calls may show modal UI or target real devices.
    "plot_preview": (
        "skipped_modal",
        "Can open plot preview UI.",
    ),
    "plot_to_device": (
        "skipped_modal",
        "Targets configured plot devices and may show driver/UI prompts.",
    ),
    "plot_to_file": (
        "skipped_modal",
        "Plot configuration or driver prompts can block AutoCAD unless a known noninteractive plot setup is supplied.",
    ),
    "unload_xref": (
        "skipped_precondition",
        "Requires an existing xref name created in the same isolated xref test context.",
    ),
    "reload_xref": (
        "skipped_precondition",
        "Requires an existing unloaded xref name created in the same isolated xref test context.",
    ),
    # Destructive or global operations are only safe in a dedicated sandbox.
    "set_preference": (
        "skipped_global",
        "Changes application preferences outside the scratch drawing.",
    ),
    "set_variable": (
        "skipped_global",
        "System variable changes may affect other drawings and persist between sessions.",
    ),
    "import_dxf": (
        "skipped_precondition",
        "Requires a known DXF fixture and explicit permission to modify a drawing.",
    ),
    "get_cad_plan_run": (
        "skipped_precondition",
        "A fresh workspace has no recorded plan execution. Use the scenario verifier for receipts.",
    ),
    "erase_selection_entities": (
        "skipped_destructive",
        "Erases all entities in a named selection set.",
    ),
    "purge_drawing": (
        "skipped_destructive",
        "Purges global drawing definitions.",
    ),
    "undo": (
        "skipped_command_state",
        "Uses AutoCAD command input and can be consumed by an already-active command.",
    ),
    "redo": (
        "skipped_command_state",
        "Uses AutoCAD command input and can be consumed by an already-active command.",
    ),
}
DEFAULT_RISKY_TOOLS = set(SKIP_TOOL_REASONS)
VIEW_SNAPSHOT_TOOLS = {
    "get_visible_entities_in_view",
    "map_pixel_to_world",
    "map_world_to_pixel",
    "ground_vlm_region",
    "ground_vlm_overlay_id",
}
VLM_REVIEW_TOOLS = {
    "validate_vlm_review_output",
    "submit_vlm_review",
    "get_vlm_findings",
    "fuse_vlm_findings_into_semantic_graph",
    "evaluate_vlm_grounding",
    "promote_vlm_finding_to_validation_issue",
    "analyze_engineering_drawing_stages",
}
CAD_PLAN_TOOLS = {"validate_cad_plan", "dry_run_cad_plan", "execute_cad_plan"}
_SCRATCH_ENV = "_CAD_MCP_SMOKE_DWG"
_FIXTURE_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8A"
    "AQUBAScY42YAAAAASUVORK5CYII="
)


@contextmanager
def _private_workspace():
    """Set paths before importing src.server, including in child processes."""
    root = Path(tempfile.mkdtemp(prefix="cad-smoke-")).resolve()
    settings = {
        "CAD_MCP_WORKSPACE_ROOT": str(root),
        "CAD_MCP_IMAGE_INPUT_ROOTS": str(root),
        "CAD_MCP_IMAGE_OUTPUT_ROOTS": str(root),
        "CAD_MCP_LOG_PATH": str(root / "smoke.log"),
        "CAD_MCP_TOOL_PROFILE": os.getenv("CAD_MCP_TOOL_PROFILE") or "full",
        _SCRATCH_ENV: str(root / f"{root.name}.dwg"),
    }
    previous = {key: os.getenv(key) for key in settings}
    os.environ.update(settings)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _scratch_path() -> Path:
    root = Path(os.environ["CAD_MCP_WORKSPACE_ROOT"]).resolve()
    path = Path(os.environ[_SCRATCH_ENV]).resolve()
    if path != root / f"{root.name}.dwg" or not root.name.startswith("cad-smoke-"):
        raise RuntimeError("Missing the driver's private smoke-test drawing.")
    return path


def _variant_point(x: float, y: float, z: float = 0.0):
    return win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8,
                                   [float(x), float(y), float(z)])


def _variant_array(values: list[float]):
    return win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8,
                                   [float(v) for v in values])


def _application():
    from src.cad_controller import get_controller

    return get_controller()._get_active_autocad()


def _fresh_document(acad):
    docs = acad.Documents
    existing = {str(docs.Item(i).Name).casefold() for i in range(docs.Count)}
    doc = docs.Add()
    if (not same_document(doc, acad.ActiveDocument) or not doc.Name
            or doc.Name.casefold() in existing or doc.FullName or doc.ModelSpace.Count):
        raise RuntimeError("Cannot verify ownership of a new empty drawing. No fixture was written.")
    return doc


def _active_scratch(acad):
    doc = acad.ActiveDocument
    if not doc.FullName or Path(doc.FullName).resolve() != _scratch_path() or doc.ReadOnly:
        raise RuntimeError("Active drawing is not the writable scratch DWG. Dispatch refused.")
    return doc


def _create_scratch() -> None:
    pythoncom.CoInitialize()
    try:
        path = _scratch_path()
        if path.exists():
            raise FileExistsError(path)
        acad = _application()
        doc = _fresh_document(acad)
        doc.SaveAs(str(path))
        if not same_document(doc, _active_scratch(acad)):
            raise RuntimeError("AutoCAD changed documents while saving the scratch drawing.")
        print(f"Scratch DWG left open for inspection: {path}", file=sys.stderr)
    finally:
        pythoncom.CoUninitialize()


def probe_existing_autocad(wait_seconds: float = 6.0,
                           interval: float = 0.5) -> tuple[bool, str]:
    pythoncom.CoInitialize()
    try:
        deadline = time.time() + wait_seconds
        last_error = ""
        while True:
            try:
                acad = _application()
                count = acad.Documents.Count
                active = acad.ActiveDocument.Name if count else ""
                idle = acad.GetAcadState().IsQuiescent if count else True
                if idle:
                    return True, f"documents={count} active={active} idle={idle}"
                last_error = f"documents={count} active={active} idle={idle}"
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            if time.time() >= deadline:
                return False, last_error
            time.sleep(interval)
    finally:
        pythoncom.CoUninitialize()


def _handle(obj: Any) -> str:
    return str(getattr(obj, "Handle", ""))


def _extract_payload(result: Any) -> Any:
    structured = getattr(result, "structured_content", None)
    if isinstance(result, tuple) and len(result) > 1:
        structured = result[1]
    if isinstance(structured, dict):
        payload = structured.get("result", structured)
    elif isinstance(result, (dict, str)):
        payload = result
    else:
        # Text-only failures and vision tools do not always have structured content.
        texts = [item.text for item in getattr(result, "content", ()) if getattr(item, "type", "") == "text"]
        payload = "\n".join(texts)
    if getattr(result, "is_error", False):
        return {"error": str(payload) or "MCP call returned is_error=True."}
    return payload


def _status_for_payload(tool_name: str, payload: Any) -> str:
    if payload is None or (isinstance(payload, str) and not payload.strip()):
        return "error"
    if isinstance(payload, dict):
        if payload.get("ok") is False or payload.get("success") is False:
            return "semantic_error"
        if failure_message(payload):
            return "error"
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        if tool_name == "export_view_image_with_mapping":
            snapshot = data.get("snapshot") if isinstance(data, dict) else {}
            image_path = str(snapshot.get("image_path") or "") if isinstance(snapshot, dict) else ""
            context_path = str(snapshot.get("context_json_path") or "") if isinstance(snapshot, dict) else ""
            export_message = str(snapshot.get("export_message") or "") if isinstance(snapshot, dict) else ""
            if (
                not isinstance(snapshot, dict)
                or not snapshot.get("snapshot_id")
                or not context_path
                or not Path(context_path).exists()
                or not image_path
                or not Path(image_path).exists()
                or failure_message(export_message)
            ):
                return "semantic_error"
        if tool_name == "get_visible_entities_in_view":
            if not data.get("visible_handles"):
                return "semantic_error"
        if tool_name == "map_pixel_to_world":
            if not data.get("world"):
                return "semantic_error"
        if tool_name == "map_world_to_pixel":
            if not data.get("pixel"):
                return "semantic_error"
        if tool_name == "ground_vlm_region":
            if not data.get("candidates"):
                return "semantic_error"
        if tool_name == "ground_vlm_overlay_id":
            if not data.get("candidate"):
                return "semantic_error"
        if tool_name in {"validate_vlm_review_output", "submit_vlm_review", "get_vlm_findings"}:
            if not data.get("findings"):
                return "semantic_error"
        if tool_name == "fuse_vlm_findings_into_semantic_graph":
            if not data.get("semantic_objects"):
                return "semantic_error"
        if tool_name == "evaluate_vlm_grounding":
            if not data.get("metrics"):
                return "semantic_error"
        if tool_name == "promote_vlm_finding_to_validation_issue":
            if "promoted_issues" not in data:
                return "semantic_error"
        if tool_name == "analyze_engineering_drawing_stages":
            if not data.get("interpretation"):
                return "semantic_error"
        if tool_name == "find_semantic_objects":
            if not data.get("semantic_objects"):
                return "semantic_error"
        if tool_name == "get_drawing_constraints":
            if not data.get("constraints"):
                return "semantic_error"
        if tool_name == "validate_cad_plan":
            plan_data = data if isinstance(data, dict) else {}
            if not plan_data.get("valid"):
                return "semantic_error"
        if tool_name == "dry_run_cad_plan":
            if not data.get("steps"):
                return "semantic_error"
        if tool_name == "execute_cad_plan":
            if not data.get("results"):
                return "semantic_error"
        return "ok"
    if failure_message(payload):
        return "error"
    return "ok"


async def _invoke(tool_name: str, args: dict[str, Any]) -> Any:
    path = _scratch_path()
    doc = _active_scratch(_application())
    from src import server

    if Path(server.db.db_path).resolve() != path.parent / ".cad_mcp" / "workspace.db":
        raise RuntimeError("Server is using another workspace. Dispatch refused.")
    # Pin the COM proxy through the server's nested operation scopes as well.
    with document_scope() as scope:
        scope.check(doc)
        server.db.activate_drawing(name=doc.Name, path=str(path))
        return _extract_payload(await server.mcp.call_tool(tool_name, args))


def _call_parent_tool(tool_name: str, args: dict[str, Any]) -> Any:
    pythoncom.CoInitialize()
    try:
        payload = asyncio.run(_invoke(tool_name, args))
        if _status_for_payload(tool_name, payload) != "ok":
            raise RuntimeError(f"Fixture prerequisite {tool_name} failed: {str(payload)[:500]}")
        return payload
    finally:
        pythoncom.CoUninitialize()


def _prime_view_for_mapping(ctx: dict[str, Any]) -> None:
    if ctx.get("view_mapping_primed"):
        return
    bx = float(ctx.get("base_x", 1000))
    _call_parent_tool("set_active_layout", {"name": "Model"})
    pythoncom.CoInitialize()
    try:
        doc = _active_scratch(_application())
        viewport = doc.ActiveViewport
        viewport.Center = win32com.client.VARIANT(
            pythoncom.VT_ARRAY | pythoncom.VT_R8,
            [bx + 60.0, 55.0],
        )
        viewport.Height = 150.0
        doc.ActiveViewport = viewport
        try:
            doc.Regen(1)
        except Exception:
            pass
    finally:
        pythoncom.CoUninitialize()
    _call_parent_tool("scan_all_entities", {"clear_db": True, "max_entities": 10000})
    ctx["view_mapping_primed"] = True


def _prepare_view_snapshot(ctx: dict[str, Any]) -> dict[str, Any]:
    if ctx.get("view_snapshot_id"):
        return ctx
    _prime_view_for_mapping(ctx)
    path = Path(ctx["tmp"]) / f"mcp_verify_view_{ctx.get('stamp', int(time.time()))}.wmf"
    payload = _call_parent_tool("export_view_image_with_mapping", {
        "filepath": str(path),
        "include_overlay": True,
        "include_entity_bboxes": True,
        "overlay_granularity": "both",
        "overlay_style": "som",
    })
    if not isinstance(payload, dict) or payload.get("ok") is False:
        ctx["view_snapshot_id"] = "MCP_VERIFY_MISSING_SNAPSHOT"
        return ctx
    snapshot = ((payload.get("data") or {}).get("snapshot") or {})
    ctx["view_snapshot_id"] = str(snapshot.get("snapshot_id") or "MCP_VERIFY_MISSING_SNAPSHOT")
    image = snapshot.get("image") or {}
    ctx["view_pixel"] = [
        float(image.get("width") or 1600) / 2.0,
        float(image.get("height") or 1000) / 2.0,
    ]
    bboxes = snapshot.get("entity_screen_bboxes") or {}
    overlay_items = snapshot.get("overlay_items") or []
    if overlay_items:
        ctx["view_overlay_id"] = str(overlay_items[0].get("overlay_id") or "")
    if bboxes:
        first_bbox = [float(value) for value in next(iter(bboxes.values()))]
        ctx["view_query_bbox"] = first_bbox
        ctx["view_pixel"] = [
            (first_bbox[0] + first_bbox[2]) / 2.0,
            (first_bbox[1] + first_bbox[3]) / 2.0,
        ]
    else:
        cx, cy = ctx["view_pixel"]
        ctx["view_query_bbox"] = [cx - 25.0, cy - 25.0, cx + 25.0, cy + 25.0]
    return ctx


def _prepare_vlm_review(ctx: dict[str, Any], submit: bool = False) -> dict[str, Any]:
    _prepare_view_snapshot(ctx)
    overlay_id = ctx.get("view_overlay_id") or "E001"
    review = {
        "findings": [
            {
                "overlay_id": overlay_id,
                "issue_type": "mcp_verify_visual_review",
                "semantic_type": "vlm_review_finding",
                "severity": "info",
                "confidence": 0.8,
                "evidence": {"reason": "Verifier synthetic VLM finding."},
            }
        ]
    }
    ctx["vlm_review_payload"] = review
    if submit and not ctx.get("vlm_review_submitted"):
        payload = _call_parent_tool("submit_vlm_review", {
            "snapshot_id": ctx.get("view_snapshot_id", ""),
            "review": review,
            "source_model": "mcp-verifier",
            "prompt_version": "verify/vlm",
        })
        ctx["vlm_review_submitted"] = bool(isinstance(payload, dict) and payload.get("ok") is not False)
    return ctx


def _cad_plan(ctx: dict[str, Any]) -> dict[str, Any]:
    bx = float(ctx.get("base_x", 1000))
    return {
        "plan_id": f"mcp_verify_plan_{ctx.get('stamp', int(time.time()))}",
        "description": "Smoke verifier safe edit plan in an isolated verification drawing.",
        "units": "drawing_units",
        "risk_level": "low",
        "requires_confirmation": False,
        "steps": [
            {
                "step_id": "draw_line_1",
                "op": "draw_line",
                "args": {
                    "start_x": bx,
                    "start_y": 260.0,
                    "end_x": bx + 12.0,
                    "end_y": 260.0,
                },
                "writes": True,
            }
        ],
    }


def _create_xref_fixture(acad: Any, active_doc: Any, xref_path: Path) -> Path:
    """Create a tiny standalone DWG that AutoCAD can attach as an xref."""
    if not same_document(active_doc, _active_scratch(acad)) or xref_path.resolve().parent != _scratch_path().parent:
        raise RuntimeError("Xref fixture requires the current scratch drawing and its private folder.")
    if xref_path.exists():
        raise FileExistsError(xref_path)
    xref_doc = _fresh_document(acad)
    try:
        xref_doc.ModelSpace.AddLine(_variant_point(0, 0, 0), _variant_point(10, 0, 0))
        xref_doc.ModelSpace.AddCircle(_variant_point(5, 3, 0), 1)
        xref_doc.SaveAs(str(xref_path))
    finally:
        # A failed Close may have changed focus. Never close ActiveDocument as a fallback.
        xref_doc.Close(False)
    deadline = time.time() + 6.0
    still_open = True
    while time.time() < deadline:
        still_open = False
        try:
            doc_count = acad.Documents.Count
        except Exception:
            still_open = True
            time.sleep(0.5)
            continue
        for i in range(doc_count):
            try:
                doc = acad.Documents.Item(i)
                name = str(getattr(doc, "Name", "") or "")
                full = str(getattr(doc, "FullName", "") or "")
            except Exception:
                still_open = True
                break
            if name.lower() == xref_path.name.lower() or full.lower() == str(xref_path).lower():
                still_open = True
                break
        if not still_open:
            break
        time.sleep(0.5)
    if not xref_path.exists():
        raise FileNotFoundError(str(xref_path))
    if still_open:
        raise RuntimeError(f"xref fixture remained open in AutoCAD: {xref_path}")
    if not same_document(active_doc, _active_scratch(acad)):
        raise RuntimeError("Scratch drawing changed while preparing the xref.")
    return xref_path


def _prepare_xref_fixture(ctx: dict[str, Any]) -> Path:
    path = Path(ctx["xref"])
    pythoncom.CoInitialize()
    try:
        acad = _application()
        doc = _active_scratch(acad)
        path = _create_xref_fixture(acad, doc, path)
        ctx["xref"] = str(path)
        return path
    finally:
        pythoncom.CoUninitialize()


def setup_context() -> dict[str, Any]:
    """Create helper geometry only in the driver's private drawing."""
    pythoncom.CoInitialize()
    try:
        doc = _active_scratch(_application())
        selection_prefixes = (
            "MCP_VERIFY_SS_", "MCP_TEMP_SS", "MCP_AREA_SCAN",
            "MCP_POLY_SS", "MCP_PT_SS", "MCP_EXPORT_EMPTY_SS",
        )
        try:
            for i in range(doc.SelectionSets.Count - 1, -1, -1):
                try:
                    ss = doc.SelectionSets.Item(i)
                    if str(ss.Name).startswith(selection_prefixes):
                        ss.Delete()
                except Exception:
                    pass
        except Exception:
            pass
        stamp = time.time_ns()
        tmp_dir = _scratch_path().parent
        image_path = tmp_dir / "mcp_verify.png"
        if not image_path.exists():
            image_path.write_bytes(_FIXTURE_PNG)
        xref_path = tmp_dir / f"mcp_verify_xref_{stamp}.dwg"
        ms = doc.ModelSpace
        layer_name = f"MCP_VERIFY_{stamp}"
        try:
            layer = doc.Layers.Add(layer_name)
            try:
                com_set(layer, "Color", 3)
            except Exception:
                pass
        except Exception:
            layer = doc.Layers.Item("0")
            layer_name = "0"
        empty_layer_name = f"MCP_VERIFY_EMPTY_{stamp}"
        try:
            empty_layer = doc.Layers.Add(empty_layer_name)
            try:
                com_set(empty_layer, "Color", 4)
            except Exception:
                pass
        except Exception:
            empty_layer_name = layer_name

        base_x = 1000 + (stamp % 1000)
        text_value = f"MCP_VERIFY_TEXT_{stamp}"
        line1 = ms.AddLine(_variant_point(base_x, 0), _variant_point(base_x + 10, 0))
        line2 = ms.AddLine(_variant_point(base_x, 5), _variant_point(base_x + 10, 5))
        trim_target = ms.AddLine(_variant_point(base_x + 60, 0), _variant_point(base_x + 80, 0))
        trim_cutter = ms.AddLine(_variant_point(base_x + 70, -5), _variant_point(base_x + 70, 5))
        extend_target = ms.AddLine(_variant_point(base_x + 90, 0), _variant_point(base_x + 95, 0))
        extend_boundary = ms.AddLine(_variant_point(base_x + 100, -5), _variant_point(base_x + 100, 5))
        circle = ms.AddCircle(_variant_point(base_x + 25, 0), 5)
        poly = ms.AddLightWeightPolyline(_variant_array([
            base_x, 20, base_x + 20, 20, base_x + 20, 35, base_x, 35
        ]))
        poly.Closed = True
        inner_circle = ms.AddCircle(_variant_point(base_x + 10, 27), 2)
        text = ms.AddText(text_value, _variant_point(base_x, 45), 2.5)
        mtext = ms.AddMText(_variant_point(base_x, 55), 30, f"{text_value} MTEXT")
        dim = ms.AddDimAligned(_variant_point(base_x, 95), _variant_point(base_x + 10, 95),
                               _variant_point(base_x + 5, 100))
        try:
            table = ms.AddTable(_variant_point(base_x, 65), 2, 2, 3, 10)
            table_handle = _handle(table)
        except Exception:
            table_handle = ""
        block_name = f"MCP_VERIFY_BLOCK_{stamp}"
        attr_block_name = f"MCP_VERIFY_ATTR_{stamp}"
        block_ref_handle = ""
        attr_ref_handle = ""
        try:
            block = doc.Blocks.Add(_variant_point(0, 0, 0), block_name)
            block.AddLine(_variant_point(0, 0, 0), _variant_point(6, 0, 0))
            block.AddCircle(_variant_point(3, 2, 0), 1)
            block_ref = ms.InsertBlock(_variant_point(base_x + 40, 65), block_name, 1, 1, 1, 0)
            block_ref_handle = _handle(block_ref)
        except Exception:
            block_name = ""
        try:
            attr_block = doc.Blocks.Add(_variant_point(0, 0, 0), attr_block_name)
            attr_block.AddLine(_variant_point(0, 0, 0), _variant_point(8, 0, 0))
            attr_block.AddAttribute(2.5, 0, "TAG1", _variant_point(0, 3, 0), "TAG1", "VALUE1")
            attr_ref = ms.InsertBlock(_variant_point(base_x + 55, 65), attr_block_name, 1, 1, 1, 0)
            attr_ref_handle = _handle(attr_ref)
        except Exception:
            attr_block_name = ""
        try:
            box = ms.AddBox(_variant_point(base_x, 80, 5), 5, 5, 5)
            solid_handle = _handle(box)
        except Exception:
            solid_handle = _handle(line1)
        try:
            box2 = ms.AddBox(_variant_point(base_x + 8, 80, 5), 5, 5, 5)
            solid2_handle = _handle(box2)
        except Exception:
            solid2_handle = solid_handle
        region_handle = ""
        region2_handle = ""
        path_handle = ""
        try:
            region_circle = ms.AddCircle(_variant_point(base_x + 90, 80), 2)
            regions = ms.AddRegion(win32com.client.VARIANT(
                pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, [region_circle]))
            region = regions[0] if isinstance(regions, (list, tuple)) else regions.Item(0)
            region_handle = _handle(region)
        except Exception:
            pass
        try:
            region_circle2 = ms.AddCircle(_variant_point(base_x + 100, 80), 2)
            regions2 = ms.AddRegion(win32com.client.VARIANT(
                pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, [region_circle2]))
            region2 = regions2[0] if isinstance(regions2, (list, tuple)) else regions2.Item(0)
            region2_handle = _handle(region2)
        except Exception:
            pass
        try:
            path = ms.AddLine(_variant_point(base_x + 105, 80, 0),
                              _variant_point(base_x + 105, 80, 8))
            path_handle = _handle(path)
        except Exception:
            pass
        selection_set_name = f"MCP_VERIFY_SS_{stamp}"
        try:
            ss = doc.SelectionSets.Add(selection_set_name)
            ss.AddItems(win32com.client.VARIANT(
                pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, [line1]))
        except Exception:
            selection_set_name = ""
        material_name = f"MCP_VERIFY_MAT_{stamp}"
        try:
            doc.Materials.Add(material_name)
        except Exception:
            material_name = "ByLayer"
        view_name = f"MCP_VERIFY_VIEW_{stamp}"
        try:
            doc.Views.Add(view_name)
        except Exception:
            view_name = ""
        ucs_name = f"MCP_VERIFY_UCS_{stamp}"
        try:
            doc.UserCoordinateSystems.Add(
                _variant_point(base_x, 0, 0),
                _variant_point(base_x + 1, 0, 0),
                _variant_point(base_x, 1, 0),
                ucs_name)
        except Exception:
            ucs_name = ""
        hyperlink_line_handle = ""
        try:
            hyperlink_line = ms.AddLine(_variant_point(base_x + 120, 0),
                                        _variant_point(base_x + 130, 0))
            hyperlink_line.Hyperlinks.Add("https://example.com", "MCP_VERIFY", "")
            hyperlink_line_handle = _handle(hyperlink_line)
        except Exception:
            pass
        viewport_handle = ""
        try:
            viewport = doc.PaperSpace.AddPViewport(
                _variant_point(base_x + 40, 40, 0), 50, 30)
            try:
                viewport.Display(True)
            except Exception:
                pass
            viewport_handle = _handle(viewport)
        except Exception:
            pass

        for obj in [
            line1, line2, trim_target, trim_cutter, extend_target, extend_boundary,
            circle, poly, inner_circle, text, mtext, dim
        ]:
            try:
                obj.Layer = layer_name
            except Exception:
                pass

        return {
            "stamp": stamp,
            "document": getattr(doc, "Name", ""),
            "layer": layer_name,
            "empty_layer": empty_layer_name,
            "text_value": text_value,
            "base_x": base_x,
            "line": _handle(line1),
            "line2": _handle(line2),
            "trim_target": _handle(trim_target),
            "trim_cutter": _handle(trim_cutter),
            "extend_target": _handle(extend_target),
            "extend_boundary": _handle(extend_boundary),
            "circle": _handle(circle),
            "polyline": _handle(poly),
            "inner_circle": _handle(inner_circle),
            "text": _handle(text),
            "mtext": _handle(mtext),
            "dimension": _handle(dim),
            "table": table_handle,
            "solid": solid_handle,
            "solid2": solid2_handle,
            "region": region_handle,
            "region2": region2_handle,
            "path": path_handle,
            "selection_set": selection_set_name,
            "block_name": block_name,
            "block_ref": block_ref_handle,
            "attr_block_name": attr_block_name,
            "attr_ref": attr_ref_handle,
            "material_name": material_name,
            "view_name": view_name,
            "ucs_name": ucs_name,
            "hyperlink_line": hyperlink_line_handle,
            "viewport": viewport_handle,
            "handles": [_handle(line1), _handle(line2), _handle(circle), _handle(poly)],
            "drawing_path": str(_scratch_path()),
            "tmp": str(tmp_dir),
            "image": str(image_path),
            "xref": str(xref_path),
        }
    finally:
        pythoncom.CoUninitialize()


async def _list_tools() -> list[Any]:
    from src import server

    return await server.mcp.list_tools()


def list_tool_names() -> list[str]:
    return [tool.name for tool in asyncio.run(_list_tools())]


def _write_results(output: Path, results: list[dict[str, Any]]) -> None:
    payload = json.dumps({"results": results},
                         ensure_ascii=False, indent=2, default=str)
    tmp = output.with_name(f"{output.name}.{os.getpid()}.tmp")
    last_error: OSError | None = None
    for attempt in range(6):
        try:
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(output)
            return
        except OSError as exc:
            last_error = exc
            time.sleep(0.2 * (attempt + 1))
    raise last_error or OSError(f"Could not write {output}")


def _schema_sample(schema: dict[str, Any], ctx: dict[str, Any], name: str = "") -> Any:
    if not isinstance(schema, dict):
        return "MCP_VERIFY"
    if "$ref" in schema:
        return "MCP_VERIFY"
    if "anyOf" in schema:
        choices = [s for s in schema["anyOf"] if s.get("type") != "null"]
        return _schema_sample(choices[0] if choices else schema["anyOf"][0], ctx, name)
    if "enum" in schema:
        return schema["enum"][0]
    typ = schema.get("type")
    if isinstance(typ, list):
        typ = next((t for t in typ if t != "null"), typ[0])
    lname = name.lower()
    if typ == "string":
        if "query" in lname:
            return "select handle,type,layer,color from cad_entities limit 5"
        if "filepath" in lname or lname.endswith("file"):
            suffix = ".dwg"
            if "pdf" in lname:
                suffix = ".pdf"
            elif "dxf" in lname:
                suffix = ".dxf"
            elif "dwf" in lname:
                suffix = ".dwf"
            return str(Path(ctx["tmp"]) / f"mcp_verify{suffix}")
        if "tool_name" in lname:
            return "draw_line"
        if "table_name" in lname:
            return "cad_entities"
        if "variable" in lname:
            return "CMDECHO"
        if "old_name" in lname:
            return ctx.get("layer", "0")
        if "new_name" in lname:
            return f"{ctx.get('layer', 'MCP_VERIFY')}_RENAMED"
        if lname == "name" or lname.endswith("_name"):
            return f"MCP_VERIFY_{int(time.time())}"
        if "handle" in lname:
            return ctx.get("line", "")
        if "pattern" in lname:
            return "MCP"
        if "command" in lname:
            return "._REGEN"
        if "intent" in lname:
            return "draw a rectangle with dimensions and hatch"
        return "MCP_VERIFY"
    if typ == "integer":
        if "color" in lname:
            return 3
        if "rows" in lname or "columns" in lname or "count" in lname:
            return 2
        return 1
    if typ == "number":
        if "scale" in lname:
            return 1.0
        if lname == "radius_ratio":
            return 0.5
        if lname in {"outer_radius", "major_radius", "torus_radius"}:
            return 5.0
        if "radius" in lname:
            return 2.0
        if lname == "end_angle":
            return 90.0
        if "angle" in lname:
            return 30.0
        if lname in {"x", "insert_x", "center_x", "base_x"}:
            return float(ctx.get("base_x", 1000))
        if lname in {"y", "insert_y", "center_y", "base_y"}:
            return 0.0
        return 1.0
    if typ == "boolean":
        return False
    if typ == "array":
        if "handles" in lname or "entity_handles" in lname:
            return ctx.get("handles", [ctx.get("line", "")])
        if "matrix" in lname:
            return [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]
        if "data_pairs" in lname:
            return [{"code": 1000, "value": "MCP_VERIFY"}]
        if "attributes" in lname:
            return [{"tag": "TAG1", "value": "VALUE1"}]
        if "points" in lname:
            return [[ctx.get("base_x", 1000), 0, 0], [ctx.get("base_x", 1000) + 10, 10, 0]]
        item = schema.get("items", {"type": "number"})
        return [_schema_sample(item, ctx, name), _schema_sample(item, ctx, name)]
    if typ == "object":
        return {
            key: _schema_sample(value, ctx, key)
            for key, value in schema.get("properties", {}).items()
        }
    return "MCP_VERIFY"


def args_for_tool(tool: Any, ctx: dict[str, Any]) -> dict[str, Any]:
    schema = tool.input_schema or {}
    props = schema.get("properties", {})
    required = schema.get("required", ())
    args = {name: _schema_sample(props[name], ctx, name)
            for name in required if name in props}

    name = tool.name
    if name in {"draw_line"}:
        args.update({"start_x": ctx["base_x"], "start_y": 100, "end_x": ctx["base_x"] + 10, "end_y": 100})
    if name in {"draw_circle"}:
        args.update({"center_x": ctx["base_x"] + 20, "center_y": 100, "radius": 3})
    if name in {"draw_arc"}:
        args.update({"center_x": ctx["base_x"] + 30, "center_y": 100, "radius": 3,
                     "start_angle": 0, "end_angle": 90})
    if name in {"draw_ellipse", "draw_ellipse_arc"}:
        args.update({"center_x": ctx["base_x"] + 40, "center_y": 100,
                     "major_x": 10, "major_y": 0, "radius_ratio": 0.5})
    if name in {"draw_rectangle"}:
        args.update({"x1": ctx["base_x"], "y1": 110, "x2": ctx["base_x"] + 10, "y2": 120})
    if name in {"draw_polygon"}:
        args.update({"center_x": ctx["base_x"] + 50, "center_y": 100, "radius": 5, "sides": 5})
    if name in {"draw_polyline"}:
        args.update({"points": [ctx["base_x"], 130, ctx["base_x"] + 10, 130, ctx["base_x"] + 10, 140], "closed": False})
    if name in {"draw_spline"}:
        args.update({"fit_points": [ctx["base_x"], 150, 0, ctx["base_x"] + 5, 155, 0, ctx["base_x"] + 10, 150, 0]})
    if name in {"draw_3d_polyline"}:
        args.update({"points": [ctx["base_x"], 160, 0, ctx["base_x"] + 10, 160, 5, ctx["base_x"] + 20, 160, 0]})
    if name in {"draw_mline"}:
        args.update({"points": [ctx["base_x"], 170, ctx["base_x"] + 10, 170, ctx["base_x"] + 20, 175]})
    if name in {"draw_trace", "draw_2d_solid"}:
        bx = ctx["base_x"]
        args.update({"points": [bx, 180, bx, 185, bx + 10, 180, bx + 10, 185],
                     "p1_x": bx, "p1_y": 180, "p2_x": bx, "p2_y": 185,
                     "p3_x": bx + 10, "p3_y": 180, "p4_x": bx + 10, "p4_y": 185})
    if name == "draw_3d_face":
        bx = ctx["base_x"]
        args.update({"x1": bx, "y1": 180, "z1": 0, "x2": bx + 10, "y2": 180, "z2": 0,
                     "x3": bx + 10, "y3": 185, "z3": 1})
    if name in {"draw_3d_mesh"}:
        bx = ctx["base_x"]
        args.update({"m_size": 2, "n_size": 2,
                     "vertices": [bx, 230, 0, bx + 5, 230, 0,
                                  bx, 235, 2, bx + 5, 235, 2]})
    if name in {"draw_polyface_mesh"}:
        bx = ctx["base_x"]
        args.update({"vertices": [bx, 240, 0, bx + 5, 240, 0,
                                  bx + 5, 245, 0, bx, 245, 0],
                     "face_list": [1, 2, 3, 4]})
    if name in {"draw_raster_image"}:
        args.update({"filepath": ctx["image"], "insert_x": ctx["base_x"], "insert_y": 190})
    if name == "view_image":
        args["path"] = ctx["image"]
    if name == "prepare_image_trace":
        args["image_path"] = ctx["image"]
    if name == "export_drawing_ir":
        args["filepath"] = str(Path(ctx["tmp"]) / f"mcp_verify_ir_{ctx['stamp']}.json")
    if name in {"attach_xref"}:
        _prepare_xref_fixture(ctx)
        args.update({"filepath": ctx.get("xref", str(Path(ctx["tmp"]) / "mcp_verify.dwg")),
                     "insert_x": ctx["base_x"] + 140, "insert_y": 0,
                     "insert_z": 0, "scale": 1.0, "rotation": 0.0})
    if name in {"export_pdf"}:
        args.update({"filepath": str(Path(ctx["tmp"]) / f"mcp_verify_{ctx.get('stamp', int(time.time()))}.pdf")})
    if name in {"export_dxf"}:
        args.update({"filepath": str(Path(ctx["tmp"]) / f"mcp_verify_{ctx.get('stamp', int(time.time()))}.dxf")})
    if name in {"export_dwf"}:
        args.update({"filepath": str(Path(ctx["tmp"]) / f"mcp_verify_{ctx.get('stamp', int(time.time()))}.dwf")})
    if name in {"export_image", "export_view_image"}:
        args.update({"filepath": str(Path(ctx["tmp"]) / f"mcp_verify_{ctx.get('stamp', int(time.time()))}.wmf")})
    if name in {"export_view_image_with_mapping"}:
        _prime_view_for_mapping(ctx)
        args.update({
            "filepath": str(Path(ctx["tmp"]) / f"mcp_verify_view_{ctx.get('stamp', int(time.time()))}.wmf"),
            "include_overlay": True,
            "include_entity_bboxes": True,
            "overlay_granularity": "both",
            "overlay_style": "som",
            "include_tiles": True,
        })
    if name in {"set_current_text_style"}:
        args.update({"name": "Standard"})
    if name in {"edit_table_cell"}:
        args.update({"table_handle": ctx.get("table", ""), "row": 1, "col": 1, "text": "MCP_VERIFY_CELL"})
    if name in {"find_text"}:
        args.update({"pattern": ctx.get("text_value", "MCP_VERIFY_TEXT")})
    if name in {"replace_text"}:
        args.update({"find": ctx.get("text_value", "MCP_VERIFY_TEXT"), "replace": "MCP_VERIFY_REPLACED"})
    if name in {"set_current_dimension_style"}:
        args.update({"name": "ISO-25"})
    if name in {"add_linear_dimension", "add_rotated_dimension"}:
        bx = ctx["base_x"]
        args.update({"x1": bx, "y1": 0, "x2": bx + 10, "y2": 0,
                     "text_x": bx + 5, "text_y": -5, "rotation": 0})
    if name in {"add_baseline_dimension", "add_continue_dimension"}:
        args.update({"base_handle": ctx["dimension"], "x": ctx["base_x"] + 20, "y": 95})
    if name in {"add_angular_dimension", "add_arc_dimension", "add_3point_angular_dimension",
                "add_radial_dimension", "add_diametric_dimension"}:
        # Use the fixture circle and distinct points on it for each API's argument names.
        cx = ctx["base_x"] + 25
        args.update({"center_x": cx, "center_y": 0, "vertex_x": cx, "vertex_y": 0,
                     "x1": cx + 5, "y1": 0, "x2": cx, "y2": 5, "text_x": cx + 6, "text_y": 6,
                     "ref1_x": cx + 5, "ref1_y": 0, "ref2_x": cx, "ref2_y": 5,
                     "start_x": cx + 5, "start_y": 0, "end_x": cx, "end_y": 5,
                     "chord_x": cx + 5, "chord_y": 0, "chord1_x": cx + 5, "chord1_y": 0,
                     "chord2_x": cx - 5, "chord2_y": 0})
    if name in {"copy_dimension_style"}:
        args.update({"source_name": "ISO-25", "new_name": f"MCP_DIM_{int(time.time())}"})
    if name in {"set_dimension_text_override"}:
        args.update({"handle": ctx.get("dimension", ""), "text": "MCP_VERIFY_DIM"})
    if name == "set_dimension_text_position":
        args.update({"handle": ctx["dimension"], "text_x": ctx["base_x"] + 5, "text_y": 105})
    if name in {"get_dimension_measurement"}:
        args.update({"handle": ctx.get("dimension", "")})
    if name in {"set_text_alignment"}:
        args.update({"handle": ctx.get("text", ""), "alignment": 1,
                     "align_x": ctx["base_x"], "align_y": 45, "align_z": 0})
    if name in {"set_text_properties"}:
        args.update({"handle": ctx.get("text", ""), "oblique_angle": 5,
                     "scale_factor": 1.0, "style_name": "Standard"})
    if name in {"delete_layer"}:
        args.update({"name": ctx.get("empty_layer", ctx.get("layer", "0"))})
    if name in {"rename_layer"}:
        args.update({"old_name": ctx.get("empty_layer", ctx.get("layer", "0")),
                     "new_name": f"{ctx.get('empty_layer', 'MCP_VERIFY_EMPTY')}_RENAMED"})
    if name in {"freeze_layer", "thaw_layer", "lock_layer", "unlock_layer",
                "turn_off_layer", "turn_on_layer", "isolate_layer"}:
        args.update({"name": ctx.get("empty_layer", ctx.get("layer", "0"))})
    if name in {"set_current_layer"}:
        args.update({"name": ctx.get("layer", "0")})
    if name in {"scan_all_entities"}:
        args.update({"clear_db": True, "max_entities": 100})
    if name in {"scan_entities_in_area", "select_by_window", "select_by_crossing"}:
        args.update({"x_min": ctx["base_x"] - 2, "y_min": -2,
                     "x_max": ctx["base_x"] + 12, "y_max": 7,
                     "x1": ctx["base_x"] - 2, "y1": -2,
                     "x2": ctx["base_x"] + 12, "y2": 7})
    if name in {"set_active_layout"}:
        args.update({"name": "Model"})
    if name in {"set_viewport_properties"}:
        args.update({"handle": ctx.get("viewport", ""),
                     "display_locked": True, "custom_scale": 1.0, "on": True})
    if name in {"restore_named_view", "delete_named_view"}:
        args.update({"name": ctx.get("view_name", "")})
    if name in {"create_ucs"}:
        bx = ctx["base_x"]
        args.update({"origin_x": bx, "origin_y": 0, "origin_z": 0,
                     "x_axis_x": bx + 1, "x_axis_y": 0, "x_axis_z": 0,
                     "y_axis_x": bx, "y_axis_y": 1, "y_axis_z": 0,
                     "name": f"MCP_UCS_{int(time.time())}"})
    if name in {"set_active_ucs"}:
        args.update({"name": ctx.get("ucs_name", "")})
    if name in {"set_variable"}:
        args.update({"variable_name": "CMDECHO", "value": "0"})
    if name in {"get_preference"}:
        args.update({"pref_path": "Display.CursorSize"})
    if name in {"set_preference"}:
        args.update({"pref_path": "Display.CursorSize", "value": "5"})
    if name in {"angle_to_real"}:
        args.update({"angle_str": "45", "unit": 0})
    if name in {"distance_to_real", "real_to_string"}:
        args.update({"dist_str": "12.5", "value": 12.5, "unit": 2, "precision": 2})
    if name in {"execute_query", "execute_sql_query"}:
        args.update({"query": "select handle,type,layer,color from cad_entities limit 10"})
    if name in {"get_table_schema"}:
        args.update({"table_name": "cad_entities"})
    if name in {"get_entity_topology", "get_entity_properties", "get_bounding_box"}:
        args.update({"handle": ctx.get("line", "")})
    if name in {"explain_entity"}:
        _call_parent_tool("scan_all_entities", {"clear_db": True, "max_entities": 10000})
        args.update({"handle": ctx.get("line", "")})
    if name in {"find_entities_by_description"}:
        args.update({"query": "line circle dimension text block", "top_k": 20})
    if name in {"find_semantic_objects"}:
        args.update({"object_type": None, "label_query": None, "top_k": 20})
    if name in {"get_drawing_constraints"}:
        args.update({"status": None})
    if name in {"propose_repair_plan"}:
        args.update({"issue_ids": []})
    if name in {"get_cad_resource"}:
        _call_parent_tool("scan_all_entities", {"clear_db": True, "max_entities": 10000})
        args.update({"uri": "cad://drawing/current/ir"})
    if name in VIEW_SNAPSHOT_TOOLS:
        _prepare_view_snapshot(ctx)
        args.update({"snapshot_id": ctx.get("view_snapshot_id", "")})
    if name in {"map_pixel_to_world"}:
        px, py = ctx.get("view_pixel", [800.0, 500.0])
        args.update({"x": px, "y": py})
    if name in {"map_world_to_pixel"}:
        args.update({"x": float(ctx.get("base_x", 1000)), "y": 0.0, "z": 0.0})
    if name in {"ground_vlm_region"}:
        args.update({"bbox": ctx.get("view_query_bbox", [775.0, 475.0, 825.0, 525.0]), "top_k": 5})
    if name in {"ground_vlm_overlay_id"}:
        args.update({"overlay_id": ctx.get("view_overlay_id", "E001")})
    if name in {"validate_vlm_review_output"}:
        _prepare_vlm_review(ctx, submit=False)
        args.update({
            "snapshot_id": ctx.get("view_snapshot_id", ""),
            "review": ctx.get("vlm_review_payload", {}),
        })
    if name in {"submit_vlm_review"}:
        _prepare_vlm_review(ctx, submit=False)
        args.update({
            "snapshot_id": ctx.get("view_snapshot_id", ""),
            "review": ctx.get("vlm_review_payload", {}),
            "source_model": "mcp-verifier",
            "prompt_version": "verify/vlm",
        })
    if name in {"get_vlm_findings", "fuse_vlm_findings_into_semantic_graph",
                "evaluate_vlm_grounding", "promote_vlm_finding_to_validation_issue",
                "analyze_engineering_drawing_stages"}:
        _prepare_vlm_review(ctx, submit=True)
    if name in {"get_vlm_findings"}:
        args.update({"snapshot_id": ctx.get("view_snapshot_id", ""), "limit": 20})
    if name in {"fuse_vlm_findings_into_semantic_graph"}:
        args.update({"min_confidence": 0.1})
    if name in {"evaluate_vlm_grounding"}:
        args.update({
            "snapshot_id": ctx.get("view_snapshot_id", ""),
            "ground_truth": [{
                "overlay_id": ctx.get("view_overlay_id", "E001"),
                "issue_type": "mcp_verify_visual_review",
                "expected_handles": [ctx.get("line", "")],
            }],
            "top_k": 3,
        })
    if name in {"promote_vlm_finding_to_validation_issue"}:
        args.update({"min_confidence": 0.1})
    if name in {"analyze_engineering_drawing_stages"}:
        args.update({"snapshot_id": ctx.get("view_snapshot_id", ""), "domain": "mechanical"})
    if name in CAD_PLAN_TOOLS:
        args.update({"plan": _cad_plan(ctx)})
    if name in {"execute_cad_plan"}:
        args.update({"allow_modify": True, "request_id": args["plan"]["plan_id"]})
    if name == "compile_cad_workflow":
        args.update({"mode": "create", "spec": {
            "kind": "ring", "center": [ctx["base_x"], 300], "layer": ctx["layer"],
            "outer_diameter": 40, "bore_diameter": 20,
        }})
    if name in {"add_spatial_annotation"}:
        args.update({
            "label": "MCP_VERIFY_BASE_LINE",
            "target_kind": "entity",
            "handle": ctx.get("line", ""),
            "description": "Verifier model-private label for a helper line.",
            "confidence": 1.0,
        })
    if name in {"polyline_num_vertices", "polyline_get_bulge", "polyline_get_width", "polyline_get_point_at_param", "polyline_get_segment_type"}:
        args.update({"handle": ctx.get("polyline", ""), "index": 0, "seg_index": 0, "param": 0})
    if name in {"polyline_set_bulge", "polyline_set_width", "polyline_add_vertex", "polyline_constant_width", "fillet_polyline", "chamfer_polyline"}:
        args.update({"handle": ctx.get("polyline", ""), "index": 1, "seg_index": 0, "x": ctx["base_x"] + 5, "y": 145})
    if name in {"move_entity", "copy_entity", "rotate_entity", "scale_entity", "mirror_entity", "offset_entity", "explode_entity"}:
        args.update({"handle": ctx.get("line", ""), "from_point": [0, 0, 0], "to_point": [1, 1, 0],
                     "base_point": [0, 0, 0], "line_start": [0, 0, 0], "line_end": [1, 0, 0]})
    if name in {"explode_entity"}:
        args.update({"handle": ctx.get("block_ref", "")})
    if name in {"set_entity_properties"}:
        args.update({"handle": ctx.get("line", ""), "color": 2})
    if name in {"break_entity"}:
        args.update({"handle": ctx.get("line", ""), "point1_x": ctx["base_x"] + 5,
                     "point1_y": 0, "point1_z": 0})
    if name in {"trim_entity"}:
        args.update({"trim_handle": ctx.get("trim_target", ""),
                     "cutting_handles": [ctx.get("trim_cutter", "")]})
    if name in {"extend_entity"}:
        args.update({"extend_handle": ctx.get("extend_target", ""),
                     "boundary_handles": [ctx.get("extend_boundary", "")]})
    if name in {"lengthen_entity"}:
        args.update({"handle": ctx.get("line", ""), "mode": "delta", "value": 2.0, "end": "end"})
    if name == "align_entities":
        bx = ctx["base_x"]
        args.update({"handles": [ctx["line"]], "points": [[[bx, 0, 0], [bx + 2, 1, 0]]]})
    if name in {"stretch_entities"}:
        args.update({"x1": ctx["base_x"] - 1, "y1": -1, "x2": ctx["base_x"] + 2, "y2": 1,
                     "from_x": ctx["base_x"], "from_y": 0, "from_z": 0,
                     "to_x": ctx["base_x"], "to_y": 3, "to_z": 0})
    if name in {"array_rectangular", "array_polar"}:
        args.update({"handle": ctx.get("line", ""), "rows": 2, "columns": 2, "row_spacing": 5,
                     "column_spacing": 5, "count": 3, "fill_angle": 180, "center_x": ctx["base_x"], "center_y": 0})
    if name in {"delete_entity"}:
        args.update({"handle": ctx.get("line2", "")})
    if name in {"delete_entities"}:
        args.update({"handles": [ctx.get("line2", "")]})
    if name in {"highlight_entity", "reset_entity_color"}:
        args.update({"handle": ctx.get("line", ""), "color": 1, "original_color": 256})
    if name in {"highlight_entities", "create_group", "add_qdim"}:
        args.update({"handles": ctx.get("handles", []), "entity_handles": ctx.get("handles", [])})
    if name == "add_hatch":
        args.update({"pattern_name": "ANSI31", "associativity": True, "boundary_handles": [ctx["polyline"]]})
    if name.startswith("hatch_"):
        # Only a completed native hatch can cross the parent/child process boundary.
        receipt = _call_parent_tool("add_hatch", {"boundary_handles": [ctx["polyline"]]})
        handles = output_handles(receipt)
        if len(handles) != 1:
            raise RuntimeError("Hatch fixture did not return one native handle.")
        args["handle"] = ctx["bounded_hatch"] = handles[0]
        if name == "hatch_add_boundary":
            args["boundary_handles"] = [ctx["circle"]]
        elif name == "hatch_add_inner_loop":
            args["inner_handles"] = [ctx["inner_circle"]]
        elif name == "hatch_set_properties":
            args.update({"pattern_scale": 1.0, "pattern_angle": 0.0})
    if name in {"clear_selection_set", "delete_selection_set", "erase_selection_entities"}:
        args.update({"ss_name": ctx.get("selection_set", "MCP_VERIFY_SS")})
    if name in {"solid_boolean", "check_interference", "intersect_with"}:
        args.update({"target_handle": ctx.get("solid", ""), "tool_handle": ctx.get("solid2", ""),
                     "handle1": ctx.get("line", ""), "handle2": ctx.get("line2", "")})
    if name in {"solid_boolean"}:
        args.update({"operation": "union"})
    if name in {"check_interference"}:
        args.update({"handle1": ctx.get("solid", ""), "handle2": ctx.get("solid2", ""),
                     "create_solid": False})
    if name in {"intersect_with"}:
        args.update({"handle1": ctx.get("line", ""), "handle2": ctx.get("trim_cutter", ""),
                     "extend_option": 0})
    if name in {"add_region"}:
        args.update({"entity_handles": [ctx.get("polyline", "")]})
    if name in {"extrude_region"}:
        args.update({"region_handle": ctx.get("region", ""), "height": 5.0, "taper_angle": 0.0})
    if name in {"extrude_region_along_path"}:
        args.update({"region_handle": ctx.get("region", ""), "path_handle": ctx.get("path", "")})
    if name in {"revolve_region"}:
        args.update({"region_handle": ctx.get("region", ""), "axis_x": ctx["base_x"] + 85,
                     "axis_y": 75, "axis_z": 0, "dir_x": 0, "dir_y": 1, "dir_z": 0,
                     "angle": 360})
    if name in {"rotate_3d", "mirror_3d", "transform_entity", "slice_solid", "section_solid"}:
        args.update({"handle": ctx.get("solid", ""),
                     "axis_point1": [ctx["base_x"], 80, 0],
                     "axis_point2": [ctx["base_x"], 80, 10],
                     "axis_x1": ctx["base_x"], "axis_y1": 80, "axis_z1": 0,
                     "axis_x2": ctx["base_x"], "axis_y2": 80, "axis_z2": 10,
                     "angle": 15,
                     "p1": [ctx["base_x"], 80, 0],
                     "p2": [ctx["base_x"] + 1, 80, 0],
                     "p3": [ctx["base_x"], 81, 0],
                     "p1_x": ctx["base_x"], "p1_y": 80, "p1_z": 0,
                     "p2_x": ctx["base_x"] + 1, "p2_y": 80, "p2_z": 0,
                     "p3_x": ctx["base_x"], "p3_y": 81, "p3_z": 0,
                     "matrix": [[1, 0, 0, 1], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]})
    if name in {"select_by_fence"}:
        args.update({"points": [ctx["base_x"] - 5, -1,
                                ctx["base_x"] + 5, 1,
                                ctx["base_x"] + 15, -1]})
    if name in {"select_by_wpolygon", "select_by_cpolygon"}:
        bx = ctx["base_x"]
        args.update({"points": [bx - 5, -5, bx + 45, -5, bx + 45, 40, bx - 5, 40]})
    if name in {"set_entity_material"}:
        args.update({"handle": ctx.get("solid", ""), "material_name": ctx.get("material_name", "ByLayer")})
    if name in {"set_active_material"}:
        args.update({"material_name": ctx.get("material_name", "ByLayer")})
    if name in {"load_linetype"}:
        args.update({"name": "CENTER", "filename": "acad.lin"})
    if name in {"remove_hyperlink"}:
        args.update({"handle": ctx.get("hyperlink_line", ""), "index": 0})
    if name in {"draw_wipeout"}:
        args.update({"p1_x": ctx["base_x"], "p1_y": 210,
                     "p2_x": ctx["base_x"] + 12, "p2_y": 210,
                     "p3_x": ctx["base_x"] + 12, "p3_y": 218,
                     "p4_x": ctx["base_x"], "p4_y": 218})
    if name == "insert_minsert_block":
        args.update({"block_name": ctx.get("block_name", ""), "x": ctx["base_x"] + 35, "y": 90})
    if name in {"divide_entity"}:
        args.update({"handle": ctx.get("line", ""), "segments": 2})
    if name in {"create_block"}:
        args.update({"name": f"MCP_CREATED_BLOCK_{int(time.time())}",
                     "base_x": ctx["base_x"], "base_y": 0, "base_z": 0,
                     "entity_handles": [ctx.get("line", ""), ctx.get("circle", "")]})
    if name in {"insert_block"}:
        args.update({"name": ctx.get("block_name", ""), "x": ctx["base_x"] + 40, "y": 90})
    if name in {"explode_block"}:
        args.update({"handle": ctx.get("block_ref", "")})
    if name in {"insert_block_with_attributes"}:
        args.update({"block_name": ctx.get("attr_block_name", ""),
                     "x": ctx["base_x"] + 55, "y": 90,
                     "attributes": [{"tag": "TAG1", "value": "VALUE2"}]})
    if name in {"get_block_attributes", "set_block_attribute"}:
        args.update({"handle": ctx.get("attr_ref", ""), "tag": "TAG1", "value": "VALUE3"})
    # Several related tools share fixture builders but expose different keys.
    return {key: value for key, value in args.items() if key in props}


async def call_one(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    pythoncom.CoInitialize()
    try:
        start = time.time()
        payload = await _invoke(tool_name, args)
        elapsed = round(time.time() - start, 3)
        status = _status_for_payload(tool_name, payload)
        return {"tool": tool_name, "status": status, "elapsed": elapsed,
                "args": args, "result": payload}
    except Exception as exc:
        return {"tool": tool_name, "status": "exception", "args": args,
                "error_type": type(exc).__name__, "error": str(exc)}
    finally:
        pythoncom.CoUninitialize()


def run_child(tool_name: str, args_path: Path, include_risky: bool = False) -> int:
    if tool_name in DEFAULT_RISKY_TOOLS and not include_risky:
        status, reason = SKIP_TOOL_REASONS[tool_name]
        print(json.dumps({"tool": tool_name, "status": status, "reason": reason}))
        return 1
    args = json.loads(args_path.read_text(encoding="utf-8"))
    if not isinstance(args, dict):
        raise ValueError("--args-file must contain a JSON object.")
    if _SCRATCH_ENV in os.environ:
        result = asyncio.run(call_one(tool_name, args))
    else:
        # Retain manual --call-one use without dispatching into the user's current DWG.
        with _private_workspace():
            if tool_name not in list_tool_names():
                raise ValueError(f"Unknown or disabled tool: {tool_name}")
            ready, reason = probe_existing_autocad()
            if not ready:
                print(json.dumps({"tool": tool_name, "status": "paused_autocad_busy", "reason": reason}))
                return 2
            _create_scratch()
            result = asyncio.run(call_one(tool_name, args))
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0 if result["status"] == "ok" else 1


def _resume_results(output: Path, tools: list[Any], include_risky: bool) -> list[dict[str, Any]]:
    if not output.exists():
        return []
    payload = json.loads(output.read_text(encoding="utf-8"))
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list) or not all(
        isinstance(row, dict) and isinstance(row.get("status"), str) for row in results
    ):
        raise ValueError("Invalid smoke report. Choose another --output instead of overwriting it.")
    expected = [tool.name for tool in tools[:len(results)]]
    if [row.get("tool") for row in results] != expected or (
        include_risky and any(row["status"].startswith("skipped_") for row in results)
    ):
        raise ValueError("Previous report covers a different tool selection. Choose another --output.")
    while results and (results[-1]["status"].startswith("paused_") or results[-1]["status"] == "timeout"):
        results.pop()
    return results


@_private_workspace()
def run_driver(output: Path, limit: int | None, timeout: int,
               include_risky: bool = False, only: list[str] | None = None) -> int:
    if (limit is not None and limit <= 0) or timeout <= 0 or only == []:
        raise ValueError("--limit and --timeout must be positive. --only needs at least one tool.")
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    tools = asyncio.run(_list_tools())
    if only:
        wanted = set(only)
        unknown = wanted.difference(tool.name for tool in tools)
        if unknown:
            raise ValueError(f"Unknown or disabled tools: {', '.join(sorted(unknown))}")
        tools = [tool for tool in tools if tool.name in wanted]
    if limit:
        tools = tools[:limit]
    if not tools:
        raise ValueError("No tools are enabled for the selected profile.")
    results = _resume_results(output, tools, include_risky)
    completed = len(results)
    args_dir = output.parent / f"{output.stem}_args"
    args_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    scratch_created = False
    for index, tool in enumerate(tools, 1):
        if index <= completed:
            continue
        if tool.name in DEFAULT_RISKY_TOOLS and not include_risky:
            status, reason = SKIP_TOOL_REASONS[tool.name]
            result = {
                "tool": tool.name,
                "status": status,
                "reason": reason,
            }
            results.append(result)
            _write_results(output, results)
            print(f"[{index:03d}/{len(tools):03d}] {tool.name}: {status}")
            continue
        ready, ready_detail = probe_existing_autocad()
        if not ready:
            result = {
                "tool": tool.name,
                "status": "paused_autocad_busy",
                "reason": "Existing AutoCAD instance is not accepting COM calls; verification paused without opening a new process.",
                "detail": ready_detail,
            }
            results.append(result)
            _write_results(output, results)
            print(f"[{index:03d}/{len(tools):03d}] {tool.name}: paused_autocad_busy")
            return 2
        try:
            if not scratch_created:
                _create_scratch()
                scratch_created = True
            # Setup can write geometry before raising. Avoid replaying a partial setup.
            ctx = setup_context()
        except Exception as setup_error:
            result = {
                "tool": tool.name,
                "status": "paused_setup_failed",
                "reason": "Could not create helper geometry in the existing AutoCAD instance; verification paused.",
                "error_type": type(setup_error).__name__,
                "error": str(setup_error),
            }
            results.append(result)
            _write_results(output, results)
            print(f"[{index:03d}/{len(tools):03d}] {tool.name}: paused_setup_failed")
            return 2
        try:
            args = args_for_tool(tool, ctx)
        except Exception as exc:
            result = {
                "tool": tool.name,
                "status": "paused_args_failed",
                "reason": "Could not generate verifier arguments for this tool.",
                "error_type": type(exc).__name__,
                "error": str(exc),
                "context": ctx,
            }
            results.append(result)
            _write_results(output, results)
            print(f"[{index:03d}/{len(tools):03d}] {tool.name}: paused_args_failed")
            return 2
        args_file = args_dir / f"{index:03d}_{tool.name}.json"
        args_file.write_text(json.dumps(args, ensure_ascii=False, indent=2), encoding="utf-8")
        cmd = [sys.executable, str(Path(__file__).resolve()), "--call-one", tool.name,
               "--args-file", str(args_file)]
        if include_risky:
            cmd.append("--include-risky")
        started = time.time()
        try:
            proc = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace",
                                  timeout=timeout)
            line = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
            try:
                result = json.loads(line)
            except json.JSONDecodeError:
                result = None
            if (not isinstance(result, dict) or result.get("tool") != tool.name
                    or not isinstance(result.get("status"), str)
                    or (proc.returncode and result["status"] == "ok")):
                result = {
                    "tool": tool.name, "status": "harness_error",
                    "stdout": proc.stdout[-2000:], "stderr": proc.stderr[-2000:],
                    "returncode": proc.returncode,
                }
        except subprocess.TimeoutExpired as exc:
            result = {"tool": tool.name, "status": "timeout", "args": args,
                      "timeout": timeout, "stdout": (exc.stdout or "")[-1000:],
                      "stderr": (exc.stderr or "")[-1000:],
                      "reason": "The real AutoCAD call did not return before the timeout; verification paused to avoid cascading into a command prompt that may still be waiting for input."}
        result["wall_elapsed"] = round(time.time() - started, 3)
        result["context"] = ctx
        results.append(result)
        _write_results(output, results)
        print(f"[{index:03d}/{len(tools):03d}] {tool.name}: {result['status']}")
        if result["status"] == "timeout":
            return 2
    attempted = [row for row in results if not row["status"].startswith("skipped_")]
    return int(not attempted or any(row["status"] != "ok" for row in attempted))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "Uses the full profile unless CAD_MCP_TOOL_PROFILE is set. Existing reports resume by tool name. "
        "Use a new --output for a fresh run. Exit codes: 0 completed without call failures, "
        "1 tool or harness errors or all calls skipped, 2 paused or invalid command."
    ))
    parser.add_argument("--output", default=str(ROOT / "autocad_mcp_verify_results.json"))
    parser.add_argument("--limit", type=int)
    parser.add_argument("--timeout", type=int, default=25)
    parser.add_argument("--include-risky", action="store_true",
                        help="Also run tools that may block AutoCAD, alter global state, or show UI.")
    parser.add_argument("--only", nargs="+", help="Run only these tool names.")
    parser.add_argument("--call-one")
    parser.add_argument("--args-file")
    args = parser.parse_args()

    if bool(args.call_one) != bool(args.args_file):
        parser.error("--call-one and --args-file must be used together.")
    if args.include_risky:
        print("WARNING: --include-risky can change global settings and use real plot devices.", file=sys.stderr)
    try:
        if args.call_one:
            return run_child(args.call_one, Path(args.args_file), args.include_risky)
        return run_driver(Path(args.output), args.limit, args.timeout,
                          args.include_risky, args.only)
    except (ValueError, OSError, RuntimeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
