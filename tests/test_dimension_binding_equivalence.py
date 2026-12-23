"""Regression checks for the full, ordered responses from revision 1b92127."""

from __future__ import annotations

import hashlib
import json
import random

import pytest

from scripts.benchmark_dimension_binding import _compare, drawing_fixture, fixture
from src.cad_database import CADDatabase
from src.cad_understanding import dimension_binding as binding


def _digest(result):
    payload = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _seed(tmp_path, rows, topology_detail="full"):
    database = CADDatabase(str(tmp_path / "binding.sqlite"))
    database.configure_context(workspace_id="test", drawing_name="fixture", thread_id="test", conversation_id="test")
    assert database.upsert_entities_batch(rows, topology_detail=topology_detail) == len(rows)
    return database


# Complete ordered ToolResults for 16 circles × 3 annotations. Regenerate from
# a trusted checkout with scripts/benchmark_dimension_binding.py --circles 16
# --dimensions 3 and read the baseline result_sha256 fields.
@pytest.mark.parametrize(
    "case,status,count,expected",
    [
        ("native", "bound", 1, "634938e2c431cc8d45ec71ae3a99525564b0a79f2069a1696b83d0589de787bf"),
        ("unassociated", "bound", 16, "53dc2e84d24c28993a90944db9ce0a0ff08bdc8666026a8bfbb83b79472bf623"),
        ("ambiguous", "ambiguous", 16, "c769e66bf98cac85c6ee901fac5e802c9ac19de0f85d310dbcc858b88c1b2cff"),
        ("stale", "bound", 16, "d16f7b8148d9f6a4e714c5c59c2b8701c6fbcc9a74e9839c1d21d7029371f12a"),
        ("ties", "ambiguous", 16, "89594f43882fa03f3ae6639b6dc8410357c7c9c5768a944cb8d6bb7ae4b9a129"),
    ],
)
def test_ordered_results_match_baseline(tmp_path, case, status, count, expected):
    db = _seed(tmp_path, fixture(case, 16, 3))
    result = binding.bind_all_dimensions(db)
    assert result["data"]["status_counts"] == {status: 3}
    for item in result["data"]["bindings"]:
        candidates = item["candidate_targets"]
        assert item["evidence"]["candidate_count"] == count
        assert len(candidates) == min(count, 10)
        assert all(target["primitive_key"] for target in candidates)
        assert candidates[0] == item["best_target"]
        if case == "ties":
            assert [target["handle"] for target in candidates] == ["1", "10", *list("23456789")]
        if case == "stale":
            assert not candidates[0]["evidence"]["associated_handle"]
    assert _digest(result) == expected


def test_single_low_confidence_candidate_is_not_a_tie():
    dimension = dict(dimension_type="aligned", measurement=10.0, text_value=None, points={}, associated_handles=[])
    target = binding._Target("A", "AcDbLine", "line", 9, None, 1, endpoints=([0, 0], [9, 0]))
    result = binding._bind_one(dimension, {}, {"A": target}, 0.001)
    assert result["confidence"] == 0.585 and result["status"] == "ambiguous"
    assert result["evidence"]["candidate_count"] == 1 and "Low confidence" in result["warnings"][0]


@pytest.mark.parametrize("scores,error,reason", [
    ([0.6079, 0.5044], 0, "Low confidence"),
    ([0.7502, 0.7502], 0, "Multiple plausible"),
    ([0.75], 1, "extension points do not match"),
])
def test_distinguish_binding_failures(monkeypatch, scores, error, reason):
    evidence = {"associated_handle": False, "extension_point_evidence": {"endpoint_distance_sum": error}}
    candidates = [{"score": score, "evidence": evidence} for score in scores]
    monkeypatch.setattr(binding, "_rank_candidates", lambda *args: (candidates, len(scores)))
    result = binding._bind_one({}, {}, {}, 0.001)
    assert result["status"] == "ambiguous" and reason in result["warnings"][0]


