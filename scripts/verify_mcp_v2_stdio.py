"""Smoke-test the installed/source cad-mcp entrypoint over real MCP stdio."""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client


MODERN_PROTOCOL = "2026-07-28"
LEGACY_PROTOCOL = "2025-11-25"
PROFILE_COUNTS = {"agent": 63, "lean": 125, "core": 222, "full": 331}
REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
FILE_BACKED_PROMPT_NAMES = (
    "copy_drawing_from_image",
    "precise_draw_from_spec",
    "recognize_components_from_image",
    "repair_drawing",
    "understand_existing_drawing",
    "vlm_review_drawing",
)


async def _verify_mode(
    params: StdioServerParameters,
    mode: str,
    image_path: Path,
    output_only: Path,
    profile: str,
) -> dict[str, Any]:
    async with Client(
        stdio_client(params),
        mode=mode,
        read_timeout_seconds=30,
    ) as client:
        tools = await client.list_tools()
        resources = await client.list_resources()
        prompts = await client.list_prompts()
        resource = await client.read_resource("cad://tool-selection")
        prompt = await client.get_prompt("cad_workflow_guide")
        specialized_prompts = {name: await client.get_prompt(name) for name in FILE_BACKED_PROMPT_NAMES}
        result = await client.call_tool(
            "recommend_cad_tools",
            {"intent": "draw a rectangle", "max_results": 3},
        )
        structured = await client.call_tool("build_drawing_ir", {"entity_limit": 1})
        routed = await client.call_tool("recommend_cad_tools", {"intent": "导出 PDF", "max_results": 1})
        route = await client.call_tool("recommend_cad_tools", {"intent": "生成修复方案", "drawing_state": "unscanned"})
        operation = await client.call_tool("get_tool_help", {"tool_name": "cadplan.draw_circle"})
        workflow = await client.call_tool(
            "compile_cad_workflow",
            {
                "mode": "create",
                "spec": {
                    "kind": "flange",
                    "center": [100, 80],
                    "layer": "M-FLANGE",
                    "outer_diameter": 116,
                    "hub_diameter": 54,
                    "bore_diameter": 40,
                    "pitch_diameter": 84,
                    "count": 8,
                    "hole_diameter": 9,
                    "start_angle": 22.5,
                },
            },
        )
        proposed = (workflow.structured_content or {}).get("result", {}).get("data", {})
        if workflow.is_error or proposed.get("step_count") != 11:
            raise RuntimeError(f"{mode} could not compile an offline flange: {workflow}")
        preview = await client.call_tool("dry_run_cad_plan", {"plan": proposed["plan"]})
        inspected = (preview.structured_content or {}).get("result", {}).get("data", {})
        if preview.is_error or len(inspected.get("dependency_graph", [])) != 11:
            raise RuntimeError(f"{mode} did not return eleven dependency nodes")
        if route.is_error or (route.structured_content or {}).get("route", {}).get("stage") != "scan":
            raise RuntimeError(f"{mode} did not identify the prerequisite scan")
        schema = (operation.structured_content or {}).get("plan_operation", {}).get("input_schema", {})
        if operation.is_error or set(schema.get("required", [])) != {"center_x", "center_y", "radius"}:
            raise RuntimeError(f"{mode} returned an incomplete nested operation contract")
        rejected = await client.call_tool("dry_run_cad_plan", {"plan": {"steps": [{"op": "draw_circle", "args": {}}]}})
        image = await client.call_tool("view_image", {"path": str(image_path)})

        with (REPOSITORY_ROOT / "pyproject.toml").open("rb") as config:
            expected_version = tomllib.load(config)["project"]["version"]
        version = client.server_info.version if client.server_info else None
        if (version is not None or mode == "legacy") and version != expected_version:
            raise RuntimeError(f"{mode} server advertised version {version}, expected {expected_version}")
        expected_protocol = MODERN_PROTOCOL if mode == MODERN_PROTOCOL else LEGACY_PROTOCOL
        if client.protocol_version != expected_protocol:
            raise RuntimeError(f"{mode} negotiated {client.protocol_version}, expected {expected_protocol}")
        if not tools.tools or not resources.resources or not prompts.prompts:
            raise RuntimeError(
                f"{mode} returned an empty MCP surface: "
                f"tools={len(tools.tools)} resources={len(resources.resources)} "
                f"prompts={len(prompts.prompts)}"
            )
        names = {tool.name for tool in tools.tools}
        if len(names) != PROFILE_COUNTS[profile] or any(not tool.annotations for tool in tools.tools):
            raise RuntimeError(f"{mode} unexpected {profile} profile or missing tool annotations ({len(names)})")
        if profile == "agent" and "send_command" in names:
            raise RuntimeError("The agent profile must not expose raw AutoCAD commands by default")
        if routed.is_error or "1. export_pdf " not in routed.content[0].text:
            raise RuntimeError(f"{mode} Chinese PDF routing did not return export_pdf")
        if not rejected.is_error:
            raise RuntimeError(f"{mode} an incomplete CADPlan passed dry-run")
        if result.is_error:
            raise RuntimeError(f"{mode} tool call failed: {result}")
        if not resource.contents or resource.contents[0].mime_type != "text/markdown":
            raise RuntimeError(f"{mode} resource read returned unexpected content")
        if not prompt.messages:
            raise RuntimeError(f"{mode} prompt read returned no messages")
        instructions = (client.instructions or "").strip()
        resource_text = resource.contents[0].text.strip()
        if "Closed-loop operating contract" not in resource_text:
            raise RuntimeError(f"{mode} tool-selection resource lacks the closed-loop contract")
        if instructions and instructions != resource_text:
            raise RuntimeError(f"{mode} server instructions differ from the tool-selection resource")
        workflow_text = prompt.messages[0].content.text
        if not workflow_text.startswith(resource_text):
            raise RuntimeError(f"{mode} workflow prompt does not include the tool-selection rules")
        registered_prompt_names = {item.name for item in prompts.prompts}
        missing_prompts = set(FILE_BACKED_PROMPT_NAMES) - registered_prompt_names
        if missing_prompts:
            raise RuntimeError(f"{mode} did not register prompts: {sorted(missing_prompts)}")
        for name, result_prompt in specialized_prompts.items():
            if len(result_prompt.messages) != 1:
                raise RuntimeError(f"{mode} prompt {name} returned unexpected messages")
            content = result_prompt.messages[0].content
            if content.type != "text":
                raise RuntimeError(f"{mode} prompt {name} did not return text")
            expected = (REPOSITORY_ROOT / "prompts" / f"{name}.md").read_text(encoding="utf-8").strip()
            if content.text != expected:
                raise RuntimeError(f"{mode} prompt {name} did not load its packaged markdown asset")
        if structured.is_error or not structured.structured_content:
            raise RuntimeError(f"{mode} structured tool call failed: {structured}")
        if structured.structured_content.get("result", {}).get("ok") is not True:
            raise RuntimeError(f"{mode} structured tool payload is invalid: {structured}")
        drawing = structured.structured_content["result"]["data"]["drawing_ir"]
        if set(drawing["sections"]) != {"overview", "entities"}:
            raise RuntimeError(f"{mode} default IR did not use the compact profile")
        if [block.type for block in image.content] != ["text", "image"]:
            raise RuntimeError(f"{mode} image tool returned unexpected content: {image}")
        if base64.b64decode(image.content[1].data) != image_path.read_bytes():
            raise RuntimeError(f"{mode} authorized input changed in transit")
        # The same valid PNG must not be readable by virtue of being in
        # the output directory. A read grant must not allow exporting over it.
        forbidden_target = str(image_path.with_suffix(".wmf"))
        denials = {
            "view_image": {"path": str(output_only)},
            "draw_raster_image": {"filepath": str(output_only), "insert_x": 1, "insert_y": 2},
            "prepare_image_trace": {"image_path": str(output_only)},
            "render_drawing_view": {"filepath": str(image_path)},
            "export_view_image_with_mapping": {"filepath": str(image_path)},
            "export_view_image": {"filepath": forbidden_target, "zoom_extents_first": True},
            "export_image": {"filepath": forbidden_target},
            "plot_to_file": {"filepath": forbidden_target},
        }
        for name, arguments in denials.items():
            if name not in names:
                continue
            refusal = await client.call_tool(name, arguments)
            text = " ".join(block.text for block in refusal.content if block.type == "text")
            if any(block.type == "image" for block in refusal.content) or "allowed image directories" not in text:
                raise RuntimeError(f"{mode} {profile} failed to enforce image access for {name}")
        untrusted = {
            "get_snapshot_image": {"snapshot_id": str(output_only), "which": "both"},
            "get_trace_source_image": {"image_id": str(output_only), "tile_id": "T001"},
            "render_drawing_view": {"filepath": str(output_only), "include_tiles": True},
        }
        for name, arguments in untrusted.items():
            if name in names:
                result = await client.call_tool(name, arguments)
                if any(block.type == "image" for block in result.content):
                    raise RuntimeError(f"{mode} {profile} returned unverified pixels from {name}")
        if (
            set(image_path.parent.iterdir()) != {image_path}
            or set(output_only.parent.iterdir()) != {output_only}
            or output_only.read_bytes() != image_path.read_bytes()
        ):
            raise RuntimeError(f"{mode} {profile} changed files during a rejected operation")

        return {
            "mode": mode,
            "profile": profile,
            "server_version": version,
            "routing_ok": True,
            "plan_contract_ok": True,
            "compiled_preview_steps": proposed["step_count"],
            "invalid_plan_rejected": True,
            "protocol_version": client.protocol_version,
            "tools": len(tools.tools),
            "resources": len(resources.resources),
            "prompts": len(prompts.prompts),
            "file_backed_prompts": len(specialized_prompts),
            "server_instructions_available": bool(instructions),
            "tool_selection_contract_ok": True,
            "tool_call_ok": True,
            "resource_read_ok": True,
            "prompt_read_ok": True,
            "structured_content_ok": True,
            "image_content_ok": True,
            "image_access_checked": sorted(names & (denials.keys() | untrusted.keys())),
        }


