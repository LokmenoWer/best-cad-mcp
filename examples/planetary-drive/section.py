"""Axial section through the upper planet, in model-space millimetres.

Local X runs along the shaft. Signed Y is measured from the common axis.
The upper planet is cut through the pin. Below the shaft the section passes
between stations, so only the projected back planet is visible.
"""

from math import asin, cos, degrees, dist, radians, sqrt

Point = tuple[float, float]
_X, _Y = 210.0, 184.0
_OUTLINE, _FINE, _AXIS = "P-OUTLINE", "P-FINE", "P-AXIS"
_SUN, _PLANET, _RING = "P-SUN", "P-PLANET", "P-RING"
_ACCENT, _INK, _DIM = "P-ACCENT", "P-INK", "P-DIM"


def _xy(point: Point) -> Point:
    return round(_X + point[0], 6), round(_Y + point[1], 6)


def _mirror(points: list[Point], side: int) -> list[Point]:
    return [(x, side * y) for x, y in points]


class _Section:
    def __init__(self):
        self.steps = []

    def add(self, name: str, op: str, layer: str | None, **args) -> str:
        key = f"sec_{name}"
        if layer:
            args["layer"] = layer
        self.steps.append({"step_id": key, "op": op, "args": args, "writes": True, "save_as": f"${key}"})
        return f"${key}"

    def line(self, name: str, a: Point, b: Point, layer: str = _FINE):
        x1, y1 = _xy(a)
        x2, y2 = _xy(b)
        self.add(name, "draw_line", layer, start_x=x1, start_y=y1, end_x=x2, end_y=y2)

    def path(self, name: str, points: list[Point], layer: str = _FINE):
        for i, (a, b) in enumerate(zip(points, points[1:])):
            self.line(f"{name}_{i}", a, b, layer)

    def circle(self, name: str, center: Point, radius: float, layer: str):
        x, y = _xy(center)
        self.add(name, "draw_circle", layer, center_x=x, center_y=y, radius=radius)

    def profile(self, name: str, points: list[Point], layer: str, hatch: str | None = None):
        coords = [coord for point in points for coord in _xy(point)]
        ref = self.add(name, "draw_polyline", layer, points=coords, closed=True)
        if hatch:
            self.add(
                f"{name}_fill", "add_hatch", "P-HATCH", pattern_name=hatch, associativity=True, boundary_handles=[ref]
            )
            self.steps[-1]["depends_on"] = [ref[1:]]

    def dimension(self, name: str, left: float, right: float, base: float, height: float):
        self.add(
            name,
            "add_linear_dimension",
            _DIM,
            x1=_X + left,
            y1=_Y + base,
            x2=_X + right,
            y2=_Y + base,
            text_x=_X + (left + right) / 2,
            text_y=_Y + height,
        )


def _casing(s: _Section, side: int, tag: str):
    # The register at R34 is also the outer edge of the internal gear.
    body = [
        (-36, 13.6),
        (-35.4, 13),
        (-23, 13),
        (-23, 12),
        (-20.5, 12),
        (-19.5, 13),
        (-19.5, 31.5),
        (-17, 34),
        (21.5, 34),
        (21.5, 57),
        (20.5, 58),
        (14.5, 58),
        (13, 56.5),
        (13, 51.5),
        (11.5, 50),
        (8, 50),
        (7, 49),
        (7, 47.5),
        (-9, 47.5),
        (-9, 49),
        (-10, 50),
        (-14.5, 50),
        (-16, 51.5),
        (-16, 56.5),
        (-17.5, 58),
        (-24.5, 58),
        (-26, 56.5),
        (-26, 25),
        (-27.5, 23.5),
        (-34.5, 23.5),
        (-36, 22),
    ]
    cover = [
        (22, 20),
        (35.5, 20),
        (36, 20.5),
        (36, 26),
        (35, 27),
        (32, 27),
        (31, 28),
        (31, 56.5),
        (29.5, 58),
        (23, 58),
        (22, 57),
    ]
    s.profile(f"housing_{tag}", _mirror(body, side), _OUTLINE, "ANSI31")
    s.profile(f"cover_{tag}", _mirror(cover, side), _OUTLINE, "ANSI32")
    for i, y in enumerate((34, 57)):
        s.line(f"gasket_{tag}_{i}", (21.5, side * y), (22, side * y))

    # Between the PCD 84 holes. Show the projected fastener ends, not false
    # through holes in the hatched material of this particular cutting plane.
    y = side * 42 * cos(radians(22.5))
    for end, face, direction in (("left", -26, -1), ("right", 31, 1)):
        name = f"bolt_{tag}_{end}"
        start, finish = face + direction * 1.2, face + direction * 7.2
        bevel = finish - direction * 0.9
        s.profile(
            name,
            [(start, y - 6), (bevel, y - 6), (finish, y - 5.1), (finish, y + 5.1), (bevel, y + 6), (start, y + 6)],
            _OUTLINE,
        )
        for mark, sign in (("a", 1), ("b", -1)):
            edge = y + sign * 7.2
            s.path(f"{name}_washer_{mark}", [(face, edge), (start, edge), (start, y + sign * 6)])
            s.line(f"{name}_flat_{mark}", (start, y + sign * 3), (finish, y + sign * 3))
        s.line(f"{name}_axis", (face, y), (finish + direction * 1.8, y), _AXIS)