def mixed_rows():
    return [
        {"handle": "C2", "type": "AcDbCircle", "geometry": {"center": [0, 0], "radius": 4}},
        {
            "handle": "C1",
            "type": "AcDbArc",
            "geometry": {"center": [10, 0], "radius": 2, "start_angle": 0, "end_angle": 2},
        },
        {"handle": "C3", "type": "AcDbCircle", "geometry": {}},
        {"handle": "L2", "type": "AcDbLine", "geometry": {"start": [1, 2], "end": [4, 6]}},
        {"handle": "L1", "type": "AcDbPolyline", "geometry": {"vertices": [[0, 0], [3, 0], [3, 4]]}},
        {"handle": "L3", "type": "AcDbLine", "geometry": {"length": 11}},
        {
            "handle": "D3",
            "type": "AcDbDiametricDimension",
            "properties": {"target_handles": ["C3", "L1", "404"]},
            "geometry": {"measurement": 8, "center": [0, 0], "text_override": "4×%%c8"},
        },
        {
            "handle": "D2",
            "type": "AcDbRadialDimension",
            "geometry": {
                "measurement": 4,
                "center": [10, 0],
                "chord_point": [10, 2],
                "associated_handles": ["C1", "C1", "404"],
                "linear_scale_factor": 2,
            },
        },
        {
            "handle": "D1",
            "type": "AcDbAlignedDimension",
            "geometry": {"measurement": 5, "extension_line_1_point": [4, 6], "extension_line_2_point": [1, 2]},
        },
        {
            "handle": "D4",
            "type": "AcDbRotatedDimension",
            "geometry": {"measurement": 15},
            "properties": {"associative_handles": ["L2", "L1", "L2"], "DIMLFAC": 3},
        },
        {"handle": "D5", "type": "AcDbAngularDimension", "geometry": {"measurement": 90}},
    ]


def test_mixed_geometry_and_missing_native_targets(tmp_path):
    db = _seed(tmp_path, mixed_rows())
    result = binding.bind_all_dimensions(db, tolerance=0.002)
    items = result["data"]["bindings"]
    assert [item["dimension_handle"] for item in items] == ["D1", "D2", "D3", "D4", "D5"]
    assert [item["evidence"]["candidate_count"] for item in items] == [3, 1, 2, 2, 0]
    assert items[0]["best_target"]["evidence"]["extension_point_score"] == 1
    assert items[1]["best_target"]["target_kind"] == "arc"
    assert items[2]["best_target"]["handle"] == "C2"
    assert items[3]["status"] == "ambiguous"
    assert items[4]["status"] == "unbound" and items[4]["warnings"]
    for item in items:
        assert binding.bind_dimension_to_geometry_data(item["dimension_handle"], db, 0.002) == item
    assert _digest(result) == "77707204e3cc4c4826bf187809dea01393276d2835896d154fc6c5bedcc8106e"


@pytest.mark.parametrize("case,targets", [("native", 3), ("unassociated", 16), ("ties", 16)])
def test_geometry_is_prepared_once_per_relevant_handle(tmp_path, monkeypatch, case, targets):
    db = _seed(tmp_path, fixture(case, 16, 3))
    original = binding._prepare_target
    prepared = []

    def tracked(entity, circular):
        prepared.append(entity["handle"])
        return original(entity, circular)

    monkeypatch.setattr(binding, "_prepare_target", tracked)
    assert binding.bind_all_dimensions(db)["ok"]
    assert len(prepared) == len(set(prepared)) == targets


def test_single_target_excludes_self_and_missing_topology_is_not_invented(tmp_path):
    db = _seed(tmp_path, mixed_rows(), topology_detail="summary")
    result = binding.bind_dimension_to_geometry_data("L2", db)
    assert all(candidate["handle"] != "L2" for candidate in result["candidate_targets"])
    assert result["evidence"]["candidate_count"] == 2
    assert binding.bind_dimension_to_geometry_data("D2", db)["best_target"]["primitive_key"] is None
    assert binding.bind_dimension_to_geometry_data("missing", db)["evidence"] == {
        "reason": "dimension entity not found"
    }


