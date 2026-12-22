"""CAD-IR limits are applied in SQLite before materializing entity and topology data."""

from contextlib import contextmanager
import json
from unittest.mock import patch

import pytest

from src.cad_database import CADDatabase
from src.cad_understanding import ir_builder
from src.cad_understanding.ir_builder import build_drawing_ir, export_drawing_ir


@pytest.fixture
def drawing(tmp_path):
    db = CADDatabase(str(tmp_path / "pages.db"))
    db.configure_context(workspace_root=str(tmp_path), drawing_name="paged.dwg")
    entities = [
        dict(
            handle=f"{i:03X}",
            type="AcDbLine",
            name="Line",
            layer="A" if i % 2 else "B",
            geometry={"start_point": [i, 0, 0], "end_point": [i, 1, 0]},
            bbox=[i, 0, i, 1],
            properties={"text": "large" * 1000},
        )
        for i in reversed(range(1, 102))
    ]
    assert db.upsert_entities_batch(entities) == 101
    return db


def test_default_agent_is_small_and_uses_bound_queries(drawing, monkeypatch):
    statements = []
    original = drawing._conn

    @contextmanager
    def traced():
        with original() as conn:
            conn.set_trace_callback(statements.append)
            yield conn

    monkeypatch.setattr(drawing, "_conn", traced)
    overview = build_drawing_ir(database=drawing, profile="agent", sections=["overview"])
    assert overview["drawing"]["counts"]["topology_primitives"] == 303
    assert overview["drawing"]["extents"]["max"] == [101.0, 1.0]
    assert not any(
        key in sql.lower()
        for sql in statements
        for key in ("primitive_key", "e.geometry", "e.properties", "e.native_handle", "snapshot_data,")
        if sql.lower().lstrip().startswith("select")
    )
    assert sum(sql == "BEGIN" for sql in statements) == 1
    statements.clear()

    ir = build_drawing_ir(database=drawing, profile="agent", entity_limit=10)
    assert list(ir["sections"]) == ["overview", "entities"]
    assert ir["sections"]["entities"]["next_offset"] == 10
    assert ir["quality"]["scan_state"] == "scanned"
    assert ir["sections"]["entities"]["items"][0]["topology"]["primitive_count"] == 3
    assert len(json.dumps(ir).encode()) < 12_000
    assert any("LIMIT 10 OFFSET 0" in sql for sql in statements)
    assert not any("e.geometry" in sql or "primitive_key" in sql for sql in statements)


def test_entity_filters_and_pages_are_deterministic(drawing):
    def page(offset):
        ir = build_drawing_ir(
            database=drawing,
            sections=["entities"],
            entity_limit=2,
            entity_offset=offset,
            bbox=[1, 0.5, 8, 0.75],
            layer="A",
            handles=["007", "001", "003", "005", "002", "009", "003"],
        )
        assert ir["drawing"]["counts"]["entities"] == 101
        return ir["sections"]["entities"]

    first = page(0)
    second = page(first["next_offset"])
    assert first["total"] == second["total"] == 4
    assert [row["handle"] for row in first["items"] + second["items"]] == ["001", "003", "005", "007"]
    assert second["next_offset"] is None
    assert page(4)["items"] == []
    for query in ({"handles": []}, {"layer": "A' OR 1=1 --"}, {"handles": ["NO_MATCH"]}):
        assert build_drawing_ir(database=drawing, sections=["entities"], **query)["sections"]["entities"]["total"] == 0


@pytest.mark.parametrize("handles", [[], ["001"], ["001", "003", "005"]])
def test_topology_only_reports_matches_without_claiming_an_entity_index(drawing, handles):
    ir = build_drawing_ir(database=drawing, sections=["topology"], handles=handles, entity_limit=1)
    page = ir["sections"]["topology"]["pages"]["summary_entities"]
    assert page["total"] == len(handles) and page["count"] == min(1, len(handles))
    assert ir["quality"]["coverage"]["entities"] == {
        "total": 101,
        "matched": len(handles),
        "included_in_ir": 0,
        "truncated": False,
    }
    assert not any(i["issue_type"] == "entity_index_truncated" for i in ir["quality"]["issues"])
    assert any(w.startswith("Topology summary page truncated") for w in ir["manifest"]["warnings"]) == page["truncated"]


