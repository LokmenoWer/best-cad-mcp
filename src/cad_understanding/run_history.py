"""Durable, scope-bound receipts for CADPlan. A receipt never authorizes replay.

The write intent is committed *before* entering AutoCAD. A crash can therefore
leave an unconfirmed step even if AutoCAD applied it. Recovery is read-only.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Lock
from uuid import uuid4
from weakref import WeakValueDictionary

from src.cad_database import CADDatabase, CADWorkspaceContext, make_drawing_id

from .common import get_db, now_iso
from .result import ToolResult, error_result, ok_result

_SCOPE = "workspace_id=? AND drawing_id=? AND conversation_id=? AND thread_id=?"
_ID = re.compile(r"[\w.:-]{1,128}")
_HANDLE = re.compile(r"[A-Za-z0-9]{1,32}")
_MAX_HANDLES = 32
_ACTIVE: WeakValueDictionary = WeakValueDictionary()
_LOCK = Lock()


class RunConflict(Exception):
    """A refused dispatch with a stable code and no raw request data."""

    _MESSAGES = {
        "invalid_request_id": "Use a request_id of 1–128 letters, digits, underscores, dots, colons or hyphens.",
        "invalid_request": "Cannot record this plan. Use JSON-compatible steps and options.",
        "duplicate_request": "This request has already been recorded. Inspect its run before continuing.",
        "request_mismatch": "This request_id is already bound to different plan contents or options.",
        "drawing_changed": "The original drawing or session changed. Check the active document and rescan.",
        "step_mismatch": "This step differs from the recorded plan or is out of order. Dispatch refused.",
        "run_closed": "The run already has a final result. Dispatch refused.",
    }

    def __init__(self, code: str, run_id: str | None = None):
        self.code = code
        self.run_id = run_id
        super().__init__(self._MESSAGES[code])


def _scope(ctx: CADWorkspaceContext) -> tuple[str, ...]:
    return ctx.workspace_id, ctx.drawing_id, ctx.conversation_id, ctx.thread_id


def _digest(value) -> str:
    try:
        data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        raise RunConflict("invalid_request") from None
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _drawing_revision(ctx: CADWorkspaceContext) -> str:
    # Also cover clients that deliberately override drawing_id.
    return make_drawing_id(ctx.drawing_name, ctx.drawing_path)


def _label(value) -> str:
    return "".join(ch for ch in value[:128] if ch.isprintable()) if isinstance(value, str) else ""


def _step(index: int, step: dict) -> dict:
    return {**step, "step_id": step.get("step_id") or f"step_{index + 1}"}


def _create_schema(conn: sqlite3.Connection) -> None:
    # Deliberately outside the replaceable understanding cache. A fresh scan
    # must not discard request reservations or previous execution receipts.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cad_plan_runs (
            run_id TEXT PRIMARY KEY, request_id TEXT, plan_id TEXT NOT NULL,
            workspace_id TEXT NOT NULL, drawing_id TEXT NOT NULL,
            conversation_id TEXT NOT NULL, thread_id TEXT NOT NULL,
            request_digest TEXT NOT NULL, drawing_revision TEXT NOT NULL,
            status TEXT NOT NULL, step_count INTEGER NOT NULL, completed_steps INTEGER NOT NULL DEFAULT 0,
            pending_step INTEGER, started_at TEXT NOT NULL, updated_at TEXT NOT NULL, finished_at TEXT,
            evidence TEXT NOT NULL DEFAULT '{}',
            UNIQUE(workspace_id, conversation_id, thread_id, request_id)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS cad_plan_runs_scope
        ON cad_plan_runs(workspace_id, drawing_id, conversation_id, thread_id, drawing_revision)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cad_plan_steps (
            run_id TEXT NOT NULL REFERENCES cad_plan_runs(run_id) ON DELETE CASCADE,
            workspace_id TEXT NOT NULL, drawing_id TEXT NOT NULL,
            conversation_id TEXT NOT NULL, thread_id TEXT NOT NULL,
            step_index INTEGER NOT NULL, step_id TEXT NOT NULL, op TEXT NOT NULL, save_as TEXT,
            status TEXT NOT NULL DEFAULT 'not_started', started_at TEXT, finished_at TEXT,
            outputs TEXT NOT NULL DEFAULT '{}', PRIMARY KEY(run_id, step_index)
        )
    """)
    # Join through the scoped run, never expose private geometry in SQL views.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cad_plan_recovery (
            run_id TEXT PRIMARY KEY REFERENCES cad_plan_runs(run_id) ON DELETE CASCADE,
            proof TEXT, stop_scan_id TEXT, diagnostics TEXT
        )
    """)


@contextmanager
def _write(db: CADDatabase):
    # Each reservation must reach disk before COM dispatch. Never hold a
    # write transaction while AutoCAD or a downstream tool is running.
    with db._conn() as conn:
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def _receipt(outputs: dict) -> dict:
    receipt = {}
    for name in ("handles", "source_handles"):
        values = outputs.get(name)
        if not isinstance(values, (tuple, list)):
            values = []
        kept = [v for v in values[:_MAX_HANDLES] if isinstance(v, str) and _HANDLE.fullmatch(v)]
        receipt[name] = kept
        receipt[f"{name}_count"] = len(values)
        if len(values) > len(kept):
            receipt["truncated"] = True
    return receipt


def _outcome(result: dict) -> tuple[str, dict]:
    data = result.get("data") or {}
    rollback = data.get("rollback_status") or {}
    summary = data.get("validation_summary") or {}
    checks = summary.get("checks") or []
    rescan = (data.get("after_artifacts") or {}).get("rescan")
    scan = getattr(rescan, "fields", {}).get("scan") or {}
    evidence = {
        "validation_checks": len(checks),
        "preconditions": len(data.get("preconditions") or []),
        "final_checks": len(data.get("final_checks") or []),
        "preservation_checks": len(data.get("preservation_checks") or []),
        "new_high_count": len(summary.get("new_high_ids") or []),
        "failed_step_id": _label((data.get("failed_step") or {}).get("step_id")) or None,
        "scan_id": _label(scan.get("scan_id")) or None,
    }
    # Keep only bounded diagnostics. COM messages can contain paths, CAD text and arguments.
    if data.get("phase") in (
        "baseline", "preconditions", "begin_transaction", "prepare_step", "dispatch", "readback",
        "final_checks", "verification_scan", "verification", "step_receipt", "end_transaction",
    ):
        evidence["phase"] = data["phase"]
    undo_requested = rollback.get("ok") is True or (rollback.get("undo") or {}).get("success") is True
    if result.get("ok") is not True:
        error = data.get("com_error") or {}
        category = error.get("category")
        if category in ("modal_dialog", "not_running", "license", "permission", "temporarily_busy", "com_error", "step_error"):
            evidence["category"] = category
        code = error.get("hresult")
        evidence["hresult"] = code if type(code) is int and -(2**31) <= code < 2**32 else None
        attempts = data.get("attempt_count", (data.get("com_retry") or {}).get("attempt_count", 1))
        if type(attempts) is int and 0 <= attempts <= 2:
            evidence["attempt_count"] = attempts
        evidence["undo_requested"] = undo_requested
    if undo_requested:
        return "rollback_requested", evidence
    if result.get("ok") is True and (data.get("end_transaction_status") or {}).get("ok") is not False:
        return "completed", evidence
    return "failed", evidence


@dataclass(frozen=True, repr=False)
class PlanRun:
    database: CADDatabase
    run_id: str
    request_id: str | None
    _scope_key: tuple[str, ...]
    _revision: str
    _steps: tuple[str, ...]
    has_design_proof: bool = False

    @classmethod
    def start(cls, database, plan: dict, request_id: str | None = None, *, options: dict | None = None) -> PlanRun:
        """Reserve a request once per workspace, conversation and thread, even across drawing changes."""
        if request_id is not None and (not isinstance(request_id, str) or not _ID.fullmatch(request_id)):
            raise RunConflict("invalid_request_id")
        db = get_db(database)
        ctx = db.get_context()
        key = _scope(ctx)
        digest = _digest([plan, options or {}])
        steps = plan.get("steps") if isinstance(plan, dict) else None
        if not isinstance(steps, list) or not steps or not all(isinstance(step, dict) for step in steps):
            raise RunConflict("invalid_request")
        step_keys = tuple(_digest(_step(i, step)) for i, step in enumerate(steps))
        proof = None
        if plan.get("design_snapshot"):
            from .workflow_recovery import design_proof

            proof = design_proof(plan)
        with _write(db) as conn:
            _create_schema(conn)
            revision = _drawing_revision(ctx)
            if request_id is not None:
                previous = conn.execute(
                    """
                    SELECT run_id, drawing_id, request_digest, drawing_revision FROM cad_plan_runs
                    WHERE workspace_id=? AND conversation_id=? AND thread_id=? AND request_id=?
                """,
                    (ctx.workspace_id, ctx.conversation_id, ctx.thread_id, request_id),
                ).fetchone()
                if previous:
                    if previous["drawing_id"] != ctx.drawing_id or previous["drawing_revision"] != revision:
                        raise RunConflict("drawing_changed", previous["run_id"])
                    code = "duplicate_request" if previous["request_digest"] == digest else "request_mismatch"
                    raise RunConflict(code, previous["run_id"])
            run = cls(db, uuid4().hex, request_id, key, revision, step_keys, bool(proof))
            run._check_scope()
            timestamp = now_iso()
            conn.execute(
                """
                INSERT INTO cad_plan_runs
                    (run_id, request_id, plan_id, workspace_id, drawing_id, conversation_id, thread_id,
                     request_digest, drawing_revision, status, step_count, started_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
            """,
                (
                    run.run_id,
                    request_id,
                    _label(plan.get("plan_id")),
                    *key,
                    digest,
                    revision,
                    len(steps),
                    timestamp,
                    timestamp,
                ),
            )
            if proof:
                conn.execute("INSERT INTO cad_plan_recovery(run_id,proof) VALUES(?,?)", (run.run_id, proof))
            conn.executemany(
                """
                INSERT INTO cad_plan_steps
                    (run_id, workspace_id, drawing_id, conversation_id, thread_id, step_index, step_id, op, save_as)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    (
                        run.run_id,
                        *key,
                        i,
                        _label(step.get("step_id") or f"step_{i + 1}"),
                        _label(step.get("op")),
                        _label(step.get("save_as")) or None,
                    )
                    for i, step in enumerate(steps)
                ),
            )
        with _LOCK:
            _ACTIVE[run.run_id] = run
        return run

    def _check_scope(self) -> None:
        ctx = self.database.get_context()
        if _scope(ctx) != self._scope_key or _drawing_revision(ctx) != self._revision:
            raise RunConflict("drawing_changed", self.run_id)

    def before_step(self, index: int, step: dict) -> None:
        if not 0 <= index < len(self._steps) or self._steps[index] != _digest(_step(index, step)):
            raise RunConflict("step_mismatch", self.run_id)
        with _write(self.database) as conn:
            self._check_scope()
            timestamp = now_iso()
            changed = conn.execute(
                """
                UPDATE cad_plan_runs SET status='in_progress', pending_step=?, updated_at=?
                WHERE run_id=? AND completed_steps=? AND pending_step IS NULL AND finished_at IS NULL
            """,
                (index, timestamp, self.run_id, index),
            )
            if not changed.rowcount:
                raise RunConflict("step_mismatch", self.run_id)
            recorded = conn.execute(
                """
                UPDATE cad_plan_steps SET status='unconfirmed', started_at=?
                WHERE run_id=? AND step_index=? AND status='not_started'
            """,
                (timestamp, self.run_id, index),
            )
            if not recorded.rowcount:
                raise RunConflict("step_mismatch", self.run_id)
            # A native write can take effect before control returns to Python.
            # Commit the stale flag and the unconfirmed step together, including
            # when verification published another scan after the previous step.
            self.database._mark_scan_stale(conn)

    def after_step(self, index: int, outputs: dict) -> None:
        with _write(self.database) as conn:
            self._check_scope()
            timestamp = now_iso()
            changed = conn.execute(
                """
                UPDATE cad_plan_runs SET completed_steps=completed_steps+1, pending_step=NULL, updated_at=?
                WHERE run_id=? AND pending_step=? AND finished_at IS NULL
            """,
                (timestamp, self.run_id, index),
            )
            if not changed.rowcount:
                raise RunConflict("step_mismatch", self.run_id)
            recorded = conn.execute(
                """
                UPDATE cad_plan_steps SET status='read_back', outputs=?, finished_at=?
                WHERE run_id=? AND step_index=? AND status='unconfirmed'
            """,
                (json.dumps(_receipt(outputs)), timestamp, self.run_id, index),
            )
            if not recorded.rowcount:
                raise RunConflict("step_mismatch", self.run_id)

    def finish(self, result: dict, *, diagnostics: dict | None = None) -> None:
        """Record the terminal outcome. A requested undo is never a confirmed restoration."""
        status, evidence = _outcome(result)
        with _write(self.database) as conn:
            if status == "completed":
                self._check_scope()
            timestamp = now_iso()
            changed = conn.execute(
                """
                UPDATE cad_plan_runs SET status=?, updated_at=?, finished_at=?, evidence=?
                WHERE run_id=? AND finished_at IS NULL
                  AND (? <> 'completed' OR (pending_step IS NULL AND completed_steps=step_count))
            """,
                (status, timestamp, timestamp, json.dumps(evidence), self.run_id, status),
            )
            if not changed.rowcount:
                raise RunConflict("run_closed" if status != "completed" else "step_mismatch", self.run_id)
            if status != "completed":
                # An in-progress scan cannot serve as a measurement after stop.
                row = conn.execute("SELECT scan_state FROM cad_drawings WHERE workspace_id=? AND drawing_id=?",
                                   self._scope_key[:2]).fetchone()
                stop_scan = json.loads(row["scan_state"] or "{}").get("scan_id") if row else None
                conn.execute("""
                    INSERT INTO cad_plan_recovery(run_id,stop_scan_id,diagnostics) VALUES(?,?,?)
                    ON CONFLICT(run_id) DO UPDATE SET
                    stop_scan_id=excluded.stop_scan_id, diagnostics=excluded.diagnostics
                """, (self.run_id, stop_scan, json.dumps(diagnostics) if diagnostics else None))
            else:
                conn.execute("DELETE FROM cad_plan_recovery WHERE run_id=?", (self.run_id,))
        with _LOCK:
            _ACTIVE.pop(self.run_id, None)


