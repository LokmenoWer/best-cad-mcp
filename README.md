# best-cad-mcp

<!-- mcp-name: io.github.LokmenoWer/best-cad-mcp -->

[![PyPI](https://img.shields.io/pypi/v/best-cad-mcp?color=3775A9)](https://pypi.org/project/best-cad-mcp/)
[![Python](https://img.shields.io/pypi/pyversions/best-cad-mcp)](https://pypi.org/project/best-cad-mcp/)
![Platform](https://img.shields.io/badge/platform-Windows-0078D4)
[![License](https://img.shields.io/badge/license-MIT-2ea44f)](https://github.com/LokmenoWer/best-cad-mcp/blob/master/LICENSE)

**A local, handle-first MCP server for agents that work with real AutoCAD drawings.**

Inspect a DWG, reason over structured geometry, plan guarded edits, validate the
result, and export visual evidence without hiding agent state inside the drawing.

[简体中文](https://github.com/LokmenoWer/best-cad-mcp/blob/master/README.zh-CN.md) · [Live examples](#live-autocad-examples) · [Install](#quick-start) · [Workflow](#the-guarded-workflow) · [Tool profiles](#tool-profiles) · [Safety](#safety-model) · [Limitations](#known-limitations)

![Flange-coupling assembly generated in real AutoCAD through MCP](docs/images/live-flange-coupling-demo.png)

*Real AutoCAD · 19 guarded phases · 163 CADPlan steps · 91 entities · 0 geometry
issues. Every phase was validated and dry-run before explicit execution and
rescanning. Download the [A3 PDF](examples/live-flange-coupling-demo/flange-coupling-assembly-readme-demo.pdf)
or inspect the [complete run evidence](examples/live-flange-coupling-demo/verification-report.json).*

> [!IMPORTANT]
> best-cad-mcp is beta software. It is designed for controlled local workflows
> where an operator can review plans and evidence, not unattended changes to
> valuable production drawings.

## Why best-cad-mcp

Most CAD automation stops at drawing primitives. Useful agent workflows also
need to know exactly **what** they are changing, **why** a target was selected,
and **whether** the result is correct.

| Handle-first control | Drawing understanding | Evidence before trust |
| --- | --- | --- |
| Scan real AutoCAD handles, query exact entities, and edit those handles instead of guessing from labels or pixels. | Build CAD-IR, semantic objects and graphs, dimension bindings, constraints, and validation reports in a local workspace. | Validate and dry-run CADPlans, execute explicitly, rescan, and compare structured and visual results. |

The server runs on the same Windows account as AutoCAD and communicates over
MCP stdio. It runs natively on the official MCP Python SDK 2.x, negotiates the
2026-07-28 protocol, and retains legacy client negotiation. AutoCAD remains the
source of truth; SQLite stores model-private context, scan results, and review
artifacts alongside the workspace. AutoCAD-facing tool calls are intentionally
serialized on one event-loop thread to preserve COM apartment safety.

## Live AutoCAD examples

**Real CAD output, not hand-authored SVGs.** All three images below come from a
local AutoCAD session through MCP, with source prompts, plans, and verification
reports published alongside them.

| Multi-view part | Complex assembly | Adaptive non-A3 sheet |
| --- | --- | --- |
| [![Bearing-housing views](docs/images/readme-cad-real.png)](docs/images/readme-cad-real.png) | [![Flange-coupling assembly](docs/images/live-flange-coupling-demo.png)](docs/images/live-flange-coupling-demo.png) | [![A4 flanged-hub detail](docs/images/a4-flanged-hub-detail.png)](docs/images/a4-flanged-hub-detail.png) |
| Front/top/section views, dimensions, hatches, and visual grounding. 90 steps, 81 entities, 0 geometry issues. | Half-section, end view, exploded schematic, eight-item BOM, and matching leaders. 19 phases, 163 steps, 129 semantic candidates. | A4 landscape detail with real dimensions and hatches. 8 phases, 46 steps; PDF measured at 297.039 x 209.903 mm. |
| [DWG](docs/artifacts/readme-real-cad/bearing-housing-three-view.dwg) · [CADPlan](docs/artifacts/readme-real-cad/cadplan.json) · [Validation](docs/artifacts/readme-real-cad/geometry-validation.json) | [DXF](examples/live-flange-coupling-demo/flange-coupling-assembly-final.DXF) · [A3 PDF](examples/live-flange-coupling-demo/flange-coupling-assembly-readme-demo.pdf) · [Report](examples/live-flange-coupling-demo/verification-report.json) · [Reproduce](examples/live-flange-coupling-demo/README.md) | [DXF](examples/a4-mechanical-detail/a4-flanged-hub-detail.DXF) · [A4 PDF](examples/a4-mechanical-detail/a4-flanged-hub-detail-showcase.pdf) · [Report](examples/a4-mechanical-detail/verification-report.json) · [Reproduce](examples/a4-mechanical-detail/README.md) |

The built-in `draw-assembly-diagrams` skill resolves user choices, existing
templates, and drawing evidence before asking only about unresolved material
decisions. It supports A0-A4, portrait/landscape, and configured custom sheets.
Model geometry stays true size while frames, title blocks, viewports, and plot
windows derive from the current sheet spec instead of copied demo coordinates.

These examples run deterministic MCP clients through the guarded workflow; they
are not presented as unscripted one-shot LLM generation. Drawings are marked
`DEMO - NOT FOR MANUFACTURE` and make no formal ISO, GB, ASME, or other
standards-compliance claim.

## Quick start

### Requirements

- Windows
- AutoCAD 2020 or newer recommended, installed and licensed
- AutoCAD and the MCP client running as the same Windows user
- Python 3.11 or newer
- An MCP-compatible local client

### Install the package

```powershell
python -m pip install --upgrade best-cad-mcp
cad-mcp-doctor --check-autocad
```

For rendered overlays and visual-review helpers:

```powershell
python -m pip install --upgrade "best-cad-mcp[visual]"
cad-mcp-doctor --check-autocad --require-visual-export
```

For overlap-free block-aware area quantities, install the optional Shapely
geometry integration:

```powershell
python -m pip install --upgrade "best-cad-mcp[geometry]"
```

Keep AutoCAD open, then configure your MCP client to launch `cad-mcp`.

### Codex

Codex supports both global `~/.codex/config.toml` and trusted,
project-scoped `.codex/config.toml` files. This minimal installed-package
configuration uses the curated `core` tool profile:

```toml
[mcp_servers.best-cad-mcp]
command = "cad-mcp"
cwd = 'C:\CAD\your-project'
enabled = true
startup_timeout_sec = 30
tool_timeout_sec = 120
default_tools_approval_mode = "writes"

[mcp_servers.best-cad-mcp.env]
CAD_MCP_TOOL_PROFILE = "core"
CAD_MCP_WORKSPACE_ROOT = 'C:\CAD\your-project'
```

Restart Codex after editing the file, then inspect the connected server with
`/mcp`. See the
[official Codex MCP configuration guide](https://developers.openai.com/codex/mcp)
for configuration scopes and current options.

### Claude Code and other JSON-configured clients

```json
{
  "mcpServers": {
    "best-cad-mcp": {
      "command": "cad-mcp",
      "env": {
        "CAD_MCP_TOOL_PROFILE": "core",
        "CAD_MCP_WORKSPACE_ROOT": "C:\\CAD\\your-project"
      }
    }
  }
}
```

Save this as `.mcp.json` in the CAD project root and start the client from that
project. `CAD_MCP_WORKSPACE_ROOT` should point to the CAD project being worked
on, not to this repository. With an installed package, setting both the process
`cwd` and workspace root to the project keeps runtime files together.

<details>
<summary>Install from source</summary>

```powershell
git clone https://github.com/LokmenoWer/best-cad-mcp.git
cd best-cad-mcp
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[visual,geometry]"
.\.venv\Scripts\python.exe -m src.doctor --check-autocad
```

For a source checkout, start `python -m src.server` from the repository or
set the MCP server `cwd` to the repository. Keep
`CAD_MCP_WORKSPACE_ROOT` pointed at the separate CAD project you want to
index.

</details>

## The guarded workflow

![Preflight, scan, dry-run, execute, and verify workflow](https://raw.githubusercontent.com/LokmenoWer/best-cad-mcp/master/docs/images/safe-workflow.svg)

1. **Preflight** — run `check_runtime_environment(check_autocad=true)` or
   `cad-mcp-doctor --check-autocad`; stop when the result reports `ok=false`.
2. **Scan** — run `scan_all_entities` before reasoning about an existing DWG.
   Use `topology_detail="full"` for primitive grounding or cross-entity profiles.
3. **Understand** — build CAD-IR, summarize the drawing, query semantics, and
   confirm important targets with `explain_entity`.
4. **Plan** — express multi-step changes as a CADPlan, then call
   `validate_cad_plan` and `dry_run_cad_plan`.
5. **Execute explicitly** — only after authorization and an acceptable dry-run,
   call `execute_cad_plan(..., allow_modify=true, transactional=true)`.
6. **Verify** — rescan, run geometric validation, export a clean view and
   overlay, and save only when the operator intends to persist the DWG.

For precise edits, prefer handles returned by AutoCAD over names inferred from
screenshots. For visual findings, treat grounding as evidence: confirm the
candidate entity and its geometry before changing it.

## What it can do

| Area | Representative capabilities |
| --- | --- |
| 2D drafting | Lines, polylines, curves, circles, regions, hatches, text, dimensions, leaders, tables, layers, blocks, and attributes |
| Editing | Move, copy, rotate, scale, mirror, offset, trim, extend, fillet, chamfer, arrays, properties, PickFirst current-selection inspection, and handle-targeted changes |
| Drawing understanding | SQLite scan, CAD-IR v2, summaries, semantic objects/graphs, constraints, dimension binding, validation, and repair proposals |
| Guarded automation | CADPlan variables, dependencies, captured handles, preconditions, postconditions, dry-runs, transactional execution, undo, and rollback attempts |
| Visual grounding | Clean exports, adaptive numeric overlays, pixel/world mapping, path and polygon grounding, tile crops, and VLM finding reconciliation |
| Image-to-CAD | ImageDrawingSpec tracing, calibration, fidelity checks, staged execution, and visual comparison against the source image |
| Mechanical drawings | Orthographic views, sections, hatches, centerlines, dimensions, BOMs, balloons, layouts, and assembly-oriented prompt/skill assets |
| 3D and output | 3D solids and operations, layouts, plotting, PDF/DXF/DWF/image export, and direct in-result image content |

### Block-aware quantities and effective area

`get_effective_entities` and `compute_effective_area` provide opt-in recursive
INSERT expansion without calling AutoCAD's mutating `.Explode()` or writing
virtual rows into the handle-keyed scan database. Virtual records retain
`root_insert_handle`, `source_handle`, and `block_path`; Layer `0` and `ByBlock`
properties inherit from the parent INSERT. Dynamic anonymous definitions are
read through their actual name while `EffectiveName` remains visible in the
path. Cycles, excessive depth, layouts, xrefs, and dimension blocks are skipped
with structured statistics or warnings.

```text
compute_effective_area(
  expand_blocks=True,
  layers=["STRUCT"],
  exclude_blocks=["*TITLE*"],
  unit_to_meters=0.001
)
```

The result includes `raw_sum_area` and, with `best-cad-mcp[geometry]` installed,
`effective_union_area` plus `overlap_area`. The union is position-aware: repeated
inserts at different locations stay distinct, while coincident model-space and
block geometry is counted once. Closed polylines (including bulges), circles,
full ellipses, and hatch loops are sampled with `chord_tolerance`; areas are
reported in the WCS XY projection. The default `expand_blocks=False` preserves
existing top-level query behavior.

### Tool profiles

The shipped client configs and examples recommend `core` because it keeps tool
selection reliable while covering normal guarded workflows. When the profile
environment variable is omitted, the Python server falls back to `full` for
backward compatibility.

| Profile | Tools | Intended use |
| --- | ---: | --- |
| `lean` | 118 | Smallest dependable surface for common drawing and inspection tasks |
| `core` | 215 | Recommended default for full guarded CAD workflows |
| `full` | 326 | Every registered tool, including specialized and legacy operations |

Select a profile with `CAD_MCP_TOOL_PROFILE=lean|core|full`. Fine-grained
allow/deny controls are also available through
`CAD_MCP_TOOLS_INCLUDE` and `CAD_MCP_TOOLS_EXCLUDE`.

## VLM + scanning: from seeing to real CAD handles

**Scanning establishes what an object is; VLM helps interpret what the sheet is
trying to communicate.** best-cad-mcp combines both evidence channels: real
entities, topology, and dimensions provide exact identity, while a clean raster
and numbered overlay provide visible semantics. Structured VLM findings still
pass schema validation, pixel-to-handle grounding, and conflict reconciliation.

This is an executed workflow, not a concept mockup. For the A4 sheet, the run
scanned **35 entities**, detected **37 rule-based semantic candidates**, emitted
**35 overlay IDs**, and submitted five findings after visual inspection. The
result was **4 grounded and 1 ambiguous**; only the four grounded findings were
fused into the SQLite semantic graph. The review did not modify the DWG.

| Actual AutoCAD PNG inspected by the model | Real handle overlay from the same snapshot |
| --- | --- |
| ![A4 source raster used for visual review](docs/images/a4-flanged-hub-detail-vlm.png) | ![Numbered overlay covering 35 real entities](docs/images/a4-flanged-hub-detail-vlm-overlay.png) |

| Visual finding | Grounding result |
| --- | --- |
| Central through-bore, overlay `E014` | `grounded` → real circle handle `2A1` |
| Upper section region, overlay `E023` | `grounded` → hatch handle `2AA` |
| Lower section region, overlay `E024` | `grounded` → hatch handle `2AB` |
| Lower-right title-block region | `grounded` → border handle `296` |
| Four-hole pattern | retained as `ambiguous`, not fused |

The hole pattern shows why fail-closed reconciliation matters: the model claimed
four hole handles, while the bbox candidate resolved to a different single
circle. The system preserved that conflict instead of manufacturing a higher
success rate. The [observation JSON](examples/a4-mechanical-detail/vlm-review-observed.json)
is locked to the source image dimensions and SHA-256. The
[verification report](examples/a4-mechanical-detail/vlm-verification.json)
retains candidates, grounding, handle explanations, and semantic fusion. The
[review client](examples/a4-mechanical-detail/review_vlm.py) uses MCP only and
does not drive COM directly.

The bearing-housing example separately retains its 90-step CADPlan, 81 entities,
zero-issue geometry validation, and coordinate evidence. Its refreshed mapping
has a maximum origin error of `1.869 px` within the explicit `2 px` threshold:
[alignment check](docs/artifacts/readme-real-cad/view-alignment-check.json) ·
[CADPlan dry-run](docs/artifacts/readme-real-cad/cadplan-dry-run.json) ·
[geometry validation](docs/artifacts/readme-real-cad/geometry-validation.json).

### Copy a mechanical drawing from one image

The full path separates non-mutating understanding from the one explicitly
authorized DWG modification stage, then closes with a rescan and visual diff.
This README does not present a generated flow illustration as trace evidence;
a real run should retain the source raster, `ImageDrawingSpec`, validated and
dry-run CADPlan, resulting DWG, and final AutoCAD export.

A typical tracing loop is:

1. call `prepare_image_trace(image_path, domain="mechanical")`;
2. use `prepare_visual_semantic_context` and `get_trace_source_image` to inspect
   global and tiled source images;
3. produce `ImageDrawingSpec/v1`, echoing each observed image's
   `source_ref_template` for measured coordinates;
4. call `validate_image_drawing_spec`, then `submit_image_drawing_spec`;
5. call `compile_image_spec_to_cad_plan`;
6. call `validate_image_fidelity_contract(spec, cad_plan)`;
7. call `validate_cad_plan`, then `dry_run_cad_plan`;
8. only after authorization, call
   `execute_cad_plan(..., allow_modify=true, transactional=true)`;
9. rescan, validate, and compare the final AutoCAD export with the source.

Do not execute a trace just because its JSON is valid. Check view count,
symmetry, dimensions, centerlines, hole placement, and source/render fidelity
first.

## Visual grounding in v1.6

Version 1.6 adds drawing-level topology for boundaries assembled across
multiple entities, including line-line and supported line-curve intersections
plus closed-loop profiles. Use `scan_all_entities(topology_detail="full")` when
primitive relations are required. Grounding now carries real path/polygon
geometry, multiple-handle candidates, adaptive overlays, and tile-aware
pixel/world contracts.

This improves selection quality on mechanical profiles, but it does not make
vision infallible. Important edits should still follow:

```text
visual finding -> grounding candidates -> explain_entity -> handle-targeted edit
```

The default VLM review prompt is `vlm_review_drawing/v3`. Snapshot schema
versions are returned in tool results; overlay schema versions are stored in
the referenced sidecars so strict consumers can detect contract changes.

## Safety model

- Read and scan before editing an existing drawing.
- Keep raw command execution, deletion, purge, audit, save, close, and
  `execute_cad_plan` behind explicit client approval.
- Validate and dry-run plans before modification.
- Use returned handles and structured geometry for exact targets.
- Rescan after modifications; do not rely on stale SQLite rows.
- Keep model-private notes and spatial annotations in `.cad_mcp/`, not in
  visible DWG geometry, XData, or hidden layers.
- Treat saving and closing as separate operator decisions.
- Treat top/plan model-space views as the strongest grounding case. View twist,
  custom UCS, 3D geometry, and complex layout viewports can reduce confidence.

Transaction and rollback support reduce risk but cannot guarantee recovery from
every AutoCAD or COM failure. Work on copies when the drawing is valuable.

## Known limitations

- **View grounding is exact only for plan/top model-space views.** An
  untwisted plan view gives numerically stable world↔pixel mapping. View
  twist is included and flagged; non-plan and 3D views fall back to a 2D
  plan-view approximation with `transform_confidence=low` and explicit
  warnings; paperspace/layout viewport mapping is not fully supported. Carry
  returned `limitations` and confidence forward instead of claiming exact
  grounding in those cases.
- **Raster overlays need the `[visual]` extra.** Without Pillow/cairosvg the
  overlay degrades to an SVG fallback with a warning; WMF exports rely on the
  native Windows GDI+ conversion path.
- **Dimension binding is heuristic.** Dimensions are matched to candidate
  geometry with evidence and confidence; ambiguous or unbound dimensions stay
  `unknown` by design and are never reported as falsely satisfied.
- **Semantic detection is deterministic and rule-based.** Richer objects
  (slots, bolt-circle patterns, walls, doors, wires, title blocks, BOM
  tables) are reported as candidates with confidence, not guaranteed
  classifications, and no external model runs inside the server.
- **CADPlan executes a fixed operation set.** Advanced 3D solids, boolean
  operations, trim/extend, layout editing, plotting, and save/open are not
  plan operations; use the direct MCP tools for those.
- **Rollback is best-effort.** Transactional execution uses AutoCAD undo
  marks (`StartUndoMark`/`EndUndoMark` + undo); it cannot guarantee recovery
  from every COM or AutoCAD failure, and a failed plan always reports
  `completed_steps` for inspection.
- **Scans are bounded.** `scan_all_entities` honors `max_entities` and
  reports `truncated` when the drawing exceeds the cap; `topology_detail="full"`
  is expensive on large drawings, so use summary topology by default.
- **Image tracing depends on the agent-side VLM and calibration.** The server
  prepares, validates, compiles, and enforces fidelity; it never calls a
  model provider. Without reliable dimension calibration, traced drawings
  carry a scale warning and must not be claimed as true engineering scale.
- **Windows + AutoCAD COM only.** Tool calls are serialized on one COM
  thread, the server must run on the same Windows account as AutoCAD, and
  hosted CI cannot exercise live COM paths — live smoke benchmarks run
  locally via `scripts/verify_cad_understanding_workflow.py`.

## Workspace and data

`CAD_MCP_WORKSPACE_ROOT` controls
`<workspace>/.cad_mcp/workspace.db`. The default log, visual exports, and image
trace assets are written relative to the MCP process `cwd` as `cad_mcp.log`,
`cad_visual_exports/`, and `cad_image_traces/`.

External CAD projects are not ignored automatically. Add these entries to the
project's `.gitignore` when it is a Git repository:

```gitignore
.cad_mcp/
cad_mcp.log
cad_visual_exports/
cad_image_traces/
```

The database helps connect turns and tools, but AutoCAD remains authoritative.
If a drawing changes outside the server, scan it again before using stored
entities. A warning about a legacy root `autocad_data.db` means an older
database exists; verify migration, then archive it separately.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Server fails to import after upgrading | Run `cad-mcp-doctor --json` with the same Python environment used by the client. best-cad-mcp 1.7+ requires MCP Python SDK `>=2,<3`; upgrade the package/environment and restart the client if `mcp_sdk_version` is blocked. |
| AutoCAD is open but unavailable | Run `cad-mcp-doctor --check-autocad`; make sure both processes use the same Windows account and privilege level. |
| Server starts with too many tools | Set `CAD_MCP_TOOL_PROFILE=core` or `lean`, then restart the client. |
| Visual export is unavailable | The `[visual]` extra provides Pillow for raster overlays. On Windows, AutoCAD WMF uses the native GDI+ fallback; ImageMagick/Wand, Inkscape, or LibreOffice provide alternate paths. Check `get_vision_capabilities()` and `wmf_to_png_available`; PDF can also be rasterized externally. |
| Queries return stale entities | Activate the intended drawing and rerun `scan_all_entities`. |
| MCP server starts in the wrong folder | Set server `cwd` to the source checkout only when developing; set `CAD_MCP_WORKSPACE_ROOT` to the CAD project. |
| A plan is rejected | Run `validate_cad_plan`, inspect the exact failing step, and dry-run again after correcting it. |

For machine-readable diagnostics:

```powershell
cad-mcp-doctor --json
```

## Development

```powershell
git clone https://github.com/LokmenoWer/best-cad-mcp.git
cd best-cad-mcp
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,visual,geometry]"
python -m pytest -q -m "not autocad_com"
```

Release publication validates the version, runs the non-COM suite (reserving
the `autocad_com` marker for local live-CAD checks), verifies native modern and
legacy MCP stdio, builds and clean-installs the wheel, checks it with Twine,
publishes to PyPI, and then publishes the MCP server metadata. Live AutoCAD
preflight and CADPlan checks must be run locally because hosted runners do not
have AutoCAD.

Contributions are welcome. Please keep changes scoped, add regression tests for
behavior changes, and preserve the scan → plan → validate → verify safety model.

For model comparisons, use the [agent loop experiment guide](docs/agent-benchmark.md)
to freeze the drawing, source, skill and prompts and record independently reviewed
live runs. The offline ledger keeps pending results unknown and does not treat
synthetic grounding tests or deterministic demo plans as model evaluations.

## Acknowledgements

The model-private annotation and pointer-style CAD context design was informed
by the public [Pointer-CAD](https://github.com/Snitro/Pointer-CAD) project and
paper. No Pointer-CAD source code is copied into this repository.

## License

MIT. See [LICENSE](https://github.com/LokmenoWer/best-cad-mcp/blob/master/LICENSE).
