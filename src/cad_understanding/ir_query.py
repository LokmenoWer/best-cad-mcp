"""Scoped, bounded reads for CAD-IR. A reader owns one SQLite read snapshot."""

from __future__ import annotations

import json
import math
import sqlite3
from string import hexdigits
from typing import Any, Sequence

from src.cad_database import CADWorkspaceContext

from .common import bbox_dict, clean_row, decode_json
from .schema import CURRENT_SCAN_ID_SQL

_DRAWING = "e.workspace_id=? AND e.drawing_id=?"
# Whole-drawing aggregates need no handle order. The shorter scope index,
# created by CADDatabase, walks one drawing in rowid order. The handle index
# can turn a single aggregate into thousands of nonsequential page reads.
_DRAWING_ENTITIES = "cad_entities e INDEXED BY idx_entities_scope"
_THREAD = "workspace_id=? AND drawing_id=? AND conversation_id=? AND thread_id=?"
_HAS_BBOX = """e.bbox_min_x IS NOT NULL AND e.bbox_min_y IS NOT NULL
               AND e.bbox_max_x IS NOT NULL AND e.bbox_max_y IS NOT NULL"""
_TOPOLOGY = {
    "primitives": (
        "cad_geometry_primitives",
        """t.primitive_key, t.primitive_type, t.role, t.sequence_index, t.parent_key,
           t.x, t.y, t.z, t.x2, t.y2, t.z2, t.radius, t.length, t.area, t.is_closed, t.source, t.properties""",
        "t.sequence_index, t.primitive_key",
    ),
    "relations": (
        "cad_geometry_relations",
        "t.from_key, t.to_key, t.relation_type, t.sequence_index, t.properties",
        "t.sequence_index, t.relation_type, t.from_key, t.to_key",
    ),
}


def _artifact_scope(table: str) -> str:
    if table in {"cad_constraints", "cad_validation_reports"}:
        return f"{_THREAD} AND scan_id={CURRENT_SCAN_ID_SQL}"
    return _THREAD


def page_info(total: int, count: int, offset: int, limit: int) -> dict:
    end = offset + count
    return {
        "total": total,
        "count": count,
        "offset": offset,
        "limit": limit,
        "truncated": count < total,
        "next_offset": end if count and end < total else None,
    }


def entity_predicate(handles: Sequence[str] | None, layer: str | None, bbox: Sequence[float] | None):
    conditions = [_DRAWING]
    params: list[Any] = []
    if handles is not None:
        if isinstance(handles, str):
            raise ValueError("handles must be a list of non-empty native handles.")
        # Scans store uppercase hex handles. Expand only the bound values so
        # SQLite can still use the native_handle index and return original IDs.
        keys: dict[str, None] = {}
        for raw in handles:
            if not isinstance(raw, str) or not (handle := raw.strip()):
                raise ValueError("handles must be a list of non-empty native handles.")
            keys[handle] = None
            if len(handle) <= 16 and all(ch in hexdigits for ch in handle):
                keys[handle.upper()] = keys[handle.lower()] = None
        conditions.append("e.native_handle IN (SELECT value FROM json_each(?))")
        params.append(json.dumps(list(keys)))
    if layer is not None:
        conditions.append("e.layer=?")
        params.append(layer)
    if bbox is not None:
        if len(bbox) != 4 or not all(math.isfinite(x) for x in bbox):
            raise ValueError("bbox must contain four finite numbers [min_x, min_y, max_x, max_y].")
        x1, y1, x2, y2 = bbox
        if x1 > x2 or y1 > y2:
            raise ValueError("bbox minimums must not exceed maximums.")
        conditions.append("e.bbox_max_x>=? AND e.bbox_max_y>=? AND e.bbox_min_x<=? AND e.bbox_min_y<=?")
        params.extend(bbox)
    return " AND ".join(conditions), params


