"""Private labels survive rescans. Only separately verified geometry may become a target."""

import asyncio
from contextlib import contextmanager
import json
import sqlite3

from mcp import Client
import pytest

from cad_samples import circle, polyline, ref, scan, wire
from src import server
from src.cad_database import CADDatabase
from src.cad_understanding import analysis
from src.cad_understanding.geometry_refs import resolve_geometry_refs


INSERTED = [[0, 0], [5, 0], [10, 0], [10, 10], [0, 10]]


def mark(db, edge="e2", name="top", handle="A1"):
    return db.upsert_spatial_annotation("edge", "primitive", name, entity_handle=handle,
                                        primitive_key=edge, properties={"source": "private"})


def check(db, status, *, identifier="top", snap="start", kind="AcDbPolyline"):
    source = ref(db, snap=snap, kind=kind, annotation_id=identifier)
    item = resolve_geometry_refs({"edge": source}, db)["data"]["results"]["edge"]
    assert item["status"] == status, item
    rows = db.list_spatial_annotations(annotation_id=identifier, include_validity=True)
    if rows:
        assert rows[0]["validity"]["status"] == status
    if status != "valid":
        assert "value" not in item
    return item


def test_renumbered_edge_requires_explicit_adoption_and_new_review(cad_cache):
    db = cad_cache
    old_scan = scan(db, [polyline()])
    original = mark(db)
    assert original["properties"] == {"source": "private"} and "validity" not in original
    assert check(db, "valid")["value"] == [10, 10, 0]
    scan(db, [polyline(INSERTED)])
    with db._conn() as conn:
        before = list(conn.iterdump())
    suggestion = check(db, "rebound")
    assert suggestion["old_key"] == "e2" and suggestion["new_key"] == "e3"
    assert suggestion["candidates"][0]["start"] == [10, 10, 0]
    assert suggestion["source_scan_id"] == old_scan
    assert db.get_spatial_annotation("top") == original
    assert analysis.explain_entity("A1", db)["data"]["related_annotations"][0]["primitive_key"] == "e2"
    with db._conn() as conn:
        assert list(conn.iterdump()) == before
    report = wire("explain_entity", handle="A1", include_validity=True)["data"]["related_annotations"][0]
    assert report["validity"]["new_key"] == "e3"

    async def adopt():
        async with Client(server.mcp, mode="2026-07-28", raise_exceptions=True) as client:
            info = await client.call_tool("list_spatial_annotations", {"include_validity": True})
            assert json.loads(info.content[0].text)[0]["validity"]["status"] == "rebound"
            saved = await client.call_tool("add_spatial_annotation", {
                "label": "edge", "target_kind": "primitive", "annotation_id": "top", "handle": "A1", "primitive_key": "e3",
            })
            assert not saved.is_error

    asyncio.run(adopt())
    assert check(db, "valid")["value"] == [10, 10, 0]
    assert db.get_spatial_annotation("top")["primitive_key"] == "e3"


def test_reverse_direction_repeated_candidates_and_summary_topology(cad_cache):
    db = cad_cache
    scan(db, [polyline()])
    mark(db)
    scan(db, [polyline([[10, 0], [0, 0], [0, 10], [10, 10]])])
    item = check(db, "rebound")
    assert item["new_key"] == "e2" and item["candidates"][0]["reversed"]
    scan(db, [polyline(INSERTED + [[10, 10], [0, 10]])])
    assert len(check(db, "ambiguous")["candidates"]) >= 2
    scan(db, [polyline()], detail="summary")
    assert "full" in check(db, "stale")["reason"].lower()
    scan(db, [polyline()])
    check(db, "valid")


@pytest.mark.parametrize("new", [0, -1, 0.5])
def test_same_chord_different_arc_is_not_the_old_edge(cad_cache, new):
    db = cad_cache
    scan(db, [polyline(bulges=[0, 0, 1, 0])])
    mark(db)
    check(db, "valid")
    scan(db, [polyline(bulges=[0, 0, new, 0])])
    check(db, "stale")


def test_tolerances_and_parent_identity_never_relocate_to_another_entity(cad_cache):
    db = cad_cache
    scan(db, [polyline()])
    mark(db)
    scan(db, [polyline([[0, 0], [10, 0], [10, 10.00000001], [0, 10]])])
    check(db, "valid")
    scan(db, [polyline(handle="B2")])
    assert check(db, "missing")["candidates"] == []
    scan(db, [polyline()])
    check(db, "stale")
    mark(db)
    check(db, "valid")
    db.delete_entity("A1")
    scan(db, [polyline()])
    check(db, "stale")