def test_preferred_primitive_order_and_snapshot_survive_concurrent_scan(tmp_path, monkeypatch):
    db = _seed(tmp_path, fixture("native", 2, 1))
    refs = [("unused", "control", 0), ("later", "arc", 2), ("second", "circle", 1), ("first", "curve", 1)]
    with db._conn() as conn:
        conn.executemany(
            """INSERT INTO cad_geometry_primitives(entity_handle, primitive_key, primitive_type, role, sequence_index)
               VALUES (?, ?, 'a-custom', ?, ?)""",
            [(db._entity_key("1"), key, role, index) for key, role, index in refs],
        )
    original = binding._attach_primitive_keys

    def replace_before_primitive_read(conn, scope, params, bindings):
        changed = {"handle": "1", "type": "AcDbCircle", "geometry": {"center": [0, 0, 0], "radius": 20}}
        assert db.upsert_entities_batch([changed], topology_detail="full") == 1
        original(conn, scope, params, bindings)

    with monkeypatch.context() as changes:
        changes.setattr(binding, "_attach_primitive_keys", replace_before_primitive_read)
        target = binding.bind_all_dimensions(db)["data"]["bindings"][0]["best_target"]
    assert target["primitive_key"] == "first" and target["actual"] == 5
    changed = binding.bind_all_dimensions(db)["data"]["bindings"][0]["best_target"]
    assert changed["primitive_key"] != "first" and changed["actual"] == 20


def test_native_handles_do_not_escape_the_current_drawing(tmp_path):
    rows = fixture("native", 2, 1)
    db = _seed(tmp_path, rows)
    db.activate_drawing("second.dwg")
    assert binding.bind_all_dimensions(db)["data"]["bindings"] == []
    assert db.upsert_entities_batch(rows[1:]) == 2
    other = binding.bind_all_dimensions(db)["data"]["bindings"][0]
    assert other["best_target"]["handle"] == "2"
    assert not other["best_target"]["evidence"]["associated_handle"]
    db.activate_drawing("fixture")
    first = binding.bind_all_dimensions(db)["data"]["bindings"][0]
    assert first["best_target"]["handle"] == "1"
    assert first["best_target"]["evidence"]["associated_handle"] is True


def test_benchmark_rejects_identical_winner_with_different_lower_rank_evidence(tmp_path):
    db = _seed(tmp_path, fixture("ambiguous", 16, 1))
    response = binding.bind_all_dimensions(db)
    for label in ("baseline", "current"):
        folder = tmp_path / label
        folder.mkdir()
        if label == "current":
            response["data"]["bindings"][0]["candidate_targets"][-1]["primitive_key"] = None
        (folder / "ambiguous.result").write_text(json.dumps(response), encoding="utf-8")
    with pytest.raises(RuntimeError, match="complete ToolResults differ"):
        _compare(tmp_path, "ambiguous", 1)


def test_single_dimension_benchmark_keeps_the_complete_response_and_handle(tmp_path):
    rows = fixture("native", 16, 3)
    handle = rows[-1]["handle"]
    db = _seed(tmp_path, rows)
    response = binding.bind_dimension_to_geometry(handle, db)
    assert response["ok"]
    (tmp_path / "drawing.json").write_text(json.dumps(rows), encoding="utf8")
    for label in ("baseline", "current"):
        folder = tmp_path / label
        folder.mkdir()
        (folder / "drawing.json").write_text('{"median_ms": 1}', encoding="utf8")
        (folder / "drawing.result").write_text(json.dumps(response), encoding="utf8")
    metrics = _compare(tmp_path, "drawing", 3, handle)
    assert metrics["status_counts"] == {"bound": 1}
    assert metrics["target_handle"] == response["data"]["binding"]["best_target"]["handle"]
    with pytest.raises(RuntimeError, match="requested annotation"):
        _compare(tmp_path, "drawing", 3, rows[-2]["handle"])
    # Even an identical binding cannot excuse a different top-level warning.
    response["warnings"] = ["unexpected"]
    (tmp_path / "current/drawing.result").write_text(json.dumps(response), encoding="utf8")
    with pytest.raises(RuntimeError, match="complete ToolResults differ"):
        _compare(tmp_path, "drawing", 3, handle)


