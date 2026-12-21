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

The [workflow compiler](../src/cad_understanding/workflow.py) uses explicit formulas for rings, bolt circles, flanges and hole grids in the world XY plane at zero elevation. It checks dimensions and clearances, including whether adjacent holes would touch. These layouts produce individual circles, with no general constraint solver or native associative array.

[DeciCAD, section 3.3](https://arxiv.org/html/2610.21755v1#S3.SS3) resolves typed actions against a persistent document. In this server, feature names such as `hole_001` map to native handles in the drawing. Keep both `bindings` and `binding_id` returned by execution. The identifier is scoped to the workspace, drawing and named handles. It guards against accidental reuse across drawings. Saving may update the file fingerprint. After a save, refresh the scan and compile the last known design to recover the current binding pair.

In the default `reconcile` mode, start with a complete, current scan. For an unbound feature, the compiler looks for a unique circle on the requested layer whose center and radius each match within `1e-6` drawing units. Coincident candidates block automatic selection. Unmatched circles alongside missing features also block compilation. Surplus geometry is never deleted. Reserve `create` mode for an empty target area because it skips matching.

For the flange, pass the original `bindings` and `binding_id` to `compile_cad_workflow` and change only `hole_diameter` from 9 to 10. Expect eight `scale_entity` operations about the hole centers and three unchanged features in the `keep` list. Add the rim, bore and hub handles to `preserve` with the `circle` property to check their centers, radii, normals and layers. Recompiling an already satisfied design returns no plan.

## Review and execute

[STAGE, section 2](https://arxiv.org/html/2608.22538v3#S2) gives a coordinator control over transitions between typed tasks. [CADPlan](../src/cad_understanding/plan.py) uses a simpler ordered list. Run `validate_cad_plan` and inspect `dry_run_cad_plan` before authorizing writes. The preview is static and cannot predict AutoCAD’s response. Its [dependency graph](../src/cad_understanding/plan_graph.py) combines declared dependencies with references to captured outputs. Execution stays sequential. On failure, `dependent_steps` identifies downstream consumers and `not_run` lists all skipped steps, including independent ones.

For an approved plan, supply `allow_modify=true` and a unique `request_id` to `execute_cad_plan`. Before a reconciled plan writes, the executor checks the original scan ID and compares the compiled fingerprint with a fresh scan. That fingerprint covers only circles on the target layer. It cannot detect a moved line. The executor checks native preconditions, captures protected properties and reads back final conditions. By default, [verification](../src/cad_understanding/plan_verification.py) also flags newly introduced high or critical issues against a baseline.

## Recover after a timeout

[Safe Continuation, section 3](https://arxiv.org/html/2612.02524v1#S3) shows how a timeout can hide either a committed write or a missed one. The [run history](../src/cad_understanding/run_history.py) records each step as `unconfirmed` before dispatch. The server reserves the request ID within a workspace, conversation and thread. Reuse is refused even if the plan changes. SQLite and AutoCAD cannot commit together, so this provides no exactly-once guarantee.

Call `get_cad_plan_run` in the original drawing and thread with the original request ID. An interrupted run may still be active elsewhere. A `rollback_requested` receipt means AutoCAD was asked to undo the edits. Restoration still needs verification. Once execution has stopped, inspect the drawing and rescan.

For the flange, measure all eight bound circles. If four holes now measure 10 mm and the other four still measure 9 mm, check that recompilation proposes exactly four scales. If a center moved unexpectedly, investigate before approving any new plan.

[TraceCAD’s repair method](https://arxiv.org/html/2608.03062v3) links failed operations to features and evaluates candidate patches. Here the agent reviews dependency evidence and proposes a fresh plan. Recovery never replays writes.

## How to test the design

[ComAct, section 5.1](https://arxiv.org/html/2606.13239v2#S5.SS1) evaluates COM execution and artifact correctness separately. [CivilCADBench, figure 3](https://arxiv.org/html/2611.28853v1#S3.SS3) shows how layer errors can survive visual inspection. Both studies evaluate other systems.

- Duplicate a target circle, omit its binding and check that compilation refuses to guess. Change a circle on the target layer after compilation and check that execution stops before the first write.
- [Interrupt a run after recording intent](../tests/test_run_history.py). A second dispatch under the same ID or a claim of confirmed restoration would violate the recovery contract.
- The [live verification script](../scripts/verify_design_workflow.py) requires a running AutoCAD session and a millimeter template. It creates a new DWG, checks repeated compilation and duplicate refusal, resizes the holes, then saves and reopens the drawing. It independently calculates expected centers and radii and checks every handle. This fixture covers one planar layout. A second real DWG with identical handles tests cross-drawing rejection. Mixed drawings and concurrent human edits remain untested.