def recovery_proof(db, run_id: str, scan_id: str) -> dict:
    """Read a stopped design run only in its original session and revision."""
    ctx = db.get_context()
    with db._conn() as conn:
        conn.execute("BEGIN")
        row = None
        if db._table_exists(conn, "cad_plan_recovery"):
            row = conn.execute(f"""
                SELECT proof, stop_scan_id FROM cad_plan_recovery JOIN cad_plan_runs USING(run_id)
                WHERE {_SCOPE} AND drawing_revision=? AND run_id=? AND finished_at IS NOT NULL
                AND status IN ('failed','rollback_requested')
            """, (*_scope(ctx), _drawing_revision(ctx), run_id)).fetchone()
        if not row or not row["proof"]:
            raise ValueError("No stopped, bound design run in this drawing and thread. Inspect the original receipt.")
        scan = db._read_scan_state(conn)
        proof = json.loads(row["proof"])
        if (not scan_id or scan_id in (row["stop_scan_id"], proof["snapshot"]["scan_id"])
                or scan_id != scan.get("scan_id") or scan.get("mode") != "replace"
                or scan.get("stale") or not scan.get("complete") or ctx != db.get_context()):
            raise ValueError("Confirm the run has stopped, then perform a new complete replacement scan.")
        return proof


def get_cad_plan_run(
    run_id: str | None = None,
    request_id: str | None = None,
    offset: int = 0,
    limit: int = 20,
    database=None,
) -> ToolResult:
    """Inspect one run within the current drawing and thread, without contacting AutoCAD."""
    if any(v is not None and (not isinstance(v, str) or not _ID.fullmatch(v)) for v in (run_id, request_id)):
        return error_result("Invalid run or request identifier.", data={"error_code": "invalid_identifier"})
    if type(offset) is not int or not 0 <= offset <= 2**63 - 1 or type(limit) is not int or not 1 <= limit <= 100:
        return error_result("Expected offset >= 0 and limit 1–100.", data={"error_code": "invalid_page"})
    db = get_db(database)
    ctx = db.get_context()
    key = _scope(ctx)
    with db._conn() as conn:
        conn.execute("BEGIN")
        row = None
        if db._table_exists(conn, "cad_plan_runs"):
            where = _SCOPE + " AND drawing_revision=?"
            params = [*key, _drawing_revision(ctx)]
            if run_id is not None:
                where += " AND run_id=?"
                params.append(run_id)
            if request_id is not None:
                where += " AND request_id=?"
                params.append(request_id)
            row = conn.execute(
                f"""
                SELECT run_id, request_id, plan_id, status, step_count, completed_steps, pending_step,
                       started_at, updated_at, finished_at, evidence
                FROM cad_plan_runs WHERE {where} ORDER BY rowid DESC LIMIT 1
            """,
                params,
            ).fetchone()
        if not row:
            return error_result(
                "No matching CADPlan run in the current drawing and thread. "
                "After reconnecting, call get_document_info and check the original drawing and revision. "
                "A missing receipt does not mean the write was skipped.",
                data={"error_code": "run_not_found"},
                next_tools=["get_document_info"],
            )
        run = dict(row)
        rows = conn.execute(
            f"""
            SELECT step_index, step_id, op, save_as, status, started_at, finished_at, outputs
            FROM cad_plan_steps WHERE {_SCOPE} AND run_id=? ORDER BY step_index LIMIT ? OFFSET ?
        """,
            (*key, run["run_id"], limit, offset),
        ).fetchall()
        scan = db._read_scan_state(conn)
        diagnostics = None
        if db._table_exists(conn, "cad_plan_recovery"):
            record = conn.execute("SELECT diagnostics FROM cad_plan_recovery WHERE run_id=?",
                                  (run["run_id"],)).fetchone()
            if record and record["diagnostics"]:
                diagnostics = json.loads(record["diagnostics"])
    run["evidence"] = json.loads(run["evidence"])
    warnings = []
    if not run["finished_at"]:
        with _LOCK:
            active_here = run["run_id"] in _ACTIVE
        if not active_here:
            run["status"] = "interrupted"
            warnings.append("No local owner or final receipt. Another process may still be running.")
    if run["status"] == "rollback_requested":
        warnings.append("Undo requested. Verify the original drawing before relying on any handles.")
    complete = run["status"] == "completed"
    current = bool(
        scan.get("complete")
        and not scan.get("stale")
        and scan.get("scan_id")
        and scan["scan_id"] == run["evidence"].get("scan_id")
    )
    run.update(needs_rescan=not complete or not current, replay_allowed=False)
    if run["needs_rescan"]:
        warnings.append("Historical evidence only. Check the original document and rescan before further edits.")
    steps = [{**dict(row), "outputs": json.loads(row["outputs"])} for row in rows]
    end = offset + len(steps)
    return ok_result(
        f"CADPlan run status: {run['status']}.",
        data={
            "run": run,
            **({"recovery": diagnostics} if diagnostics else {}),
            "steps": steps,
            "offset": offset,
            "limit": limit,
            "next_offset": end if end < run["step_count"] else None,
        },
        warnings=warnings,
        next_tools=["get_document_info", "scan_all_entities"] if run["needs_rescan"] else ["get_validation_report"],
    )