def test_hex_handle_filters_keep_stored_spelling_and_offline_ids_across_pages(drawing):
    for handle in ("abc", "Local-1", "LOCAL-1"):
        assert drawing.upsert_entity(handle, "Line", "AcDbLine", layer="B", geometry={"start": [0, 0], "end": [1, 2]})
    query = dict(
        database=drawing,
        sections=["entities", "topology"],
        layer="B",
        entity_limit=2,
        topology_limit=20,
        handles=[" 00a ", "00a", "AbC", "Local-1", "00b"],
    )
    first = build_drawing_ir(**query)
    assert first["sections"]["entities"]["next_offset"] == 2
    second = build_drawing_ir(**query, entity_offset=first["sections"]["entities"]["next_offset"])
    expected = ["00A", "Local-1", "abc"]
    assert [e["handle"] for ir in (first, second) for e in ir["sections"]["entities"]["items"]] == expected
    assert [e["handle"] for ir in (first, second) for e in ir["sections"]["topology"]["summary"]] == expected
    for ir in (first, second):
        coverage = ir["quality"]["coverage"]["entities"]
        assert coverage["matched"] == 3 and coverage["included_in_ir"] == ir["sections"]["entities"]["count"]
        for key in ("primitives", "relations"):
            assert {item["entity_handle"] for item in ir["sections"]["topology"][key]} == set(expected)


@pytest.mark.parametrize(
    ("kind", "offset_arg", "total"), [("primitives", "primitive_offset", 9), ("relations", "relation_offset", 6)]
)
def test_topology_has_independent_filtered_pages(drawing, kind, offset_arg, total):
    offset = 0
    rows = []
    while offset is not None:
        ir = build_drawing_ir(
            database=drawing,
            sections=["topology"],
            entity_limit=1,
            entity_offset=1,
            topology_limit=2,
            handles=["002", "004", "006"],
            **{offset_arg: offset},
        )
        detail = ir["sections"]["topology"]
        assert [s["handle"] for s in detail["summary"]] == ["004"]
        assert detail["pages"]["summary_entities"]["next_offset"] == 2
        assert detail["pages"][kind]["total"] == total
        assert len(detail[kind]) <= 2
        rows.extend(json.dumps(row, sort_keys=True) for row in detail[kind])
        offset = detail["pages"][kind]["next_offset"]
        assert len(rows) <= total
    assert len(set(rows)) == total


def test_export_receipt_and_atomic_failure(drawing, tmp_path):
    path = tmp_path / "ir.json"
    result = export_drawing_ir(str(path), database=drawing)
    before = path.read_bytes()
    assert result["size_bytes"] == len(before)
    assert "drawing_ir" not in result
    assert len(json.dumps(result)) < 3000
    sections = json.loads(before)["sections"]
    assert len(sections["entities"]["items"]) == 101
    assert len(sections["topology"]["primitives"]) == 303
    assert len(sections["topology"]["relations"]) == 202
    with patch.object(ir_builder.json, "dump", side_effect=OSError("disk full")), pytest.raises(OSError):
        export_drawing_ir(str(path), database=drawing, sections=["overview"])
    assert path.read_bytes() == before
    assert not list(tmp_path.glob("*.tmp"))
    with pytest.raises(ValueError, match="json"):
        export_drawing_ir(str(tmp_path / "work.dwg"), database=drawing)


