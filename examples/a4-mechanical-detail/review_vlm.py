"""Run an agent-side VLM review over the live A4 demo through best-cad-mcp.

Prepare phase: open/scan the public demo and export a fresh mapped raster.
Submit phase: validate an agent-authored observation, ground it to real handles,
persist/fuse the findings, and retain engineering-review evidence. No DWG edit,
save, purge, or close operation is performed by this client.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client
from PIL import Image


ROOT = Path(__file__).resolve().parents[2]
DEMO_DIR = Path(__file__).resolve().parent
DWG_PATH = DEMO_DIR / "a4-flanged-hub-detail-local-showcase.dwg"
CONTEXT_PATH = DEMO_DIR / "vlm-review-context.json"
REPORT_PATH = DEMO_DIR / "vlm-verification.json"
WMF_PATH = DEMO_DIR / "a4-vlm-review.wmf"
DOCS_DIR = ROOT / "docs" / "images"
CLEAN_IMAGE_PATH = DOCS_DIR / "a4-flanged-hub-detail-vlm.png"
OVERLAY_IMAGE_PATH = DOCS_DIR / "a4-flanged-hub-detail-vlm-overlay.png"
FAILURE_RE = re.compile(r"(^\s*ERROR\b|\bfailed\b|失败|unknown tool|no drawing)", re.I)


def _unwrap(result: Any) -> Any:
    structured = getattr(result, "structured_content", None) or {}
    if isinstance(structured, dict) and structured:
        payload = structured.get("result", structured)
    else:
        payload = "\n".join(
            block.text for block in getattr(result, "content", [])
            if getattr(block, "type", None) == "text"
        )
    if isinstance(payload, str):
        try:
            return json.loads(payload)
        except json.JSONDecodeError:
            return payload
    return payload


async def _call(client: Client, name: str, arguments: dict[str, Any] | None = None) -> Any:
    print(f"MCP -> {name}", flush=True)
    result = await client.call_tool(name, arguments or {})
    payload = _unwrap(result)
    if getattr(result, "is_error", False):
        raise RuntimeError(f"{name} returned an MCP error: {payload}")
    if isinstance(payload, dict) and (
        payload.get("ok") is False or payload.get("success") is False
    ):
        raise RuntimeError(f"{name} failed: {payload}")
    if isinstance(payload, str) and FAILURE_RE.search(payload):
        raise RuntimeError(f"{name} failed: {payload}")
    return payload


def _server_parameters() -> StdioServerParameters:
    env = dict(os.environ)
    env.update({
        "CAD_MCP_TOOL_PROFILE": "core",
        "CAD_MCP_TOOLS_INCLUDE": ",".join([
            "open_drawing", "get_active_space_info", "get_vlm_findings",
            "explain_entity", "fuse_vlm_findings_into_semantic_graph",
            "analyze_engineering_drawing_stages",
        ]),
        "CAD_MCP_WORKSPACE_ROOT": str(DEMO_DIR),
        "CAD_MCP_LOG_PATH": str(DEMO_DIR / "cad_mcp.log"),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    python = ROOT / ".venv" / "Scripts" / "python.exe"
    return StdioServerParameters(
        command=str(python if python.exists() else Path(sys.executable)),
        args=["-m", "src.server"],
        cwd=ROOT,
        env=env,
    )


def _source_image(path: Path) -> dict[str, Any]:
    with Image.open(path) as image:
        width, height = image.size
    return {
        "path": path.relative_to(ROOT).as_posix(),
        "width": int(width),
        "height": int(height),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def _same_document(document: Any) -> bool:
    if not isinstance(document, dict):
        return False
    full_name = str(document.get("full_name") or "")
    if full_name:
        return Path(full_name).resolve() == DWG_PATH.resolve()
    return str(document.get("name") or "").casefold() == DWG_PATH.name.casefold()


async def _open_demo(client: Client) -> Any:
    document = await _call(client, "get_document_info", {})
    if not _same_document(document):
        await _call(client, "open_drawing", {"filepath": str(DWG_PATH)})
        document = await _call(client, "get_document_info", {})
    if not _same_document(document):
        raise RuntimeError(f"The A4 demo is not active: {document}")
    return document


def _write_json(path: Path, value: Any) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )


async def prepare() -> dict[str, Any]:
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    async with Client(
        stdio_client(_server_parameters()), mode="2026-07-28", read_timeout_seconds=180
    ) as client:
        preflight = await _call(client, "check_runtime_environment", {
            "check_autocad": True, "require_visual_export": True,
        })
        document = await _open_demo(client)
        scan = await _call(client, "scan_all_entities", {
            "clear_db": True,
            "detail_level": "minimal",
            "topology_detail": "summary",
            "capture_visual_geometry": True,
        })
        semantics = await _call(client, "detect_semantic_objects", {"domain": "mechanical"})
        await _call(client, "zoom_extents", {})
        exported = await _call(client, "export_view_image_with_mapping", {
            "filepath": str(WMF_PATH),
            "include_overlay": True,
            "include_entity_bboxes": True,
            "overlay_granularity": "entity",
            "overlay_style": "som",
            "include_tiles": False,
        })
        snapshot = (exported.get("data") or {}).get("snapshot") or {}
        clean = snapshot.get("vlm_image_path") or snapshot.get("clean_image_path")
        overlay = snapshot.get("overlay_image_path")
        if not clean or not Path(clean).exists() or not snapshot.get("vlm_ready"):
            raise RuntimeError(f"VLM raster is unavailable: {snapshot}")
        if not overlay or not Path(overlay).exists() or not snapshot.get("overlay_vlm_ready"):
            raise RuntimeError(f"VLM overlay is unavailable: {snapshot}")
        shutil.copy2(clean, CLEAN_IMAGE_PATH)
        shutil.copy2(overlay, OVERLAY_IMAGE_PATH)
        overlay_items_path = snapshot.get("overlay_items_path") or ""
        overlay_items = snapshot.get("overlay_items") or []
        context = {
            "schema_version": "A4VLMReviewContext/v1",
            "mcp_protocol": client.protocol_version,
            "prompt": "vlm_review_drawing/v3",
            "preflight_ok": preflight.get("ok") is True,
            "document": document,
            "scan": scan,
            "semantic_candidate_count": len(
                (semantics.get("data") or {}).get("semantic_objects") or []
            ),
            "snapshot": {
                key: snapshot.get(key)
                for key in (
                    "snapshot_id", "schema_version", "transform_confidence",
                    "limitations", "context_json_path", "overlay_items_path",
                )
            },
            "source_image": _source_image(CLEAN_IMAGE_PATH),
            "overlay_image": _source_image(OVERLAY_IMAGE_PATH),
            "overlay_item_count": len(overlay_items),
            "overlay_items_path": overlay_items_path,
            "next_step": "Inspect both PNGs and author a hash-locked VLM observation envelope.",
        }
        _write_json(CONTEXT_PATH, context)
        return context


async def submit(review_path: Path) -> dict[str, Any]:
    context = json.loads(CONTEXT_PATH.read_text(encoding="utf-8"))
    envelope = json.loads(review_path.read_text(encoding="utf-8"))
    review = envelope.get("review")
    if not isinstance(review, dict):
        raise ValueError("Review envelope must contain a review object.")
    expected_image = envelope.get("source_image") or {}
    actual_image = _source_image(CLEAN_IMAGE_PATH)
    if expected_image != actual_image:
        raise RuntimeError(
            f"Review image identity mismatch: expected {expected_image}, actual {actual_image}"
        )
    snapshot_id = str((context.get("snapshot") or {}).get("snapshot_id") or "")
    if not snapshot_id:
        raise ValueError("Review context has no snapshot_id.")

    async with Client(
        stdio_client(_server_parameters()), mode="2026-07-28", read_timeout_seconds=180
    ) as client:
        await _call(client, "check_runtime_environment", {
            "check_autocad": True, "require_visual_export": True,
        })
        await _open_demo(client)
        validation = await _call(client, "validate_vlm_review_output", {
            "review": review, "snapshot_id": snapshot_id,
        })
        submitted = await _call(client, "submit_vlm_review", {
            "snapshot_id": snapshot_id,
            "review": review,
            "source_model": "Kimi multimodal visual inspection of the real AutoCAD raster",
            "prompt_version": "vlm_review_drawing/v3",
            "top_k": 10,
        })
        stored = await _call(client, "get_vlm_findings", {
            "snapshot_id": snapshot_id, "limit": 100,
        })
        findings = (stored.get("data") or {}).get("findings") or []
        handles = sorted({
            str(handle)
            for finding in findings
            for handle in finding.get("grounded_handles") or []
            if handle
        })
        explanations = {}
        for handle in handles[:16]:
            explanations[handle] = await _call(client, "explain_entity", {"handle": handle})
        fusion = await _call(client, "fuse_vlm_findings_into_semantic_graph", {
            "min_confidence": 0.5,
        })
        engineering = await _call(client, "analyze_engineering_drawing_stages", {
            "snapshot_id": snapshot_id, "domain": "mechanical",
        })
        report = {
            "schema_version": "A4VLMVerification/v1",
            "mcp_protocol": client.protocol_version,
            "source_model": "Kimi multimodal visual inspection",
            "prompt_version": "vlm_review_drawing/v3",
            "snapshot_id": snapshot_id,
            "source_image": actual_image,
            "review_file": review_path.resolve().relative_to(ROOT).as_posix(),
            "validation": validation,
            "submitted": submitted,
            "stored_findings": findings,
            "grounded_entity_explanations": explanations,
            "semantic_fusion": fusion,
            "engineering_review": engineering,
            "dwg_modified_by_review": False,
        }
        _write_json(REPORT_PATH, report)
        return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--submit", type=Path, metavar="REVIEW_JSON")
    options = parser.parse_args(argv)
    if options.prepare:
        result = asyncio.run(prepare())
        print(json.dumps({
            "ok": True,
            "snapshot_id": result["snapshot"]["snapshot_id"],
            "context": str(CONTEXT_PATH),
            "clean_image": str(CLEAN_IMAGE_PATH),
            "overlay_image": str(OVERLAY_IMAGE_PATH),
        }, ensure_ascii=False, indent=2))
    else:
        result = asyncio.run(submit(options.submit))
        print(json.dumps({
            "ok": True,
            "snapshot_id": result["snapshot_id"],
            "finding_count": len(result["stored_findings"]),
            "statuses": {
                status: sum(
                    finding.get("status") == status
                    for finding in result["stored_findings"]
                )
                for status in sorted({
                    str(finding.get("status")) for finding in result["stored_findings"]
                })
            },
            "report": str(REPORT_PATH),
        }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
