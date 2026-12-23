"""Exercise void ActiveX table methods through the controller and public tool adapters."""

import math
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.cad_controller import CADController
from src.cad_tools import text_tools
from src.document_scope import UndoGroup, document_scope
from src.operation_result import failure_message


class Table:
    """Native-style storage. AutoCAD 2020 has no AutoRowHeight switch."""

    ObjectName = "AcDbTable"
    Handle = "B0"

    def __init__(self, rows=4, columns=2):
        self.Rows = rows
        self.Columns = columns
        self.heights = [9.0] * rows
        self.widths = [30.0] * columns
        self.cells = [[""] * columns for _ in range(rows)]
        self.fonts = {1: 3.0, 2: 3.0, 4: 3.0}
        self.margins = {}
        self.ignored = set()
        self.writes = []
        self.margin_reads = []
        self.Update = Mock()

    def _set(self, name, store, key, value):
        self.writes.append((name, key, value))
        if name not in self.ignored and (name, key) not in self.ignored:
            store[key] = value

    def SetCellValue(self, row, col, value):
        self._set("SetCellValue", self.cells[row], col, value)

    def SetText(self, row, col, value):
        self._set("SetText", self.cells[row], col, value)

    def GetText(self, row, col):
        return self.cells[row][col]

    def SetColumnWidth(self, col, value):
        self._set("SetColumnWidth", self.widths, col, value)

    def GetColumnWidth(self, col):
        return self.widths[col]

    def SetRowHeight(self, row, value):
        self._set("SetRowHeight", self.heights, row, value)

    def GetRowHeight(self, row):
        return self.heights[row]

    def GetRowType(self, row):
        return (2, 4)[row] if row < 2 else 1

    def SetTextHeight(self, kind, value):
        self._set("SetTextHeight", self.fonts, kind, value)

    def GetTextHeight(self, kind):
        return math.nextafter(self.fonts[kind], 0)

    def SetMargin(self, row, col, side, value):
        self._set("SetMargin", self.margins, (row, col, side), value)

    def GetMargin(self, row, col, side):
        self.margin_reads.append((row, col, side))
        return self.margins.get((row, col, side), 1.5)

    def GetBoundingBox(self):
        return (0, 0, 0), (sum(self.widths), sum(self.heights), 0)


@pytest.fixture
def cad(monkeypatch):
    table = Table()
    doc = SimpleNamespace(ModelSpace=SimpleNamespace(Count=1, Item=lambda _: table))
    doc.HandleToObject = Mock(return_value=table)
    ctrl = object.__new__(CADController)
    ctrl.doc = doc
    ctrl.acad = SimpleNamespace(ActiveDocument=doc, Documents=SimpleNamespace(Count=1))
    ctrl._ensure_connected = lambda: None
    ctrl._undo_group = UndoGroup("table edits", doc)
    monkeypatch.setattr(text_tools, "ctrl", ctrl)
    return SimpleNamespace(ctrl=ctrl, doc=doc, table=table)


@pytest.mark.parametrize(
    ("field", "invalid"), [("Handle", "B1"), ("ObjectName", "AcDbLine"), ("Rows", None), ("Columns", 0)]
)
def test_rejects_other_objects_or_unreadable_shape_before_edits(cad, field, invalid):
    setattr(cad.table, field, invalid)
    assert not cad.ctrl.get_table_layout("B0")["success"]
    assert failure_message(text_tools.edit_table_cell("B0", 2, 1, "PCD 84"))
    assert failure_message(text_tools.format_table("B0", column_widths=[21]))
    assert not cad.table.writes and not cad.ctrl._undo_group.wrote


@pytest.fixture
def bom(cad, monkeypatch):
    monkeypatch.setattr("src.cad_controller.to_variant_point", lambda *args: args)
    table = cad.table = Table(13, 6)
    cad.doc.ModelSpace.AddTable = Mock(return_value=table)
    cad.doc.HandleToObject.return_value = table
    table.UnmergeCells = Mock()
    table.IsMergedCell = Mock(return_value=(False, 0, 0, 0, 0))
    table.SetCellAlignment = Mock()
    table.GetCellAlignment = Mock(return_value=5)
    return cad


