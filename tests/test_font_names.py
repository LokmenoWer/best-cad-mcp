"""Check Windows aliases offline, including ambiguous and missing families."""

import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.cad_controller import CADController
from src.font_names import same_typeface


@pytest.fixture
def gdi(monkeypatch):
    names = {
        "SimSun": ["宋体"],
        "宋体": ["宋体"],
        "新宋体": ["新宋体"],
        "Ambiguous": ["宋体", "新宋体"],
        "Alias": ["新宋体"],
        "雅黑": ["新宋体"],
    }

    def families(dc, name, add, data):
        assert dc == 4
        for face in names.get(name, []):
            assert add(SimpleNamespace(lfFaceName=face), None, None, data) == 1

    api = SimpleNamespace(
        CreateCompatibleDC=Mock(return_value=4),
        EnumFontFamiliesExW=None,
        EnumFontFamilies=Mock(side_effect=families),
        DeleteDC=Mock(),
    )
    monkeypatch.setitem(sys.modules, "win32gui", api)
    return api


def test_font_identity_uses_the_installed_local_name_and_releases_the_dc(gdi):
    assert same_typeface("SimSun", "宋体") and same_typeface("宋体", "SimSun")
    assert gdi.DeleteDC.call_count == gdi.CreateCompatibleDC.call_count == 2
    assert gdi.EnumFontFamilies.call_count == 4
    gdi.DeleteDC.assert_called_with(4)
    assert same_typeface("Arial ", "ARIAL")
    assert not same_typeface("Arial Black", "Arial")
    assert gdi.CreateCompatibleDC.call_count == 2


@pytest.mark.parametrize(
    "expected,actual",
    [
        ("SimSun", "新宋体"),
        ("Ambiguous", "宋体"),
        ("Unknown", "宋体"),
        ("Alias", "雅黑"),
        ("SimSun\0x", "宋体"),
        ("x" * 32, "宋体"),
        ("@SimSun", "宋体"),
        ("", ""),
    ],
)
def test_wrong_fonts_cannot_pass_readback(gdi, expected, actual):
    style = SimpleNamespace(GetFont=lambda: (actual, False, False, 0, 34))
    with pytest.raises(RuntimeError, match="readback mismatch"):
        CADController._verify_text_style_font(style, "SetFont", expected)
    assert gdi.CreateCompatibleDC.call_count == gdi.DeleteDC.call_count


def test_missing_font_metadata_fails_closed(gdi):
    gdi.EnumFontFamilies.side_effect = RuntimeError("No font catalogue")
    assert not same_typeface("SimSun", "宋体")
    gdi.DeleteDC.assert_called_once_with(4)
