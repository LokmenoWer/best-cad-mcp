"""Verify localized Windows typeface names returned by AutoCAD GetFont."""

from __future__ import annotations


def _families(dc, name: str) -> set[str]:
    import win32gui

    families = set()

    def add(font, *_):
        families.add(font.lfFaceName.casefold())
        return 1

    win32gui.EnumFontFamilies(dc, name, add, None)
    return families


def same_typeface(expected: str, actual: str) -> bool:
    """Accept a localized alias only when both names identify one installed face."""
    expected, actual = expected.strip(), actual.strip()
    if not expected or not actual:
        return False
    if expected.casefold() == actual.casefold():
        return True
    # Never accept size truncation, a substitution for an unknown face,
    # or two English variants that happen to use the same Windows family.
    if expected.isascii() == actual.isascii() or expected.startswith("@") != actual.startswith("@"):
        return False
    try:
        for name in (expected, actual):
            if "\0" in name or len(name.encode("utf-16-le")) >= 64:  # LF_FACESIZE includes the terminator
                return False
        import win32gui

        dc = win32gui.CreateCompatibleDC(None)
        try:
            resolved = _families(dc, expected)
            return (
                len(resolved) == 1
                and resolved <= {expected.casefold(), actual.casefold()}
                and resolved == _families(dc, actual)
            )
        finally:
            win32gui.DeleteDC(dc)
    except Exception:
        # pywintypes.error does not inherit from OSError. No verified match
        # is safer than trusting a fallback when GDI is unavailable.
        return False
