"""Let the unit suite import the COM bridge on hosts without pywin32."""

from __future__ import annotations

import os
import sys
import types
from tempfile import TemporaryDirectory

import pytest


# Interface tests intentionally exercise every tool. Production defaults to core;
# profile-specific tests override this variable explicitly.
os.environ.setdefault("CAD_MCP_TOOL_PROFILE", "full")


def _ensure_windows_com_stubs() -> None:
    try:
        import pythoncom  # noqa: F401
        import win32com.client  # noqa: F401
    except ImportError:
        win32com = types.ModuleType("win32com")
        client = types.ModuleType("win32com.client")
        pythoncom = types.ModuleType("pythoncom")
        pythoncom.VT_ARRAY = 0x2000
        pythoncom.VT_R8 = 5
        pythoncom.VT_I2 = 2
        pythoncom.VT_I4 = 3
        pythoncom.VT_BSTR = 8
        pythoncom.VT_VARIANT = 12
        pythoncom.VT_DISPATCH = 9
        client.VARIANT = lambda vt, value: value
        client.Dispatch = lambda obj: obj
        client.GetActiveObject = lambda prog_id: None
        win32com.client = client
        sys.modules["win32com"] = win32com
        sys.modules["win32com.client"] = client
        sys.modules["pythoncom"] = pythoncom


_ensure_windows_com_stubs()


def pytest_configure(config):
    """Give imports a private cache even when the repository has a live CAD workspace."""
    workspace = TemporaryDirectory(prefix="best-cad-tests-", ignore_cleanup_errors=True)
    settings = pytest.MonkeyPatch()
    settings.setenv("CAD_MCP_WORKSPACE_ROOT", workspace.name)
    settings.setenv("CAD_MCP_LOG_PATH", os.path.join(workspace.name, "cad-mcp.log"))
    config.add_cleanup(workspace.cleanup)
    config.add_cleanup(settings.undo)


@pytest.fixture
def cad_cache(tmp_path, monkeypatch):
    """A private, named drawing shared by the offline database and native MCP handlers."""
    from src.cad_database import CADDatabase
    from src.cad_tools import query_tools, utility_tools
    from src.cad_understanding import common

    db = CADDatabase(str(tmp_path / "cad.db"))
    db.activate_drawing("test.dwg", str(tmp_path / "test.dwg"))
    for module in (query_tools, utility_tools):
        monkeypatch.setattr(module, "db", db)
    monkeypatch.setattr(common, "get_database", lambda: db)
    return db


@pytest.fixture
def native_drawing(cad_cache, tmp_path, monkeypatch):
    """Real controller with an in-memory COM document and the same private scan cache."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock, Mock
    from src.cad_controller import CADController
    from src.cad_tools import dimension_tools, drawing_tools, edit_tools, file_tools, query_tools

    ctrl = object.__new__(CADController)
    ctrl._initialized = False
    ctrl.__init__()
    doc = MagicMock(Name="test.dwg", FullName=str(tmp_path / "test.dwg"))
    ctrl.doc = doc
    ctrl.acad = SimpleNamespace(Documents=SimpleNamespace(Count=1), ActiveDocument=doc)
    entities = {}
    doc.ModelSpace.Count = 0
    doc.ModelSpace.ObjectID = 10
    doc.ModelSpace.Item.side_effect = lambda i: list(entities.values())[i]
    doc.HandleToObject.side_effect = lambda handle: entities[handle.upper()]
    writes = []

    def add(handle, kind, layer="0", **properties):
        obj = SimpleNamespace(Handle=handle, Layer=layer, ObjectName=kind, OwnerID=10,
                              Color=256, Linetype="ByLayer", **properties)
        entities[handle] = obj
        doc.ModelSpace.Count = len(entities)

        def scale(pivot, factor):
            writes.append(("scale", handle, list(pivot), factor))
            obj.Center = [a + (b - a) * factor for a, b in zip(pivot, obj.Center)]
            obj.Radius *= factor
            obj.Diameter = obj.Radius * 2

        def move(start, end):
            writes.append(("move", handle, list(start), list(end)))
            for name in ("Center", "StartPoint", "EndPoint"):
                if hasattr(obj, name):
                    setattr(obj, name, [v + b - a for v, a, b in zip(getattr(obj, name), start, end)])

        obj.ScaleEntity, obj.Move = Mock(side_effect=scale), Mock(side_effect=move)
        return obj

    def circle(handle="C1", x=30, y=40, r=5, layer="0"):
        return add(handle, "AcDbCircle", layer, Center=[x, y, 0], Radius=r, Diameter=2*r, Normal=[0, 0, 1])

    def draw_line(a, b):
        from math import dist

        writes.append(("draw_line", list(a), list(b)))
        return add(f"F{len(writes):X}", "AcDbLine", StartPoint=a, EndPoint=b, Length=dist(a, b))

    def draw_circle(center, radius):
        writes.append(("draw_circle", list(center), radius))
        return circle(f"F{len(writes):X}", center[0], center[1], radius)

    doc.ModelSpace.AddLine.side_effect = draw_line
    doc.ModelSpace.AddCircle.side_effect = draw_circle

    for module in (query_tools, file_tools, drawing_tools, edit_tools, dimension_tools):
        monkeypatch.setattr(module, "ctrl", ctrl)
        if hasattr(module, "db"):
            monkeypatch.setattr(module, "db", cad_cache)
    monkeypatch.setattr("src.cad_controller.win32com.client.Dispatch", lambda obj: obj)
    monkeypatch.setattr("src.cad_controller.to_variant_point", lambda *xyz: xyz)
    return SimpleNamespace(ctrl=ctrl, doc=doc, entities=entities, add=add, circle=circle,
                           db=cad_cache, writes=writes)


@pytest.fixture
def image_workspace(tmp_path, monkeypatch):
    """Opt in to legacy absolute paths only for this test's synthetic files."""
    monkeypatch.setenv("CAD_MCP_IMAGE_OUTPUT_ROOTS", str(tmp_path))
    monkeypatch.setenv("CAD_MCP_IMAGE_INPUT_ROOTS", str(tmp_path))


@pytest.fixture
def synthetic_view(monkeypatch, image_workspace):
    from image_fixtures import install_view_export

    return install_view_export(monkeypatch)


@pytest.fixture(autouse=True)
def _isolate_non_live_tests_from_real_autocad(request, monkeypatch):
    """Keep the offline suite deterministic when AutoCAD is actually running."""
    if request.node.get_closest_marker("autocad_com"):
        yield
        return
    from src.cad_controller import get_controller

    controller = get_controller()
    previous = (
        getattr(controller, "acad", None),
        getattr(controller, "doc", None),
        getattr(controller, "last_com_error", None),
    )

    def offline_application(prog_id):
        raise RuntimeError(f"Offline test attempted to connect to {prog_id}")

    monkeypatch.setattr("win32com.client.GetActiveObject", offline_application)
    previous_group = controller._undo_group
    controller._undo_group = None
    controller.acad = None
    controller.doc = None
    controller.last_com_error = None
    try:
        yield
    finally:
        controller.acad, controller.doc, controller.last_com_error = previous
        controller._undo_group = previous_group
