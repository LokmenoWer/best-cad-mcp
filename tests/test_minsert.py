"""Offline checks for MINSERT dispatch, native readback and drawing extents."""

import math
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock

import pytest

from src import cad_controller, minsert
from src.cad_controller import CADController
from src.document_scope import UndoGroup, document_scope


class Grid:
    """An array with a native bounding box for the first instance only."""

    ObjectName = "AcDbMInsertBlock"
    Handle = "A5"
    Normal = (0, 0, 1)
    Rotation = 0.0
    Rows, Columns = 3, 4
    RowSpacing, ColumnSpacing = 2.25, -3.75
    XScaleFactor, YScaleFactor, ZScaleFactor = 3, 0.5, 2
    first = ((17.25, -4.5, 6), (20.5, 1.75, 9))
    ignore = reject = None

    def __init__(self):
        self.writes = []

    def GetBoundingBox(self):
        return self.first

    def __setattr__(self, name, value):
        if name in ("RowSpacing", "ColumnSpacing"):
            self.writes.append((name, value))
            if name == self.ignore:
                return
            if name == self.reject:
                raise RuntimeError("AutoCAD rejected the spacing")
        super().__setattr__(name, value)


@pytest.fixture
def drawing(monkeypatch):
    grid = Grid()

    def insert(point, name, sx, sy, sz, angle, rows, cols, dr, dc):
        # Native insertion consumes Longs before the Double property setters run.
        grid.Name, grid.InsertionPoint, grid.HasAttributes = name, point, False
        grid.XScaleFactor, grid.YScaleFactor, grid.ZScaleFactor = sx, sy, sz
        vars(grid).update(Rows=rows, Columns=cols, RowSpacing=float(dr), ColumnSpacing=float(dc), Rotation=angle)
        return grid

    add = Mock(side_effect=insert)
    doc = SimpleNamespace(ModelSpace=SimpleNamespace(AddMInsertBlock=add), HandleToObject=Mock(return_value=grid))
    ctrl = object.__new__(CADController)
    ctrl.acad = SimpleNamespace(ActiveDocument=doc, Documents=SimpleNamespace(Count=1))
    ctrl.doc = doc
    ctrl._ensure_connected = lambda: None
    ctrl._undo_group = UndoGroup("MInsert", doc)
    monkeypatch.setattr(cad_controller, "to_variant_point", lambda *args: args)
    return ctrl, grid, add


@pytest.mark.parametrize(
    "requested, seed",
    [
        (0.0, 0),
        (-(2**31), -(2**31)),
        (2**31 - 1.0, 2**31 - 1),
        (-(2**31) - 1, -1),
        (2**31, 1),
        (-0.125, -1),
        (27.75, 1),
    ],
)
def test_initial_spacing_is_a_signed_long(requested, seed):
    actual = minsert.initial_spacing(requested)
    assert type(actual) is int and actual == seed


@pytest.mark.parametrize(
    "dr, dc, seeds, writes",
    [
        (-0.25, 8.75, (-1, 1), [("RowSpacing", -0.25), ("ColumnSpacing", 8.75)]),
        (6.0, -7, (6, -7), []),
        (2**31, -6.0, (1, -6), [("RowSpacing", 2**31)]),
        (3, -(2**31) - 0.5, (3, -1), [("ColumnSpacing", -(2**31) - 0.5)]),
    ],
)
def test_insert_passes_integer_seeds_and_restores_exact_intervals(drawing, dr, dc, seeds, writes):
    ctrl, grid, add = drawing
    invalidate = Mock()
    with document_scope(invalidate=invalidate):
        result = ctrl.add_minert_block("BOLT", 2, 4, 7, 3, 0.5, 2, -30, 3, 4, dr, dc)
    add.assert_called_once_with((2, 4, 7), "BOLT", 3, 0.5, 2, pytest.approx(-math.pi / 6), 3, 4, *seeds)
    assert all(type(value) is int for value in add.call_args.args[-2:])
    assert result is grid and grid.writes == writes
    assert minsert.properties(result) == {"rows": 3, "cols": 4, "row_spacing": dr, "col_spacing": dc}
    assert ctrl._undo_group.wrote
    invalidate.assert_called_once_with()


@pytest.mark.parametrize("rows, cols, dr, dc", [(1, 1, 0.0, 0.0), (1, 2, 0.0, 0.125), (2, 1, -0.125, 0.0)])
def test_singleton_axes_round_trip_through_entity_details(drawing, rows, cols, dr, dc):
    ctrl, grid, add = drawing
    layout = dict(rows=rows, cols=cols, row_spacing=dr, col_spacing=dc)
    assert ctrl.add_minert_block("BOLT", 1, 2, **layout) is grid
    add.assert_called_once()
    props = ctrl.get_entity_properties(grid.Handle)
    assert props["type"] == "AcDbMInsertBlock"
    assert {name: props[name] for name in layout} == layout


