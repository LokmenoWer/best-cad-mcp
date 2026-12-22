from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.cad_controller import CADController
from src.cad_tools import text_tools


class FakeTable:
    ObjectName = "AcDbTable"

    def __init__(self, handle="TABLE", heights=None, bbox=None):
        self.Handle = handle
        self.Rows = len(heights or [6.0])
        self.Columns = 2
        self.heights = list(heights or [6.0])
        self.widths = [30.0, 30.0]
        self.bbox = bbox or ([0.0, 0.0, 0.0], [60.0, 30.0, 0.0])
        self.margins = []
        self.text_heights = {}
        self.cells = {}
        self.AutoRowHeight = True

    def SetRowHeight(self, row, height):
        self.heights[row] = float(height)

    def GetRowHeight(self, row):
        return self.heights[row]

    def GetColumnWidth(self, column):
        return self.widths[column]

    def SetColumnWidth(self, column, width):
        self.widths[column] = float(width)

    def GetRowType(self, row):
        return 1  # This fixture uses data rows only.

    def SetTextHeight(self, row_type, height):
        self.text_heights[row_type] = height
        if self.AutoRowHeight:
            self.heights = [max(current, float(height) * 3) for current in self.heights]

    def GetTextHeight(self, row_type):
        return self.text_heights[row_type]

    def SetCellValue(self, row, col, text):
        self.cells[row, col] = text
        if self.AutoRowHeight:
            self.heights = [max(current, 8.0) for current in self.heights]

    def GetText(self, row, col):
        return self.cells.get((row, col), "")

    def SetMargin(self, row, col, margin, value):
        self.margins.append((row, col, margin, float(value)))

    def GetMargin(self, row, col, margin):
        return next(value for r, c, side, value in reversed(self.margins) if (r, c, side) == (row, col, margin))

    def Update(self):
        pass

    def GetBoundingBox(self):
        return self.bbox


def controller_for_table(table, nearby=None):
    doc = MagicMock()
    doc.HandleToObject.return_value = table
    doc.ModelSpace.Count = len(nearby or [])
    doc.ModelSpace.Item.side_effect = lambda index: nearby[index]
    acad = SimpleNamespace(Documents=SimpleNamespace(Count=1), ActiveDocument=doc)
    controller = object.__new__(CADController)
    controller.doc = doc
    controller.acad = acad
    controller._ensure_connected = lambda: None
    return controller


def test_format_table_disables_auto_height_and_returns_real_bbox_and_rows():
    table = FakeTable(heights=[8.0, 8.0])
    controller = controller_for_table(table)

    result = controller.format_table(
        "TABLE",
        row_heights=[6.0, 6.0],
        data_text_height=2.5,
        auto_row_height=False,
        minimum_row_height=6.0,
        cell_margin_horizontal=1.0,
        cell_margin_vertical=0.5,
        check_collisions=True,
    )

    assert result["success"] is True
    assert result["actual_row_heights"] == [6.0, 6.0]
    assert result["row_height_matches"] is True
    assert result["bbox"] == [0.0, 0.0, 60.0, 30.0]
    assert table.AutoRowHeight is False
    assert table.margins
    assert result["collisions"] == []


def test_edit_cell_reapplies_row_height_and_returns_actual_layout():
    table = FakeTable(heights=[6.0])
    controller = controller_for_table(table)

    result = controller.edit_table_cell(
        "TABLE", 0, 0, "长单元格内容", auto_row_height=False
    )

    assert result["success"] is True
    assert result["actual_row_heights"] == [6.0]
    assert result["bbox"] == [0.0, 0.0, 60.0, 30.0]


def test_table_collision_reports_technical_requirements_and_title_block():
    table = FakeTable()
    note = MagicMock()
    note.Handle = "NOTE"
    note.ObjectName = "AcDbMText"
    note.TextString = "技术要求"
    note.Layer = "NOTES"
    note.GetBoundingBox.return_value = ([50.0, 20.0, 0.0], [80.0, 40.0, 0.0])
    title = MagicMock()
    title.Handle = "TITLE"
    title.ObjectName = "AcDbBlockReference"
    title.Name = "TITLE_BLOCK"
    title.Layer = "TITLE"
    title.GetBoundingBox.return_value = ([40.0, 0.0, 0.0], [70.0, 20.0, 0.0])
    controller = controller_for_table(table, [note, title])

    result = controller.format_table("TABLE", check_collisions=True)

    assert result["success"] is True
    assert result["collision_count"] == 2
    assert {item["role"] for item in result["collisions"]} == {
        "technical_requirements", "title_block"
    }


def test_minimum_row_height_is_never_overridden_by_smaller_requested_heights():
    table = FakeTable(heights=[8.0, 8.0])
    controller = controller_for_table(table)

    result = controller.format_table(
        "TABLE", row_heights=[3.0, 7.0], auto_row_height=False,
        minimum_row_height=6.0,
    )

    assert result["success"] is False
    assert result["row_height_matches"] is False
    assert result["actual_row_heights"] == [6.0, 7.0]


def test_mleader_controls_and_readonly_bbox_are_applied_and_returned():
    leader = MagicMock()
    leader.Handle = "ML1"
    model_space = MagicMock()
    model_space.AddMLeader.return_value = leader
    doc = SimpleNamespace(ModelSpace=model_space, HandleToObject=lambda _handle: leader)
    acad = SimpleNamespace(Documents=SimpleNamespace(Count=1), ActiveDocument=doc)
    controller = object.__new__(CADController)
    controller.doc = doc
    controller.acad = acad
    controller._ensure_connected = lambda: None
    leader.GetBoundingBox.return_value = ([10.0, 20.0, 0.0], [30.0, 25.0, 0.0])

    result = controller.add_mleader(
        "序号1",
        [(0.0, 0.0, 0.0), (10.0, 20.0, 0.0)],
        text_height=2.5,
        arrow_type=30,
        arrow_size=2.0,
        attachment_side="right",
        attachment_type=5,
        landing_length=4.0,
        text_direction="left_to_right",
        text_rotation_deg=0.0,
        style_name="Standard",
    )
    bbox = controller.get_bounding_box("ML1")

    assert result is leader
    assert leader.TextHeight == 2.5
    assert leader.ArrowheadType == 30
    assert leader.ArrowheadSize == 2.0
    assert leader.TextRightAttachmentType == 5
    assert leader.DoglegLength == 4.0
    assert leader.TextDirection == 1
    assert leader.StyleName == "Standard"
    assert bbox["success"] is True
    assert bbox["bbox"] == [10.0, 20.0, 30.0, 25.0]


def test_add_mleader_tool_returns_bbox_for_collision_avoidance():
    leader = MagicMock()
    leader.Handle = "ML1"
    with patch.object(text_tools, "ctrl") as ctrl:
        ctrl.add_mleader.return_value = leader
        ctrl.get_bounding_box.return_value = {
            "success": True,
            "bbox": [10.0, 20.0, 30.0, 25.0],
        }

        result = text_tools.add_mleader(
            "序号1", [[0, 0, 0], [10, 20, 0]], text_height=2.5,
            landing_length=4.0,
        )

    assert "ERROR" not in result
    assert "bbox" in result
    assert "30.0" in result
    assert ctrl.add_mleader.call_args.kwargs["text_height"] == 2.5
    assert ctrl.add_mleader.call_args.kwargs["landing_length"] == 4.0
