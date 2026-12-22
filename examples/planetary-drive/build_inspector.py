"""Build a standalone P-018 review from the drawing pair, recovery trials and dimension plots."""

from __future__ import annotations

import argparse
import base64
from hashlib import sha256
import json
import math
from pathlib import Path

import ezdxf
from verify_dxf import require, verify


ROOT = Path(__file__).resolve().parent


def label_data(folder, evidence):
    def read(name):
        return json.loads((evidence / f"{name}.json").read_bytes())

    label = read("cover-label")
    plots = read("label-plots")
    images = read("label-previews")
    native = read("native-dwg")["annotation"]
    require(label["source_sha256"] == sha256((folder / "orbit-10.dwg").read_bytes()).hexdigest(), "Wrong label DWG.")
    require(plots["base_pdf_sha256"] == sha256((folder / "orbit-10.pdf").read_bytes()).hexdigest(), "Wrong plot.")
    conflict = label["conflict"]
    issue = conflict["issue"]
    restored = conflict["native_readback_after_undo"]
    handles = [label["dimension_handle"], label["bore_handle"]]
    require(
        issue["issue_type"] == "dimension_value_mismatch"
        and issue["handles"] == handles
        and issue["expected"] == 42
        and conflict["attempted_text"] == "42 ±0.1"
        and conflict["receipt"] == "rollback_requested"
        and restored["text_override"] == ""
        and restored["measurement_mm"] == restored["bore_diameter_mm"] == issue["actual"] == 40,
        "Unverified mismatch or undo.",
    )
    states = {}
    for key, display in (("literal", "40 ±0.1"), ("reference", "REF ∅40"), ("cleared", "∅40")):
        row = label["observations"][key]
        dwg = native[key]
        plot = plots["plots"][key]
        image = (ROOT.parents[1] / "docs" / "images" / f"orbit-bore-{key}.png").read_bytes()
        require(
            [dwg["dimension_handle"], dwg["bore_handle"]] == handles
            and dwg["override"] == row["text_override"]
            and dwg["display_text"] == display
            and math.dist(dwg["text_position"], row["text_position"]) < 1e-8
            and dwg["measurement_mm"] == row["measurement_mm"] == issue["actual"]
            and dwg["bore_diameter_mm"] == row["bore_diameter_mm"] == issue["actual"]
            and images[key]["pdf_sha256"] == plot["pdf_sha256"]
            and images[key]["png_sha256"] == sha256(image).hexdigest()
            and (plot["changed_pixels"] == 0) == (key == "cleared"),
            f"Inconsistent native and plotted evidence for {key}.",
        )
        states[key] = {
            "override": row["text_override"],
            "display": display,
            "position": row["text_position"][:2],
            "image": base64.b64encode(image).decode("ascii"),
            "pdf": plot["pdf_sha256"],
            "dwg": dwg["sha256"],
            "changed": plot["changed_pixels"],
        }
    return {
        "dimension": handles[0],
        "bore": handles[1],
        "measurement": issue["actual"],
        "rejected": conflict["attempted_text"],
        "restored": restored["measurement_mm"],
        "states": states,
    }


