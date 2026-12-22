import math
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.cad_controller import CADController
from src.cad_database import CADDatabase
from src.cad_understanding.constraints import extract_dimension_constraints
from src.cad_understanding.dimension_binding import (
    bind_dimension_to_geometry_data,
    extract_dimension_geometry,
)
from src.cad_understanding.validators import validate_geometry


PAPER_SIZES_MM = {
    "A4": (210.0, 297.0),
}


def make_db(tmp_path: Path) -> CADDatabase:
    db = CADDatabase(str(tmp_path / "cad.db"))
    db.configure_context(workspace_root=str(tmp_path), conversation_id="conv", thread_id="thread")
    return db


def add_line(db: CADDatabase, handle: str, length: float, y: float = 0.0) -> None:
    db.upsert_entity(
        handle,
        "Line",
        "AcDbLine",
        geometry={"start": [0, y, 0], "end": [length, y, 0], "length": length},
        bbox=(0, y, length, y),
    )


def test_numeric_dimension_handle_is_never_used_as_measurement():
    extracted = extract_dimension_geometry({
        "handle": "353",
        "native_handle": "353",
        "name": "353",
        "type": "AcDbAlignedDimension",
        "layer": "DIM-2026",
        "geometry": {"text_override": "%%c50"},
        "properties": {},
    })

    assert extracted["measurement"] is None
    assert extracted["text_value"] == 50
    assert extracted["text_override"] == "%%c50"


def test_minimal_scan_captures_native_dimension_properties(tmp_path):
    dimension = SimpleNamespace(
        ObjectName="AcDbAlignedDimension",
        Handle="397",
        Layer="DIM",
        Color=256,
        Linetype="ByLayer",
        Measurement=250.0,
        TextOverride="%%c250",
        StyleName="ISO-25-1to2",
        TextPosition=(70.0, 20.0, 0.0),
        XLine1Point=(0.0, 0.0, 0.0),
        XLine2Point=(125.0, 0.0, 0.0),
        DimLinePoint=(62.5, 10.0, 0.0),
        LinearScaleFactor=2.0,
    )
    model_space = MagicMock()
    model_space.Count = 1
    model_space.Item.return_value = dimension
    doc = SimpleNamespace(ModelSpace=model_space)
    acad = SimpleNamespace(Documents=SimpleNamespace(Count=1), ActiveDocument=doc)
    controller = object.__new__(CADController)
    controller.acad = acad
    controller.doc = doc
    controller._ensure_connected = lambda: None

    with patch("src.cad_controller.win32com.client.Dispatch", return_value=dimension):
        result = controller.scan_model_space(detail_level="minimal", include_bounding_boxes=False)

    item = result["entities"][0]
    assert item["measurement"] == 250.0
    assert item["text_override"] == "%%c250"
    assert item["style_name"] == "ISO-25-1to2"
    assert item["text_position"] == [70.0, 20.0, 0.0]
    assert item["extension_line_1_point"] == [0.0, 0.0, 0.0]
    assert item["extension_line_2_point"] == [125.0, 0.0, 0.0]
    assert item["linear_scale_factor"] == 2.0
    assert item["properties"]["measurement"] == 250.0


def test_association_and_definition_points_override_value_only_mismatch(tmp_path):
    db = make_db(tmp_path)
    for handle, radius in (("HOLE", 18.5), ("HUB", 19.2)):
        db.upsert_entity(
            handle,
            "Circle",
            "AcDbCircle",
            geometry={"center": [0, 0, 0], "radius": radius},
            bbox=(-radius, -radius, radius, radius),
        )
    db.upsert_entity(
        "D37",
        "DiametricDimension",
        "AcDbDiametricDimension",
        geometry={
            "measurement": 37.0,
            "center": [0, 0, 0],
            "chord_point": [18.5, 0, 0],
            "associated_handles": ["HOLE"],
        },
        bbox=(-20, -20, 20, 20),
    )

    binding = bind_dimension_to_geometry_data("D37", database=db)

    assert binding["status"] == "bound"
    assert binding["best_target"]["handle"] == "HOLE"
    assert binding["best_target"]["actual"] == 37.0


