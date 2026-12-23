"""Verify the published tool index against the protocol and native readbacks."""

import asyncio
from collections import Counter
import hashlib
import inspect
import json
import math
from pathlib import Path
from statistics import median
from unittest.mock import AsyncMock

import pytest

from scripts.summarize_autocad_checks import CASE_REPORTS, report_digest, summarize

EVIDENCE = Path(__file__).resolve().parents[1] / "docs" / "evidence" / "v1.10.0"


def report(name):
    return json.loads((EVIDENCE / f"{name}.json").read_text(encoding="utf-8"))


def test_upgrade_example_matches_the_registered_signatures_and_full_ir():
    from src import server
    from src.cad_understanding.ir_builder import IR_SECTIONS

    upgrade = report("client-upgrade")
    full = {t.name for t in server._registered_tools()} | set(server._DISABLED_TOOL_NAMES)
    core = full - set(server._CORE_HIDDEN_TOOLS)
    lean = core - set(server._LEAN_EXTRA_HIDDEN_TOOLS)
    assert upgrade["versions"][-1] == EVIDENCE.name.removeprefix("v")
    assert upgrade["new_profile"] == {"agent": len(server.AGENT_TOOLS)}
    for name, tools in (("full", full), ("core", core), ("lean", lean)):
        group = upgrade["profiles"][name]
        assert group["removed"] == [] and set(group["added"]) <= tools
        assert group["tools_before"] + len(group["added"]) == group["tools_after"] == len(tools)
    for name, changes in upgrade["input_changes"].items():
        assert name in full
        params = inspect.signature(getattr(server, name)).parameters
        for field in changes.get("optional_parameters_added", []):
            assert params[field].default is not inspect.Parameter.empty
        for field, (_, current) in changes.get("defaults", {}).items():
            assert params[field].default == current
    assert sorted(IR_SECTIONS) == upgrade["full_sections"]


def test_patch_upgrade_matches_the_published_baseline_and_running_server():
    from src import server

    # Keep the original AutoCAD results tied to the build that produced them.
    patch = json.loads((EVIDENCE.parent / f"v{server.mcp.version}" / "client-upgrade.json").read_bytes())
    assert patch["versions"] == [report("autocad-capabilities")["version"], server.mcp.version]
    full = {t.name for t in server._registered_tools()} | set(server._DISABLED_TOOL_NAMES)
    assert patch["tools"] == len(full) == report("autocad-capabilities")["registered_tools"]
    for name, additions in patch["optional_parameters_added"].items():
        assert name in full
        params = inspect.signature(getattr(server, name)).parameters
        for field, default in additions.items():
            assert params[field].default == default


def test_published_autocad_coverage_uses_the_actual_full_catalog():
    from scripts.verify_autocad_capabilities import CASES
    from src import server

    index = report("autocad-capabilities")
    assert index["version"] == EVIDENCE.name.removeprefix("v")
    assert set(index["cases"]) == set(CASES)
    assert all(case["passed"] for case in index["cases"].values())
    assert "get_dictionaries" in index["cases"]["links"]["tools"]
    assert {"set_drawing_password", "plot_preview", "plot_to_device"} <= set(index["refusal_only"])
    assert set(index["outside_passing_traces"]) == {"select_on_screen", "restart_mcp"}
    expected = summarize(
        {tool.name for tool in server._registered_tools()} | set(server._DISABLED_TOOL_NAMES),
        index["version"],
        [index],
        report("dimension-edits"),
        report("autocad"),
    )
    assert {k: v for k, v in expected.items() if k != "attempts"} == {k: v for k, v in index.items() if k != "attempts"}


@pytest.mark.parametrize("name", CASE_REPORTS)
def test_native_case_uses_its_own_report(name):
    case = report("autocad-capabilities")["cases"][name]
    assert case["report_sha256"] == report_digest(EVIDENCE / CASE_REPORTS[name][1])


