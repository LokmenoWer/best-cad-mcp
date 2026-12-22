"""Independently compare both P-018 model spaces. Needs ezdxf 1.4.x and no running AutoCAD."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import ezdxf
from ezdxf.entities.acad_table import read_acad_table_content
from ezdxf.lldxf.tagwriter import TagCollector


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def verify(before: Path, after: Path) -> dict:
    left, right = ezdxf.readfile(before), ezdxf.readfile(after)
    require(left.dxfversion == right.dxfversion, "DXF version mismatch")
    require(left.units == right.units == 4, "Both DXF drawings must use millimetres.")
    entities = [{item.dxf.handle: item for item in doc.modelspace()} for doc in (left, right)]
    for doc, index in zip((left, right), entities, strict=True):
        require(len(doc.modelspace()) == len(index) and all(index), "Duplicate or empty model-space handle.")
    original, edited = entities
    require(original.keys() == edited.keys() and len(original) == 525, "Model-space identity mismatch")

    def tags(entity):
        return TagCollector.dxftags(entity, dxfversion=left.dxfversion)

    changed = []
    table_count = 0
    for handle, first in original.items():
        last = edited[handle]
        require(first.dxftype() == last.dxftype(), handle)
        a, b = tags(first), tags(last)
        if first.dxftype() == "ACAD_TABLE":
            table_count += 1
            # The hard owner and binary proxy cache can be rebuilt on reopen.
            # Also check the human-readable content and all plotted subentities.
            cells = read_acad_table_content(first)
            require(len(cells) == 10 and all(len(row) == 6 for row in cells), "Expected 10 × 6 cells.")
            require(cells == read_acad_table_content(last), "Cell content changed.")
            display = [list(map(tags, doc.blocks[t.dxf.geometry])) for doc, t in ((left, first), (right, last))]
            require(display[0] and display[0] == display[1], "Table display block changed.")
            a, b = ([tag for tag in values if tag.code not in {310, 360}] for values in (a, b))
        if a == b:
            continue
        require(first.dxftype() == "CIRCLE" and first.dxf.layer == "M-FLANGE", handle)
        require(tuple(first.dxf.extrusion) == (0, 0, 1) and first.dxf.thickness == 0, handle)
        require(first.dxf.radius == 4.5 and last.dxf.radius == 5.0, handle)
        require(
            [tag for tag in a if tag.code != 40] == [tag for tag in b if tag.code != 40],
            f"Non-radius circle data changed on {handle}",
        )
        changed.append(handle)
    require(table_count == 1, "Expected one native parts table.")
    require(len(changed) == 8, changed)
    matched = set()
    for handle in changed:
        x, y, z = original[handle].dxf.center
        for i in range(8):
            angle = math.radians(22.5 + 45 * i)
            if math.dist((x, y, z), (339.5 + 42 * math.cos(angle), 184 + 42 * math.sin(angle), 0)) < 1e-8:
                matched.add(i)
    require(len(matched) == 8, "Holes do not match the specified eight stations.")
    return {
        "ezdxf": ezdxf.__version__,
        "models": [before.name, after.name],
        "dxf_version": left.dxfversion,
        "entities_per_model": len(original),
        "changed_handles": sorted(changed),
        "changed_circle_group_codes": [40],
        "unchanged": len(original) - len(changed),
        "unchanged_cells": sum(map(len, cells)),
        "unchanged_table_graphics": len(display[0]),
        "ignored_table_group_codes": [310, 360],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    folder = parser.parse_args().folder
    report = verify(folder / "orbit-09.DXF", folder / "orbit-10.DXF")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
