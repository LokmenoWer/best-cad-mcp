"""Opt-in AutoCAD integration regression using an isolated temporary DWG."""
import os
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from src.cad_controller import get_controller
from src.cad_database import CADDatabase
from src.cad_tools import dimension_tools, query_tools
from src.cad_understanding import view_grounding
from src.cad_understanding.constraints import extract_dimension_constraints
from src.cad_understanding.dimension_binding import (
    bind_dimension_to_geometry_data,
    extract_dimension_geometry,
)
from src.cad_understanding.validators import validate_geometry
from src.document_scope import document_scope


pytestmark = pytest.mark.autocad_com


def _created_handle(result: str) -> str:
    match = re.search(r"handle:\s*([0-9A-F]+)", result)
    assert match, result
    return match.group(1)


@document_scope()
def test_isolated_native_dimension_lineweight_table_mleader_and_a4_pdf(tmp_path, image_workspace):
    if os.environ.get("CAD_MCP_RUN_LIVE") != "1":
        pytest.skip("Set CAD_MCP_RUN_LIVE=1 to run this isolated AutoCAD integration test")
    controller = get_controller()
    dimension_tools.ctrl = controller
    if not controller.connect():
        pytest.skip("AutoCAD COM is not running in /Automation mode")
    assert controller.list_open_documents().get("count") == 0, "Use an empty AutoCAD session."
    drawing_path = tmp_path / "native-回归.dwg"
    try:
        created_result = controller.create_drawing()
        assert created_result.get("success"), created_result

        # AutoCAD 2020 reports an unsaved document Path as its startup folder.
        # That directory must not become the shared drawing identity.
        unsaved_info = controller.get_document_info()
        assert unsaved_info["full_name"] == ""
        assert unsaved_info["unsaved_drawing_id"] == created_result["unsaved_drawing_id"]
        unsaved_db = CADDatabase(str(tmp_path / "unsaved.db"))
        unsaved_db.configure_context(
            workspace_root=str(tmp_path), conversation_id="live", thread_id="unsaved",
        )
        with patch.object(query_tools, "ctrl", controller), patch.object(query_tools, "db", unsaved_db):
            query_tools._sync_db_active_drawing()
            assert unsaved_db.get_context().drawing_path == ""
            unsaved_validation = validate_geometry(
                checks=["duplicate_entities"], database=unsaved_db,
                active_document=unsaved_info,
            )
            assert unsaved_validation["ok"] is True, unsaved_validation

        saved = controller.save_drawing(str(drawing_path))
        assert saved["success"], saved
        source_style = controller.get_document_info()["active_dim_style"]
        style = controller.copy_dim_style(source_style, "MCP_TEST_1TO2", linear_scale_factor=2.0)
        assert style["success"], style
        activated = controller.set_current_dim_style("MCP_TEST_1TO2", linear_scale_factor=2.0)
        assert activated["success"], activated

        # Real 1:2 drawing: native Measurement must remain the design value and
        # definition points must select the target instead of a nearby line.
        line_handles = {}
        dimension_handles = {}
        for index, length in enumerate((122.0, 40.0, 25.0, 125.0)):
            y = index * 30.0
            line = controller.add_line(0, y, length, y)
            line_handles[length] = str(line.Handle)
            controller.add_line(0, y + 10, length + 20, y + 10)
            dimension_text = dimension_tools.add_linear_dimension(
                0, y, length, y, length / 2, y + 8,
            )
            assert dimension_text.startswith("OK:"), dimension_text
            dimension_handle = _created_handle(dimension_text)
            dimension_handles[length] = dimension_handle
            native = controller.get_dimension_properties(dimension_handle)
            assert native["measurement"] == pytest.approx(length * 2.0)
            assert native["linear_scale_factor"] == pytest.approx(2.0)
            assert native["style_name"] == "MCP_TEST_1TO2"

        # Concentric hole/hub regression, including a repeated-hole override.
        activated = controller.set_current_dim_style(source_style, linear_scale_factor=1.0)
        assert activated["success"], activated
        hole = controller.add_circle(220, 145, 18.5)
        controller.add_circle(220, 145, 19.2)
        diameter_text = dimension_tools.add_diametric_dimension(201.5, 145, 238.5, 145, 5)
        assert diameter_text.startswith("OK:"), diameter_text
        diameter_handle = _created_handle(diameter_text)
        override = dimension_tools.set_dimension_text_override(diameter_handle, "4×%%c37")
        assert override.startswith("OK:"), override
        diameter_native = controller.get_dimension_properties(diameter_handle)
        assert diameter_native["measurement"] == pytest.approx(37.0)
        assert diameter_native["text_override"] == "4×%%c37"

        line_handle = line_handles[25.0]
        lineweight = controller.set_entity_properties(line_handle, lineweight=50)
        assert lineweight["success"], lineweight
        assert lineweight["native_readback"]["lineweight"] == 50
        assert lineweight["native_readback"]["lineweight_mode"] == "explicit"
        layer = controller.create_layer("MCP_OUTLINE_50", lineweight=50)
        assert layer["success"], layer
        bylayer_line = controller.add_line(160, 20, 180, 20)
        bylayer = controller.set_entity_properties(
            str(bylayer_line.Handle), layer="MCP_OUTLINE_50", lineweight=-1,
        )
        assert bylayer["success"], bylayer
        bylayer_properties = controller.get_entity_properties(str(bylayer_line.Handle))
        assert bylayer_properties["lineweight_mode"] == "ByLayer"
        assert bylayer_properties["effective_lineweight"] == 50

        table = controller.add_table((80, 40, 0), 2, 2, 6, 30)
        note = controller.add_mtext("技术要求", 90, 38, width=20, height=2.5)
        assert getattr(note, "Handle", None), note
        formatted = controller.format_table(
            str(table.Handle), row_heights=[6, 6], title_text_height=2.5,
            header_text_height=2.5, data_text_height=2.5,
            auto_row_height=False, minimum_row_height=6,
            cell_margin_vertical=0.0, check_collisions=True,
        )
        assert formatted["success"], formatted
        assert formatted["actual_row_heights"] == pytest.approx([6, 6])
        assert formatted["actual_text_heights"] == pytest.approx({"title": 2.5, "header": 2.5})
        assert formatted["skipped_text_heights"] == ["data"]
        assert any("absent row types: data" in warning for warning in formatted["layout_warnings"])
        assert formatted["bbox"] is not None
        assert "technical_requirements" in {item["role"] for item in formatted["collisions"]}

        leader = controller.add_mleader(
            "序号1", [(30, 0, 0), (40, 20, 0)],
            text_height=2.5, landing_length=4,
        )
        assert getattr(leader, "Handle", None), leader
        assert leader.TextHeight == pytest.approx(2.5)
        assert leader.DoglegLength == pytest.approx(4.0)
        leader_bbox = controller.get_bounding_box(str(leader.Handle))
        assert leader_bbox["success"], leader_bbox

        saved = controller.save_drawing()
        assert saved["success"], saved
        listed = controller.list_open_documents()
        matching = [item for item in listed["documents"] if item["full_name"] == str(drawing_path).lower()]
        assert len(matching) == 1 and matching[0]["active"] is True, listed
        lock = controller.get_drawing_lock_status(str(drawing_path))
        assert lock["open_in_autocad"] is True
        assert lock["can_replace"] is False

        db = CADDatabase(str(tmp_path / "native.db"))
        db.configure_context(workspace_root=str(tmp_path), conversation_id="live", thread_id="live")
        db.activate_drawing(drawing_path.name, str(drawing_path))
        scanned = controller.scan_model_space(detail_level="minimal", capture_visual_geometry=True)
        records = [query_tools._scan_entity_record(item) for item in scanned["entities"]]
        db.upsert_entities_batch([item for item in records if item], derive_topology=True)
        dimension_row = db.get_entity(dimension_handles[25.0])
        extracted = extract_dimension_geometry(dimension_row)
        assert extracted["measurement"] == pytest.approx(50.0)
        assert extracted["raw_geometry"]["measurement"] == pytest.approx(50.0)
        assert extracted["raw_properties"]["style_name"] == "MCP_TEST_1TO2"
        assert db.get_entity(line_handle)["lineweight"] == 50

        for length, dimension_handle in dimension_handles.items():
            binding = bind_dimension_to_geometry_data(dimension_handle, database=db)
            assert binding["status"] == "bound", binding
            assert binding["best_target"]["handle"] == line_handles[length], binding
            assert binding["best_target"]["actual"] == pytest.approx(length * 2.0)
        diameter_binding = bind_dimension_to_geometry_data(diameter_handle, database=db)
        assert diameter_binding["status"] == "bound", diameter_binding
        assert diameter_binding["best_target"]["handle"] == str(hole.Handle), diameter_binding
        assert diameter_binding["text_value"] == pytest.approx(37.0)

        constraints = extract_dimension_constraints(database=db)
        assert len(constraints["data"]["constraints"]) == 5
        assert all(item["status"] == "satisfied" for item in constraints["data"]["constraints"])

        scoped_validation = validate_geometry(
            checks=["duplicate_entities"], database=db,
            active_document=controller.get_document_info(),
        )
        assert scoped_validation["ok"] is True, scoped_validation

        # A4 landscape sheet and an ASCII title marker for reliable PDF text extraction.
        border = controller.add_polyline(
            [0, 0, 297, 0, 297, 210, 0, 210], closed=True,
        )
        assert getattr(border, "Handle", None), border
        title_style = controller.create_text_style("MCP_PDF_ARIAL", font="Arial")
        assert title_style["success"], title_style
        active_title_style = controller.set_current_text_style("MCP_PDF_ARIAL")
        assert active_title_style["success"], active_title_style
        title = controller.add_text("TITLE_BLOCK_COMPLETE", 215, 10, height=2.5)
        assert getattr(title, "Handle", None), title
        regenerated = controller.regen("all")
        assert regenerated["success"], regenerated

        fit_pdf = tmp_path / "native-a4-fit.pdf"
        exported = controller.export_drawing(
            str(fit_pdf), "PDF", paper_size="A4", fit_to_extents=True,
            center_plot=True, landscape=True, required_text=["TITLE_BLOCK_COMPLETE"],
        )
        assert exported["success"], exported
        assert exported["validation"]["ok"], exported
        assert exported["validation"]["page_size_mm"] == pytest.approx([297, 210], abs=0.15)

        fixed_pdf = tmp_path / "native-a4-window.pdf"
        fixed = controller.export_drawing(
            str(fixed_pdf), "PDF", paper_size="A4", landscape=True,
            plot_window=[0, 0, 297, 210], custom_scale=1, center_plot=False,
            fit_to_extents=False, required_text=["TITLE_BLOCK_COMPLETE"],
        )
        assert fixed["success"], fixed
        assert fixed["validation"]["ok"], fixed
        assert fixed["validation"]["page_size_mm"] == pytest.approx([297, 210], abs=0.15)
        plot = fixed["validation"]["plot_configuration"]
        assert plot["plottype"] == 4
        assert plot["usestandardscale"] is False
        assert plot["centerplot"] is True
        assert plot["custom_scale"] == pytest.approx(1.0)
        assert plot["plot_window"] == pytest.approx([0, 0, 297, 210])

        # Border/title were added after the first scan; refresh CAD memory before
        # deriving pixel/world mappings from entity extents.
        scanned = controller.scan_model_space(detail_level="minimal", capture_visual_geometry=True)
        records = [query_tools._scan_entity_record(item) for item in scanned["entities"]]
        db.upsert_entities_batch([item for item in records if item], derive_topology=True)
        visual = view_grounding.export_view_image_with_mapping(
            filepath=str(tmp_path / "native-view.wmf"), include_overlay=True, database=db,
        )
        snapshot = visual["data"]["snapshot"]
        assert set(snapshot["stages"]) == {"cad_export", "rasterization", "overlay", "mapping"}
        assert snapshot["pillow"]["available"] is True
        if visual["ok"] and snapshot["status"] == "ready":
            assert snapshot["visual_evidence_generated"] is True
            assert Path(snapshot["vlm_image_path"]).is_file()
            from PIL import Image

            # The right-hand hole point is drawn in the clean WMF/PNG. Its
            # predicted pixel must land on real ink, not on a shifted overlay.
            pixel = view_grounding.apply_matrix_2d(
                snapshot["world_to_pixel"], 238.5, 145.0,
            )
            with Image.open(snapshot["vlm_image_path"]).convert("L") as image:
                x, y = int(round(pixel[0])), int(round(pixel[1]))
                radius = 10
                patch_box = (
                    max(0, x - radius), max(0, y - radius),
                    min(image.width, x + radius + 1), min(image.height, y + radius + 1),
                )
                assert patch_box[0] < patch_box[2] and patch_box[1] < patch_box[3], pixel
                assert image.crop(patch_box).getextrema()[0] < 160, {
                    "world_point": [238.5, 145.0], "pixel": pixel,
                    "mapping_view_source": snapshot["mapping_view_source"],
                }
        else:
            assert snapshot["visual_evidence_generated"] is False
            assert snapshot["vlm_ready"] is False
    finally:
        if drawing_path.exists():
            closed = controller.close_drawing(save=False, filepath=str(drawing_path))
            assert closed["success"] and closed["close_verified"], closed