def _bearing(s: _Section, name: str, x: float, bore: float, outer: float, width: float, ball: float):
    """Pair the upper and lower raceway arcs with their rolling elements."""
    middle = (outer + bore) / 2
    left, right = x - width / 2, x + width / 2
    groove = ball + 0.18
    lip = ball * 0.6
    dx = sqrt(groove**2 - lip**2)
    angle = degrees(asin(lip / groove))
    for tag, sign in (("upper", 1), ("lower", -1)):
        station = f"{name}_{tag}"
        y = sign * middle
        s.circle(f"{station}_ball", (x, y), ball, _INK)
        for race, radius, direction in (("outer", outer, sign), ("inner", bore, -sign)):
            label = f"{station}_{race}"
            contact, tip = sign * radius, y + direction * lip
            # The shaft and housing supply the seating surfaces.
            s.path(label + "_left", [(left, contact), (left, tip), (x - dx, tip)])
            s.path(label + "_right", [(right, contact), (right, tip), (x + dx, tip)])
            start = angle if direction > 0 else 180 + angle
            s.add(
                label + "_race",
                "draw_arc",
                _FINE,
                center_x=_X + x,
                center_y=_Y + y,
                radius=groove,
                start_angle=start,
                end_angle=start + 180 - 2 * angle,
            )
        for i, pos in enumerate((left + 0.75, right - 0.75)):
            s.line(f"{station}_shield_{i}", (pos, y - lip), (pos, y + lip), _OUTLINE)


def _shafts(s: _Section):
    # Longitudinal cuts leave solid shafts and fasteners unhatched.
    left = [
        (-54, 4.2),
        (-53.2, 5),
        (-50, 5),
        (-50, 3.5),
        (-39, 3.5),
        (-39, 5),
        (-23.5, 5),
        (-23.5, 6.5),
        (-22.8, 7.2),
        (-14.8, 7.2),
        (-14, 6.4),
        (-14, 5),
        (9.4, 5),
        (10.2, 4.2),
    ]
    s.profile("input_shaft", left + _mirror(left[:2] + left[6:], -1)[::-1], _OUTLINE)
    right = [
        (20, 9.4),
        (20.6, 10),
        (21.1, 10),
        (21.1, 11.4),
        (22, 11.4),
        (22, 10),
        (36.4, 10),
        (37, 9.4),
        (37, 8),
        (40, 8),
        (40, 6),
        (50, 6),
        (50, 8),
        (53, 8),
        (54, 7),
    ]
    s.profile("output_shaft", right + _mirror(right[:9] + right[13:], -1)[::-1], _OUTLINE)
    s.line("carrier_hub", (11.5, -9.4), (11.5, 9.4), _OUTLINE)
    for name, end, direction in (("input", -54, 1), ("output", 54, -1)):
        seat, tip = end + direction * 2.6, end + direction * 3.4
        s.path(name + "_centre", [(end, 1.2), (seat, 1.2), (tip, 0), (seat, -1.2), (end, -1.2)])