def test_signatures_follow_scope_replace_and_clear(cad_cache):
    db = cad_cache
    scan(db, [polyline(), circle()])
    old = db.get_context()
    mark(db)
    db.configure_context(thread_id="other")
    check(db, "missing")
    db.upsert_spatial_annotation("circle", entity_handle="C1", annotation_id="top")
    assert check(db, "valid", snap="center", kind="AcDbCircle")["value"] == [30, 40, 0]
    db.configure_context(thread_id=old.thread_id)
    check(db, "valid")
    db.upsert_spatial_annotation("point", "point", "top", point=[0, 0])
    check(db, "stale")
    mark(db)
    assert db.delete_spatial_annotations(annotation_id="top") == 1
    check(db, "missing")
    mark(db)
    scan(db, [polyline(), circle()], clear_annotations=True)
    assert db.list_spatial_annotations(include_validity=True) == []
    db.configure_context(thread_id="other")
    check(db, "valid", snap="center", kind="AcDbCircle")
    with db._conn() as conn:
        assert conn.execute("SELECT count(*) FROM cad_annotation_signatures").fetchone()[0] == 1
    with pytest.raises(sqlite3.DatabaseError):
        db.execute("SELECT * FROM main.cad_annotation_signatures", read_only=True)
    assert "signature" not in str(db.execute("SELECT * FROM cad_spatial_annotations", read_only=True))


def test_unsigned_old_records_stay_readable_after_repeated_migration(cad_cache):
    db = cad_cache
    scan(db, [polyline()])
    original = mark(db)
    ctx = db.get_context()
    with db._conn() as conn:
        conn.execute("DROP TABLE IF EXISTS cad_annotation_signatures")
    for _ in range(2):
        db = CADDatabase(db.db_path)
        db.activate_drawing(ctx.drawing_name, ctx.drawing_path)
        assert db.get_spatial_annotation("top") == original
        assert "evidence" in check(db, "stale")["reason"].lower()
        with db._conn() as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_batch_does_not_open_a_database_per_mark_or_candidate(cad_cache, monkeypatch):
    db = cad_cache
    scan(db, [polyline()])
    for i in range(12):
        mark(db, name=str(i))
    scan(db, [polyline(INSERTED)])
    opened = []
    connect = db._conn

    @contextmanager
    def counted():
        with connect() as conn:
            opened.append(conn)
            yield conn

    monkeypatch.setattr(db, "_conn", counted)
    rows = db.list_spatial_annotations(include_validity=True)
    assert len(rows) == 12 and all(r["validity"]["status"] == "rebound" for r in rows)
    assert len(opened) == 1


def test_complete_rescan_shares_handle_lookup_across_labels(cad_cache, monkeypatch):
    """Count SQLite name comparisons instead of imposing a machine-specific timeout."""
    db = cad_cache
    scan(db, [circle("FFFF"), circle("FFFE")])
    db.upsert_spatial_annotation("kept", annotation_id="kept", entity_handle="ffff")
    db.upsert_spatial_annotation("lost", annotation_id="lost", entity_handle="FFFE")
    size = 512
    with db._conn() as conn:
        for i in range(size):
            key = db._annotation_key(f"copy{i}")
            conn.execute("""
                INSERT INTO cad_spatial_annotations
                    (annotation_id,native_annotation_id,label,target_kind,entity_handle,native_entity_handle,
                     workspace_id,drawing_id,conversation_id,thread_id)
                SELECT ?,?,label,target_kind,entity_handle,native_entity_handle,
                       workspace_id,drawing_id,conversation_id,thread_id
                FROM cad_spatial_annotations WHERE annotation_id=?
            """, (key, f"copy{i}", db._annotation_key("kept")))
            conn.execute("""
                INSERT INTO cad_annotation_signatures(annotation_id,scan_id,signature)
                SELECT ?,scan_id,signature FROM cad_annotation_signatures WHERE annotation_id=?
            """, (key, db._annotation_key("kept")))
    comparisons = 0
    connect = db._conn

    def compare(left, right):
        nonlocal comparisons
        comparisons += 1
        a, b = left.lower(), right.lower()
        return (a > b) - (a < b)

    @contextmanager
    def counted():
        with connect() as conn:
            conn.create_collation("NOCASE", compare)
            yield conn

    monkeypatch.setattr(db, "_conn", counted)
    scan(db, [circle(f"A{i:03X}") for i in range(size)]+[circle("FFFF")], detail="summary")
    assert comparisons < 50*size, f"Repeated full entity scans for private marks: {comparisons}"
    with db._conn() as conn:
        retired = conn.execute("SELECT annotation_id FROM cad_annotation_signatures WHERE retired=1").fetchall()
    assert [row[0] for row in retired] == [db._annotation_key("lost")]
    assert db.list_spatial_annotations(annotation_id="kept", include_validity=True)[0]["validity"]["status"] == "valid"


@pytest.mark.parametrize("field", ["workspace_id", "drawing_id"])
def test_deletion_ignores_case_only_in_handle_not_scope(cad_cache, field):
    db = cad_cache
    for scope in ("Identical", "IDENTICAL"):
        db.configure_context(**{field: scope})
        scan(db, [polyline()])
        mark(db)
        check(db, "valid")
    db.delete_entity("A1")
    scan(db, [polyline()])
    check(db, "stale")
    db.configure_context(**{field: "Identical"})
    check(db, "valid")
