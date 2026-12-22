"""Geometry and clearance checks for the illustrated planetary drive, without AutoCAD."""

import runpy
from itertools import combinations
from math import acos, atan2, cos, dist, hypot, isclose, pi, radians, remainder, sin, tan, tau
from pathlib import Path

import pytest


MODULE = runpy.run_path(str(Path(__file__).parents[1] / "examples" / "planetary-drive" / "profiles.py"))
CENTERS = MODULE["CENTERS"]
PROFILES = MODULE["profiles"]()
PLANETS = ("planet_1", "planet_2", "planet_3")
TEETH = {"sun": 18, **dict.fromkeys(PLANETS, 21), "ring": 60}


def test_three_planets_share_both_pitch_circles():
    assert set(CENTERS) == set(PROFILES) == set(TEETH)
    assert CENTERS["sun"] == CENTERS["ring"] == (0, 0)
    for planet, degrees in zip(PLANETS, (90, 210, 330)):
        angle = radians(degrees)
        assert CENTERS[planet] == pytest.approx((19.5 * cos(angle), 19.5 * sin(angle)))
        assert hypot(*CENTERS[planet]) == pytest.approx((18 + 21) / 2)
        assert hypot(*CENTERS[planet]) == pytest.approx((60 - 21) / 2)
    for left, right in combinations(PLANETS, 2):
        assert dist(CENTERS[left], CENTERS[right]) > 2 * 11.5


@pytest.mark.parametrize("name", TEETH)
def test_profile_is_periodic_with_the_specified_pitch_thickness_and_involute(name):
    data = PROFILES[name]
    z = TEETH[name]
    assert len(data) <= 1024
    assert len(set(data)) == len(data)  # CAD closes the last edge.
    assert len(data) % z == 0
    cx, cy = CENTERS[name]
    points = [(x - cx, y - cy) for x, y in data]
    pitch = z / 2
    direction = -1 if name == "ring" else 1
    tip, root = pitch + direction, pitch - 1.25 * direction
    radii = [hypot(x, y) for x, y in points]
    assert (min(radii), max(radii)) == pytest.approx(sorted((root, tip)))
    assert sum(isclose(r, pitch) for r in radii) == 2 * z

    # Advancing one tooth must reproduce every vertex, including the root blends.
    stride = len(points) // z
    c, s = cos(tau / z), sin(tau / z)
    for (x, y), following in zip(points, points[stride:] + points[:stride]):
        assert dist((c * x - s * y, s * x + c * y), following) < 1e-10

    # Infer pressure angle from observed radius. Ignore the circular tips and root transitions.
    alpha = radians(20)
    base = pitch * cos(alpha)
    axis = pi / 2 + (pi / z if name == "ring" else 0)
    checked = 0
    for (x, y), r in zip(points, radii):
        if r <= base or not -0.9 < (r - pitch) * direction < 0.999:
            continue
        phi = acos(base / r)
        theta = abs(remainder(atan2(y, x) - axis, tau / z))
        half_width = (pi / 2 - 0.04) / z + direction * ((tan(alpha) - alpha) - (tan(phi) - phi))
        assert abs(theta - half_width) < 1e-10
        checked += 1
    assert checked >= 6 * z


def test_polylines_fit_a_single_cad_plan():
    from src.cad_understanding.plan import dry_run_cad_plan

    steps = [
        {
            "op": "draw_polyline",
            "args": {"points": [v for xy in data for v in xy], "closed": True},
            "save_as": "$" + name,
        }
        for name, data in PROFILES.items()
    ]
    result = dry_run_cad_plan({"steps": steps})
    assert result["ok"], result
    assert len(result["data"]["steps"]) == 5


def test_every_mesh_stays_clear_between_samples_for_a_complete_tooth_cycle():
    geometry = pytest.importorskip("shapely.geometry")
    rotate = pytest.importorskip("shapely.affinity").rotate
    shapes = {name: geometry.Polygon(points) for name, points in PROFILES.items()}
    assert all(p.is_valid and p.exterior.is_ccw for p in shapes.values())

    # In the carrier frame the sun advances one pitch while each planet and the ring retreat one.
    # Between any pose and its nearest sample, a point moves at most radius * half the angular step.
    # Exceeding the sum of both bounds rules out even a brief crossing between sampled poses.
    samples = 128
    sun_bound = pi / samples * (10 / 18 + 11.5 / 21)
    ring_bound = pi / samples * (31.25 / 60 + 11.5 / 21)
    for i in range(samples):
        phase = 360 * i / samples
        sun = rotate(shapes["sun"], phase / 18, origin=(0, 0))
        opening = rotate(shapes["ring"], -phase / 60, origin=(0, 0))
        for name in PLANETS:
            planet = rotate(shapes[name], -phase / 21, origin=CENTERS[name])
            assert sun_bound < planet.distance(sun) < 0.05
            assert opening.contains(planet)
            assert ring_bound < planet.distance(opening.exterior) < 0.05

    # A half-pitch assembly error at the same center must collide on both sides.
    wrong = rotate(shapes["planet_1"], 180 / 21, origin=CENTERS["planet_1"])
    assert wrong.intersection(shapes["sun"]).area > 0
    assert wrong.difference(shapes["ring"]).area > 0
