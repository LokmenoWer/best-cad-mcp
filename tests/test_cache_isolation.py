"""Database upgrades, thread ownership, and binding cost on a real SQLite database."""

from contextlib import contextmanager

import pytest

from src.cad_database import CADDatabase
from src.cad_understanding import constraints, dimension_binding, ir_builder, semantic_graph, validators
from src.cad_understanding.common import ensure_understanding_schema, store_validation_report
from src.scan_state import ScanPage


def _drawing(tmp_path):
    db = CADDatabase(str(tmp_path / "drawing.db"))
    db.configure_context(workspace_root=str(tmp_path), drawing_name="parts.dwg", thread_id="first")
    return db


def _circle(handle="AB", x=0):
    return dict(
        handle=handle,
        name="Circle",
        type="AcDbCircle",
        geometry={"center": [x, 5, 0], "radius": 2},
        bbox=(x - 2, 3, x + 2, 7),
    )


def test_identical_ids_in_two_threads_are_isolated(tmp_path):
    db = _drawing(tmp_path)
    db.upsert_entities_batch([_circle()])
    for thread in ("first", "second"):
        db.configure_context(thread_id=thread)
        constraints.extract_drawing_constraints(database=db)
        semantic_graph.detect_semantic_objects(database=db)
    for thread in ("first", "second"):
        db.configure_context(thread_id=thread)
        totals = ir_builder.build_drawing_ir(database=db, sections=["overview"])["drawing"]["counts"]
        assert totals["semantic_objects"] == 1
        assert totals["constraints"] == 2
    db.clear_understanding_cache()
    db.configure_context(thread_id="first")
    assert len(constraints.get_constraints(database=db)["data"]["constraints"]) == 2


def test_legacy_tables_migrate_once_and_keep_values_and_indexes(tmp_path):
    db = _drawing(tmp_path)
    with db._conn() as conn:
        conn.execute("""CREATE TABLE cad_validation_reports (
            report_id TEXT PRIMARY KEY, score REAL, passed INTEGER, generated_at TEXT, issues TEXT,
            workspace_id TEXT, drawing_id TEXT, conversation_id TEXT, thread_id TEXT)""")
        conn.execute("CREATE INDEX custom_score_idx ON cad_validation_reports(score)")
        conn.execute("INSERT INTO cad_validation_reports VALUES ('id', 85, 1, '2026-01-01', '[]', 'ws','d','c','t')")
    for _ in range(2):
        db = CADDatabase(db.db_path)
        ensure_understanding_schema(db)
        with db._conn() as conn:
            row = conn.execute("SELECT * FROM cad_validation_reports").fetchone()
            assert row["score"] == 85 and row["thread_id"] == "t" and row["scan_id"] == ""
            assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='custom_score_idx'").fetchone()
            assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name LIKE '%_scoped_v2'").fetchone()
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_unknown_legacy_layout_rolls_back_entire_migration(tmp_path):
    db = _drawing(tmp_path)
    with db._conn() as conn:
        conn.execute("CREATE TABLE cad_semantic_objects (object_id TEXT PRIMARY KEY, label TEXT)")
        conn.execute("INSERT INTO cad_semantic_objects VALUES ('s', 'original')")
        conn.execute("CREATE TABLE cad_constraints (constraint_id TEXT PRIMARY KEY, unknown_metadata TEXT)")
        conn.execute("INSERT INTO cad_constraints VALUES ('c', 'preserve')")
    with pytest.raises(ValueError, match="unrecognized columns"):
        ensure_understanding_schema(db)
    with db._conn() as conn:
        assert tuple(conn.execute("SELECT * FROM cad_semantic_objects").fetchone()) == ("s", "original")
        assert tuple(conn.execute("SELECT * FROM cad_constraints").fetchone()) == ("c", "preserve")
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name LIKE '%_scoped_v2'").fetchone()