def test_report_digest_tracks_results_across_public_formatting(tmp_path):
    result = tmp_path / "case.json"
    data = {"view": "端盖", "pairs": 40}
    result.write_bytes(json.dumps(data, indent=2).replace("\n", "\r\n").encode())
    digest = report_digest(result)
    result.write_text(json.dumps(data, sort_keys=True, ensure_ascii=False), encoding="utf-8")
    assert report_digest(result) == digest
    result.write_text(json.dumps({**data, "pairs": 5}), encoding="utf-8")
    assert report_digest(result) != digest


def test_method_and_source_counts_agree_with_the_frozen_activex_audit():
    data = report("dispatch-counts")
    audit = (EVIDENCE / "activex-audit.md").read_text(encoding="utf-8")
    assert data["client"] == "combine"
    assert data["source_sha256"] in audit
    for key in ("guid", "sha256", "progid"):
        assert data["type_library"][key] in audit

    methods = {key.casefold(): Counter(counts) for key, counts in data["methods"].items()}
    assert len(methods) == data["distinct_source_names"] == 163
    assert methods["getrowtype"]["returned"] > 0
    assert sum(bool(counts["returned"]) for counts in methods.values()) == data["names_with_normal_return"]
    assert {name for name, counts in methods.items() if not counts} == {m.casefold() for m in data["unobserved"]}
    assert {name for name, counts in methods.items() if counts and not counts["returned"]} == {
        m.casefold() for m in data["exception_only"]
    }
    sites = data["call_sites"]
    assert len(sites["counts"]) == sites["total"] == 401
    assert f"{sites['total']} calls to {len(methods)} distinct method names" in audit
    direct = {name: Counter() for name in methods}
    for location, counts in sites["counts"].items():
        name = location.rsplit(" ", 1)[1].casefold()
        direct[name].update(counts)
    assert all(counts <= methods[name] for name, counts in direct.items())
    assert sum(bool(v.get("returned")) for v in sites["counts"].values()) == sites["with_normal_return"]
    assert sum(not v for v in sites["counts"].values()) == sites["unobserved"]
    assert sites["with_normal_return"] + sites["exception_only"] + sites["unobserved"] == sites["total"]


def test_exported_views_match_six_independent_landmarks_on_every_repeat():
    view = report("view-calibration")
    errors = view["worst_distance_per_view_px"]
    assert len(errors) == view["pairs"] == 40
    assert view["points_per_view"] == 6
    assert all(0 <= error <= 3 for error in errors)
    assert max(errors) == view["maximum_error_px"]
    scenario = report("autocad-capabilities")["cases"]["files_view"]
    assert {"export_view_image", "export_view_image_with_mapping"} <= set(scenario["tools"])
    assert scenario["calls"] >= 2 * view["pairs"]


def test_rotated_ucs_matches_the_saved_view_and_off_center_export():
    views = report("rotated-view")
    assert views["original"]["target"] == [-20, 10, 0]
    assert views["stored"]["target"] == [0, 0, 0]
    assert views["stored"]["center"] == [14, 9]
    for stage in ("original", "restored", "reopened"):
        current = views[stage]
        assert current.get("wcs", current)["center"] == pytest.approx([14, 9, 0], abs=1e-6)
    assert views["panned"]["wcs"]["center"] == pytest.approx([21, 22, 0], abs=1e-6)
    mapped = report("rotated-mapping")
    assert mapped["camera"]["wcs"]["center"] == pytest.approx([88, 66, 0], abs=1e-6)
    assert mapped["landmarks"] == 6 and 0 <= mapped["max_distance_px"] <= 3
    assert report("autocad-capabilities")["cases"]["empty_view"]["passed"]


