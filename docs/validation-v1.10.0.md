# What changed in v1.10.0 and how we tested it

The most useful result for a CAD operator was a repeatable edit. Eight holes changed diameter, three other circles retained their geometry, and repeating the design required no writes. The largest timing differences came from eliminating repeated local database reads. These experiments answer different questions.

## Real drawing test

A deterministic MCP client controlled an idle desktop AutoCAD 2020 session on Windows. It created a separate millimetre DWG and used the public tools through the native Python SDK. The [input and tool timings](evidence/v1.10.0/autocad.json) and the [test client](../scripts/verify_design_workflow.py) are available for inspection.

| Question | Probe | Observed |
| --- | --- | --- |
| Does a repeated request add duplicate geometry? | Compile a flange into an empty scan, execute it, then compile the same spec | 11 creation steps, then 0 steps |
| Can an old plan be executed again? | Repeat its request ID, then submit the obsolete plan under a fresh ID | Both refused, drawing still had 11 entities |
| Does one shared parameter target the intended objects? | Increase mounting-hole diameter from 9 to 10 mm using the original feature map | 8 scales around the corresponding centers. Rim, hub and bore passed their preservation checks |
| Can an agent distinguish undo acknowledgement from actual restoration? | Deliberately scale the protected bore from radius 20 to 22 mm | The final check rejected the change. The run receipt said `rollback_requested`. A separate native read measured 20 mm again |
| Can the result survive a file round trip? | Save, close, reopen and scan in pages of four | Cumulative counts of 4, 8 and 11. Every original handle survived, with the expected normal and layer |
| Can the wrong file receive the same edits? | Save a copy with all 11 handles unchanged. Try the old feature map, the compiled plan and a handwritten edit twice with the first drawing's cached scope | The feature map and both plan types were rejected. The copy's bore radius still measured 20 mm. A fresh plan for the original file after reopening previewed eight reverse edits |
| Was the geometry correct after reopening? | Independently calculate expected centers and radii from pitch and angle, then read every entity | Maximum absolute error across the center distances and radii was 6.45 × 10⁻¹¹ mm or less. One low-severity `missing_dimensions_candidate` remained on this intentionally undimensioned test drawing |

In this run the creation and resize execution calls took 3.31 and 2.86 seconds, including their validation. The no-change compilation took 8.1 ms. That compilation reads the current cache. It cannot detect an external edit until the cache is refreshed. There is no comparable end-to-end v1.9.1 workflow timing.

Two additional [live drafting](../tests/test_p0_autocad_live.py) and [block expansion](../tests/test_block_expansion_live.py) tests passed in the same AutoCAD version. They exercise dimensions, lineweights, table and leader layout, block geometry, A4 plotting and image alignment. These are isolated engineering examples, without a human concurrent editor or an agent quality leaderboard.

## What the papers suggested and where we drew the line

The [architecture notes](agent-architecture.md) link the original papers and describe each choice. We treated their claims as hypotheses for this server.

