# best-cad-mcp

<!-- mcp-name: io.github.LokmenoWer/best-cad-mcp -->

[![PyPI](https://img.shields.io/pypi/v/best-cad-mcp?color=3775A9)](https://pypi.org/project/best-cad-mcp/)
[![Python](https://img.shields.io/pypi/pyversions/best-cad-mcp)](https://pypi.org/project/best-cad-mcp/)
![Windows](https://img.shields.io/badge/platform-Windows-0078D4)
[![MIT](https://img.shields.io/badge/license-MIT-2ea44f)](https://github.com/LokmenoWer/best-cad-mcp/blob/master/LICENSE)

**Give your agent a drawing to inspect, a change to preview and a result it can measure in AutoCAD.**

[简体中文](README.zh-CN.md) · [Install](#install) · [Try the flange](#try-the-flange) · [Example drawings](#example-drawings) · [Test results](docs/validation-v1.10.0.md) · [Upgrade guide](docs/releases/v1.10.0.md)

> Enlarge the eight mounting holes from Ø9 to Ø10. Keep their centers fixed. Leave the rim, hub and bore alone.

In AutoCAD 2020, this request took **eight edits**. The server matched each hole to its native handle and scaled it about its own center. We saved the DWG, reopened it and measured every circle. All eleven handles survived. Asking for the same design again produced **zero edits**. [Inspect the recorded run](docs/evidence/v1.10.0/autocad.json).

![A3 AutoCAD assembly with a half section, end view, exploded view and parts table](docs/images/live-flange-coupling-demo.png)

*An earlier, larger assembly example, built in 19 phases with 163 CADPlan steps. [Open the A3 PDF](examples/live-flange-coupling-demo/flange-coupling-assembly-readme-demo.pdf) · [Read the run report](examples/live-flange-coupling-demo/verification-report.json)*

## Install

Use a Windows PC with Python 3.11+, a licensed desktop AutoCAD installation with COM support and an MCP client. Start AutoCAD under the same Windows account as the server and wait until it is idle.

```powershell
python -m pip install --upgrade best-cad-mcp
cad-mcp-doctor --check-autocad
```

Install `"best-cad-mcp[geometry,visual]"` for block-aware area calculations and raster review helpers. The server uses local stdio. The client supplies the agent and any vision model used for image review.

Choose an existing, writable CAD project folder. Replace `C:\CAD\Demo` below with its path. Restart your MCP client after changing the configuration.

<details open>
<summary>JSON client configuration</summary>

```json
{
  "mcpServers": {
    "best-cad-mcp": {
      "command": "cad-mcp",
      "env": {
        "CAD_MCP_TOOL_PROFILE": "agent",
        "CAD_MCP_WORKSPACE_ROOT": "C:\\CAD\\Demo"
      }
    }
  }
}
```

</details>

<details>
<summary>Codex configuration in config.toml</summary>

```toml
[mcp_servers.best-cad-mcp]
command = "cad-mcp"
cwd = 'C:\CAD\Demo'
startup_timeout_sec = 30
tool_timeout_sec = 120

[mcp_servers.best-cad-mcp.env]
CAD_MCP_TOOL_PROFILE = "agent"
CAD_MCP_WORKSPACE_ROOT = 'C:\CAD\Demo'
```

</details>

For the first session, try a read-only request.

> Confirm the active drawing, units and selection. Scan model space and identify any duplicate geometry or uncertain dimension bindings. Show the handles and explain your evidence. Leave the file unchanged.

## Try the flange

Start with an empty millimetre drawing in model space. The following request is for `compile_cad_workflow` **after** a complete `scan_all_entities`. All distances are in drawing units. The first hole starts 22.5° counterclockwise from the positive X axis.

```json
{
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
    "start_angle": 22.5
  }
}
```

| Task | What the agent does | Expected result |
| --- | --- | --- |
| Create | Inspect `result.data.plan`, call `validate_cad_plan`, then `dry_run_cad_plan` | Eleven circles and their final geometry checks |
| Execute | Send the approved plan to `execute_cad_plan` with `allow_modify=true` and a fresh `request_id` | Keep the returned `bindings` and `binding_id` together |
| Repeat | Compile the original spec against the updated scan | `status="satisfied"`, `plan=null` |
| Resize | Change `hole_diameter` to `10` and pass both saved binding fields beside `spec` | Eight scales, three features in `changes.keep` |
| Verify | Review and execute the delta, read back native properties, validate and save when authorized | Ø10 holes on the original 84 mm pitch circle |

The compiler supports `ring`, `bolt_circle`, `hole_grid` and `flange` in the world XY plane at zero elevation. These produce editable circles. A missing scan, uncertain match, occupied target or changed revision can block a plan. Inspect the drawing and compile again. Saving can change the drawing revision. After saving or reopening, rescan and compile the last known design to refresh the binding pair before another edit. Use `mode="create"` only for a known empty area because it skips matching.

For other geometry, compose a CADPlan with named outputs, dependencies and native checks. Try `get_tool_help(tool_name="cadplan.draw_circle")` for the exact arguments. The [architecture notes](docs/agent-architecture.md) explain how the client chooses a goal, how the server finds the next prerequisite and how to recover after an interrupted edit.

## Example drawings

These examples were produced with deterministic MCP clients and desktop AutoCAD. They illustrate drawing and verification techniques. Engineering approval is required before manufacturing.

| Drawing | What to inspect | Files |
| --- | --- | --- |
| Flange coupling | Section, end view, exploded layout, eight-item parts list and leaders | [A3 PDF](examples/live-flange-coupling-demo/flange-coupling-assembly-readme-demo.pdf) · [DXF](examples/live-flange-coupling-demo/flange-coupling-assembly-final.DXF) · [Reproduce](examples/live-flange-coupling-demo/README.md) |
| Bearing housing | Three views, native dimensions, hatching and hidden lines in 90 steps | [Preview](docs/images/readme-cad-real.png) · [DWG](docs/artifacts/readme-real-cad/bearing-housing-three-view.dwg) · [CADPlan](docs/artifacts/readme-real-cad/cadplan.json) |
| Flanged hub | A4 landscape plot measured at 297.039 × 209.903 mm | [Preview](docs/images/a4-flanged-hub-detail.png) · [PDF](examples/a4-mechanical-detail/a4-flanged-hub-detail-showcase.pdf) · [Reproduce](examples/a4-mechanical-detail/README.md) |

In the A4 visual review, four observations mapped to native handles. The proposed four-hole pattern disagreed with the geometric evidence and remained ambiguous. Compare the [numbered overlay](docs/images/a4-flanged-hub-detail-vlm-overlay.png), [model observations](examples/a4-mechanical-detail/vlm-review-observed.json) and [matching report](examples/a4-mechanical-detail/vlm-verification.json).

## Choose a tool profile

Set `CAD_MCP_TOOL_PROFILE` before startup. The example configuration selects `agent`.

| Profile | Tools | Best use |
| --- | ---: | --- |
| `agent` | 60 | Small tool list for inspection, drawing, planning and checks |
| `lean` | 122 | Frequent drafting and review work |
| `core` | 219 | Default when the variable is unset |
| `full` | 330 | Specialist and legacy operations |

`recommend_cad_tools` accepts English and Chinese. Check `structuredContent.route` for the next action. `CAD_MCP_TOOLS_INCLUDE` and `CAD_MCP_TOOLS_EXCLUDE` adjust discovery. Explicit exclusions also block those operations inside plans. A profile is a discovery setting. Grant write access only to trusted clients.

## Working with real drawings

- **Keep a copy.** Confirm the active path, space and units with the operator's intent. Review the exact handles before a destructive edit. A dry run validates arguments and dependencies without simulating AutoCAD.
- **Check the result.** Inspect MCP `isError`. Plans can check native properties before and after edits and protect specified properties in `preserve`. The default final validation compares new high or critical findings with the baseline. Review lower severity issues separately.
- **Recover from a timeout.** Look up `get_cad_plan_run` using the original request ID in the same drawing and thread. Check pending steps and inspect the DWG. An undo request is best effort. Verify restoration before continuing. Never replay an uncertain write blindly.
- **Read large drawings in pages.** Continue a scan with `scan_id` and `offset=next_offset` until complete. `build_drawing_ir` defaults to an overview and up to 50 entities. Filter by layer, handles or bounding box. Use `export_drawing_ir` for a JSON file and check its manifest. The default plan verification scan covers up to 100,000 entities.
- **Refresh after outside edits.** AutoCAD holds the live geometry. The server stores a local index, execution receipts and review state in `<CAD_MCP_WORKSPACE_ROOT>/.cad_mcp/workspace.db`. Keep the cache, logs and exports private. Back up an existing cache before upgrading.

<details>
<summary>Troubleshooting</summary>

| Symptom | First check |
| --- | --- |
| AutoCAD is open but disconnected | Run `cad-mcp-doctor --check-autocad --json`. Close modal dialogs and check the Windows account. AutoCAD 2020 also supports starting with `acad.exe /Automation`. |
| Handles or dimensions disagree | Check the full drawing path. Complete a new scan and inspect unresolved bindings before editing. |
| A PDF is clipped or text is missing | Regenerate after annotation changes. Check window, paper size and orientation. Use a TrueType style for extractable text. |
| A view only returned SVG | Check `data.stages` and `visual_evidence_generated`. Install the visual extra for raster helpers. Plan views give the most reliable pixel mapping. |
| The executable is locked during an upgrade | Stop the relevant client process. See the [Windows upgrade helper](scripts/upgrade_cad_mcp.ps1) for backup and restart options. |

</details>

## Develop and verify

```powershell
git clone https://github.com/LokmenoWer/best-cad-mcp.git
cd best-cad-mcp
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,geometry,visual]"
python -m ruff check src tests scripts prompts
python -m pytest -q -m "not autocad_com"
python scripts/verify_mcp_v2_stdio.py --profile agent
python scripts/benchmark_mcp.py --verify
```

To exercise real AutoCAD, use an idle session with a millimetre template. Choose a **new** output directory. The first command leaves two test DWGs and a JSON report. It deliberately tests a rejected edit and verifies the undo on its own drawing.

```powershell
python scripts/verify_design_workflow.py --output-dir .\build\flange-check
$env:CAD_MCP_RUN_LIVE = "1"
python -m pytest -q -m autocad_com tests/test_p0_autocad_live.py tests/test_block_expansion_live.py
Remove-Item Env:CAD_MCP_RUN_LIVE
```

The [validation report](docs/validation-v1.10.0.md) includes measurements, controls and limits. Use the [agent experiment guide](docs/agent-benchmark.md) to evaluate whole agent sessions.

## Acknowledgements and license

[Pointer-CAD](https://github.com/Snitro/Pointer-CAD) informed the design of private annotations and pointer-based drawing context. This repository contains no copied Pointer-CAD source.

[MIT license](LICENSE).