@pytest.mark.parametrize("unmerge,alignment", [(True, 5), (False, 5), (True, None)])
def test_bill_of_materials_title_and_alignment_are_independent(bom, unmerge, alignment):
    result = text_tools.add_table(1, 2, 13, 6, unmerge_title=unmerge, cell_alignment=alignment)
    assert result.ok and result.fields["handle"] == "B0"
    if unmerge:
        bom.table.UnmergeCells.assert_called_once_with(0, 0, 0, 5)
        assert result.fields["unmerge_title"]
    else:
        bom.table.UnmergeCells.assert_not_called()
    assert bom.table.IsMergedCell.call_count == (6 if unmerge else 0)
    assert bom.table.SetCellAlignment.call_count == bom.table.GetCellAlignment.call_count == (78 if alignment else 0)
    assert result.fields.get("cell_alignment") == alignment


@pytest.mark.parametrize("failure,row,col", [
    ("unmerge_title", 0, 0), ("verify_title", 0, 1), ("set_alignment", 1, 2), ("verify_alignment", 1, 2),
])
def test_bom_partial_failure_includes_location_and_never_reinserts(bom, failure, row, col):
    table = bom.table
    if failure == "unmerge_title":
        table.UnmergeCells.side_effect = RuntimeError("call was rejected")
    elif failure == "verify_title":
        table.IsMergedCell.side_effect = [False, True]
    elif failure == "set_alignment":
        table.SetCellAlignment.side_effect = [None] * 8 + [RuntimeError("call was rejected")]
    else:
        table.GetCellAlignment.side_effect = [5] * 8 + [1]
    result = text_tools.add_table(1, 2, 13, 6, unmerge_title=True, cell_alignment=5)
    assert not result.ok and "B0" in result and f"[{row},{col}]" in result
    assert result.fields == dict(handle="B0", phase=failure, row=row, column=col, replay_allowed=False)
    bom.doc.ModelSpace.AddTable.assert_called_once()
    assert table.UnmergeCells.call_count == 1
    if failure == "set_alignment":
        assert table.SetCellAlignment.call_count == 9


def test_table_collision_check_excludes_itself_case_insensitively(cad):
    result = cad.ctrl.get_table_layout("b0")
    assert result["success"] and result["collision_check_complete"]
    assert result["collisions"] == [] and result["bbox"] == [0, 0, 60, 36]
    cad.doc.ModelSpace.Item = lambda _: SimpleNamespace(Handle="A1", ObjectName="AcDbText")
    partial = cad.ctrl.get_table_layout("B0")
    assert partial["layout_complete"] and not partial["collision_check_complete"]
    assert "A1" in partial["layout_warnings"][0]


@pytest.mark.parametrize("method", ["GetRowHeight", "GetColumnWidth", "GetBoundingBox"])
def test_layout_reports_missing_dimensions(cad, method):
    setattr(cad.table, method, Mock(side_effect=RuntimeError("unavailable")))
    result = cad.ctrl.get_table_layout("B0")
    assert not result["success"] and not result["layout_complete"]
    assert result["layout_warnings"] and not cad.table.writes


@pytest.mark.parametrize(
    "args",
    [
        {"row_heights": [7] * 5},
        {"column_widths": [1, 2, 3]},
        {"column_widths": [7], "row_heights": [math.inf]},
        {"column_widths": [12], "data_text_height": 0},
        {"column_widths": [12], "cell_margin_vertical": -1},
        {"row_heights": [12], "cell_margin_horizontal": math.nan},
        {"column_widths": [12], "minimum_row_height": -1},
    ],
)
def test_validate_the_entire_format_before_the_first_put(cad, args):
    assert failure_message(text_tools.format_table("B0", **args))
    assert not cad.table.writes and not cad.ctrl._undo_group.wrote


@pytest.mark.parametrize("row,col", [(-1, 1), (0, -1), (4, 0), (0, 2)])
def test_bad_cell_index_never_reaches_the_native_setter(cad, row, col):
    assert failure_message(text_tools.edit_table_cell("B0", row, col, "PCD 84"))
    assert not cad.table.writes and not cad.ctrl._undo_group.wrote


def test_text_operation_rejects_a_lost_leading_zero_without_replaying(cad):
    cad.table.cells[2][0] = "1"
    cad.table.ignored.add("SetCellValue")
    stale = Mock()
    with document_scope(invalidate=stale):
        result = text_tools.edit_table_cell("B0", 2, 0, "01")
    assert failure_message(result) and "GetText" in result and "[2,0]" in result
    assert cad.table.writes == [("SetCellValue", 0, "01")]
    stale.assert_called_once()