| Hypothesis | Counterexample or control | Decision |
| --- | --- | --- |
| [Workflow-CAD](https://arxiv.org/html/2611.38444v2#S3) and [COMICA](https://arxiv.org/html/2612.05143v1#S3) suggest that agents can reuse a shared feature definition. | A circle with the right radius but a tilted plane originally matched a planar ring. A bound rim could be resized onto an unrelated circle. | Use a small typed compiler with clearance, plane, ownership and collision checks. Both cases are now blocked in [regression tests](../tests/test_design_workflow.py). General 3D constraint solving remains out of scope. |
| [FlowState](https://arxiv.org/html/2609.34565v3#S2) and [ToolDerive](https://arxiv.org/html/2612.22756v1#S3) suggest selecting the next prerequisite from observed state. | A geometry-repair goal with no complete scan, partial coverage, a stale cache or a disabled tool needs different advice. | Keep local routing rules and structured next actions. [Routing tests](../tests/test_route_state.py) cover those states. This measures deterministic routing behavior only. |
| [STAGE](https://arxiv.org/html/2608.22538v3#S2) and [TraceCAD](https://arxiv.org/html/2608.03062v3) motivate explicit dependencies. | A failed producer can block later consumers while unrelated steps are simply unexecuted. Deleted objects can still appear under captured aliases. | Preview dependencies and separate downstream impact from all skipped steps. [Alias tests](../tests/test_plan_graph.py) guard against reusing a deleted object. Keep native COM operations serialized. |
| [Safe Continuation](https://arxiv.org/html/2612.02524v1#S3) and [ComAct](https://arxiv.org/html/2606.13239v2#S5.SS1) distinguish intent, dispatch and observed outcome. | A write may have completed before a lost response. A successful undo dispatch cannot establish the resulting geometry. | Persist pending steps before writes, suppress repeated request IDs and verify geometry separately. [Recovery tests](../tests/test_run_history.py) model interruption. Four already resized holes in a simulated partial run yield four remaining edits. |

## Local performance

Windows AMD64, Python 3.13.7 and SQLite 3.50.4. The reference revision is [1b92127](https://github.com/LokmenoWer/best-cad-mcp/commit/1b92127c8285ec9dd38046be64123ca930c5a418), version 1.9.1. Times below are medians in milliseconds after one untimed warm-up. Each benchmark compares the complete ordered output on every measured call. Fixture setup and imports are excluded.

| Local operation and input | Samples per version | Reference ms | v1.10.0 ms | Ratio |
| --- | ---: | ---: | ---: | ---: |
| Bind 24 dimensions to 250 circles with native associations | 5 | 24,549.70 | 8.27 | 2,968.70× |
| Same size, ambiguous associations | 3 | 25,186.12 | 28.47 | 884.77× |
| Same size, definition points without native associations | 3 | 24,946.09 | 40.87 | 610.34× |
| Build primitive overlays for 4,000 lines, 3,995 summary and 5 full | 3 | 18,745.40 | 16.14 | 1,161.74× |
| Complete region query for 60 lines with full topology | 3 | 1,395.04 | 52.27 | 26.69× |
| Complete region query for a 40-vertex polyline | 3 | 798.03 | 36.46 | 21.89× |
| Build primitive overlays for that single polyline | 3 | 6.55 | 7.37 | 0.89× |
| Repeat the single-polyline overlay test with more samples | 31 | 7.74 | 7.06 | 1.10× |

- [Dimension binding](evidence/v1.10.0/dimensions.json) runs both source trees in separate processes with equivalent local databases. Connections for the large cases fell from 6,049 to one. The cases include ties, stale associations, candidate counts, primitive keys and ordering. Equivalence above the previous implementation's 100,000-entity limit was not tested.
- [Overlay construction](evidence/v1.10.0/overlays.json) changes only the grounding module on an identical fixture. The mixed case previously opened 4,000 connections to return 15 primitive overlays. It now opens one. Read the [four-scene comparison](evidence/v1.10.0/grounding.json) and [31-sample repeat](evidence/v1.10.0/single-polyline.json) for the less favorable cases. Single-polyline overlay construction showed no consistent gain.
- [Drawing index pages](evidence/v1.10.0/ir-pages.json) measure a different contract. Ten entities from a 5,000-line cache fit in 8,316 bytes with full cached topology and 8,501 bytes with summary topology. The default response omits the full topology graph. The page-size reduction cannot establish equivalent-work speedup.

These numbers depend on filesystem latency, SQLite, cache warmth and geometry distribution. None establishes a 1,000× improvement in overall application speed, drawing quality, model capability or AutoCAD itself.

## Reproduce

Use a Git checkout on Windows with the development dependencies from the [installation guide](../README.md#develop-and-verify). Both comparison scripts load executable code from the selected baseline. Use a trusted revision and separate output paths.

```powershell
git worktree add --detach ..\best-cad-v191 1b92127c8285ec9dd38046be64123ca930c5a418
python scripts/benchmark_dimension_binding.py --baseline ..\best-cad-v191 --cases native --samples 5
python scripts/benchmark_dimension_binding.py --baseline ..\best-cad-v191 --cases ambiguous unassociated --samples 3
python scripts/benchmark_grounding.py --baseline-ref 1b92127 --cases mixed --stages primitive_overlays --count 4000 --samples 3
python scripts/benchmark_grounding.py --baseline-ref 1b92127
python scripts/benchmark_grounding.py --baseline-ref 1b92127 --cases polyline --stages primitive_overlays --samples 31
python scripts/benchmark_mcp.py --verify
```

Use the following command only with a running AutoCAD session and a millimetre template. It creates a new drawing under a new directory, deliberately exercises rollback, and leaves both test DWGs and the report there.

```powershell
python scripts/verify_design_workflow.py --output-dir .\build\workflow-check
```
