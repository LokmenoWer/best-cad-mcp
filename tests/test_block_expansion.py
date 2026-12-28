"""Regression tests for read-only block expansion and effective area."""
from __future__ import annotations

import builtins
import math
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.cad_block_geometry import BlockExpansionEngine, summarize_area
from src.cad_tools import query_tools


class Space:
    def __init__(self, entities):
        self.entities = list(entities)
        self.Count = len(self.entities)

    def Item(self, index):
        return self.entities[index]


class Blocks:
    def __init__(self, definitions):
        self.definitions = definitions

    def Item(self, name):
        if name not in self.definitions:
            raise KeyError(name)
        return self.definitions[name]


def entity(object_name, handle, **properties):
    values = {
        "ObjectName": object_name,
        "Handle": handle,
        "Layer": "0",
        "Color": 256,
        "Linetype": "ByLayer",
    }
    values.update(properties)
    return SimpleNamespace(**values)


def rectangle(handle="R", x=0.0, y=0.0, width=10.0, height=10.0, **properties):
    return entity(
        "AcDbPolyline", handle,
        Coordinates=(x, y, x + width, y, x + width, y + height, x, y + height),
        Closed=True, Normal=(0.0, 0.0, 1.0), Elevation=0.0,
        GetBulge=lambda index: 0.0,
        **properties,
    )


def reference(handle, name, point=(0.0, 0.0, 0.0), **properties):
    values = {
        "Name": name,
        "EffectiveName": name,
        "InsertionPoint": point,
        "XScaleFactor": 1.0,
        "YScaleFactor": 1.0,
        "ZScaleFactor": 1.0,
        "Rotation": 0.0,
        "Normal": (0.0, 0.0, 1.0),
    }
    values.update(properties)
    return entity("AcDbBlockReference", handle, **values)


def block(name, entities, **properties):
    return BlockDefinition(entities, **properties)


class BlockDefinition(Space):
    def __init__(self, entities, **properties):
        super().__init__(entities)
        self.Origin = properties.get("Origin", (0.0, 0.0, 0.0))
        self.IsLayout = properties.get("IsLayout", False)
        self.IsXRef = properties.get("IsXRef", False)


def document(model_entities, definitions=None):
    return SimpleNamespace(ModelSpace=Space(model_entities), Blocks=Blocks(definitions or {}))


def test_default_query_keeps_top_level_insert_and_never_explodes():
    insert = reference("I1", "COLUMN")
    insert.Explode = lambda: pytest.fail("Explode must not be called")
    result = BlockExpansionEngine(document([rectangle(), insert], {"COLUMN": block("COLUMN", [])})).expand()

    assert result["success"] is True
    assert len(result["entities"]) == 2
    assert result["stats"]["top_level_block_references"] == 1
    assert result["entities"][1]["type"] == "AcDbBlockReference"
    assert result["entities"][1]["is_virtual"] is False


def test_recursive_expansion_applies_transform_and_byblock_inheritance():
    definition = block("COLUMN", [rectangle("R1", width=10, height=20, Color=0, Linetype="ByBlock")])
    insert = reference(
        "I1", "COLUMN", point=(100, 200, 0), XScaleFactor=2.0,
        Rotation=math.pi / 2, Layer="STRUCT", Color=5, Linetype="Continuous",
    )
    result = BlockExpansionEngine(document([insert], {"COLUMN": definition})).expand(
        expand_blocks=True, chord_tolerance=0.01,
    )

    assert len(result["entities"]) == 1
    virtual = result["entities"][0]
    assert virtual["handle"] == virtual["root_insert_handle"] == "I1"
    assert virtual["source_handle"] == "R1"
    assert virtual["block_path"] == ["COLUMN"]
    assert virtual["layer"] == "STRUCT"
    assert virtual["color"] == 5
    assert virtual["linetype"] == "Continuous"
    assert virtual["area"] == pytest.approx(400.0)
    points = virtual["paths"][0]["points"]
    assert min(p[0] for p in points) == pytest.approx(80.0)
    assert max(p[0] for p in points) == pytest.approx(100.0)
    assert min(p[1] for p in points) == pytest.approx(200.0)
    assert max(p[1] for p in points) == pytest.approx(220.0)


