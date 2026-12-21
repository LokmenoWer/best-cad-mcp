"""CADPlan dependency reporting and handle lifetimes, without a running CAD application."""

import pytest

from src.cad_understanding.plan import dry_run_cad_plan, validate_cad_plan
from src.cad_understanding.plan_graph import failure_impact


def circle(output, radius):
    return {
        "op": "draw_circle",
        "args": {"center_x": 0, "center_y": 0, "radius": radius},
        "save_as": output,
    }


def errors(plan):
    result = validate_cad_plan(plan)
    assert not result["ok"]
    return {error["path"]: error["message"] for error in result["data"]["errors"]}


def test_dry_run_combines_declared_and_inferred_edges_and_reports_failure_scope():
    plan = {
        "steps": [
            circle("$rim", 10),
            circle("$bore", 5),
            {
                "step_id": "copy",
                "depends_on": ["step_1"],
                "op": "copy_entity",
                "args": {"handle": "$rim"},
                "save_as": "$trial",
                "postconditions": [
                    {"type": "exists", "target": ["$trial", "$bore"]},
                ],
            },
            {
                "step_id": "offset",
                "op": "offset_entity",
                "depends_on": ["step_2"],
                "args": {"handle": "$trial", "distance": 1},
                "save_as": "$edges",
            },
            {"op": "delete_entities", "args": {"handles": "$edges"}},
            circle("$independent", 20),
        ]
    }
    preview = dry_run_cad_plan(plan)
    assert preview["ok"], preview
    graph = preview["data"]["dependency_graph"]
    # The copy checks its own output, uses the rim twice and reads the bore only in a check.
    assert [node["depends_on"] for node in graph] == [
        [], [], ["step_1", "step_2"], ["step_2", "copy"], ["offset"], []
    ]
    assert [node["output"] for node in graph] == ["handle", "handle", "handle", "handles", "none", "handle"]
    assert failure_impact(graph, "step_1") == {
        "failed_step_id": "step_1",
        "dependent_steps": ["copy", "offset", "step_5"],
        "not_run": ["step_2", "copy", "offset", "step_5", "step_6"],
    }
    assert failure_impact(graph, "step_6") == {"failed_step_id": "step_6", "dependent_steps": [], "not_run": []}


@pytest.mark.parametrize("deleted", ["$scaled", "$moved", "AB", "$selection"])
def test_delete_invalidates_native_handle_variables_and_all_in_place_aliases(deleted):
    plan = {
        "variables": {"original": "aB", "selection": ["ab", "FF"]},
        "steps": [
            {
                "op": "move_entity",
                "args": {"handle": "$original", "from_point": [0, 0], "to_point": [1, 2]},
                "save_as": "$moved",
            },
            {
                "op": "scale_entity",
                "args": {"handle": "$moved", "base_point": [1, 2], "scale": 2},
                "save_as": "$scaled",
            },
            {
                "step_id": "remove",
                "op": "delete_entities",
                "args": {"handles": "$selection" if deleted == "$selection" else [deleted]},
            },
            {"op": "copy_entity", "args": {"handle": "$scaled"}},
        ],
        "preserve": [{"target": "ab", "properties": ["center"]}],
        "postconditions": [{"type": "exists", "target": "$moved"}],
        "bindings": {"rim": "$original", "second": "Ab", "last": "$scaled"},
    }
    rejected = errors(plan)
    assert set(rejected) == {
        "steps[3].args.handle",
        "preserve[0].target",
        "postconditions[0].target",
        "bindings.rim",
        "bindings.second",
        "bindings.last",
    }
    assert all("remove" in message for message in rejected.values())


def test_an_in_place_edit_keeps_the_identity_of_a_new_entity_until_delete():
    plan = {
        "steps": [
            circle("$rim", 5),
            {"op": "rotate_entity", "args": {"handle": "$rim", "base_point": [0, 0], "angle": 45}, "save_as": "$rot"},
            {
                "op": "delete_entity",
                "args": {"handle": "$rot"},
                "postconditions": [{"type": "exists", "target": "$rim"}],
            },
        ],
        "bindings": {"rim": "$rim"},
    }
    assert set(errors(plan)) == {"steps[2].postconditions[0].target", "bindings.rim"}


def test_future_handles_remain_distinct_even_when_validation_uses_the_same_placeholder():
    plan = {
        "steps": [
            circle("$first", 5),
            circle("$second", 10),
            {"op": "delete_entity", "args": {"handle": "$first"}},
        ],
        "bindings": {"rim": "$second"},
    }
    assert validate_cad_plan(plan)["ok"]
    plan["bindings"]["rim"] = "$first"
    assert set(errors(plan)) == {"bindings.rim"}


@pytest.mark.parametrize(
    ("op", "args"),
    [
        ("format_table", {"table_handle": "AB"}),
        ("edit_table_cell", {"table_handle": "AB", "row": 1, "col": 2, "text": "X"}),
        ("hatch_add_boundary", {"handle": "AB", "boundary_handles": ["FA"]}),
        ("set_entity_properties", {"handle": "AB", "layer": "OUTLINE"}),
        ("set_dimension_text_override", {"handle": "AB", "text": "X"}),
        ("set_dimension_text_position", {"handle": "AB", "text_x": 0, "text_y": 1}),
    ],
)
def test_non_transform_edits_alias_the_target_only(op, args):
    plan = {
        "steps": [
            {"op": op, "args": args, "save_as": "$edited"},
            {"op": "delete_entity", "args": {"handle": "$edited"}},
        ],
        "bindings": {"target": "ab", "other": "FA"},
    }
    assert set(errors(plan)) == {"bindings.target"}


@pytest.mark.parametrize(
    ("op", "options"),
    [
        ("copy_entity", {}),
        ("mirror_entity", {"line_start": [0, 0], "line_end": [0, 1]}),
        ("offset_entity", {"distance": 1}),
        ("array_polar", {"count": 3, "fill_angle": 360, "center_x": 0, "center_y": 0}),
        ("array_rectangular", {"rows": 2, "columns": 1, "row_spacing": 5, "column_spacing": 5}),
    ],
)
def test_deleting_a_generated_copy_or_array_leaves_the_source_alive(op, options):
    plan = {
        "steps": [
            {"op": op, "args": {"handle": "AB", **options}, "save_as": "$created"},
            {"op": "delete_entities", "args": {"handles": "$created"}},
        ],
        "bindings": {"source": "AB"},
    }
    result = validate_cad_plan(plan)
    assert result["ok"], result