def test_settext_is_used_only_when_setcellvalue_is_absent(cad):
    cad.table.SetCellValue = None
    assert not failure_message(text_tools.edit_table_cell("B0", 2, 1, "PCD 84"))
    assert not failure_message(text_tools.edit_table_cell("B0", 2, 1, ""))
    assert cad.table.writes == [("SetText", 1, "PCD 84"), ("SetText", 1, "")]


@pytest.mark.parametrize("setter", ["SetCellValue", "SetText"])
def test_ignored_text_stops_before_changing_row_height(cad, setter):
    if setter == "SetText":
        cad.table.SetCellValue = None
    cad.table.ignored.add(setter)
    result = cad.ctrl.edit_table_cell("B0", 2, 1, "01", minimum_row_height=12)
    assert not result["success"] and result["cell_text_matches"] is False
    assert cad.table.writes == [(setter, 1, "01")]


def test_final_height_update_cannot_erase_the_verified_text(cad):
    def update():
        if cad.table.heights[2] == 12:
            cad.table.cells[2][1] = "1"

    cad.table.Update.side_effect = update
    result = cad.ctrl.edit_table_cell("B0", 2, 1, "01", minimum_row_height=12)
    assert not result["success"] and result["cell_text_matches"] is False
    assert cad.table.writes == [("SetCellValue", 1, "01"), ("SetRowHeight", 2, 12)]


def test_unavailable_height_setter_prevents_an_incomplete_cell_edit(cad):
    cad.table.SetRowHeight = None
    result = cad.ctrl.edit_table_cell("B0", 2, 1, "01", auto_row_height=False)
    assert not result["success"] and "SetRowHeight" in result["message"]
    assert not result["write_attempted"] and not cad.table.writes


def test_setter_raising_after_a_write_is_never_replayed(cad):
    def partial(row, col, value):
        cad.table.cells[row][col] = value
        raise RuntimeError("setter failed")

    cad.table.SetCellValue = Mock(side_effect=partial)
    stale = Mock()
    with document_scope(invalidate=stale):
        result = cad.ctrl.edit_table_cell("B0", 2, 1, "PCD 84")
    assert not result["success"] and result["write_attempted"] and "Inspect" in result["message"]
    assert cad.table.cells[2][1] == "PCD 84" and not cad.table.writes
    cad.table.SetCellValue.assert_called_once()
    stale.assert_called_once()


@pytest.mark.parametrize(
    "method",
    ["GetText", "GetRowType"]
    + [verb + name for verb in ("Get", "Set") for name in ("Margin", "TextHeight", "ColumnWidth", "RowHeight")],
)
def test_missing_native_methods_fail_before_formatting(cad, method):
    setattr(cad.table, method, None)
    if method == "GetText":
        result = cad.ctrl.edit_table_cell("B0", 2, 1, "PCD 84")
    else:
        result = cad.ctrl.format_table(
            "B0", column_widths=[20], row_heights=[8], data_text_height=2, cell_margin_horizontal=0
        )
    assert not result["success"] and method in result["message"]
    assert not result["write_attempted"] and not cad.table.writes


@pytest.mark.parametrize("invalid", [0, None, False, True, 3, "2", RuntimeError("read failed")])
def test_unknown_row_role_cannot_be_treated_as_an_absent_type(cad, invalid):
    cad.table.GetRowType = Mock(side_effect=[2, invalid])
    result = cad.ctrl.format_table("B0", title_text_height=3, data_text_height=2, column_widths=[22])
    assert not result["success"] and "row" in result["message"]
    assert not result["write_attempted"] and not cad.table.writes


def test_data_only_request_on_a_title_and_header_table_is_rejected_before_writes(cad):
    cad.table.Rows = 2
    result = cad.ctrl.format_table("B0", data_text_height=2.5, row_heights=[8, 9], cell_margin_vertical=0)
    assert not result["success"] and "No matching table rows" in result["message"]
    assert not result["write_attempted"] and not cad.table.writes


def test_table_receipt_distinguishes_verified_and_absent_text_heights(cad):
    cad.table.Rows = 2
    receipt = text_tools.format_table("B0", title_text_height=3, header_text_height=2, data_text_height=2.5)
    assert not failure_message(receipt)
    assert "actual_text_heights:" in receipt and "skipped_text_heights: ['data']" in receipt
    assert "absent row types: data" in receipt
    assert cad.table.writes == [("SetTextHeight", 2, 3.0), ("SetTextHeight", 4, 2.0)]