def _gears(s: _Section):
    for side, tag in ((1, "upper"), (-1, "lower")):
        # Sun teeth span R7.75 to R10. One edge of the bore belongs to the shaft.
        sun = [(-11, 5), (-11, 9.4), (-10.4, 10), (7.4, 10), (8, 9.4), (8, 5)]
        s.path(f"sun_{tag}", _mirror(sun, side), _SUN)
        s.line(f"sun_root_{tag}", (-11, side * 7.75), (8, side * 7.75), _SUN)
        # The upper planet enters a space in the ring. Below the shaft, the
        # projected tips are visible all the way across the face.
        depth = 31.25 if side > 0 else 29
        ring = [(-12, 34), (-12, depth), (10, depth), (10, 34)]
        s.path(f"ring_{tag}", _mirror(ring, side), _RING)
        if side < 0:
            s.line("ring_lower_root", (-12, -31.25), (10, -31.25), _RING)
        for i in range(6):
            x = -11.5 + i * 3.7
            s.line(f"rim_cut_{tag}_{i}", (x, side * 31.25), (x + 2.75, side * 34), "P-HATCH")

    # The section passes through the R19.5 upper planet and its 8 mm pin.
    for name, lower, upper in (("foot", 10.25, 14.8), ("crown", 24.2, 28.75)):
        s.profile("planet_" + name, [(-10, lower), (8, lower), (8, upper), (-10, upper)], _PLANET, "ANSI32")
    s.path("planet_tip", [(-10, 28.75), (-10, 30.5), (-9.5, 31), (7.5, 31), (8, 30.5), (8, 28.75)], _PLANET)
    for i, x in enumerate((-10, 8)):
        s.line(f"bush_top_{i}", (x, 23.5), (x, 24.2))
        s.line(f"bush_bottom_{i}", (x, 14.8), (x, 15.5))
    s.profile(
        "pin",
        [
            (-16.5, 14.2),
            (-16, 13.7),
            (-14.4, 13.7),
            (-14.4, 15.5),
            (11.5, 15.5),
            (11.5, 23.5),
            (-14.4, 23.5),
            (-14.4, 25.3),
            (-16, 25.3),
            (-16.5, 24.8),
        ],
        _INK,
    )
    s.line("pin_end", (20, 15.5), (20, 23.5), _INK)
    s.line("pin_axis", (-18.2, 19.5), (21.3, 19.5), _AXIS)
    # Rear planet center projects to -19.5/2. Only its lower edge clears the sun.
    s.path("back_planet", [(-10, -10), (-10, -20.75), (-9.5, -21.25), (7.5, -21.25), (8, -20.75), (8, -10)], _PLANET)
    for i, height in enumerate((-19, -17.3, -14.8, -12)):
        s.line(f"back_flank_{i}", (-10, height), (8, height))


def _carrier(s: _Section):
    for name, bottom, top, bevel in (("heel", 9.4, 15.5, 0), ("cap", 23.5, 27.5, 1), ("lower", 9.4, 27.5, 1)):
        profile = [(11.5, bottom), (20, bottom)]
        if bevel:
            profile.extend([(20, top - 1), (19, top), (12.5, top), (11.5, top - 1)])
        else:
            profile.extend([(20, top), (11.5, top)])
        s.profile("carrier_" + name, _mirror(profile, -1 if name == "lower" else 1), _ACCENT, "ANSI31")


def _balloon(s: _Section, number: str, target: Point, bend: Point, center: Point):
    name = "item_" + number
    radius, marker = 3.6, 0.48
    s.circle(name, center, radius, _INK)
    s.circle(name + "_mark", target, marker, _DIM)
    length = dist(target, bend)
    start = tuple(a + (b - a) * marker / length for a, b in zip(target, bend))
    rim = (center[0] + (radius if bend[0] > center[0] else -radius), center[1])
    s.path(name + "_leader", [start, bend, rim], _DIM)
    x, y = _xy(center)
    # Single-line Arial insertion uses the left baseline, not a center anchor.
    s.add(name + "_text", "draw_text", _INK, text=number, insert_x=x - 1.38, insert_y=y - 1.02, height=2.05)


def section_steps() -> list[dict]:
    """Return a self-contained sequence for the axial section of the A1 plate."""
    s = _Section()
    for side, tag in ((1, "upper"), (-1, "lower")):
        _casing(s, side, tag)
    _shafts(s)
    _gears(s)
    _carrier(s)
    _bearing(s, "input", -29.5, 5, 13, 11, 2.35)
    _bearing(s, "output", 29, 10, 20, 12, 2.95)
    s.line("shaft_axis", (-57, 0), (57, 0), _AXIS)
    s.dimension("flange_length", -26, 31, 56.5, 65)
    s.dimension("overall_length", -54, 54, -4.2, -66)
    _balloon(s, "05", (15.4, 25.5), (38.5, 65), (48.5, 65))
    _balloon(s, "06", (44, 2.3), (52, 20), (58, 20))
    _balloon(s, "07", (29, -15), (40, -29), (48.5, -29))
    return s.steps
