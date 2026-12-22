"""Validate DXF extended data before dispatch and compare typed native readback.

These functions have no COM or database dependencies. Registration and writes
remain inside the document scope in CADController.
"""

import math
from typing import Any


def validate_name(name: str) -> None:
    # Existing APPIDs may have been registered under different EXTNAMES rules.
    if not isinstance(name, str) or not name.strip() or not name.isprintable():
        raise ValueError("XData app_name must be a nonempty name without control characters.")


def same_name(actual: str, expected: str) -> bool:
    # A casefold alone can redirect a write (e.g. ß and SS, or K and K).
    return isinstance(actual, str) and (
        actual == expected
        or (len(actual) == len(expected) and actual.lower() == expected.lower() and actual.upper() == expected.upper())
    )


def canonical_handle(value: str) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 16
        or any(ch not in "0123456789abcdefABCDEF" for ch in value)
    ):
        raise ValueError("Expected an AutoCAD handle of 1..16 hexadecimal digits.")
    return value.upper().lstrip("0") or "0"


def normalize_pairs(app_name: str, data_pairs: list) -> list[dict[str, Any]]:
    """Validate the supported scalar DXF records before registering an application."""
    validate_name(app_name)
    if not isinstance(data_pairs, list) or not data_pairs:
        raise ValueError("data_pairs must be a nonempty list. An empty XData group can erase existing data.")
    normalized = []
    depth = 0
    for index, pair in enumerate(data_pairs):
        label = f"data_pairs[{index}]"
        if not isinstance(pair, dict) or "code" not in pair or "value" not in pair:
            raise ValueError(f"{label} must contain code and value")
        code, value = pair["code"], pair["value"]
        if type(code) is not int or code not in (1000, 1002, 1003, 1005, 1040, 1041, 1042, 1070, 1071):
            raise ValueError(f"{label}: unsupported DXF code {code!r}. Code 1001 is added automatically.")
        if type(value) not in (str, int, float) or (isinstance(value, float) and not math.isfinite(value)):
            raise ValueError(f"{label}.value must be text or a finite number")
        if code in (1070, 1071):
            if isinstance(value, float) and not value.is_integer():
                raise ValueError(f"{label}.value must be an integer")
            value = int(value)
            bits = 16 if code == 1070 else 32
            bound = 1 << (bits - 1)
            if not -bound <= value < bound:
                raise ValueError(f"{label}.value exceeds the signed {bits}-bit range for {code}")
        elif code in (1040, 1041, 1042):
            value = float(value)
            if not math.isfinite(value):
                raise ValueError(f"{label}.value must be a finite number")
        else:
            value = str(value)
            # COM receives Unicode BSTRs. DXF export's UTF-8 byte count need
            # not match the drawing's limit. Verify the entire string on readback.
            if "\x00" in value or (code == 1000 and len(value) > 255):
                raise ValueError(f"{label}: embedded NUL or oversized XData string")
            if code == 1002:
                if value not in ("{", "}") or (value == "}" and depth == 0):
                    raise ValueError(f"{label}: invalid XData control string or unmatched closing brace")
                depth += 1 if value == "{" else -1
            if code == 1003 and (not value.strip() or len(value) > 255):
                raise ValueError(f"{label}: expected a layer name")
            if code == 1005:
                value = canonical_handle(value)
        normalized.append({"code": code, "value": value})
    if depth:
        raise ValueError("Unclosed XData control string")
    return normalized


def decode(result: Any, app_name: str) -> list[tuple[int, Any]]:
    """Keep native values for verification. Only the public read converts values to text."""
    if result is None:
        return []
    codes, values = result
    codes = () if codes is None else codes
    values = () if values is None else values
    if not isinstance(codes, (tuple, list)) or not isinstance(values, (tuple, list)) or len(codes) != len(values):
        raise RuntimeError("GetXData returned inconsistent type and value arrays.")
    rows = list(zip(codes, values))
    depth = 0
    for index, (code, value) in enumerate(rows):
        if type(code) is not int or not 1000 <= code <= 1071 or value is None:
            raise RuntimeError(f"Invalid GetXData record at index {index}.")
        if index == 0 and code != 1001:
            raise RuntimeError("GetXData omitted the application name.")
        if code == 1002:
            if value not in ("{", "}") or (value == "}" and depth == 0):
                raise RuntimeError(f"Invalid GetXData control string at index {index}.")
            depth += 1 if value == "{" else -1
        # Only a top-level 1001 starts an APPID group. Inside a list it is text.
        if code == 1001 and depth == 0:
            if not isinstance(value, str) or not value or (app_name and not same_name(value, app_name)):
                raise RuntimeError("GetXData returned an unexpected application name.")
    if depth:
        raise RuntimeError("GetXData returned an unclosed list.")
    return rows


def verify(rows: list[tuple[int, Any]], codes: list[int], values: list[Any]) -> None:
    """Refuse reordered, substituted or truncated native data."""
    if len(rows) != len(codes):
        raise RuntimeError(f"Expected {len(codes)} XData records, received {len(rows)}.")
    for index, (code, actual) in enumerate(rows):
        expected = values[index]
        if code != codes[index]:
            raise RuntimeError(f"Expected code {codes[index]} at index {index}, received {code}.")
        if code == 1005:
            matches = canonical_handle(actual) == expected
        elif code in (1001, 1003):
            matches = same_name(actual, expected)
        else:
            matches = not isinstance(actual, bool) and actual == expected
        if not matches:
            raise RuntimeError(f"XData value mismatch at index {index} (code {code}).")
