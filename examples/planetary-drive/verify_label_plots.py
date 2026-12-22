"""Compare P-018 label plots on the entire A1 sheet, independently of AutoCAD."""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
import math
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from PIL import Image, ImageChops
from pypdf import PdfReader

DPI = 144
PX_PER_MM = DPI / 25.4
# 2:1, 841 x 594 mm. AutoCAD's origin is at the bottom left, the raster's at the top left.
CENTER = (679 * PX_PER_MM, (594 - 368) * PX_PER_MM)
RADIUS_MM = 40.5  # 40 mm plotted radius and half a millimetre for line weight and antialiasing.


def render(path):
    (page,) = PdfReader(path).pages
    width, height = (float(v) * 25.4 / 72 for v in (page.mediabox.width, page.mediabox.height))
    if page.rotation or page.user_unit != 1 or abs(width - 841) > 0.2 or abs(height - 594) > 0.2:
        raise ValueError(f"Expected one landscape A1 page in {path.name}")
    with TemporaryDirectory() as tmp:
        output = Path(tmp) / "plot"
        subprocess.run(
            ["pdftoppm", "-singlefile", "-r", str(DPI), "-hide-annotations", str(path.resolve()), str(output)],
            check=True,
            timeout=90,
        )
        with Image.open(output.with_suffix(".ppm")) as page_image:
            return page_image.convert("RGB")


def compare(baseline, edited, *, restored):
    if baseline.size != edited.size:
        raise ValueError("Sheet size changed.")
    delta = ImageChops.difference(baseline, edited)
    box = delta.getbbox()
    if restored != (box is None):
        raise ValueError("Unexpected change after restoration or missing edit.")
    changed = 0
    farthest = 0.0
    if box:
        left, top, right, bottom = box
        pixels = delta.load()
        for y in range(top, bottom):
            for x in range(left, right):
                if pixels[x, y] != (0, 0, 0):
                    changed += 1
                    distance = math.dist(CENTER, (x + 0.5, y + 0.5)) / PX_PER_MM
                    if distance > RADIUS_MM:
                        raise ValueError(f"Change outside the bore at pixel ({x}, {y})")
                    farthest = max(farthest, distance)
    return {"changed_pixels": changed, "box_px": box, "max_distance_mm": round(farthest, 4)}


def previews(folder, output, report):
    """Save the same 112 mm square from each checked plot, centred on the bore."""
    output.mkdir(parents=True, exist_ok=False)
    rows = {}
    for key, plot in report["plots"].items():
        source = folder / "labels" / f"{key}.pdf"
        if sha256(source.read_bytes()).hexdigest() != plot["pdf_sha256"]:
            raise ValueError(f"Source changed since the whole-sheet check for {key}.")
        prefix = output / f"orbit-bore-{key}"
        subprocess.run(
            [
                "pdftoppm",
                "-png",
                "-singlefile",
                "-r",
                "254",
                "-x",
                "6230",
                "-y",
                "1700",
                "-W",
                "1120",
                "-H",
                "1120",
                "-hide-annotations",
                str(source.resolve()),
                str(prefix.resolve()),
            ],
            check=True,
            timeout=90,
        )
        image = prefix.with_suffix(".png")
        with Image.open(image) as preview:
            if preview.size != (1120, 1120):
                raise ValueError(f"Unexpected crop size for {key}.")
        rows[key] = {"pdf_sha256": plot["pdf_sha256"], "png_sha256": sha256(image.read_bytes()).hexdigest()}
    with (output / "label-previews.json").open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(rows, indent=2) + "\n")


def verify(folder):
    version = subprocess.run(["pdftoppm", "-v"], capture_output=True, check=True, timeout=10)
    base = folder / "orbit-10.pdf"
    original = render(base)
    rows = {}
    digests = set()
    for stage in ("literal", "reference", "cleared"):
        source = folder / "labels" / f"{stage}.pdf"
        image = render(source)
        digest = sha256(image.tobytes()).hexdigest()
        if digest in digests:
            raise ValueError("Two label plots render identically.")
        digests.add(digest)
        rows[stage] = {
            "pdf_sha256": sha256(source.read_bytes()).hexdigest(),
            **compare(original, image, restored=stage == "cleared"),
        }
    return {
        "renderer": (version.stderr or version.stdout).decode(errors="replace").splitlines()[0],
        "dpi": DPI,
        "size_px": original.size,
        "base_pdf_sha256": sha256(base.read_bytes()).hexdigest(),
        "radius_limit_mm": RADIUS_MM,
        "plots": rows,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="Extracted P018 folder containing orbit-10.pdf and labels/.")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--previews", type=Path, help="New directory for inspector crops and their hashes.")
    options = parser.parse_args()
    report = verify(options.folder)
    if options.previews:
        previews(options.folder, options.previews, report)
    result = json.dumps(report, indent=2)
    if options.output:
        with options.output.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(result + "\n")
    else:
        print(result)
