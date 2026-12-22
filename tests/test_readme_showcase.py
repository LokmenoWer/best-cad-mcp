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
    ROOT / "examples" / "planetary-drive" / "README.md",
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
        # The English README is also the long description on PyPI.
        for base in ("github.com/LokmenoWer/best-cad-mcp/blob/", "raw.githubusercontent.com/LokmenoWer/best-cad-mcp/"):
            prefix = "https://" + base
            if target.startswith(prefix):
                ref, _, resource = target[len(prefix) :].partition("/")
                assert ref in {"master", "v1.10.0"} and resource, target
                target = resource
                break
        if not target or target.startswith(("https://", "http://", "mailto:")):
            continue
        path = (readme.parent / target).resolve()
        if not path.exists():
            missing.append(target)
    assert not missing, f"Broken local links in {readme}: {missing}"


@pytest.mark.parametrize("filename", ["README.md", "README.zh-CN.md"])
def test_main_readmes_retain_earlier_autocad_examples(filename: str):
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


@pytest.mark.parametrize("filename, suffix", [("README.md", ""), ("README.zh-CN.md", "-zh")])
def test_bilingual_walkthrough_tracks_the_downloadable_case(filename: str, suffix: str):
    import tomllib

    text = (ROOT / filename).read_text(encoding="utf-8")
    folder = ROOT / "examples" / "planetary-drive"
    native = json.loads((folder / "verification.json").read_text(encoding="utf-8"))
    compare = json.loads((folder / "dxf-verification.json").read_text(encoding="utf-8"))
    for target in (
        "orbit-09.dwg",
        "orbit-10.dwg",
        "orbit-09.DXF",
        "orbit-10.DXF",
        "orbit-10.pdf",
        "verification.json",
        "dxf-verification.json",
        "generate_demo.py",
    ):
        assert f"examples/planetary-drive/{target}" in text
    images = re.findall(r"!\[[^\]]+\]\(([^)]+)\)", text)
    assert [Path(path).name for path in images] == [
        f"orbit-hero{suffix}.jpg",
        f"orbit-proof{suffix}.png",
        f"orbit-recovery{suffix}.png",
        f"orbit-label{suffix}.png",
        "orbit-sheet.png",
    ]
    if not suffix:
        assert all(path.startswith("https://raw.githubusercontent.com/") for path in images)
        assert "<!-- mcp-name: io.github.LokmenoWer/best-cad-mcp -->" in text
    assert "P-018" in text and str(native["entities"]) in text and str(compare["unchanged"]) in text
    assert all(handle in text for handle in (compare["changed_handles"][0], compare["changed_handles"][-1]))
    assert native["reopen_status"] in text and "get_cad_plan_run" in text
    setup, request = [json.loads(block) for block in re.findall(r"```json\n(.*?)\n```", text, re.S)]
    codex = tomllib.loads(re.search(r"```toml\n(.*?)\n```", text, re.S).group(1))
    assert setup["mcpServers"]["best-cad-mcp"]["env"] == codex["mcp_servers"]["best-cad-mcp"]["env"]
    spec = request["spec"]
    assert spec["kind"] == "flange" and spec["count"] == len(compare["changed_handles"])
    assert spec["hole_diameter"] == 9 and spec["pitch_diameter"] == 84
    assert spec["layer"] == "M-FLANGE" and spec["center"] == [339.5, 184]