def test_raw_drawing_benchmark_preserves_geometry_and_rejects_incomplete_exports(tmp_path):
    from src.cad_understanding.ir_builder import build_drawing_ir

    db = _seed(tmp_path, fixture("native", 16, 3))
    with db._conn() as conn:
        db._write_scan_state(conn, {"complete": True, "scan_id": "original"})
    ir = build_drawing_ir(database=db, include_raw=True)
    rows = drawing_fixture(ir)
    assert len(rows) == 19
    assert all("semantic_tags" not in item and "flags" not in item for item in rows)
    second = tmp_path / "replay"
    second.mkdir()
    assert binding.bind_all_dimensions(_seed(second, rows)) == binding.bind_all_dimensions(db)
    for options in ({"include_raw": False}, {"entity_limit": 10}, {"handles": ["1", "11"]}):
        with pytest.raises(ValueError, match="complete unfiltered"):
            drawing_fixture(build_drawing_ir(database=db, **{"include_raw": True, **options}))
    ir["quality"]["coverage"]["scan"]["stale"] = True
    with pytest.raises(ValueError, match="complete unfiltered"):
        drawing_fixture(ir)
    ir["quality"]["coverage"]["scan"]["stale"] = False
    ir["sections"]["entities"]["items"][0]["handle"] = "a"
    with pytest.raises(ValueError, match="duplicate"):
        drawing_fixture(ir)


def _rank_all(dimension, circles, lines, tolerance):
    """Reference selection with every full candidate built before stable sorting."""
    kind = dimension["dimension_type"]
    if kind in {"radial", "diametric"}:
        pool, evaluate = circles, binding._candidate_for_circle
    elif kind in {"linear", "aligned", "unknown"}:
        pool, evaluate = lines, binding._candidate_for_line
    else:
        return [], 0
    associated = sorted(set(dimension["associated_handles"]) & pool.keys())
    candidates = [evaluate(dimension, pool[handle], tolerance, bool(associated)) for handle in associated or pool]
    return sorted(candidates, key=lambda candidate: candidate["score"], reverse=True)[:10], len(candidates)


def _varied_rows(seed):
    rng = random.Random(seed)

    def point():
        return [rng.uniform(-70, 70), rng.uniform(-70, 70), 0]

    rows = []
    for i in range(50):
        radius = rng.choice([0.01, 1.0, 2.5, 4.0, rng.uniform(0.1, 25)])
        center = point()
        # Include inconsistent annotation boxes as well as separate, remote clusters.
        x, y, _ = point() if i % 7 else [1e5, -1e5, 0]
        rows.append(
            {
                "handle": f"C{i:X}",
                "type": "AcDbArc" if i % 3 else "AcDbCircle",
                "geometry": {"center": center, "radius": radius},
                "bbox": [x - 1, y - 1, x + 1, y + 1],
            }
        )
        rows.append(
            {
                "handle": f"L{i:X}",
                "type": "AcDbLine",
                "geometry": {"start": point(), "end": point()} if i % 4 else {"length": radius},
            }
        )
    for i in range(30):
        kind = rng.choice(("Radial", "Diametric", "Aligned", "Rotated", "Angular"))
        geometry = {"linear_scale_factor": rng.choice([0.25, 1, 2, 5])}
        if i % 3:
            geometry["measurement"] = rng.uniform(1, 40)
        if i % 4:
            geometry["text_override"] = rng.choice(("R20", "4×%%c10", "<>", "7.0"))
        for field in ("center", "chord_point", "extension_line_1_point", "extension_line_2_point"):
            if rng.choice((True, False)):
                geometry[field] = point()
        if i % 5 == 0:
            geometry["associated_handles"] = rng.choice([["missing"], ["C2", "C2", "L1", "C4"]])
        row = {"handle": f"D{i:X}", "type": f"AcDb{kind}Dimension", "geometry": geometry}
        if i % 2:
            x, y, _ = point()
            row["bbox"] = [x - 2, y - 2, x + 2, y + 2]
        rows.append(row)
    rng.shuffle(rows)
    return rows