@pytest.mark.parametrize("label", ["twisted", "bottom"])
def test_named_view_preserves_world_camera_after_native_save_and_reopen(label):
    record = report(f"{label}-mapping")
    camera = record["camera"]
    assert record["landmarks"] == 6 and 0 <= record["max_distance_px"] <= 3
    assert len(set(record["visible"])) == 2
    if label == "twisted":
        assert record["outside"] and record["outside"] not in record["visible"]
        assert record["name"] == "端盖 斜视图"
        assert math.sin(camera["twist"]) == pytest.approx(-0.6)
        assert math.cos(camera["twist"]) == pytest.approx(0.8)
    else:
        assert record["confidence"] == "low"
    for step in ("before_restored", "before_reopened"):
        baseline = record[step]
        assert math.remainder(baseline["twist"], math.tau) == pytest.approx(0, abs=1e-6)
        assert baseline.get("wcs", baseline)["direction"] == pytest.approx([0, 0, 1], abs=1e-6)
    for step in ("camera", "restored", "reopened"):
        observation = record[step]
        world = observation.get("wcs", observation)
        assert world["center"] == pytest.approx([88, 66, 0], abs=1e-6)
        assert world["direction"] == pytest.approx([0, 0, -1 if label == "bottom" else 1])
        assert observation["height"] == pytest.approx(124)
        assert math.remainder(observation["twist"] - camera["twist"], math.tau) == pytest.approx(0)


@pytest.mark.parametrize("kind", ["twisted", "bottom"])
def test_wrong_camera_can_pass_a_round_trip_but_miss_every_native_stroke(kind):
    from scripts.verify_view_projection import LANDMARKS, LIMIT_PX, compare

    control = report("view-controls")
    assert control["limit_px"] == LIMIT_PX == 3
    assert control["landmarks"] == list(map(list, LANDMARKS))
    expected = control[kind]
    assert expected["image_sha256"] == hashlib.sha256((EVIDENCE / f"{kind}-mapping.png").read_bytes()).hexdigest()
    assert expected["observed"]["within_limit"] == 6 and expected["wrong_orientation"]["within_limit"] == 0
    pytest.importorskip("PIL.Image")
    actual = compare(EVIDENCE, kind)
    for branch in ("observed", "wrong_orientation"):
        assert actual[branch]["max_round_trip_error_mm"] < 1e-8
        assert actual[branch]["within_limit"] == expected[branch]["within_limit"]
        assert actual[branch]["nearest_stroke_px"] == pytest.approx(expected[branch]["nearest_stroke_px"], abs=0.0001)


def test_search_and_replace_reopens_both_text_classes_and_preserves_the_control():
    r = report("text-replacements")
    assert r["pairs"] == 25 and r["verified_changes"] == 2 * r["pairs"]
    assert r["protected_checks"] == r["pairs"] + 1
    assert sorted(r["reopened"].values()) == ["keep-42", "valve-40", "valve-41"]
    case = report("autocad-capabilities")["cases"]["selection_text"]
    assert {"find_text", "replace_text", "get_entity_properties"} <= set(case["tools"])
    assert case["calls"] >= 7 * r["pairs"]


def test_text_queries_only_allow_reads_outside_the_undo_group_drawing():
    record = report("foreign-text-group")
    assert int(record["target"], 16) > 0
    assert record["dbmod_before"] == record["dbmod_after"] == "DBMOD = 0"
    assert record["readable"] is True
    assert set(record["refused"]) == {"find_text(highlight)", "replace_text"}
    case = report("autocad-capabilities")["cases"]["foreign_text_group"]
    assert case["passed"]
    assert {"begin_undo_group", "end_undo_group", "find_text"} <= set(case["tools"])
    assert set(case["refusals"]) == {"find_text", "replace_text"}
    assert "replace_text" not in case["tools"]


def test_saved_tables_use_the_requested_heights_only_for_existing_row_types():
    report_data = report("table-heights")
    assert report_data["reopened"] and report_data["unchanged_dbmod"] == 0
    tables = report_data["display_heights_mm"]
    short = report_data["skipped_data_row"]
    assert tables[short] == pytest.approx({"TITLE2": 2.5, "HEADER2": 2.0})
    full, = [data for handle, data in tables.items() if handle != short]
    assert full == pytest.approx({"TITLE4": 3.0, "HEADER4": 2.5, "PCD 84": 2.0})