def test_nested_blocks_preserve_root_handle_and_dynamic_anonymous_name():
    inner = block("*U54", [rectangle("R1")])
    dynamic = reference("I2", "*U54", EffectiveName="DYNAMIC_COLUMN")
    outer = block("OUTER", [dynamic])
    root = reference("I1", "OUTER")
    result = BlockExpansionEngine(document([root], {"OUTER": outer, "*U54": inner})).expand(expand_blocks=True)

    virtual = result["entities"][0]
    assert virtual["root_insert_handle"] == "I1"
    assert virtual["block_path"] == ["OUTER", "DYNAMIC_COLUMN"]
    assert virtual["is_anonymous"] is True
    assert result["stats"]["expanded_blocks"] == 2
    assert result["stats"]["anonymous_blocks"] == 1


def test_layer_filter_and_title_block_exclusion_are_effective():
    definitions = {
        "COLUMN": block("COLUMN", [rectangle("R1")]),
        "TITLE": block("TITLE", [rectangle("R2", width=100)]),
    }
    inserts = [
        reference("I1", "COLUMN", Layer="STRUCT"),
        reference("I2", "TITLE", point=(200, 0, 0), Layer="SHEET"),
    ]
    result = BlockExpansionEngine(document(inserts, definitions)).expand(
        expand_blocks=True, layers=["struct"], exclude_blocks=["title*"],
    )

    assert [item["root_insert_handle"] for item in result["entities"]] == ["I1"]
    assert result["stats"]["skipped_blocks"] == 1


def test_cycle_guard_and_depth_limit_return_warnings_without_recursing_forever():
    definitions = {
        "A": block("A", [rectangle("R1"), reference("IB", "B")]),
        "B": block("B", [reference("IA", "A")]),
    }
    result = BlockExpansionEngine(document([reference("I1", "A")], definitions)).expand(expand_blocks=True)

    assert len(result["entities"]) == 1
    assert any("Cyclic block reference" in warning for warning in result["warnings"])

    limited = BlockExpansionEngine(document([reference("I1", "A")], definitions)).expand(
        expand_blocks=True, max_depth=1,
    )
    assert any("Maximum block depth" in warning for warning in limited["warnings"])


def test_layout_xref_and_dimension_blocks_are_skipped():
    definitions = {
        "L": block("L", [rectangle("R1")], IsLayout=True),
        "X": block("X", [rectangle("R2")], IsXRef=True),
        "*D1": block("*D1", [rectangle("R3")]),
    }
    model = [reference("IL", "L"), reference("IX", "X"), reference("ID", "*D1")]
    result = BlockExpansionEngine(document(model, definitions)).expand(expand_blocks=True)

    assert result["entities"] == []
    assert result["stats"]["skipped_blocks"] == 3


def test_same_definition_at_different_positions_is_not_deduplicated():
    definitions = {"COLUMN": block("COLUMN", [rectangle("R1")])}
    model = [
        rectangle("TOP"),
        reference("I1", "COLUMN"),
        reference("I2", "COLUMN", point=(100, 0, 0)),
    ]
    expanded = BlockExpansionEngine(document(model, definitions)).expand(
        expand_blocks=True, chord_tolerance=0.01,
    )
    area = summarize_area(expanded["entities"])

    assert expanded["stats"]["expanded_blocks"] == 2
    assert area["raw_sum_area"] == pytest.approx(300.0)
    assert area["effective_union_area"] == pytest.approx(200.0)
    assert area["overlap_area"] == pytest.approx(100.0)
    metric = summarize_area(expanded["entities"], unit_to_meters=0.001)
    assert metric["raw_sum_area_m2"] == pytest.approx(0.0003)
    assert metric["effective_union_area_m2"] == pytest.approx(0.0002)


