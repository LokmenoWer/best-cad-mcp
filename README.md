# best-cad-mcp

<!-- mcp-name: io.github.LokmenoWer/best-cad-mcp -->

[![PyPI](https://img.shields.io/pypi/v/best-cad-mcp?color=3775A9)](https://pypi.org/project/best-cad-mcp/)
[![Python](https://img.shields.io/pypi/pyversions/best-cad-mcp)](https://pypi.org/project/best-cad-mcp/)
![Platform](https://img.shields.io/badge/platform-Windows-0078D4)
[![License](https://img.shields.io/badge/license-MIT-2ea44f)](https://github.com/LokmenoWer/best-cad-mcp/blob/master/LICENSE)

**A local MCP server that helps an agent work carefully with real AutoCAD drawings.**

Drawing a line through COM is easy. The awkward part starts after that: which
entity did the agent actually select, did a dimension come from AutoCAD or from
a guess, and did a failed step get saved anyway?

best-cad-mcp exists to keep those questions answerable. It gives the agent real
handles, guarded multi-step plans, drawing-scoped validation, and visual exports
that can be checked before a DWG is called finished.

[简体中文](README.zh-CN.md) · [Install](#install) · [See real drawings](#see-what-it-makes) · [How it works](#how-a-drawing-session-works) · [Safety](#use-it-safely)

![Flange-coupling assembly generated in real AutoCAD through MCP](docs/images/live-flange-coupling-demo.png)

*This assembly came from a real AutoCAD session: 19 guarded phases, 163 CADPlan
steps, 91 model-space entities, and zero geometry issues in the final scan. The
client was deterministic, not a one-shot LLM demo. Here are the
[A3 PDF](examples/live-flange-coupling-demo/flange-coupling-assembly-readme-demo.pdf)
and the [full run report](examples/live-flange-coupling-demo/verification-report.json).*

## Why work this way?

An agent should not have to identify a circle by saying “the one near the upper
left.” It should be able to scan the drawing, get a handle, inspect that handle,
and edit exactly that object.

It also should not improvise a 40-step edit and save the result after step 12
fails. A CADPlan can be validated and dry-run first. Execution is explicit,
fail-fast, and followed by a fresh scan.

Finally, a green result should mean something. Dimensions retain native AutoCAD
measurements, validation belongs to one normalized document path, PDF output is
checked after it reaches disk, and a missing PNG is not dressed up as a
successful visual export.

AutoCAD remains the source of truth. SQLite lives outside the drawing and stores
scan results, semantic objects, constraints, and review history. No hidden
helper layers or little bits of agent memory are drawn into the DWG.

## See what it makes

These are files produced through local MCP clients and real AutoCAD, not
hand-drawn illustrations of what the output might look like.

- **Bearing housing, three views** — 90 steps, 81 entities, dimensions, hatches,
  and zero geometry issues. Open the [AutoCAD PNG](docs/images/readme-cad-real.png),
  the [DWG](docs/artifacts/readme-real-cad/bearing-housing-three-view.dwg), or
  the [CADPlan](docs/artifacts/readme-real-cad/cadplan.json).
- **Flange-coupling assembly** — half-section, end view, exploded schematic,
  eight-item BOM, and matching leaders. Open the [drawing image](docs/images/live-flange-coupling-demo.png),
  [DXF](examples/live-flange-coupling-demo/flange-coupling-assembly-final.DXF),
  or [reproduction guide](examples/live-flange-coupling-demo/README.md).
- **A4 flanged-hub detail** — eight phases and 46 steps on a landscape A4 sheet.
  The exported page measured 297.039 × 209.903 mm. Open the [drawing image](docs/images/a4-flanged-hub-detail.png),
  [A4 PDF](examples/a4-mechanical-detail/a4-flanged-hub-detail-showcase.pdf),
  or [reproduction guide](examples/a4-mechanical-detail/README.md).

The demos are marked `DEMO - NOT FOR MANUFACTURE`. They show the workflow and
its checks; they do not claim formal ISO, GB, ASME, or other standards approval.

### A useful VLM result includes “not sure”

On the A4 drawing, the model submitted five visual findings. Four resolved to
real handles. The fifth was a four-hole pattern whose claimed handles disagreed
with the geometry candidate, so it stayed ambiguous instead of being forced
into the semantic graph.

That is the behavior we want: a confident answer when the evidence agrees, and
an honest loose end when it does not.

You can inspect the [numbered overlay](docs/images/a4-flanged-hub-detail-vlm-overlay.png),
the [raw observation](examples/a4-mechanical-detail/vlm-review-observed.json),
and the [grounding and fusion report](examples/a4-mechanical-detail/vlm-verification.json).
The review itself does not modify the DWG.

## Install

You need Windows, Python 3.11+, a licensed AutoCAD (2020+ is recommended), and
an MCP client. AutoCAD and the MCP server must run as the same Windows user.

```powershell
python -m pip install --upgrade best-cad-mcp
```

For PNG overlays and visual review helpers, install the visual extra:

```powershell
python -m pip install --upgrade "best-cad-mcp[visual]"
```

For block-aware union area calculations, add the geometry extra:

```powershell
python -m pip install --upgrade "best-cad-mcp[geometry]"
```

Start AutoCAD and wait for it to become idle. For AutoCAD 2020 automation,
`acad.exe /Automation` gives the most reliable COM registration. Then run:

```powershell
cad-mcp-doctor --check-autocad
```

If the preflight is green, point your MCP client at `cad-mcp`.

### Codex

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

Restart Codex after editing its configuration and inspect the server with
`/mcp`. `CAD_MCP_WORKSPACE_ROOT` belongs to the CAD project, not to this source
repository.

### JSON-configured clients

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

<details>
<summary>Prefer to run from source?</summary>

```powershell
git clone https://github.com/LokmenoWer/best-cad-mcp.git
cd best-cad-mcp
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev,visual,geometry]"
.\.venv\Scripts\python.exe -m src.doctor --check-autocad
```

In source mode, start the server from the repository with `python -m src.server`.
Keep `CAD_MCP_WORKSPACE_ROOT` pointed at the separate CAD project being indexed.

</details>

## How a drawing session works

A useful first request is simply:

> Scan the active drawing. Do not edit anything yet. Show duplicate geometry and
> any dimensions you could not bind confidently.

Behind the scenes, a normal session looks like this:

1. **Check the runtime.** `check_runtime_environment(check_autocad=true)` should
   pass before live work.
2. **Scan before reasoning.** `scan_all_entities` reads the active DWG into the
   current document scope. Use full topology only when primitive relations need it.
3. **Inspect important targets.** CAD-IR, summaries, semantic detection,
   `explain_entity`, and dimension binding turn a pile of entities into something
   the agent can discuss.
4. **Plan multi-step edits.** `validate_cad_plan` and `dry_run_cad_plan` happen
   before `execute_cad_plan(..., allow_modify=true, transactional=true)`.
5. **Read the result again.** Rescan, validate, export a clean view or PDF, and
   save only when the operator actually wants to keep the changes.

For a one-off edit, a full plan may be unnecessary. Explain the handle, make the
precise handle-based edit, and read that handle back.

## What is in the toolbox?

The server covers the ordinary drafting surface: 2D and 3D geometry, layers,
blocks, attributes, hatches, text, dimensions, leaders, tables, layouts, and
PDF/DXF/DWF/image export.

On top of that, it adds the pieces that make agent work easier to supervise:

- handle-based edits and property readback;
- CAD-IR, semantic graphs, geometric constraints, and repair proposals;
- CADPlan variables, dependencies, captured handles, postconditions, and rollback
  attempts;
- clean raster exports, adaptive overlays, tile crops, and pixel/world mapping;
- one-image tracing through `ImageDrawingSpec`, calibration, and fidelity checks;
- block expansion and overlap-aware effective area quantities.

### The v1.9.1 fixes, in plain language

A few fixes are worth knowing about because they affect how much you can trust
a result:

- A numeric entity handle is never used as a missing dimension measurement.
- A 1:2 drawing keeps its native measurement and DIMLFAC evidence, including
  text overrides such as repeated-hole labels.
- Validation refuses to mix the active DWG with another drawing's old scan.
- PDF export checks the actual page for size, clipping, margins, and optional
  required text. AutoCAD 2020's window and custom-scale APIs are read back and
  the previous plot settings are restored.
- A failed CADPlan is an MCP error, not a successful call with bad news hidden
  inside. Temporary COM busy errors get one delayed retry on the failed step.
- View exports say `ready`, `degraded`, or `failed`, with separate CAD export,
  rasterization, overlay, and mapping stages. Stale raster files are not fresh
  visual evidence.
- Tables return real row heights, bounds, and collisions; multileaders and
  explicit/ByLayer lineweights have native readback; documents can be listed,
  locked-checked, and closed by full path.

The [v1.9.1 release notes](docs/releases/v1.9.1.md) have the complete list.

### Tool profiles

Start with `core`. It is the server default and covers normal guarded workflows
without presenting every specialized and compatibility tool at once.

| Profile | Tools | When to use it |
| --- | ---: | --- |
| `lean` | 120 | Common drawing and inspection tasks with a smaller tool surface |
| `core` | 217 | The default for normal, guarded CAD work |
| `full` | 328 | Specialized and legacy operations; opt in explicitly |

Set `CAD_MCP_TOOL_PROFILE=lean|core|full`. For finer control, use
`CAD_MCP_TOOLS_INCLUDE` and `CAD_MCP_TOOLS_EXCLUDE`.

## Use it safely

This is beta software. Use a copy of an important drawing and keep a person in
the loop for save, close, deletion, raw commands, and plan execution.

A few limits are worth remembering:

- Rollback uses AutoCAD undo marks and is best-effort. It is not a backup system.
- Dimension binding can remain ambiguous or unbound. Those cases stay `unknown`;
  they are not counted as satisfied or silently “repaired.”
- Plan/top model-space views are the strongest visual-grounding case. Twist is
  reported, non-plan views use an approximation, and complex paper-space
  viewports can reduce mapping confidence.
- SVG fallback output is useful for a person, but it is not a VLM-ready raster.
  Check the export stages and `visual_evidence_generated`.
- `required_text` needs extractable PDF text. SHX text may be plotted as vectors;
  use a TrueType style when that check matters.
- Large scans are bounded and can be truncated. Full topology costs more than
  summary topology on large drawings.
- Image tracing needs an agent-side VLM and reliable dimensional calibration.
  The server does not call a model provider behind your back.

The server writes its database to
`<CAD_MCP_WORKSPACE_ROOT>/.cad_mcp/workspace.db`. Logs, visual exports, and image
trace assets are written relative to the server working directory. AutoCAD is
still authoritative; rescan after changes made outside the server.

## When something goes wrong

**AutoCAD is open, but the server cannot connect.** Run
`cad-mcp-doctor --check-autocad`. Check the Windows account and privilege level,
and use `/Automation` with AutoCAD 2020.

**Validation reports `drawing_scope_mismatch`.** Activate the intended DWG and
run `scan_all_entities(clear_db=true)` again. The scan and the active full path
must describe the same document.

**The PDF is clipped or the title text is missing.** Regenerate after annotation
edits, check paper/orientation and plot-window coordinates, and use TrueType for
text that must be extracted from the PDF.

**The view export produced only SVG or reports a failed stage.** Inspect
`data.stages` and `snapshot.visual_evidence_generated`. Install `[visual]` for
raster overlays; on Windows, WMF conversion can use the native GDI+ path.

**A plan stopped because AutoCAD was busy.** Close modal prompts, wait for idle,
and inspect `com_retry` plus `rollback_status` before trying again. The executor
does not blindly repeat the whole batch.

**`cad-mcp.exe` is locked during an upgrade.** Use `list_open_documents`,
`close_drawing(filepath=...)`, and `get_drawing_lock_status` to find the owner.
`scripts/upgrade_cad_mcp.ps1` wraps stop, release-wait, hash-checked install,
backup, and restart into one script.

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

The opt-in live suite creates isolated test drawings and closes them. It does
not use a production DWG:

```powershell
$env:CAD_MCP_RUN_LIVE = "1"
python -m pytest -q -p no:faulthandler tests/test_p0_autocad_live.py tests/test_block_expansion_live.py
Remove-Item Env:CAD_MCP_RUN_LIVE
```

That run checks native 1:2 dimensions and binding, document scope, lineweights,
table layout and collisions, multileaders, fit and fixed-window A4 PDFs,
required title text, and raster/overlay alignment.

Contributions are welcome. Keep changes scoped, add a regression for behavior
changes, and preserve the basic rhythm: scan, plan, validate, execute, verify.
For agent comparisons, use the [agent loop experiment guide](docs/agent-benchmark.md)
and record real runs rather than treating synthetic grounding tests as model
benchmarks.

## Acknowledgements and license

The model-private annotation and pointer-style CAD context design was informed
by the public [Pointer-CAD](https://github.com/Snitro/Pointer-CAD) project and
paper. No Pointer-CAD source code is copied here.

MIT. See [LICENSE](LICENSE).
