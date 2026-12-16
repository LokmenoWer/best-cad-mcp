# Live AutoCAD A4 flanged-hub detail

This example records a real AutoCAD run through the current source
`best-cad-mcp` MCP server. It demonstrates that sheet coordinates are derived
from the selected **A4 landscape (297 x 210 mm)** specification rather than
reusing the A3 assembly demo's coordinates.

![Real AutoCAD A4 flanged-hub detail](../../docs/images/a4-flanged-hub-detail.png)

## What it shows

- True-size front and longitudinal-section geometry for a flanged hub.
- Four equal holes detected as a repeated mechanical pattern.
- Real diameter and aligned dimensions, multileaders, ANSI31 hatches, and
  centerlines.
- A derived A4 border, inner frame, title block, technical notes, and units.
- Guarded CADPlan execution followed by structured and visual verification.

## Recorded verification

The checked-in run completed **8 bounded phases / 46 executed steps**. Every
phase passed validation and dry-run before transactional execution.

| Check | Recorded result |
| --- | --- |
| Final rescan | 35 AutoCAD entities |
| Semantic detection | 37 rule-based candidates |
| Dimension binding | 3 real dimension annotations processed |
| Constraints | 47 checked: 44 satisfied, 3 retained as unknown |
| Geometry validation | 0 issues |
| PDF | One page, 842 x 595 pt (297.039 x 209.903 mm), A4 landscape |
| Visual export | VLM-ready PNG, normal-confidence plan-view mapping |

Unknown constraints remain unknown; they are not counted as satisfied. This is
a generic-practice demonstration marked `DEMO - NOT FOR MANUFACTURE`, not a
formal standards-compliance or manufacturing-readiness claim.

## Actual VLM + scan review

A separate MCP review run scanned 35 entities, produced 35 numbered entity
overlays, and submitted five agent-authored visual findings using
`vlm_review_drawing/v3`. Four findings were grounded and fused into the semantic
graph: central bore `2A1`, upper hatch `2AA`, lower hatch `2AB`, and title-block
border `296`. The four-hole pattern stayed `ambiguous` because its claimed
four-handle group conflicted with the bbox candidate; it was not fused. The
review made no DWG edit.

| Source raster | Real numbered overlay |
| --- | --- |
| ![VLM source](../../docs/images/a4-flanged-hub-detail-vlm.png) | ![VLM entity overlay](../../docs/images/a4-flanged-hub-detail-vlm-overlay.png) |

## Artifacts

| Artifact | Purpose |
| --- | --- |
| [prompt.md](prompt.md) | Exact drawing and authorization requirements |
| [cadplans.json](cadplans.json) | Source CADPlans with the resolved A4 sheet spec |
| [verification-report.json](verification-report.json) | Preflight, phase, scan, semantic, dimension, constraint, geometry, and export evidence |
| [a4-flanged-hub-detail.DXF](a4-flanged-hub-detail.DXF) | CAD interchange artifact |
| [a4-flanged-hub-detail-showcase.pdf](a4-flanged-hub-detail-showcase.pdf) | Independently measured one-page A4 landscape plot |
| [PNG](../../docs/images/a4-flanged-hub-detail.png) | Actual AutoCAD view export |
| [VLM source PNG](../../docs/images/a4-flanged-hub-detail-vlm.png) | Hash-locked raster inspected by the model |
| [VLM entity overlay](../../docs/images/a4-flanged-hub-detail-vlm-overlay.png) | 35 numbered entities used for handle grounding |
| [VLM observation](vlm-review-observed.json) | Structured visual findings and source-image identity |
| [VLM verification](vlm-verification.json) | Validation, grounding, explanations, fusion, and engineering review |
| [generate_demo.py](generate_demo.py) | MCP-only reproducible drawing client |
| [review_vlm.py](review_vlm.py) | MCP-only prepare/submit client for agent-side VLM review |

## Reproduce

Keep AutoCAD open under the same Windows account and review `prompt.md` before
allowing modification. From the repository root:

```powershell
.\.venv\Scripts\python.exe examples\a4-mechanical-detail\generate_demo.py --execute
```

The command creates one new blank drawing and refuses to overwrite existing
outputs. After reviewing a previous run, add `--force` to regenerate this demo.
Close or rename previous local output files if another application has locked
them. The local DWG is intentionally ignored by Git; the DXF is the public CAD
artifact.

To prepare a fresh VLM snapshot and submit a newly authored observation:

```powershell
.\.venv\Scripts\python.exe examples\a4-mechanical-detail\review_vlm.py --prepare
.\.venv\Scripts\python.exe examples\a4-mechanical-detail\review_vlm.py --submit examples\a4-mechanical-detail\vlm-review-observed.json
```

The checked-in observation is accepted only for the included raster with the
same dimensions and SHA-256. After a fresh `--prepare`, inspect the new images
and author a matching observation instead of reusing stale coordinates.

Both clients communicate only through MCP tools. They contain no direct AutoCAD
COM automation path; the review client performs no DWG save or modification.