@pytest.mark.parametrize("seed,detail", [(0, "full"), (9823, "summary"), (70319, "none")])
def test_shortlist_matches_complete_ordered_response_on_mixed_targets(tmp_path, monkeypatch, seed, detail):
    db = _seed(tmp_path, _varied_rows(seed), topology_detail=detail)
    for tolerance in (0, 1e-3, 25.0):
        actual = binding.bind_all_dimensions(db, tolerance)
        with monkeypatch.context() as changes:
            changes.setattr(binding, "_rank_candidates", _rank_all)
            reference = binding.bind_all_dimensions(db, tolerance)
        assert _digest(actual) == _digest(reference)


def test_later_subdecimal_advantage_cannot_break_a_rounded_tie(tmp_path):
    rows = fixture("ambiguous", 13, 1)
    rows[-1]["bbox"] = [-1, -1, 1, 1]
    for row in rows[:-1]:
        # B would outrank 1 through A on a raw score. C wins after rounding.
        x = {"B": 30.0, "C": 29.96, "D": 30.04}.get(row["handle"], 30.01)
        row["geometry"]["center"] = [x, 0, 0]
        row["bbox"] = [x - 5, -5, x + 5, 5]
    db = _seed(tmp_path, rows)
    item = binding.bind_all_dimensions(db)["data"]["bindings"][0]
    assert item["evidence"]["candidate_count"] == 13
    assert [c["handle"] for c in item["candidate_targets"]] == ["C", *list("123456789")]
    assert [c["score"] for c in item["candidate_targets"]] == [0.7876] + [0.7875] * 9


@pytest.mark.parametrize("case", ["native", "unassociated", "stale", "ambiguous", "ties", "saturated"])
def test_only_visible_candidates_materialize_evidence(tmp_path, monkeypatch, case):
    rows = fixture("unassociated" if case == "saturated" else case, 48, 4)
    if case == "saturated":
        for row in rows[:48]:
            row["geometry"]["center"] = [0, 0, 0]
            row["bbox"] = [-5, -5, 5, 5]
    db = _seed(tmp_path, rows)
    materialized = []
    full = binding._candidate_for_circle

    def tracked(dimension, target, tolerance, associated):
        materialized.append((dimension["dimension_handle"], target.handle))
        return full(dimension, target, tolerance, associated)

    monkeypatch.setattr(binding, "_candidate_for_circle", tracked)
    items = binding.bind_all_dimensions(db)["data"]["bindings"]
    count = {"native": 1, "ties": 16}.get(case, 48)
    assert len(items) == 4 and all(row["evidence"]["candidate_count"] == count for row in items)
    returned = [(row["dimension_handle"], c["handle"]) for row in items for c in row["candidate_targets"]]
    assert len(returned) == 4 * min(10, count)
    assert sorted(materialized) == sorted(returned)
    if case == "saturated":
        assert [c["score"] for c in items[0]["candidate_targets"]] == [1.0] * 10
        assert [c["handle"] for c in items[0]["candidate_targets"]] == sorted(row["handle"] for row in rows[:48])[:10]
