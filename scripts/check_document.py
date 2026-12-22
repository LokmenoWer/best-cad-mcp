"""Document and application cases for the disposable-DWG AutoCAD capability runner."""

from __future__ import annotations

import json
import math
from pathlib import Path
import struct

from scripts.verify_design_workflow import require


def _owned_path(cad):
    path = cad.path.resolve()
    require(cad.active == path and path.parent == cad.folder.resolve(), "Expected a drawing owned by this probe.")
    return path


async def localized_typefaces(cad):
    """Use both names of six installed Chinese fonts and inspect the reopened DXF."""
    import ezdxf

    _owned_path(cad)
    pairs = (
        ("SimSun", "宋体"),
        ("NSimSun", "新宋体"),
        ("SimHei", "黑体"),
        ("Microsoft YaHei", "微软雅黑"),
        ("FangSong", "仿宋"),
        ("KaiTi", "楷体"),
    )
    text = "参考 直径 40 ±0.1"
    labels = []
    for pair in pairs:
        for face in pair:
            style = f"Face{len(labels):02}"
            await cad.invoke("create_text_style", name=style, font=face, height=2.5, width=0.9)
            await cad.invoke("set_current_text_style", name=style)
            handle = await cad.add("draw_text", text=text, insert_x=4, insert_y=24 + 6 * len(labels), height=2.5)
            labels.append((handle, style, face, pair))
    await cad.reopen()
    styles = await cad.invoke("get_text_styles")
    output = _owned_path(cad).with_suffix(".dxf")
    await cad.invoke("export_dxf", filepath=str(output))
    doc = ezdxf.readfile(output)
    records = []
    for handle, style, requested, pair in labels:
        native = await cad.entity(handle)
        require(native["text_string"] == text and native["style_name"] == style, native)
        line = next((line for line in styles.splitlines() if f"] {style} " in line), "")
        saved = doc.entitydb[handle]
        dxf_style = doc.styles.get(style)
        family, *_ = dxf_style.get_extended_font_data()
        require(saved.dxf.text == text and saved.dxf.style == style, handle)
        require(family in pair and any(f":{face} " in line + " " for face in pair), (pair, line, family))
        require(math.isclose(dxf_style.dxf.height, 2.5) and math.isclose(dxf_style.dxf.width, 0.9), style)
        records.append({"requested": requested, "handle": handle, "style": style, "dxf_family": family})
    report = {"reopened": True, "text": text, "height": 2.5, "width": 0.9, "faces": records}
    output.with_name("localized-fonts.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


async def document_summary(cad):
    _owned_path(cad)
    initial = {
        "title": "Profile inspection",
        "subject": "Native metadata",
        "author": "MCP test",
        "keywords": "assembly,clearance",
        "comments": "尺寸核查",
    }
    await cad.invoke("set_document_properties", expect_error=True)
    await cad.invoke("set_document_properties", **initial)
    actual = await cad.invoke("get_document_info")
    require({key: actual.get(key) for key in initial} == initial, actual)
    await cad.invoke("set_document_properties", title="Revision B", comments="")
    expected = {**initial, "title": "Revision B", "comments": ""}
    # This compatibility endpoint must refuse the operation, even with a dummy value.
    message = await cad.invoke("set_drawing_password", password="MCP-DUMMY-UNSUPPORTED", expect_error=True)
    require("2016" in str(message), message)
    await cad.reopen()
    saved = await cad.invoke("get_document_info")
    require({key: saved.get(key) for key in expected} == expected, saved)
    require(saved["entity_count"] == 0 and not saved["read_only"], saved)


LAYOUT_PAIRS = 16


async def _switch_and_read(cad, name, space, expected_tab):
    """Exercise the document guard immediately after an activation, before any other tool."""
    await cad.invoke("set_active_layout", name=name)
    # Check.invoke reads get_document_info and checks the full path first.
    state = await cad.invoke("get_active_space_info")
    require(state["active_space"] == space, state)
    if space == 0:
        require(state["mspace"] is False, state)
    current = await cad.invoke("get_variable", variable_name="CTAB")
    require(current == expected_tab, current)
    return {"tab": current, "space": state["active_space"]}


async def document_status(cad):
    path = _owned_path(cad)
    application = await cad.invoke("get_application_info")
    require(application.get("version") and application.get("path") and application.get("full_name"), application)
    require(isinstance(application.get("locale_id"), int), "Expected the AutoCAD locale identifier.")
    require("arx_modules" not in application and "arx_count" not in application, "Unexpected ObjectARX enumeration.")
    expanded = await cad.invoke("get_application_info", include_arx=True)
    modules = expanded.get("arx_modules")
    require(isinstance(modules, list) and expanded.get("arx_count") == len(modules), "Invalid ObjectARX count.")
    require(
        all(isinstance(name, str) and name.strip() and not any(c in name for c in "/\\:") for name in modules),
        "Expected ObjectARX filenames only.",
    )
    require(expanded["version"] == application["version"], "Application changed during ObjectARX enumeration.")
    ready = await cad.invoke("is_autocad_idle")
    require(ready.get("is_loaded") is True and ready.get("is_quiescent") is True, ready)
    model = await cad.invoke("get_active_space_info")
    require(model["active_space"] == 1 and isinstance(model.get("mspace"), bool), model)
    model_tab = await cad.invoke("get_variable", variable_name="CTAB")
    require(model_tab.startswith("CTAB = ") and model_tab != "CTAB = ProbeSheet", model_tab)
    opened = await cad.invoke("get_drawing_lock_status", filepath=str(path))
    require(opened["exists"] and opened["open_in_autocad"] and not opened["can_replace"], opened)
    require(len(opened["open_documents"]) == 1 and opened["open_documents"][0]["active"], opened)
    missing = path.with_name("nonexistent-probe.dwg")
    require(not missing.exists(), "The negative test path is already occupied.")
    absent = await cad.invoke("get_drawing_lock_status", filepath=str(missing))
    require(not absent["exists"] and not absent["can_replace"] and not absent["open_in_autocad"], absent)
    await cad.invoke("create_layout", name="ProbeSheet")
    seen = [await _switch_and_read(cad, "ProbeSheet", 0, "CTAB = ProbeSheet")]
    output = path.with_name("probe-paper-mapping.wmf")
    require(not output.exists(), "Test export path is occupied.")
    refused = await cad.invoke("export_view_image_with_mapping", filepath=str(output), expect_error=True)
    require("paper_space_unsupported" in str(refused), refused)
    require(not output.exists(), "A paper-space request unexpectedly exported a model-space mapping.")
    if isinstance(refused, dict):
        require(not refused.get("handles") and not refused.get("data", {}).get("snapshot"), refused)
    seen.append(await _switch_and_read(cad, "Model", 1, model_tab))
    for _ in range(LAYOUT_PAIRS - 1):
        seen.append(await _switch_and_read(cad, "ProbeSheet", 0, "CTAB = ProbeSheet"))
        seen.append(await _switch_and_read(cad, "Model", 1, model_tab))
    await cad.invoke("save_drawing")
    await cad.finish()
    # Only inspect this test's closed file. No existing document is activated, saved or closed.
    closed = await cad.invoke("get_drawing_lock_status", filepath=str(path))
    require(closed["exists"] and not closed["open_in_autocad"] and not closed["open_documents"], closed)
    await cad.call("open_drawing", filepath=str(path))
    cad.active = path
    await cad.inspect()
    reopened = await cad.invoke("get_variable", variable_name="CTAB")
    require(reopened == model_tab, reopened)
    path.with_suffix(".json").write_text(
        json.dumps({"model": model_tab, "switches": seen, "reopened": reopened}, indent=2) + "\n", encoding="utf-8"
    )


async def document_variables(cad):
    _owned_path(cad)
    # Both USERI5 and USERR5 are stored in the drawing, unlike application preferences.
    values = {"USERI5": 37, "USERR5": 32.625}

    async def read_back():
        for name, expected in values.items():
            result = await cad.invoke("get_variable", variable_name=name)
            key, separator, value = result.partition(" = ")
            require(key == name and separator and math.isclose(float(value), expected, abs_tol=1e-9), result)

    await cad.invoke("get_variable", variable_name="MCP_MISSING_VARIABLE", expect_error=True)
    initial_layer = (await cad.inspect())["active_layer"]
    await cad.invoke("create_layer", name="01")
    await cad.invoke("set_variable", variable_name="CLAYER", value="01")
    require((await cad.inspect())["active_layer"] == "01", "Numeric-looking layer name was changed.")
    line = await cad.line()
    require((await cad.entity(line))["layer"] == "01", "The new line did not use the requested layer.")
    await cad.invoke("set_variable", variable_name="CLAYER", value=initial_layer)
    require((await cad.inspect())["active_layer"] == initial_layer, "Initial layer was not restored.")
    for name, value in values.items():
        await cad.invoke("set_variable", variable_name=name, value=str(value))
    await cad.invoke("set_variable", variable_name="USERI5", value="37.5", expect_error=True)
    await read_back()
    await cad.reopen()
    await read_back()
    require((await cad.entity(line))["layer"] == "01", "Saved line lost the leading zero in its layer name.")
    require((await cad.inspect())["active_layer"] == initial_layer, "Saved drawing changed its active layer.")


PREFERENCE_KEYS = {
    "display": ("cursor_size", "Display.CursorSize"),
    "drafting": ("auto_snap_marker", "Drafting.AutoSnapMarker"),
    "files": ("support_path", "Files.SupportPath"),
    "opensave": ("auto_save_interval", "OpenSave.AutoSaveInterval"),
    "selection": ("pick_box_size", "Selection.PickBoxSize"),
    "system": ("beep_on_error", "System.BeepOnError"),
    "user": ("keyboard_priority", "User.KeyboardPriority"),
}


async def document_preferences(cad):
    _owned_path(cad)
    original = {}
    for category, (key, pref_path) in PREFERENCE_KEYS.items():
        group = await cad.invoke(f"get_preferences_{category}")
        if category == "files":
            # The checks report needs to identify the fields, without storing the user's search paths.
            cad.replies[-1]["reply"] = f"Fields {sorted(group)}"
        require(isinstance(group, dict) and group.get(key) is not None, f"Missing {category}.{key}")
        original[category] = group
        scalar = await cad.invoke("get_preference", pref_path=pref_path)
        if category == "files":
            cad.replies[-1]["reply"] = f"{pref_path} value omitted"
        require(scalar == f"{pref_path} = {group[key]}", f"{pref_path} disagrees with its group.")
    # Output and Profiles are exposed through the generic reader only.
    for pref_path in ("Output.UseLastPlotSettings", "Profiles.ActiveProfile"):
        scalar = await cad.invoke("get_preference", pref_path=pref_path)
        cad.replies[-1]["reply"] = f"{pref_path} value omitted"
        prefix, _, value = scalar.partition(" = ")
        require(prefix == pref_path and value and value != "None", f"Missing {pref_path}")
    await cad.invoke("get_preference", pref_path="Display.MissingPropertyForMCP", expect_error=True)
    # Restrict the sole preferences call to a validated, immediately rechecked identical integer.
    current = original["display"]["cursor_size"]
    require(type(current) is int and 1 <= current <= 100, "Unsafe or unknown cursor size. No write attempted.")
    fresh = await cad.invoke("get_preference", pref_path="Display.CursorSize")
    require(fresh == f"Display.CursorSize = {current}", "Cursor size changed. No write attempted.")
    await cad.invoke("set_preference", pref_path="Display.CursorSize", value=str(current))
    require(await cad.invoke("get_preference", pref_path="Display.CursorSize") == fresh, "Cursor size changed.")
    require(await cad.invoke("get_preferences_display") == original["display"], "Display preferences changed.")


def _bmp_fixture() -> bytes:
    """A small uncompressed 24-bit Windows BMP. Each scanline is divisible by four bytes."""
    width, height = 8, 8
    pixels = (b"\x10\x80\xf0" * 4 + b"\xa0\x60\x10" * 4) * height
    header = struct.pack("<2sIHHI", b"BM", 54 + len(pixels), 0, 0, 54)
    bitmap = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, len(pixels), 3780, 3780, 0, 0)
    return header + bitmap + pixels


