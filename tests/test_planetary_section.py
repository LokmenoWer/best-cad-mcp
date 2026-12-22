"""Offline CADPlan, fit and annotation checks for the P-018 axial section."""

import runpy
from itertools import combinations
from math import cos, dist, radians, sin
from pathlib import Path

import pytest


section_steps = runpy.run_path(str(Path(__file__).parents[1] / "examples" / "planetary-drive" / "section.py"))[
    "section_steps"
]
STEPS = section_steps()
BY_NAME = {s["step_id"].removeprefix("sec_"): s["args"] for s in STEPS}


def vertices(args):
    points = args["points"]
    return list(zip(points[::2], points[1::2], strict=True))


def segment(args):
    return (args["start_x"], args["start_y"]), (args["end_x"], args["end_y"])


def center(args):
    return args["center_x"], args["center_y"]


def test_section_is_an_independent_cad_plan_with_native_hatch_loops():
    from src.cad_understanding.plan import dry_run_cad_plan

    assert section_steps() == STEPS
    assert len(BY_NAME) == len(STEPS)
    for step in STEPS:
        assert step["step_id"].startswith("sec_")
        assert step["save_as"] == "$" + step["step_id"]
    preview = dry_run_cad_plan({"units": "mm", "steps": STEPS})
    assert preview["ok"], preview
    assert preview["data"]["unresolved_by_step"] == {}
    assert len(preview["data"]["steps"]) == len(STEPS)

    patterns = set()
    for i, hatch in enumerate(STEPS):
        if hatch["op"] != "add_hatch":
            continue
        outline = STEPS[i - 1]
        assert outline["op"] == "draw_polyline" and outline["args"]["closed"]
        assert hatch["args"]["associativity"] and hatch["args"]["layer"] == "P-HATCH"
        assert hatch["args"]["boundary_handles"] == [outline["save_as"]]
        assert hatch["depends_on"] == [outline["step_id"]]
        patterns.add(hatch["args"]["pattern_name"])
    assert patterns == {"ANSI31", "ANSI32"}


def test_section_geometry_has_no_crossing_profiles_or_coincident_edges():
    geometry = pytest.importorskip("shapely.geometry")
    solids, edges = {}, {}
    for step in STEPS:
        name, args = step["step_id"], step["args"]
        if step["op"] == "draw_polyline":
            points = vertices(args)
            assert len(set(points)) == len(points) and args["closed"]
            polygon = geometry.Polygon(points)
            assert polygon.is_valid and polygon.area > 0, name
            solids[name] = polygon
            edges[name] = polygon.boundary
        elif step["op"] == "draw_line":
            edges[name] = geometry.LineString(segment(args))
            assert edges[name].length > 0, name

    for a, b in combinations(solids, 2):
        assert solids[a].intersection(solids[b]).area < 1e-8, (a, b)
    for a, b in combinations(edges, 2):
        assert edges[a].intersection(edges[b]).length < 1e-8, (a, b)


def test_cover_registers_gear_clearances_and_shaft_stations():
    assert segment(BY_NAME["shaft_axis"]) == ((153, 184), (267, 184))
    assert BY_NAME["pin_axis"]["start_y"] == 184 + 19.5
    pin = [y for x, y in vertices(BY_NAME["pin"]) if x == 210 + 11.5]
    assert sorted(pin) == [184 + 19.5 - 4, 184 + 19.5 + 4]
    assert min(y for _, y in vertices(BY_NAME["planet_foot"])) - BY_NAME["sun_upper_2"]["start_y"] == 0.25
    assert BY_NAME["ring_upper_1"]["start_y"] - BY_NAME["planet_tip_2"]["start_y"] == 0.25
    assert BY_NAME["ring_lower_1"]["start_y"] == 184 - 29
    assert BY_NAME["back_planet_2"]["start_y"] == 184 - 19.5 / 2 - 11.5
    for side, sign in (("upper", 1), ("lower", -1)):
        cover = {(y - 184) * sign for _, y in vertices(BY_NAME["cover_" + side])}
        assert (min(cover), max(cover)) == (40 / 2, 116 / 2)
        assert 54 / 2 in cover
        assert (210 - 17, 184 + sign * 34) in vertices(BY_NAME["housing_" + side])
        bolt = BY_NAME[f"bolt_{side}_right_axis"]
        assert bolt["start_y"] == pytest.approx(184 + sign * 42 * cos(radians(22.5)))


@pytest.mark.parametrize("bearing", ("input", "output"))
@pytest.mark.parametrize("side", ("upper", "lower"))
def test_each_rolling_element_clears_two_continuous_raceways(bearing, side):
    station = f"{bearing}_{side}"
    ball = BY_NAME[station + "_ball"]
    for name in ("inner", "outer"):
        race = f"{station}_{name}"
        arc = BY_NAME[race + "_race"]
        assert center(arc) == center(ball)
        assert arc["radius"] - ball["radius"] == pytest.approx(0.18)
        tips = [segment(BY_NAME[f"{race}_{edge}_1"])[1] for edge in ("left", "right")]
        for degrees in (arc["start_angle"], arc["end_angle"]):
            theta = radians(degrees)
            x, y = center(arc)
            end = x + arc["radius"] * cos(theta), y + arc["radius"] * sin(theta)
            assert min(dist(end, tip) for tip in tips) < 1e-6


def test_sheet_clearances_and_numbered_leaders_point_to_the_bom_parts():
    dims = [s["args"] for s in STEPS if s["op"] == "add_linear_dimension"]
    assert {d["x2"] - d["x1"] for d in dims} == {57, 108}
    assert all(d["y1"] == d["y2"] and 113 <= d["text_y"] <= 254 for d in dims)
    assert [s["args"]["text"] for s in STEPS if s["op"] == "draw_text"] == ["05", "06", "07"]
    assert center(BY_NAME["item_07_mark"]) == center(BY_NAME["output_lower_ball"])
    for number, part in (("05", "carrier_cap"), ("06", "output_shaft"), ("07", None)):
        name = "item_" + number
        bubble, marker = BY_NAME[name], BY_NAME[name + "_mark"]
        x, y = center(bubble)
        radius = bubble["radius"]
        assert 148 + radius <= x <= 272 - radius and 113 + radius <= y <= 254 - radius
        start, elbow = segment(BY_NAME[name + "_leader_0"])
        bend, end = segment(BY_NAME[name + "_leader_1"])
        assert bend == elbow and bend[1] == end[1]
        assert dist(start, center(marker)) == pytest.approx(marker["radius"], abs=1e-6)
        assert dist(end, center(bubble)) == pytest.approx(radius)
        if part:
            xs, ys = zip(*vertices(BY_NAME[part]))
            mx, my = center(marker)
            assert min(xs) < mx < max(xs) and min(ys) < my < max(ys)
