"""Offline contracts for the live MCP README demo clients."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from src.cad_understanding.plan import dry_run_cad_plan, validate_cad_plan


ROOT = Path(__file__).resolve().parents[1]


def _load_client(module_name: str, path: Path):
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def a4_client():
    return _load_client(
        "a4_readme_demo",
        ROOT / "examples" / "a4-mechanical-detail" / "generate_demo.py",
    )


def test_a4_sheet_spec_derives_non_a3_coordinates(a4_client):
    sheet = a4_client.SheetSpec()
    sheet.validate()

    assert (sheet.width_mm, sheet.height_mm) == (297.0, 210.0)
    assert (sheet.frame_right_mm, sheet.frame_top_mm) == (287.0, 200.0)
    assert (sheet.title_left_mm, sheet.title_top_mm) == (157.0, 45.0)


def test_every_a4_batch_validates_and_dry_runs(a4_client):
    batches = [
        batch
        for plan in a4_client.build_plans()
        for batch in a4_client._split_plan(plan)
    ]

    assert len(batches) == 8
    assert sum(len(batch["steps"]) for batch in batches) == 46
    for batch in batches:
        validation = validate_cad_plan(batch)
        assert validation["ok"] is True, validation
        dry_run = dry_run_cad_plan(batch)
        assert dry_run["ok"] is True, dry_run


def test_pdf_media_box_is_converted_to_millimetres(a4_client, tmp_path):
    pdf = tmp_path / "a4.pdf"
    pdf.write_bytes(
        b"%PDF-1.4\n1 0 obj <</Type /Page /MediaBox [0 0 842 595]>> endobj\n"
        b"2 0 obj <</Type /Pages /Count 1>> endobj\n"
    )

    metrics = a4_client._pdf_metrics(pdf)

    assert metrics["page_count"] == 1
    assert metrics["width_mm"] == pytest.approx(297.0388889)
    assert metrics["height_mm"] == pytest.approx(209.9027778)


def test_checked_in_a4_report_matches_the_successful_live_run(a4_client):
    report = json.loads(
        (ROOT / "examples" / "a4-mechanical-detail" / "verification-report.json")
        .read_text(encoding="utf-8")
    )

    assert all(report["acceptance"].values())
    assert len(report["phases"]) == 8
    assert sum(phase["step_count"] for phase in report["phases"]) == 46
    assert report["verification"]["entity_count"] == 35
    assert report["verification"]["geometry"]["issue_count"] == 0
    assert report["exports"]["pdf_metrics"]["page_count"] == 1
    assert report["exports"]["pdf_metrics"]["width_mm"] == pytest.approx(297.0, abs=1.0)
    assert report["exports"]["pdf_metrics"]["height_mm"] == pytest.approx(210.0, abs=1.0)


def test_flange_annotation_batches_accept_prior_dimension_handle():
    client = _load_client(
        "flange_readme_demo",
        ROOT / "examples" / "live-flange-coupling-demo" / "generate_demo.py",
    )
    batches = client._split_plan(client.build_annotation_plan(), max_steps=10)
    state = {}
    next_handle = 1

    for batch in batches:
        batch["variables"].update(state)
        validation = validate_cad_plan(batch)
        assert validation["ok"] is True, validation
        for step in batch["steps"]:
            saved = step.get("save_as")
            if saved:
                state[saved.lstrip("$")] = f"H{next_handle}"
                next_handle += 1

    assert "dim_pcd" in state


def test_vlm_review_report_is_grounded_and_locked_to_the_real_raster():
    demo = ROOT / "examples" / "a4-mechanical-detail"
    report = json.loads((demo / "vlm-verification.json").read_text(encoding="utf-8"))
    observation = json.loads((demo / "vlm-review-observed.json").read_text(encoding="utf-8"))

    assert report["validation"]["ok"] is True
    assert report["dwg_modified_by_review"] is False
    statuses = [finding["status"] for finding in report["stored_findings"]]
    assert statuses.count("grounded") == 4
    assert statuses.count("ambiguous") == 1
    assert report["semantic_fusion"]["message"] == "Fused 4 VLM finding(s) into the semantic graph."

    source = report["source_image"]
    assert source == observation["source_image"]
    image = ROOT / source["path"]
    assert hashlib.sha256(image.read_bytes()).hexdigest() == source["sha256"]
