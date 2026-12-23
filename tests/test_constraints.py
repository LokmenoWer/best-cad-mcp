from src.cad_database import CADDatabase
from src.cad_understanding.constraints import check_constraint_satisfaction, extract_drawing_constraints, get_constraints
from src.cad_understanding.dimension_binding import bind_dimension_to_geometry


def make_db(tmp_path):
    db = CADDatabase(str(tmp_path / "cad.db"))
    db.configure_context(workspace_root=str(tmp_path), conversation_id="conv", thread_id="thread")
    return db


def test_extract_constraints_for_basic_geometry(tmp_path):
    db = make_db(tmp_path)
    db.upsert_entity(
        "C1",
        "Circle",
        "AcDbCircle",
        geometry={"center": [0, 0, 0], "radius": 5},
        bbox=(-5, -5, 5, 5),
    )
    db.upsert_entity(
        "L1",
        "Line",
        "AcDbLine",
        geometry={"start": [0, 0, 0], "end": [10, 0, 0]},
        bbox=(0, 0, 10, 0),
    )
    db.upsert_entity(
        "L2",
        "Line",
        "AcDbLine",
        geometry={"start": [0, 5, 0], "end": [10, 5, 0]},
        bbox=(0, 5, 10, 5),
    )
    db.upsert_entity(
        "P1",
        "Polyline",
        "AcDbPolyline",
        geometry={"vertices": [[0, 0, 0], [1, 0, 0], [1, 1, 0]], "closed": True},
        bbox=(0, 0, 1, 1),
    )

    result = extract_drawing_constraints(database=db)
    constraints = get_constraints(database=db)["data"]["constraints"]
    types = {item["constraint_type"] for item in constraints}

    assert result["ok"] is True
    assert {"radius", "diameter", "distance", "parallel", "closed_profile"}.issubset(types)
    assert all(item["status"] in {"satisfied", "unknown"} for item in constraints)


def test_compact_constraint_results_preserve_full_cached_set(tmp_path):
    db = make_db(tmp_path)
    db.upsert_entity("C", "Circle", "AcDbCircle", geometry={"center": [0, 0, 0], "radius": 5})
    db.upsert_entity("D", "Dimension", "AcDbRadialDimension",
                     geometry={"measurement": 5, "associated_handles": ["C"], "text_override": "R7"})
    db.upsert_entity("E", "Dimension", "AcDbAlignedDimension", geometry={"measurement": 12})
    for operation in (extract_drawing_constraints, check_constraint_satisfaction):
        summary = operation(database=db, detail="summary")
        issues = operation(database=db, detail="issues")
        full = get_constraints(database=db)["data"]["constraints"]
        assert not summary["data"]["constraints"] and not summary["handles"] and not summary["warnings"]
        assert summary["data"]["status_counts"] == issues["data"]["status_counts"]
        assert summary["data"]["total_count"] == len(full) > 2
        assert {item["status"] for item in issues["data"]["constraints"]} == {"unknown", "violated"}
        assert len(issues["data"]["constraints"]) == 2


def test_radial_dimension_binds_to_circle(tmp_path):
    db = make_db(tmp_path)
    db.upsert_entity(
        "C1",
        "Circle",
        "AcDbCircle",
        geometry={"center": [0, 0, 0], "radius": 5},
        bbox=(-5, -5, 5, 5),
    )
    db.upsert_entity(
        "D1",
        "RadialDimension",
        "AcDbRadialDimension",
        geometry={"measurement": 5, "center": [0, 0, 0]},
        bbox=(-2, -2, 8, 8),
    )

    result = bind_dimension_to_geometry("D1", database=db)
    binding = result["data"]["binding"]

    assert result["ok"] is True
    assert binding["status"] == "bound"
    assert binding["best_target"]["handle"] == "C1"
    assert binding["best_target"]["primitive_key"]


def test_diameter_dimension_binds_to_circle(tmp_path):
    db = make_db(tmp_path)
    db.upsert_entity(
        "C1",
        "Circle",
        "AcDbCircle",
        geometry={"center": [0, 0, 0], "radius": 5},
        bbox=(-5, -5, 5, 5),
    )
    db.upsert_entity(
        "D1",
        "DiametricDimension",
        "AcDbDiametricDimension",
        geometry={"measurement": 10},
        bbox=(-6, -6, 6, 6),
    )

    binding = bind_dimension_to_geometry("D1", database=db)["data"]["binding"]

    assert binding["status"] == "bound"
    assert binding["best_target"]["actual"] == 10


def test_unassociated_slot_does_not_bind_to_the_parallel_edges(tmp_path):
    db = make_db(tmp_path)
    for handle, y in [("ECB", 296), ("ECE", 308)]:
        db.upsert_entity(handle, "Line", "AcDbLine", geometry={"start": [154, y], "end": [248, y]})
    db.upsert_entity("ED1", "Arc", "AcDbArc", geometry={
        "center": [248, 302], "radius": 6, "start_angle": 270, "end_angle": 90, "angle_unit": "degree",
        "normal": [0, 0, 1],
    })
    db.upsert_entity("107B", "AlignedDimension", "AcDbAlignedDimension", geometry={
        "measurement": 100, "linear_scale_factor": 1, "text_override": "100 H14",
        "extension_line_1_point": [154, 302], "extension_line_2_point": [254, 302],
    })
    refs = [{"handle": "ECB", "snap": "start"}, {"handle": "ED1", "snap": "max"}]
    result = bind_dimension_to_geometry("107B", db, feature_refs=refs)["data"]["binding"]
    assert result["status"] == "bound" and result["best_target"]["actual"] == 100
    assert bind_dimension_to_geometry("107B", db)["data"]["binding"]["status"] == "ambiguous"
    refs[0]["handle"] = "missing"
    assert bind_dimension_to_geometry("107B", db, feature_refs=refs)["data"]["binding"]["status"] == "unbound"


