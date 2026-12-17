import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from src.cad_controller import CADController
from src.cad_database import CADDatabase
from src.cad_understanding import view_grounding


def fake_document(name, full_name, read_only=False):
    doc = MagicMock()
    doc.Name = name
    doc.FullName = full_name
    doc.Path = str(Path(full_name).parent) if full_name else ""
    doc.ReadOnly = read_only
    doc.Saved = True
    return doc


def controller_with_documents(documents):
    class Documents:
        @property
        def Count(self):
            return len(documents)

        def Item(self, index):
            return documents[index]

    collection = Documents()

    class Application:
        Documents = collection

        @property
        def ActiveDocument(self):
            return documents[0] if documents else None

    acad = Application()
    controller = object.__new__(CADController)
    controller.acad = acad
    controller.doc = acad.ActiveDocument
    controller._ensure_connected = lambda: None
    controller._refresh_active_document = lambda: None
    controller.last_com_error = None
    return controller


def test_document_enumeration_and_close_by_full_path_including_read_only(tmp_path):
    first = fake_document("same.dwg", str(tmp_path / "one" / "same.dwg"))
    read_only = fake_document("same.dwg", str(tmp_path / "two" / "same.dwg"), True)
    third = fake_document("same.dwg", str(tmp_path / "three" / "same.dwg"))
    documents = [first, read_only, third]
    read_only.Close.side_effect = lambda _save: documents.remove(read_only)
    controller = controller_with_documents(documents)

    listed = controller.list_open_documents()
    closed = controller.close_drawing(save=False, filepath=str(tmp_path / "two" / "same.dwg"))

    assert listed["success"] is True
    assert [item["document_index"] for item in listed["documents"]] == [0, 1, 2]
    assert listed["documents"][1]["read_only"] is True
    assert closed["success"] is True
    assert closed["closed_document"]["read_only"] is True
    read_only.Close.assert_called_once_with(False)
    first.Close.assert_not_called()
    third.Close.assert_not_called()
    assert closed["remaining_document_count"] == 2
    assert {item["full_name"] for item in closed["documents"]} == {
        first.FullName.lower(), third.FullName.lower()
    }


def test_close_success_is_not_reversed_by_post_close_refresh_failure(tmp_path):
    doc = fake_document("closed.dwg", str(tmp_path / "closed.dwg"))
    controller = controller_with_documents([doc])
    controller._refresh_active_document = MagicMock(
        side_effect=RuntimeError("temporary post-close COM failure")
    )

    result = controller.close_drawing(save=False, filepath=doc.FullName)

    assert result["success"] is True
    assert result["closed_document"]["full_name"] == doc.FullName.lower()
    assert result["close_verified"] is False
    assert result["remaining_document_count"] is None
    assert result["warnings"]
    doc.Close.assert_called_once_with(False)


def test_close_rejects_saving_read_only_document(tmp_path):
    read_only = fake_document("readonly.dwg", str(tmp_path / "readonly.dwg"), True)
    controller = controller_with_documents([read_only])

    result = controller.close_drawing(save=True, filepath=read_only.FullName)

    assert result["success"] is False
    assert result["error_code"] == "read_only_document"
    read_only.Close.assert_not_called()


def test_lock_status_separates_open_document_dwl_and_windows_sharing_violation(tmp_path):
    path = tmp_path / "提交版.dwg"
    path.write_bytes(b"DWG fixture")
    doc = fake_document(path.name, str(path))
    controller = controller_with_documents([doc])
    (tmp_path / "提交版.dwl").write_text("fixture", encoding="utf-8")

    with patch("src.cad_controller.os.open", side_effect=OSError(32, "sharing violation")) as os_open:
        result = controller.get_drawing_lock_status(str(path))

    assert result["success"] is True
    assert result["open_in_autocad"] is True
    assert result["dwl_files"]
    assert result["locked"] is True
    assert result["lock_source"] == "windows_sharing_violation"
    assert result["can_replace"] is False
    os_open.assert_called_once()


