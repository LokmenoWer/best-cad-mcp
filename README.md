<!-- mcp-name: io.github.LokmenoWer/best-cad-mcp -->

**English** · [简体中文](https://github.com/LokmenoWer/best-cad-mcp/blob/master/README.zh-CN.md)　|　[Install](#install) · [Try the demo](https://github.com/LokmenoWer/best-cad-mcp/releases/download/v1.10.0/P018.html) · [Open the drawing](https://github.com/LokmenoWer/best-cad-mcp/blob/master/examples/planetary-drive/orbit-10.pdf) · [Demo measurements](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/validation-v1.10.0.md) · [v1.11.0 release notes](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/releases/v1.11.0.md)

[![best-cad-mcp v1.10.0 for AutoCAD. Exploded illustration of a planetary drive, with a callout to one of eight mounting holes.](https://raw.githubusercontent.com/LokmenoWer/best-cad-mcp/master/docs/images/orbit-hero.jpg)](https://github.com/LokmenoWer/best-cad-mcp/blob/master/examples/planetary-drive/README.md)

**best-cad-mcp connects an AI agent to desktop AutoCAD on Windows.** The agent can inspect the open drawing, propose edits to specific objects, then measure what AutoCAD actually saved.

> Enlarge the eight mounting holes in the end cover from Ø9 to Ø10 mm. Keep the centers, counterbores, gear teeth and parts list in place.

We ran that change on a **525-entity DWG** in AutoCAD 2020. The compiler produced eight edits, each centered on an existing circle. An independent comparison of the two DXF exports found that only the eight radii changed in the model geometry.

![The eight native circle handles 98 through 9F on the end cover. Detail 98 overlays the original Ø9 circle and final Ø10 circle at the same center.](https://raw.githubusercontent.com/LokmenoWer/best-cad-mcp/master/docs/images/orbit-proof.png)

| What we checked | Result |
| --- | --- |
| Which circles changed? | `98` through `9F`. No handles added or removed. |
| Did a hole move? | Maximum center shift **0 mm** across all eight holes. |
| What stayed the same? | **517 other entities** by the compared fields, including all 60 cells in the native table. |
| What if the agent repeats the task? | After saving, closing and reopening the DWG, the compiler returned `satisfied` with **0 steps**. |

[Before DWG](https://github.com/LokmenoWer/best-cad-mcp/blob/master/examples/planetary-drive/orbit-09.dwg) · [After DWG](https://github.com/LokmenoWer/best-cad-mcp/blob/master/examples/planetary-drive/orbit-10.dwg) · [Native measurements](https://github.com/LokmenoWer/best-cad-mcp/blob/master/examples/planetary-drive/verification.json) · [Independent DXF comparison](https://github.com/LokmenoWer/best-cad-mcp/blob/master/examples/planetary-drive/dxf-verification.json)

**What happens if the edit stops halfway?** [Download the offline demo](https://github.com/LokmenoWer/best-cad-mcp/releases/download/v1.10.0/P018.html), open it in a browser and choose **Resume an edit**. The third hole was finished even though the agent never confirmed it. Toggle any hole to see which edits remain. The page replays [256 offline compiler runs](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/evidence/v1.10.0/feature-recovery.json) using measurements from these two drawings. You can also [download the whole example](https://github.com/LokmenoWer/best-cad-mcp/releases/download/v1.10.0/P018-drawings.zip).

## Install

Start a licensed desktop AutoCAD with ActiveX support. Run the server on the same Windows account with Python 3.11 or later. Your MCP client supplies the model. The server communicates over local standard input and output.

```powershell
python -m pip install --upgrade "best-cad-mcp[geometry,visual]==1.11.0"
cad-mcp-doctor --check-autocad
```

The extras enable raster review and overlap-aware area calculations. The base package supports drawing and editing. Point the client at an **existing, writable project directory** in place of `C:\CAD\Demo`. Restart the client after configuring it. For a pip upgrade, rerun the two commands above and restart the client.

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

<details>
<summary>Codex configuration and executable discovery</summary>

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

If the client cannot start `cad-mcp`, run `(Get-Command cad-mcp).Source` in PowerShell. Set `command` to that absolute executable path. Use double backslashes in JSON. Close any modal AutoCAD dialogs before running the doctor again.

</details>

**Try a read-only request first.** Select a dimension in AutoCAD, then ask the agent to report the active DWG, the selected handle, its measured value and any text override. Have it leave the drawing unchanged.

## Review geometry before editing

**New in v1.11.0.** If someone moved a hole after the last scan, rescan and use a diameter-only patch to keep the new center. A plan can also read a dimension from existing geometry and check it again before writing. If a write stops midway, review the recorded steps and rescan before deciding what remains.

The [tested CADPlan examples](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/reviewed-cad-plans.md) cover a circle-center line, a dimension with signed offset, a parameterized baffle and recovery after a lost receipt. Existing coordinate calls and ordinary plans keep their original arguments.

- After a complete scan, use `geometry_refs` with step `ref_args`, or opt into bounded `parameters` and `derived`. Validate, then dry-run. When preview returns `data.reviewed_plan`, review its sources and targets and pass that object unchanged with explicit write permission and a fresh request ID.
- All four profiles support `explain_entity(handle, include_validity=true)`. A suggested replacement edge needs explicit confirmation and a new preview. Private annotation updates are available in `lean`, `core` and `full`.
- Use `compile_cad_workflow` with a complete binding map and `patch` to change only selected diameters. After a failure, inspect `get_cad_plan_run`, confirm execution has stopped and rescan. A verified bound design can use `replan_from` for a new, read-only proposal.
- **Regenerate old radius and diameter constraint repairs** that lack plan-level circle checks. Earlier proposals cannot verify that the original center stayed put. Ordinary handwritten scales still accept any valid pivot.

The [client upgrade report](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/evidence/v1.11.0/client-upgrade.json) lists the optional arguments added since v1.10.4. Tool names and profile membership are unchanged.

## What changed in v1.10.4

Image tools now use [separate directories for reference images and exports](#set-image-directories). After upgrading, restart the server and export a fresh view before requesting a snapshot. Offline WMF mapping still returns coordinates. Check `visual_evidence_generated` before using a view as visual evidence.

## What changed in v1.10.3

Hatch area calculations now count both regions when they share an edge or corner. If you used earlier totals for these hatches, recalculate them after upgrading. AutoLISP commands also keep nearby coordinates such as `1000000.000001` and `1000000.000002` distinct.

## What changed in v1.10.2

Save verified dimension references with `bind_all_dimensions` and reuse them after rescanning a copy. Datum labels such as `A-B` no longer count as architectural layer names. [Drawing checks](#review-open-profiles-and-dimensions-across-features) now cover circles and arcs inside declared text boxes, count each duplicate line once and protect hatch boundaries. [Scan and PDF diagnostics](#inspect-classification-scans-and-plots) show what was checked.

## What changed in v1.10.1

Open polylines now go to manual review by default. If your workflow closes profiles, pass the confirmed handles in `boundary_handles`. See [drafting examples](#review-open-profiles-and-dimensions-across-features) for dimensions across features, annotation clearances and table formatting.

## What changed in v1.10.0

### Edit the feature you meant

A design request now has a result the agent can check. `compile_cad_workflow` compares the requested geometry with a complete scan. It can propose creation, change the features that differ, report that the design already matches, or stop on an uncertain match.

For the cover, the feature map binds a name such as `hole_003` to a native handle in **one drawing revision**. The same handle can exist in a different DWG. In a [deliberate wrong-file test](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/validation-v1.10.0.md), the server rejected a saved copy with identical handles.

**Preview and execute with the same short reference.** With `compact=true` the server holds the complete plan so the agent can pass it between tools without retyping coordinates. In the eight-hole example the `plan` argument fell from [5,191 bytes to 83](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/validation-v1.10.0.md#plan-size-and-review). The preview still shows every step. References last up to 30 minutes in the original server, drawing, conversation, thread and scan. A full cache can evict them sooner.

<details>
<summary>Reproduce the eight-hole edit with the public tools</summary>

Open a working copy of [orbit-09.dwg](https://github.com/LokmenoWer/best-cad-mcp/blob/master/examples/planetary-drive/orbit-09.dwg). In AutoCAD, switch to the Model tab and confirm the drawing uses millimetres. Run `scan_all_entities` with `detail_level="standard"` to completion and pass this request to `compile_cad_workflow`.

```json
{
  "spec": {
    "kind": "flange",
    "center": [339.5, 184],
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

1. Require `status="satisfied"`. Retain the returned `bindings` and `binding_id` together.
2. Set `spec.hole_diameter` to `10`. Call `compile_cad_workflow` again with `"compact": true` and both original binding fields alongside `spec`. Look for eight updates and three unchanged circles in `data.changes`.
3. Pass the returned `data.plan` unchanged as `plan` to `validate_cad_plan` and `dry_run_cad_plan`. Inspect the handle, center and factor in each of the eight `scale_entity` steps. The [example client](https://github.com/LokmenoWer/best-cad-mcp/blob/master/examples/planetary-drive/generate_demo.py) checks that the compiler included the rim, bore and hub in `preserve`. To see the eight targets in AutoCAD, repeat `dry_run_cad_plan` with `"target_display": "show"` beside `plan`. Use `"clear"` to remove the temporary highlight. The display leaves the objects’ colors intact.
4. Once approved, send the plan to `execute_cad_plan` with `allow_modify=true` and a fresh `request_id`. Read back the objects. Save to a new DWG. With the `agent` profile, close and reopen that file in AutoCAD. Rescan, then compile just the updated Ø10 `spec`. The new file has its own bindings. Expect `satisfied` and no further edits.
5. If the call times out, reconnect in the same workspace, conversation and thread. Run `get_document_info` to confirm the original drawing, then call `get_cad_plan_run` with the original request ID. Once execution has stopped, measure the holes, verify any undo and rescan. Recompile with the original bindings and Ø10 target. Use a fresh request ID only for approved remaining work.

The built-in recipes create circles for `flange`, `ring`, `bolt_circle` and `hole_grid` in world XY at zero elevation. For other shapes use a CADPlan with named outputs, dependencies and checks. The [P-018 generator](https://github.com/LokmenoWer/best-cad-mcp/blob/master/examples/planetary-drive/README.md) shows how both approaches work together.

</details>

### Where do you resume after a missing receipt?

On a disposable copy, we made the third check fail with automatic rollback disabled, then switched to a new MCP process. `get_cad_plan_run` confirmed just two steps. Measuring the holes in AutoCAD showed that the third hole, `9A`, was already Ø10. Repeating that step would have enlarged it again.

![Two confirmed steps, three holes already at diameter 10. After a rescan only the other five need to change.](https://raw.githubusercontent.com/LokmenoWer/best-cad-mcp/master/docs/images/orbit-recovery.png)

The [live run](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/evidence/v1.10.0/continuation.json) rejected the duplicate request and the stale scan. After rescanning with the original feature bindings, the new plan changed only `9B` through `9F` and checked the other six circles. A separate [256-state comparison](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/validation-v1.10.0.md#what-happens-after-an-interruption) covered every combination of finished and unfinished holes.

### Change a dimension without changing the part

The cover bore measures **40 mm**. On a copy, we tried to label it `42 ±0.1`. The default plan check detected the mismatch and requested an undo. [Reading the circle and dimension again](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/evidence/v1.10.0/cover-label.json) confirmed that the bore, automatic text and label position were back at their original values.

These are AutoCAD plots after saving, closing and reopening each accepted edit. The `<>` placeholder in the middle follows the measurement. The literal on the left stays fixed.

![Three plots of the same bore. A literal 40 ±0.1, a moved REF label with the measured diameter, then the restored automatic diameter.](https://raw.githubusercontent.com/LokmenoWer/best-cad-mcp/master/docs/images/orbit-label.png)

Choose **Check a label** in the [offline demo](https://github.com/LokmenoWer/best-cad-mcp/releases/download/v1.10.0/P018.html) to switch between the three plots and see the text stored in the drawing. Open `labels/` in the [drawing package](https://github.com/LokmenoWer/best-cad-mcp/releases/download/v1.10.0/P018-drawings.zip) to inspect the three DWGs and their AutoCAD plots. Open `Checks-EN.html` in the same package and search for `1EA` to compare the saved values or `set_dimension_text_override` to see which tests called it.

For your own edits, call `get_dimension_measurement` before and after changing a selected dimension.

| Requested change | Tool and input |
| --- | --- |
| Display a prefix and retain the live value | `set_dimension_text_override` with `text="REF <>"` |
| Restore automatic dimension text | `set_dimension_text_override` with `text=""` |
| Move the label and keep any leader | `set_dimension_text_position` with the target handle and WCS coordinates |
| [Add or remove a leader](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/evidence/v1.10.0/dimension-leaders.json) | Pass `with_leader=true` or `false`. Use the original position to change only the leader |
| Edit one ordinary TEXT or MTEXT entity | `set_text_properties` with `handle` and `text` in the `full` profile |

In the [save and reopen test](https://github.com/LokmenoWer/best-cad-mcp/blob/master/scripts/verify_dimension_edits.py), all eight dimension types kept their measured values. We also [read the saved DWG independently](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/evidence/v1.10.0/native-dwg.json). The 20 mm diameter displayed `REF ∅20`, the radius displayed `REF R10` and the cleared label reverted to `40`.

[Dimension readbacks](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/evidence/v1.10.0/dimension-edits.json) · [COM calls by method and source line](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/evidence/v1.10.0/dispatch-counts.md) · [AutoCAD coverage and checks that need an operator](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/autocad-compatibility.md)

## Inside the sample DWG

[![The actual AutoCAD A1 plot of P-018. A three-planet gear train, section through a planet pin, end cover, enlarged gear mesh and eight-item parts table.](https://raw.githubusercontent.com/LokmenoWer/best-cad-mcp/master/docs/images/orbit-sheet.png)](https://github.com/LokmenoWer/best-cad-mcp/blob/master/examples/planetary-drive/orbit-10.pdf)

**P-018** has an 18-tooth sun, three 21-tooth planets and a fixed 60-tooth ring. The [gear tests](https://github.com/LokmenoWer/best-cad-mcp/blob/master/tests/test_planetary_profiles.py) check tooth clearance through a mesh cycle. The sheet is an AutoCAD plot. The exploded view at the top is a separate 3D illustration built from the exported profiles. This concept study omits manufacturing tolerances and load ratings.

[Zoom into the A1 PDF](https://github.com/LokmenoWer/best-cad-mcp/blob/master/examples/planetary-drive/orbit-10.pdf) · [Before DXF](https://github.com/LokmenoWer/best-cad-mcp/blob/master/examples/planetary-drive/orbit-09.DXF) · [After DXF](https://github.com/LokmenoWer/best-cad-mcp/blob/master/examples/planetary-drive/orbit-10.DXF) · [Generate and verify](https://github.com/LokmenoWer/best-cad-mcp/blob/master/examples/planetary-drive/README.md)

<details>
<summary>Earlier AutoCAD studies</summary>

- [Drawing and mapped review](https://raw.githubusercontent.com/LokmenoWer/best-cad-mcp/master/docs/images/readme-cad-real.png)
- [Coupling assembly](https://raw.githubusercontent.com/LokmenoWer/best-cad-mcp/master/docs/images/live-flange-coupling-demo.png) in 19 phases and 163 steps · [A3 PDF](https://github.com/LokmenoWer/best-cad-mcp/blob/master/examples/live-flange-coupling-demo/flange-coupling-assembly-readme-demo.pdf)
- [Flanged hub](https://raw.githubusercontent.com/LokmenoWer/best-cad-mcp/master/docs/images/a4-flanged-hub-detail.png) on a 297.039 × 209.903 mm sheet · [A4 PDF](https://github.com/LokmenoWer/best-cad-mcp/blob/master/examples/a4-mechanical-detail/a4-flanged-hub-detail-showcase.pdf) · [Numbered overlay](https://raw.githubusercontent.com/LokmenoWer/best-cad-mcp/master/docs/images/a4-flanged-hub-detail-vlm-overlay.png) · [Observations](https://github.com/LokmenoWer/best-cad-mcp/blob/master/examples/a4-mechanical-detail/vlm-review-observed.json) · [Verification](https://github.com/LokmenoWer/best-cad-mcp/blob/master/examples/a4-mechanical-detail/vlm-verification.json)

</details>

## Choose the tools your client sees

| `CAD_MCP_TOOL_PROFILE` | Tools | Intended use |
| --- | ---: | --- |
| `agent` | 63 | Start here for plans, edits, inspection and review |
| `lean` | 125 | Common drafting commands |
| `core` | 222 | Default when the variable is unset |
| `full` | 331 | Specialist operations, including interactive tools |

`recommend_cad_tools` understands English and Chinese. `get_tool_help` also accepts nested names such as `cadplan.draw_circle`. Profiles control discovery. Explicit exclusions via `CAD_MCP_TOOLS_EXCLUDE` also block operations inside plans. Connect only trusted clients.

- **Before editing**, check the active file and units. Work on a copy. A window selection can miss off-screen objects. Zoom to the area and verify the returned handles.
- **After outside edits**, rescan and refresh the feature bindings. Continue large scans with `scan_id` and `offset=next_offset`. Read filtered pages with `build_drawing_ir`.
- **For large exports**, pass `expected_scan_id` to `export_drawing_ir` and save each page to a different file. Follow `pages.entities.next_offset` in the receipt. [Entity pages](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/releases/v1.10.0.md#read-a-large-drawing) hold up to 100,000 objects. Whole-drawing plan verification still requires one complete scan within that limit.
- **Upgrading a custom client?** For an object reply, check `isError` and read `structuredContent.result`. For the previous 1,000-entity page and all sections, call `build_drawing_ir` with `profile="full"` and `entity_limit=1000`. See the [migration example](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/releases/v1.10.0.md#existing-clients).
- **Upgrading with the `full` profile?** `delete_selection_set` now removes the set and keeps its entities. `clear_selection_set` empties the set. Only `erase_selection_entities` erases members. Use `find_text(pattern="REF", highlight_color=0)` for a read-only search.
- **Keep project data private.** The server stores drawing observations, annotations and run receipts under `<CAD_MCP_WORKSPACE_ROOT>/.cad_mcp/`. Your client controls what leaves the computer. Clients sharing a workspace can share the drawing cache. If the client supplies no conversation or thread IDs, chats also share the default run history. Set `CAD_MCP_CONVERSATION_ID` and `CAD_MCP_THREAD_ID` to separate histories. Reuse the same values to recover a run.

### Set image directories

The server uses separate directories for reference images and generated files. Defaults are relative to `CAD_MCP_WORKSPACE_ROOT`, or to the server working directory when unset.

| Server environment variable | Default directory | Access |
| --- | --- | --- |
| `CAD_MCP_IMAGE_INPUT_ROOTS` | `cad_image_inputs` | `view_image`, `prepare_image_trace` and `draw_raster_image` can open reference images here |
| `CAD_MCP_IMAGE_OUTPUT_ROOTS` | `cad_visual_exports` | View exports, overlays, tiles, trace artifacts and previews go here |

Set each variable to a list of absolute local directories to replace its default. Separate entries with `;` on Windows or `:` on Linux. Relative names use the first directory. Existing clients can keep absolute filenames inside any configured directory. Use dedicated folders under your control, without symbolic links, junctions, other reparse points or hard-linked files. Only grant input access to images the model may see.

For example, with the default settings and workspace `C:\CAD\Demo`, put a reference in `C:\CAD\Demo\cad_image_inputs\part.png` and call `view_image(path="part.png")`. To review an export, use `get_snapshot_image` with its `snapshot_id`. An output path alone grants no read access.

The server keeps the last 256 verified snapshots and traces in memory, scoped to the workspace, drawing, conversation and thread. After a restart, eviction or file replacement, export the view or prepare the trace again. Offline WMF mapping can still supply coordinates. Check `visual_evidence_generated` before expecting an image.

### Review open profiles and dimensions across features

`propose_repair_plan(issue_ids=[])` still selects every issue. Open polylines go to `manual_review` and contribute to `review_count` without lowering the score. Pass confirmed `boundary_handles` to propose closing simple, straight-edged profiles with at least three distinct vertices, one elevation and nonzero area. Execution rechecks the geometry, layer and open state before writing and verifies `Closed` afterward.

To dimension a 94 mm slot edge plus a 6 mm round end, use these `add_linear_dimension` arguments. Substitute your line and arc handles or earlier CADPlan outputs such as `$edge`.

```python
dimension_step = {
    "op": "add_linear_dimension",
    "args": {
        "x1": 154, "y1": 302, "x2": 254, "y2": 302, "text_x": 204, "text_y": 330,
        "feature_refs": [{"handle": "ECB", "snap": "start"}, {"handle": "ED1", "snap": "max"}],
    },
}
```

- Pick `start` or `end` on a line, or `center` on a circle or arc. For curves with a positive Z normal, `min` and `max` pick extrema along the measurement direction. The tool checks both extension lines, the arc sweep and the scaled measurement. References stay in memory for the 256 most recent aligned dimensions in the same document. After reopening, supply `feature_refs` to `bind_dimension_to_geometry` for a single query.
- **Batch checks.** After a complete scan, call `bind_all_dimensions` and save `data.reference_snapshot`. Only verified explicit picks enter the snapshot. To supply fresh picks, use `feature_refs_by_handle={"107B": dimension_step["args"]["feature_refs"]}` with your dimension handle in place of `107B`. The projected span times `DIMLFAC` must match the native measurement.
- **After reopening or saving a copy**, run a complete scan with the same options. Pass the saved object as `reference_snapshot` to `extract_drawing_constraints`, then run `check_drawing_constraints`. For read-only review, pass it to `bind_all_dimensions`. The fingerprint covers the picks and scanned non-text handles, types, layers and geometry. Paths, workspaces and standalone text can change. A mismatch leaves cached constraints intact. Supply either fresh picks or the snapshot per call.
- **Text clearance.** Pass `annotation_boxes=[{"bbox":[165,285,194,293],"handles":["A1","A2"]}]` at the top of a CADPlan or to `validate_geometry`. Use the axis-aligned text bounds and owner handles. Exclude arrowheads and extension lines. Other lines, XY circles and arcs, and located aligned or rotated dimension lines entering the interior trigger a high-severity issue. Edge contact is allowed. Check `validation_report.coverage.annotation_overlap` for coverage and status, including `missing_input` when boxes are absent.
- **Duplicate lines.** Each redundant line costs one penalty. `evidence.reasons` retains both exact-match diagnoses. Check `issue_count` even when `passed` is true, since only high and critical issues fail validation. Use `checks=["partial_line_overlaps"]` for an optional unscored review. Rescan with `detail_level="full"` to check hatch boundaries. Repair proposals protect referenced edges and defer uncertain references for manual review.
- For `extract_drawing_constraints` and `check_drawing_constraints`, use `detail="issues"` for violated and unknown rows or `detail="summary"` for counts. Both retain the full cache. The default returns all rows.
- For `add_table`, use `unmerge_title=true` to split row zero and `cell_alignment=5` to center every cell. The options are independent. If formatting fails, inspect the handle, phase and zero-based location in `structuredContent.partial_table`. To save current overrides, use `copy_dimension_style(source="document", new_name="Assembly")` and omit `source_name`.
- After an interruption, check `run.evidence.phase` in `get_cad_plan_run`. An `undo_requested` flag records the request. Verify the drawing and rescan before deciding what work remains. Avoid replaying unconfirmed steps.

### Inspect classification, scans and plots

- `summarize_drawing` and `analyze_drawing_intent` report the leading domain, the difference between the two highest scores in `domain_score_margin`, and `evidence_sources`. Both `relative_score` and the legacy `confidence` field give the ratio to the highest score. Only layer names contribute the `A-`, `E-` and `S-` prefixes.
- Scan receipts, CAD-IR `quality.coverage.scan` and CADPlan `data.validation_summary.scans` show drawing and scan IDs, `cache_hit` and `entity_count_delta`. Native scans always read the drawing. The delta is the net count change between complete scans of the same drawing, or `null` without a comparable baseline. Plans include elapsed time per scan.
- Enable `strict_pdf_check=true` on `export_pdf` or `plot_to_file` for an additional strict read of the catalog and page tree. Compatibility problems such as duplicate `/PageMode` keys appear in `structuredContent.warnings`. Existing page acceptance checks still apply.

## Develop and verify

The [architecture notes](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/agent-architecture.md) connect the design choices to agent and CAD research. The [measurements](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/validation-v1.10.0.md) cover local database work and native drawing tests separately. In AutoCAD 2020, [scanning this 525-entity drawing](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/validation-v1.10.0.md#standard-scan-in-autocad) took a median 21.77 s with ordinary dispatch and 10.92 s with the page cache.

On both versions of P-018, [looking up dimension `1EA`](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/validation-v1.10.0.md#binding-a-real-dimension) in the local database returned circle `96` from the same 154 candidates. The single query ran **93–106×** faster than v1.9.1. For the batch of four dimensions, one answer changed. [See why a 116 mm span should not bind to a 122 mm centerline](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/agent-architecture.md#why-leave-the-highest-ranked-line-unbound).

<details>
<summary>Timing limits and synthetic benchmarks</summary>

For 24 dimensions and 250 circles, matching was **1,300–4,160×** faster at the median across three scenarios. With 3 dimensions and 16 circles, the range was **19–73×**. Generating 15 overlay primitives from 4,000 lines was **2,747×** faster in a module comparison. Complete region queries improved **18–28×**. Building entity and primitive overlays together for one polyline measured **0.99×**. These timings exclude AutoCAD startup, drafting and plotting.

</details>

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

[Live verification](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/autocad-compatibility.md) · [Agent evaluation](https://github.com/LokmenoWer/best-cad-mcp/blob/master/docs/agent-benchmark.md) · [Standalone EXE upgrade only](https://github.com/LokmenoWer/best-cad-mcp/blob/master/scripts/upgrade_cad_mcp.ps1) · [MIT license](https://github.com/LokmenoWer/best-cad-mcp/blob/master/LICENSE)

[Pointer-CAD](https://github.com/Snitro/Pointer-CAD) inspired the private annotations and pointer-based drawing context.
