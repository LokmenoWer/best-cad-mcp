# Request Decisions And Defaults

Use this module before generating a new drawing or changing the deliverable
shape. The goal is to resolve decisions that change geometry, scale, standards,
or output without turning every request into a questionnaire.

## Decision Precedence

Resolve each parameter independently, in this order:

1. Explicit current user requirement.
2. Existing drawing, selected template, title block, layout, and styles.
3. Project, company, customer, contract, national, or industry standard.
4. Evidence from a supplied specification or calibrated source image.
5. A recommendation derived from measured content and the selected workflow.

Never overwrite an explicit choice with a demo value or a previously used
value. Do not carry sheet size, domain, units, orientation, scale, view set, or
BOM layout from one request into an unrelated request.

## Inspect Before Asking

Read-only discovery comes first when an existing drawing or template is
available:

- Inspect document information, active space, units, layouts, viewports, text
  and dimension styles, title block, and existing border.
- Use the active user selection and supplied files as evidence.
- For an image, use readable dimensions for calibration and visual evidence for
  domain hypotheses; do not infer engineering units from paper proportions.
- Keep inspection read-only. Asking questions is not a reason to create or edit
  a drawing.

Do not ask for values already established by these sources.

## Decisions Worth A Question

Ask only about unresolved choices that materially affect the deliverable:

| Decision | Ask when | Useful choices or evidence |
| --- | --- | --- |
| Deliverable and domain | The request could produce different artifact types | Part detail, assembly, architecture, electrical, schematic, 3D model, image trace, inspection, repair, or export |
| Model units and scale | Neither user nor source establishes them | Drawing units, true-size model geometry, required view scale |
| Sheet size and orientation | A sheet is required and no template/layout establishes them | A0, A1, A2, A3, A4, custom width x height, portrait, landscape, or recommend from content |
| Standard and template | Compliance or house style matters but is unspecified | Supplied template, project/company standard, named standard, generic practice without compliance claim |
| Views and annotation | Different interpretations produce different geometry or semantics | Orthographic/section/detail/exploded/isometric views, dimensions, hatches, BOM, balloons, title block |
| Output and permission | Modification, save, overwrite, or export scope is unclear | Active/new/disposable drawing, DWG/DXF/PDF/image, requested output directory |

Group related unresolved decisions into one interaction. Offer a recommended
choice when evidence supports one, but let the user decide. Do not ask about
implementation details the agent can safely determine from tool results.

Example question batch:

```text
Before creating the sheet, please choose:
1. Sheet: A4, A3, another ISO size, or custom width x height.
2. Orientation: portrait, landscape, or recommend from the view extents.
3. Standard/template: supply one, or use generic practice without a formal
   compliance claim.
4. Output: active drawing, a new drawing, or a disposable copy; required export
   formats and paths.
```

The options are illustrative, not defaults. Omit resolved rows and add the
actual part/view choices needed by the request.

## Recommendation And Noninteractive Execution

- Recommend the smallest suitable standard sheet only after estimating content
  extents, reserved annotation areas, and standard scales. Do not recommend a
  size merely because it was used in an example.
- If the user says "you decide", accepts a recommendation, or the host forbids
  interactive questions, continue with the best evidence-based choice and
  record each inferred value as an assumption.
- If a sheet size remains unknowable and no recommendation is defensible,
  prepare the model-space content and mark sheet/layout creation as pending;
  do not silently emit a wrongly sized sheet.
- Use `generic` when no domain is supported by evidence. Apply the mechanical
  assembly module only to mechanical assemblies, not to every CAD drawing.
- Keep permission separate from preferences. A chosen paper size or export
  format does not grant permission to modify, overwrite, save, close, purge, or
  delete anything.

## Decision Record

Carry a compact record into planning and the final report:

```json
{
  "domain": "user_or_evidence_supported_domain",
  "model_units": "confirmed_or_assumed_units",
  "sheet": {
    "size": "A0|A1|A2|A3|A4|custom|none|pending",
    "width_mm": null,
    "height_mm": null,
    "orientation": "portrait|landscape|not_applicable"
  },
  "standard": "selected_standard_or_generic_practice",
  "decisions": {
    "parameter": "user|template|drawing|standard|inferred|pending"
  },
  "assumptions": []
}
```

Keep unknown numeric values as `null` until resolved. Never report an inferred
parameter as user-confirmed.
