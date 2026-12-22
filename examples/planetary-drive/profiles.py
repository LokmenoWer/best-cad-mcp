"""Planar involute profiles for the planetary drive illustration, in millimeters.

The root blends and tooth clearances are illustrative. This is a drawing
example, with no cutter, load, tolerance or manufacturing specification.
"""

from math import asin, atan, atan2, cos, hypot, pi, radians, sin, sqrt, tan, tau

Point = tuple[float, float]
MODULE = 1.0
PRESSURE_ANGLE = radians(20)
SUN, PLANET, RING = 18, 21, 60
_ORBIT = MODULE * (SUN + PLANET) / 2
_THINNING = 0.04 * MODULE  # Removed from each tooth's total pitch-circle thickness.
_FILLET = 0.25 * MODULE
CENTERS: dict[str, Point] = {
    "sun": (0.0, 0.0),
    "planet_1": (0.0, _ORBIT),
    "planet_2": (-sqrt(3) * _ORBIT / 2, -_ORBIT / 2),
    "planet_3": (sqrt(3) * _ORBIT / 2, -_ORBIT / 2),
    "ring": (0.0, 0.0),
}


def _polar(radius: float, angle: float) -> Point:
    return radius * cos(angle), radius * sin(angle)


def _tooth(teeth: int, *, internal: bool) -> list[Point]:
    """Trace the lower flank from root to tip and reflect it about the tooth axis."""
    pitch = MODULE * teeth / 2
    base = pitch * cos(PRESSURE_ANGLE)
    sign = -1 if internal else 1
    tip = pitch + sign * MODULE
    root = pitch - sign * 1.25 * MODULE
    half_angle = (pi * MODULE / 2 - _THINNING) / (2 * pitch)
    pitch_roll = tan(PRESSURE_ANGLE)

    def angle(roll: float) -> float:
        # roll = tan(phi). The involute angle is tan(phi) - phi.
        return -half_angle + sign * (roll - atan(roll) - (pitch_roll - PRESSURE_ANGLE))

    def involute(roll: float) -> Point:
        return _polar(base * hypot(1, roll), angle(roll))

    # A small circular fillet meets both the root circle and the incoming flank tangentially.
    if internal:
        # The fillet center lies on the involute normal, one fillet radius back along the unwound line.
        start_roll = (_FILLET + sqrt((root - _FILLET) ** 2 - base**2)) / base
        finish = angle(start_roll) + pi / 2 - atan(start_roll)
        x, y = involute(start_roll)
        dx, dy = _polar(_FILLET, finish)
        cx, cy = x - dx, y - dy
        begin = atan2(cy, cx)
    else:
        # The external roots lie below the base circle. A radial segment joins each blend to its involute.
        start_roll = 0.0
        finish = angle(0) + pi / 2
        offset = angle(0) - asin(_FILLET / (root + _FILLET))
        cx, cy = _polar(root + _FILLET, offset)
        begin = offset + pi

    flank = []
    for i in range(4):
        dx, dy = _polar(_FILLET, begin + (finish - begin) * i / 3)
        flank.append((cx + dx, cy + dy))
    if not internal:
        flank.append(involute(0))

    # Sample both sides of the pitch point separately so the polygon preserves the specified backlash.
    tip_roll = sqrt((tip / base) ** 2 - 1)
    count = 2 if internal else 4
    for start, end in ((start_roll, pitch_roll), (pitch_roll, tip_roll)):
        flank.extend(involute(start + (end - start) * i / count) for i in range(1, count + 1))
    tooth = [*flank, (tip, 0.0), *((x, -y) for x, y in reversed(flank))]
    if not internal:
        tooth.append(_polar(root, pi / teeth))
    return tooth


def _outline(teeth: int, *, internal: bool = False) -> list[Point]:
    # At the upper station the sun presents a tooth and the odd-tooth planet presents a space.
    # The opposite planet tooth needs a space in the ring, hence the half-pitch offset.
    phase = pi / 2 + (pi / teeth if internal else 0.0)
    tooth = _tooth(teeth, internal=internal)
    points = []
    for i in range(teeth):
        c, s = _polar(1, phase + tau * i / teeth)
        points.extend((x * c - y * s, x * s + y * c) for x, y in tooth)
    return points


def profiles() -> dict[str, list[Point]]:
    """Return CCW assembly coordinates. Close each polyline in CAD. The ring bounds the opening."""
    result = {"sun": _outline(SUN)}
    planet = _outline(PLANET)
    # Each 120-degree station shift spans whole tooth pitches on all three gears.
    for i in range(1, 4):
        name = f"planet_{i}"
        cx, cy = CENTERS[name]
        result[name] = [(x + cx, y + cy) for x, y in planet]
    result["ring"] = _outline(RING, internal=True)
    return result
