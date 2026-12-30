"""Camera, drawing-space and visibility checks without AutoCAD or a renderer."""

import json
import math
import struct
import sys
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.cad_database import CADDatabase
from src.cad_tools import file_tools, view_tools
from src.cad_understanding import view_grounding as view
from src.cad_understanding.semantic_graph import detect_semantic_objects
from src.operation_result import OperationText

pytestmark = pytest.mark.usefixtures("image_workspace")


def _blank_png(width, height):
    """Generate a valid one-bit raster, including in the base installation."""

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 1, 0, 0, 0, 0)
    scanlines = bytes((1 + (width + 7) // 8) * height)
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(scanlines)) + chunk(b"IEND", b"")
    )


@pytest.fixture
def scene(monkeypatch, tmp_path):
    db = CADDatabase(str(tmp_path / "view.db"))
    db.configure_context(workspace_root=str(tmp_path), drawing_name="view.dwg")
    camera = dict(center=[0, 0, 0], width=100, height=100, direction=[0, 0, 1], twist=0)
    ctrl = SimpleNamespace(has_document=True, get_active_space=Mock(return_value={"active_space": 1}))
    source = SimpleNamespace(db=db, camera=camera, ctrl=ctrl, payload=_blank_png(1000, 1000))

    def write(path):
        Path(path).write_bytes(source.payload)
        return OperationText("OK")

    def export(name="shot.png", **options):
        return view.export_view_image_with_mapping(
            str(tmp_path / name), database=db, include_overlay=False, overlay_granularity="all", **options
        )

    source.export = export
    monkeypatch.setattr(file_tools, "ctrl", ctrl)
    monkeypatch.setattr(view_tools, "ctrl", ctrl)
    monkeypatch.setattr(file_tools, "get_document_info", lambda: '{"name": "view.dwg"}')
    monkeypatch.setattr(view_tools, "get_current_view", lambda: json.dumps(camera))
    monkeypatch.setattr(file_tools, "export_view_image", Mock(side_effect=write))
    monkeypatch.setattr(view, "_try_convert_wmf_to_raster", lambda path: None)
    return source


def _profile(db, handle, coords, closed=True):
    xs, ys = zip(*coords)
    db.upsert_entity(
        handle,
        "Polyline",
        "AcDbPolyline",
        geometry={"vertices": [[x, y, 0] for x, y in coords], "closed": closed},
        bbox=(min(xs), min(ys), max(xs), max(ys)),
        topology_detail="full",
    )


def test_rotated_empty_view_does_not_reintroduce_offscreen_geometry(scene):
    scene.camera["twist"] = -math.pi / 4
    _profile(scene.db, "A1", [(64, 64), (66, 64), (66, 66), (64, 66)])
    assert detect_semantic_objects("mechanical", database=scene.db)["ok"]
    # The axis-aligned world extent includes the square, while its projection
    # starts at x=1405, outside the 1000-pixel viewport.
    snapshot = scene.export()["data"]["snapshot"]
    assert snapshot["mapping_view_source"] == "current_autocad_view"
    assert snapshot["visible_handles"] == [] and snapshot["entity_screen_bboxes"] == {}
    for kind in ("overlay_items", "entity_overlay_items", "primitive_overlay_items", "semantic_overlay_items"):
        assert snapshot[kind] == []
    lookup = view.ground_vlm_region(snapshot["snapshot_id"], [0, 0, 1000, 1000], database=scene.db)
    assert lookup["ok"] and not lookup["data"]["shape_candidates"]
    scene.camera["center"] = [65, 65, 0]
    visible = scene.export("other.png")["data"]["snapshot"]
    assert visible["visible_handles"] == ["A1"]
    assert {item["primitive_key"] for item in visible["primitive_overlay_items"]} == {
        "p0",
        "p1",
        "p2",
        "p3",
        "e0",
        "e1",
        "e2",
        "e3",
    }
    assert visible["semantic_overlay_items"][0]["handles"] == ["A1"]


