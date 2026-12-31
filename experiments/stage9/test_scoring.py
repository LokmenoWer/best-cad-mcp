"""Offline checks for the fixed scoring rules. Tests do not require a particular experiment to win."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from contracts import Observation, baseline, decide
import run
from run import ARMS, FILES, add, analyze, event, markdown, read, summarize


def example():
    return Observation(
        residual=0.01,
        correction=0.01,
        offset=0.03,
        neighbors=(-0.25, 0.22),
        verified=False,
        missing=False,
        error=0.03,
        rival_error=0.2,
        score=0.55,
        legacy=False,
        allowed=True,
        passed=True,
        link="member",
    )


class TestScoring(unittest.TestCase):
    def test_locked_rejections(self):
        x = replace(example(), allowed=False)
        self.assertFalse(decide(lambda _: True, x))
        self.assertFalse(baseline(x))
        with self.assertRaises(TypeError):
            decide(lambda _: "another circle", example())

    def test_close_competitor_blocks_extra_offer(self):
        x = example()
        self.assertTrue(baseline(x))
        self.assertFalse(baseline(replace(x, neighbors=(-0.07, 0.22))))
        self.assertFalse(baseline(replace(x, link="unknown")))
        self.assertFalse(baseline(replace(x, passed=False)))
        self.assertTrue(baseline(replace(x, link="unknown", legacy=True)))

    def test_separate_denominators(self):
        counts = Counter()
        for edit, rank, choice in (
            ("live", 1, True),
            ("live", 2, True),
            ("live", 1, False),
            ("gone", 0, True),
            ("clone", 0, True),
        ):
            y = {"edit": edit, "rank": rank}
            add(counts, y, event(y, choice))
        result = summarize(counts)
        self.assertEqual(result["counts"]["wrong"], 1)
        self.assertEqual(result["counts"]["false"], 2)
        self.assertEqual(result["counts"]["clone_false"], 1)
        self.assertEqual(result["percent"]["effective"], 20)
        self.assertEqual(result["percent"]["coverage"], 80)

    def test_reference_and_shareable_report(self):
        # Rejecting everything must show the loss in correct recommendations, even with zero errors.
        expected = {"dev": (379, 2, 145, 76), "challenge": (249, 4, 106, 47)}
        for split, totals in expected.items():
            panels = read(split)
            with patch.object(run, "recommend", return_value=False):
                result = analyze(panels, "mixed")
            row = result["slices"]["all"]
            a = row["reference"]["counts"]
            self.assertEqual(tuple(a[k] for k in ("correct", "wrong", "false", "clone_false")), totals)
            self.assertEqual(row["candidate"]["counts"]["offered"], 0)
            self.assertEqual(row["candidate"]["percent"]["effective"], 0)
            self.assertEqual(sum(result["transitions"].values()), 6 * len(panels))
            table = markdown(
                dict(
                    split=split,
                    drawings=len(panels),
                    python="3.11",
                    code={"candidate.py": "demo"},
                    data_sha256=FILES[split][1],
                    results={"mixed": result},
                )
            )
            self.assertIn(f"{totals[0]}→0 / {len(panels) * 3}", table)
            self.assertIn(f"{totals[3]}→0 / {len(panels)}", table)
            self.assertIn("mixed/large_middle", table)

    def test_frozen_reference_checksums(self):
        with patch.dict(run.FILES, {"dev": (324, "0" * 64)}):
            with self.assertRaisesRegex(ValueError, "Unexpected input file"):
                read("dev")

    def test_every_frozen_prediction_and_no_link_fallback(self):
        seen = set()
        for split in FILES:
            panels = read(split)
            layouts = Counter()
            for panel in panels:
                inputs = tuple(
                    tuple(obs[key] for key in ("residual", "offset", "correction")) for obs, _, _, _ in panel["cases"]
                )
                self.assertTrue(inputs not in seen, "Duplicated drawing features")
                seen.add(inputs)
                layouts[tuple(panel["stratum"])] += 1
                for observed, states, _, recorded in panel["cases"]:
                    for arm in ARMS:
                        allowed, passed, link = states[arm]
                        x = Observation(
                            **{**observed, "neighbors": tuple(observed["neighbors"])},
                            allowed=allowed,
                            passed=passed,
                            link=link,
                        )
                        self.assertEqual(baseline(x), recorded[arm])
                        if allowed:
                            self.assertNotIn(link, ("gap", "conflict"))
                            self.assertTrue(x.legacy or link in ("member", "partial"))
                        if arm == "absent":
                            self.assertEqual(link, "unknown")
                            self.assertFalse(allowed and not x.legacy)
            self.assertEqual(len(layouts), 18)
            self.assertEqual(set(layouts.values()), {len(panels) // 18})


if __name__ == "__main__":
    unittest.main()