@pytest.mark.parametrize(
    ("drawing_length", "displayed_measurement"),
    [(122.0, 244.0), (40.0, 80.0), (25.0, 50.0), (125.0, 250.0)],
)
def test_one_to_two_dimensions_compare_design_values_without_false_violations(
    tmp_path, drawing_length, displayed_measurement
):
    db = make_db(tmp_path)
    add_line(db, "TARGET", drawing_length)
    add_line(db, "DISTRACTOR", drawing_length + 20.0, y=30.0)
    db.upsert_entity(
        "DIM",
        "AlignedDimension",
        "AcDbAlignedDimension",
        geometry={
            "measurement": displayed_measurement,
            "linear_scale_factor": 2.0,
            "style_name": "ISO-1to2",
            "extension_line_1_point": [0, 0, 0],
            "extension_line_2_point": [drawing_length, 0, 0],
            "text_position": [drawing_length / 2.0, 5, 0],
        },
        bbox=(0, 0, drawing_length, 5),
    )

    binding = bind_dimension_to_geometry_data("DIM", database=db)
    extracted = extract_dimension_constraints(database=db)
    constraint = extracted["data"]["constraints"][0]

    assert binding["status"] == "bound"
    assert binding["best_target"]["handle"] == "TARGET"
    assert binding["best_target"]["actual"] == displayed_measurement
    assert binding["best_target"]["drawing_actual"] == drawing_length
    assert constraint["status"] == "satisfied"


def test_missing_measurement_without_association_or_definition_points_is_unbound(tmp_path):
    db = make_db(tmp_path)
    add_line(db, "L1", 25.0)
    db.upsert_entity(
        "353",
        "AlignedDimension",
        "AcDbAlignedDimension",
        geometry={},
        bbox=(0, 0, 25, 5),
    )

    binding = bind_dimension_to_geometry_data("353", database=db)
    extracted = extract_dimension_constraints(database=db)

    assert binding["measurement"] is None
    assert binding["status"] in {"unbound", "ambiguous"}
    assert extracted["data"]["constraints"][0]["status"] == "unknown"


def test_repeated_hole_dimension_text_uses_value_not_quantity():
    extracted = extract_dimension_geometry({
        "handle": "D37",
        "type": "AcDbDiametricDimension",
        "geometry": {"measurement": 37.0, "text_override": "4×%%c37"},
        "properties": {},
    })

    assert extracted["text_value"] == 37.0
    assert extracted["measurement"] == 37.0


def test_unsaved_drawings_do_not_use_workspace_directory_as_drawing_identity(tmp_path):
    from src.cad_tools import file_tools, query_tools

    db = make_db(tmp_path)
    info = {"name": "Drawing1.dwg", "full_name": "", "path": str(tmp_path)}
    with patch.object(query_tools, "ctrl") as ctrl, patch.object(query_tools, "db", db), \
         patch.object(file_tools, "db", db):
        ctrl.get_document_info.return_value = info
        query_tools._sync_db_active_drawing()
        assert db.get_context().drawing_path == ""
        file_tools._sync_db_drawing_from_info(info)
        assert db.get_context().drawing_path == ""
        first_id = db.get_context().drawing_id
        validated = validate_geometry(
            checks=["duplicate_entities"], database=db, active_document=info,
        )
        db.activate_drawing("Drawing2.dwg", "")

    assert validated["ok"] is True
    assert db.get_context().drawing_path == ""
    assert db.get_context().drawing_id != first_id


def test_validation_rejects_active_document_that_differs_from_scanned_path(tmp_path):
    db = make_db(tmp_path)
    scanned = tmp_path / "one" / "same.dwg"
    active = tmp_path / "two" / "same.dwg"
    db.activate_drawing("same.dwg", str(scanned))
    add_line(db, "CURRENT", 10.0)
    db.activate_drawing("same.dwg", str(active))
    add_line(db, "OTHER", 10.0)
    db.activate_drawing("same.dwg", str(scanned))

    mismatch = validate_geometry(
        checks=["duplicate_entities"],
        database=db,
        active_document={"name": "same.dwg", "full_name": str(active)},
    )
    matched = validate_geometry(
        checks=["duplicate_entities"],
        database=db,
        active_document={"name": "same.dwg", "full_name": str(scanned)},
    )

    assert mismatch["ok"] is False
    assert mismatch["data"]["error_code"] == "drawing_scope_mismatch"
    assert mismatch["data"]["scope"]["scanned_path"] == str(scanned).lower()
    assert matched["ok"] is True
    assert matched["data"]["validation_report"]["issues"] == []
    assert [row["handle"] for row in db.query_entities()] == ["CURRENT"]


def _write_pdf(path: Path, width_pt: float, height_pt: float, stream: str) -> None:
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width_pt} {height_pt}] "
            "/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>"
        ).encode("ascii"),
        f"<< /Length {len(stream.encode('latin-1'))} >>\nstream\n{stream}\nendstream".encode("latin-1"),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    data = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(data))
        data.extend(f"{index} 0 obj\n".encode("ascii"))
        data.extend(obj)
        data.extend(b"\nendobj\n")
    xref = len(data)
    data.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    data.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        data.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    data.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n".encode("ascii")
    )
    path.write_bytes(data)