def test_linear_dimension_binds_to_line(tmp_path):
    db = make_db(tmp_path)
    db.upsert_entity(
        "L1",
        "Line",
        "AcDbLine",
        geometry={"start": [0, 0, 0], "end": [10, 0, 0]},
        bbox=(0, 0, 10, 0),
    )
    db.upsert_entity(
        "D1",
        "LinearDimension",
        "AcDbRotatedDimension",
        geometry={
            "measurement": 10,
            "extension_line_1_point": [0, 0, 0],
            "extension_line_2_point": [10, 0, 0],
        },
        bbox=(0, -2, 10, 2),
    )

    binding = bind_dimension_to_geometry("D1", database=db)["data"]["binding"]

    assert binding["status"] == "bound"
    assert binding["best_target"]["handle"] == "L1"


def test_ambiguous_dimension_remains_unknown(tmp_path):
    db = make_db(tmp_path)
    for handle, x in [("C1", -10), ("C2", 10)]:
        db.upsert_entity(
            handle,
            "Circle",
            "AcDbCircle",
            geometry={"center": [x, 0, 0], "radius": 5},
            bbox=(x - 5, -5, x + 5, 5),
        )
    db.upsert_entity(
        "D1",
        "RadialDimension",
        "AcDbRadialDimension",
        geometry={"measurement": 5},
        bbox=(-2, -2, 2, 2),
    )

    binding = bind_dimension_to_geometry("D1", database=db)["data"]["binding"]

    assert binding["status"] == "ambiguous"


def test_text_override_mismatch_creates_violated_constraint(tmp_path):
    db = make_db(tmp_path)
    db.upsert_entity(
        "C1",
        "Circle",
        "AcDbCircle",
        geometry={"center": [0, 0, 0], "radius": 5},
        bbox=(-5, -5, 5, 5),
    )
    db.upsert_entity(
        "D1",
        "RadialDimension",
        "AcDbRadialDimension",
        geometry={"measurement": 5, "text_override": "R6"},
        bbox=(-2, -2, 8, 8),
    )

    extract_drawing_constraints(database=db)
    constraints = get_constraints(database=db)["data"]["constraints"]
    dim_constraints = [item for item in constraints if item["source"].startswith("dimension:")]

    assert dim_constraints[0]["status"] == "violated"
    assert dim_constraints[0]["value"] == 6
    assert dim_constraints[0]["actual"] == 5


def test_proposed_scale_uses_the_bound_circle_center_in_either_handle_order(tmp_path):
    from src.cad_understanding.constraints import propose_constraint_repair_plan
    from src.cad_understanding.plan import dry_run_cad_plan

    db = make_db(tmp_path)
    for x, circle, dimension in ((30, "C1", "D1"), (120, "F2", "D2")):
        db.upsert_entity(
            circle, "Circle", "AcDbCircle", geometry={"center": [x, 40, 0], "radius": 5},
            bbox=(x-5, 35, x+5, 45),
        )
        db.upsert_entity(
            dimension, "RadialDimension", "AcDbRadialDimension",
            geometry={"measurement": 5, "text_override": "R6", "associated_handles": [circle]},
            bbox=(x, 40, x+8, 48),
        )
    assert extract_drawing_constraints(database=db)["ok"]
    repair = propose_constraint_repair_plan(database=db)["data"]["plan"]
    assert dry_run_cad_plan(repair)["ok"], repair
    assert len(repair["steps"]) == 2
    for step in repair["steps"]:
        assert step["op"] == "scale_entity"
        target = step["args"]["handle"]
        assert step["args"]["base_point"] == [{"C1": 30, "F2": 120}[target], 40, 0]
        assert step["args"]["scale"] == 1.2
        assert step["postconditions"][0] == {"type": "radius", "target": target, "value": 6, "tolerance": 0.001}


def test_ambiguous_repairs_do_not_move_an_entity_to_a_placeholder(tmp_path, monkeypatch):
    from src.cad_understanding import constraints

    db = make_db(tmp_path)
    db.upsert_entity("C1", "Circle", "AcDbCircle", geometry={"center": [30, 40, 0], "radius": 5})
    ambiguous = [
        {"constraint_id": kind, "constraint_type": kind, "target_handles": ["A1", "C1"],
         "status": "violated", "value": 10, "actual": 5}
        for kind in ("distance", "concentric", "radius", "diameter")
    ]
    monkeypatch.setattr(constraints, "_read_constraints", lambda _: ambiguous)
    repair = constraints.propose_constraint_repair_plan(database=db)["data"]["plan"]
    assert not repair["steps"] and not repair["dry_run_available"]
    assert len(repair["alternatives"]) == len(ambiguous)