def test_layout_changes_match_model_space_and_the_independent_tab_variable():
    from scripts.check_document import LAYOUT_PAIRS

    actual = report("layout-switches")
    assert actual["model"] == actual["reopened"] != "CTAB = ProbeSheet"
    assert (
        actual["switches"]
        == [
            {"tab": "CTAB = ProbeSheet", "space": 0},
            {"tab": actual["model"], "space": 1},
        ]
        * LAYOUT_PAIRS
    )
    case = report("autocad-capabilities")["cases"]["document_status"]
    assert {"get_document_info", "get_active_space_info", "set_active_layout", "get_variable"} <= set(case["tools"])
    assert case["calls"] >= 4 * len(actual["switches"])


def test_font_families_survive_dxf_round_trip_without_substitution():
    result = report("localized-fonts")
    assert result["reopened"] and result["text"] == "参考 直径 40 ±0.1"
    assert result["height"] == 2.5 and result["width"] == 0.9
    faces = result["faces"]
    assert len(faces) == len({f["style"] for f in faces}) == len({f["handle"] for f in faces}) == 12
    saved = {f["requested"]: f["dxf_family"] for f in faces}
    for english, chinese in (
        ("SimSun", "宋体"),
        ("NSimSun", "新宋体"),
        ("SimHei", "黑体"),
        ("Microsoft YaHei", "微软雅黑"),
        ("FangSong", "仿宋"),
        ("KaiTi", "楷体"),
    ):
        assert saved[english] == saved[chinese]
        assert saved[english] in (english, chinese)


def test_probe_cannot_publish_success_before_cleanup(tmp_path, monkeypatch, capsys):
    from scripts import verify_autocad_capabilities as checks

    client = AsyncMock()
    monkeypatch.setattr(checks.Session, "call", AsyncMock(return_value={"ok": True}))
    cad = AsyncMock(
        active=tmp_path / "owned.dwg",
        replies=[{"path": str(tmp_path / "owned.dwg")}],
        timeline=[{"tool": "get_document_info", "is_error": False}, {"tool": "close_drawing", "is_error": True}],
    )
    cad.inspect.return_value = {"entity_count": 1}
    cad.finish.side_effect = RuntimeError("Close unconfirmed")
    monkeypatch.setattr(checks, "Check", lambda *_: cad)
    monkeypatch.setitem(checks.CASES, "test_cleanup", AsyncMock())
    with pytest.raises(RuntimeError, match="Close unconfirmed"):
        asyncio.run(checks.run_checks(client, tmp_path, ["test_cleanup"]))
    row = json.loads((tmp_path / "checks.json").read_bytes())["test_cleanup"]
    assert row["cleanup_error"] == "Close unconfirmed" and not row["ok"]
    assert "PASS test_cleanup" not in capsys.readouterr().out
    checks.write_manifest(tmp_path, "1.10.0", {"test_cleanup": row})
    public = (tmp_path / "manifest.json").read_text(encoding="utf-8")
    assert "owned.dwg" not in public and "Close unconfirmed" not in public
    assert json.loads(public)["cases"]["test_cleanup"] == {
        "passed": False,
        "calls": 2,
        "tools": ["get_document_info"],
        "refusals": [],
    }