def test_visible_parent_does_not_include_an_offscreen_segment_or_letterbox(scene):
    scene.camera.update(twist=-math.pi / 4, height=50)
    _profile(scene.db, "B2", [(0, 0), (-30, 30), (-31, 30)], closed=False)
    # The second segment projects into the top image margin, outside the camera.
    snapshot = scene.export()["data"]["snapshot"]
    assert snapshot["content_bbox"] == pytest.approx([0, 250, 1000, 750])
    assert snapshot["visible_handles"] == ["B2"]
    assert {item["primitive_key"] for item in snapshot["primitive_overlay_items"]} == {"e0", "p0"}


@pytest.mark.parametrize("no_pillow", [True, False])
def test_real_1600_by_1000_image_controls_scale_even_for_a_square_drawing(scene, monkeypatch, no_pillow):
    if no_pillow:
        monkeypatch.setitem(sys.modules, "PIL", None)
    scene.payload = _blank_png(1600, 1000)
    scene.camera.update(width=160)
    _profile(scene.db, "A1", [(0, 0), (40, 0), (40, 40), (0, 40)])
    snapshot = scene.export()["data"]["snapshot"]
    assert snapshot["space"] == "model"
    assert snapshot["image"] == {"width": 1600, "height": 1000}
    assert snapshot["image_size_source"] == "image_file"
    assert snapshot["entity_screen_bboxes"]["A1"] == pytest.approx([800, 100, 1200, 500])
    assert snapshot["transform_confidence"] == "normal"
    mapped = view.map_pixel_to_world(snapshot["snapshot_id"], 800, 500, database=scene.db)
    assert mapped["data"]["world"] == pytest.approx([0, 0, 0])


@pytest.mark.parametrize(
    "end, expected_source",
    [((20, 0), "default_fallback"), ((0, 20), "default_fallback"), ((20, 10), "estimated_from_scanned_extent")],
)
def test_unreadable_size_never_creates_high_confidence_mapping(scene, end, expected_source):
    scene.payload = b"\x01\x00\x09\x00" + bytes(40)  # Non-placeable WMF has no APM size.
    _profile(scene.db, "A1", [(0, 0), end], closed=False)
    snap = scene.export("sample.wmf")["data"]["snapshot"]
    assert snap["image_size_source"] == expected_source
    assert snap["status"] == "degraded" and snap["transform_confidence"] == "low"
    result = view.map_world_to_pixel(snap["snapshot_id"], 0, 0, database=scene.db)
    assert result["data"]["confidence"] <= 0.45
    assert "estimated_image_size" in result["data"]["limitations"]
    bad = scene.export("corrupt.png")
    assert not bad["ok"] and not bad["data"]["snapshot"]["vlm_ready"]


def test_followed_ucs_projects_its_x_axis_horizontally_and_its_y_axis_up(scene):
    # Recorded by AutoCAD 2020 after following the UCS with axes (4, 3)
    # and (-3, 4). A world-pixel-world round trip alone cannot test the sign.
    scene.camera.update(center=[88, 66, 0], twist=5.639684198386302)
    matrix = scene.export()["data"]["snapshot"]["world_to_pixel"]
    assert view.apply_matrix_2d(matrix, 92, 69) == pytest.approx([550, 500])
    assert view.apply_matrix_2d(matrix, 85, 70) == pytest.approx([500, 450])


@pytest.mark.parametrize("twist, expected", [(0, [400, 450]), (math.pi / 2, [450, 600])])
def test_bottom_view_reverses_x_about_camera_center_before_twist(scene, twist, expected):
    scene.camera.update(center=[7, 6, 0], direction=[0, 0, -1], twist=twist)
    snap = scene.export()["data"]["snapshot"]
    assert view.apply_matrix_2d(snap["world_to_pixel"], 17, 11) == pytest.approx(expected)
    assert view.apply_matrix_2d(snap["pixel_to_world"], *expected) == pytest.approx([17, 11])
    assert "bottom_view" in snap["limitations"] and snap["transform_confidence"] == "low"


