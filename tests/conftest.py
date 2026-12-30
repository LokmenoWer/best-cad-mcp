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
