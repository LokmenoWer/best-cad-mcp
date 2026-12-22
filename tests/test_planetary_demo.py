"""Offline checks for both published P-018 revisions and their generator.

The DWG checks are limited to the file signature and embedded summary. Model
geometry is read from the ASCII DXFs, the native report and the vector plots.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from copy import deepcopy
import json
from math import cos, dist, radians, sin
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pypdf import PdfReader
import pytest

from src.cad_database import CADDatabase
from src.cad_understanding.plan import dry_run_cad_plan
from src.cad_understanding.workflow import compile_cad_workflow
from src.scan_state import ScanPage


DEMO = Path(__file__).resolve().parents[1] / "examples" / "planetary-drive"
MODELS = ("orbit-09", "orbit-10")
NATIVE = json.loads((DEMO / "verification.json").read_text(encoding="utf8"))
DXF = json.loads((DEMO / "dxf-verification.json").read_text(encoding="utf8"))
FIXED = {"bore": 40, "hub": 54, "rim": 116}
CENTER = (339.5, 184.0)
STATIONS = {
    f"hole_{index + 1:03d}": (CENTER[0] + 42 * cos(angle), CENTER[1] + 42 * sin(angle), 0)
    for index, angle in enumerate(radians(22.5 + i * 45) for i in range(8))
}
BINDINGS = {item["feature"]: item["handle"] for item in NATIVE["native_readback"]}


@pytest.fixture(scope="module")
def demo():
    # The generator is also a standalone script with local, unqualified imports.
    names = ("model", "section", "profiles", "generate_demo", "verify_continuation")
    original_path = sys.path[:]
    previous = {name: sys.modules.pop(name, None) for name in names}
    try:
        sys.path.insert(0, str(DEMO))
        module = runpy.run_path(str(DEMO / "generate_demo.py"))
        plate = module["plate_plan"]()
        resume = runpy.run_path(str(DEMO / "verify_continuation.py"))
        label = runpy.run_path(str(DEMO / "verify_annotation.py"))
        installed = runpy.run_path(str(DEMO / "verify_installed.py"))
        return SimpleNamespace(
            plate=plate,
            resume=SimpleNamespace(**resume),
            label=SimpleNamespace(**label),
            installed=SimpleNamespace(**installed),
            **module,
        )
    finally:
        sys.path[:] = original_path
        for name, value in previous.items():
            sys.modules.pop(name, None)
            if value is not None:
                sys.modules[name] = value


def test_installed_walkthrough_uses_the_actual_setup_and_request_in_both_languages(demo):
    assert demo.installed.read_examples() == {"spec": demo.SPEC}
    content = (DEMO.parents[1] / "README.zh-CN.md").read_text("utf8")
    for old, new in (
        ('"hole_diameter": 9', '"hole_diameter": 10'),
        ('"command": "cad-mcp"', '"command": "other-command"'),
        ('"CAD_MCP_TOOL_PROFILE": "agent"', '"CAD_MCP_TOOL_PROFILE": "full"'),
    ):
        assert old in content
        with pytest.raises(RuntimeError):
            demo.installed.documented_request(content.replace(old, new))


def _read_model(name):
    """Read raw tag pairs for these ASCII files, preserving order and spacing."""
    lines = iter((DEMO / f"{name}.DXF").read_text(encoding="utf8").splitlines())
    tags = [(int(code), value) for code, value in zip(lines, lines, strict=True)]
    assert tags[-1] == (0, "EOF")
    assert tags[tags.index((9, "$ACADVER")) + 1] == (1, DXF["dxf_version"])
    assert int(tags[tags.index((9, "$INSUNITS")) + 1][1]) == 4
    start = tags.index((2, "ENTITIES")) + 1
    end = tags.index((0, "ENDSEC"), start)
    offsets = [i for i in range(start, end + 1) if tags[i][0] == 0]
    entities = {}
    for left, right in zip(offsets, offsets[1:]):
        record = tags[left:right]
        (handle,) = [v for c, v in record if c == 5]
        assert handle and handle not in entities
        assert int(dict(record).get(67, 0)) == 0
        entities[handle] = record
    return entities


@pytest.fixture(scope="module")
def models():
    return tuple(map(_read_model, MODELS))


@pytest.mark.parametrize("change", [{"name": "other.dwg"}, {"full_name": "existing.dwg"}, {"entity_count": 1}])
def test_first_save_refuses_a_different_or_modified_blank(tmp_path, demo, change):
    drawing = demo.Drawing(client=None)
    original = {"name": "blank.dwg", "full_name": "", "entity_count": 0}
    drawing.inspect = AsyncMock(return_value={**original, **change})
    drawing.call = AsyncMock()
    with pytest.raises(RuntimeError, match="blank drawing changed"):
        asyncio.run(drawing.save_as(tmp_path / "unused.dwg", blank_name=original["name"]))
    drawing.call.assert_not_awaited()


def test_drawing_pair_and_recorded_native_measurements(models):
    assert NATIVE["units"] == "mm" and DXF["dxf_version"] == "AC1032"
    assert DXF["models"] == [f"{name}.DXF" for name in MODELS]
    dwgs = [(DEMO / f"{name}.dwg").read_bytes() for name in MODELS]
    assert dwgs[0] != dwgs[1]
    for raw in dwgs:
        assert raw.startswith(b"AC1032\0")
        for value in ("ORBIT / P-018", "best-cad-mcp", "Concept study of a planetary drive"):
            assert value.encode("utf-16-le") in raw
    assert NATIVE["entities"] == DXF["entities_per_model"] == sum(NATIVE["counts"].values()) == 525
    assert NATIVE["unchanged"] == DXF["unchanged"] == 517
    assert NATIVE["handles_added"] == NATIVE["handles_removed"] == NATIVE["max_hole_center_shift_mm"] == 0
    assert NATIVE["native_checks"] == {"table_cells": 60, "hatches": 9}
    assert len(NATIVE["native_readback"]) == len(set(BINDINGS.values())) == 11
    assert set(BINDINGS) == FIXED.keys() | STATIONS.keys()
    assert set(NATIVE["protected"]) == set(FIXED)
    assert NATIVE["changed"] == DXF["changed_handles"] == sorted(BINDINGS[h] for h in STATIONS)
    for row in NATIVE["native_readback"]:
        role = row["feature"]
        for drawing, stage, diameter in zip(models, ("before", "after"), (9, 10), strict=True):
            shape = dict(drawing[row["handle"]])
            assert shape[0] == "CIRCLE" and shape[8] == "M-FLANGE"
            assert tuple(float(shape.get(code, default)) for code, default in ((210, 0), (220, 0), (230, 1))) == (
                0,
                0,
                1,
            )
            assert float(shape.get(39, 0)) == 0
            observed = row[f"center_{stage}_mm"]
            assert dist(observed, STATIONS.get(role, (*CENTER, 0))) < 1e-8
            assert dist(observed, [float(shape[k]) for k in (10, 20, 30)]) < 1e-8
            assert row[f"diameter_{stage}_mm"] == FIXED.get(role, diameter) == 2 * float(shape[40])


def test_dxf_changes_are_confined_to_eight_radius_tags(models, demo):
    before, after = models
    assert before.keys() == after.keys() and len(before) == 525
    assert DXF["ignored_table_group_codes"] == [310, 360]
    assert DXF["changed_circle_group_codes"] == [40]
    changed = []
    for handle, first in before.items():
        last = after[handle]
        if first[0] == (0, "ACAD_TABLE"):
            first, last = ([tag for tag in rec if tag[0] not in {310, 360}] for rec in (first, last))
            values = [text for code, text in first if code == 302]
            assert len(values) == DXF["unchanged_cells"] == 60
            for step in demo.plate["steps"]:
                if step["op"] == "edit_table_cell":
                    args = step["args"]
                    assert values[6 * args["row"] + args["col"]] == args["text"]
        if first != last:
            changed.append(handle)
            diffs = [(a, b) for a, b in zip(first, last, strict=True) if a != b]
            assert diffs == [((40, "4.5"), (40, "5.0"))], handle
    assert sorted(changed) == NATIVE["changed"]
    for drawing in models:
        assert Counter(dict(tags)[100] for tags in drawing.values()) == NATIVE["counts"]
        circles = [dict(tags) for tags in drawing.values() if tags[0] == (0, "CIRCLE")]
        for station in STATIONS.values():
            rings = [
                (item[8], float(item[40]))
                for item in circles
                if item[8] != "M-FLANGE" and dist(station, [float(item[k]) for k in (10, 20, 30)]) < 1e-8
            ]
            assert len(rings) == 2
            assert dict(rings) == pytest.approx({"P-FINE": 6.5, "P-OUTLINE": 6.9}, abs=1e-8)


def _scan(db, drawing):
    rows = []
    for handle, tags in drawing.items():
        record = dict(tags)
        geom = {}
        if record[0] == "CIRCLE":
            geom = {
                "center": [float(record[k]) for k in (10, 20, 30)],
                "radius": float(record[40]),
                "normal": [0, 0, 1],
            }
        rows.append({"handle": handle, "type": record[100], "layer": record[8], "geometry": geom})
    n = len(rows)
    assert db.upsert_entities_batch(rows, derive_topology=False, scan=ScanPage(n, 0, n, n, {}, "replace")) == n


def test_recompile_sheet_and_reconcile_both_dxf_scans(tmp_path, demo, models):
    steps = demo.plate["steps"]
    preview = dry_run_cad_plan(demo.plate)
    assert preview["ok"] and not preview["data"]["unresolved_by_step"]
    assert len(preview["data"]["steps"]) == len(steps) == NATIVE["plate_steps"] == 493
    assert demo.expected_counts(steps) == NATIVE["counts"]
    assert all(step["args"].get("layer") != "M-FLANGE" for step in steps)
    create = compile_cad_workflow(demo.SPEC, mode="create")["data"]
    assert create["step_count"] == NATIVE["create_steps"] == 11
    assert all(step["op"] == "draw_circle" for step in create["plan"]["steps"])
    db = CADDatabase(str(tmp_path / "reconcile.db"))
    db.activate_drawing("fixture.dwg", str(tmp_path / "fixture.dwg"))
    _scan(db, models[0])
    baseline = compile_cad_workflow(demo.SPEC, database=db)["data"]
    assert baseline["status"] == "satisfied" and baseline["bindings"] == BINDINGS
    target = {**demo.SPEC, "hole_diameter": 10}
    proposal = compile_cad_workflow(target, bindings=BINDINGS, binding_id=baseline["binding_id"], database=db)["data"]
    plan = proposal["plan"]
    assert len(plan["steps"]) == proposal["step_count"] == NATIVE["edit_steps"] == 8
    assert set(proposal["changes"]["keep"]) == FIXED.keys()
    assert set(proposal["changes"]["update"]) == STATIONS.keys()
    circles = {h: {"center": db.get_entity(handle)["geometry"]["center"]} for h, handle in BINDINGS.items()}
    demo.check_resize(plan, BINDINGS, circles)
    for field, bad in (("handle", BINDINGS["rim"]), ("scale", 1.0), ("base_point", [0, 0, 0])):
        tampered = deepcopy(plan)
        tampered["steps"][0]["args"][field] = bad
        with pytest.raises(RuntimeError):
            demo.check_resize(tampered, BINDINGS, circles)
    _scan(db, models[1])
    final = compile_cad_workflow(target, database=db)["data"]
    assert final["status"] == NATIVE["reopen_status"] == "satisfied"
    assert final["step_count"] == NATIVE["reopen_steps"] == 0
    assert final["bindings"] == BINDINGS and final["plan"] is None


def test_restart_uses_observed_circles_instead_of_counting_acknowledgements(tmp_path, monkeypatch, demo, models):
    """Use the real compiler, executor, verification and SQLite journal with an in-memory circle adapter."""
    from src import server
    from src.cad_tools import edit_tools, file_tools, query_tools
    from src.cad_understanding import plan, run_history

    resume = demo.resume
    path = tmp_path / "stand-in.dwg"
    writes = []
    circles = {}
    for handle in BINDINGS.values():
        tags = dict(models[0][handle])
        circles[handle] = {
            "center": [float(tags[k]) for k in (10, 20, 30)],
            "radius": float(tags[40]),
            "layer": tags[8],
            "normal": [0, 0, 1],
        }

    def scan(*args, **kwargs):
        rows = [{"handle": h, "type": "AcDbCircle", **data} for h, data in circles.items()]
        return {"entities": rows, "total_available": len(rows)}

    def scale(handle, point, factor):
        assert point == circles[handle]["center"]
        writes.append(handle)
        circles[handle]["radius"] *= factor
        return {"success": True}

    ctrl = SimpleNamespace(
        get_document_info=lambda: {"name": path.name, "full_name": str(path)},
        scan_model_space=scan,
        begin_undo_group=lambda name: {"success": True},
        end_undo_group=lambda name: {"success": True},
        read_condition_value=lambda handle, kind: deepcopy(circles[handle]),
        scale_entity=scale,
    )

    def connect():
        db = CADDatabase(str(tmp_path / "journal.sqlite"))
        db.activate_drawing(path.name, str(path))
        for mod in (query_tools, edit_tools, file_tools):
            monkeypatch.setattr(mod, "ctrl", ctrl)
            monkeypatch.setattr(mod, "db", db)
        return db

    db = connect()
    plan.fresh_scan()
    ready = compile_cad_workflow(demo.SPEC, database=db)["data"]
    refs = {k: ready[k] for k in ("bindings", "binding_id")}
    first = compile_cad_workflow(resume.TARGET, **refs, database=db)["data"]["plan"]
    request = resume.interrupted_request(first)
    assert dry_run_cad_plan(request["plan"])["ok"]
    result = plan.execute_cad_plan(**request)
    assert not result["ok"] and len(writes) == 3, result
    assert len(result["data"]["completed_steps"]) == 2
    assert result["data"]["postconditions"][-1]["ok"] is False
    assert result["data"]["transaction_status"]["end"]["ok"]
    db = connect()
    record = run_history.get_cad_plan_run(request_id=resume.START, database=db)
    assert record["ok"], record
    resume.check_receipt(record["data"])
    duplicate = plan.execute_cad_plan(**request)
    assert duplicate["data"]["error_code"] == "duplicate_request" and len(writes) == 3

    plan.fresh_scan()
    blocked = compile_cad_workflow(resume.TARGET, database=db)
    assert not blocked["ok"]
    resume.check_missing_bindings(blocked)
    with pytest.raises(RuntimeError):
        resume.check_missing_bindings({**blocked, "message": "Transient database failure"})
    remaining = compile_cad_workflow(resume.TARGET, database=db, **refs)["data"]
    finished = [h for h, circle in circles.items() if circle["radius"] == 5]
    resume.check_remainder(remaining["plan"], first, finished)
    with pytest.raises(RuntimeError):
        resume.check_remainder(remaining["plan"], first, finished[:2])
    assert remaining["plan"]["preserve"] == [
        {"target": BINDINGS[name], "properties": ["circle"]} for name in remaining["changes"]["keep"]
    ]
    ref = server.compile_cad_workflow(None, resume.TARGET, compact=True, **refs)["data"]["plan"]
    assert server.dry_run_cad_plan(None, ref) == dry_run_cad_plan(remaining["plan"])
    completion = server.execute_cad_plan(None, ref, allow_modify=True, request_id=resume.FINISH)
    assert completion["ok"], completion
    assert len(completion["data"]["preservation_checks"]) == 6
    stale = server.execute_cad_plan(None, ref, allow_modify=True, request_id=resume.FINISH)
    assert stale["data"] == {"error_code": "workflow_ref_unavailable", "replay_allowed": False}
    repeated = server.execute_cad_plan(None, remaining["plan"], allow_modify=True, request_id=resume.FINISH)
    assert repeated["data"]["error_code"] == "duplicate_request"
    assert sorted(writes) == DXF["changed_handles"]
    plan.fresh_scan()
    assert compile_cad_workflow(resume.TARGET, database=db)["data"]["step_count"] == 0


def test_cover_label_verification_uses_real_dimension_and_independent_bore(demo, models):
    label = demo.label
    assert label.plotted_bore(DEMO / "orbit-10.pdf") == pytest.approx(80, abs=0.1)
    circle, dim = (dict(models[1][h]) for h in (label.BORE, label.DIM))
    assert circle[0] == "CIRCLE" and dim[0] == "DIMENSION" and int(dim[70]) & 7 == 3
    assert BINDINGS["bore"] == label.BORE
    bore = {
        "handle": circle[5],
        "object_name": "AcDbCircle",
        "center": [float(circle[i]) for i in (10, 20, 30)],
        "radius": float(circle[40]),
        "layer": circle[8],
    }
    position = [float(dim[i]) for i in (11, 21, 31)]
    native = {
        "handle": dim[5],
        "entity_type": "AcDbDiametricDimension",
        "text_override": "",
        "normal": [0, 0, 1],
        "measurement": float(dim[42]),
        "text_movement": int(dim[1070]),
        "text_position": position,
    }
    assert label.check_pair(native, bore, "", position)["bore_diameter_mm"] == 40
    binary_report = json.loads((DEMO.parents[1] / "docs/evidence/v1.10.0/native-dwg.json").read_bytes())
    saved = binary_report["cover"]["bore"]
    assert saved["bore_handle"] == bore["handle"] and saved["dimension_handle"] == native["handle"]
    assert saved["measurement_mm"] == native["measurement"] == saved["bore_diameter_mm"] == bore["radius"] * 2
    assert saved["text_position"] == pytest.approx(position, abs=1e-6)
    assert saved["override"] == "" and saved["display_text"] == "∅40"
    assert saved["block"] == dim[2]
    for text, new_position in (("40 ±0.1", position), ("REF <>", label.MOVED), ("", position)):
        plan = label.label_plan(native["text_override"], text, new_position)
        review = dry_run_cad_plan(plan)
        assert review["ok"] and len(review["data"]["steps"]) == len(review["data"]["preserve"]) == 2
        native.update(text_override=text, text_position=new_position)
        assert label.check_pair(native, bore, text, new_position)["measurement_mm"] == 40
        with pytest.raises(RuntimeError):
            label.check_pair(native, {**bore, "radius": 21}, text, new_position)
        for override in (
            {"handle": "BAD"},
            {"measurement": 42},
            {"text_override": "wrong"},
            {"text_position": [0, 0, 0]},
        ):
            with pytest.raises(RuntimeError):
                label.check_pair({**native, **override}, bore, text, new_position)


def _snapshot(drawing, stage):
    """Reconstruct the comparison fields from DXF tags and recorded native centers."""
    rows = {}
    observed = {}
    for row in NATIVE["native_readback"]:
        observed[row["feature"]] = {
            "handle": row["handle"],
            "center": row[f"center_{stage}_mm"],
            "diameter": row[f"diameter_{stage}_mm"],
        }
    native_centers = {obj["handle"]: obj["center"] for obj in observed.values()}
    for handle, tags in drawing.items():
        data = dict(tags)
        geometry, properties = {}, {}
        if handle in native_centers:
            geometry = {"center": native_centers[handle], "radius": float(data[40]), "normal": [0, 0, 1]}
        if data[0] == "ACAD_TABLE":
            properties["native_cells"] = [
                {"row": i // 6, "col": i % 6, "text": text} for i, text in enumerate(v for c, v in tags if c == 302)
            ]
        if data[0] == "HATCH":
            # These nine associative loops each consist of straight edges.
            edges = [dict(tags[i + 1 : i + 5]) for i, (code, kind) in enumerate(tags) if code == 72 and int(kind) == 1]
            assert len(edges) == int(data[93])
            twice_area = sum(float(e[10]) * float(e[21]) - float(e[20]) * float(e[11]) for e in edges)
            properties["native_hatch"] = {
                "area": abs(twice_area) / 2,
                "associative": bool(int(data[71])),
                "number_of_loops": int(data[91]),
            }
        rows[handle] = dict(
            handle=handle,
            entity_type=data[100],
            layer=data[8],
            color=int(data.get(62, 256)),
            linetype=data.get(6, "ByLayer"),
            visible=int(data.get(60, 0)) == 0,
            geometry=geometry,
            properties=properties,
        )
    return rows, observed


def test_generator_rejects_collateral_changes_and_missing_evidence(demo, models):
    first = _snapshot(models[0], "before")
    last = _snapshot(models[1], "after")
    result = demo.compare(first, last, BINDINGS, demo.plate)
    assert result == {key: NATIVE[key] for key in result}
    hole = BINDINGS["hole_001"]
    table = next(h for h, e in last[0].items() if e["entity_type"] == "AcDbTable")
    hatch = next(h for h, e in last[0].items() if e["entity_type"] == "AcDbHatch")
    for damage in (
        lambda rows: rows.pop(BINDINGS["hub"]),
        lambda rows: rows[BINDINGS["rim"]].update(visible=False),
        lambda rows: rows[hole].update(color=1),
        lambda rows: rows[hole]["geometry"].update(normal=[0, 1, 0]),
        lambda rows: rows[hole]["properties"].update(lineweight=90),
        lambda rows: rows[table]["properties"]["native_cells"].pop(),
        lambda rows: rows[table]["properties"]["native_cells"][8].update(row=0),
        lambda rows: rows[hatch]["properties"]["native_hatch"].update(associative=False),
    ):
        copy = deepcopy(last)
        damage(copy[0])
        with pytest.raises(RuntimeError):
            demo.compare(first, copy, BINDINGS, demo.plate)
    with pytest.raises(RuntimeError):
        demo.compare(first, last, {**BINDINGS, "hole_002": hole}, demo.plate)


def _plotted_diameters(ops, starts, diameter):
    # Convert PDF points through the plotter matrix to millimetres on paper.
    (matrix,) = [args for args, op in ops if op == b"cm"]
    sx, xy, yx, sy, tx, ty = map(float, matrix)
    assert sx == sy and sx > 0 and xy == yx == 0
    unit = 25.4 / 72
    dot = sx * unit
    centers = []
    for start in starts:
        path = ops[start : start + 6]
        assert [op for _, op in path] == [b"m", b"c", b"c", b"c", b"c", b"S"]
        east, north, west, south, close = [args[-2:] for args, _ in path[:5]]
        assert east == close
        width = (east[0] - west[0]) * dot
        height = (north[1] - south[1]) * dot
        assert (width, height) == pytest.approx((2 * diameter, 2 * diameter), abs=dot)
        center = ((east[0] + west[0]) * dot / 2 + tx * unit, (north[1] + south[1]) * dot / 2 + ty * unit)
        centers.append(center)
    return centers


def test_physical_a1_plots_only_the_eight_holes_change():
    streams = []
    for name in MODELS:
        reader = PdfReader(DEMO / f"{name}.pdf")
        assert reader.metadata.title == "ORBIT / P-018"
        (page,) = reader.pages
        assert not page.rotation and page.user_unit == 1
        size = tuple(float(v) * 25.4 / 72 for v in (page.mediabox.width, page.mediabox.height))
        assert size == pytest.approx((841, 594), abs=0.2)
        text = " ".join(page.extract_text().split())
        assert all(term in text for term in ("P-018", "ORBIT PLANETARY DRIVE", "8x THRU", "PCD 84"))
        streams.append(page.get_contents().operations)
    changed = [i for i, (a, b) in enumerate(zip(*streams, strict=True)) if a != b]
    starts = [i for i in changed if streams[0][i][1] == b"m"]
    assert len(starts) == 8 and changed == [i + j for i in starts for j in range(5)]
    centers = [_plotted_diameters(stream, starts, d) for stream, d in zip(streams, (9, 10), strict=True)]
    # The study plots at 2:1. Allow for the plotter's rounded media size and origin.
    for x, y, _ in STATIONS.values():
        assert min(dist((2 * x, 2 * y), point) for point in centers[0]) < 0.2
    assert centers[0] == centers[1]


def test_optional_ezdxf_replays_independent_report_and_rejects_a_moved_hole(tmp_path):
    ezdxf = pytest.importorskip("ezdxf", minversion="1.4.5")
    verify = runpy.run_path(str(DEMO / "verify_dxf.py"))["verify"]
    before, after = (DEMO / path for path in DXF["models"])
    assert verify(before, after) == {**DXF, "ezdxf": ezdxf.__version__}
    # Change a single tag. Reserializing the entire drawing can introduce
    # unrelated changes and make this negative control pass for the wrong reason.
    lines = after.read_text(encoding="utf8").splitlines()
    handle = BINDINGS["hole_001"]
    index = next(i for i in range(0, len(lines), 2) if int(lines[i]) == 5 and lines[i + 1] == handle)
    x = next(i + 1 for i in range(index, len(lines), 2) if int(lines[i]) == 10)
    original = lines[x]
    lines[x] = str(float(original) + 1)
    changed = tmp_path / "shifted.dxf"
    changed.write_text("\n".join(lines) + "\n", encoding="utf8")
    with pytest.raises(ValueError, match=f"Non-radius circle data changed on {handle}"):
        verify(before, changed)
    lines[x] = original
    lines[lines.index("$INSUNITS") + 2] = "1"
    changed.write_text("\n".join(lines) + "\n", encoding="utf8")
    with pytest.raises(ValueError, match="millimetres"):
        verify(before, changed)


def test_label_plot_check_detects_missing_edits_and_unrelated_pixels(monkeypatch):
    image = pytest.importorskip("PIL.Image")
    compare = runpy.run_path(str(DEMO / "verify_label_plots.py"))["compare"]
    monkeypatch.setitem(compare.__globals__, "CENTER", (10.5, 10.5))
    monkeypatch.setitem(compare.__globals__, "PX_PER_MM", 1.0)
    sheet = image.new("RGB", (80, 80), "white")
    changed = sheet.copy()
    assert compare(sheet, changed, restored=True)["changed_pixels"] == 0
    with pytest.raises(ValueError, match="missing edit"):
        compare(sheet, changed, restored=False)
    changed.putpixel((50, 10), (255, 254, 255))
    assert compare(sheet, changed, restored=False)["changed_pixels"] == 1
    with pytest.raises(ValueError, match="restoration"):
        compare(sheet, changed, restored=True)
    changed.putpixel((51, 10), (254, 255, 255))
    with pytest.raises(ValueError, match="outside the bore"):
        compare(sheet, changed, restored=False)


def test_published_bore_plots_share_the_baseline_and_return_to_it():
    import hashlib

    data = json.loads((DEMO.parents[1] / "docs/evidence/v1.10.0/label-plots.json").read_bytes())
    assert hashlib.sha256((DEMO / "orbit-10.pdf").read_bytes()).hexdigest() == data["base_pdf_sha256"]
    assert data["dpi"] == 144 and data["size_px"] == [4768, 3368]
    for state in ("literal", "reference"):
        plot = data["plots"][state]
        assert plot["changed_pixels"] > 0 and plot["box_px"]
        assert 0 < plot["max_distance_mm"] <= data["radius_limit_mm"]
    assert data["plots"]["cleared"]["changed_pixels"] == 0
    assert data["plots"]["cleared"]["box_px"] is None


def test_offline_inspector_measures_the_distributed_dxf_files(monkeypatch):
    import base64
    import hashlib

    pytest.importorskip("ezdxf", minversion="1.4.5")
    monkeypatch.syspath_prepend(str(DEMO))
    generate = runpy.run_path(str(DEMO / "build_inspector.py"))
    html = generate["render"]()
    assert "__P018_DATA__" not in html and 'src="http' not in html and "fetch(" not in html
    data = json.loads(html.split('id="records">', 1)[1].split("</script>", 1)[0])
    assert [row["handle"] for row in data["holes"]] == DXF["changed_handles"]
    assert data["pending"] == 0 and data["cells"] == 60 and data["stable"] == 517
    assert data["trial"] == {"mask": 7, "unconfirmed": "9A"}
    assert data["plans"][data["trial"]["mask"]] == ["9B", "9C", "9D", "9E", "9F"]
    labels = data["labels"]
    assert (labels["dimension"], labels["bore"], labels["measurement"]) == ("1EA", "96", 40)
    assert labels["rejected"] == "42 ±0.1" and labels["restored"] == 40
    assert "img-src data:" in html
    for key, expected in (("literal", "40 ±0.1"), ("reference", "REF ∅40"), ("cleared", "∅40")):
        state = labels["states"][key]
        assert state["display"] == expected
        assert (state["changed"] == 0) == (key == "cleared")
        picture = DEMO.parents[1] / "docs" / "images" / f"orbit-bore-{key}.png"
        assert base64.b64decode(state["image"], validate=True) == picture.read_bytes()
    assert labels["states"]["reference"]["override"] == "REF <>"
    assert labels["states"]["cleared"]["override"] == ""
    for row in data["holes"]:
        assert (row["before"], row["after"], row["shift"]) == (4.5, 5.0, 0)
        assert (row["x"], row["y"]) == pytest.approx(STATIONS[row["feature"]][:2], abs=1e-8)
    assert [s["digest"] for s in data["sources"]] == [
        hashlib.sha256((DEMO / name).read_bytes()).hexdigest() for name in DXF["models"]
    ]


def test_recorded_recovery_plans_cover_all_masks(monkeypatch, tmp_path):
    pytest.importorskip("ezdxf", minversion="1.4.5")
    monkeypatch.syspath_prepend(str(DEMO))
    script = runpy.run_path(str(DEMO / "verify_recovery.py"))
    actual = script["experiment"](tmp_path)
    expected = json.loads((DEMO.parents[1] / "docs/evidence/v1.10.0/feature-recovery.json").read_text(encoding="utf-8"))
    # Serialized histogram bins become string keys in JSON.
    assert json.loads(json.dumps(actual)) == expected
    assert len(actual["scale_targets_by_mask"]) == 256
    assert actual["compact"]["exact_plan_and_preview_matches"] == 255
    assert actual["compact"]["total_reference_bytes"] < actual["compact"]["total_inline_bytes"] / 40
    assert actual["remaining_steps_histogram"] == dict(enumerate([1, 8, 28, 56, 70, 56, 28, 8, 1]))
    assert actual["without_bindings"]["refused"] == 255
    assert actual["fixed_ratio_replay"]["wrong_radii"] == 1024
    assert actual["compare_then_set_radius"] == {"total_writes": 1024, "wrong_radii": 0}
