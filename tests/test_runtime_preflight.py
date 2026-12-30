import json
import tomllib
from types import SimpleNamespace

import pytest

from src import doctor
from src.cad_controller import CADController
from src.cad_tools import utility_tools


@pytest.mark.parametrize(
    ("version", "supported"),
    [
        ("1.27.2", False),
        ("2.0.0rc1", False),
        ("2.0.0", True),
        ("2.9.1", True),
        ("3.0.0", False),
        ("not-a-version", False),
    ],
)
def test_mcp_sdk_version_range(version, supported):
    assert utility_tools._mcp_sdk_version_supported(version) is supported


def test_distribution_version_failure_is_reported_as_missing(monkeypatch):
    def fail_version_lookup(distribution_name):
        raise RuntimeError(f"metadata unavailable for {distribution_name}")

    monkeypatch.setattr(utility_tools.importlib.metadata, "version", fail_version_lookup)

    assert utility_tools._distribution_version("mcp") == ""


def test_doctor_cli_json_success(monkeypatch, capsys):
    monkeypatch.setattr(
        doctor.utility_tools,
        "check_runtime_environment",
        lambda **kwargs: {
            "ok": True,
            "message": "Runtime preflight passed.",
            "data": {"checks": []},
            "handles": [],
            "warnings": [],
            "next_tools": [],
        },
    )

    exit_code = doctor.main(["--json"])
    output = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert output["ok"] is True


@pytest.mark.parametrize("fallback", [False, True])
def test_doctor_reports_successful_progid_without_changing_visibility(monkeypatch, capsys, fallback):
    monkeypatch.setattr(CADController, "_instance", None)
    controller = CADController()
    monkeypatch.setattr(utility_tools, "ctrl", controller)
    requested = "AutoCAD.Application.24.0"
    matched = "AutoCAD.Application" if fallback else requested
    monkeypatch.setenv("CAD_MCP_AUTOCAD_PROGID", requested)
    monkeypatch.setattr(controller, "_autocad_prog_id_candidates", lambda: [requested, "AutoCAD.Application"])
    app = SimpleNamespace(Visible=False, Documents=SimpleNamespace(Count=0))

    def attach(progid):
        if progid != matched:
            raise OSError(progid)
        return app

    monkeypatch.setattr("win32com.client.GetActiveObject", attach)
    doctor.main(["--check-autocad", "--json"])
    report = json.loads(capsys.readouterr().out)
    live = next(row for row in report["data"]["checks"] if row["name"] == "autocad_com_live")
    assert live["ok"] and live["progid"] == matched
    assert live["progid_fallback"] is fallback
    assert matched in doctor.format_human(report)
    assert app.Visible is False

    # A later failed probe must not advertise the previous match.
    monkeypatch.setattr(controller, "_autocad_prog_id_candidates", lambda: [])
    failed = utility_tools.check_runtime_environment(check_autocad=True)
    blocker = next(row for row in failed["data"]["blockers"] if row["name"] == "autocad_com_live")
    assert "progid" not in blocker


def test_doctor_cli_human_failure(monkeypatch, capsys):
    monkeypatch.setattr(
        doctor.utility_tools,
        "check_runtime_environment",
        lambda **kwargs: {
            "ok": False,
            "message": "Runtime preflight failed.",
            "data": {
                "checks": [
                    {
                        "name": "autocad_com_live",
                        "ok": False,
                        "required": True,
                        "detail": "not connected",
                        "remediation": "Start AutoCAD.",
                    }
                ]
            },
            "handles": [],
            "warnings": [],
            "next_tools": [],
        },
    )

    exit_code = doctor.main(["--check-autocad"])
    output = capsys.readouterr().out

    assert exit_code == 1
    assert "BLOCKER" in output
    assert "Start AutoCAD" in output


def test_visual_optional_modules_satisfy_required_visual_preflight(monkeypatch, tmp_path):
    monkeypatch.setenv("CAD_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(utility_tools.platform, "system", lambda: "Windows")
    monkeypatch.setattr(utility_tools.platform, "platform", lambda: "Windows-UnitTest")
    monkeypatch.setattr(utility_tools, "_module_available", lambda name: True)
    monkeypatch.setattr(utility_tools.shutil, "which", lambda name: None)
    monkeypatch.setattr(utility_tools, "_first_existing_path", lambda paths: "")

    result = utility_tools.check_runtime_environment(
        check_autocad=False,
        require_visual_export=True,
    )

    assert result["ok"] is True
    visual = [
        check for check in result["data"]["checks"]
        if check["name"] == "visual_review_renderer"
    ][0]
    assert visual["detail"] == "python:cairosvg+Pillow"


def test_runtime_preflight_rejects_mcp_v1(monkeypatch, tmp_path):
    monkeypatch.setenv("CAD_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(utility_tools.platform, "system", lambda: "Windows")
    monkeypatch.setattr(utility_tools.platform, "platform", lambda: "Windows-UnitTest")
    monkeypatch.setattr(utility_tools, "_module_available", lambda name: True)
    monkeypatch.setattr(utility_tools, "_distribution_version", lambda name: "1.27.2")

    result = utility_tools.check_runtime_environment(check_autocad=False)

    assert result["ok"] is False
    blocker = next(
        check for check in result["data"]["blockers"]
        if check["name"] == "mcp_sdk_version"
    )
    assert blocker["required"] is True
    assert "mcp=1.27.2" in blocker["detail"]
    assert ">=2.0.0,<3.0.0" in blocker["detail"]


def test_strict_startup_preflight_blocks(monkeypatch):
    from src import server

    monkeypatch.setenv("CAD_MCP_STRICT_PREFLIGHT", "1")
    monkeypatch.setenv("CAD_MCP_PREFLIGHT_CHECK_AUTOCAD", "0")
    monkeypatch.setattr(
        server.utility_tools,
        "check_runtime_environment",
        lambda **kwargs: {
            "ok": False,
            "data": {"blockers": [{"name": "workspace_root", "detail": "not writable"}]},
        },
    )

    with pytest.raises(RuntimeError, match="strict preflight failed"):
        server._run_strict_startup_preflight()


def test_pyproject_exposes_doctor_and_visual_extra():
    with open("pyproject.toml", "rb") as handle:
        config = tomllib.load(handle)

    assert config["project"]["scripts"]["cad-mcp-doctor"] == "src.doctor:main"
    assert "visual" in config["project"]["optional-dependencies"]