def test_prune_only_removes_expired_rows_within_their_scope(tmp_path):
    db = _drawing(tmp_path)
    ensure_understanding_schema(db)
    with db._conn() as conn:
        conn.executemany(
            "INSERT INTO cad_view_snapshots(snapshot_id, created_at, thread_id) VALUES (?, ?, ?)",
            [("same", "2026-01", "one"), ("newer", "2026-02", "one"), ("same", "2026-01", "two")],
        )
        assert db._prune_scoped_cache_table(conn, "cad_view_snapshots", "snapshot_id", "created_at", 1) == 1
        surviving = conn.execute("SELECT snapshot_id, thread_id FROM cad_view_snapshots").fetchall()
        assert set(map(tuple, surviving)) == {("newer", "one"), ("same", "two")}


def test_report_and_constraints_are_linked_to_scan_even_when_history_is_retained(tmp_path):
    db = _drawing(tmp_path)
    db.upsert_entities_batch([_circle()], scan=ScanPage(1, 0, 1, 1, {}, "replace"))
    first = db.get_scan_state()
    constraints.extract_drawing_constraints(database=db)
    report = validators.validate_geometry(database=db)["data"]["validation_report"]
    assert validators.get_validation_report(db)["data"]["validation_report"]
    before = ir_builder.build_drawing_ir(database=db)
    assert before["quality"]["coverage"]["validation"]["has_report"]
    assert before["sections"]["constraints"]["count"] == 2
    assert before["sections"]["entities"]["items"][0]["flags"]["has_constraints"]

    db.upsert_entities_batch([_circle(x=10)], scan=ScanPage(1, 0, 1, 1, {}, "replace"), clear_understanding=False)
    assert not store_validation_report(db, report, expected_scan=first)
    assert validators.get_validation_report(db)["data"]["validation_report"] is None
    assert not validators.propose_repair_plan([], database=db)["ok"]
    assert not constraints.get_constraints(database=db)["data"]["constraints"]
    after = ir_builder.build_drawing_ir(database=db)
    assert not after["quality"]["coverage"]["validation"]["has_report"]
    assert after["sections"]["constraints"]["count"] == 0
    assert not after["sections"]["entities"]["items"][0]["flags"]["has_constraints"]
    with db._conn() as conn:
        assert conn.execute("SELECT count(*) FROM cad_validation_reports").fetchone()[0] == 1


def test_dimension_binding_uses_one_connection_and_only_fetches_ranked_geometry(tmp_path, monkeypatch):
    db = _drawing(tmp_path)
    records = [_circle(f"{i + 1:X}", i * 11) for i in range(250)]
    records.extend(
        dict(
            handle=f"{i + 1001:X}",
            name="RadialDimension",
            type="AcDbRadialDimension",
            geometry={"measurement": 2, "text_override": "R2", "associated_handles": [f"{i + 1:X}"]},
            bbox=(i * 11 - 2, 3, i * 11 + 2, 7),
        )
        for i in range(8)
    )
    db.upsert_entities_batch(records, topology_detail="full")
    original = db._conn
    connections = 0
    statements = []

    @contextmanager
    def traced():
        nonlocal connections
        connections += 1
        with original() as conn:
            conn.set_trace_callback(statements.append)
            yield conn

    monkeypatch.setattr(db, "_conn", traced)
    bindings = dimension_binding.bind_all_dimensions(database=db)["data"]["bindings"]
    assert connections == 1
    assert len([sql for sql in statements if "cad_geometry_primitives" in sql]) == 1
    assert not any("cad_geometry_relations" in sql for sql in statements)
    assert [b["best_target"]["handle"] for b in bindings] == list("12345678")
    assert all(b["status"] == "bound" and b["best_target"]["primitive_key"] for b in bindings)


def test_scan_replaced_during_constraint_extraction_never_gets_old_evidence(tmp_path, monkeypatch):
    db = _drawing(tmp_path)
    db.upsert_entities_batch([_circle()], scan=ScanPage(1, 0, 1, 1, {}, "replace"))
    original = constraints.all_entities

    def replace_after_read(database):
        before = original(database)
        database.upsert_entities_batch([_circle(x=200)], scan=ScanPage(1, 0, 1, 1, {}, "replace"))
        return before

    monkeypatch.setattr(constraints, "all_entities", replace_after_read)
    result = constraints.infer_geometric_constraints(database=db)
    assert not result["ok"]
    assert result["data"]["error_code"] == "scan_changed"
    assert not constraints.get_constraints(database=db)["data"]["constraints"]
