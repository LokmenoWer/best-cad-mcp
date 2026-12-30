# What we verified in AutoCAD 2020

The v1.10.0 checks used the Simplified Chinese desktop edition of AutoCAD 2020 on Windows, ActiveX 23.1 and a millimetre template. They exercise the public MCP interface against disposable drawings. Other AutoCAD releases, localized profiles, input devices and print drivers can behave differently.

[Tool-by-tool results](evidence/v1.10.0/autocad-capabilities.json) · [Dimension readbacks](evidence/v1.10.0/dimension-edits.json) · [ActiveX type library](evidence/v1.10.0/activex-audit.md) · [Recorded calls](evidence/v1.10.0/dispatch-counts.md) · [Example DWGs](../examples/planetary-drive/README.md)

For a connection check on another release, run only the target CAD application and use `cad-mcp-doctor --check-autocad --json`. The `autocad_com_live` check reports the ProgID that actually connected. If `progid_fallback` is true, a different ProgID worked after the one in `CAD_MCP_AUTOCAD_PROGID` failed. Confirm the product and version in the running application, especially for a generic alias. Test drawing reads separately.

## Can I change the label without changing the measurement?

Yes. On the test drawing the diameter was 20 mm before and after the change. The radial dimension measured 10 mm. Both saved the exact override `REF <>` and the requested text positions. The aligned dimension reverted to automatic text and still measured 40 mm after reopening.

| Native dimension created by the test | Value after reopening | Saved override |
| --- | ---: | --- |
| Aligned | 40 mm | Empty |
| Rotated | 35 mm | `REF <>` |
| Radial | 10 mm | `REF <>` |
| Diametric | 20 mm | `REF <>` |
| Ordinate | 145 mm | `REF <>` |
| Two-line angular | π/2 rad | `REF <>` |
| Three-point angular | π/2 rad | `REF <>` |
| Arc length | 23.561945 mm | `REF <>` |

Values are rounded here. The [native report](evidence/v1.10.0/dimension-edits.json) stores the before, after and reopened values by handle. The [test client](../scripts/verify_dimension_edits.py) also tried `参考 REF <>`, the literal `42 ±0.1` and an empty string on each type. Literal overrides can hide the measured value. Use `<>` to keep it in the label. Check the appropriate linear or angular units before interpreting the number.

1. Inspect the active drawing and the selected object with `get_document_info` and `get_current_selection`. Read `get_dimension_measurement` with its handle. Use a copy of the drawing.
2. Call `set_dimension_text_override` with the handle and `text="REF <>"` or `text=""`. To move only the label, call `set_dimension_text_position` with `text_x`, `text_y` and `text_z` in world coordinates. Leave `with_leader` unset to preserve independent movement with or without a leader. When moving text that would drag the dimension line with it, the tool first sets `TextMovement` to 2.
3. Compare the native `measurement`, `text_override`, `text_position`, style and available definition points. Check the saved DWG when persistence matters. A readback failure can follow a successful native write. Inspect the result before retrying.
4. For ordinary TEXT or MTEXT, use `set_text_properties` in the `full` profile. Dimension handles and text handles are checked separately.