def test_eight_dimension_families_still_match_after_save_and_reopen():
    data = report("dimension-edits")
    assert data["ok"] and data["reopened"] and data["styles"]["reopened"] and data["text_reopened"]
    assert len(data["dimensions"]) == 8 and len(data["qdim"]) == 6
    assert sum(len(created) for created in data["qdim"].values()) == 12
    for name, row in data["dimensions"].items():
        original, edited, saved = row["before"], row["after"], row["reopened"]
        assert original["handle"] == edited["handle"] == saved["handle"]
        assert original["measurement"] == pytest.approx(saved["measurement"], abs=1e-6)
        assert saved["text_movement"] == 2
        assert edited["text_position"] != original["text_position"]
        assert saved["text_position"] == pytest.approx(edited["text_position"], abs=1e-6)
        assert saved["text_override"] == ("" if name == "aligned" else "REF <>")


def test_binary_dwg_report_matches_the_published_files_and_the_native_readbacks():
    example = EVIDENCE.parents[2] / "examples" / "planetary-drive"
    actual = report("native-dwg")
    cover = actual["cover"]
    for filename in ["orbit-09.dwg", "orbit-10.dwg"]:
        assert hashlib.sha256((example / filename).read_bytes()).hexdigest() == cover["sha256"][filename]
        assert cover["warnings"][filename] == ["UNHANDLEDCLASS"]
    dxf = json.loads((example / "dxf-verification.json").read_text(encoding="utf-8"))
    assert cover["model_space_entities"] == dxf["entities_per_model"]
    assert cover["radius_changes"] == dxf["changed_handles"]
    assert cover["table"]["display_objects"] == dxf["unchanged_table_graphics"]

    dims = actual["dimensions"]
    assert dims["warnings"] == []
    native = report("dimension-edits")["dimensions"]
    assert set(dims["checks"]) == set(native)
    assert len({d["text_handle"] for d in dims["checks"].values()}) == 8
    for kind, saved in dims["checks"].items():
        reopened = native[kind]["reopened"]
        assert saved["handle"] == reopened["handle"]
        assert saved["override"] == reopened["text_override"]
        assert saved["measurement"] == pytest.approx(reopened["measurement"], abs=1e-6)
        assert saved["point"] == pytest.approx(reopened["text_position"], abs=1e-6)
    assert dims["checks"]["diametric"]["display_text"] == "REF ∅20"
    assert dims["checks"]["radial"]["display_text"] == "REF R10"
    assert dims["checks"]["aligned"]["display_text"] == "40"


def test_persisted_diameter_graphics_and_array_bounds_match_the_dwg_contracts():
    decoded = report("native-dwg")
    cover = report("cover-label")
    assert cover["source_sha256"] == decoded["cover"]["sha256"]["orbit-10.dwg"]
    for stage, display in (("literal", "40 ±0.1"), ("reference", "REF ∅40"), ("cleared", "∅40")):
        saved = decoded["annotation"][stage]
        observation = cover["observations"][stage]
        assert saved["display_text"] == display
        assert saved["override"] == observation["text_override"]
        assert saved["text_position"] == pytest.approx(observation["text_position"], abs=1e-6)
        assert saved["dimension_handle"] == cover["dimension_handle"]
        assert saved["bore_handle"] == cover["bore_handle"]
        assert saved["measurement_mm"] == saved["bore_diameter_mm"] == 40
    assert decoded["arrays"]["warnings"] == []
    arrays = decoded["arrays"]["checks"]
    assert arrays["rotated"]["instances"] == 12
    assert arrays["rotated"]["bounds"] == pytest.approx([-42, 23, 22, 147])
    assert arrays["negative"]["row_spacing"] == 15.25
    assert arrays["negative"]["column_spacing"] == -20.75
    assert arrays["negative"]["bounds"] == pytest.approx([-1.75, 119, 21, 136.25])
    assert arrays["single"]["instances"] == 1
    assert arrays["subunit"]["column_spacing"] == 0.125


def test_display_sets_follow_the_actual_remaining_work():
    result = report("continuation")
    before, after = (result["target_display"][key] for key in ("initial", "resume"))
    assert before["handles"] == result["verified"]["changed"]
    assert after["handles"] == result["resumed_handles"]
    assert set(before["handles"]) - set(after["handles"]) == set(result["radius_5_before_resume"])
    assert not set(after["handles"]) & set(result["protected_during_resume"])
    assert before["show_and_clear_accepted"] is after["show_and_clear_accepted"] is True
    assert (before["unchanged_dbmod"], after["unchanged_dbmod"]) == (0, 1)


