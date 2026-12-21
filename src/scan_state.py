"""Durable coverage and continuation checks for one drawing's model space."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import uuid4


@dataclass(frozen=True)
class ScanPage:
    total: int
    offset: int
    scanned: int
    saved: int
    options: dict[str, Any]
    mode: str
    scan_id: str | None = None

    def advance(self, previous: dict) -> dict:
        """Called inside the same SQLite transaction that publishes the page."""
        end = self.offset + self.scanned
        if not 0 <= self.saved <= self.scanned or self.offset < 0 or end > self.total:
            raise ValueError("Invalid scan counts.")
        if self.scanned and not self.saved:
            raise ValueError("No valid entity handles were read.")
        if self.total and not self.scanned:
            raise ValueError("AutoCAD returned an empty page for a nonempty drawing.")
        if self.offset:
            if (
                not self.scan_id
                or previous.get("scan_id") != self.scan_id
                or previous.get("next_offset") != self.offset
                or previous.get("stale")
                or previous.get("options") != self.options
                or previous.get("total_available") != self.total
            ):
                raise ValueError("Scan changed or expired. Restart at offset=0 with the same active drawing.")
            mode = previous["mode"]
            saved = previous["saved"] + self.saved
        else:
            mode = self.mode
            saved = self.saved
        truncated = end < self.total
        return {
            "scan_id": self.scan_id or uuid4().hex,
            "mode": mode,
            "options": self.options,
            "total_available": self.total,
            "scanned": end,
            "saved": saved,
            "skipped": end - saved,
            "truncated": truncated,
            "stale": False,
            "complete": mode == "replace" and saved == self.total and not truncated,
            "next_offset": end if truncated and mode != "handles" else None,
        }
