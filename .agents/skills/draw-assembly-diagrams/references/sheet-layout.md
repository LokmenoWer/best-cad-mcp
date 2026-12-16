# Sheet Size, Layout, And Export Contract

Use this module whenever a request creates or changes a border, title block,
paper-space layout, viewport, sheet scale, or PDF plot. It applies to part,
assembly, architectural, electrical, schematic, and other CAD sheets. No paper
size is the default.

## 1. Resolve The Sheet Spec

Resolve user/template/project choices with `request-decisions.md`, then create
one sheet spec before placing geometry. Keep model units separate from paper
millimetres.

| ISO size | Portrait width x height (mm) |
| --- | --- |
| A0 | 841 x 1189 |
| A1 | 594 x 841 |
| A2 | 420 x 594 |
| A3 | 297 x 420 |
| A4 | 210 x 297 |

For landscape, swap width and height. For portrait, keep the table order. Thus
A4 landscape is 297 x 210 mm and A2 portrait is 420 x 594 mm; neither reuses A3
coordinates.

For custom sheets, require finite positive `width_mm` and `height_mm` after
orientation is applied. Use an existing/configured custom layout or template
when the plotter has no matching canonical medium. Do not label custom media as
an ISO size or assume the current printer paper matches the requested border.

Record at least:

```json
{
  "size": "A4",
  "orientation": "landscape",
  "width_mm": 297.0,
  "height_mm": 210.0,
  "paper_units": "mm",
  "model_units": "confirmed_independently",
  "margin_left_mm": 20.0,
  "margin_right_mm": 10.0,
  "margin_bottom_mm": 10.0,
  "margin_top_mm": 10.0,
  "scale": "1:1",
  "source": "user|template|standard|inferred"
}
```

Margins above belong to this worked example, not a universal default. Obtain
margins, title-block dimensions, and projection symbol requirements from the
selected template/standard; otherwise ask or record explicit assumptions.

## 2. Derive Coordinates From The Spec

Let sheet width and height be `W` and `H`, and margins be `L`, `R`, `B`, `T`.
The usable frame is:

```text
frame_min = (L, B)
frame_max = (W - R, H - T)
frame_width = W - L - R
frame_height = H - B - T
```

Require positive frame width and height. Anchor the title block to the selected
frame corner using its measured/template width `TBW` and height `TBH`; for a
lower-right title block:

```text
title_block_min = (W - R - TBW, B)
title_block_max = (W - R, B + TBH)
```

For a BOM above that title block, derive its height from row count and actual
row heights. Reserve the remaining regions for views, dimensions, notes, and
revision information. If content does not fit, change view arrangement, use a
standard smaller viewport scale, add a continuation sheet, or ask the user to
choose a larger sheet. Never move the title block or resize the border using
fixed A3 coordinates.

CADPlan variables contain concrete values, not arithmetic expressions. Compute
`W-R`, `H-T`, title-block anchors, viewport centers, and other derived values
before creating the plan, then store the results as variables. Keep model
geometry at true size; scale viewports, not the model, to fit paper.

### Non-A3 CADPlan Example: A4 Landscape

This example draws only the outer sheet and inner frame. The values implement
the sheet spec above and deliberately do not reuse A3's 420 x 297 dimensions.

```json
{
  "plan_id": "a4-landscape-sheet-frame",
  "description": "Create the selected A4 landscape sheet and derived inner frame.",
  "units": "mm",
  "risk_level": "low",
  "requires_confirmation": true,
  "variables": {
    "sheet_width": 297.0,
    "sheet_height": 210.0,
    "frame_right": 287.0,
    "frame_top": 200.0,
    "margin_left": 20.0,
    "margin_bottom": 10.0
  },
  "steps": [
    {
      "step_id": "outer_sheet",
      "op": "draw_rectangle",
      "args": {
        "x1": 0.0,
        "y1": 0.0,
        "x2": "$sheet_width",
        "y2": "$sheet_height",
        "layer": "SHEET-BORDER"
      },
      "writes": true,
      "save_as": "$outer_sheet_handle",
      "depends_on": [],
      "postconditions": [
        {"type": "exists", "target": "$outer_sheet_handle"}
      ]
    },
    {
      "step_id": "inner_frame",
      "op": "draw_rectangle",
      "args": {
        "x1": "$margin_left",
        "y1": "$margin_bottom",
        "x2": "$frame_right",
        "y2": "$frame_top",
        "layer": "SHEET-BORDER"
      },
      "writes": true,
      "save_as": "$inner_frame_handle",
      "depends_on": ["outer_sheet"],
      "postconditions": [
        {"type": "exists", "target": "$inner_frame_handle"}
      ]
    }
  ],
  "constraints": []
}
```

