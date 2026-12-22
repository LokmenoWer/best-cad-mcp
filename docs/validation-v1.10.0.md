# What changed in v1.10.0 and how we tested it

The most useful result for a CAD operator was a repeatable edit. Eight holes changed diameter, three other circles retained their geometry, and repeating the design required no writes. The largest timing differences came from eliminating repeated local database reads. These experiments answer different questions.

## Assembly drawing

In [P-018](../examples/planetary-drive/README.md), the feature compiler supplied the 11 circles of an end cover. A separate 493-step plan added gear profiles, the axial section, dimensions, hatches and the native parts table. The resulting A1 drawing had 525 model-space entities. A shared diameter change produced eight edits with no added or removed handles. After saving and reopening the DWG, the largest measured center displacement was zero and the compiler proposed no further steps.

We checked the change four ways.

- A [separate DWG decoder](evidence/v1.10.0/native-dwg.json) matched all 525 model-space handles and compared the fields it could decode. Eight circle radii differed. The table's ownership reference also changed. Its 74 display objects matched. Both files produced the [UNHANDLEDCLASS warning](https://github.com/LibreDWG/libredwg/blob/master/include/dwg.h). The decoder did not expose the table cells. The next two checks cover those values.
- The [native observations](../examples/planetary-drive/verification.json) compare geometry, properties, layer, display attributes, nine hatches and sixty table cells.
- The [DXF comparison](../examples/planetary-drive/dxf-verification.json) found changes only in circle radius group 40 at handles 98 through 9F. For the table, the comparison excludes cached proxy and owner fields and separately matches 74 display objects.
- The [plot test](../tests/test_planetary_demo.py) parses both vector PDF streams. Eight circle paths change on the A1 sheet. Their diameters measure about 18 and 20 mm on paper at 2∶1 with coincident centers. AutoCAD 2020 emitted duplicate `/PageMode` catalog keys. We used the normal tolerant PDF reader and checked the content streams directly.

[ActiveX coverage](autocad-compatibility.md) documents native save and reopen tests for eight dimension types, an inventory of the registered type library and where a successful interactive operation remains unverified.