def data(folder=ROOT):
    before, after = (folder / f"orbit-{suffix}.DXF" for suffix in ("09", "10"))
    diff = verify(before, after)
    log = json.loads((folder / "verification.json").read_text(encoding="utf-8"))
    require(diff["changed_handles"] == log["changed"], "Native and DXF handles disagree.")
    require(log["reopen_steps"] == 0 and log["reopen_status"] == "satisfied", "Unverified reopened drawing.")
    require(log["entities"] == diff["entities_per_model"] and log["unchanged"] == diff["unchanged"], "Count mismatch.")
    original, revised = (ezdxf.readfile(p) for p in (before, after))
    readings = {e["handle"]: e for e in log["native_readback"]}
    controls = {e["feature"]: e for e in readings.values()}
    center = controls["rim"]["center_before_mm"]
    circles = list(revised.modelspace().query("CIRCLE"))
    body = sorted((e.dxf.radius, e.dxf.layer) for e in circles if math.dist(e.dxf.center, center) < 1e-7)
    slots = []
    for e in revised.modelspace().query("LWPOLYLINE"):
        if not e.closed or e.has_arc or e.dxf.layer not in ("P-FINE", "P-OUTLINE"):
            continue
        points = [(x - center[0], center[1] - y) for x, y, *_ in e]
        if points and all(30 < math.hypot(*p) < 55 for p in points):
            # Display paths are rounded to a micron. Measurements below retain the original precision.
            slots.append(
                {
                    "outer": e.dxf.layer == "P-OUTLINE",
                    "path": "M" + " ".join(f"{x:.3f},{y:.3f}" for x, y in points) + "Z",
                }
            )
    require(len(slots) == 16, "Expected both outlines of each of the eight slots.")
    holes = []
    for handle in diff["changed_handles"]:
        native = readings[handle]
        old, new = (doc.entitydb[handle].dxf for doc in (original, revised))
        # AutoCAD serializes binary coordinates to decimal DXF group values.
        require(
            math.dist(old.center, native["center_before_mm"]) < 1e-9
            and math.dist(new.center, native["center_after_mm"]) < 1e-9,
            "Native and DXF coordinates disagree.",
        )
        require(
            2 * old.radius == native["diameter_before_mm"] and 2 * new.radius == native["diameter_after_mm"],
            "Native and DXF diameters disagree.",
        )
        rings = sorted(
            e.dxf.radius for e in circles if e.dxf.handle != handle and math.dist(e.dxf.center, old.center) < 1e-7
        )
        require(len(rings) == 2, "Expected both counterbore rings.")
        holes.append(
            {
                "handle": handle,
                "feature": native["feature"],
                "x": old.center.x,
                "y": old.center.y,
                "dx": old.center.x - center[0],
                "dy": center[1] - old.center.y,
                "before": old.radius,
                "after": new.radius,
                "shift": math.dist(old.center, new.center),
                "rings": rings,
            }
        )
    evidence = ROOT.parents[1] / "docs" / "evidence" / ("v" + log["server_version"]) / "feature-recovery.json"
    report = json.loads(evidence.read_text(encoding="utf-8"))
    hashes = {p.name: sha256(p.read_bytes()).hexdigest() for p in (before, after)}
    require(report["sources_sha256"] == hashes and report["handles"] == log["changed"], "Recovery source mismatch.")
    plans = [step.split() for step in report["scale_targets_by_mask"]]
    require(len(plans) == 1 << len(holes), "Some partial states are missing.")
    for mask, plan in enumerate(plans):
        expected = [handle for i, handle in enumerate(log["changed"]) if not mask & (1 << i)]
        require(len(plan) == len(expected) and set(plan) == set(expected), "Wrong recovery plan.")
    trial = json.loads(evidence.with_name("continuation.json").read_text(encoding="utf-8"))
    require(trial["source_sha256"] == sha256((folder / "orbit-09.dwg").read_bytes()).hexdigest(), "Wrong trial DWG.")
    measured = trial["radius_5_before_resume"]
    recorded = trial["recorded_steps"]
    require(
        measured == log["changed"][:3] and recorded == ["read_back"] * 2 + ["unconfirmed"] + ["not_started"] * 5,
        "The interruption in the trial no longer matches the replay.",
    )
    trial_mask = sum(1 << log["changed"].index(handle) for handle in measured)
    require(
        plans[trial_mask] == trial["resumed_handles"] and trial["reopened_steps"] == 0,
        "The compiler and the AutoCAD trial disagree.",
    )
    return {
        "version": log["server_version"],
        "entities": log["entities"],
        "stable": diff["unchanged"],
        "cells": diff["unchanged_cells"],
        "pending": log["reopen_steps"],
        "body": body,
        "slots": slots,
        "holes": holes,
        "sources": [{"file": name, "digest": value} for name, value in hashes.items()],
        "plans": plans,
        "trial": {"mask": trial_mask, "unconfirmed": measured[-1]},
        "labels": label_data(folder, evidence.parent),
    }


def render(folder=ROOT):
    template = (ROOT / "inspector.template.html").read_text(encoding="utf-8")
    require(template.count("__P018_DATA__") == 1, "Missing report marker.")
    payload = json.dumps(data(folder), separators=(",", ":"), allow_nan=False).replace("<", r"\u003c")
    return template.replace("__P018_DATA__", payload)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "output", type=Path, help="New .html output file. No network connection is required to open it."
    )
    options = parser.parse_args()
    if options.output.suffix.lower() != ".html":
        parser.error("Specify a new .html file.")
    html = render()
    options.output.parent.mkdir(parents=True, exist_ok=True)
    with options.output.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(html)


if __name__ == "__main__":
    main()