def test_handles_filter_and_entity_limit_are_reported():
    model = [rectangle("R1"), rectangle("R2", x=20), rectangle("R3", x=40)]
    selected = BlockExpansionEngine(document(model)).expand(handles=["R2"])
    limited = BlockExpansionEngine(document(model)).expand(max_entities=2)

    assert [item["handle"] for item in selected["entities"]] == ["R2"]
    assert len(limited["entities"]) == 2
    assert limited["truncated"] is True


def test_hatch_outer_inner_loops_and_composite_line_loop():
    outer = rectangle("OUTER", width=10, height=10)
    inner = rectangle("INNER", x=2, y=2, width=2, height=2)
    hatch = entity("AcDbHatch", "H1", NumberOfLoops=2, GetLoopAt=lambda index: ([outer], [inner])[index])
    lines = [
        entity("AcDbLine", "L1", StartPoint=(20, 0, 0), EndPoint=(25, 0, 0)),
        entity("AcDbLine", "L2", StartPoint=(25, 0, 0), EndPoint=(25, 5, 0)),
        entity("AcDbLine", "L3", StartPoint=(25, 5, 0), EndPoint=(20, 5, 0)),
        entity("AcDbLine", "L4", StartPoint=(20, 5, 0), EndPoint=(20, 0, 0)),
    ]
    composite = entity("AcDbHatch", "H2", NumberOfLoops=1, GetLoopAt=lambda index: lines)
    result = BlockExpansionEngine(document([hatch, composite])).expand()

    assert [item["area"] for item in result["entities"]] == pytest.approx([96.0, 25.0])
    assert summarize_area(result["entities"])["effective_union_area"] == pytest.approx(121.0)


def test_circle_ellipse_and_bulged_polyline_are_sampled_with_tolerance():
    circle = entity("AcDbCircle", "C1", Center=(0, 0, 0), Radius=10.0, Normal=(0, 0, 1))
    ellipse = entity(
        "AcDbEllipse", "E1", Center=(30, 0, 0), MajorAxis=(10, 0, 0), RadiusRatio=0.5,
        Normal=(0, 0, 1), StartParameter=0.0, EndParameter=2 * math.pi,
    )
    bulged = entity(
        "AcDbPolyline", "P1", Coordinates=(0, 0, 10, 0), Closed=True,
        Normal=(0, 0, 1), Elevation=0.0, GetBulge=lambda index: 1.0,
    )
    coarse = BlockExpansionEngine(document([circle, ellipse, bulged])).expand(chord_tolerance=0.5)
    fine = BlockExpansionEngine(document([circle, ellipse, bulged])).expand(chord_tolerance=0.001)

    assert coarse["entities"][0]["area"] == pytest.approx(math.pi * 100, rel=0.07)
    assert fine["entities"][0]["area"] == pytest.approx(math.pi * 100, rel=0.0002)
    assert fine["entities"][1]["area"] == pytest.approx(math.pi * 50, rel=0.0002)
    assert coarse["entities"][2]["area"] < fine["entities"][2]["area"]
    assert fine["entities"][2]["area"] == pytest.approx(math.pi * 25, rel=0.0003)


def test_shapely_fallback_still_returns_raw_area(monkeypatch):
    real_import = builtins.__import__

    def without_shapely(name, *args, **kwargs):
        if name.startswith("shapely"):
            raise ImportError("no shapely")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_shapely)
    entities = BlockExpansionEngine(document([rectangle()])).expand()["entities"]
    result = summarize_area(entities)

    assert result["raw_sum_area"] == pytest.approx(100.0)
    assert result["effective_union_area"] is None
    assert result["union_available"] is False
    assert "best-cad-mcp[geometry]" in result["warnings"][0]


