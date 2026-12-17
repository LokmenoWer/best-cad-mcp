"""Shared AutoCAD COM error classification and retry policy metadata."""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

HRESULT_RE = re.compile(r"(?<!\d)(-214\d{7})(?!\d)")
HEX_HRESULT_RE = re.compile(r"0x([0-9a-fA-F]{8})")

NOT_RUNNING = {-2147221021, -2147023174, -2147023170}
BUSY = {-2147418111, -2147417846}
PERMISSION = {-2147024891, -2147024890}


def _hresult(error: Any) -> Optional[int]:
    if isinstance(error, BaseException) and error.args and isinstance(error.args[0], int):
        return int(error.args[0])
    text = str(error)
    match = HRESULT_RE.search(text)
    if match:
        return int(match.group(1))
    match = HEX_HRESULT_RE.search(text)
    if match:
        value = int(match.group(1), 16)
        return value - 0x100000000 if value >= 0x80000000 else value
    return None


def classify_com_error(error: Any) -> Dict[str, Any]:
    text = str(error or "")
    lowered = text.casefold()
    hresult = _hresult(error)
    category = "step_error"
    retryable = False

    if any(marker in lowered for marker in ("modal dialog", "modal window", "dialog is open", "模态")):
        category = "modal_dialog"
    elif hresult in NOT_RUNNING or any(
        marker in lowered for marker in ("getactiveobject", "operation unavailable", "操作无法使用")
    ):
        category = "not_running"
    elif "license" in lowered or "许可" in lowered:
        category = "license"
    elif hresult in PERMISSION or any(marker in lowered for marker in ("access denied", "permission denied", "权限")):
        category = "permission"
    elif hresult in BUSY or any(
        marker in lowered for marker in (
            "call was rejected", "callee rejected", "rejected by callee",
            "application is busy", "server is busy", "拒绝接收呼叫", "忙",
        )
    ):
        category = "temporarily_busy"
        retryable = True
    elif hresult is not None or any(marker in lowered for marker in ("com_error", "com error", "rpc_", "dispatch")):
        category = "com_error"

    return {
        "category": category,
        "hresult": hresult,
        "retryable": retryable,
        "message": text,
    }


__all__ = ["classify_com_error"]
