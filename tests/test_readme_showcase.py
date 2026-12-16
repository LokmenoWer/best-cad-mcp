"""Keep the README showcase links and recorded metrics truthful."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
READMES = [
    ROOT / "README.md",
    ROOT / "README.zh-CN.md",
    ROOT / "examples" / "a4-mechanical-detail" / "README.md",
    ROOT / "examples" / "live-flange-coupling-demo" / "README.md",
]
LOCAL_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")


@pytest.mark.parametrize("readme", READMES, ids=lambda path: path.name)
def test_local_markdown_links_resolve(readme: Path):
    text = readme.read_text(encoding="utf-8")
    missing = []
    for target in LOCAL_LINK_RE.findall(text):
        target = target.strip().split("#", 1)[0]
        if not target or target.startswith(("https://", "http://", "mailto:")):
            continue
        path = (readme.parent / target).resolve()
        if not path.exists():
            missing.append(target)
    assert not missing, f"Broken local links in {readme}: {missing}"


@pytest.mark.parametrize("filename", ["README.md", "README.zh-CN.md"])
def test_main_readmes_link_all_three_real_autocad_examples(filename: str):
    text = (ROOT / filename).read_text(encoding="utf-8")

    for artifact in (
        "docs/images/readme-cad-real.png",
        "docs/images/live-flange-coupling-demo.png",
        "docs/images/a4-flanged-hub-detail.png",
        "examples/a4-mechanical-detail/a4-flanged-hub-detail-showcase.pdf",
        "examples/live-flange-coupling-demo/flange-coupling-assembly-readme-demo.pdf",
        "examples/a4-mechanical-detail/vlm-review-observed.json",
        "examples/a4-mechanical-detail/vlm-verification.json",
        "docs/images/a4-flanged-hub-detail-vlm-overlay.png",
    ):
        assert artifact in text
    assert "163" in text
    assert "297.039" in text
    assert "0.13 px" not in text


def test_flange_readme_matches_latest_recorded_run():
    example = ROOT / "examples" / "live-flange-coupling-demo"
    report = json.loads((example / "verification-report.json").read_text(encoding="utf-8"))
    readme = (example / "README.md").read_text(encoding="utf-8")

    phase_count = len(report["phases"])
    step_count = sum(phase["step_count"] for phase in report["phases"])
    assert (phase_count, step_count) == (19, 163)
    assert f"{phase_count} bounded generation phases with {step_count} steps" in readme
    assert report["verification_summary"]["post_repair_geometry_issue_count"] == 0
    assert "0 autonomous repair plans" in readme
