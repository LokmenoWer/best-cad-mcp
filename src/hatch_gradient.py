"""Change gradient properties through the AutoCAD ActiveX Hatch interface."""

from __future__ import annotations

import math
from typing import Any, Callable

from src.document_scope import record_document_write

GRADIENTS = (
    "LINEAR",
    "CYLINDER",
    "INVCYLINDER",
    "SPHERICAL",
    "HEMISPHERICAL",
    "CURVED",
    "INVSPHERICAL",
    "INVHEMISPHERICAL",
    "INVCURVED",
)
_COLORS = {
    "cyan": (0, 255, 255),
    "blue": (0, 0, 255),
    "green": (0, 255, 0),
    "red": (255, 0, 0),
    "yellow": (255, 255, 0),
    "magenta": (255, 0, 255),
    "white": (255, 255, 255),
    "black": (0, 0, 0),
}


def _rgb(name: str) -> tuple[int, int, int]:
    key = name.strip().lower()
    if key not in _COLORS:
        raise ValueError(f"Unknown gradient color {name!r}. Choose from {', '.join(_COLORS)}.")
    return _COLORS[key]


def _channels(color: Any) -> tuple[int, int, int]:
    return color.Red, color.Green, color.Blue


def _color(make_color: Callable, rgb: tuple[int, int, int]) -> Any:
    color = make_color()
    red, green, blue = rgb
    color.SetRGB(red, green, blue)
    if _channels(color) != rgb:
        raise RuntimeError("SetRGB readback mismatch.")
    return color


def describe(hatch: Any) -> dict:
    if hatch.HatchObjectType != 1:
        return {"gradient": False}
    return {
        "gradient": True,
        "gradient_name": hatch.GradientName.upper(),
        "gradient_color1": _channels(hatch.GradientColor1),
        "gradient_color2": _channels(hatch.GradientColor2),
    }


def _pattern(hatch: Any) -> tuple:
    kind, name = hatch.PatternType, hatch.PatternName
    if kind not in (0, 1, 2) or not name:
        raise ValueError("Unknown hatch pattern. Inspect it before converting to a gradient.")
    if str(name).lstrip("_").upper() == "SOLID":
        return kind, name, None, None, None
    if kind == 0:
        return kind, name, hatch.PatternAngle, hatch.PatternSpace, hatch.PatternDouble
    return kind, name, hatch.PatternAngle, hatch.PatternScale, None


def _same_angle(a: float, b: float) -> bool:
    return math.isclose(math.remainder(a - b, math.tau), 0.0, abs_tol=1e-9)


def _restore_pattern(hatch: Any, previous: tuple) -> None:
    kind, name, angle, spacing, double = previous
    hatch.HatchObjectType = 0
    hatch.SetPattern(kind, name)
    if angle is not None:
        hatch.PatternAngle = angle
        if kind == 0:
            hatch.PatternSpace = spacing
            hatch.PatternDouble = double
        else:
            hatch.PatternScale = spacing
    hatch.Evaluate()
    actual = _pattern(hatch)
    if hatch.HatchObjectType != 0 or actual[:2] != previous[:2] or actual[4] != double:
        raise RuntimeError("Original pattern readback mismatch.")
    if angle is not None and (not _same_angle(actual[2], angle) or not math.isclose(actual[3], spacing, rel_tol=1e-9)):
        raise RuntimeError("Original pattern scale, spacing or angle did not match.")


def set_gradient(
    hatch: Any, index: int, color1: str, color2: str, make_color: Callable, record_write: Callable
) -> dict:
    if type(index) is not int or not 0 <= index < len(GRADIENTS):
        raise ValueError("Gradient index must be between 0 and 8.")
    name = GRADIENTS[index]
    colors = _rgb(color1), _rgb(color2)
    first, second = (_color(make_color, rgb) for rgb in colors)
    old_type = hatch.HatchObjectType
    if old_type == 1:
        original = describe(hatch)
        # Keep the original color objects for their native color methods. Verify
        # their numeric channels independently in case a proxy has been mutated.
        old_first, old_second = hatch.GradientColor1, hatch.GradientColor2
        angle, centered = hatch.GradientAngle, hatch.GradientCentered
    elif old_type == 0:
        previous = _pattern(hatch)
    else:
        raise ValueError("Cannot read the original hatch type.")
    # Never replace the user's hatch with an intermediate SOLID fill.
    try:
        hatch.HatchObjectType = 1
        record_write()
        hatch.GradientName = name
        hatch.GradientColor1 = first
        hatch.GradientColor2 = second
        hatch.Evaluate()
        actual = describe(hatch)
        if (actual.get("gradient_name"), actual.get("gradient_color1"), actual.get("gradient_color2")) != (
            name,
            *colors,
        ):
            raise RuntimeError("Gradient readback mismatch.")
        return actual
    except Exception as exc:
        record_document_write()
        try:
            if old_type == 1:
                hatch.HatchObjectType = 1
                hatch.GradientName = original["gradient_name"]
                hatch.GradientColor1 = old_first
                hatch.GradientColor2 = old_second
                hatch.GradientAngle = angle
                hatch.GradientCentered = centered
                hatch.Evaluate()
                if (describe(hatch) != original or hatch.GradientCentered != centered
                        or not _same_angle(hatch.GradientAngle, angle)):
                    raise RuntimeError("Original gradient readback mismatch.")
            else:
                _restore_pattern(hatch, previous)
        except Exception as rollback:
            raise RuntimeError(f"{exc}. Hatch restoration unconfirmed: {rollback} Inspect before retrying.") from exc
        raise