The [leader test](../scripts/verify_dimension_leaders.py) moved a label on an 80 mm aligned dimension with `with_leader=true`, moved it again without specifying the option, then removed and restored the leader at the same coordinates. The [seven DXF exports](evidence/v1.10.0/dimension-leaders.json) show that the leader segment appeared and disappeared as requested, with unchanged definition points and dimension line. Four repeated requests left the drawing's `DBMOD` at zero. The setting applies to one dimension, independently of the document's [DIMTMOVE setting](https://help.autodesk.com/cloudhelp/2020/FRA/AutoCAD-ActiveX-Reference/files/GUID-BD0CF26B-A928-4C51-AE8A-04C6CBC4012D.htm).

For a multi-step edit, a CADPlan can test `measurement`, `text_override` and `text_position` separately. The override is case-sensitive, including the empty string. The position is a world-coordinate point. The measurement uses the entity's native units. A check against a TEXT handle fails even if its displayed string matches. The [cover example](../examples/planetary-drive/verify_annotation.py) protects the native dimension measurement and the circle it describes.

Additional cases cover two leader types, continued and baseline dimensions, text alignment, replacement and six QDIM modes that produced twelve dimensions. We checked style overrides before and after copying and editing styles. A missing saved style value is reported as unknown. The current document's DIMLFAC override can differ from the saved style.

In the [P-018 trial](evidence/v1.10.0/cover-label.json), an attempted `42 ±0.1` override on dimension `1EA` conflicted with the 40 mm bore at `96`. The plan raised `dimension_value_mismatch`. After the undo request, we separately checked the restored text, position, measurement and circle. This test used an unambiguous binding and enabled plan validation. A direct override can intentionally display an arbitrary label. A successful override alone cannot certify that its meaning is correct.

### What was actually saved in the DWG?

The [independent check](../scripts/verify_native_dwg.mjs) looks up each dimension in the binary DWG by its original handle. It compares the stored measurement, user text and position against the public MCP responses. Then it looks up the generated block that draws the annotation and checks its MTEXT position and display string.

The [binary checks](evidence/v1.10.0/native-dwg.json) also resolve the generated text on the P-018 cover itself. With the bore fixed at 40 mm, the three files displayed `40 ±0.1`, `REF ∅40` at the moved position and `∅40` after clearing the override. The assembly files carry the class warning described below.

The eight dimension records include `REF ∅20`, `REF R10`, `REF 90°` and `REF 23.56`. Clearing the aligned label restored `40`. The arc-length dimension required a direct record lookup because the decoder omitted it from the high-level entity list. The dimension file produced no decoder warnings. These strings apply to the ISO-25 test style. Fonts, precision and decimal separators can vary across installations.

To check the supplied files directly, extract [P018-drawings.zip](https://github.com/LokmenoWer/best-cad-mcp/releases/download/v1.10.0/P018-drawings.zip) and pass `--drawings P018 --annotation P018/labels` to the independent reader, without `--dimensions` or `--arrays`.

To repeat the check, run the native dimension test below, then use Node.js with the [independent LibreDWG reader](https://github.com/mlightcad/libredwg-web). It is an optional development tool. The command below includes the three annotation copies and the block arrays from the reproduction steps at the end of this page. To compare only the two published DWGs, omit `--dimensions`, `--annotation` and `--arrays` with their arguments.

```powershell
npm install --prefix build/dwg-checks --ignore-scripts --save-exact "@mlightcad/libredwg-web@0.9.16"
node scripts/verify_native_dwg.mjs --dependencies build/dwg-checks --dimensions build/dimensions --annotation build/orbit-label --arrays build/capabilities/multiple_insert.dwg --output build/native-dwg.json
```

The assembly pair had an [unhandled class warning](https://github.com/LibreDWG/libredwg/blob/master/include/dwg.h). The comparison covers decoded model geometry, table placement and display objects. See the [additional ActiveX and DXF checks](validation-v1.10.0.md#assembly-drawing) for cell data.

## How much of the tool surface was exercised?

The [coverage index](evidence/v1.10.0/autocad-capabilities.json) maps each passing scenario to its successful calls and expected refusals. The final 96 scenarios recorded 4,306 calls, including deliberately invalid requests. The tool counts below also include the dimension round trip and the [design workflow](evidence/v1.10.0/autocad.json). The first full pass found a missing dictionary name. AutoCAD exposes some entries through collections such as `IAcadGroups`. The corrected lookup checks that the named key resolves to the same handle. The `links` scenario passed on rerun.

| Outcome | Tools in the `full` profile | Evidence |
| --- | ---: | --- |
| At least one successful call in a passing scenario | 326 | 96 capability scenarios plus the two round trips. 72 tools also have a negative case. |
| Refusal exercised | 3 | Invalid preview mode, missing plot device, unsupported password setting |
| Process control | 1 | [Separate disposable process](../tests/test_restart_process.py) acknowledged `restart_mcp` and exited with the requested status |
| Interactive selection | 1 | `select_on_screen` reached the native prompt. A completed operator pick is unverified. |

These 331 names include local database, discovery and process tools. Several tools can call the same ActiveX method. Success for one case does not establish every combination of arguments, every object subtype or every internal helper.

The file driver responded to a 2:1 window plot of a 75×49 mm drawing with a 150×98 mm footprint within 0.5 mm. For `plot_to_file`, specify `layout_name` to require a single active layout. An incorrect name is rejected before submission. The [SetLayoutsToPlot](https://help.autodesk.com/cloudhelp/2023/ESP/AutoCAD-ActiveX-Reference/files/GUID-514B4377-CFE5-403F-87A7-B0D3AB16CC66.htm) method is void. The static audit flags a defensive test for an explicit `False` from adapters. Native success is assessed at the file and layout checks. The optional `get_application_info(include_arx=true)` reports loaded module names and a count, with paths stripped from this list.

### Operations with special requirements

- **Screen selection.** Only call `select_on_screen` when someone is using the AutoCAD window. Enter finishes a selection and Esc cancels it. Stopping the client or timing out can leave AutoCAD waiting for input. Check `is_autocad_idle` before continuing. For unattended work, use handles, `select_at_point` or a bounded selection. Zoom to the target first and check the returned handles. Visibility depends on [SELECTIONOFFSCREEN](https://help.autodesk.com/cloudhelp/2020/ENU/AutoCAD-Core/files/GUID-2609B540-EF39-45B5-8682-FEC7F16B77DE.htm).
- **Printing.** The automated runs produced PDF, DWF and BMP files and checked virtual file plotting and settings restoration. No physical printer received a job. `plot_to_device` requires a specific available device or an explicit `use_current_device=true`. Check the queue before retrying after a connection loss. The suite tested rejection of a missing PC3 and a bad preview mode. A successful device submission and interactive preview remain manual checks. Autodesk documents [device selection](https://help.autodesk.com/cloudhelp/2020/ENU/AutoCAD-ActiveX-Reference/files/GUID-55FEED17-E697-4CF3-B9C3-6ACCF060672F.htm) and the [interactive preview](https://help.autodesk.com/cloudhelp/2020/ENU/AutoCAD-ActiveX-Reference/files/GUID-6126F7B4-B02D-4EDA-B297-BCCAF6D92ADF.htm).
- **Passwords.** AutoCAD 2016 removed password encryption through [SecurityParams](https://help.autodesk.com/cloudhelp/2019/ENU/AutoCAD-ActiveX-Reference/files/GUID-5DB358E5-F631-4172-8E70-04FD26AC4460.htm). The legacy tool returns an error without saving or echoing its input. Do not send secrets.
- **File dependencies.** The replacement reader checks referenced drawings, images and fonts. Autodesk discontinued [FileDependencies](https://help.autodesk.com/cloudhelp/2026/ESP/AutoCAD-ActiveX-Reference/files/GUID-2911672D-935E-4B10-90AF-F8C39B97D1CD.htm). Vertical products may store other dependencies in custom objects.

### How text replacement handles a redraw

A live run of `selection_text` failed with `Add.Delete` immediately after highlighting text. An error during cleanup could hide the original error. Now, `replace_text` checks that AutoCAD is idle and that the number of enumerated entities equals the native selection count. It releases the temporary set before editing. A failed lookup of the Delete method during a redraw can be repeated once. The Delete call and text writes are never replayed. A cleanup error includes both failures if the original operation also failed.

In the [25-pair test](evidence/v1.10.0/text-replacements.json), each round alternated a color change and a prefix replacement on one TEXT and one MTEXT. All 50 replacements matched on readback. A third label retained its color and value across the 25 rounds and after reopening the DWG. The reopened strings were `valve-40`, `valve-41` and `keep-42`.

A [two-drawing check](evidence/v1.10.0/foreign-text-group.json) held an undo group open in one file and switched to another. A read-only search found `guard-40` in the second file. The same search with a color change and a separate replacement request were both refused. Its text remained `guard-40` and `DBMOD` stayed at zero. The drawing that owned the group remained empty.

The same redraw problem also surfaced as `Add.Item` when selecting an imported R12 polyline. The [selection tests](../tests/test_selection_operations.py) check single dispatch of the selection, recovery of mandatory read lookups and cleanup when no complete result was obtained.

Before each write the tool compares the text against the value it selected. On a partial failure, inspect the changed and unchanged objects before retrying. A different object in the same batch may already have been updated. `find_text` returns up to twenty matches. Set `highlight_color=0` for a search that leaves colors unchanged.

### What happens when a drawing closes during a redraw?

In a two-file trial, AutoCAD closed the requested file but the first inspection of the remaining documents failed. A separate query found only the expected survivor. A missing acknowledgement can therefore mean that the operation took effect. After a close, inspect `list_open_documents` before you retry.

The controller now takes the document list, native identities and active drawing from the same application. It checks for changes during enumeration and refuses ambiguous full paths. It can repeat a mandatory read once if AutoCAD is busy or a redraw prevents pywin32 from resolving that property. It never sends a second `Close`. If inspection still fails, the tool returns an error explaining which read failed. [Tests](../tests/test_document_view_regressions.py) cover duplicate paths, a changed application, unreadable properties, a driver that ignored the close and a rejected close request.

### Does the next command see the correct layout?

One run lost the first document count during a layout change. Reading the count a second time after locating the active document created an extra opportunity to lose the connection during redraw. The controller now resolves the active document once for that check and verifies the identity of the requested layout after activation.

We [switched back and forth 16 times](evidence/v1.10.0/layout-switches.json) between the model and a new layout called `ProbeSheet`. On each of the 32 switches, the next command checked the drawing path, the active space and the `CTAB` tab name. All three agreed. After saving and reopening the drawing, the model tab was still active.

### How system variables are verified

`set_variable` reads the native type before writing and checks the result on the same document. It preserves text such as `01` and rejects fractional values for integer variables. A temporary rejection during readback can trigger a second read. The tool never resends the write. A change to a system variable may affect AutoCAD settings outside a drawing's undo history. Keep the previous value if you need to restore it.

The [native case](../scripts/check_document.py) set `CLAYER` to `01`, drew a line, restored layer `0` and reopened the file. The line was still on `01`. The same test set `USERI5` to 37 and `USERR5` to 32.625. A rejected `37.5` write to `USERI5` left 37 intact. Temporary plot and file settings are restored on the document that supplied them. A failure to verify restoration is reported separately from dispatch.

### Checking a proposed edit before writing

Call `dry_run_cad_plan` with only `plan` to inspect the steps offline. To see existing objects on the active drawing, pass `target_display="show"` as a second argument. The server checks the source drawing, the scan and the live preconditions before highlighting anything. The temporary set must contain exactly the expected handles. An unknown handle rejects the request. New objects have no handles to display before execution.

Pass the same plan with `target_display="clear"` to remove the highlight. A regen also clears it. Check that the objects are on visible layers and in view. AutoCAD supplies no pixel-level confirmation of visibility. The [interrupted edit](evidence/v1.10.0/continuation.json) records the eight initial and five remaining handles, including the before-and-after check of `DBMOD`.

### Does the exported picture line up with the drawing?

A previous full run exposed intermittent failures in `files_view` and `vision_trace` after a redraw. AutoCAD could reject an immediate read. In some cases pywin32 reported a missing member such as `ModelSpace`, `Delete` or `SummaryInfo`. The view exporter waits for idle before selecting entities and before removing its temporary selection. A failed document snapshot can be read again once after checking that the same drawing is active. Neither path repeats the submitted command or export.

The [calibration run](evidence/v1.10.0/view-calibration.json) paired a direct WMF export with a mapped one 40 times. For each corresponding PNG, the test projected the two endpoints of a line and four points on a circle. It then searched for foreground pixels in the file, independently of the inverse transform. The largest distance among 240 checks was 1.155 pixels. The acceptance limit was 3 pixels. This measures a known, unobstructed drawing in one view. Use entity handles and measured geometry for the final edit.

### What if the user rotates the coordinate system?

AutoCAD's [TARGET variable](https://help.autodesk.com/view/ACDLT/2026/ENU/?caas=caas%2Fdocumentation%2FACD%2F2014%2FENU%2Ffiles%2FGUID-0649E4B8-B11A-411E-96CE-125BEBEB5B42-htm.html) describes a point in the current user coordinate system (UCS). A named view stores its [Target property](https://help.autodesk.com/cloudhelp/2024/ENU/AutoCAD-LT-ActiveX-Reference/files/GUID-F85C09CF-FA62-4579-9274-BB6B40AF6728.htm) in world coordinates (WCS). In our [rotated UCS](evidence/v1.10.0/rotated-view.json), the origin moved to (10, 20), the axes rotated by 90°, and the target read (−20, 10). Storing those numbers unchanged shifted the restored view by more than 22 drawing units. Its actual world target was (0, 0).

`get_current_view` retains the native values. When the coordinate frames differ, use `wcs.center`, `wcs.target` and `wcs.direction` to compare the camera to drawing geometry. The conversion treats the direction as a vector. The test restored the world center (14, 9) and height 40 both immediately and after reopening.

A fit-to-extents image had masked the original mapping problem. We [shifted the view center to (88, 66)](evidence/v1.10.0/rotated-mapping.json) with height 90 and kept extra space around the drawing. The six projected points landed within 1.66 pixels of a stroke. Panning to an empty area now returns zero visible handles. A failed camera read on a live document prevents a new mapping. Estimated image sizes or offline bounds carry a low-confidence flag through subsequent pixel lookups. A genuine 1600 × 1000 image keeps its own dimensions.

### Does a rotated view point at the right objects?

We then enabled [UCSFOLLOW](https://help.autodesk.com/cloudhelp/2020/ENU/AutoCAD-Core/files/GUID-C07B8F08-8854-4A84-94A6-98C5B9A2522A.htm) so the camera turned with the coordinate axes. A world-to-pixel-to-world round trip had passed with the wrong sign in both matrices. Our first projection onto the raster put a line endpoint on the other side of the image and reported an off-screen circle as visible. In the [corrected trial](evidence/v1.10.0/twisted-mapping.json), the X direction (4, 3) projected horizontally, the six test points were within 1.38 pixels of strokes, and the circle at (40, 130) was excluded. The filter checks both world and screen rectangles. An [independent experiment with reversed orientations](agent-architecture.md#can-an-agent-verify-its-own-camera) exposes both incorrect transforms even though each inverts cleanly. Reproduce it with `python scripts/verify_view_projection.py` and Pillow. A box intersection alone does not prove that a stroke is visible or that another object does not obscure it.

The [ActiveX View object](https://help.autodesk.com/cloudhelp/2020/ENU/AutoCAD-ActiveX-Reference/files/GUID-1B9C7D36-0905-4C20-84C5-53714379B811.htm) has no setter for the twist in [DXF group 50](https://help.autodesk.com/cloudhelp/2020/ENU/AutoCAD-DXF/files/GUID-CF3094AB-ECA9-43C1-8075-7791AC84F97C.htm). Copying the center, target, direction and size restored a world center of (110, 0) with zero twist. For a nonzero twist, `save_named_view` now calls the native [−VIEW Save command](https://help.autodesk.com/cloudhelp/2020/ENU/AutoCAD-Core/files/GUID-21738F8B-82B0-4911-A215-227EB54FCE5D.htm) with a generated identifier and sets the requested name through ActiveX. The [test](../scripts/check_native_variants.py) rejected a duplicate `端盖 斜视图` after a pan and recovered center (88, 66), height 124 and the original rotation, including after reopening the DWG. In a [bottom view](evidence/v1.10.0/bottom-mapping.json), the six points landed within 0.75 pixels after reversing X. Bottom and non-plan views retain a low-confidence warning.

To isolate the effect of restoring a view, both tests first switched to a known top view with zero twist. They repeated this reset after reopening the file. Each test compared `VIEWTWIST`, the world center, direction and height with the original view after each restore. The ActiveX view record does not expose its expected twist. If orientation matters in a new drawing, retain the original `get_current_view` result and compare it after the restore.

Use the Model tab for mapped exports. The [paper-space test](../scripts/check_document.py) checks that a layout returns `paper_space_unsupported` before creating an output file. For an image without a mapping use `export_view_image`.

### Block arrays and fractional spacing

A 3×4 grid of radius-1 circles with intervals of 15 and 20 measured just 2×2 in `GetBoundingBox`, even after regen and reopen in AutoCAD 2020. The [block array helper](../src/minsert.py) expands that first instance's WCS box along the rotated row and column directions in the block's plane. It takes the same number of calculations for a 3×4 array and a 300×400 array. The resulting box was 62×32. After a 90° rotation and a factor-of-two scale it measured 64×124. ScaleEntity updates the intervals as well.

Our installed `AddMInsertBlock` signature accepts integer intervals. Passing 15.25 and −20.75 directly left 15 and −20 in the file. The controller now sets the [double-precision spacings](https://help.autodesk.com/cloudhelp/2026/ENU/AutoCAD-ActiveX-Reference/files/GUID-E1B0C3DC-ECF3-41CC-81E8-E8179C08E6C8.htm) after insertion when necessary, then checks both intervals and the row and column counts. The [independent reader](../scripts/verify_native_dwg.mjs) enumerated the placements from the saved DWG, including the negative interval and a 0.125 mm interval. Its bounds matched those checked by the public MCP client.

### How to interpret a table edit

Read `cell_text_matches`, `row_height_matches` and `column_width_matches` for the values requested in an edit. On this installation there is no persistent automatic row-height switch. To set fixed heights for the current operation, send explicit `row_heights` and inspect `actual_row_heights`. A later cell edit can change those heights. A zero collision count is meaningful only when `collision_check_complete` is true.

The native table retained `01`, an empty cell and `参考 <>±0.1` after reopening. The `fault_missing_setcellvalue` case hid `SetCellValue` from the capability probe only. The fallback `SetText` and subsequent `GetText` went to the real table. We also checked a style created by typeface (`Arial`) and styles created by filename (`arial.ttf` and `romans.shx`). Font, height and width readbacks now guard the creation receipt.

### Why did a two-row table report a height of 0.18?

We requested a text height of 2.5 for all three row types. AutoCAD returned 0.18 for the data type. The table contained a title and a header, with no data row to format. A table can also suppress its title or header, so counting the rows does not tell us which types exist.

`format_table` now checks [GetRowType](https://help.autodesk.com/cloudhelp/2026/ENU/AutoCAD-ActiveX-Reference/files/GUID-B1B8AE63-5887-4386-A1F6-7C72B32B5E98.htm) before writing any requested text heights. It stops reading types once it finds every requested type. For each type present, [SetTextHeight](https://help.autodesk.com/cloudhelp/2026/ENU/AutoCAD-ActiveX-Reference/files/GUID-35CC52D6-03C1-48EE-90A3-97DFBBAC33C3.htm) must be followed by a matching [GetTextHeight](https://help.autodesk.com/cloudhelp/2026/ENU/AutoCAD-ActiveX-Reference/files/GUID-49AC8768-B650-4D1B-94E8-2F5F72F411C2.htm) after the final update. The receipt separates `actual_text_heights` from `skipped_text_heights`. If none of the requested row types exists, or a row type is unreadable during the check, the request stops before any column, margin or height changes.

We gave each row a unique label and [measured its exported MTEXT](evidence/v1.10.0/table-heights.json) after saving and reopening the DWG. The two-row table showed 2.5 and 2.0 mm. The four-row table showed 3.0, 2.5 and 2.0 mm for title, header and data. A data-only height request on the short table also specified a new column width. AutoCAD's `DBMOD` remained zero after the refusal.

### Why can AutoCAD return a different font name?

Windows can return the [localized name of an East Asian typeface](https://learn.microsoft.com/en-us/windows/win32/api/wingdi/nf-wingdi-enumfontfamiliesexw). In the Chinese AutoCAD session `SetFont("SimSun", …)` succeeded, but `GetFont` returned 宋体. The server now verifies that the English and localized names both resolve to the same single installed family before accepting that difference. If a TrueType collection leaves `FontFile` empty, `get_text_styles` displays the family reported by the style.

We created [12 text styles](evidence/v1.10.0/localized-fonts.json) with both names of SimSun, NSimSun, SimHei, Microsoft YaHei, FangSong and KaiTi. After reopening the DWG we checked the style and `参考 直径 40 ±0.1` on each text handle. An independent DXF reader checked the text, family, height and width. SimSun and NSimSun remained distinct.

### What happens when a gradient update fails?

A failed conversion can leave a hatch partially changed. The tool tries to restore the original pattern and checks the applicable properties. For user-defined patterns it reads [spacing](https://help.autodesk.com/cloudhelp/2026/ENU/AutoCAD-ActiveX-Reference/files/GUID-18C8D938-C657-4856-87F8-DBE14205E7B4.htm) and the [double-hatch setting](https://help.autodesk.com/cloudhelp/2026/ENU/AutoCAD-ActiveX-Reference/files/GUID-645969D5-9475-4413-8AD1-8F410DBD333B.htm). Predefined patterns use [scale](https://help.autodesk.com/cloudhelp/2024/ENU/AutoCAD-ActiveX-Reference/files/GUID-B18585CA-9CB1-400C-BD9E-EC227F3EB3C4.htm). [Injected failures](../tests/test_native_compatibility.py) exercise this recovery. Inspect the original handle if restoration is unconfirmed.

In the `fault_gradient_readback` case, AutoCAD converted a real ANSI31 hatch to CYLINDER. The [test](../scripts/verify_autocad_capabilities.py) raised an exception after reading the gradient so the production recovery code would run. After `SetPattern`, saving and reopening, the hatch was associative with one loop, scale 1.25, angle 15° and area 1,000 mm². A separate four-edge island test measured 1,000 → 950 → 1,050 mm² after adding one hole and then a detached outer loop.

## Which ActiveX methods actually returned?

Across the capability, dimension and design workflow runs, pywin32 recorded a normal return for **158 of 163 distinct method names**. See the [method and source table](evidence/v1.10.0/dispatch-counts.md) or the [raw counts](evidence/v1.10.0/dispatch-counts.json). A single method such as `Item` can resolve many different types. The recorder matched a normal return to **354 of 401 direct call sites**, saw only exceptions at 2 sites and recorded no direct event at 45 sites. The two exception-only sites checked for an [existing reference name](../src/cad_controller.py#L3866) before attaching an Xref and tried to [resolve a deleted handle](../src/cad_controller.py#L4266). These observations tell us how the absent-object paths behaved. A method can return normally with a failure code. Use the DWG and exported results above to judge the edit.

The automated count excludes the attended screen selection, print preview and device submission (`SelectOnScreen`, `DisplayPlotPreview` and `PlotToDevice`). It also excludes loading and unloading application extensions (`LoadArx` and `UnloadArx`). The latter two are internal helpers without public MCP tools. All five have matching type-library declarations. None has a verified normal return in these runs. The recorder counts method calls only. Use the separate readbacks above to verify properties such as `TextOverride`.

## What the static audit can tell you

Extract the [drawing package](https://github.com/LokmenoWer/best-cad-mcp/releases/download/v1.10.0/P018-drawings.zip) and open `Checks-EN.html` or `Checks-ZH.html`. In **COM properties**, search `TextOverride` for two reads and a write. The same page lists 293 candidate property names and a separate group of 31 expressions whose names depend on runtime values. One source expression can try several names. Use **Dimensions** to check a saved value or **COM methods** to see observed method returns. The full static scan is in `evidence/activex-static.json` inside the ZIP.

The [inventory](evidence/v1.10.0/activex-audit.md) compares call sites, access modes and argument counts with the registered library. The 23.1 installation labels its shared `acax23enu.tlb` file “AutoCAD 2019 Type Library”. The report includes its fingerprint. All 163 distinct method names appear in that library. The audit lists receivers it cannot infer, property names determined at runtime and output parameters separately.

- Native tests set and read segment widths on a lightweight polyline and an R12 DXF polyline. One legacy `GetWidth` output has no direction flag in the type library. Tests also cover gradient RGB values, hatch loops, XData, interference solids and leader indexes.
- Eleven optional property names are absent from this library, across fifteen possible accesses. Two are alternate automatic row-height properties. The others are alternate dimension definition points and handle associations. Missing probes cannot establish a successful write, an association or a point location. Inspect the actual table row heights and the warnings. Geometric candidates can be ambiguous.
- Several internal helpers have no registered MCP entry point. The inventory includes source locations even where a public workflow cannot exercise them. Strict audit mode reports the outstanding aliases.

### Catch regressions without an AutoCAD installation

The [portable snapshot](../tests/fixtures/activex-23.1.json) contains the 578 referenced signatures and relevant enums from 146 interfaces. The [offline test](../tests/test_autocad_com_audit.py) scans production Python on every test run. It rejects access mismatches and new unknown members. The eleven compatibility probes above are allowed only at their specific call sites and access modes. The test also injects a misspelled `TextOverride`, a write to `Measurement` and a one-argument `Move` to check that each would be caught.

```powershell
python scripts/audit_autocad_com.py --contracts tests/fixtures/activex-23.1.json --output build/portable-audit.json
python -m pytest -q tests/test_autocad_com_audit.py
```

Only signatures exercised by the source scan are stored. A new member or overload may be valid and absent from the snapshot. Check it against an installed type library, review its real behavior and refresh the snapshot with `--save-contracts tests/fixtures/activex-23.1.json`. The `--strict` switch reports every mismatch, including the optional probes.

## Reproduce locally

Install the development, geometry and visual dependencies from a [Git checkout](../README.md#develop-and-verify). Use a separate idle AutoCAD session with an ISO millimetre template and the stock PDF and DWF drivers. The absolute-path check looks under the AutoCAD 2020 user profile. If necessary, set `CAD_MCP_PDF_PC3` to the full path of your installed `DWG To PDF.pc3`. Run one job at a time. The dedicated named-plot case uses the installed named-style ISO template or `CAD_MCP_STB_TEMPLATE`. The suite creates many disposable files and may open a PDF viewer. Leave unrelated drawings closed. Each output directory must be new.

```powershell
python scripts/audit_autocad_com.py --progid AutoCAD.Application.23.1 --output build/audit.json --markdown build/audit.md
python scripts/verify_autocad_capabilities.py --output-dir build/capabilities
python scripts/verify_dimension_edits.py --output-dir build/dimensions --styles --qdim
python scripts/verify_dimension_leaders.py --output-dir build/dimension-leaders
python examples/planetary-drive/verify_annotation.py --output-dir build/orbit-label
python scripts/verify_design_workflow.py --output-dir build/workflow
python scripts/summarize_autocad_checks.py --manifest build/capabilities/manifest.json --dimensions build/dimensions/report.json --workflow build/workflow/report.json --output build/coverage.json
```

For the repeated export, replacement and font checks used here, add `--view-pairs 40 --text-pairs 25 --localized-fonts` to the capability command. This requires all six font families listed above. To run just those cases, also add `--cases files_view selection_text typeface`.

For a targeted repeat, specify `--cases links` with a fresh directory. Supply a second `--manifest` to the summary script. The later result replaces the whole case and the index retains the failed attempt. The index also carries a SHA-256 digest for each available [public case report](../scripts/summarize_autocad_checks.py). [The release tests](../tests/test_capability_evidence.py) compare canonical JSON and check the original raster bytes so a shorter rerun cannot silently replace a different measurement. The full `checks.json` includes local paths and document details. Review private transcripts before sharing them.

The recorder accepts `--progid AutoCAD.Application.23.1` before the output path, or the `CAD_MCP_AUTOCAD_PROGID` environment variable. Only combine reports that use the same source revision and type library. Keep a single AutoCAD instance running.

For a count of native method names that actually returned through pywin32, CPython 3.12 and later can run the same clients under an [optional recorder](../scripts/record_autocad_dispatch.py). It observes generated method wrappers in the verification process and stores neither arguments nor return values. One name may cover several receiver types. A second counter matches direct callers to a unique source location by file, line and method. Ambiguous lines and calls through adapters can increase the method count without crediting a particular site. A normal method return can still report rejection. Property reads, dynamic access through other adapters and calls outside generated wrappers are outside this measurement.

```powershell
$env:CAD_MCP_AUTOCAD_PROGID = 'AutoCAD.Application.23.1'
python scripts/record_autocad_dispatch.py build/methods.json capabilities --output-dir build/cases-with-counts --view-pairs 40 --text-pairs 25 --localized-fonts
python scripts/record_autocad_dispatch.py build/dim-methods.json dimensions --output-dir build/dims-with-counts --styles --qdim
python scripts/record_autocad_dispatch.py build/workflow-methods.json workflow --output-dir build/workflow-with-counts
python scripts/record_autocad_dispatch.py --markdown build/combined.md build/combined.json combine build/methods.json build/dim-methods.json build/workflow-methods.json
```

[Attended checks](../scripts/verify_autocad_interactive.py) are separate. Review the selected file driver before running the optional virtual-device case. The [legacy single-tool diagnostic](../scripts/verify_autocad_mcp_tools.py) generates example arguments and can invoke operations with global effects when explicitly enabled. Use the scenario tests above to verify a drawing outcome.
