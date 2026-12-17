"""UTF-8 console bootstrap shared by the server, doctor, and batch clients."""
from __future__ import annotations

import os
import sys
from typing import Any, Dict


def configure_utf8_stdio() -> Dict[str, Any]:
    os.environ["PYTHONIOENCODING"] = "utf-8"
    os.environ.setdefault("PYTHONUTF8", "1")
    streams = []
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
                streams.append(name)
            except (AttributeError, OSError, ValueError):
                pass
    console_applied = False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            console_applied = bool(kernel32.SetConsoleCP(65001))
            console_applied = bool(kernel32.SetConsoleOutputCP(65001)) and console_applied
        except (AttributeError, OSError):
            console_applied = False
    return {
        "encoding": "utf-8",
        "streams_reconfigured": streams,
        "windows_code_page_applied": console_applied,
    }


__all__ = ["configure_utf8_stdio"]
