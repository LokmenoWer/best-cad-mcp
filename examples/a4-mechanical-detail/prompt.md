# Live AutoCAD A4 mechanical-detail prompt

Use the `precise_draw_from_spec` workflow with the active AutoCAD session.

Create a production-style **A4 landscape (297 x 210 mm)** mechanical part-detail
sheet titled `FLANGED HUB — A4 DETAIL`. Use millimetres and true-size 1:1
model-space geometry. Apply generic mechanical drafting practice without
claiming formal ISO, GB, ASME, or other standards compliance.

Show:

- a circular front view with an 80 mm outside diameter, 60 mm shoulder,
  30 mm through bore, and four 8 mm holes on a square 48 mm pitch;
- an aligned longitudinal section with a 12 mm flange and 58 mm hub length,
  50 mm hub outside diameter, and a 30 mm through bore;
- real centerlines, diameter/linear dimensions, a four-hole leader, ANSI31
  section hatches, view labels, concise technical notes, and a controlled title
  block;
- an outer A4 sheet, derived inner frame, title block anchored to the lower-right
  frame, units, scale, revision, and `DEMO - NOT FOR MANUFACTURE`.

Resolve every border, title-block, view, annotation, and plot coordinate from the
A4 landscape sheet spec. Do not copy A3 coordinates or scale the model geometry
to imitate paper scaling. Use true CAD dimensions and hatches, not text/line
substitutes.

Before editing, inspect the active document, space, and units. Create a new blank
drawing, use bounded CADPlan phases, validate and dry-run every phase, and execute
transactionally. The user authorizes modification of that new demo drawing plus
saving and exporting only to this example's documented paths. After execution,
rescan, build CAD-IR, detect mechanical semantics, bind dimensions, extract and
check constraints, validate geometry, and export visual evidence. Verify that the
PDF is one-page A4 landscape, not merely that the export call succeeded. Limit
visual repair to two evidence-led rounds.
