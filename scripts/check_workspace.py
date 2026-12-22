"""Exercise local MCP metadata on the capability driver's disposable workspace and DWG."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
from uuid import uuid4

from scripts.verify_design_workflow import require


def _temporary_database() -> Path:
    """A workspace ID or set_workspace_context alone does not isolate SQLite maintenance."""
    configured = os.environ.get("CAD_MCP_WORKSPACE_ROOT")
    require(configured, "Missing disposable capability workspace.")
    root = Path(configured).resolve(strict=True)
    require(
        root.parent == Path(tempfile.gettempdir()).resolve() and root.name.startswith("cad-capabilities-"),
        "Workspace checks require the capability driver's new temporary directory.",
    )
    db = root / ".cad_mcp" / "workspace.db"
    require(
        db.resolve(strict=True) == db and db.is_file() and db.stat().st_nlink == 1, "Unexpected SQLite destination."
    )
    return db


def _check_scope(context, db):
    require(Path(context["workspace_root"]) == db.parent.parent, "Unexpected active workspace.")
    require(Path(context["db_path"]) == db, "The MCP server is using another database.")


async def _check_maintenance(cad, db):
    legacy = await cad.invoke("get_legacy_database_status")
    require(Path(legacy["active_db_path"]) == db and not legacy["exists"], "Unexpected legacy database.")
    status = await cad.invoke("get_database_maintenance_status")
    require(Path(status["db_path"]) == db and status["page_size"] > 0, "Unexpected maintenance scope.")
    counts = status["table_counts"]
    require("cad_spatial_annotations" in counts and counts["cad_spatial_annotations"] >= 2, "Missing probe marks.")
    # Retain more than every existing row across all scopes. No pruning or vacuum is needed to test the API.
    retain = max(counts.values(), default=0) + 1
    require(_temporary_database() == db, "The temporary workspace changed before maintenance.")
    _check_scope(await cad.invoke("get_workspace_context"), db)
    result = await cad.invoke(
        "maintain_database",
        max_view_snapshots_per_scope=retain,
        max_validation_reports_per_scope=retain,
        incremental_vacuum_pages=0,
        vacuum=False,
    )
    require(result["vacuum"] is False and result["incremental_vacuum_pages"] == 0, "Unexpected vacuum.")
    require(not any(result["deleted"].values()), "Cache rows were pruned.")
    require(result["before"]["table_counts"] == result["after"]["table_counts"], "Row counts changed.")


async def workspace_metadata(cad):
    """An empty owned drawing stays unchanged while two hidden marks exercise the scoped query APIs."""
    db = _temporary_database()
    # Read the selected database before the driver's document checks can activate a metadata drawing.
    original = await cad.call("get_workspace_context")
    _check_scope(original, db)
    require(cad.active is not None and Path(original["drawing_path"]) == cad.active, "Expected the owned DWG.")
    before = await cad.inspect()
    nonce = uuid4().hex
    scope = {"workspace_id": f"probe-{nonce}", "conversation_id": f"session-{nonce}", "thread_id": f"one-{nonce}"}
    restore = {k: original[k] for k in (*scope, "drawing_id", "drawing_name", "drawing_path")}
    try:
        selected = await cad.invoke("set_workspace_context", **scope)
        _check_scope(selected, db)
        require(all(selected[k] == v for k, v in scope.items()), "Workspace selection was not retained.")
        drawing = await cad.invoke(
            "activate_workspace_drawing", drawing_name=cad.active.name, drawing_path=str(cad.active)
        )
        require(drawing["drawing_id"] == original["drawing_id"], "The active DWG identity changed.")
        current = await cad.invoke("get_workspace_context")
        require(all(current[k] == v for k, v in scope.items()), "Context did not carry into the next call.")
        known = await cad.invoke("list_workspace_drawings")
        require(any(row["drawing_id"] == drawing["drawing_id"] for row in known), "Owned drawing not listed.")

        tables = await cad.invoke("get_all_tables")
        require("cad_entities" in tables and "cad_spatial_annotations" in tables, "Missing metadata tables.")
        schema = await cad.invoke("get_table_schema", table_name="cad_spatial_annotations")
        require({"annotation_id", "label", "hidden", "thread_id"} <= {col["name"] for col in schema}, schema)
        await cad.invoke("add_spatial_annotation", label="invalid", target_kind="point", expect_error=True)
        mark, other = f"center-{nonce}", f"area-{nonce}"
        await cad.invoke(
            "add_spatial_annotation",
            annotation_id=mark,
            label="bore",
            target_kind="point",
            point=[10, 20],
            properties={"diameter": 8},
            confidence=0.95,
        )
        await cad.invoke(
            "add_spatial_annotation",
            annotation_id=other,
            label="plate",
            target_kind="bbox",
            bbox=[0, 0, 40, 30],
        )
        found = await cad.invoke("list_spatial_annotations", annotation_id=mark, target_kind="point")
        require(len(found) == 1 and found[0]["hidden"] is True, found)
        item = found[0]
        require((item["x"], item["y"], item["z"]) == (10, 20, 0) and item["properties"]["diameter"] == 8, item)
        sql = "SELECT annotation_id, label FROM cad_spatial_annotations ORDER BY label"
        expected = [{"annotation_id": mark, "label": "bore"}, {"annotation_id": other, "label": "plate"}]
        for tool in ("execute_query", "execute_sql_query"):
            require(await cad.invoke(tool, query=sql) == expected, f"{tool} returned the wrong annotation rows.")
        await cad.invoke("set_workspace_context", thread_id=f"two-{nonce}")
        require(await cad.invoke("list_spatial_annotations") == [], "Another thread saw the probe marks.")
        count = await cad.invoke("execute_query", query="SELECT COUNT(*) AS total FROM cad_spatial_annotations")
        require(count == [{"total": 0}], "SQL crossed a thread boundary.")
        await cad.invoke("set_workspace_context", thread_id=scope["thread_id"])
        await _check_maintenance(cad, db)
        await cad.invoke("clear_spatial_annotations", annotation_id=mark)
        require(await cad.invoke("execute_query", query=sql) == expected[1:], "Clearing one mark changed its neighbor.")
        await cad.invoke("clear_spatial_annotations", annotation_id=other)
        require(await cad.invoke("list_spatial_annotations") == [], "The temporary marks still exist.")

        suggestion = await cad.invoke(
            "recommend_cad_tools", intent="Create a flange with 8 mounting holes", drawing_state="new"
        )
        require("compile_cad_workflow" in suggestion, suggestion)
        help_text = await cad.invoke("get_tool_help", tool_name="cadplan.draw_circle")
        require(all(part in help_text for part in ("draw_circle", "center_x", "center_y", "radius")), help_text)
        after = await cad.inspect()
        for key in ("full_name", "entity_count", "layers_count", "saved"):
            require(after[key] == before[key], f"Metadata changed the drawing's {key}.")
    finally:
        restored = await cad.invoke("set_workspace_context", **restore)
        _check_scope(restored, db)
        require(all(restored[k] == v for k, v in restore.items()), "Failed to restore the driver's workspace.")


CASES = {"workspace_metadata": workspace_metadata}