async def verify_stdio(
    *,
    command: str,
    args: list[str],
    cwd: Path,
    workspace_root: Path,
    profile: str = "lean",
) -> dict[str, Any]:
    workspace_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="vision-", dir=workspace_root) as folder:
        inputs = Path(folder) / "input"
        outputs = Path(folder) / "output"
        inputs.mkdir()
        outputs.mkdir()
        image_path = inputs / "fixture.png"
        image_path.write_bytes(
            base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        )
        output_only = outputs / image_path.name
        output_only.write_bytes(image_path.read_bytes())
        params = StdioServerParameters(
            command=command,
            args=args,
            cwd=cwd,
            env={
                "CAD_MCP_TOOL_PROFILE": profile,
                "CAD_MCP_TOOLS_INCLUDE": "",
                "CAD_MCP_TOOLS_EXCLUDE": "",
                "CAD_MCP_WORKSPACE_ROOT": str(workspace_root),
                "CAD_MCP_IMAGE_INPUT_ROOTS": str(inputs),
                "CAD_MCP_IMAGE_OUTPUT_ROOTS": str(outputs),
                "CAD_MCP_LOG_PATH": str(workspace_root / "cad_mcp.log"),
                "PYTHONDONTWRITEBYTECODE": "1",
            },
        )
        results = []
        for mode in (MODERN_PROTOCOL, "legacy"):
            results.append(await _verify_mode(params, mode, image_path, output_only, profile))
        return {"ok": True, "stdio": results}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify modern and legacy MCP protocols over real cad-mcp stdio.",
    )
    parser.add_argument("--profile", choices=PROFILE_COUNTS, default="lean")
    parser.add_argument(
        "--server-command",
        help="Installed cad-mcp executable. Defaults to python -m src.server.",
    )
    parser.add_argument(
        "--server-cwd",
        type=Path,
        help="Server working directory. Defaults to the repository root.",
    )
    parser.add_argument(
        "--workspace-root",
        type=Path,
        help="Isolated CAD metadata workspace. Defaults to a temporary directory.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    options = _build_parser().parse_args(argv)
    command = options.server_command or sys.executable
    args = [] if options.server_command else ["-m", "src.server"]
    cwd = (options.server_cwd or REPOSITORY_ROOT).resolve()

    if options.workspace_root:
        result = asyncio.run(
            verify_stdio(
                command=command,
                args=args,
                cwd=cwd,
                workspace_root=options.workspace_root.resolve(),
                profile=options.profile,
            )
        )
    else:
        with tempfile.TemporaryDirectory(prefix="best-cad-mcp-v2-stdio-") as tmp:
            result = asyncio.run(
                verify_stdio(
                    command=command,
                    args=args,
                    cwd=cwd,
                    workspace_root=Path(tmp),
                    profile=options.profile,
                )
            )

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