def test_standard_scan_trials_compare_the_same_rows_and_discard_warmups():
    benchmark = report("native-scan")
    sample = EVIDENCE.parents[2] / "examples/planetary-drive/orbit-09.dwg"
    assert benchmark["model_sha256"] == hashlib.sha256(sample.read_bytes()).hexdigest()
    rows = benchmark["observations"]
    for field in ("index_sha256", "raw_sha256", "ir_sha256"):
        assert len({row[field] for row in rows}) == 1
    rounds = benchmark["samples"] + 1
    for number in range(rounds):
        modes = [r["mode"] for r in rows if r["round"] == number]
        assert modes == (["cache", "base"] if number % 2 else ["base", "cache"])
    for mode in ("cache", "base"):
        measured = [r for r in rows if r["mode"] == mode and r["round"]]
        assert len(measured) == rounds - 1
        assert all((0 < r["hits"] < benchmark["entities"]) if mode == "cache" else r["hits"] == 0 for r in measured)
        for field in ("mcp_ms", "controller_ms"):
            assert benchmark[field][mode] == median(r[field] for r in measured)


def test_dimension_leader_evidence_checks_saved_graphics_and_unchanged_geometry():
    from scripts.verify_dimension_leaders import check_segments

    native = report("dimension-leaders")
    assert native["ok"] and native["closed"] and native["reopened"] and not native["failures"]
    assert native["movement_sequence"] == [1, 1, 2, 1]
    assert len(native["no_write"]) == 4
    assert all(r["DBMOD_before"] == r["DBMOD_after"] == 0 for r in native["no_write"].values())
    geometry = native["dxf"]
    assert len(geometry) == 7 and geometry["reopened"]["mode"] == 1
    for name, observed in geometry.items():
        assert native["observations"][name]["measurement"] == 80
        for field in ("line_distance", "line_angle_rad", "extension_1", "extension_2"):
            assert observed[field] == pytest.approx(geometry["before"][field], abs=1e-6)
    check_segments(native)
    assert native["leader_graphics"]["mismatches"] == []
    geometry["reopened"]["segments"] = []
    with pytest.raises(RuntimeError, match="visible leader"):
        check_segments(native)


