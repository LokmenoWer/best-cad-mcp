"""Let the unit suite import the COM bridge on hosts without pywin32."""

from __future__ import annotations

import os
import sys
import types
from unittest.mock import MagicMock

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


@pytest.fixture(autouse=True)
def _isolate_non_live_tests_from_real_autocad(request):
    """Keep the offline suite deterministic when AutoCAD is actually running."""
    if request.node.get_closest_marker("autocad_com"):
        yield
        return
    from src.cad_controller import get_controller

    controller = get_controller()
    previous = (
        getattr(controller, "acad", None), getattr(controller, "doc", None),
        getattr(controller, "last_com_error", None),
    )
    mock_has_document = None
    if isinstance(controller, MagicMock):
        mock_has_document = controller.has_document
        controller.has_document = False
    controller.acad = None
    controller.doc = None
    controller.last_com_error = None
    try:
        yield
    finally:
        controller.acad, controller.doc, controller.last_com_error = previous
        if mock_has_document is not None:
            controller.has_document = mock_has_document