@pytest.mark.parametrize("mspace", [False, True])
def test_layout_refusal_precedes_any_file_write(scene, tmp_path, mspace):
    scene.ctrl.get_active_space.return_value = {"active_space": 0, "mspace": mspace}
    path = tmp_path / "shot.png"
    path.write_bytes(b"prior export")
    result = scene.export()
    assert not result["ok"] and not result["handles"]
    assert result["data"] == {"status": "failed", "space": "paper", "error_code": "paper_space_unsupported"}
    file_tools.export_view_image.assert_not_called()
    assert path.read_bytes() == b"prior export"
    assert not (tmp_path / "shot_mapping.json").exists()


def test_switch_to_layout_during_export_cannot_publish_model_handles(scene, tmp_path):
    scene.ctrl.get_active_space.side_effect = [{"active_space": 1}, {"active_space": 0}]
    result = scene.export()
    assert not result["ok"] and result["data"]["error_code"] == "paper_space_unsupported"
    assert not (tmp_path / "shot_mapping.json").exists()


@pytest.mark.parametrize("camera", [{"success": False, "message": "No drawing"}, {"error": "busy"}, {"width": 0}])
def test_failed_live_view_read_is_not_an_offline_preset(scene, tmp_path, camera):
    scene.camera.update(camera)
    result = scene.export()
    assert not result["ok"] and result["data"]["error_code"] == "live_view_unavailable"
    assert not (tmp_path / "shot_mapping.json").exists()


@pytest.mark.parametrize("active, label", [(0, "paper"), ("paper", "paper"), (1, "model"), ("model", "model")])
def test_legacy_document_space_retains_numeric_zero(scene, monkeypatch, active, label):
    del scene.ctrl.get_active_space
    monkeypatch.setattr(file_tools, "get_document_info", lambda: json.dumps({"active_space": active}))
    context = view.get_current_view_context(image_size=(1000, 1000))
    assert context["space"] == label
    assert ("model_space_unavailable" in context["limitations"]) == (label == "paper")


@pytest.mark.parametrize("failure", [RuntimeError("busy"), {"error": "busy"}, {"active_space": 9}])
def test_unknown_space_is_blocked_before_default_output_creation(scene, tmp_path, monkeypatch, failure):
    monkeypatch.chdir(tmp_path)
    scene.ctrl.get_active_space.side_effect = [failure]
    result = view.export_view_image_with_mapping(database=scene.db)
    assert not result["ok"] and result["data"]["error_code"] == "active_space_unknown"
    file_tools.export_view_image.assert_not_called()
    assert not (tmp_path / "cad_visual_exports").exists()


def test_offline_metadata_preset_still_uses_scanned_extent(scene, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    scene.ctrl.has_document = False
    _profile(scene.db, "A1", [(900, 800), (940, 800), (940, 820), (900, 820)])
    result = view.export_view_image_with_mapping(database=scene.db)
    assert result["ok"]
    snapshot = result["data"]["snapshot"]
    assert snapshot["mapping_view_source"] == "scanned_entity_extent_for_wmf_export"
    assert snapshot["visible_handles"] == ["A1"]
    assert snapshot["confidence"] <= 0.45
    assert {"estimated_image_size", "estimated_view_extent"} <= set(snapshot["limitations"])
    assert not snapshot["overlay_image_path"] and not snapshot["context_json_path"]
    assert not snapshot["clean_image_path"] and not snapshot["visual_evidence_generated"]
    file_tools.export_view_image.assert_not_called()


@pytest.mark.parametrize("tiles", [False, True])
def test_unreadable_raster_cannot_replace_a_prior_mapping_or_overlay(scene, tmp_path, tiles):
    scene.ctrl.has_document = False
    path = tmp_path / "old.png"
    path.write_bytes(b"invalid raster")
    mapping = tmp_path / "old_mapping.json"
    mapping.write_text("prior mapping", encoding="utf-8")
    result = view.export_view_image_with_mapping(str(path), database=scene.db, include_tiles=tiles)
    assert not result["ok"]
    assert mapping.read_text(encoding="utf-8") == "prior mapping"
    assert not list(tmp_path.glob("old_overlay*"))
    assert not list(tmp_path.glob("old_tiles*"))
    snap = result["data"]["snapshot"]
    assert snap["status"] == "failed"
    assert not snap["context_json_path"] and not snap["visual_evidence_generated"]
    assert not view.get_visible_entities_in_view(snap["snapshot_id"], database=scene.db)["ok"]
