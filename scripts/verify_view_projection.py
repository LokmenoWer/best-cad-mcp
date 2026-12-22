"""Compare a real AutoCAD export to an invertible but misoriented camera.

The two PNGs are the untouched WMF rasterizations from the native view tests.
This checker uses their actual foreground pixels and the six source coordinates.
It has no dependency on the server or its projection and inversion routines.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path

LANDMARKS = ((45, 35), (120, 55), (81, 75), (99, 75), (90, 66), (90, 84))
LIMIT_PX = 3
EVIDENCE = Path(__file__).resolve().parents[1] / "docs/evidence/v1.10.0"


def _foreground(path):
    from PIL import Image, ImageChops

    with Image.open(path) as image:
        image.load()
        background = Image.new(image.mode, image.size, image.getpixel((0, 0)))
        channels = ImageChops.difference(image, background).split()
        mask = channels[0]
        for channel in channels[1:]:
            mask = ImageChops.lighter(mask, channel)
        points = [divmod(i, image.width)[::-1] for i, value in enumerate(mask.tobytes()) if value]
    if not points:
        raise ValueError(f"{path.name} is blank")
    return points


def _project(matrix, x, y):
    return tuple(a * x + b * y + c for a, b, c in matrix[:2])


def _inverse(matrix, u, v):
    (a, b, c), (d, e, f) = matrix[:2]
    det = a * e - b * d
    return ((u - c) * e - (v - f) * b) / det, ((v - f) * a - (u - c) * d) / det


def _wrong_orientation(matrix, center, kind):
    # Reverse the twist, or omit the bottom-view reflection. Keep both
    # cameras centered on the same pixel with exactly the same scale.
    (a, b, _), (d, e, _) = matrix[:2]
    if kind == "twisted":
        b, d = -b, -d
    elif kind == "bottom":
        a, d = -a, -d
    else:
        raise ValueError(f"Unknown control {kind!r}")
    x, y = center[:2]
    u, v = _project(matrix, x, y)
    return [[a, b, u - a * x - b * y], [d, e, v - d * x - e * y], [0, 0, 1]]


def _score(matrix, foreground):
    pixels = [_project(matrix, *point) for point in LANDMARKS]
    distances = [min(math.dist(pixel, stroke) for stroke in foreground) for pixel in pixels]
    errors = [math.dist(_inverse(matrix, *pixel), point) for pixel, point in zip(pixels, LANDMARKS)]
    return {
        "max_round_trip_error_mm": max(errors),
        "nearest_stroke_px": [round(value, 4) for value in distances],
        "within_limit": sum(value <= LIMIT_PX for value in distances),
    }


def compare(folder, kind):
    picture = folder / f"{kind}-mapping.png"
    record = json.loads(picture.with_suffix(".json").read_bytes())
    matrix = record["mapping"]
    foreground = _foreground(picture)
    center = record["camera"]["wcs"]["center"]
    control = _wrong_orientation(matrix, center, kind)
    observed = _score(matrix, foreground)
    wrong = _score(control, foreground)
    if any(item["max_round_trip_error_mm"] >= 1e-8 for item in (observed, wrong)):
        raise ValueError("Both cameras must pass the round-trip check for a valid comparison.")
    if observed["within_limit"] != len(LANDMARKS) or wrong["within_limit"] == len(LANDMARKS):
        raise ValueError(f"{kind} did not distinguish the reported camera from the control.")
    return {
        "image_sha256": hashlib.sha256(picture.read_bytes()).hexdigest(),
        "observed": observed,
        "wrong_orientation": wrong,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", type=Path, default=EVIDENCE)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = {"landmarks": LANDMARKS, "limit_px": LIMIT_PX}
    for kind in ("twisted", "bottom"):
        result[kind] = compare(args.folder, kind)
    payload = json.dumps(result, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_bytes(payload.encode("utf-8"))
    else:
        print(payload, end="")


if __name__ == "__main__":
    main()
