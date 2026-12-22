"""Bounded, process-local handoff of exact compiled plans between MCP calls.

A reference saves the agent from transcribing a plan. It grants no permission
to execute it. Only the normal executor can reserve a request and write a DWG.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import json
import re
import secrets
from threading import Lock
import time

from src.cad_database import CADDatabase, make_drawing_id

from .workflow import check_design_snapshot


class ReferenceUnavailable(ValueError):
    """Do not disclose which other context, if any, owns an unknown reference."""


def _scope(database: CADDatabase) -> tuple[str, ...]:
    ctx = database.get_context()
    return (
        str(database.db_path),
        ctx.workspace_root,
        ctx.workspace_id,
        ctx.drawing_id,
        make_drawing_id(ctx.drawing_name, ctx.drawing_path),
        ctx.conversation_id,
        ctx.thread_id,
    )


@dataclass(frozen=True)
class _Entry:
    expires: float
    scope: tuple[str, ...]
    payload: bytes


class WorkflowReferences:
    """Keep immutable JSON in insertion order. Reads never extend the lifetime."""

    def __init__(self, *, ttl_seconds=1800, max_entries=32, max_bytes=8 * 1024 * 1024):
        if ttl_seconds <= 0 or max_entries < 1 or max_bytes < 1:
            raise ValueError("Workflow reference retention limits must be positive.")
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._size = 0
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        self._lock = Lock()

    def _evict_oldest(self) -> None:
        _, entry = self._entries.popitem(last=False)
        self._size -= len(entry.payload)

    def _expire(self, now: float) -> None:
        while self._entries and next(iter(self._entries.values())).expires <= now:
            self._evict_oldest()

    def remember(self, database: CADDatabase, plan: dict) -> dict:
        """Accept only a compiled reconciliation with a current drawing snapshot."""
        snapshot = plan.get("design_snapshot")
        if not snapshot:
            raise ReferenceUnavailable
        scope = _scope(database)
        check_design_snapshot(snapshot, fresh=False, database=database)
        payload = json.dumps(plan, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        if len(payload) > self._max_bytes or _scope(database) != scope:
            raise ReferenceUnavailable
        with self._lock:
            now = time.monotonic()
            self._expire(now)
            # The same plan_id can have different bindings. Reuse only an exact live
            # match. A fresh compilation must never revive an expired reference.
            for key, saved in self._entries.items():
                if saved.scope == scope and saved.payload == payload:
                    return {"workflow_ref": key}
            while len(self._entries) >= self._max_entries or self._size + len(payload) > self._max_bytes:
                self._evict_oldest()
            key = secrets.token_hex(32)
            self._entries[key] = _Entry(now + self._ttl, scope, payload)
            self._size += len(payload)
        return {"workflow_ref": key}

    def resolve(self, database: CADDatabase, reference: dict) -> dict:
        key = reference.get("workflow_ref")
        if set(reference) != {"workflow_ref"} or not isinstance(key, str) or not re.fullmatch("[a-f0-9]{64}", key):
            raise ReferenceUnavailable
        with self._lock:
            self._expire(time.monotonic())
            entry = self._entries.get(key)
        if not entry or entry.scope != _scope(database):
            raise ReferenceUnavailable
        # Return an independent copy even if another tool normalizes its arguments in place.
        plan = json.loads(entry.payload)
        check_design_snapshot(plan["design_snapshot"], fresh=False, database=database)
        if entry.scope != _scope(database):
            raise ReferenceUnavailable
        return plan
