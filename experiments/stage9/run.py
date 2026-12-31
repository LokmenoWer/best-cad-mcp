"""Compare your AI-assisted experiment with frozen choices on synthetic CAD requests."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import gzip
from hashlib import sha256
import json
from pathlib import Path
import platform

from candidate import recommend
from contracts import Observation, baseline, decide

HERE = Path(__file__).resolve().parent
FILES = {
    "dev": (324, "7a2694bc5d38e1c9607028100e3eef54c806720e069144b45c3a11af4422c169"),
    "challenge": (216, "4e84971d102e29a48e75b59df584b8662859d6dfcbfafb3c2a4d6fcf0644ccde"),
}
ARMS = ("mixed", "absent", "restored", "removed")
EDITS = {"live", "clone", "gone", "shift", "larger", "smaller"}
KEYS = (
    "total",
    "positive",
    "negative",
    "clones",
    "correct",
    "wrong",
    "false",
    "clone_false",
    "offered",
    "top1",
    "top3",
)


def digest(file):
    data = file.read_bytes()
    if file.suffix == ".py":
        data = data.replace(b"\r\n", b"\n")
    return sha256(data).hexdigest()


def read(split):
    n, expected = FILES[split]
    p = HERE / (split + ".jsonl.gz")
    if digest(p) != expected:
        raise ValueError(f"Unexpected input file: {p.name}")
    with gzip.open(p, "rt", encoding="utf-8") as f:
        panels = [json.loads(line) for line in f]
    if len(panels) != n:
        raise ValueError("Incomplete drawing split")
    for panel in panels:
        rows = panel["cases"]
        edits = Counter(y["edit"] for _, _, y, _ in rows)
        if (len(rows), edits["live"], edits["clone"]) != (6, 3, 1) or not set(edits) <= EDITS:
            raise ValueError("Unexpected panel labels")
        if any(set(status) != set(ARMS) or set(ref) != set(ARMS) for _, status, _, ref in rows):
            raise ValueError("Missing current-group condition")
    return panels


def classify(features, flags):
    allowed, passed, link = flags
    x = Observation(
        **{**features, "neighbors": tuple(features["neighbors"])}, allowed=allowed, passed=passed, link=link
    )
    if allowed and (link in ("gap", "conflict") or (not x.legacy and link not in ("member", "partial"))):
        raise ValueError("Eligibility mismatch")
    return baseline(x), decide(recommend, x)


def event(y, picked):
    if not picked:
        return "abstain"
    if y["edit"] != "live":
        return "false"
    return "correct" if y["rank"] == 1 else "wrong"


def add(c, y, outcome):
    live = y["edit"] == "live"
    clone = y["edit"] == "clone"
    c["total"] += 1
    c["positive" if live else "negative"] += 1
    c["clones"] += clone
    c[outcome] += 1
    c["offered"] += outcome != "abstain"
    c["clone_false"] += clone and outcome == "false"
    c["top1"] += live and y["rank"] == 1
    c["top3"] += live and 1 <= y["rank"] <= 3


def summarize(c):
    if c["correct"] + c["wrong"] + c["false"] != c["offered"] or c["clone_false"] > c["false"]:
        raise ValueError("Inconsistent totals")

    def pct(a, b):
        return round(100 * c[a] / c[b], 4) if c[b] else None

    return {
        "counts": {k: c[k] for k in KEYS},
        "percent": {
            "correct": pct("correct", "positive"),
            "wrong": pct("wrong", "positive"),
            "false": pct("false", "negative"),
            "clone_false": pct("clone_false", "clones"),
            "effective": pct("correct", "total"),
            "coverage": pct("offered", "total"),
            "top1": pct("top1", "positive"),
            "top3": pct("top3", "positive"),
        },
    }


def analyze(panels, arm):
    by_slice = defaultdict(lambda: (Counter(), Counter()))
    moves = Counter()
    by_drawing = []
    for panel in panels:
        rows = panel["cases"]
        # No metadata, other conditions or answer key is passed to the experimental function.
        choices = [classify(features, status[arm]) for features, status, _, _ in rows]
        layout, unit, family = panel["stratum"]
        local = (Counter(), Counter())
        for picks, (_, _, y, recorded) in zip(choices, rows, strict=True):
            if picks[0] != recorded[arm]:
                raise ValueError("Reference no longer matches the original offline decisions")
            outcomes = [event(y, picked) for picked in picks]
            moves["->".join(outcomes)] += 1
            groups = ["all", layout, unit, family, "middle" if y["middle"] else "edge"]
            if y["large"]:
                groups.extend(["large", "large_middle" if y["middle"] else "large_edge"])
            else:
                groups.append("smaller")
            for j, outcome in enumerate(outcomes):
                for label in groups:
                    add(by_slice[label][j], y, outcome)
                add(local[j], y, outcome)
        by_drawing.append([local[1][k] - local[0][k] for k in ("correct", "wrong", "false", "clone_false")])
    return {
        "slices": {
            label: {"reference": summarize(a), "candidate": summarize(b)} for label, (a, b) in sorted(by_slice.items())
        },
        "transitions": dict(sorted(moves.items())),
        "drawing_deltas": {
            k: dict(sorted(Counter(d[j] for d in by_drawing).items()))
            for j, k in enumerate(("correct", "wrong", "false", "clone_false"))
        },
    }


def show(split, arm, result):
    for name in ("all", "large", "large_middle"):
        row = result["slices"][name]
        b = row["reference"]["counts"]
        print(f"{split}/{arm}/{name}   positives={b['positive']}  negatives={b['negative']}  clones={b['clones']}")
        for key in ("reference", "candidate"):
            c = row[key]["counts"]
            print(
                f"  {key:10}  correct={c['correct']}  wrong={c['wrong']}  false={c['false']}  clone_false={c['clone_false']}  effective={row[key]['percent']['effective']:.2f}%"
            )


def markdown(data):
    """Compact reference -> candidate numbers for a bilingual GitHub comment."""
    lines = [
        f"**{data['split']}** · {data['drawings']} drawings · Python {data['python']} · "
        f"candidate `{data['code']['candidate.py'][:12]}` · data `{data['data_sha256'][:12]}`",
        "",
        "| Reference → candidate | Correct | Wrong ring | False accept | Of which clones | Effective |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for arm, result in data["results"].items():
        for label in ("all", "large_middle"):
            row = result["slices"][label]
            a, b = row["reference"], row["candidate"]
            counts, other = a["counts"], b["counts"]
            columns = [
                f"{counts[k]}→{other[k]} / {counts[denom]}"
                for k, denom in (
                    ("correct", "positive"),
                    ("wrong", "positive"),
                    ("false", "negative"),
                    ("clone_false", "clones"),
                )
            ]
            columns.append(f"{a['percent']['effective']:.2f}%→{b['percent']['effective']:.2f}%")
            lines.append(f"| {arm}/{label} | " + " | ".join(columns) + " |")
    return "\n".join(lines)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--split", choices=tuple(FILES), default="dev")
    cli.add_argument("--arm", choices=(*ARMS, "all"), default="mixed")
    cli.add_argument("--out", type=Path, help="Write a new aggregate JSON file, never overwrite")
    cli.add_argument("--markdown", action="store_true", help="Print a compact table to paste into your Issue reply")
    opts = cli.parse_args()
    panels = read(opts.split)
    arms = ARMS if opts.arm == "all" else (opts.arm,)
    data = {
        "split": opts.split,
        "drawings": len(panels),
        "data_sha256": FILES[opts.split][1],
        "python": platform.python_version(),
        "code": {n: digest(HERE / n) for n in ("candidate.py", "contracts.py", "run.py")},
        "results": {},
    }
    for arm in arms:
        data["results"][arm] = analyze(panels, arm)
        if not opts.markdown:
            show(opts.split, arm, data["results"][arm])
    if opts.out:
        with opts.out.open("x", encoding="utf-8") as fp:
            json.dump(data, fp, indent=2, allow_nan=False)
            fp.write("\n")
        if not opts.markdown:
            print(f"Wrote {opts.out.name}")
    if opts.markdown:
        print(markdown(data))


if __name__ == "__main__":
    main()