def test_installed_readme_example_retains_the_cover_geometry_and_direct_labels():
    from src.tool_catalog import AGENT_TOOLS

    guide = report("installed-example")
    source = EVIDENCE.parents[2] / "examples" / "planetary-drive" / "orbit-09.dwg"
    assert guide["ok"] and guide["original_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert guide["version"] == report("autocad-capabilities")["version"]
    runs = guide["runs"]
    assert [r["profile"] for r in runs] == ["full", *(["agent", "full"] * 4)]
    used = Counter()
    for row in runs:
        if row["profile"] == "agent":
            assert row["tools"] == len(AGENT_TOOLS) and set(row["calls"]) <= AGENT_TOOLS
            used.update(row["calls"])
        else:
            assert set(row["calls"]) <= {
                "check_runtime_environment",
                "is_autocad_idle",
                "get_document_info",
                "list_open_documents",
                "close_drawing",
            }
    assert {r["protocol"] for r in runs if r["profile"] == "agent"} == {"2025-11-25", "2026-07-28"}
    assert used["set_dimension_text_override"] == 2 and used["execute_cad_plan"] == 1
    targets = [f"{i:X}" for i in range(0x98, 0xA0)]
    assert guide["model_entities"] == 525 and guide["only_radius_changed"] == targets
    assert guide["finished"] == {"steps": 8, "protected": 3, "targets": targets}
    assert guide["remaining"] == 0
    before, after = (guide[k]["circles"] for k in ("before", "reopened"))
    assert before.keys() == after.keys() and len(after) == 11
    for k, circle in before.items():
        if k.startswith("hole_"):
            assert circle["handle"] in targets and circle["diameter"] == pytest.approx(9)
            assert after[k] == {**circle, "diameter": pytest.approx(10)}
        else:
            assert after[k] == circle
    for stage in ("after", "reopened", "annotation", "annotation_reopened", "cleared", "cleared_reopened"):
        dim = guide[stage]["label"]
        assert dim["handle"] == "1EA" and dim["measurement"] == after["bore"]["diameter"] == 40
        assert dim["text_override"] == ("参考 REF <> ±0.1" if stage.startswith("annotation") else "")
    for stage, decoded in report("native-dwg")["installed"].items():
        label = guide[stage]["label"]
        assert decoded["dimension_handle"] == label["handle"] and decoded["bore_handle"] == "96"
        assert decoded["measurement_mm"] == decoded["bore_diameter_mm"] == 40
        assert decoded["override"] == label["text_override"]
        assert decoded["text_position"] == pytest.approx(label["text_position"], abs=1e-6)
        assert decoded["display_text"] == ("参考 REF ∅40 ±0.1" if stage == "annotation_reopened" else "∅40")


@pytest.mark.parametrize("condition", ["as_scanned", "matching_endpoints", "associated"])
def test_cover_span_does_not_bind_by_score_alone(tmp_path, condition):
    from src.cad_database import CADDatabase
    from src.cad_understanding.dimension_binding import bind_all_dimensions

    delta = report("drawing-binding-change")
    records = delta["geometry"]
    axis, span, rim = (records[key]["geometry"] for key in ("176", "1B7", "95"))
    start, end = (span[f"extension_line_{i}_point"] for i in (1, 2))
    assert math.dist(start, end) == span["measurement"] == 116
    assert math.dist(start, rim["center"]) == math.dist(end, rim["center"]) == rim["radius"] == 58
    assert math.dist(start, axis["start"]) == math.dist(end, axis["end"]) == 3
    if condition == "matching_endpoints":
        axis.update(start=start, end=end, length=116)
    if condition == "associated":
        span["associated_handles"] = ["176"]
    db = CADDatabase(str(tmp_path / "binding.sqlite"))
    db.configure_context(workspace_id="test", drawing_name="cover", thread_id="test", conversation_id="test")
    for handle, row in records.items():
        db.upsert_entity(handle, row["type"][4:], row["type"], layer=row["layer"], geometry=row["geometry"])
    result = bind_all_dimensions(db)["data"]
    (row,) = result["bindings"]
    assert row["dimension_handle"] == "1B7" and row["best_target"]["handle"] == "176"
    assert row["status"] == ("ambiguous" if condition == "as_scanned" else "bound")
    if condition == "as_scanned":
        for scan in delta["scans"].values():
            assert not scan["full_result_equal"] and scan["ranked_candidates_equal"]
            assert scan["mismatch"] == "1B7" and scan["top_candidate"] == "176"
            assert scan["endpoint_error_sum_mm"] == 6 and not scan["associated"]
            assert scan["differences_before_after"]["status"] == ["bound", row["status"]]
            assert scan["differences_before_after"]["warnings"] == [[], row["warnings"]]


@pytest.mark.parametrize("name", ["drawing-binding-09", "drawing-binding"])
def test_binding_benchmark_agrees_on_complete_results_for_the_assembly(name):
    data = report(name)
    assert data["entities"] == report("installed-example")["model_entities"]
    case = data["cases"]["drawing"]
    old, new = case["baseline"], case["current"]
    assert case["full_result_equal"] and old["result_sha256"] == new["result_sha256"]
    assert data["operation"] == "bind_dimension_to_geometry" and data["dimension_handle"] == "1EA"
    assert data["measurement"].startswith(data["operation"] + " ")
    assert data["dimensions"] == 4 and case["target_handle"] == "96" and case["status_counts"] == {"bound": 1}
    assert case["input_sha256"] == report("drawing-binding-change")["scans"][name]["fixture_sha256"]
    for arm in (old, new):
        assert len(arm["samples_ms"]) == data["samples"] >= 3
        assert median(arm["samples_ms"]) == pytest.approx(arm["median_ms"])
    assert case["speedup"] == round(old["median_ms"] / new["median_ms"], 3)


def test_saved_bore_label_examples_follow_the_rejected_conflict():
    labels = report("cover-label")
    dwg = report("native-dwg")
    assert labels["source_sha256"] == dwg["cover"]["sha256"]["orbit-10.dwg"]
    conflict = labels["conflict"]
    assert conflict["receipt"] == "rollback_requested"
    assert conflict["issue"] == {
        "issue_type": "dimension_value_mismatch",
        "severity": "high",
        "handles": [labels["dimension_handle"], labels["bore_handle"]],
        "expected": 42.0,
        "actual": 40.0,
    }
    stages = labels["observations"]
    restored = conflict["native_readback_after_undo"]
    assert restored == {k: stages["original"][k] for k in restored}
    assert stages["cleared"]["text_position"] == stages["original"]["text_position"]
    assert stages["reference"]["text_position"] != stages["cleared"]["text_position"]
    for stage, expected in (("original", ""), ("literal", "40 ±0.1"), ("reference", "REF <>"), ("cleared", "")):
        sample = stages[stage]
        assert sample["text_override"] == expected
        assert sample["measurement_mm"] == sample["bore_diameter_mm"] == 40
        assert sample["plotted_diameter_mm_at_2_to_1"] == pytest.approx(80, abs=0.1)


def test_summary_retains_failure_history_and_rejects_a_later_failure():
    index = report("autocad-capabilities")
    workflow, dimensions = report("autocad"), report("dimension-edits")
    catalog = {entry["tool"] for report_data in (workflow, dimensions) for entry in report_data["timeline"]}
    case = {"calls": 2, "tools": ["create_new_drawing"], "refusals": ["close_drawing"]}
    initial = {"version": index["version"], "setup": [], "cases": {"first": {**case, "passed": False}}}
    retry = {**initial, "cases": {"first": {**case, "passed": True}}}
    summary = summarize(catalog, index["version"], [initial, retry], dimensions, workflow)
    assert summary["attempts"][0]["failed"] == ["first"]
    assert summary["attempts"][1]["repeated"] == ["first"]
    retry_read = {"tool": "get_entity_properties", "is_error": True}
    transient = {**workflow, "timeline": [retry_read, {**retry_read, "is_error": False}]}
    summary = summarize(catalog, index["version"], [retry], dimensions, transient)
    assert summary["additional"]["design_workflow"]["refusals"] == []
    retry_read["expected_error"] = True
    summary = summarize(catalog, index["version"], [retry], dimensions, transient)
    assert summary["additional"]["design_workflow"]["refusals"] == ["get_entity_properties"]
    with pytest.raises(ValueError, match="failing cases"):
        summarize(catalog, index["version"], [retry, initial], dimensions, workflow)
    with pytest.raises(ValueError, match="Unknown tool"):
        summarize(catalog - {"close_drawing"}, index["version"], [retry], dimensions, workflow)
    small = {**case, "passed": True, "report_sha256": "a" * 64}
    large = {**small, "report_sha256": "b" * 64}
    runs = [{**initial, "cases": {"files_view": entry}} for entry in (large, small)]
    merged = summarize(catalog, index["version"], runs, dimensions, workflow)
    assert merged["cases"]["files_view"]["report_sha256"] == small["report_sha256"]
    small["report_sha256"] = "C:/private/user"
    with pytest.raises(ValueError, match="Invalid report digest"):
        summarize(catalog, index["version"], runs, dimensions, workflow)