def test_header_suppressed_table_can_have_data_in_its_second_row(cad):
    cad.table.GetRowType = Mock(side_effect=[2, 1, AssertionError("unnecessary row lookup")])
    result = cad.ctrl.format_table("B0", title_text_height=3, data_text_height=2)
    assert result["success"] and not result["skipped_text_heights"]
    assert result["actual_text_heights"] == pytest.approx({"title": 3, "data": 2})
    assert cad.table.GetRowType.call_count == 2


def test_only_read_types_for_text_height_requests(cad):
    cad.table.GetRowType = Mock(side_effect=AssertionError("not needed"))
    assert cad.ctrl.format_table("B0", row_heights=[6])["success"]
    cad.table.GetRowType.assert_not_called()


@pytest.mark.parametrize(
    ("method", "option", "field"),
    [
        ("GetColumnWidth", {"column_widths": [21]}, "column_width_matches"),
        ("GetRowHeight", {"row_heights": [7]}, "row_height_matches"),
    ],
)
def test_unavailable_dimension_is_distinct_from_an_observed_mismatch(cad, method, option, field):
    native = getattr(cad.table, method)
    setattr(cad.table, method, Mock(side_effect=RuntimeError("property unavailable")))
    result = cad.ctrl.format_table("B0", **option)
    assert not result["success"] and result["write_attempted"] and result[field] is None
    assert "Cannot verify" in result["message"] and "property unavailable" in result["layout_warnings"][0]
    setattr(cad.table, method, lambda index: native(index) + 1)
    mismatch = cad.ctrl.format_table("B0", **option)
    assert not mismatch["success"] and mismatch[field] is False
    assert "not preserved" in mismatch["message"]


@pytest.mark.parametrize(
    ("method", "option", "location"),
    [
        ("GetMargin", {"cell_margin_horizontal": 1}, "[0,0] side 2"),
        ("GetTextHeight", {"header_text_height": 2}, "row type 4"),
        ("GetText", {}, "[2,1]"),
    ],
)
def test_unreadable_format_or_text_reports_the_native_location(cad, method, option, location):
    setattr(cad.table, method, Mock(side_effect=RuntimeError("native reader rejected call")))
    result = cad.ctrl.format_table("B0", **option) if option else cad.ctrl.edit_table_cell("B0", 2, 1, "01")
    assert not result["success"] and result["write_attempted"]
    assert all(part in result["message"] for part in ("Cannot verify", method, location, "Inspect"))
    if method == "GetText":
        assert result["cell_text_matches"] is None


@pytest.mark.parametrize(
    ("method", "option", "message"),
    [
        ("SetColumnWidth", {"column_widths": [21, 25]}, "column widths"),
        ("SetRowHeight", {"row_heights": [7, 6]}, "row heights"),
        ("SetRowHeight", {"minimum_row_height": 10}, "minimum_row_height"),
        ("SetTextHeight", {"data_text_height": 2.1}, "row type 1"),
        (("SetMargin", (3, 1, 8)), {"cell_margin_horizontal": 0.0}, "[3,1] side 8"),
        (("SetMargin", (2, 0, 4)), {"cell_margin_vertical": 0.6}, "[2,0] side 4"),
    ],
)
def test_silently_ignored_formatting_cannot_succeed(cad, method, option, message):
    cad.table.ignored.add(method)
    stale = Mock()
    with document_scope(invalidate=stale):
        result = text_tools.format_table("B0", **option)
    assert failure_message(result) and message in result and "Inspect" in result
    assert cad.ctrl._undo_group.wrote
    stale.assert_called_once()


def test_text_can_be_verified_even_if_a_later_minimum_height_put_is_ignored(cad):
    cad.table.ignored.add("SetRowHeight")
    result = cad.ctrl.edit_table_cell("B0", 2, 1, "PCD 84", minimum_row_height=11)
    assert not result["success"] and result["cell_text_matches"] is True
    assert result["actual_row_heights"][2] == 9


def test_unavailable_auto_flag_cannot_be_reported_as_enabled(cad):
    for result in (
        cad.ctrl.edit_table_cell("B0", 2, 1, "x", auto_row_height=True),
        cad.ctrl.format_table("B0", auto_row_height=True, row_heights=[9]),
        cad.ctrl.format_table("B0", auto_row_height=False),
    ):
        assert not result["success"] and result["auto_row_height_supported"] is False
    assert not cad.table.writes and not hasattr(cad.table, "AutoRowHeight")