async def document_dependencies(cad):
    source = _owned_path(cad)
    await cad.circle(8, 5, 3)
    await cad.invoke("save_drawing")
    await cad.finish()
    await cad.new("dependency_host")
    image = _owned_path(cad).with_name("native-probe.bmp")
    fixture = _bmp_fixture()
    with image.open("xb") as stream:
        stream.write(fixture)
    await cad.add("attach_xref", filepath=str(source), insert_x=30, insert_y=5)
    images = []
    for x in (10, 50):
        handle = await cad.add("draw_raster_image", filepath=str(image), insert_x=x, insert_y=10, scale=8, rotation=15)
        obj = await cad.entity(handle)
        require(obj.get("object_name", obj.get("type")) == "AcDbRasterImage", obj)
        images.append(handle)

    async def dependencies():
        rows = await cad.invoke("get_file_dependencies")
        require(isinstance(rows, list), rows)
        for kind, path, sources in (("image", image, images), ("xref", source, [source.stem])):
            found = [row for row in rows if row["type"] == kind and row["name"].casefold() == path.name.casefold()]
            require(len(found) == 1 and set(found[0]["sources"]) == set(sources), (kind, found))
            target = Path(found[0]["full_path"])
            require((cad.path.parent / target).resolve() == path, found)
        require(any(row["type"] == "font" and row["sources"] for row in rows), "Missing text style dependencies.")
        require(image.read_bytes() == fixture, "Raster source unexpectedly changed.")

    await dependencies()
    await cad.reopen()
    await dependencies()
    require((await cad.inspect())["entity_count"] == 3, "Expected one xref and two raster instances.")


CASES = {
    fn.__name__: fn
    for fn in (document_summary, document_status, document_variables, document_preferences, document_dependencies)
}