def test_a4_pdf_validation_accepts_complete_page_and_rejects_clipping(tmp_path):
    from src.cad_tools.pdf_validation import validate_pdf_export

    valid = tmp_path / "valid.pdf"
    clipped = tmp_path / "clipped.pdf"
    a4_width, a4_height = 297 / 25.4 * 72, 210 / 25.4 * 72
    frame = (
        f"20 20 m {a4_width - 20} 20 l {a4_width - 20} {a4_height - 20} l "
        f"20 {a4_height - 20} l h S\n"
        f"BT /F1 12 Tf {a4_width - 160} 35 Td (TITLE BLOCK) Tj ET"
    )
    _write_pdf(valid, a4_width, a4_height, frame)
    _write_pdf(clipped, a4_width, a4_height, f"-5 -5 m {a4_width + 5} {a4_height + 5} l S")

    valid_result = validate_pdf_export(
        valid, paper_size="A4", landscape=True, required_text=["TITLE BLOCK"]
    )
    clipped_result = validate_pdf_export(clipped, paper_size="A4", landscape=True)

    assert valid_result["ok"] is True
    assert math.isclose(valid_result["page_size_mm"][0], 297, abs_tol=0.05)
    assert math.isclose(valid_result["page_size_mm"][1], 210, abs_tol=0.05)
    assert valid_result["required_text_found"] == ["TITLE BLOCK"]
    assert clipped_result["ok"] is False
    assert "content_clipped" in clipped_result["errors"]


def test_pdf_layout_capture_restores_custom_scale_ratio_and_window():
    layout = MagicMock()
    layout.CanonicalMediaName = "ISO_A4"
    layout.PlotType = 1
    layout.CenterPlot = True
    layout.UseStandardScale = False
    layout.StandardScale = 0
    layout.PlotRotation = 1
    layout.GetCustomScale.return_value = (2.0, 1.0)
    layout.GetWindowToPlot.return_value = ((5.0, 6.0), (105.0, 206.0))

    previous = CADController._capture_pdf_layout(layout)
    CADController._restore_pdf_layout(layout, previous)

    assert previous["CustomScaleRatio"] == (2.0, 1.0)
    assert previous["PlotWindow"] == [5.0, 6.0, 105.0, 206.0]
    layout.SetCustomScale.assert_called_once_with(2.0, 1.0)
    layout.SetWindowToPlot.assert_called_once()


def test_pdf_validation_failure_is_not_reported_as_export_success(tmp_path):
    from src.cad_controller import CADController

    doc = MagicMock()
    doc.ActiveLayout = MagicMock()
    doc.GetVariable.return_value = 0

    def plot(path, *_args):
        _write_pdf(Path(path), 842, 595, "-5 -5 m 847 600 l S")
        return True

    doc.Plot.PlotToFile.side_effect = plot
    controller = object.__new__(CADController)
    controller.doc = doc
    controller.acad = SimpleNamespace(
        Documents=SimpleNamespace(Count=1), ActiveDocument=doc
    )
    controller._ensure_connected = lambda: None
    controller._wait_quiescent = lambda **_kwargs: True
    target = tmp_path / "out.pdf"
    target.write_bytes(b"previous PDF")
    result = controller.export_drawing(str(target), "PDF")

    assert result["success"] is False
    assert "content_clipped" in result["message"]
    assert result["validation"]["ok"] is False
    assert doc.Plot.PlotToFile.call_count == 1
    assert target.read_bytes() == b"previous PDF"


def test_extension_points_refuse_longer_centerline_without_native_association(tmp_path):
    """The Ø116 cover spans two points of the rim, with a 122 mm centreline through it."""
    db = make_db(tmp_path)
    add_line(db, "AXIS", 122.0)
    db.upsert_entity(
        "SPAN", "AlignedDimension", "AcDbAlignedDimension",
        geometry={"measurement": 116, "extension_line_1_point": [3, 0, 0], "extension_line_2_point": [119, 0, 0]},
        bbox=(3, -67, 119, 0),
    )
    binding = bind_dimension_to_geometry_data("SPAN", database=db)
    assert binding["status"] == "ambiguous"
    assert binding["best_target"]["handle"] == "AXIS"
    assert "extension points" in binding["warnings"][0]
    constraint = extract_dimension_constraints(database=db)["data"]["constraints"][0]
    assert constraint["status"] == "unknown"
    assert constraint["actual"] is None
