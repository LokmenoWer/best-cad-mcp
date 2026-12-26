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
            # A continuation advances the same scan. Keep its original baseline.
            previous_id = previous.get("previous_scan_id")
            previous_count = previous.get("previous_entity_count")
        else:
            mode = self.mode
            saved = self.saved
            previous_id = previous.get("scan_id")
            previous_count = None
            # An edit marks the old snapshot stale, but its historical count
            # remains comparable if it covered every entity when published.
            if (
                previous_id
                and previous.get("mode") == "replace"
                and not previous.get("truncated")
                and previous.get("saved") == previous.get("total_available")
            ):
                previous_count = previous.get("saved")
        truncated = end < self.total
        complete = mode == "replace" and saved == self.total and not truncated
        return {
            "scan_id": self.scan_id or uuid4().hex,
            "cache_hit": False,
            "previous_scan_id": previous_id,
            "previous_entity_count": previous_count,
            "entity_count_delta": saved - previous_count if complete and previous_count is not None else None,
            "mode": mode,
            "options": self.options,
            "total_available": self.total,
            "scanned": end,
            "saved": saved,
            "skipped": end - saved,
            "truncated": truncated,
            "stale": False,
            "complete": complete,
            "next_offset": end if truncated and mode != "handles" else None,
        }
