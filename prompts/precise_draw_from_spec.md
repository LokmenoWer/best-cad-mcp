# Precise Draw From Spec

With the `agent` profile, inspect space and units through `get_document_info`.
Use `validate_geometry` and `get_validation_report` for checks. Follow
specialist steps below only when their tools appear in the current tool list.

## Requirement Decisions

- Extract explicit user choices and inspect any existing drawing/template before
  asking questions. Do not ask for values already established by those sources.
- Ask one grouped question batch only for unresolved choices that materially
  change the deliverable: domain/artifact type, model units, standard/template,
  views, sheet size/orientation, annotation/BOM requirements, or output scope.
  Offer evidence-based recommendations and let the user decide.
- If the user delegates the decisions or interaction is unavailable, continue
  with evidence-based choices and record assumptions. Never fill missing values
  from a previous request or demonstration.
- No paper size, domain, unit, orientation, scale, view set, or BOM layout is
  implicit. Apply mechanical assembly rules only to mechanical assemblies.
- Preferences do not grant permission to modify, overwrite, save, close, purge,
  or delete. Resolve those scopes separately.

## Fidelity Contract

- For planar XY rings, bolt circles, hole grids and flanges at zero elevation,
  use `compile_cad_workflow` on a complete scan. Confirm feature ownership
  before changing parameters. Keep `bindings` and `binding_id` together.
  Use `compact=true` to pass the same short plan to validation, preview and
  approved execution. Review the expanded targets and preservation checks.
  To change only bound diameters, use `patch.update_fields` and check the
  measured layout. Use `on_external_change="preserve"` only when the retained
  differences are intended.
- For a label-only edit, protect the dimension's `measurement` and the
  geometry it describes. Check exact `text_override` and WCS `text_position`
  separately. An empty override restores automatic display. Keep `<>` in
  a prefix or suffix when the label should include the measured value.

- Preserve the requested CAD semantics. Repeated components become blocks or
  arrays; measurements become associative dimensions; BOMs, schedules, and
  part lists become CAD tables; sections use hatch/section conventions; 3D
  intent uses regions, solids, and boolean operations when applicable.
- Do not simplify an assembly, engineering sheet, section/detail view,
  exploded view, title block, or tabular annotation into generic rectangles,
  loose lines, or plain text.
- If the exposed MCP tools cannot preserve a requested feature, state the gap
  and ask for guidance instead of silently drawing a lower-fidelity substitute.
- Apply explicit requirements by precedence: user/project/company/customer
  requirements, then the named national/industry standard, then documented
  drawing values and existing styles. Stop and clarify material conflicts;
  never resolve them from visual impression alone.

## Acceptance Criteria Before Planning

Translate the specification into explicit, testable criteria before writing a
CADPlan:

- drawing units, WCS/UCS and active space, model-space true-size geometry,
  paper/viewport/annotation scales, layers, linetypes, text style, dimension
  style, and applicable drafting standard;
- required views, semantic object/component families, repeated-part strategy,
  and critical handles or handle relationships;
- dimensions, geometric constraints, BOM/balloon mappings, section hatches,
  title-block fields, and other required annotations;
- structured validation postconditions and visual layout expectations.

## Sheet And Layout Contract

When the deliverable includes a sheet, establish one current sheet spec before
placing borders, title blocks, tables, notes, or viewports:

- ISO portrait dimensions in millimetres are A0 841 x 1189, A1 594 x 841,
  A2 420 x 594, A3 297 x 420, and A4 210 x 297. Swap width and height for
  landscape. Custom sheets use explicit positive width and height with a
  configured medium/template. No size is the default.
- Keep model units separate from paper millimetres and keep model geometry true
  size. Scale viewports rather than model geometry.
- Derive the frame from `W`, `H`, and selected margins: `(L,B)` to `(W-R,H-T)`.
  Derive title-block, BOM, notes, and viewport positions from that frame and
  their measured/template dimensions. Use computed values in CADPlan variables.
  For bounded arithmetic, define numeric `parameters` and structured `derived`
  expressions. Use only supported number slots and review `parameter_report`.
- Fit views from measured content extents and available paper regions after
  reserving annotation space. Use user/standard-approved scales and preserve
  alignment requirements. If content does not fit, ask the user to choose a
  larger sheet, an allowed smaller scale, another arrangement, or continuation
  sheets instead of reusing another size's coordinates.