@pytest.mark.parametrize(
    "invalid",
    [
        {"rows": False},
        {"cols": True},
        {"rows": 0},
        {"cols": -1},
        {"rows": 2**31},
        {"cols": 2**31},
        {"rows": 1.5},
        {"row_spacing": math.nan},
        {"col_spacing": -math.inf},
    ],
)
def test_invalid_placement_does_not_create_an_entity(drawing, invalid):
    ctrl, _, add = drawing
    params = dict(rows=3, cols=4, row_spacing=2.25, col_spacing=-3.75)
    with pytest.raises(ValueError):
        ctrl.add_minert_block("BOLT", 1, 2, **(params | invalid))
    add.assert_not_called()
    assert not ctrl._undo_group.wrote


@pytest.mark.parametrize("fault", ["RowSpacing", "ColumnSpacing", "reject_second", "wrong_count", "unreadable"])
def test_partial_insert_invalidates_once_and_reports_the_existing_handle(drawing, fault):
    ctrl, grid, add = drawing
    if fault == "reject_second":
        grid.reject = "ColumnSpacing"
    elif fault in ("wrong_count", "unreadable"):
        grid.Columns = 2 if fault == "wrong_count" else None
        add.side_effect = None
        add.return_value = grid
    else:
        grid.ignore = fault
    invalidate = Mock()
    with document_scope(invalidate=invalidate), pytest.raises(RuntimeError, match="A5.*Inspect"):
        ctrl.add_minert_block("BOLT", 1, 2, rows=3, cols=4, row_spacing=2.25, col_spacing=-3.75)
    add.assert_called_once()
    assert grid.writes == [("RowSpacing", 2.25), ("ColumnSpacing", -3.75)]
    if fault == "reject_second":
        assert (grid.RowSpacing, grid.ColumnSpacing) == (2.25, -1)
    assert ctrl._undo_group.wrote
    invalidate.assert_called_once_with()


def test_roundoff_is_accepted_but_a_coerced_interval_is_rejected():
    grid = Grid()
    minsert.verify(grid, 3, 4, math.nextafter(2.25, 3), -3.75)
    with pytest.raises(RuntimeError):
        minsert.verify(grid, 3, 4, 2.25, -3.749999)


def _bounds_from_offsets(grid, offsets):
    """Translate both corners for every instance as a brute-force reference."""
    points = [tuple(a + b for a, b in zip(corner, vector)) for vector in offsets for corner in grid.first]
    return [min(axis) for axis in zip(*points)], [max(axis) for axis in zip(*points)]


@pytest.mark.parametrize(
    "normal, degrees, basis_x, basis_y",
    [
        ((0, 0, 1), 0, (1, 0, 0), (0, 1, 0)),
        ((0, 0, 1), 90, (1, 0, 0), (0, 1, 0)),
        ((0, 0, -2), -30, (-1, 0, 0), (0, 1, 0)),
        ((0, 3, 4), 37, (-1, 0, 0), (0, -0.8, 0.6)),
        ((3, 0, 4), 124, (0, 1, 0), (-0.8, 0, 0.6)),
    ],
)
def test_scan_and_query_cover_every_instance_in_world_space(drawing, normal, degrees, basis_x, basis_y):
    ctrl, grid, _ = drawing
    grid.Normal, grid.Rotation = normal, math.radians(degrees)
    offsets = []
    for row in range(grid.Rows):
        for col in range(grid.Columns):
            x, y = col * grid.ColumnSpacing, row * grid.RowSpacing
            u = x * math.cos(grid.Rotation) - y * math.sin(grid.Rotation)
            v = x * math.sin(grid.Rotation) + y * math.cos(grid.Rotation)
            offsets.append([u * a + v * b for a, b in zip(basis_x, basis_y)])
    low, high = _bounds_from_offsets(grid, offsets)
    result = ctrl.get_bounding_box(grid.Handle)
    assert result["success"]
    assert result["min"] == pytest.approx(low)
    assert result["max"] == pytest.approx(high)
    for field, start, end in zip(("width", "height", "depth"), low, high):
        assert result[field] == pytest.approx(end - start)
    bbox = low[:2] + high[:2]
    assert result["bbox"] == pytest.approx(bbox)
    for name in (grid.ObjectName, None):
        assert ctrl._scan_bbox(grid, name) == pytest.approx(bbox, abs=5.1e-10)


