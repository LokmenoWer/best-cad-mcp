"""Synthetic drawing views for offline tests."""
from pathlib import Path
import struct
import types

import pytest


def install_view_export(monkeypatch, size=(1024, 768), *, convert=True):
    """Stub the CAD producer, never the checks that publish and read its output."""
    from src.cad_tools import file_tools, view_tools
    from src.cad_understanding import view_grounding
    from src.operation_result import OperationText

    ctrl = types.SimpleNamespace(has_document=True)
    camera = dict(center=[50, 50, 0], width=110, height=110, direction=[0, 0, 1])
    monkeypatch.setattr(file_tools, "ctrl", ctrl)
    monkeypatch.setattr(view_tools, "ctrl", ctrl)
    monkeypatch.setattr(file_tools, "get_document_info", lambda: '{"active_space":1}')
    monkeypatch.setattr(view_tools, "get_current_view", lambda: camera)

    def raster(path):
        image = pytest.importorskip("PIL.Image")
        image.new("RGB", size, "white").save(path)
        return path

    def export(filename):
        path = Path(filename)
        assert not path.exists()
        if path.suffix.lower() == ".wmf":
            path.write_bytes(struct.pack("<I H h h h h H I H", 0x9AC6CDD7, 0, 0, 0, *size, 96, 0, 0))
        else:
            raster(path)
        return OperationText("OK")

    monkeypatch.setattr(file_tools, "export_view_image", export)
    monkeypatch.setattr(
        view_grounding, "_convert_wmf_to_png", lambda path: raster(path.with_suffix(".png")) if convert else None
    )
    return camera