@pytest.mark.skipif(os.name != "nt", reason="Windows executable upgrade workflow")
def test_upgrade_script_installs_verifies_and_restarts_dummy_executable(tmp_path):
    source = shutil.which("whoami.exe")
    assert source and Path(source).is_file()
    script = Path(__file__).resolve().parents[1] / "scripts" / "upgrade_cad_mcp.ps1"
    installed = tmp_path / "cad-mcp.exe"

    completed = subprocess.run([
        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", str(script), "-NewExe", source, "-InstallPath", str(installed),
        "-RestartArguments", "/?",
    ], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45)

    assert completed.returncode == 0, completed.stdout + completed.stderr
    payload = json.loads(completed.stdout.strip().splitlines()[-1])
    assert payload["ok"] is True
    assert payload["stage"] == "complete"
    assert installed.read_bytes() == Path(source).read_bytes()


def view_db(tmp_path):
    db = CADDatabase(str(tmp_path / "view.db"))
    db.configure_context(
        workspace_root=str(tmp_path), conversation_id="view", thread_id="view",
        drawing_name="view.dwg", drawing_path=str(tmp_path / "view.dwg"),
    )
    return db


def test_explicit_raster_target_missing_is_failure_with_four_stages(tmp_path):
    result = view_grounding.export_view_image_with_mapping(
        filepath=str(tmp_path / "missing.png"),
        include_overlay=True,
        database=view_db(tmp_path),
    )
    snapshot = result["data"]["snapshot"]

    assert result["ok"] is False
    assert result["data"]["status"] == "failed"
    assert not (tmp_path / "missing.png").exists()
    assert set(snapshot["stages"]) == {"cad_export", "rasterization", "overlay", "mapping"}
    assert snapshot["stages"]["rasterization"]["status"] == "failed"
    assert snapshot["visual_evidence_generated"] is False


def test_failed_live_export_does_not_reuse_stale_raster_as_visual_evidence(tmp_path):
    target = tmp_path / "stale.png"
    target.write_bytes(b"stale raster from an earlier export")
    with patch("src.cad_tools.file_tools.ctrl") as ctrl, patch(
        "src.cad_tools.file_tools.export_view_image",
        return_value="导出失败: simulated COM failure",
    ):
        ctrl.has_document = True
        result = view_grounding.export_view_image_with_mapping(
            filepath=str(target), include_overlay=True, database=view_db(tmp_path),
        )

    snapshot = result["data"]["snapshot"]
    assert result["ok"] is False
    assert snapshot["stages"]["cad_export"]["status"] == "failed"
    assert snapshot["visual_evidence_generated"] is False
    assert snapshot["vlm_ready"] is False


def test_svg_only_snapshot_is_explicitly_degraded_and_pillow_detection_is_accurate(tmp_path):
    from src.cad_controller import get_controller
    from src.cad_tools import file_tools

    assert file_tools.ctrl is get_controller()
    assert not file_tools.ctrl.has_document
    result = view_grounding.export_view_image_with_mapping(
        filepath=str(tmp_path / "metadata.wmf"),
        include_overlay=True,
        database=view_db(tmp_path),
    )
    snapshot = result["data"]["snapshot"]
    pillow = snapshot["pillow"]

    assert result["ok"] is True, (result["message"], snapshot["stages"])
    assert result["data"]["status"] == "degraded"
    assert snapshot["stages"]["overlay"]["status"] == "degraded"
    assert snapshot["stages"]["rasterization"]["status"] == "failed"
    assert snapshot["overlay_image_path"].endswith(".svg")
    assert snapshot["visual_evidence_generated"] is False
    expected_pillow = importlib.util.find_spec("PIL") is not None
    assert pillow["available"] is expected_pillow
    if expected_pillow:
        assert pillow["version"]
    else:
        assert pillow["error"]
    assert not any("install Pillow" in warning for warning in result["warnings"])