def test_query_tools_return_compact_area_result_and_passthrough_filters():
    expanded = BlockExpansionEngine(document([rectangle("R1")])).expand()
    with patch.object(query_tools.ctrl, "get_effective_entities", return_value=expanded) as controller:
        result = query_tools.compute_effective_area(
            expand_blocks=True, layers=["WALL"], exclude_blocks=["TITLE"],
            handles=["I1"], max_depth=4, max_entities=50,
            chord_tolerance=0.05, unit_to_meters=0.001,
        )

    controller.assert_called_once_with(
        expand_blocks=True, layers=["WALL"], exclude_blocks=["TITLE"], handles=["I1"],
        max_depth=4, max_entities=50, chord_tolerance=0.05,
    )
    assert result["success"] is True
    assert "entities" not in result
    assert result["raw_sum_area"] == pytest.approx(100.0)
    assert result["effective_union_area"] == pytest.approx(100.0)
    assert result["expand_blocks"] is True


def test_invalid_tolerance_and_unit_are_actionable_errors():
    with pytest.raises(ValueError, match="chord_tolerance"):
        BlockExpansionEngine(document([])).expand(chord_tolerance=0)
    with pytest.raises(ValueError, match="unit_to_meters"):
        summarize_area([], unit_to_meters=-1)


def test_block_origin_and_ocs_elevation_are_applied_in_world_coordinates():
    definition = block(
        "COLUMN", [rectangle("R1", width=2, height=3)], Origin=(1.0, 1.0, 0.0),
    )
    insert = reference("I1", "COLUMN", point=(10, 20, 0))
    expanded = BlockExpansionEngine(document([insert], {"COLUMN": definition})).expand(expand_blocks=True)
    points = expanded["entities"][0]["paths"][0]["points"]
    assert min(point[0] for point in points) == pytest.approx(9.0)
    assert min(point[1] for point in points) == pytest.approx(19.0)

    elevated = rectangle("P1")
    elevated.Elevation = 7.0
    flat = BlockExpansionEngine(document([elevated])).expand()
    assert all(point[2] == pytest.approx(7.0) for point in flat["entities"][0]["paths"][0]["points"])

    tilted = entity("AcDbCircle", "C1", Center=(1, 2, 3), Radius=2.0, Normal=(0, 1, 0))
    circle = BlockExpansionEngine(document([tilted])).expand(chord_tolerance=0.01)
    assert all(point[1] == pytest.approx(2.0) for point in circle["entities"][0]["paths"][0]["points"])
    assert circle["entities"][0]["area"] == pytest.approx(0.0)


def test_entity_read_errors_are_isolated_and_reported():
    class BrokenSpace(Space):
        def Item(self, index):
            if index == 0:
                raise RuntimeError("bad COM entity")
            return super().Item(index)

    doc = document([rectangle("R1")])
    doc.ModelSpace = BrokenSpace([object(), rectangle("R2")])
    result = BlockExpansionEngine(doc).expand()

    assert [item["handle"] for item in result["entities"]] == ["R2"]
    assert result["errors"] == [{"handle": "", "error": "bad COM entity"}]


@pytest.mark.parametrize(
    "neighbour",
    [
        rectangle("EDGE", x=2, y=0, width=1, height=1),  # shares part of the right edge
        rectangle("CORNER", x=2, y=2, width=1, height=1),  # first vertex is the shared corner
    ],
    ids=["shared-edge", "shared-corner"],
)
def test_adjacent_hatch_loops_are_not_treated_as_holes(neighbour):
    outer = rectangle("OUTER", width=2, height=2)
    hatch = entity("AcDbHatch", "H", NumberOfLoops=2, GetLoopAt=lambda index: ([outer], [neighbour])[index])
    result = BlockExpansionEngine(document([hatch])).expand()

    assert result["entities"][0]["area"] == pytest.approx(5.0)


def test_rotated_concave_hatch_keeps_both_sides_of_shared_edge():
    # At 180 degrees, roundoff splits the shared edge into nearly identical Y levels.
    right = rectangle("R", x=1, y=-2, width=2, height=3)
    left = entity(
        "AcDbPolyline", "L", Closed=True, GetBulge=lambda _: 0.0,
        Coordinates=(0, 0, 1, 0, 1, 1, 3, 1, 3, 2, 0, 2),
    )
    hatch = entity("AcDbHatch", "H", NumberOfLoops=2, GetLoopAt=lambda i: ([right], [left])[i])
    insert = reference("I", "PAIR", Rotation=math.pi)
    doc = document([insert], {"PAIR": block("PAIR", [hatch])})
    result = BlockExpansionEngine(doc).expand(expand_blocks=True)

    assert result["entities"][0]["area"] == pytest.approx(10.0)
    assert summarize_area(result["entities"])["effective_union_area"] == pytest.approx(10.0)


