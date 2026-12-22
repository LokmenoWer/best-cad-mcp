"""Coverage merges only complete, explicitly versioned verification runs."""

import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from scripts.summarize_autocad_checks import summarize


VERSION = "2.0.1"
TOOLS = {"create_new_drawing", "get_dimension_measurement", "validate_geometry", "plot_preview"}


@pytest.fixture
def reports():
    return {
        "manifest": {
            "version": VERSION,
            "setup": [],
            "cases": {
                "example": {"passed": True, "calls": 2, "tools": ["create_new_drawing"], "refusals": ["plot_preview"]}
            },
        },
        "dimensions": {
            "version": VERSION,
            "ok": True,
            "reopened": True,
            "failures": {},
            "timeline": [{"tool": "get_dimension_measurement", "is_error": False}],
        },
        "workflow": {
            "version": VERSION,
            "saved_and_reopened": True,
            "validation_passed": True,
            "timeline": [{"tool": "validate_geometry", "is_error": False}],
        },
        "interactive": {
            "version": VERSION,
            "case": "preview",
            "passed": True,
            "timeline": [{"tool": "plot_preview", "is_error": False}],
        },
    }


def merge(reports):
    return summarize(
        TOOLS, VERSION, [reports["manifest"]], reports["dimensions"], reports["workflow"], [reports["interactive"]]
    )


def test_separate_preview_evidence_can_confirm_a_previously_refused_tool(reports):
    summary = merge(reports)
    assert summary["tools_with_successful_reply"] == 4
    assert summary["tools_with_success_and_refusal"] == 1
    assert not summary["refusal_only"]


def test_unknown_server_version_cannot_authorize_unversioned_reports(reports):
    for report in reports.values():
        del report["version"]
    with pytest.raises(ValueError, match="version"):
        summarize(TOOLS, None, [reports["manifest"]], reports["dimensions"], reports["workflow"])


@pytest.mark.parametrize("source", ["manifest", "dimensions", "workflow", "interactive"])
@pytest.mark.parametrize("version", [None, "2.0.0"])
def test_unknown_or_different_version_cannot_publish_as_current(reports, source, version):
    if version is None:
        del reports[source]["version"]
    else:
        reports[source]["version"] = version
    with pytest.raises(ValueError, match="version"):
        merge(reports)


@pytest.mark.parametrize(
    "source,field",
    [
        ("workflow", "saved_and_reopened"),
        ("workflow", "validation_passed"),
        ("dimensions", "ok"),
        ("dimensions", "reopened"),
        ("interactive", "passed"),
    ],
)
@pytest.mark.parametrize("value", [False, "false", 1])
def test_only_json_true_confirms_a_pass(reports, source, field, value):
    reports[source][field] = value
    with pytest.raises(ValueError):
        merge(reports)


@pytest.mark.parametrize("failures", [None, False, [], {"radial": "failed"}])
def test_missing_or_invalid_dimension_failures_are_not_a_clean_run(reports, failures):
    reports["dimensions"]["failures"] = failures
    with pytest.raises(ValueError, match="dimension"):
        merge(reports)


@pytest.mark.parametrize("calls", [None, [], [None], [{"tool": "plot_preview", "is_error": 0}]])
def test_malformed_operator_timeline_cannot_be_counted(reports, calls):
    reports["interactive"]["timeline"] = calls
    with pytest.raises(ValueError, match="timeline"):
        merge(reports)


@pytest.mark.parametrize("interactive", [False, True])
def test_clients_record_server_version_even_when_a_probe_aborts(monkeypatch, tmp_path, interactive):
    import src
    from scripts import verify_autocad_interactive, verify_dimension_edits

    driver = verify_autocad_interactive if interactive else verify_dimension_edits
    output = tmp_path / "check"
    args = ["verify", "--output-dir", str(output)]
    if interactive:
        args.extend(["--case", "preview"])
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
        monkeypatch.setattr("builtins.input", lambda _: "")
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(src, "server", SimpleNamespace(mcp=SimpleNamespace(version=VERSION)), raising=False)
    monkeypatch.setattr(driver, "Client", MagicMock())
    monkeypatch.setattr(driver, "logging", SimpleNamespace(shutdown=lambda: None))
    monkeypatch.setattr(driver, "os", SimpleNamespace(environ={}))
    monkeypatch.setattr(driver, "probe" if interactive else "verify", AsyncMock(side_effect=RuntimeError("aborted")))
    if interactive:
        with pytest.raises(RuntimeError, match="aborted"):
            driver.main()
    else:
        assert driver.main() == 1
    report = json.loads((output / "report.json").read_text(encoding="utf-8"))
    assert report["version"] == VERSION
    assert report["passed" if interactive else "ok"] is False
