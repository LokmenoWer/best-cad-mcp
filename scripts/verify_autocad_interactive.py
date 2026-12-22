"""Attended AutoCAD checks for a disposable DWG. Requires a visible desktop.

Pick only the circle when AutoCAD prompts. For preview, inspect the sheet,
exit with Escape in AutoCAD and confirm in the terminal. The virtual-device
case is optional. Use it only with Autodesk's DWF6 ePlot.pc3 file driver,
and choose a new .dwf path in the output folder if the driver prompts.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
import secrets
import sys
import tempfile

from mcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.check_files import _plot_vars, _require_device
from scripts.verify_autocad_capabilities import Check
from scripts.verify_design_workflow import require
from src.operation_result import output_handles


async def probe(cad, case):
    status = await cad.call("check_runtime_environment", check_autocad=True)
    require(status["ok"], "Start AutoCAD and wait for idle.")
    await cad.new("interactive-" + secrets.token_hex(4))
    print("Testing only", cad.path.name, flush=True)
    circle = await cad.circle(45, 45, 25)
    await cad.line(88, 25, 108, 70)
    await cad.invoke("zoom_extents")
    await cad.invoke("save_drawing")
    if case == "selection":
        print("Select only the circle in AutoCAD and press Enter.", flush=True)
        result = await cad.invoke("select_on_screen")
        require(output_handles(result) == [circle], result)
        checks = {"handle_matches": True}
    elif case == "preview":
        result = await cad.invoke("plot_preview", preview_type=1)
        print("Inspect the full preview and exit it with Escape in AutoCAD.", flush=True)
        answer = await asyncio.to_thread(input, "If the circle and line were both visible, enter yes here. ")
        require(answer.strip().lower() == "yes", "Preview not confirmed.")
        checks = {"operator_saw_both_entities": True}
    else:
        require(case == "virtual-device", case)
        device = "DWF6 ePlot.pc3"
        await _require_device(cad, device)
        settings = await _plot_vars(cad)
        print("Using", device, "only. Choose a fresh file in", cad.folder, flush=True)
        result = await cad.invoke("plot_to_device", plot_config=device)
        require(device in str(result), result)
        require(await _plot_vars(cad) == settings, "Plot variables changed.")
        checks = {"accepted_device": device, "plot_variables_restored": True}
    require((await cad.inspect())["entity_count"] == 2, "Source drawing changed.")
    return checks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--case", choices=["selection", "preview", "virtual-device"], required=True)
    args = parser.parse_args()
    if not sys.stdin.isatty():
        parser.error("This check needs a local terminal and an operator at the AutoCAD window.")
    print("A timeout will not dismiss an interactive AutoCAD prompt. Use Esc there to cancel.")
    input("Press Enter at this terminal when ready to operate AutoCAD. ")
    folder = args.output_dir.resolve()
    folder.mkdir(parents=True, exist_ok=False)
    report = {"case": args.case, "passed": False}
    with tempfile.TemporaryDirectory(prefix="cad-interactive-") as tmp:
        os.environ.update(
            CAD_MCP_WORKSPACE_ROOT=tmp,
            CAD_MCP_LOG_PATH=str(Path(tmp) / "check.log"),
            CAD_MCP_TOOL_PROFILE="full",
            CAD_MCP_TOOLS_INCLUDE="",
            CAD_MCP_TOOLS_EXCLUDE="",
            CAD_MCP_LOG_LEVEL="WARNING",
        )
        from src import server

        report["version"] = server.mcp.version

        async def run():
            async with Client(server.mcp, mode="2026-07-28", raise_exceptions=True, read_timeout_seconds=420) as client:
                cad = Check(client, folder)
                report["timeline"] = cad.timeline
                try:
                    report["checks"] = await probe(cad, args.case)
                finally:
                    if cad.active:
                        await cad.finish()
                report["passed"] = True

        try:
            asyncio.run(run())
        finally:
            logging.shutdown()
            (folder / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(args.case, "PASS", flush=True)


if __name__ == "__main__":
    main()
