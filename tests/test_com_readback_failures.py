"""Reject incomplete native reads and layer writes before publishing success."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.cad_controller import CADController
from src.cad_database import CADDatabase
from src.cad_tools import advanced_tools, drawing_tools, query_tools
from src.operation_result import failure_message, output_handles


class Collection:
    def __init__(self, *items):
        self.items = list(items)

    @property
    def Count(self):
        return len(self.items)

    def Item(self, index):
        item = self.items[index]
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def drawing(monkeypatch):
    ctrl = object.__new__(CADController)
    ctrl._initialized = False
    ctrl.__init__()
    ctrl.doc = SimpleNamespace(Name="Probe.dwg", ModelSpace=Collection())
    ctrl.acad = SimpleNamespace(Documents=SimpleNamespace(Count=1), ActiveDocument=ctrl.doc)
    ctrl._get_active_autocad = MagicMock(side_effect=AssertionError("Offline test"))
    ctrl._record_write = MagicMock()
    ctrl.get_document_info = lambda: {"name": "Probe.dwg", "full_name": ""}
    ctrl.create_layer = MagicMock(return_value={"success": True})
    ctrl.set_current_layer = MagicMock(return_value={"success": True})
    monkeypatch.setattr("win32com.client.VARIANT", lambda vt, value: tuple(value))
    monkeypatch.setattr("win32com.client.Dispatch", lambda obj: obj)
    for module in (advanced_tools, drawing_tools, query_tools):
        monkeypatch.setattr(module, "ctrl", ctrl)
    monkeypatch.setattr(drawing_tools, "db", MagicMock())
    return ctrl


DEFINITIONS = [
    ("Materials", advanced_tools.get_materials),
    ("Linetypes", advanced_tools.get_linetypes),
    ("Dictionaries", advanced_tools.get_dictionaries),
    ("RegisteredApplications", advanced_tools.get_registered_applications),
]


@pytest.mark.parametrize(("native", "tool"), DEFINITIONS)
def test_definition_reads_distinguish_empty_incomplete_and_no_document(drawing, native, tool):
    collection = Collection()
    setattr(drawing.doc, native, collection)
    assert not failure_message(tool())
    collection.items.append(SimpleNamespace(Name="EXAMPLE", Description="Local"))
    assert "EXAMPLE" in tool()
    collection.items.append(RuntimeError("Item index 1 was rejected"))
    error = failure_message(tool())
    assert "index 1" in error and "EXAMPLE" not in error
    collection.items[-1] = SimpleNamespace(Name="", Description="Unreadable")
    assert "Missing name" in failure_message(tool())
    drawing.acad.Documents.Count = 0
    assert "No drawing" in failure_message(tool())


@pytest.mark.parametrize(("native", "tool"), DEFINITIONS)
def test_definition_reads_detect_collection_drift(drawing, native, tool):
    collection = MagicMock()
    collection.Count = 1

    def item(index):
        collection.Count = 2
        return SimpleNamespace(Name="one", Description="first")

    collection.Item.side_effect = item
    setattr(drawing.doc, native, collection)
    assert "changed during enumeration" in failure_message(tool())


class Inserted:
    Handle = "A1"
    Color = 256
    Rows = Columns = 1
    RowSpacing = ColumnSpacing = 0.0

    def __init__(self, behavior):
        self.behavior = behavior
        self.layer = "notes" if behavior == "current" else "0"
        self.puts = 0

    @property
    def Layer(self):
        if self.behavior == "read_error":
            raise RuntimeError("Layer read failed")
        return self.layer

    @Layer.setter
    def Layer(self, value):
        self.puts += 1
        if self.behavior == "locked":
            raise RuntimeError("Locked")
        if self.behavior == "writable":
            self.layer = value


def test_no_material_list_returned_after_the_active_document_changes(drawing):
    source = drawing.doc
    source.Materials = MagicMock(Count=1)

    def changed(index):
        drawing.acad.ActiveDocument = SimpleNamespace(Name="Probe.dwg")
        return SimpleNamespace(Name="one", Description="first")

    source.Materials.Item.side_effect = changed
    assert "drawing changed" in failure_message(advanced_tools.get_materials())


@pytest.mark.parametrize(
    ("member", "create"),
    [
        ("AddRaster", lambda: drawing_tools.draw_raster_image("example.bmp", 1, 2, layer="NOTES")),
        ("AddMInsertBlock", lambda: drawing_tools.insert_minsert_block("BOLT", 1, 2, layer="NOTES")),
    ],
)
@pytest.mark.parametrize("behavior", ["current", "writable", "read_error", "ignored", "locked"])
def test_insert_verifies_actual_layer_and_never_duplicates_the_object(
    drawing, member, create, behavior, tmp_path, image_workspace,
):
    if member == "AddRaster":
        from scripts.check_document import _bmp_fixture

        (tmp_path / "example.bmp").write_bytes(_bmp_fixture())
    entity = Inserted(behavior)
    add = MagicMock(return_value=entity)
    setattr(drawing.doc.ModelSpace, member, add)
    result = create()
    add.assert_called_once()
    if member == "AddRaster":
        assert add.call_args.args[0] == str(tmp_path / "example.bmp")
    assert entity.puts == int(behavior not in ("current", "read_error"))
    if behavior in ("current", "writable"):
        assert result.ok and output_handles(result) == ["A1"]
        assert drawing_tools.db.upsert_entity.call_args.kwargs["layer"] == entity.Layer
    else:
        assert "A1" in failure_message(result) and "Inspect" in result
        drawing_tools.db.upsert_entity.assert_not_called()


def _entity(kind, handle="A1", **properties):
    return SimpleNamespace(
        ObjectName="AcDb" + kind, Handle=handle, Layer="0", Color=256, Linetype="ByLayer", **properties
    )


def _polyline(**overrides):
    values = dict(
        Length=5.0,
        Closed=False,
        Normal=(0, 0, 1),
        Elevation=0.0,
        Coordinates=(0, 0, 3, 0, 3, 2),
        GetBulge=lambda i: (0, 0.5)[i],
    )
    return _entity("Polyline", **{**values, **overrides})


@pytest.mark.parametrize(
    ("entity", "field"),
    [
        (_entity("Line", StartPoint=(0, 0), EndPoint=(3, 4)), "Length"),
        (_entity("Line", StartPoint=(0, 0), Length=5), "EndPoint"),
        (_entity("Circle", Center=(0, 0), Radius=float("nan")), "Radius"),
        (_entity("Circle", Center=(0, 0)), "Radius"),
        (_entity("Arc", Radius=5, EndAngle=1), "StartAngle"),
        (_entity("Ellipse", RadiusRatio=0.5, StartParameter=0), "EndParameter"),
        (_entity("Spline"), "Degree"),
        (_entity("Spline", Degree=3), "Closed"),
        (_entity("Text"), "TextString"),
        (_polyline(Closed=None), "Closed"),
        (_polyline(Elevation="unavailable"), "Elevation"),
        (_polyline(Normal=(0, 0, 0)), "Normal"),
        (_polyline(Coordinates=()), "Coordinates"),
        (_polyline(Coordinates=(0, 0, 3, 1, 5)), "Coordinates"),
        (_polyline(GetBulge=lambda i: float("inf")), "GetBulge(0)"),
    ],
)
def test_unreadable_geometry_cannot_be_published_as_a_zero_value(drawing, entity, field):
    drawing.doc.ModelSpace = Collection(entity)
    result = drawing.scan_model_space(detail_level="standard", include_bounding_boxes=False)
    assert result["success"] is False and field in result["message"]
    assert field in result["entities"][0]["error"]
    assert "bulges" not in result["entities"][0]


def test_missing_optional_ocs_inputs_are_explicit_not_reported_as_a_measured_elevation(drawing):
    polyline = _polyline()
    del polyline.Elevation, polyline.Normal
    drawing.doc.ModelSpace = Collection(polyline)
    result = drawing.scan_model_space(capture_visual_geometry=True, include_bounding_boxes=False)
    item = result["entities"][0]
    assert "Elevation assumed 0" in result["warning"] and "Normal assumed +Z" in item["properties"]["scan_warning"]
    assert "elevation" not in item
    assert item["bulges"] == [0.0, 0.5]


def test_actual_zero_is_preserved_and_optional_display_fallback_is_disclosed(drawing):
    line = _entity("Line", StartPoint=(0, 0), EndPoint=(0, 0), Length=0)
    line.Color = 0
    del line.Linetype
    drawing.doc.ModelSpace = Collection(line)
    result = drawing.scan_model_space(detail_level="standard", include_bounding_boxes=False)
    assert "Linetype" in result["warning"]
    assert result["entities"][0]["color"] == 0 and result["entities"][0]["length"] == 0


def test_bulge_read_failure_cannot_replace_a_good_scan_or_claim_complete_coverage(drawing, tmp_path, monkeypatch):
    database = CADDatabase(str(tmp_path / "readback.db"))
    database.configure_context(workspace_root=str(tmp_path), drawing_name="Probe.dwg", drawing_path="")
    monkeypatch.setattr(query_tools, "db", database)
    drawing.doc.ModelSpace = Collection(_polyline())
    options = {"capture_visual_geometry": True, "include_bounding_boxes": False, "derive_topology": False}
    initial = query_tools.scan_all_entities(**options)
    assert initial.ok and initial.fields["scan"]["complete"]

    def broken(index):
        if index == 1:
            raise RuntimeError("Bulge temporarily unavailable")
        return 0

    drawing.doc.ModelSpace = Collection(_polyline(GetBulge=broken))
    failure = query_tools.scan_all_entities(**options)
    assert "GetBulge(1)" in failure_message(failure)
    assert database.get_scan_state() == initial.fields["scan"]
    drawing.doc.ModelSpace.items.append(_entity("Circle", "A2", Center=(0, 0, 0), Radius=5))
    strict = query_tools.scan_all_entities(require_complete=True, **options)
    assert "GetBulge(1)" in failure_message(strict)
    assert database.get_scan_state() == initial.fields["scan"]
    partial = query_tools.scan_all_entities(**options)
    assert partial.ok and "GetBulge(1)" in partial.fields["warning"]
    assert not partial.fields["scan"]["complete"] and partial.fields["scan"]["skipped"] == 1
    assert database.execute("SELECT handle FROM cad_entities", read_only=True)["rows"] == [{"handle": "A2"}]


def test_unnamed_native_collection_requires_a_verified_dictionary_key(drawing):
    groups = SimpleNamespace(Handle="D")
    layout = SimpleNamespace(Handle="F")
    collection = drawing.doc.Dictionaries = MagicMock(Count=3)
    entries = {0: groups, 1: layout, 2: SimpleNamespace(Name="CUSTOM"), "ACAD_GROUP": groups, "ACAD_LAYOUT": layout}
    collection.Item.side_effect = lambda k: entries.get(k, SimpleNamespace(Handle="A"))
    assert drawing.get_dictionaries() == ["ACAD_GROUP", "ACAD_LAYOUT", "CUSTOM"]
    entries["ACAD_LAYOUT"] = SimpleNamespace(Handle="AB")
    assert "handle F" in failure_message(advanced_tools.get_dictionaries())
    entries[1] = SimpleNamespace(Handle="")
    assert "Cannot identify" in failure_message(advanced_tools.get_dictionaries())