A separate [full-page comparison](evidence/v1.10.0/label-plots.json) rendered `orbit-10.pdf` and the three accepted annotation plots from [the ZIP](https://github.com/LokmenoWer/best-cad-mcp/releases/download/v1.10.0/P018-drawings.zip) with Poppler at 144 DPI. We compared all RGB channels on each 4,768 × 3,368 sheet. The first two states changed 1,623 and 2,290 pixels, all within 34.64 mm of the bore center on paper. Restoring the label and its position returned exactly the original pixels. [The verifier](../examples/planetary-drive/verify_label_plots.py) checks the location and presence of changes, allowing half a millimetre beyond the 40 mm plotted radius. The drawing content and saved text are checked separately.

## What happens after an interruption?

**Native AutoCAD test.** We ran [two separate MCP processes](../examples/planetary-drive/verify_continuation.py) against a private copy of `orbit-09.dwg`. We deliberately failed a postcondition after the third scale and disabled rollback for that request. The first server exited normally with one unconfirmed step. The second process read the journal and queried all eight circles. [The results](evidence/v1.10.0/continuation.json) show two confirmed steps and three completed holes. Duplicate dispatch, the old scan and a request without feature ownership were refused. With a fresh scan and the original bindings, the agent could preview and execute just five remaining operations using an 83-byte reference. Six preserved circles passed their checks. The saved and reopened drawing matched all 517 unaffected entities on the compared fields.

We also sent the proposed targets to AutoCAD before each execution using `dry_run_cad_plan`. The temporary selection matched `98–9F` on the first pass and `9B–9F` on the second. AutoCAD accepted `Highlight` on and off for both sets. The modification flag `DBMOD` stayed at 0 on the saved drawing and at 1 on the partially edited drawing. A separate test checked that a true-color entity retained its RGB values. These checks establish set membership and unchanged properties. They cannot tell whether an operator saw the highlight on a particular display.

![Receipt, measured diameters and remaining edits for all eight handles](images/orbit-recovery.png)

**Independent arithmetic comparison.**

The [offline experiment](../examples/planetary-drive/verify_recovery.py) isolates eleven cover circles from the two native DXF exports. There are 256 possible subsets of eight completed hole edits. Every state gets a replacement scan in the local database. We compare the exact remaining handles, centers, scale factors and unchanged feature set with the two original files. No new AutoCAD writes occur in this experiment.

| Strategy on the same 256 states | Total requested writes | Outcome |
| --- | ---: | --- |
| Repeat the original scale factor on all eight known handles | 2,048 | 1,024 already finished holes would be enlarged again |
| Compare each known radius with its target and set only mismatches | 1,024 | Correct radii throughout |
| Recompile with the original feature bindings | 1,024 | Exact remaining handle sets for all 256 states, including an empty plan for the completed drawing |
| Recompile the target specification after withholding the bindings | 0 | 255 requests refused due to unassigned circles and one satisfied design |

The arithmetic controls model specific algorithms. We did not benchmark an AutoLISP interpreter. A script with an explicit comparison can match the compiler's write count. The reusable part here is the drawing identity, ownership checks, plan preview and execution record. Five more cases refused an incomplete scan, a tilted circle, a different layer, an occupied target and another drawing with identical handles. See the [per-state results](evidence/v1.10.0/feature-recovery.json) and [interactive replay](https://github.com/LokmenoWer/best-cad-mcp/releases/download/v1.10.0/P018.html).

The simulated states contain only original and finished radii. If an edit stopped during a native call, inspect the DWG, the request receipt and the observed geometry before issuing a new request. The tests do not establish crash recovery for a corrupt file.

## Plan size and review

For each of the 255 states with edits remaining, the [offline experiment](../examples/planetary-drive/verify_recovery.py) stored the compiled plan by reference, expanded it again, and compared both the complete plan and its dry run. All 255 comparisons matched. The other state was already satisfied and had no plan.

| Minified UTF-8 JSON for the `plan` argument | Inline | By reference |
| --- | ---: | ---: |
| Original eight-hole edit | 5,191 B | 83 B |
| Total over 255 plans | 1,191,752 B | 21,165 B |

These [measurements](evidence/v1.10.0/feature-recovery.json) use a fixed workspace identifier. They exclude protocol framing and other arguments. A user still receives the full preview for review. The numbers measure bytes, without estimating token costs, model errors or drawing speed.

## Real drawing test

A deterministic MCP client controlled an idle desktop AutoCAD 2020 session on Windows. It created a separate millimetre DWG and used the public tools through the native Python SDK. The [input and tool timings](evidence/v1.10.0/autocad.json) and the [test client](../scripts/verify_design_workflow.py) are available for inspection.

| Question | Probe | Observed |
| --- | --- | --- |
| Does a repeated request add duplicate geometry? | Compile a flange into an empty scan, execute it, then compile the same spec | 11 creation steps, then 0 steps |
| Can an old plan be executed again? | Repeat its request ID, then submit the obsolete plan under a fresh ID | Both refused, drawing still had 11 entities |
| Does one shared parameter target the intended objects? | Increase mounting-hole diameter from 9 to 10 mm using the original feature map | 8 scales around the corresponding centers. Rim, hub and bore passed their preservation checks |
| Can an agent distinguish undo acknowledgement from actual restoration? | Deliberately scale the protected bore from radius 20 to 22 mm | The final check rejected the change. The run receipt said `rollback_requested`. A separate native read measured 20 mm again |
| Can the result survive a file round trip? | Save, close, reopen and scan in pages of four | Cumulative counts of 4, 8 and 11. Every original handle survived, with the expected normal and layer |
| Can the wrong file receive the same edits? | Save a copy with all 11 handles unchanged. Try the old feature map, the compiled plan and a handwritten edit twice with the first drawing's cached scope | The feature map and both plan types were rejected, even after a document information lookup between the two attempts with the stale scan. No receipt was created in the copy. Its bore radius still measured 20 mm. A fresh plan for the original file after reopening previewed eight reverse edits |
| Was the geometry correct after reopening? | Independently calculate expected centers and radii from pitch and angle, then read every entity | The maximum difference in the returned centers and radii was 0 mm at the reported precision. One low-severity `missing_dimensions_candidate` remained on this intentionally undimensioned test drawing |

In the installed Python 3.11 wheel, the creation and resize execution calls took 3.70 and 2.92 seconds, including their validation. The no-change compilation took 7.2 ms. That compilation reads the current cache. It cannot detect an external edit until the cache is refreshed. There is no comparable end-to-end v1.9.1 workflow timing.

Two additional [live drafting](../tests/test_p0_autocad_live.py) and [block expansion](../tests/test_block_expansion_live.py) tests passed in the same AutoCAD version. They exercise dimensions, lineweights, table and leader layout, block geometry, A4 plotting and image alignment. These are isolated engineering examples, without a human concurrent editor or an agent quality leaderboard.

### Does the README work with an installed wheel?

An [isolated client](../examples/planetary-drive/verify_installed.py) parsed both READMEs and launched the installed `cad-mcp.exe` with a fresh workspace. It used Python 3.11.15 and MCP SDK 2.4.0. Four `agent` connections did the work, including reopening the revised file with protocol 2025-11-25. The other three used 2026-07-28. Separate `full` connections checked that AutoCAD was idle and closed only the expected private copies.

The [recorded calls and readbacks](evidence/v1.10.0/installed-example.json) show the eight edits and three preservation checks. Two complete scans of 525 objects differed only in the eight radii on the compared fields. The agent then set `参考 REF <> ±0.1` on dimension `1EA` and cleared it in a fresh process. Both saves used Chinese filenames. The [binary DWG reader](evidence/v1.10.0/native-dwg.json) read `∅40`, `参考 REF ∅40 ±0.1` and `∅40` from the three annotation blocks. It also compared all eleven circles with the native readings. The assembly files still produced the decoder warning described above.

## What the papers suggested and where we drew the line

The [architecture notes](agent-architecture.md) link the original papers and describe each choice. We treated their claims as hypotheses for this server.

| Hypothesis | Counterexample or control | Decision |
| --- | --- | --- |
| [Workflow-CAD](https://arxiv.org/html/2611.38444v2#S3) and [COMICA](https://arxiv.org/html/2612.05143v1#S3) suggest that agents can reuse a shared feature definition. | A circle with the right radius but a tilted plane originally matched a planar ring. A bound rim could be resized onto an unrelated circle. | Use a small typed compiler with clearance, plane, ownership and collision checks. Both cases are now blocked in [regression tests](../tests/test_design_workflow.py). General 3D constraint solving remains out of scope. |
| [FlowState](https://arxiv.org/html/2609.34565v3#S2) and [ToolDerive](https://arxiv.org/html/2612.22756v1#S3) suggest selecting the next prerequisite from observed state. | A geometry-repair goal with no complete scan, partial coverage, a stale cache or a disabled tool needs different advice. | Keep local routing rules and structured next actions. [Routing tests](../tests/test_route_state.py) cover those states. This measures deterministic routing behavior only. |
| [STAGE](https://arxiv.org/html/2608.22538v3#S2) and [TraceCAD](https://arxiv.org/html/2608.03062v3) motivate explicit dependencies. | A failed producer can block later consumers while unrelated steps are simply unexecuted. Deleted objects can still appear under captured aliases. | Preview dependencies and separate downstream impact from all skipped steps. [Alias tests](../tests/test_plan_graph.py) guard against reusing a deleted object. Keep native COM operations serialized. |
| [Safe Continuation](https://arxiv.org/html/2612.02524v1#S3) and [ComAct](https://arxiv.org/html/2606.13239v2#S5.SS1) distinguish intent, dispatch and observed outcome. | A write may have completed before a lost response. A successful undo dispatch cannot establish the resulting geometry. | Persist pending steps before writes, suppress repeated request IDs and verify geometry separately. [Recovery tests](../tests/test_run_history.py) model interruption. Four already resized holes in a simulated partial run yield four remaining edits. |

Two further checks distinguish what these design choices can establish.

| Comparison | Test in this repository | Limit |
| --- | --- | --- |
| [RefCompiler](https://arxiv.org/html/2612.18054v1#S1) passes opaque references across tool calls. | Across 255 nonempty plans, expanding the reference produced the same preview as the inline plan. [Tests](../tests/test_planetary_demo.py) also exercise recovery in another process. | Smaller arguments leave the full review visible. A reference cannot replace a durable receipt. |
| [CADIR](https://arxiv.org/abs/2608.00891) uses geometric signatures and [Parametric CAD Bench v3](https://arxiv.org/abs/2611.02659) verifies native output separately. | A duplicate with identical geometry forces an ownership decision. We also [decoded the saved DWGs](evidence/v1.10.0/native-dwg.json) without using the COM objects that created them. | Matching circles helps locate candidates. An independent reader only checks the entities and properties that it decodes. |

## Local performance

Windows AMD64, Python 3.13.7 and SQLite 3.50.4. The reference revision is [1b92127](https://github.com/LokmenoWer/best-cad-mcp/commit/1b92127c8285ec9dd38046be64123ca930c5a418), version 1.9.1. Times below are medians in milliseconds after one untimed warm-up. Each benchmark compares the complete ordered output on every measured call. Fixture setup and imports are excluded.

| Local operation and input | Samples per version | Reference ms | v1.10.0 ms | Ratio |
| --- | ---: | ---: | ---: | ---: |
| Bind 24 dimensions to 250 circles with native associations | 15 | 18,593.90 | 4.47 | 4,159.71× |
| Same size, no links or definition points, 24 ambiguous results | 15 | 19,760.53 | 15.20 | 1,300.10× |
| Same size, definition points without native associations | 15 | 19,654.04 | 13.78 | 1,426.46× |
| Build primitive overlays for 4,000 lines, 3,995 summary and 5 full | 15 | 19,311.51 | 7.03 | 2,746.74× |
| Complete region query for 60 lines with full topology | 3 | 1,613.78 | 57.72 | 27.96× |
| Complete region query for a 40-vertex polyline | 3 | 886.50 | 31.28 | 28.34× |
| Build primitive overlays for that single polyline | 3 | 8.93 | 6.49 | 1.38× |
| Repeat the single-polyline overlay test with more samples | 31 | 8.65 | 8.11 | 1.07× |

How sensitive are those ratios to the choice of samples? Comparing the fastest reference call to the slowest new call for each of the first four rows gives **3,530×, 883×, 660× and 459×** respectively. All four medians exceeded 1,000×. Only the first comparison exceeded that threshold for every pairing of measured times. The overlay and region benchmarks ran alongside a separate AutoCAD validation session on the same computer. One optimized call on the 4,000-line case took 30.05 ms. It remains in the results.

- [Dimension binding](evidence/v1.10.0/dimensions.json) runs both source trees in separate processes with equivalent local databases. Connections for the large cases fell from 6,049 to one. With just 3 dimensions and 16 circles, the five smaller comparisons produced median ratios of 18.63–73.37×. The cases include ties, stale associations, candidate counts, primitive keys and ordering. Equivalence above the previous implementation's 100,000-entity limit was not tested.
- [Overlay construction](evidence/v1.10.0/overlays.json) changes only the grounding module on an identical fixture. The mixed case previously opened 4,000 connections to return 15 primitive overlays. It now opens one. Read the [four-scene comparison](evidence/v1.10.0/grounding.json) and [31-sample repeat](evidence/v1.10.0/single-polyline.json) for the less favorable cases. For a single polyline, building entity and primitive overlays together took 21.50 ms before and 21.76 ms after. The primitive-only comparison dropped from 1.38× with three samples to 1.07× with 31. Small differences here are not a reliable speedup.
- [Drawing index pages](evidence/v1.10.0/ir-pages.json) measure a different contract. Ten entities from a 5,000-line cache fit in 8,316 bytes with full cached topology and 8,501 bytes with summary topology. The default response omits the full topology graph. The page-size reduction cannot establish equivalent-work speedup.

These numbers depend on filesystem latency, SQLite, cache warmth and geometry distribution. None establishes a 1,000× improvement in overall application speed, drawing quality, model capability or AutoCAD itself.

### Binding a real dimension

The installed client exported the raw entities before and after the Ø9 → Ø10 edit. Both exports contain 525 model-space entities, including 146 circles and four dimensions. These are **local SQLite queries** after importing the full topology. They exclude AutoCAD scan time.

**Batch result changed.** On both drawings, `bind_all_dimensions` in v1.9.1 bound the 116 mm span `1B7` to a 122 mm centerline. Its endpoints were 3 mm outside the span on both sides. The scan returned no evidence of a native association. The ActiveX compatibility probes may miss links. The new version [retains the candidate and reports uncertainty](agent-architecture.md#why-leave-the-highest-ranked-line-unbound). The [ordered comparison](evidence/v1.10.0/drawing-binding-change.json) found the same candidate lists for all four annotations. The changed status, warning and totals disqualify both batches from a speed ratio. The other three bindings matched.

**Single dimension.** We then queried `bind_dimension_to_geometry` for the 40 mm diameter `1EA` with every entity still in each database. Both versions returned circle `96` from 154 candidates. They produced identical complete, ordered replies on each of 31 measured calls per version after warm-up.

| Local query on the full drawing | v1.9.1 median | v1.10.0 median | Ratio |
| --- | ---: | ---: | ---: |
| [Ø9 cover](evidence/v1.10.0/drawing-binding-09.json) | 609.08 ms | 6.54 ms | 93.08× |
| [Ø10 cover](evidence/v1.10.0/drawing-binding.json) | 641.19 ms | 6.06 ms | 105.79× |

The two drawings are separate trials. Their timing difference does not isolate the effect of hole diameter.

### Standard scan in AutoCAD

We opened a private copy of `orbit-09.dwg` in AutoCAD 2020. The [scan benchmark](../scripts/benchmark_autocad_scan.py) calls `scan_all_entities` through an in-process MCP client. Both paths read every entity from AutoCAD. The faster path reuses parameterless property descriptors and unbound read methods within one page. Each lookup still invokes the current object's own COM interface. The cache holds no coordinates, bulge values, entity references or negative lookups.

After one warm-up per mode, five pairs alternated their order. Median MCP time fell from **21.77 s to 10.92 s** (1.99×). The controller alone took 21.54 s and 10.65 s respectively. All [twelve outputs](evidence/v1.10.0/native-scan.json) matched on the ordered index and handle pairs, raw controller data and exported entity records. File export and digest comparisons were outside the timers. This measures the change in dispatch strategy on this drawing with the same server.

Each optimized scan used cached metadata on 506 of 525 entities. The fast path requires the tested pywin32 312 dynamic proxy and a matching AutoCAD 23.x interface ID for a line, arc, circle, lightweight polyline, TEXT or MTEXT. Generated proxies, nonmatching interface IDs, unsupported entities and unrecognized metadata continue through standard dispatch. This avoids assuming that all instances of a dimension support the same optional fields.

### Why the last export page used to be slow

We exported 100,001 cached lines and circles through a separate MCP server. The three pages contained 50,000, 50,000 and one entity. Even the last page must report drawing totals. On a cache with shuffled native handles, SQLite chose a handle-ordered index for whole-drawing aggregates. This caused nonsequential table reads. We selected the existing workspace and drawing index for those aggregates and retained handle order for the exported rows.

[Three paired trials](evidence/v1.10.0/index-export.json) used Python 3.11.15, MCP 2.4.0 and SQLite 3.50.4. The same server ran with and without this index choice. Median time for all three calls fell from **30.40 s to 9.84 s** (3.09×). The one-entity final page fell from **7.86 s to 0.60 s** (13.02×). All trials checked every handle, type, layer and bounding box. The parsed files matched after excluding only the generation timestamp.

The [benchmark](../scripts/benchmark_ir_export.py) includes MCP transfer and file writes. It excludes initial cache construction, server startup and independent comparison. This case contains no topology data. It measures the index choice on the new paging interface, separately from the v1.9.1 comparisons and native AutoCAD execution.

## Reproduce

Use a Git checkout on Windows with the development dependencies from the [installation guide](../README.md#develop-and-verify). Both comparison scripts load executable code from the selected baseline. Use a trusted revision and separate output paths.

```powershell
git worktree add --detach ..\best-cad-v191 1b92127c8285ec9dd38046be64123ca930c5a418
python scripts/benchmark_dimension_binding.py --baseline ..\best-cad-v191 --cases native --samples 15
python scripts/benchmark_dimension_binding.py --baseline ..\best-cad-v191 --cases ambiguous unassociated --samples 15
python scripts/benchmark_dimension_binding.py --baseline ..\best-cad-v191 --cases native unassociated ambiguous stale ties --samples 3 --circles 16 --dimensions 3
python examples/planetary-drive/verify_recovery.py
python scripts/benchmark_grounding.py --baseline-ref 1b92127 --cases mixed --stages primitive_overlays --count 4000 --samples 15
python scripts/benchmark_grounding.py --baseline-ref 1b92127
python scripts/benchmark_grounding.py --baseline-ref 1b92127 --cases polyline --stages primitive_overlays --samples 31
python scripts/benchmark_mcp.py --verify
python scripts/benchmark_ir_export.py --samples 3
```

To repeat the single-dimension measurements, first [run the installed example](../examples/planetary-drive/README.md#follow-the-readme-with-the-installed-server). These commands leave the raw exports in the private output directory. Omit `--dimension-handle 1EA` to exercise the batch check. On the published example it reports a difference and exits without a speed comparison.

```powershell
python scripts/benchmark_dimension_binding.py --baseline ..\best-cad-v191 --drawing-ir .\build\cover-client\observed-09.json --dimension-handle 1EA --samples 31
python scripts/benchmark_dimension_binding.py --baseline ..\best-cad-v191 --drawing-ir .\build\cover-client\observed-10.json --dimension-handle 1EA --samples 31
```

For the native checks, start AutoCAD with a millimetre template and close all drawings. Use a new output directory per run. The scan comparison requires the supported proxy and interface versions above. The workflow test uses two private DWGs and deliberately exercises rollback.

```powershell
python scripts/benchmark_autocad_scan.py --output-dir ..\cad-scan --samples 5
python scripts/verify_dimension_leaders.py --output-dir ..\cad-leaders
python examples/planetary-drive/verify_annotation.py --output-dir ..\cad-annotation
python examples/planetary-drive/verify_continuation.py --output-dir ..\cad-continuation
python scripts/verify_design_workflow.py --output-dir .\build\workflow-check
```
