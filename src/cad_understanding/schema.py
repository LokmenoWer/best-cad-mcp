"""Transactional schema for scoped CAD interpretation data."""

from __future__ import annotations

import sqlite3

# An incomplete scan has no usable whole-drawing validation evidence. The
# empty token supports legacy callers that populate their own entity database.
CURRENT_SCAN_ID_SQL = """(
    SELECT CASE WHEN json_extract(scan_state, '$.complete') = 0 THEN NULL
                ELSE COALESCE(json_extract(scan_state, '$.scan_id'), '') END
    FROM cad_drawings
    WHERE workspace_id=cad_current_workspace_id() AND drawing_id=cad_current_drawing_id()
)"""

_SCOPE = ("workspace_id", "drawing_id", "conversation_id", "thread_id")
# The first column contains the stable public ID. Two independent drawings or
# threads may intentionally derive the same ID from identical source geometry.
_TABLES = {
    "cad_semantic_objects": (
        "object_id",
        """
        object_type TEXT,
        label TEXT,
        source TEXT,
        confidence REAL,
        bbox_min_x REAL,
        bbox_min_y REAL,
        bbox_max_x REAL,
        bbox_max_y REAL,
        entity_handles TEXT DEFAULT '[]',
        properties TEXT DEFAULT '{}',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    """,
    ),
    "cad_semantic_relations": (
        "relation_id",
        """
        from_object_id TEXT,
        to_object_id TEXT,
        relation_type TEXT,
        confidence REAL,
        evidence TEXT DEFAULT '{}'
    """,
    ),
    "cad_constraints": (
        "constraint_id",
        """
        constraint_type TEXT,
        source TEXT,
        target_handles TEXT DEFAULT '[]',
        target_object_ids TEXT DEFAULT '[]',
        value REAL,
        actual REAL,
        tolerance REAL,
        unit TEXT,
        confidence REAL,
        status TEXT,
        evidence TEXT DEFAULT '{}',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        scan_id TEXT NOT NULL DEFAULT ''
    """,
    ),
    "cad_validation_reports": (
        "report_id",
        """
        passed INTEGER,
        score REAL,
        issue_count INTEGER,
        issues TEXT DEFAULT '[]',
        coverage TEXT NOT NULL DEFAULT '{}',
        recommended_next_tools TEXT DEFAULT '[]',
        generated_at TEXT,
        scan_id TEXT NOT NULL DEFAULT ''
    """,
    ),
    "cad_view_snapshots": (
        "snapshot_id",
        """
        image_path TEXT DEFAULT '',
        overlay_image_path TEXT DEFAULT '',
        context_json_path TEXT DEFAULT '',
        snapshot_data TEXT DEFAULT '{}',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    """,
    ),
    "cad_vlm_findings": (
        "finding_id",
        """
        snapshot_id TEXT,
        source_model TEXT DEFAULT '',
        prompt_version TEXT DEFAULT '',
        issue_type TEXT,
        severity TEXT DEFAULT 'medium',
        status TEXT DEFAULT 'validated',
        confidence REAL,
        overlay_id TEXT DEFAULT '',
        pixel_bbox TEXT DEFAULT '[]',
        world_bbox TEXT DEFAULT '{}',
        claimed_handles TEXT DEFAULT '[]',
        grounded_handles TEXT DEFAULT '[]',
        grounding_candidates TEXT DEFAULT '[]',
        evidence TEXT DEFAULT '{}',
        raw_finding TEXT DEFAULT '{}',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    """,
    ),
    "cad_image_traces": (
        "image_id",
        """
        image_path TEXT DEFAULT '',
        normalized_image_path TEXT DEFAULT '',
        tile_index_path TEXT DEFAULT '',
        image_width INTEGER,
        image_height INTEGER,
        domain TEXT DEFAULT 'mechanical',
        units TEXT DEFAULT '',
        calibration TEXT DEFAULT '{}',
        spec_json TEXT DEFAULT '{}',
        warnings TEXT DEFAULT '[]',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    """,
    ),
}


def _create(conn: sqlite3.Connection, name: str, key: str, fields: str) -> None:
    scope_columns = ", ".join(f"{column} TEXT NOT NULL DEFAULT ''" for column in _SCOPE)
    primary_key = ", ".join((*_SCOPE, key))
    conn.execute(f"CREATE TABLE {name} ({key} TEXT NOT NULL, {fields}, {scope_columns}, PRIMARY KEY ({primary_key}))")


def _migrate_legacy(conn: sqlite3.Connection, table: str, key: str, fields: str, columns: list) -> None:
    # SQLite cannot alter a primary key in place. Rebuild only a known legacy
    # layout and copy by name (some versions ordered created_at differently).
    replacement = table + "_scoped_v2"
    _create(conn, replacement, key, fields)
    names = [row["name"] for row in columns]
    destination = {row["name"] for row in conn.execute(f"PRAGMA table_info({replacement})")}
    if not set(names) <= destination or key not in names:
        raise ValueError(f"Cannot safely migrate unrecognized columns in {table}.")
    projections = [f"coalesce({name}, '')" if name in _SCOPE else name for name in names]
    conn.execute(f"INSERT INTO {replacement} ({', '.join(names)}) SELECT {', '.join(projections)} FROM {table}")
    extras = conn.execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name=? AND type IN ('index', 'trigger') AND sql IS NOT NULL "
        "AND name<>?",
        (table, f"idx_{table}_scope"),
    ).fetchall()
    conn.execute(f"DROP TABLE {table}")
    conn.execute(f"ALTER TABLE {replacement} RENAME TO {table}")
    for row in extras:
        conn.execute(row["sql"])


def initialize_cache_schema(conn: sqlite3.Connection) -> None:
    """The caller commits all cache migrations together or rolls them all back."""
    conn.execute("BEGIN IMMEDIATE")
    for table, (key, fields) in _TABLES.items():
        columns = conn.execute(f"PRAGMA table_info({table})").fetchall()
        if not columns:
            _create(conn, table, key, fields)
            continue
        primary = tuple(row["name"] for row in sorted(columns, key=lambda row: row["pk"]) if row["pk"])
        if primary == (key,):
            _migrate_legacy(conn, table, key, fields, columns)
            continue
        if primary != (*_SCOPE, key):
            raise ValueError(f"Unexpected primary key in {table}. Existing data was preserved.")
        names = {row["name"] for row in columns}
        if "scan_id TEXT" in fields and "scan_id" not in names:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN scan_id TEXT NOT NULL DEFAULT ''")
        if table == "cad_validation_reports" and "coverage" not in names:
            conn.execute("ALTER TABLE cad_validation_reports ADD COLUMN coverage TEXT NOT NULL DEFAULT '{}'")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_cad_validation_reports_latest ON cad_validation_reports "
        "(workspace_id, drawing_id, conversation_id, thread_id, scan_id, generated_at DESC)"
    )