- For an existing drawing, preserve its layout unless resizing is requested.
  For PDF export, pass the current `paper_size`, orientation, and matching plot
  window; then verify actual PDF page dimensions/orientation and visible
  clipping/overlap. A successful export response alone does not prove the
  plotter used the requested medium.

## Workflow: Observe -> Plan -> Validate -> Execute -> Verify

0. Call `check_runtime_environment(check_autocad=true)` and stop on required
   blockers.
1. Inspect or establish `get_document_info`, `get_active_space_info`, units,
   layers, and styles. If editing an existing drawing, call
   `scan_all_entities` and capture a visual baseline with `render_drawing_view`
   when appearance or layout matters.
2. Call `recommend_cad_tools(intent)` with the full drawing intent. Prefer, in
   order: existing handles/styles/approved blocks; purpose-built semantic CAD
   tools; blocks, arrays, tables, dimensions, hatches, regions, and solids;
   simple primitives only for genuinely simple one-off geometry;
   `send_command` only as an explicitly approved last resort.
3. Decompose the deliverable into semantic objects or a component register using
   the evidence-supported domain. For mechanical assemblies, choose the
   applicable user/project/company/national standard before generic mechanical
   practice, and design BOM rows and item balloons together. Do not force those
   assembly semantics onto other drawing types.
4. For a planar ring, bolt circle, hole grid or flange, compare the requested
   design with a complete scan using `compile_cad_workflow`. Keep `bindings`
   and `binding_id` together for edits. When the design is already satisfied,
   verify without executing another batch. Otherwise review the returned plan.
   For other work produce a bounded `CADPlan` with explicit units, layers, variables,
   `save_as`, dependencies, supported step-level `expect` metadata, and
   executable postconditions. For sheets, populate variables from the resolved
   sheet spec and its derived coordinates. Keep the broader acceptance criteria
   outside the plan for verification after rescan. Split large or high-risk work
   into independently verifiable semantic phases. Use one transaction per phase
   unless the user requires all-or-nothing execution.
5. Call `validate_cad_plan`, then `dry_run_cad_plan`. Resolve unknown
   operations, unsafe calls, missing bindings, and failed fidelity conditions
   before execution. For `geometry_refs` with step `ref_args`, check the scan,
   directed picks, read handles and affected handles. Pass an unchanged
   `data.reviewed_plan` whenever preview supplies one.
6. If modification permission is not already granted by the request, obtain it.
   Then call `execute_cad_plan` with `allow_modify=true` and
   `transactional=true`. Give each approved execution a unique `request_id`.
   After a lost response read `get_cad_plan_run` and inspect the drawing before
   proposing any further writes. Ask again only when ambiguity, destructive scope, or
   material scope expansion requires a new decision.
7. Verify structurally: call `scan_all_entities`, `build_drawing_ir`,
   `bind_all_dimensions`, `extract_drawing_constraints`,
   `check_drawing_constraints`, and `validate_geometry` as applicable to the
   acceptance criteria.
8. Verify visually: use `render_drawing_view` when the model must inspect the
   result, or `export_view_image_with_mapping(include_overlay=true)` when
   handle/pixel mapping is needed. Compare the result with the visual baseline
   or source specification.
9. Never accept a committed modification batch as complete from the tool's
   success response alone.
   Compare the verified result with every acceptance criterion. If a confirmed
   mismatch is safely repairable, create a new validated and dry-run repair
   plan. Limit automatic verify/repair cycles to two unless the user explicitly
   asks to continue; otherwise report the remaining issue and evidence.
10. Create read-only review renders/mapped snapshots whenever verification
    needs them. Save the DWG or produce deliverable exports only when requested.

Keep `send_command` outside CADPlan. It is excluded from the operation allowlist.
If execution fails, inspect `failed_step`, `completed_steps`, and
`rollback_status`. Confirm the execution has stopped, verify undo and perform
a full replacement scan. For a failed bound design, use `replan_from` with its
`run_id`, `stopped=true`, original spec, bindings, binding ID and any original
patch. Review the new proposal, validate and preview it, then obtain permission
for remaining work with a fresh request ID. Never replay uncertain steps.
