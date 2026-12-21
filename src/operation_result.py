"""Machine-readable receipts for CAD operations that historically returned text.

Keep the public text and wire schema stable. Internal callers can use explicit
fields before conversion to JSON, without parsing labels or drawing contents.
"""

from __future__ import annotations

import json
import re
from typing import Any


class OperationText(str):
    ok: bool
    fields: dict[str, Any]

    def __new__(cls, text: str, /, *, ok: bool = True, **fields: Any) -> OperationText:
        value = super().__new__(cls, text)
        value.ok = ok
        value.fields = fields
        return value


def controller_message(result: dict[str, Any]) -> OperationText:
    """Carry the controller's explicit success flag through legacy text tools."""
    message = result.get("message") or result.get("error") or ""
    return OperationText(
        str(message),
        ok=result.get("success", result.get("ok", not result.get("error"))) is True,
        **{k: v for k, v in result.items() if k in _HANDLE_KEYS},
    )


# Legacy tools without a typed receipt report failures on the first line.
# Never inspect arbitrary payload text, log entries or multiline CAD labels.
_FAILURE = re.compile(
    r"^(?:ERROR\b|PARTIAL\b|FAILED\b|FAILURE\b|EXCEPTION\b|Unable to connect\b|"
    r"No (?:open |active )?(?:drawing|document)\b|AutoCAD is not running\b|"
    r"Invalid literal\b|Refused\b|错误|拒绝|未连接|无法连接|未找到实体|"
    r"[^:：\n]{1,50}(?:失败|错误)(?:[:：\s]|$)|[\w -]{1,55}\bfailed(?:[:\s]|$))",
    re.IGNORECASE,
)


def failure_message(result: Any) -> str | None:
    """Detect explicit failure, including serialized controller responses."""
    if isinstance(result, OperationText):
        return None if result.ok else str(result) or "CAD operation failed."
    if isinstance(result, dict):
        if result.get("ok") is False or result.get("success") is False:
            return str(result.get("message") or result.get("error") or "CAD operation failed.")
        if result.get("ok") is True or result.get("success") is True:
            return None
        if result.get("error"):
            return str(result["error"])
        for key in ("message", "result", "data"):
            if isinstance(result.get(key), (str, dict)):
                error = failure_message(result[key])
                if error:
                    return error
    elif isinstance(result, str):
        stripped = result.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                return failure_message(json.loads(stripped))
            except (ValueError, RecursionError):
                return None
        if _FAILURE.match(stripped):
            return stripped
    return None


_NEW_KEYS = ("new_handle", "new_handles", "created_handles")
_OUTPUT_KEYS = ("handle", "handles", "entity_handles")
_SOURCE_KEYS = ("source_handle", "source_handles")
_HANDLE_KEYS = _NEW_KEYS + _OUTPUT_KEYS + _SOURCE_KEYS
_LEGACY_FIELD = re.compile(
    r"^\s*(?:(?:created|drawn|inserted) [\w -]+ )?"
    r"(new_handles?|created_handles|entity_handles|handles?|source_handles?)\s*[:=]\s*"
    r"([A-Za-z0-9]+|\[[A-Za-z0-9, '\"\t]*\])\s*$",
    re.I,
)


def _receipt_fields(result: Any) -> list[dict[str, Any]]:
    if isinstance(result, OperationText):
        return [result.fields]
    if isinstance(result, dict):
        data = result.get("data")
        return [result, data] if isinstance(data, dict) else [result]
    if not isinstance(result, str):
        return []
    fields = []
    for line in result.splitlines():
        match = _LEGACY_FIELD.fullmatch(line)
        if match:
            key, value = match.groups()
            fields.append({key.lower(): re.findall(r"[A-Za-z0-9]+", value)})
    return fields


def _handles(fields: list[dict[str, Any]], keys: tuple[str, ...]) -> list[str]:
    found = {}
    for field in fields:
        for key in keys:
            value = field.get(key)
            for item in value if isinstance(value, (list, tuple)) else [value]:
                if isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9]+", item.strip()):
                    found.setdefault(item.strip().upper(), item.strip())
    return list(found.values())


def source_handles(result: Any) -> list[str]:
    return _handles(_receipt_fields(result), _SOURCE_KEYS)


def output_handles(result: Any) -> list[str]:
    """Return only output handles, in native order, never incidental numbers."""
    if failure_message(result):
        return []
    if isinstance(result, list):
        return list(dict.fromkeys(h for item in result for h in output_handles(item)))
    fields = _receipt_fields(result)
    creates = any(key in field for field in fields for key in _NEW_KEYS)
    outputs = _handles(fields, _NEW_KEYS if creates else _OUTPUT_KEYS)
    sources = {h.upper() for h in _handles(fields, _SOURCE_KEYS)}
    return [handle for handle in outputs if handle.upper() not in sources]
