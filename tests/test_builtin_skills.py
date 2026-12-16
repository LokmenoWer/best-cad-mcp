"""Regression contracts for the repository's built-in CAD skill assets."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from src.cad_understanding.plan import (
    dry_run_cad_plan,
    resolve_plan_variables,
    validate_cad_plan,
)


ROOT = Path(__file__).resolve().parents[1]
SKILL_ROOT = ROOT / ".agents" / "skills" / "draw-assembly-diagrams"
SKILL_PATH = SKILL_ROOT / "SKILL.md"
DECISIONS_PATH = SKILL_ROOT / "references" / "request-decisions.md"
SHEET_PATH = SKILL_ROOT / "references" / "sheet-layout.md"
PRECISE_PROMPT_PATH = ROOT / "prompts" / "precise_draw_from_spec.md"
COPY_PROMPT_PATH = ROOT / "prompts" / "copy_drawing_from_image.md"


def test_skill_frontmatter_and_relative_references_are_complete():
    skill = SKILL_PATH.read_text(encoding="utf-8")

    assert skill.startswith("---\nname: draw-assembly-diagrams\n")
    assert "\ndescription: >-\n" in skill
    for reference in set(re.findall(r"`(references/[^`]+\.md)`", skill)):
        assert (SKILL_ROOT / reference).is_file(), reference


def test_skill_routes_broad_cad_scenarios_without_fixed_mechanical_defaults():
    skill = SKILL_PATH.read_text(encoding="utf-8")

    for scenario in (
        "part/detail",
        "assembly",
        "architectural",
        "electrical",
        "schematic",
        "generic 2D",
        "3D",
        "Existing DWG inspection",
        "Existing DWG repair",
        "One-image drawing trace/copy",
        "Export-only or save-only",
    ):
        assert scenario in skill
    assert "references/request-decisions.md" in skill
    assert "references/sheet-layout.md" in skill
    assert "No fixed paper size" in skill
    assert 'prepare_image_trace(image_path, domain="mechanical")' not in skill
    assert 'compile_image_spec_to_cad_plan(image_id=..., units="mm"' not in skill
    assert 'overlay_granularity="both")' not in skill


def test_request_decisions_ask_only_for_unresolved_material_choices():
    decisions = DECISIONS_PATH.read_text(encoding="utf-8")

    assert "Inspect Before Asking" in decisions
    assert "one interaction" in decisions
    assert "Sheet size and orientation" in decisions
    assert "Do not ask for values already established" in decisions
    assert "Never overwrite an explicit choice" in decisions
    assert "host forbids" in decisions
    assert "Keep permission separate from preferences" in decisions
    assert not re.search(r"(?i)default\s+(?:paper\s+size\s+)?(?:is\s+)?A3", decisions)


def test_sheet_reference_covers_iso_orientations_and_custom_media():
    sheet = SHEET_PATH.read_text(encoding="utf-8")
    dimensions = {
        name: (int(width), int(height))
        for name, width, height in re.findall(
            r"^\| (A[0-4]) \| (\d+) x (\d+) \|$", sheet, re.MULTILINE
        )
    }

    assert dimensions == {
        "A0": (841, 1189),
        "A1": (594, 841),
        "A2": (420, 594),
        "A3": (297, 420),
        "A4": (210, 297),
    }
    assert "For landscape, swap width and height" in sheet
    assert "A4 landscape is 297 x 210 mm" in sheet
    assert "A2 portrait is 420 x 594 mm" in sheet
    assert "custom sheets" in sheet
    assert "configured custom layout or template" in sheet
    assert re.search(r"No paper\s+size is the default", sheet)
    assert "frame_max = (W - R, H - T)" in sheet
    assert "fit_ratio = min(AW / CW, AH / CH)" in sheet
    assert "verify both the PDF page dimensions/orientation" in sheet


def _a4_landscape_plan() -> dict:
    sheet = SHEET_PATH.read_text(encoding="utf-8")
    section = sheet.split("### Non-A3 CADPlan Example: A4 Landscape", 1)[1]
    match = re.search(r"```json\n(.*?)\n```", section, re.DOTALL)
    assert match is not None
    return json.loads(match.group(1))


def test_non_a3_example_is_a_valid_executable_cadplan_with_derived_coordinates():
    plan = _a4_landscape_plan()

    validation = validate_cad_plan(plan)
    assert validation["ok"] is True, validation
    dry_run = dry_run_cad_plan(plan)
    assert dry_run["ok"] is True, dry_run

    resolved = resolve_plan_variables(plan)["plan"]
    outer = resolved["steps"][0]["args"]
    inner = resolved["steps"][1]["args"]
    assert (outer["x2"], outer["y2"]) == (297.0, 210.0)
    assert (inner["x1"], inner["y1"], inner["x2"], inner["y2"]) == (
        20.0,
        10.0,
        287.0,
        200.0,
    )
    assert (outer["x2"], outer["y2"]) != (420.0, 297.0)


@pytest.mark.parametrize("size", ["A0", "A1", "A2", "A4"])
def test_precise_prompt_carries_each_non_a3_iso_size(size: str):
    prompt = PRECISE_PROMPT_PATH.read_text(encoding="utf-8")

    assert "## Requirement Decisions" in prompt
    assert "## Sheet And Layout Contract" in prompt
    assert re.search(rf"\b{size}\b", prompt)
    assert "No size is the default" in prompt
    assert "actual PDF page dimensions/orientation" in prompt


def test_image_prompt_preserves_domain_instead_of_forcing_mechanical():
    prompt = COPY_PROMPT_PATH.read_text(encoding="utf-8")

    assert "Set `domain` from the prepared trace context" in prompt
    assert '"domain": "generic"' in prompt
    assert "Do not force mechanical" in prompt