Validate and dry-run this plan like any other planned modification. Create the
referenced layer through an earlier verified phase or an existing approved
style setup.

## 3. Fit Views Without Distorting Geometry

For each view or aligned view group, measure its model-space extents including
required dimensions and clearances. Given an available paper region `AW x AH`
and content extents `CW x CH` in model units, the limiting fit ratio is:

```text
fit_ratio = min(AW / CW, AH / CH)
```

Account for model-to-paper unit conversion before comparing ratios. Select a
user/standard-approved scale no larger than the limiting fit. Prefer standard
scales required by the applicable module; use a custom scale only when allowed
and label it accurately. Reserve annotation space before accepting the fit.

When views must remain aligned or share a scale, lay them out as one group. A
portrait sheet may require a vertical arrangement; a landscape sheet may allow
a horizontal arrangement. Decide from extents, not from the size name.

## 4. Build Or Update The Layout

1. Inspect `get_document_info`, `get_active_space_info`, units, `get_layouts`,
   existing viewports, and template/title-block context.
2. For an existing sheet, preserve its size and setup unless changing them is
   part of the request. For a new sheet, use `create_layout` and
   `set_active_layout` after the sheet spec is resolved.
3. Create the border, frame, title block, tables, and notes at 1:1 in paper
   units using the derived coordinates.
4. Use `add_viewport`, retain the returned handle, set the required view, then
   call `set_viewport_properties(display_locked=True, custom_scale=...)`.
5. Rescan and inspect actual geometry, viewports, dimensions, annotation
   legibility, clipping, and overlaps. Use a mapped render for visual proof.
6. Confirm outer border dimensions equal `W x H`, all required content is inside
   the intended frame, and viewport scales match the title block.

## 5. Export The Same Size That Was Built

For an ISO A0-A4 PDF plotted from a 1:1 paper-space sheet, pass the resolved
values rather than reusing a previous call:

```python
export_pdf(
    filepath=requested_output_path,
    paper_size=sheet_size,
    landscape=is_landscape,
    plot_window=[0.0, 0.0, sheet_width_mm, sheet_height_mm],
    custom_scale=1.0,
    center_plot=False,
    fit_to_extents=False,
)
```

Here `sheet_size`, `is_landscape`, `sheet_width_mm`, and `sheet_height_mm` are
local variables populated from the current sheet spec, not literal MCP argument
names to send as strings. For a portrait ISO sheet, `landscape=False`. For a
custom size or unavailable canonical medium, use the configured custom layout
and verify its media before plotting; do not silently substitute another size.

After export, verify both the PDF page dimensions/orientation and visual
content. A successful `export_pdf` response alone does not prove that the plotter
selected the requested paper. Report any media fallback or unverified page size.

## Sheet Acceptance Checklist

- Sheet size and orientation came from the current request, template, standard,
  or an explicitly recorded recommendation.
- `W`, `H`, frame, title block, BOM, notes, and viewports use the same resolved
  sheet spec.
- A0, A1, A2, A3, A4, portrait, landscape, and configured custom sizes follow
  the same formulas; no branch copies A3 coordinates.
- Model geometry remains true size and model units are not confused with paper
  millimetres.
- The exported PDF page matches the selected dimensions and orientation, with
  no clipped views, overlapping BOM/title block, or illegible annotations.