@pytest.mark.parametrize("editing", [True, False])
def test_auto_flag_is_checked_again_after_native_update(cad, editing):
    cad.table.AutoRowHeight = -1
    cad.table.Update.side_effect = lambda: setattr(cad.table, "AutoRowHeight", -1)
    result = (
        cad.ctrl.edit_table_cell("B0", 2, 1, "01", auto_row_height=False)
        if editing
        else cad.ctrl.format_table("B0", row_heights=[7], auto_row_height=False)
    )
    assert not result["success"] and result["auto_row_height_supported"] and result["write_attempted"]
    assert "AutoRowHeight" in result["message"] and "after Update" in result["message"]
    assert cad.ctrl._undo_group.wrote


def test_ignored_auto_flag_stops_before_other_setters(cad):
    class FixedTable(Table):
        AutomaticRowHeight = property(lambda self: True, lambda self, value: None)

    cad.doc.HandleToObject.return_value = table = FixedTable()
    result = cad.ctrl.format_table("B0", row_heights=[7], auto_row_height=False)
    assert not result["success"] and result["auto_row_height_supported"] and result["write_attempted"]
    assert "AutomaticRowHeight" in result["message"] and "Inspect" in result["message"]
    assert not table.writes


def test_minimum_only_changes_short_rows_and_is_idempotent(cad):
    cad.table.heights = [6, 9, 8, 12]
    result = cad.ctrl.format_table("B0", minimum_row_height=8)
    assert result["success"] and result["actual_row_heights"] == [8, 9, 8, 12]
    assert cad.table.writes == [("SetRowHeight", 0, 8.0)]
    previous = cad.table.Update.call_count
    result = cad.ctrl.format_table("B0", minimum_row_height=8)
    assert result["success"] and result["existing"] and not result["write_attempted"]
    assert cad.table.Update.call_count == previous


def test_2020_without_auto_flag_can_enforce_and_report_concrete_heights(cad):
    result = cad.ctrl.edit_table_cell("B0", 2, 1, "PCD 84", auto_row_height=False, minimum_row_height=10)
    assert result["success"] and result["actual_row_heights"] == [9, 9, 10, 9]
    assert result["auto_row_height_supported"] is False and "actual_row_heights" in result["layout_warnings"][-1]
    result = cad.ctrl.format_table("B0", auto_row_height=False, minimum_row_height=6, row_heights=[6, 6])
    assert result["success"] and result["actual_row_heights"] == [6, 6, 10, 9]
    assert not result["auto_row_height_supported"] and result["layout_warnings"]


def test_after_partial_failure_the_caller_can_identify_committed_changes(cad):
    cad.table.SetTextHeight = Mock(side_effect=RuntimeError("text style locked"))
    stale = Mock()
    with document_scope(invalidate=stale):
        result = cad.ctrl.format_table("B0", column_widths=[21], data_text_height=2)
    assert not result["success"] and result["write_attempted"] and "Inspect" in result["message"]
    assert cad.table.widths == [21, 30] and cad.ctrl._undo_group.wrote
    stale.assert_called_once()


def test_planetary_parts_list_verifies_all_sixty_cells_and_four_margins(cad):
    # Run the real example's table operations, including the merged six-column title.
    folder = Path(__file__).resolve().parents[1] / "examples" / "planetary-drive"
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(folder))
        patch.setitem(sys.modules, "profiles", SimpleNamespace(**runpy.run_path(str(folder / "profiles.py"))))
        sheet = runpy.run_path(str(folder / "model.py"))["Sheet"]()
        sheet.parts_list()
    creation, *edits, formatting = sheet.steps
    rows, columns = creation["args"]["rows"], creation["args"]["columns"]
    cad.doc.HandleToObject.return_value = table = Table(rows, columns)
    expected = [[""] * columns for _ in range(rows)]
    for step in edits:
        args = {**step["args"], "table_handle": table.Handle}
        assert not failure_message(text_tools.edit_table_cell(**args))
        expected[args["row"]][args["col"]] = args["text"]
    result = text_tools.format_table(**{**formatting["args"], "table_handle": table.Handle})
    assert not failure_message(result), result
    assert len(edits) == 55 and len(table.cells) * columns == 60
    assert table.cells == expected and table.cells[2][0] == "01"
    assert table.heights == [8, 7] + [6.2] * 8
    assert table.widths == [15, 24, 46, 15, 39, 50]
    assert table.fonts == {1: 2.05, 2: 2.6, 4: 1.8}
    assert len(table.margin_reads) == len(set(table.margin_reads)) == 4 * 60
    assert all(value == (1.6 if side in (2, 8) else 0.6) for (_, _, side), value in table.margins.items())