def test_concave_hole_with_thin_spine_inside_circle():
    # The C fits inside the circle, but its thin spine lies beyond a sampled chord.
    outer = entity("AcDbCircle", "O", Center=(0, 0, 0), Radius=10.0)
    hole = entity(
        "AcDbPolyline", "C", Closed=True, GetBulge=lambda _: 0.0,
        Coordinates=(5, -0.9, 5, -0.5, -9.93, -0.5, -9.93, 0.5, 5, 0.5, 5, 0.9, -9.95, 0.9, -9.95, -0.9),
    )
    hatch = entity("AcDbHatch", "H", NumberOfLoops=2, GetLoopAt=lambda i: ([outer], [hole])[i])
    circle, filled = BlockExpansionEngine(document([outer, hatch])).expand()["entities"]

    hole_area = 2 * 14.95 * 0.4 + 0.02 * 1.0
    assert filled["area"] == pytest.approx(circle["area"] - hole_area)
    assert summarize_area([filled])["effective_union_area"] == pytest.approx(filled["area"], abs=0.1)


def test_hole_touching_the_outer_boundary_is_still_subtracted():
    outer = rectangle("OUTER", width=10, height=10)
    notch = rectangle("NOTCH", x=0, y=0, width=2, height=2)  # inside, sharing the outer corner
    hatch = entity("AcDbHatch", "H", NumberOfLoops=2, GetLoopAt=lambda index: ([outer], [notch])[index])
    result = BlockExpansionEngine(document([hatch])).expand()

    assert result["entities"][0]["area"] == pytest.approx(96.0)


def test_tangent_curved_hole_not_added_as_separate_region():
    outer = entity('AcDbCircle', 'O', Center=(0.0, 0.0, 0.0), Radius=10.0, Normal=(0.0, 0.0, 1.0))
    hole = entity('AcDbPolyline', 'I', Coordinates=(10.0, 0.0, -9.8, 0.0), Closed=True,
                  Normal=(0.0, 0.0, 1.0), Elevation=0.0, GetBulge=lambda _: 1.0)
    hatch = entity('AcDbHatch', 'H', NumberOfLoops=2, GetLoopAt=lambda i: ([outer], [hole])[i])
    result = BlockExpansionEngine(document([hatch])).expand()
    assert result['entities'][0]['area'] == pytest.approx(5.864031504601201)
    summary = summarize_area(result['entities'])
    if summary['union_available']:
        assert summary['effective_union_area'] == pytest.approx(5.946678991339361)


def test_dense_shared_boundary_needs_one_point_location_scan(monkeypatch):
    from src import cad_block_geometry as geometry
    n = 4000
    def polygon(name, height):
        points = [(i / n * 10, 0.0) for i in range(n + 1)] + [(10.0, height), (0.0, height)]
        return entity('AcDbPolyline', name, Coordinates=tuple(v for p in points for v in p), Closed=True,
                      Normal=(0.0, 0.0, 1.0), Elevation=0.0, GetBulge=lambda _: 0.0)
    outer, hole = polygon('O', 10.0), polygon('I', 2.0)
    hatch = entity('AcDbHatch', 'H', NumberOfLoops=2, GetLoopAt=lambda i: ([outer], [hole])[i])
    real = geometry._point_location
    calls = []
    def count(point, polygon):
        calls.append(point)
        return real(point, polygon)
    monkeypatch.setattr(geometry, '_point_location', count)
    result = BlockExpansionEngine(document([hatch])).expand(max_entities=1)
    assert result['entities'][0]['area'] == pytest.approx(80.0)
    assert len(calls) == 1