def test_file_exports_follow_filtered_offsets_in_one_complete_scan(drawing, tmp_path):
    with drawing._conn() as conn:
        drawing._write_scan_state(conn, {"complete": True, "scan_id": "A"})
    offset, actual = 0, []
    while offset is not None:
        path = tmp_path / f"{offset}.json"
        receipt = export_drawing_ir(
            str(path), database=drawing, sections=["entities"], layer="B",
            entity_limit=21, entity_offset=offset, expected_scan_id="A",
        )
        page = receipt["pages"]["entities"]
        content = json.loads(path.read_bytes())["sections"]["entities"]
        assert page["offset"] == offset and page["total"] == 50
        assert page["count"] == len(content["items"]) and "items" not in page
        assert receipt["scan"]["scan_id"] == "A" and content["next_offset"] == page["next_offset"]
        actual.extend(x["handle"] for x in content["items"])
        offset = page["next_offset"]
        assert len(actual) <= 50
    assert actual == [f"{i:03X}" for i in range(2, 101, 2)]
    assert {p.name for p in tmp_path.glob("*.json")} == {"0.json", "21.json", "42.json"}


def test_export_can_bound_topology_independently_of_entities(drawing, tmp_path):
    path = tmp_path / "topology.json"
    receipt = export_drawing_ir(
        str(path), database=drawing, sections=["topology"], entity_limit=4, entity_offset=1,
        topology_limit=7, primitive_offset=10, relation_offset=200,
    )
    topology = json.loads(path.read_bytes())["sections"]["topology"]
    assert receipt["pages"] == topology["pages"]
    assert {k: v["next_offset"] for k, v in receipt["pages"].items()} == {
        "summary_entities": 5, "primitives": 17, "relations": None,
    }
    assert len(topology["relations"]) == 2 and len(topology["primitives"]) == 7


@pytest.mark.parametrize("state", [
    {}, {"complete": False, "scan_id": "A"}, {"complete": True, "scan_id": "A", "stale": True},
    {"complete": True, "scan_id": "B"},
])
def test_changed_scan_does_not_replace_existing_export(drawing, tmp_path, state):
    with drawing._conn() as conn:
        drawing._write_scan_state(conn, state)
    path = tmp_path / "prior.json"
    path.write_bytes(b"existing")
    with pytest.raises(ValueError, match="expected scan"):
        export_drawing_ir(str(path), database=drawing, expected_scan_id="A", entity_offset=25)
    assert path.read_bytes() == b"existing" and not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("options", [
    {"entity_offset": -1}, {"topology_limit": 100001}, {"primitive_offset": -2}, {"relation_offset": -1},
    {"expected_scan_id": " "}, {"expected_scan_id": "A", "rescan": True},
])
def test_invalid_export_paging_does_not_write_output(drawing, tmp_path, options):
    path = tmp_path / "invalid.json"
    with pytest.raises(ValueError):
        export_drawing_ir(str(path), database=drawing, **options)
    assert not path.exists()


@pytest.mark.parametrize(
    "query",
    [
        {"entity_limit": -1},
        {"topology_limit": -1},
        {"profile": "unknown"},
        {"entity_offset": -1},
        {"primitive_offset": -1},
        {"relation_offset": -1},
        {"handles": [""]},
        {"bbox": [1, 2]},
        {"bbox": [0, 0, float("inf"), 0]},
        {"bbox": [0, 1, 0, 0]},
    ],
)
def test_bad_query_rejected_before_rescan(drawing, query):
    with patch.object(ir_builder, "_maybe_rescan") as rescan, pytest.raises(ValueError):
        build_drawing_ir(database=drawing, rescan=True, **query)
    rescan.assert_not_called()


def test_snapshot_consistency_if_next_scan_commits_between_reads(drawing):
    original = ir_builder.IRReader.statistics

    def read_and_replace(reader, validation):
        stats = original(reader, validation)
        drawing.clear_entities()
        return stats

    with patch.object(ir_builder.IRReader, "statistics", read_and_replace):
        ir = build_drawing_ir(database=drawing, profile="agent")
    assert ir["drawing"]["counts"]["entities"] == ir["sections"]["entities"]["total"] == 101
    assert len(ir["sections"]["entities"]["items"]) == 50
    assert drawing.query_entities() == []
