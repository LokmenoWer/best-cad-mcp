[English](agent-architecture.md) · [简体中文](agent-architecture.zh-CN.md)

# How an agent edits a drawing

Consider a flange with a rim, a hub, a bore and eight 9 mm holes. The engineer asks for 10 mm holes at the same centers. Which circles belong to the flange? Which dimensions must stay fixed? If AutoCAD stops responding during the fourth edit, how many holes still need work?

Those questions require different evidence. The client agent interprets the request and chooses the intended features. The MCP server compares that intent with a scan, prepares explicit operations and checks their effects. AutoCAD holds the current geometry. A separate execution record helps the agent investigate an interruption.

```mermaid
flowchart TD
    A[Agent chooses design parameters] --> C[Compile against a scan]
    B[Drawing scan and feature bindings] --> C
    C -->|Already satisfied| D[Return existing handles]
    C -->|Ambiguous| E[Inspect the drawing]
    C -->|Changes required| F[Review CADPlan and dry run]
    F -->|Authorized| G[Execute in order and read back]
    G -->|Uncertain outcome| H[Inspect run receipt]
    H --> E
    E --> B
```

## Choose the next action

[ToolDerive, section 3](https://arxiv.org/html/2612.22756v1#S3) works backward from a missing input to discover a tool that can supply it. Here, [the router](../src/tool_routing.py) ranks enabled tools against English or Chinese requests. [Prerequisite rules](../src/route_state.py) then select one next action. For an existing drawing with a stale scan, `recommend_cad_tools` can identify `compile_cad_workflow` as the goal and suggest `scan_all_entities` first. The router uses local evidence and makes no AutoCAD calls. Its rules cover known prerequisites and cannot infer arbitrary tool dependencies.

[FlowState, section 2](https://arxiv.org/html/2609.34565v3#S2) keeps history outside the active context and retrieves supporting evidence on demand. Request only what the next decision needs. Inspect drawing entities through pages of `build_drawing_ir`, look up an operation with `get_tool_help(tool_name="cadplan.scale_entity")`, and retrieve execution steps separately. Refresh the scan after external edits. A cached scan can appear complete while someone has changed the drawing.

## Express the design once

[Workflow-CAD, section 3](https://arxiv.org/html/2611.38444v2#S3) groups recurring engineering operations into reusable workflows with typed profiles and checks. [COMICA, section 3](https://arxiv.org/html/2612.05143v1#S3) represents repeated features with shared parameters and optimizes constraints after an edit.

[aDSL](https://arxiv.org/html/2608.17975v1) examines how the representation shared by planning, generation and critique affects 3D editing. In our 2D workflow a single client can take all three roles. The same feature key identifies a circle during planning, its handle during execution and the dimensions to check after reopening. Those stages share the feature map. The drawing measurements come from a separate read. On P-018 the third hole had a failed check and an actual diameter of 10 mm. Reading the plan alone would have missed that difference.

The [workflow compiler](../src/cad_understanding/workflow.py) uses explicit formulas for rings, bolt circles, flanges and hole grids in the world XY plane at zero elevation. It checks dimensions and clearances, including whether adjacent holes would touch. These layouts produce individual circles, with no general constraint solver or native associative array.

[DeciCAD, section 3.3](https://arxiv.org/html/2610.21755v1#S3.SS3) resolves typed actions against a persistent document. In this server, feature names such as `hole_001` map to native handles in the drawing. Keep both `bindings` and `binding_id` returned by execution. The identifier is scoped to the workspace, drawing and named handles. It guards against accidental reuse across drawings. Saving may update the file fingerprint. After a save, refresh the scan and compile the last known design to recover the current binding pair.

[CADIR](https://arxiv.org/abs/2608.00891) matches geometric signatures to recover references to edges and faces across CAD backends. Our smaller problem is deciding which AutoCAD circles a request owns. Matching geometry helps discover candidates, but it cannot establish who owns two coincident holes. Keep the original handle map for edits and ask the agent to resolve ambiguous matches. Even a perfect handle match in a copy of the DWG fails the drawing identity check.

In the default `reconcile` mode, start with a complete, current scan. For an unbound feature, the compiler looks for a unique circle on the requested layer whose center and radius each match within `1e-6` drawing units. Coincident candidates block automatic selection. Unmatched circles alongside missing features also block compilation. Surplus geometry is never deleted. Reserve `create` mode for an empty target area because it skips matching.

For the flange, pass the original `bindings` and `binding_id` to `compile_cad_workflow` and change only `hole_diameter` from 9 to 10. Expect eight `scale_entity` operations about the hole centers and three unchanged features in the `keep` list. The compiler puts the rim, bore and hub handles in `preserve` with the `circle` property to check their centers, radii, normals and layers. Recompiling an already satisfied design returns no plan.

## Transfer a reviewed plan

A long list of coordinates can change accidentally when an agent copies it into another tool call. In `reconcile` mode a request with `compact=true` stores the exact compiled plan as immutable JSON. Send the returned `data.plan` object unchanged as the `plan` argument to the three plan tools. Validation accepts the reference, the preview expands all steps and execution requires `allow_modify=true` plus a new `request_id`. The same exclusions and native checks apply to both forms. Use the default full plan to inspect or edit the underlying JSON.

The [reference store](../src/cad_understanding/workflow_refs.py) is private to one server process. A random reference identifies the exact plan within a workspace, drawing version, conversation and thread. Recompiling the same plan after expiry generates a new reference. A lookup also checks the original scan and circle fingerprint. Each call gets its own decoded copy. Extra fields alongside `workflow_ref` are rejected. The store holds at most 32 plans or 8 MiB of encoded plans for up to 30 minutes after compilation. Reads do not extend the lifetime.

[RefCompiler](https://arxiv.org/html/2612.18054v1#S1) offers a useful comparison. It keeps table data behind references while the agent describes a transformation. Our reference represents the compiled operations themselves. The agent still sees the full review, including coordinates and handles. We measured the size of repeated arguments and compared every expanded preview. This test says nothing about hiding sensitive data from a model.

The host provides conversation and thread identifiers through environment variables. Without these identifiers, the server uses a default conversation and thread. Two clients with those defaults in the same workspace therefore share the same request-ID namespace. Drawing observations are scoped to a workspace and drawing. Use a separate workspace root for an independent cache.

A new scan, a changed file, eviction or a restart can invalidate the reference. The durable request receipt has a separate lifetime. Check it after an uncertain write. Once the drawing is stable, rescan and recompile. See [measured argument sizes](validation-v1.10.0.md#plan-size-and-review).

## Review and execute

[STAGE, section 2](https://arxiv.org/html/2608.22538v3#S2) gives a coordinator control over transitions between typed tasks. [CADPlan](../src/cad_understanding/plan.py) uses a simpler ordered list. Run `validate_cad_plan` and inspect `dry_run_cad_plan` before authorizing writes. By default the preview is static. With `target_display="show"`, the server checks the active drawing against the source of the handles, verifies scan state and live preconditions, then compares a temporary selection’s actual membership with the proposed existing objects. Only an exact match triggers AutoCAD’s transient highlight. `target_display="clear"` removes it. Both calls discard their temporary selection and leave the original colors alone. Neither runs the edit. New objects have no native handles to show yet. Its [dependency graph](../src/cad_understanding/plan_graph.py) combines declared dependencies with references to captured outputs. Execution stays sequential. On failure, `dependent_steps` identifies downstream consumers and `not_run` lists all skipped steps, including independent ones.

For an approved plan, supply `allow_modify=true` and a unique `request_id` to `execute_cad_plan`. Before a reconciled plan writes, the executor checks the original scan ID and compares the compiled fingerprint with a fresh scan. That fingerprint covers only circles on the target layer. It cannot detect a moved line. The executor checks native preconditions, captures protected properties and reads back final conditions. By default, [verification](../src/cad_understanding/plan_verification.py) also flags newly introduced high or critical issues against a baseline.

## Recover after a timeout

[Safe Continuation, section 3](https://arxiv.org/html/2612.02524v1#S3) shows how a timeout can hide either a committed write or a missed one. The [run history](../src/cad_understanding/run_history.py) records each step as `unconfirmed` and invalidates the old scan in the same SQLite transaction before dispatch. This closes the interval where the first edit could change AutoCAD while the last scan still appeared current after a crash. [Verified Tool Calls](https://arxiv.org/html/2608.02645v1) studies verification before retrying in simulated systems. Here the [real interruption](evidence/v1.10.0/continuation.json) shows why reading the target matters. The server reserves the request ID within a workspace, conversation and thread. Reuse is refused even if the plan changes. SQLite and AutoCAD cannot commit together, so this provides no exactly-once guarantee.

Reconnect in the same workspace, conversation and thread. Call `get_document_info` to establish the drawing scope and confirm the original file before querying `get_cad_plan_run` with the original request ID. A missing record in a different scope tells you nothing about the write. An interrupted run may still be active elsewhere. A `rollback_requested` receipt means AutoCAD was asked to undo the edits. Restoration still needs verification. Once execution has stopped, inspect the drawing and rescan.

Unsaved drawings can reuse a name and identical handles. The server keeps up to 16 recently observed unsaved native identities in memory and matches wrappers by COM identity. A new process or an eviction requires a fresh scan. Save the drawing before starting a workflow that needs cross-process recovery. Saving or replacing a file can change its revision. Refresh the feature bindings in the new revision.

[TraceCAD’s repair method](https://arxiv.org/html/2608.03062v3) links failed operations to features and evaluates candidate patches. Here the agent reviews dependency evidence and proposes a fresh plan. Recovery never replays writes.

The [P-018 continuation check](../examples/planetary-drive/verify_continuation.py) separates an applied edit from an acknowledged step. Its third scale operation conflicts with a deliberate test condition. In the [AutoCAD run](evidence/v1.10.0/continuation.json), only two steps had success receipts. A second MCP process measured three Ø10 holes, rejected a duplicate request and a stale scan, then planned five edits after rescanning. The eight hole centers stayed fixed. [The offline regression](../tests/test_planetary_demo.py) exercises the executor and durable journal against circle measurements from the published DXF.

## Separate a reusable plan from a replayed script

In a [controlled recovery experiment](validation-v1.10.0.md#what-happens-after-an-interruption) we removed the feature bindings while keeping the requested design and the same drawing. The compiler refused 255 of 256 requests. It could recognize the completed design but had no basis for assigning the remaining old-size circles to the requested holes. Supplying the bindings let it propose the exact remaining edits in every state.

A direct script can also read each radius first and get the same write count. That control is why the server keeps reusable feature ownership, state checks and a run journal separate from command generation. AutoCAD executes the individual operations. The agent decides how to resolve ambiguity, which effects to protect and whether the new evidence warrants another attempt. A read of document metadata cannot transfer the latest successful scan's handle ownership to another drawing.

## Why leave the highest-ranked line unbound?

The definition points of dimension `1B7` sit on the rim of circle `95`, 116 mm apart. The centerline `176` runs through both points. It extends 3 mm beyond each one. Trusting the top-ranked line could lead an agent to trim a correct centerline to satisfy a false constraint.

![Measured span on P-018. The dimension extends from 281.5 to 397.5 mm and the axis from 278.5 to 400.5 mm.](images/orbit-span.svg)

The [two scans](evidence/v1.10.0/drawing-binding-change.json) produced the same ranked candidates under both releases. Version 1.9.1 selected the centerline. Version 1.10.0 keeps the candidate visible and returns `ambiguous` because the endpoints disagree and the scan supplied no native association. The corresponding constraint stays unknown. The changed result also disqualifies this batch from our [equal-output speed comparison](validation-v1.10.0.md#binding-a-real-dimension).

## Can an agent verify its own camera?

[FunCAD-Harness](https://arxiv.org/html/2610.26861v1) separates the construction of a mechanism from assigning concrete observations to its tests. [Done Is Not Correct](https://arxiv.org/html/2611.10063v1) measures cases where a finished-looking model and a completion claim conceal a failed requirement. We borrowed a narrower idea from both. Pick six landmarks before projecting the drawing, then evaluate them against pixels from AutoCAD using a [standalone checker](../scripts/verify_view_projection.py). It has no dependency on the server's transform implementation.

| AutoCAD export | Change to the camera in the control | Original points within 3 px of a stroke | Control points within 3 px |
| --- | --- | ---: | ---: |
| [Rotated view](evidence/v1.10.0/twisted-mapping.png) | Reverse the twist | 6/6 | 0/6 |
| [Bottom view](evidence/v1.10.0/bottom-mapping.png) | Omit the X reflection | 6/6 | 0/6 |

A round trip through either wrong camera returned the starting coordinates within 10⁻⁸ mm. Comparing against [the original strokes](evidence/v1.10.0/view-controls.json) caught both errors. This is a regression test for projection on two sparse drawings. A nearby stroke on a dense drawing could belong to another object. Before editing, identify the native object and check the features the user wants preserved.

## How to test the design

[ComAct, section 5.1](https://arxiv.org/html/2606.13239v2#S5.SS1) evaluates COM execution and artifact correctness separately. [CivilCADBench, figure 3](https://arxiv.org/html/2611.28853v1#S3.SS3) shows how layer errors can survive visual inspection. [Parametric CAD Bench v3](https://arxiv.org/abs/2611.02659) submits native FreeCAD artifacts to a separate verification program. These studies evaluate other systems. We adopted a similar separation for the AutoCAD evidence.

- Open the two saved P-018 DWGs with an [independent decoder](../scripts/verify_native_dwg.mjs). Match model-space objects by handle, compare the eight radii and inspect the saved dimension display blocks in a separate annotation fixture. The decoder cannot expose every table cell. Check those in the DXF and through AutoCAD as well.

- Duplicate a target circle, omit its binding and check that compilation refuses to guess. Change a circle on the target layer after compilation and check that execution stops before the first write.
- [RA-CAD](https://arxiv.org/html/2608.05714v1) uses execution feedback to critique generated code. We tested a narrower rule on a [40 mm bore](evidence/v1.10.0/cover-label.json). AutoCAD accepted a 42 mm text override. A separate measurement check flagged the mismatch and a fresh read confirmed the rollback. This trial evaluated a deterministic rule.
- [Interrupt a run after recording intent](../tests/test_run_history.py). A second dispatch under the same ID or a claim of confirmed restoration would violate the recovery contract.
- The [live verification script](../scripts/verify_design_workflow.py) requires a running AutoCAD session and a millimeter template. It creates a new DWG, checks repeated compilation and duplicate refusal, resizes the holes, then saves and reopens the drawing. It independently calculates expected centers and radii and checks every handle. This fixture covers one planar layout. A second real DWG with identical handles tests cross-drawing rejection. The separate [P-018 study](../examples/planetary-drive/README.md) embeds the cover in a mixed 525-entity assembly. Concurrent human editing remains outside the test.
