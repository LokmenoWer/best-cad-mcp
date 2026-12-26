"""Exercise native drafting readbacks in a separate, empty AutoCAD process."""

import os

import pytest

from src.cad_controller import CADController
from src.cad_database import CADDatabase
from src.cad_tools import dimension_tools, edit_tools, query_tools, text_tools
from src.cad_understanding import constraints, dimension_binding, plan, validators
from src.document_scope import document_scope

pytestmark = pytest.mark.autocad_com


@pytest.fixture
def private_drawing(monkeypatch):
    if os.environ.get("CAD_MCP_RUN_LIVE") != "1":
        pytest.skip("Opt in with CAD_MCP_RUN_LIVE=1 on a host with AutoCAD.")
    import win32com.client
    import win32process

    existing = set(win32process.EnumProcesses())
    app = win32com.client.DispatchEx(os.environ.get("CAD_MCP_AUTOCAD_PROGID", "AutoCAD.Application.23.1"))
    pid = win32process.GetWindowThreadProcessId(app.HWND)[1]
    if not pid or pid in existing or app.Visible:
        pytest.skip("Could not isolate a private AutoCAD process.")
    ctrl = object.__new__(CADController)
    ctrl._initialized = False
    ctrl.__init__()
    ctrl.acad = app
    monkeypatch.setattr(ctrl, "_get_active_autocad", lambda: app)
    for module in (dimension_tools, edit_tools, query_tools, text_tools):
        monkeypatch.setattr(module, "ctrl", ctrl)
    try:
        # Some /Automation profiles open a blank Drawing1 at startup.
        if app.Documents.Count > 1:
            pytest.skip("Unexpected documents in the new process.")
        doc = app.ActiveDocument if app.Documents.Count else app.Documents.Add()
        if doc.FullName or doc.ModelSpace.Count:
            pytest.skip("The startup drawing is not blank.")
        try:
            assert ctrl._wait_quiescent(timeout=10)
            with document_scope() as scope:
                scope.check(doc)
                yield ctrl, doc
        finally:
            doc.Close(False)
    finally:
        if app.Documents.Count == 0:
            app.Quit()


def test_native_drafting_readbacks(private_drawing, tmp_path, monkeypatch):
    ctrl, doc = private_drawing
    db = CADDatabase(str(tmp_path / "drafting.db"))
    monkeypatch.setattr(query_tools, "db", db)
    monkeypatch.setattr(edit_tools, "db", db)
    assert ctrl.create_layer("MCP_DIM")["success"]
    assert ctrl.create_layer("MCP_DIM")["existing"]
    assert ctrl.set_current_layer("MCP_DIM")["success"]
    doc.SetVariable("DIMTXT", 4.5)
    doc.SetVariable("DIMASZ", 4.3)
    style = ctrl.copy_dim_style(new_name="MCP_ASSEMBLY", source="document")
    assert style["success"], style
    assert style["style"]["text_height"] == pytest.approx(4.5)
    assert style["style"]["arrow_size"] == pytest.approx(4.3)
    table = text_tools.add_table(0, 120, 13, 6, 8, 25, unmerge_title=True, cell_alignment=5)
    assert table.ok, table
    line = ctrl.add_line(154, 296, 248, 296)
    arc = ctrl.add_arc(248, 302, 6, 270, 90)
    refs = [{"handle": line.Handle, "snap": "start"}, {"handle": arc.Handle, "snap": "max"}]
    slot = dimension_tools.add_linear_dimension(154, 302, 254, 302, 204, 330, feature_refs=refs)
    assert slot.ok, slot
    diameter = dimension_tools.add_linear_dimension(150, 165, 150, 315, 192, 240)
    assert diameter.ok, diameter
    profile = ctrl.add_polyline([0, 0, 10, 0, 10, 10, 0, 10])
    arrow = ctrl.add_polyline([20, 2, 21, 0, 22, 2])
    scan = query_tools.scan_all_entities(detail_level="standard", require_complete=True)
    assert scan.ok, scan
    items = constraints.extract_dimension_constraints(db)["data"]["constraints"]
    span = next(item for item in items if slot.fields["handle"] in item["target_handles"])
    assert span["status"] == "satisfied" and span["actual"] == pytest.approx(100)
    snapshot = dimension_binding.bind_all_dimensions(db)["data"]["reference_snapshot"]
    assert snapshot["feature_refs_by_handle"] == {slot.fields["handle"]: refs}
    assert constraints.extract_dimension_constraints(db, reference_snapshot=snapshot)["ok"]
    arc_report = validators.validate_geometry(["annotation_overlap"], db,
                                              annotation_boxes=[{"bbox": [253, 301, 255, 303]}])
    assert arc.Handle in arc_report["handles"], arc_report
    assert arc_report["data"]["validation_report"]["coverage"]["annotation_overlap"]["status"] == "failed"
    report = validators.validate_geometry(["annotation_overlap"], db,
                                          annotation_boxes=[{"bbox": [165, 285, 194, 293]}])
    assert diameter.fields["handle"] in report["handles"], report
    validators.validate_geometry(["unclosed_polylines"], db)
    assert not validators.propose_repair_plan([], db)["data"]["plan"]["steps"]
    repair = validators.propose_repair_plan([], db, boundary_handles=[profile.Handle])["data"]["plan"]
    assert len(repair["steps"]) == 1
    result = plan.execute_cad_plan(repair, allow_modify=True, transactional=False)
    assert result["ok"], result["message"]
    assert profile.Closed and not arrow.Closed
