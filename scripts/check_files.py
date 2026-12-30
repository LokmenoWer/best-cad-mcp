"""File and virtual plot probes for verify_autocad_capabilities.Check.

All writes stay under the individual case folder. Never submit a plot to a
device, request a preview, select a default printer, or modify preferences.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import struct

from scripts.verify_design_workflow import require
from src.cad_tools.pdf_validation import validate_pdf_export


_PDF = "DWG To PDF.pc3"


def _output(cad, suffix):
    path = cad.folder / (cad.path.stem + suffix)
    require(not path.exists(), f"Probe output already exists: {path.name}")
    return path


async def _scene(cad):
    line = await cad.line(45, 35, 120, 55)
    circle = await cad.circle(90, 75, 9)
    await cad.invoke("zoom_window", x1=20, y1=15, x2=145, y2=105)
    return {line, circle}


async def _scan(cad, count):
    scan = await cad.invoke("scan_all_entities", detail_level="standard", derive_topology=False)
    require(scan["complete"] and scan["saved"] == count, scan)


async def _devices(cad):
    reply = await cad.invoke("get_plot_devices")
    devices = {name.strip() for name in reply.splitlines() if name.startswith("  - ")}
    require(devices, "Cannot enumerate plot devices.")
    return {name[2:] for name in devices}


async def _require_device(cad, device):
    require(device.casefold() in {name.casefold() for name in await _devices(cad)}, f"Missing {device}.")


async def _plot_vars(cad):
    return [await cad.invoke("get_variable", variable_name=k) for k in ("BACKGROUNDPLOT", "FILEDIA", "CMDDIA")]


async def files_plot_info(cad):
    devices = await _devices(cad)
    require(_PDF.casefold() in {d.casefold() for d in devices}, f"Missing {_PDF}.")
    styles = await cad.invoke("get_plot_style_tables")
    require(any(s.lower().endswith((".ctb", ".stb")) for s in styles.splitlines()), styles)
    configs = await cad.invoke("get_plot_configurations")
    if configs != "无命名页面设置":
        fields = {"name", "device", "paper_size", "plot_type", "style_sheet", "center_plot", "plot_rotation"}
        require(isinstance(configs, list) and all(fields <= set(c) and c["name"] for c in configs), configs)


async def files_pdf(cad):
    await _scene(cad)
    await _require_device(cad, _PDF)
    before = await _plot_vars(cad)
    path = _output(cad, ".pdf")
    await cad.invoke(
        "export_pdf", filepath=str(path), paper_size="A3", fit_to_extents=True, center_plot=True, landscape=True
    )
    report = validate_pdf_export(path, paper_size="A3", landscape=True)
    require(report["ok"], report)
    require(await _plot_vars(cad) == before, "PDF export changed dialog or plot settings.")
    window = _output(cad, "-window.pdf")
    await cad.invoke(
        "export_pdf",
        filepath=str(window),
        paper_size="A3",
        plot_window=[20, 15, 145, 105],
        custom_scale=2.0,
        center_plot=True,
        landscape=True,
    )
    report = validate_pdf_export(window, paper_size="A3", landscape=True)
    require(report["ok"], report)
    # In this view the 75 x 49 drawing footprint must plot at 2:1.
    x1, y1, x2, y2 = report["content_bbox_mm"]
    spans = sorted([x2 - x1, y2 - y1])
    require(all(abs(a - b) < 0.5 for a, b in zip(spans, (98, 150))), report)
    require(await _plot_vars(cad) == before, "Window plot changed dialog or plot settings.")


async def files_plot(cad):
    await _scene(cad)
    await _require_device(cad, _PDF)
    before = await _plot_vars(cad)
    path = _output(cad, ".pdf")
    tab = await cad.invoke("get_variable", variable_name="CTAB")
    layout = tab.removeprefix("CTAB = ")
    require(layout != tab and layout.strip() and Path(layout).name == layout, "Missing active layout name.")
    # Some drivers produce drawing-layout.pdf after SetLayoutsToPlot.
    generated = _output(cad, f"-{layout}.pdf")
    refused = await cad.invoke(
        "plot_to_file", filepath=str(path), plot_config=_PDF, layout_name=layout + "-inactive", expect_error=True
    )
    require("layout_name" in str(refused) and not path.exists() and not generated.exists(), refused)
    require(await _plot_vars(cad) == before, "Rejected layout changed dialog or plot settings.")
    receipt = await cad.invoke("plot_to_file", filepath=str(path), plot_config=_PDF, layout_name=layout)
    outputs = [candidate for candidate in (path, generated) if candidate.is_file()]
    require(len(outputs) == 1 and outputs[0].name in receipt, receipt)
    report = validate_pdf_export(outputs[0])
    require(report["ok"], report)
    require(await cad.invoke("get_variable", variable_name="CTAB") == tab, "Plot changed the active layout.")
    require(await _plot_vars(cad) == before, "Plot changed dialog or plot settings.")


async def files_dwf(cad):
    await _scene(cad)
    await _require_device(cad, "DWF6 ePlot.pc3")
    before = await _plot_vars(cad)
    path = _output(cad, ".dwf")
    await cad.invoke("export_dwf", filepath=str(path))
    with path.open("rb") as f:
        require(f.read(5) == b"(DWF " and path.stat().st_size > 100, "Missing DWF header or data.")
    require(await _plot_vars(cad) == before, "DWF export changed dialog or plot settings.")


async def files_bmp(cad):
    await _scene(cad)
    path = _output(cad, ".bmp")
    await cad.invoke("export_image", filepath=str(path))
    with path.open("rb") as f:
        header = f.read(54)
        require(header[:2] == b"BM" and len(header) == 54, "Missing BMP header.")
        width, height = struct.unpack_from("<ii", header, 18)
        offset = struct.unpack_from("<I", header, 10)[0]
        bits = struct.unpack_from("<H", header, 28)[0]
        require(width > 0 and height and bits in (24, 32), (width, height, bits))
        f.seek(offset)
        pixels = f.read()
        stride = ((width * bits + 31) // 32) * 4
        require(len(pixels) >= abs(height) * stride, "Truncated BMP.")
        require(any(max(pixels[i :: bits // 8]) != min(pixels[i :: bits // 8]) for i in range(3)), "Flat BMP.")
    require((await cad.inspect())["entity_count"] == 2, "Image export changed drawing entities.")


async def files_view(cad, pairs=1):
    handles = await _scene(cad)
    await _scan(cad, 2)
    errors = []
    for index in range(pairs):
        suffix = f"-{index + 1:03d}" if pairs > 1 else ""
        errors.append(await _view_pair(cad, handles, suffix, overwrite=index == 1))
    metrics = {
        "pairs": len(errors),
        "points_per_view": 6,
        "maximum_error_px": max(errors),
        "worst_distance_per_view_px": errors,
    }
    _output(cad, "-calibration.json").write_text(json.dumps(metrics, indent=2) + "\n", encoding="utf-8")


def _check_raster_landmarks(raster, transform):
    """Compare the known drawing to actual foreground pixels, independent of the inverse transform."""
    from PIL import Image

    with Image.open(raster) as image:
        image.load()
        background = image.getpixel((0, 0))
        distances = []
        # Two line endpoints and the four quadrants of the circle in _scene.
        for x, y in ((45, 35), (120, 55), (81, 75), (99, 75), (90, 66), (90, 84)):
            u, v = (a * x + b * y + c for a, b, c in transform[:2])
            nearest = min(
                (
                    math.hypot(i - u, j - v)
                    for i in range(max(0, round(u) - 3), min(image.width, round(u) + 4))
                    for j in range(max(0, round(v) - 3), min(image.height, round(v) + 4))
                    if image.getpixel((i, j)) != background
                ),
                default=math.inf,
            )
            require(nearest <= 3, f"No stroke within 3 pixels of ({x}, {y}) projected to ({u:.2f}, {v:.2f}).")
            distances.append(nearest)
        return max(distances)


async def _view_pair(cad, handles, suffix, *, overwrite=False):
    wmf = _output(cad, f"{suffix}.wmf")
    await cad.invoke("export_view_image", filepath=str(wmf), zoom_extents_first=True)
    require(wmf.stat().st_size > 22, "Missing WMF data.")
    mapped = _output(cad, f"{suffix}-mapped.wmf")
    if overwrite:
        from PIL import Image

        # The second pair exercises replacement of our own prior files.
        # A legitimate second WMF can be byte-for-byte identical to the first.
        png = _output(cad, f"{suffix}-mapped.png")
        with mapped.open("xb") as stream:
            stream.write(wmf.read_bytes())
        with png.open("xb") as stream:
            Image.new("RGB", (2, 2), "red").save(stream, format="PNG")
        prior = {p: p.stat() for p in (mapped, png)}
    reply = await cad.invoke("export_view_image_with_mapping", filepath=str(mapped), include_overlay=False)
    snapshot = reply["data"]["snapshot"]
    sid = snapshot["snapshot_id"]
    require(snapshot["visual_evidence_generated"] and snapshot["vlm_ready"], snapshot["stages"])
    require(set(snapshot["visible_handles"]) == handles, snapshot["visible_handles"])
    require(json.loads(mapped.with_name(mapped.stem + "_mapping.json").read_text("utf-8"))["snapshot_id"] == sid, sid)
    raster = Path(snapshot["vlm_image_path"])
    require(raster.resolve() == mapped.with_suffix(".png").resolve(), raster.name)
    if overwrite:
        for path, original in prior.items():
            require(not os.path.samestat(original, path.stat()), f"Old file retained: {path.name}")
    await cad.images("view_image", path=str(raster), max_dim=768)
    pixel = (await cad.invoke("map_world_to_pixel", snapshot_id=sid, x=90, y=75))["data"]["pixel"]
    require(0 <= pixel[0] < snapshot["image"]["width"] and 0 <= pixel[1] < snapshot["image"]["height"], pixel)
    world = (await cad.invoke("map_pixel_to_world", snapshot_id=sid, x=pixel[0], y=pixel[1]))["data"]["world"]
    require(math.dist(world, [90, 75, 0]) < 1e-5, world)
    return _check_raster_landmarks(raster, snapshot["world_to_pixel"])


async def _dxf(cad):
    await _scene(cad)
    path = _output(cad, ".dxf")
    await cad.invoke("export_dxf", filepath=str(path))
    data = path.read_bytes()
    require(b"SECTION" in data and b"ENTITIES" in data and b"EOF" in data, "Invalid DXF export.")
    require(all(re.search(rb"\b" + kind + rb"\b", data) for kind in (b"LINE", b"CIRCLE")), "DXF missing shapes.")
    return path


async def files_dxf(cad):
    path = await _dxf(cad)
    before = await cad.inspect()
    await cad.invoke("import_dxf", filepath=str(path), allow_modify=False, expect_error=True)
    require((await cad.inspect())["entity_count"] == before["entity_count"] == 2, "Rejected import changed the DWG.")


async def _documents(cad):
    result = await cad.call("list_open_documents")
    require(result.get("success") is True, "Cannot verify drawing ownership.")
    return {(d["name"].casefold(), (d["full_name"] or "").casefold()) for d in result["documents"]}


async def import_owned_dxf(cad, path):
    """Switch the probe from its own saved DWG to a verified, newly imported DWG.

    The DXF is read only. Leave ambiguous documents open and untouched. Return
    the new document info with cad.active/cad.path ready for further checks.
    """
    source = Path(path).resolve()
    require(source.is_file() and source.suffix.lower() == ".dxf", "Provide an existing DXF.")
    original = cad.active
    require(original == cad.path and original.parent == cad.folder.resolve(), "Not a probe-owned source DWG.")
    target = _output(cad, "-imported.dwg").resolve()
    require(target.parent == original.parent, "Invalid import destination.")
    await cad.invoke("save_drawing")
    before = await _documents(cad)
    require((original.name.casefold(), str(original).casefold()) in before, "Source DWG not open.")
    result = await cad.invoke("import_dxf", filepath=str(source), allow_modify=True)
    data = result["data"]
    name = data["name"].casefold()
    require(name and name not in {d[0] for d in before}, "Import did not create a new drawing.")
    require(Path(data["source_path"]).resolve() == source, "Unexpected DXF import source.")
    # Read-only checks bridge the switch from cad.active to the new unsaved document.
    require(await _documents(cad) == before | {(name, "")}, "Unexpected document change during import.")
    info = await cad.call("get_document_info")
    require(info["name"].casefold() == name and not info["full_name"], "Imported drawing lost focus.")
    require(info["entity_count"] == data["entity_count"] > 0, "No entities in imported drawing.")
    require(not target.exists(), "Import destination appeared during import.")
    await cad.call("save_drawing", filepath=str(target))
    cad.path = cad.active = target
    saved = await cad.inspect()
    require(saved["entity_count"] == info["entity_count"], "Imported drawing changed on save.")
    await cad.invoke("close_drawing", filepath=str(original), save=False)
    require(
        (await _documents(cad))
        == (before - {(original.name.casefold(), str(original).casefold())})
        | {(target.name.casefold(), str(target).casefold())},
        "Unexpected change after closing probe source.",
    )
    return await cad.inspect()


async def files_dxf_import(cad):
    path = await _dxf(cad)
    imported = await import_owned_dxf(cad, path)
    require(imported["entity_count"] == 2 and imported["units"] == 4, imported)
    await _scan(cad, 2)
    await cad.reopen()
    await _scan(cad, 2)


CASES = {
    fn.__name__: fn
    for fn in (
        files_plot_info,
        files_pdf,
        files_plot,
        files_dwf,
        files_bmp,
        files_view,
        files_dxf,
        files_dxf_import,
    )
}
