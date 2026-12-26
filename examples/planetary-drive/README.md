# P-018 · Planetary drive

[![Three-planet reduction stage, axial section through a pin, cover and gear mesh with a native parts table](../../docs/images/orbit-sheet.png)](orbit-10.pdf)

This is a reproducible **AutoCAD 2020** study in millimetres. A fixed ring, sun input and carrier output give a nominal reduction of `1 + 60 / 18 = 4⅓`. The cover has eight mounting holes at 45° intervals, starting 22.5° from +X. The design exercise changes the through diameter while retaining the centers and counterbores.

| Version | Native drawing | Interchange | A1 plot |
| --- | --- | --- | --- |
| Original, Ø9 | [orbit-09.dwg](orbit-09.dwg) | [orbit-09.DXF](orbit-09.DXF) | [orbit-09.pdf](orbit-09.pdf) |
| Revised, Ø10 | [orbit-10.dwg](orbit-10.dwg) | [orbit-10.DXF](orbit-10.DXF) | [orbit-10.pdf](orbit-10.pdf) |

This concept drawing omits manufacturing tolerances, fastener selection and strength calculations. The three-dimensional illustration on the project home page uses profiles from the DXF. The editable files above contain the 2D drawing.

## Explore the edit and recovery plans

[Download the bilingual inspector](https://github.com/LokmenoWer/best-cad-mcp/releases/download/v1.10.0/P018.html) and open the saved file in a browser. It works offline. The first tab shows the DXF geometry and original coordinates for any of the eight handles. In **Resume an edit**, the first view matches the [AutoCAD interruption](../../docs/evidence/v1.10.0/continuation.json). Only two edits were confirmed. A new process measured three finished holes and changed just the other five. Toggle any hole to try a different state, then choose **AutoCAD trial** to restore the recorded one.

Choose **Check a label** to compare three native plots of bore `96`. Try **Linked value** to see how `REF <>` appears in the saved dimension block. Expand the rejected value to see why the 42 mm test was undone. The hashes under the comparison identify each source PDF and DWG in the drawing package.

[Download all drawings and the inspector](https://github.com/LokmenoWer/best-cad-mcp/releases/download/v1.10.0/P018-drawings.zip) · [256 recorded plans](../../docs/evidence/v1.10.0/feature-recovery.json) · [Experiment design](../../docs/validation-v1.10.0.md#what-happens-after-an-interruption)

The [drawing package](https://github.com/LokmenoWer/best-cad-mcp/releases/download/v1.10.0/P018-drawings.zip) also includes `Checks-EN.html` and `Checks-ZH.html`. Extract the archive first so that the links to the drawings work. Search for `1EA` to see the cover dimension, `REF ∅20` to see the display text in another DWG or `GetWidth` to find the method calls. The source links open the tagged revision on GitHub.

## Check it without running AutoCAD

From the repository root, with Python 3.11 or newer, install the standalone DXF reader and compare both files.

```powershell
python -m pip install "ezdxf==1.4.5"
python examples/planetary-drive/verify_dxf.py examples/planetary-drive
```

[Recorded DXF result](dxf-verification.json) · [Comparison code](verify_dxf.py) · [Independent DWG results](../../docs/evidence/v1.10.0/native-dwg.json)

To read the DWGs directly, use the [optional binary check](../../docs/autocad-compatibility.md#what-was-actually-saved-in-the-dwg). Both DWGs produced a decoder warning for an unhandled class. We compared the 525 model-space records and 74 table display objects that the reader exposed. Cell content was checked separately in AutoCAD and the DXF exports.

To reproduce every partial state and build the page, install the development dependencies from the repository root. Choose a new output file. The [page builder](build_inspector.py) checks the DXF file fingerprints and the recorded compiler output before embedding the data.

```powershell
python -m pip install -e ".[dev]"
python examples/planetary-drive/verify_recovery.py
python examples/planetary-drive/build_inspector.py build/P018.html
```

The checker compares DXF tags re-encoded by ezdxf for each entity in model space. It expects the same 525 handles, the same entity classes and exactly eight changed `CIRCLE` records on `M-FLANGE`. Only group code `40`, the radius, can differ. It independently locates the eight stations on the Ø84 pitch circle about `(339.5, 184)`.

AutoCAD rebuilds the parts table's binary proxy data and owner reference when saving. The comparison excludes codes `310` and `360` **only on the table** and checks the 60 cell values and the 74 objects in its display block. This verifies model-space geometry and content. File headers, layout metadata and other drawing dictionaries fall outside the comparison.

## Follow the README with the installed server

Use a clean Windows virtual environment and a matching checkout or source archive. Launch AutoCAD with no drawings open. Leave it idle and use an output folder that does not exist yet.

```powershell
python -m pip install "best-cad-mcp[geometry,visual]==1.10.2"
python -I examples/planetary-drive/verify_installed.py --output-dir .\build\cover-client
```

The [test client](verify_installed.py) checks the two languages' JSON and TOML examples. It launches the installed `cad-mcp.exe` in the new folder. All edits use the `agent` profile. Separate `full` connections check for an idle session and close only the expected test document. The first client resizes a private copy. A second client on the older protocol reopens it, measures the bore and sets a Chinese and English dimension label. Two more clients check the saved text, clear it and read it back.

Keep the output folder private. The raw entity exports (`observed-09.json` and `observed-10.json`) can contain local paths. If a check fails, inspect any remaining private drawing before closing it.

## Try an interrupted edit in AutoCAD

Use a running AutoCAD session with no drawings open. The [continuation experiment](verify_continuation.py) checks the original file's fingerprint, copies it to a fresh directory and opens only the copy. Leave this desktop idle for the duration of the test.

```powershell
python examples/planetary-drive/verify_continuation.py --output-dir .\build\orbit-resume
```

A deliberately false check on step three stops the plan after the third hole changes. Automatic rollback is disabled on the test copy to leave a partial result. A second MCP process opens the same local journal, checks all eight holes in AutoCAD and tries the old request ID. The [observed run](../../docs/evidence/v1.10.0/continuation.json) refused duplicate dispatch and stale input, then verified five remaining edits and six preserved circles. It saves the copy, closes and reopens it, and compares all 525 model-space records. This is a controlled failure with a clean server restart. An AutoCAD crash could leave different evidence.

## Generate a new pair of files

Use a local Windows checkout with desktop AutoCAD running and idle. Start with a blank millimetre template, model space, Arial, `acadiso.lin` and the `DWG To PDF.pc3` plotter. Leave the test drawing active while the script is running. Choose a new output directory for each run.

```powershell
python -m pip install -e ".[dev,geometry,visual]"
python -m pip install "ezdxf==1.4.5"
python examples/planetary-drive/generate_demo.py --output-dir .\build\orbit-run
python examples/planetary-drive/verify_dxf.py .\build\orbit-run
```

[The generator](generate_demo.py) uses a local MCP client and a temporary workspace. It creates a new drawing and checks the active path before saving, exporting and closing. A viewer may open the PDFs. Keep local scan JSON and logs private because they can contain absolute paths.

1. Compile the [cover specification](model.py) into 11 native circles. Save the mapping between feature names and handles.
2. Run a separate 493-step CADPlan for the rest of the sheet. These steps include formatting and table edits. A step count and an entity count measure different things.
3. Plot the completed Ø9 sheet, save the first DWG, capture a complete scan and export its DXF. Match the original specification to the finished drawing to refresh the binding.
4. Change `hole_diameter` to `10`. Require eight scale operations about the eight original centers. Compare the entire preview of the compact plan with the inline plan, including the automatic protection of the rim, hub and bore. Execute once using the short reference and check the three native properties again.
5. Save a second DWG, close it, open it again, plot and rescan. A second compilation must return `satisfied` with zero steps and the original handles.

[Native measurements](verification.json) include the 11 circles, counts by type and the fields used to compare the other 517 entities. The driver is deterministic. It tests MCP execution and AutoCAD persistence independently of a language model's interpretation of a prompt.

## Check the actual bore behind a dimension label

The [annotation test](verify_annotation.py) uses another disposable copy of `orbit-10.dwg`. Start with an empty AutoCAD session. A `42 ±0.1` label conflicts with the measured 40 mm bore. The test requires default validation to reject that edit and verifies the restoration before saving anything. The [three accepted edits](../../docs/evidence/v1.10.0/cover-label.json) start with `40 ±0.1`. The tolerance is illustrative.

The [download package](https://github.com/LokmenoWer/best-cad-mcp/releases/download/v1.10.0/P018-drawings.zip) contains a `labels/` folder with the three accepted DWGs, PDF plots and a report. With Poppler's `pdftoppm` on your path and the visual dependencies installed, run `python examples/planetary-drive/verify_label_plots.py P018` from the repository root, replacing `P018` with the extracted folder path. It compares the entire printed page at 144 DPI and excludes PDF annotations. [Our render](../../docs/evidence/v1.10.0/label-plots.json) had differences inside the 40 mm plotted bore radius for the first two states and zero differing pixels for the restored label. Add `--previews build/bore-crops` to write the three 254 dpi close-ups and a [source and image manifest](../../docs/evidence/v1.10.0/label-previews.json) to a new directory. The inspector builder checks those hashes against the distributed PNGs and the whole-sheet report. Edge antialiasing and PNG encoding vary between renderers.

```powershell
python examples/planetary-drive/verify_annotation.py --output-dir .\build\orbit-label
```

The optional [independent DWG reader](../../docs/autocad-compatibility.md#what-was-actually-saved-in-the-dwg) can also check the three saved test files. Install it as described there and run `node scripts/verify_native_dwg.mjs --annotation build/orbit-label`. This compares the stored label and its display block with the native measurements.

The client checks the measurement of diameter dimension `1EA` and twice the radius of circle `96`. It sets a literal override, switches to `REF <>` and moves the text, then restores the original automatic label. Each edit has preconditions, two protected properties and two final checks. The client saves, closes, reopens and plots each state for inspection.

## Inspect the engineering assumptions

- [Gear geometry](profiles.py) constructs involute profiles for an 18-tooth sun, three 21-tooth planets and a 60-tooth internal gear. The module is 1 mm and the pressure angle is 20°.
- [Mesh tests](../../tests/test_planetary_profiles.py) cover 128 phases with six gear pairs per phase. Clearance bounds account for motion between samples. A deliberately misphased gear checks that the test can detect an interference.
- [Axial section](section.py) builds separate closed profiles, hatches, shafts, pins, bearings and numbered leaders. [Section tests](../../tests/test_planetary_section.py) check intersections and the leader targets.
- The plot uses a 420.5 × 297 drawing window at 2∶1 on A1. The gear mesh detail is drawn twice as large as the main views, for a printed scale of 4∶1.

[Project overview](../../README.md) · [简体中文](../../README.zh-CN.md) · [AutoCAD validation](../../docs/validation-v1.10.0.md)
