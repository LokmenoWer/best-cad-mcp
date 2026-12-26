"""Strict catalog failures are diagnostics. Printable page validation remains mandatory."""

import asyncio
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from mcp import Client
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject
import pytest

from src import cad_export, server
from src.cad_controller import CADController
from src.cad_tools.pdf_validation import validate_pdf_export


def pdf_bytes(*, duplicate_key=True, clipped=False):
    writer = PdfWriter()
    page = writer.add_blank_page(width=600, height=800)
    contents = DecodedStreamObject()
    contents.set_data(b"-4 32 m 400 700 l S" if clipped else b"20 32 m 400 700 l S")
    page[NameObject("/Contents")] = writer._add_object(contents)
    writer._root_object[NameObject("/PageMode")] = NameObject("/UseOC")
    if duplicate_key:
        writer._root_object[NameObject("/ViewMode")] = NameObject("/UseOutlines")
    stream = BytesIO()
    writer.write(stream)
    # Equal-length replacement preserves xref offsets.
    return stream.getvalue().replace(b"/ViewMode", b"/PageMode")


def test_strict_read_is_optional_and_does_not_mask_clipping(tmp_path):
    path = tmp_path / "plot.pdf"
    path.write_bytes(pdf_bytes(duplicate_key=False))
    valid = validate_pdf_export(path, strict_pdf_check=True)
    assert valid["ok"] and valid["warnings"] == []
    path.write_bytes(pdf_bytes())
    default = validate_pdf_export(path)
    assert default["ok"] and default["warnings"] == []
    checked = validate_pdf_export(path, strict_pdf_check=True)
    assert checked["ok"] and checked["page_count"] == 1
    (warning,) = checked["warnings"]
    assert warning["code"] == "strict_pdf_read_failed"
    assert warning["filename"] == path.name and "/PageMode" in warning["message"]
    path.write_bytes(pdf_bytes(clipped=True))
    clipped = validate_pdf_export(path, strict_pdf_check=True)
    assert not clipped["ok"] and "content_clipped" in clipped["errors"]
    assert clipped["warnings"][0]["code"] == "strict_pdf_read_failed"


def test_generated_layout_names_identify_only_affected_pdf(tmp_path):
    target = tmp_path / "plot.pdf"
    warnings = []
    with cad_export.staging_path(target) as path:
        path.with_name("part-A.pdf").write_bytes(pdf_bytes())
        path.with_name("part-B.pdf").write_bytes(pdf_bytes(duplicate_key=False))
        outputs = cad_export.publish_plot(path, target, "part.dwg", strict_pdf_warnings=warnings)
    assert [Path(output).name for output in outputs] == ["part-A.pdf", "part-B.pdf"]
    assert [w["filename"] for w in warnings] == ["part-A.pdf"]


@pytest.mark.parametrize("tool", ["plot_to_file", "export_pdf"])
def test_pdf_warning_survives_publish_and_mcp_receipt(tmp_path, monkeypatch, tool):
    target = tmp_path / "drawing.pdf"
    data = pdf_bytes()
    plot = Mock(side_effect=lambda path, *_: bool(Path(path).write_bytes(data)))
    variables = {"BACKGROUNDPLOT": 3, "FILEDIA": 1, "CMDDIA": 1}
    layout = SimpleNamespace(ConfigName="original.pc3", CanonicalMediaName="ISO_A4", RefreshPlotDeviceInfo=Mock())
    doc = SimpleNamespace(Name="drawing.dwg", Plot=SimpleNamespace(PlotToFile=plot), ActiveLayout=layout,
                          GetVariable=variables.__getitem__, SetVariable=variables.__setitem__)
    ctrl = object.__new__(CADController)
    ctrl.doc = doc
    ctrl.acad = SimpleNamespace(ActiveDocument=doc)
    ctrl._ensure_connected = lambda: None
    ctrl._wait_quiescent = lambda **_: True
    ctrl._wait_for_export_file = lambda *_: None
    monkeypatch.setattr(server.file_tools, "ctrl", ctrl)
    monkeypatch.setattr(server.advanced_tools, "ctrl", ctrl)

    async def call():
        async with Client(server.mcp, mode="2026-07-28", raise_exceptions=True) as client:
            return await client.call_tool(tool, {"filepath": str(target), "strict_pdf_check": True})

    response = asyncio.run(call())
    assert not response.is_error, response
    assert target.read_bytes() == data
    plot.assert_called_once()
    (warning,) = response.structured_content["warnings"]
    assert warning["filename"] == target.name and "/PageMode" in warning["message"]
    assert "/PageMode" in response.content[0].text