@pytest.mark.parametrize("normal", [(0.01, 0, 1), (-0.02, 0, 1), (5, 4, -3)])
def test_bounds_match_virtual_dxf_inserts_without_scaling_the_intervals(normal):
    ezdxf = pytest.importorskip("ezdxf")
    grid = Grid()
    grid.Normal, grid.Rotation = normal, math.radians(-41)
    grid.RowSpacing, grid.ColumnSpacing = -2.125, 0.5
    doc = ezdxf.new()
    doc.blocks.new("BOLT")
    ref = doc.modelspace().add_blockref(
        "BOLT",
        (8, 3, 10),
        dxfattribs={
            "row_count": grid.Rows,
            "column_count": grid.Columns,
            "row_spacing": grid.RowSpacing,
            "column_spacing": grid.ColumnSpacing,
            "rotation": -41,
            "extrusion": normal,
            "xscale": grid.XScaleFactor,
            "yscale": grid.YScaleFactor,
            "zscale": grid.ZScaleFactor,
        },
    )
    base = ref.ocs().to_wcs(ref.dxf.insert)
    offsets = [item.ocs().to_wcs(item.dxf.insert) - base for item in ref.multi_insert()]
    assert len(offsets) == grid.Rows * grid.Columns
    low, high = _bounds_from_offsets(grid, offsets)
    actual_low, actual_high = minsert.array_bounds(grid, *grid.first)
    assert actual_low == pytest.approx(low)
    assert actual_high == pytest.approx(high)


@pytest.mark.parametrize("rows, cols", [(1, 1), (1, 8), (4, 1), (30000, 30000)])
def test_singleton_axes_and_large_arrays_use_the_last_offset(rows, cols):
    grid = Grid()
    grid.Rows, grid.Columns = rows, cols
    lower, upper = map(list, grid.first)
    low, high = minsert.array_bounds(grid, lower, upper)
    assert low == [17.25 - 3.75 * (cols - 1), -4.5, 6]
    assert high == [20.5, 1.75 + 2.25 * (rows - 1), 9]
    assert (tuple(lower), tuple(upper)) == grid.first


@pytest.mark.parametrize(
    "bad",
    [
        {"Rows": 0},
        {"Columns": -1},
        {"RowSpacing": math.nan},
        {"ColumnSpacing": math.inf},
        {"Normal": (0, 0, 0)},
        {"Normal": (1, math.nan, 0)},
        {"Rotation": math.inf},
        {"ColumnSpacing": 1e308},
        {"Rows": 2, "Columns": 2, "RowSpacing": 1.4e308, "ColumnSpacing": 1.4e308, "Rotation": math.pi / 4},
        {"first": ((0, 0), (1, 2, 3))},
        {"first": ((0, 0, 0), (1, 2))},
        {"first": ((0, 0, 0), (math.nan, 2, 1))},
        {"first": ((0, 0, 0), (1, 2, math.inf))},
        {"first": ((3, 0, 0), (2, 1, 1))},
        {"first": ((-1e308, 0, 0), (1e308, 1, 1))},
    ],
)
def test_invalid_native_placement_never_publishes_first_instance_as_array_bounds(drawing, bad):
    ctrl, grid, _ = drawing
    vars(grid).update(bad)
    result = ctrl.get_bounding_box(grid.Handle)
    assert not result["success"] and "bbox" not in result
    assert ctrl._scan_bbox(grid, grid.ObjectName) is None


def test_busy_type_lookup_retries_without_losing_other_instances(drawing, monkeypatch):
    ctrl, grid, _ = drawing
    busy = RuntimeError(-2147418111, "RPC_E_CALL_REJECTED")
    name = PropertyMock(side_effect=[busy, "AcDbMInsertBlock"])
    monkeypatch.setattr(Grid, "ObjectName", name)
    monkeypatch.setattr(cad_controller, "time", SimpleNamespace(sleep=Mock()))
    assert ctrl.get_bounding_box(grid.Handle)["bbox"] == [6, -4.5, 20.5, 6.25]
    assert name.call_count == 2


def test_failed_type_read_never_silently_returns_the_first_box(drawing, monkeypatch):
    ctrl, grid, _ = drawing
    monkeypatch.setattr(Grid, "ObjectName", PropertyMock(side_effect=RuntimeError("Lookup failed")))
    assert not ctrl.get_bounding_box(grid.Handle)["success"]
    assert ctrl._scan_bbox(grid) is None
    assert ctrl._scan_bbox(grid, "AcDbMInsertBlock") == [6, -4.5, 20.5, 6.25]


def test_missing_reference_returns_no_extents(drawing):
    ctrl, grid, _ = drawing
    ctrl.doc.HandleToObject.return_value = None
    result = ctrl.get_bounding_box(grid.Handle)
    assert not result["success"] and "bbox" not in result
    assert grid.Handle in result["message"]


@pytest.mark.parametrize("has_type", [True, False])
def test_ordinary_block_keeps_native_extents(drawing, monkeypatch, has_type):
    ctrl, grid, _ = drawing
    if has_type:
        grid.ObjectName = "AcDbBlockReference"
    else:
        monkeypatch.delattr(Grid, "ObjectName")
    grid.Rows = None
    expected = [17.25, -4.5, 20.5, 1.75]
    assert ctrl.get_bounding_box(grid.Handle)["bbox"] == expected
    assert ctrl._scan_bbox(grid) == expected