class IRReader:
    def __init__(self, conn: sqlite3.Connection, ctx: CADWorkspaceContext, predicate: tuple):
        self.conn = conn
        self.ctx = ctx
        self.drawing = (ctx.workspace_id, ctx.drawing_id)
        self.thread = (*self.drawing, ctx.conversation_id, ctx.thread_id)
        self.where, extra = predicate
        self.params = (*self.drawing, *extra)
        self.filtered = self.where != _DRAWING
        conn.execute("BEGIN")

    def scan_state(self) -> dict:
        row = self.conn.execute(f"SELECT scan_state FROM cad_drawings e WHERE {_DRAWING}", self.drawing).fetchone()
        return decode_json(row[0]) if row else {}

    def scalar(self, query: str, params: tuple) -> int:
        return int(self.conn.execute(query, params).fetchone()[0] or 0)

    def thread_rows(self, projection: str, table: str, order: str):
        # Identifiers are internal SQL fragments. All client values are bound.
        return self.conn.execute(
            f"SELECT {projection} FROM {table} WHERE {_artifact_scope(table)} ORDER BY {order}", self.thread
        )

    def named_rows(self, table: str) -> list[dict]:
        rows = self.conn.execute(f"SELECT * FROM {table} e WHERE {_DRAWING} ORDER BY e.native_name", self.drawing)
        return [{**clean_row(row), "name": row["native_name"]} for row in rows]

    def validation(self, with_issues: bool = False) -> dict:
        fields = "*" if with_issues else "passed, score, issue_count, generated_at"
        row = self.thread_rows(fields, "cad_validation_reports", "generated_at DESC, rowid DESC LIMIT 1").fetchone()
        if row is None:
            return {}
        item = clean_row(row)
        item["passed"] = bool(item["passed"])
        if with_issues:
            item["coverage"] = decode_json(item.get("coverage"), {})
            for key in ("issues", "recommended_next_tools"):
                item[key] = decode_json(item.get(key), [])
        return item

    def distribution(self, field: str) -> dict[str, int]:
        default = "0" if field == "layer" else "Unknown"
        rows = self.conn.execute(
            f"""SELECT coalesce(nullif(e.{field}, ''), ?) AS label, count(*) AS n
                FROM {_DRAWING_ENTITIES} WHERE {_DRAWING} GROUP BY label ORDER BY n DESC, label""",
            (default, *self.drawing),
        )
        return dict(rows)

    def _status_counts(self, table: str) -> dict[str, int]:
        return dict(
            self.conn.execute(
                f"""SELECT coalesce(nullif(status, ''), 'unknown') AS label, count(*)
                FROM {table} WHERE {_artifact_scope(table)} GROUP BY label ORDER BY label""",
                self.thread,
            )
        )

    def _missing_handles(self, query: str) -> list[str]:
        rows = self.conn.execute(
            f"""SELECT e.native_handle FROM cad_entities e
                WHERE {_DRAWING} AND {query} ORDER BY e.native_handle LIMIT 20""",
            self.drawing,
        )
        return [r[0] for r in rows]

    def topology_total(self, table: str, *, filtered: bool = False) -> int:
        where, params = (self.where, self.params) if filtered else (_DRAWING, self.drawing)
        entities = "cad_entities e" if filtered else _DRAWING_ENTITIES
        return self.scalar(
            f"SELECT count(*) FROM {entities} JOIN {table} t ON t.entity_handle=e.handle WHERE {where}",
            params,
        )

    def statistics(self, validation: dict) -> dict:
        """Read totals, extents and bounded diagnostic samples without materializing geometry."""
        row = self.conn.execute(
            f"""SELECT count(*), count(*) FILTER (WHERE {_HAS_BBOX}),
                       min(e.bbox_min_x), min(e.bbox_min_y), max(e.bbox_max_x), max(e.bbox_max_y)
                FROM {_DRAWING_ENTITIES} WHERE {_DRAWING}""",
            self.drawing,
        ).fetchone()
        total, with_bbox = row[:2]
        counts = {
            "entities": total,
            "layers": self.scalar(
                f"""SELECT count(*) FROM (
                        SELECT native_name FROM cad_layers e WHERE {_DRAWING} UNION
                        SELECT coalesce(nullif(layer,''),'0') FROM {_DRAWING_ENTITIES} WHERE {_DRAWING}
                    )""",
                self.drawing * 2,
            ),
            "blocks": self.scalar(f"SELECT count(*) FROM cad_blocks e WHERE {_DRAWING}", self.drawing),
            "topology_summaries": self.topology_total("cad_topology_summary"),
            "validation_issues": int(validation.get("issue_count") or 0),
        }
        for key, (table, _, _) in _TOPOLOGY.items():
            counts["topology_" + key] = self.topology_total(table)
        for name, table in (
            ("semantic_objects", "cad_semantic_objects"),
            ("semantic_relations", "cad_semantic_relations"),
            ("views", "cad_view_snapshots"),
        ):
            counts[name] = self.scalar(f"SELECT count(*) FROM {table} WHERE {_THREAD}", self.thread)
        constraints = self._status_counts("cad_constraints")
        findings = self._status_counts("cad_vlm_findings")
        counts["constraints"] = sum(constraints.values())
        counts["vlm_findings"] = sum(findings.values())
        missing_topology = total - counts["topology_summaries"]
        return {
            "counts": counts,
            "extents": bbox_dict(tuple(row[2:]) if with_bbox else None),
            "missing_bbox": total - with_bbox,
            "bbox_sample": self._missing_handles(f"NOT ({_HAS_BBOX})") if total > with_bbox else [],
            "missing_topology": missing_topology,
            "topology_sample": self._missing_handles(
                "NOT EXISTS (SELECT 1 FROM cad_topology_summary t WHERE t.entity_handle=e.handle)"
            )
            if missing_topology
            else [],
            "tagged": self.scalar(
                f"""SELECT count(DISTINCT j.value) FROM cad_semantic_objects,
                    json_each(CASE WHEN json_valid(entity_handles) THEN entity_handles ELSE '[]' END) j
                    WHERE {_THREAD}""",
                self.thread,
            )
            if counts["semantic_objects"]
            else 0,
            "constraint_status": constraints,
            "finding_status": findings,
            "grounded": self.scalar(
                f"""SELECT count(*) FROM cad_vlm_findings WHERE {_THREAD}
                    AND CASE WHEN json_valid(grounded_handles) THEN json_array_length(grounded_handles)>0 END""",
                self.thread,
            )
            if findings
            else 0,
        }

    def entity_page(self, limit: int, offset: int, raw: bool, total: int) -> tuple[list[dict], dict]:
        if self.filtered:
            total = self.scalar(f"SELECT count(*) FROM cad_entities e WHERE {self.where}", self.params)
        fields = ", e.geometry, e.properties, e.visible, e.color, e.linetype" if raw else ""
        rows = self.conn.execute(
            f"""SELECT e.native_handle AS handle, e.type, e.name, e.layer,
                       e.bbox_min_x, e.bbox_min_y, e.bbox_max_x, e.bbox_max_y,
                       EXISTS(SELECT 1 FROM cad_topology_summary WHERE entity_handle=e.handle) AS has_summary,
                       (SELECT count(*) FROM cad_geometry_primitives WHERE entity_handle=e.handle) AS primitive_count,
                       (SELECT count(*) FROM cad_geometry_relations WHERE entity_handle=e.handle) AS relation_count
                       {fields}
                FROM cad_entities e WHERE {self.where} ORDER BY e.native_handle LIMIT ? OFFSET ?""",
            (*self.params, limit, offset),
        )
        items = [dict(row) for row in rows]
        return items, page_info(total, len(items), offset, limit)

    def entity_annotations(self, handles: list[str], *, has_report: bool) -> tuple[dict, list, list]:
        if not handles:
            return {}, [], []
        handle_values = json.dumps(handles)
        tags: dict[str, list[str]] = {}
        constraints: list[dict] = []
        for table, column, fields, dest in (
            ("cad_semantic_objects", "entity_handles", "object_type", None),
            ("cad_constraints", "target_handles", "constraint_type, status", constraints),
        ):
            rows = self.conn.execute(
                f"""SELECT {fields}, j.value AS handle FROM {table},
                           json_each(CASE WHEN json_valid({column}) THEN {column} ELSE '[]' END) j
                    WHERE {_artifact_scope(table)} AND j.value IN (SELECT value FROM json_each(?))""",
                (*self.thread, handle_values),
            )
            for row in rows:
                if dest is None:
                    names = tags.setdefault(row["handle"], [])
                    if row["object_type"] and row["object_type"] not in names:
                        names.append(row["object_type"])
                else:
                    dest.append({"target_handles": [row["handle"]], "constraint_type": row[0], "status": row[1]})
        issues = []
        if has_report:
            rows = self.conn.execute(
                f"""WITH latest AS (SELECT issues FROM cad_validation_reports WHERE {_THREAD} AND scan_id={CURRENT_SCAN_ID_SQL}
                                   ORDER BY generated_at DESC, rowid DESC LIMIT 1)
                    SELECT json_extract(i.value, '$.severity'), json_extract(i.value, '$.issue_type'), h.value
                    FROM latest, json_each(CASE WHEN json_valid(issues) THEN issues ELSE '[]' END) i,
                         json_each(i.value, '$.handles') h
                    WHERE h.value IN (SELECT value FROM json_each(?))""",
                (*self.thread, handle_values),
            )
            issues = [{"severity": row[0], "issue_type": row[1], "handles": [row[2]]} for row in rows]
        return tags, constraints, issues

    def summaries(self, handles: list[str]) -> list[dict]:
        if not handles:
            return []
        rows = self.conn.execute(
            f"""SELECT e.native_handle AS handle, e.name, e.type, e.layer,
                       t.dimensionality, t.point_count, t.line_count,
                       t.curve_count, t.surface_count, t.solid_count,
                       t.is_closed, t.length, t.area, t.summary
                FROM cad_entities e JOIN cad_topology_summary t ON t.entity_handle=e.handle
                WHERE {_DRAWING} AND e.native_handle IN (SELECT value FROM json_each(?))
                ORDER BY e.native_handle""",
            (*self.drawing, json.dumps(handles)),
        )
        return [dict(row) for row in rows]

    def topology_page(self, name: str, limit: int, offset: int, total: int) -> tuple[list[dict], dict]:
        table, fields, sort = _TOPOLOGY[name]
        if self.filtered:
            total = self.topology_total(table, filtered=True)
        rows = self.conn.execute(
            f"""SELECT e.native_handle AS entity_handle, {fields}
                FROM cad_entities e JOIN {table} t ON t.entity_handle=e.handle
                WHERE {self.where} ORDER BY e.native_handle, {sort} LIMIT ? OFFSET ?""",
            (*self.params, limit, offset),
        )
        items = []
        for row in rows:
            item = dict(row)
            if name == "primitives":
                item["is_closed"] = bool(item.get("is_closed"))
            item["properties"] = decode_json(item.get("properties"))
            items.append(item)
        return items, page_info(total, len(items), offset, limit)
