"""Post-export PDF page and clipping validation.

The checks operate on the artifact written to disk, not on AutoCAD's success
return value. Vector path coordinates and text positions are combined into a
conservative content bounding box in page coordinates.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from pypdf import PdfReader
from pypdf.generic import ContentStream

from src.operation_result import OperationText, controller_message

Matrix = Tuple[float, float, float, float, float, float]
Point = Tuple[float, float]
PAPER_SIZES_MM = {
    "A0": (841.0, 1189.0),
    "A1": (594.0, 841.0),
    "A2": (420.0, 594.0),
    "A3": (297.0, 420.0),
    "A4": (210.0, 297.0),
}
POINTS_PER_MM = 72.0 / 25.4
IDENTITY: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _matrix(values: Sequence[Any]) -> Matrix:
    return tuple(float(value) for value in values[:6])  # type: ignore[return-value]


def _multiply(left: Matrix, right: Matrix) -> Matrix:
    a, b, c, d, e, f = left
    g, h, i, j, k, ty = right
    return (
        a * g + c * h,
        b * g + d * h,
        a * i + c * j,
        b * i + d * j,
        a * k + c * ty + e,
        b * k + d * ty + f,
    )


def _transform(matrix: Matrix, point: Sequence[Any]) -> Point:
    a, b, c, d, e, f = matrix
    x, y = float(point[0]), float(point[1])
    return a * x + c * y + e, b * x + d * y + f


def _path_points(page: Any) -> List[Point]:
    contents = page.get_contents()
    if contents is None:
        return []
    stream = ContentStream(contents, page.pdf)
    points: List[Point] = []
    pending: List[Point] = []
    matrix = IDENTITY
    stack: List[Matrix] = []
    painting_operators = {
        b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*",
    }
    for operands, operator in stream.operations:
        try:
            if operator == b"q":
                stack.append(matrix)
            elif operator == b"Q":
                pending.clear()
                if stack:
                    matrix = stack.pop()
            elif operator == b"cm" and len(operands) >= 6:
                matrix = _multiply(matrix, _matrix(operands))
            elif operator in {b"m", b"l"} and len(operands) >= 2:
                pending.append(_transform(matrix, operands))
            elif operator == b"c" and len(operands) >= 6:
                pending.extend(
                    _transform(matrix, operands[index:index + 2])
                    for index in (0, 2, 4)
                )
            elif operator in {b"v", b"y"} and len(operands) >= 4:
                pending.extend(
                    _transform(matrix, operands[index:index + 2])
                    for index in (0, 2)
                )
            elif operator == b"re" and len(operands) >= 4:
                x, y, width, height = (float(value) for value in operands[:4])
                pending.extend(
                    _transform(matrix, point)
                    for point in ((x, y), (x + width, y), (x + width, y + height), (x, y + height))
                )
            elif operator in painting_operators:
                points.extend(pending)
                pending.clear()
            elif operator == b"n":
                # W/W* followed by n is a clipping-only path, not visible content.
                pending.clear()
        except (TypeError, ValueError, OverflowError):
            # A malformed path remains visible to the parser error/content-empty
            # checks; unrelated valid paths still contribute useful evidence.
            continue
    return [point for point in points if all(math.isfinite(value) for value in point)]


def _text_points(page: Any) -> Tuple[List[Point], str]:
    points: List[Point] = []
    fragments: List[str] = []

    def visitor(text: str, cm: Sequence[Any], tm: Sequence[Any], _font: Any, font_size: Any) -> None:
        if not text:
            return
        fragments.append(text)
        try:
            matrix = _multiply(_matrix(cm), _matrix(tm))
            size = abs(float(font_size or 0.0))
            origin = _transform(matrix, (0.0, 0.0))
            # Include an approximate run extent so text touching an edge is
            # treated as clipping even when no vector path surrounds it.
            end = _transform(matrix, (max(len(text.strip()), 1) * size * 0.6, size))
            points.extend((origin, end))
        except (TypeError, ValueError, OverflowError):
            return

    text = page.extract_text(visitor_text=visitor) or ""
    if fragments and not text:
        text = "".join(fragments)
    return points, text


def _bbox(points: Iterable[Point]) -> Optional[Tuple[float, float, float, float]]:
    values = list(points)
    if not values:
        return None
    return (
        min(point[0] for point in values),
        min(point[1] for point in values),
        max(point[0] for point in values),
        max(point[1] for point in values),
    )


def _mm_box(box: Sequence[float]) -> List[float]:
    return [round(float(value) / POINTS_PER_MM, 4) for value in box]


def _normalized_text(value: str) -> str:
    return " ".join(value.split()).casefold()


def strict_pdf_warning(path: Path) -> dict[str, str] | None:
    """Probe catalog and page tree separately from the printable-page checks."""
    try:
        with path.open("rb") as stream:
            reader = PdfReader(stream, strict=True)
            # Catalog dictionaries are read lazily. Opening a reader alone
            # misses duplicate /PageMode keys from the AutoCAD 2020 driver.
            if not reader.trailer["/Root"] or not reader.pages:
                raise ValueError("PDF has no catalog or pages.")
    except Exception as exc:
        return {"code": "strict_pdf_read_failed", "filename": path.name,
                "exception": type(exc).__name__, "message": str(exc)}
    return None


def pdf_receipt(result: dict) -> OperationText:
    """Preserve the text tool contract and expose opt-in diagnostics to MCP."""
    receipt = controller_message(result)
    if "warnings" not in result:
        return receipt
    details = [
        f"Warning: {w['filename']} ({w['code']}): {w['message']}" if isinstance(w, dict) else f"Warning: {w}"
        for w in result["warnings"]
    ]
    return OperationText("\n".join([receipt, *details]), ok=receipt.ok, warnings=result["warnings"])


def validate_pdf_export(filepath: os.PathLike[str] | str,
                        *, paper_size: str = "",
                        landscape: Optional[bool] = None,
                        required_text: Optional[List[str]] = None,
                        page_tolerance_mm: float = 0.5,
                        minimum_margin_mm: float = 0.5,
                        strict_pdf_check: bool = False) -> Dict[str, Any]:
    path = Path(filepath)
    result: Dict[str, Any] = {
        "ok": False,
        "filepath": str(path),
        "page_count": 0,
        "page_size_mm": None,
        "expected_page_size_mm": None,
        "content_bbox_mm": None,
        "margins_mm": None,
        "required_text_found": [],
        "missing_required_text": list(required_text or []),
        "errors": [],
        "warnings": [],
    }
    errors: List[str] = result["errors"]
    if not path.is_file() or path.stat().st_size <= 0:
        errors.append("missing_or_empty_pdf")
        return result
    if strict_pdf_check and (warning := strict_pdf_warning(path)):
        result["warnings"].append(warning)
    try:
        # AutoCAD 2020 may emit duplicate dictionary keys (for example
        # /PageMode); pypdf's non-strict reader retains the page for validation.
        reader = PdfReader(str(path), strict=False)
        result["page_count"] = len(reader.pages)
        if not reader.pages:
            errors.append("empty_pdf")
            return result
        page = reader.pages[0]
        media = page.mediabox
        left, bottom = float(media.left), float(media.bottom)
        right, top = float(media.right), float(media.top)
        width_pt, height_pt = right - left, top - bottom
        if width_pt <= 0 or height_pt <= 0:
            errors.append("invalid_page_box")
            return result
        if int(page.get("/Rotate", 0) or 0) % 180:
            width_pt, height_pt = height_pt, width_pt
        page_size_mm = [width_pt / POINTS_PER_MM, height_pt / POINTS_PER_MM]
        result["page_size_mm"] = [round(value, 4) for value in page_size_mm]

        requested = str(paper_size or "").strip().upper()
        expected = PAPER_SIZES_MM.get(requested)
        if expected:
            if landscape is True:
                expected = (expected[1], expected[0])
            result["expected_page_size_mm"] = list(expected)
            if any(abs(actual - target) > page_tolerance_mm for actual, target in zip(page_size_mm, expected)):
                errors.append("page_size_mismatch")

        path_points = _path_points(page)
        text_points, extracted_text = _text_points(page)
        content = _bbox([*path_points, *text_points])
        if content is None:
            errors.append("empty_or_unreadable_content")
        else:
            result["content_bbox_mm"] = _mm_box(content)
            # Coordinates are relative to the MediaBox origin. Rotation is
            # uncommon for AutoCAD PDF output; rotated pages still retain a
            # conservative unrotated content box for edge contact detection.
            margins = [
                content[0] - left,
                content[1] - bottom,
                right - content[2],
                top - content[3],
            ]
            result["margins_mm"] = {
                name: round(value / POINTS_PER_MM, 4)
                for name, value in zip(("left", "bottom", "right", "top"), margins)
            }
            if any(value < -page_tolerance_mm * POINTS_PER_MM for value in margins):
                errors.append("content_outside_page")
            if any(value <= minimum_margin_mm * POINTS_PER_MM for value in margins):
                errors.append("content_clipped")

        required = [str(item) for item in (required_text or []) if str(item)]
        haystack = _normalized_text(extracted_text)
        found = [item for item in required if _normalized_text(item) in haystack]
        missing = [item for item in required if item not in found]
        result["required_text_found"] = found
        result["missing_required_text"] = missing
        if missing:
            errors.append("required_text_missing")
    except Exception as exc:
        errors.append("invalid_or_unreadable_pdf")
        if strict_pdf_check:
            result["warnings"].append({"code": "invalid_or_unreadable_pdf", "filename": path.name,
                                       "exception": type(exc).__name__, "message": str(exc)})
        else:
            result["warnings"].append(f"{type(exc).__name__}: {exc}")

    result["errors"] = list(dict.fromkeys(errors))
    result["ok"] = not result["errors"]
    return result


__all__ = ["PAPER_SIZES_MM", "pdf_receipt", "strict_pdf_warning", "validate_pdf_export"]
