"""Exercise native block contracts using in-memory stand-ins and strict dry runs."""

from math import pi
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src import cad_controller
from src.cad_tools import attribute_tools, block_tools, edit_tools
from src.cad_understanding.plan import dry_run_cad_plan, validate_cad_plan
from src.operation_result import output_handles


class Entities(list):
    @property
    def Count(self):
        return len(self)

    def Item(self, key):
        if isinstance(key, int):
            return self[key]
        return next(obj for obj in self if obj.Name.casefold() == key.casefold())


class Definition(Entities):
    def __init__(self, doc, point, name):
        super().__init__()
        self.doc = doc
        self.Handle = f"B{len(doc.Blocks)}"
        self.Name, self.Origin = name, point
        self.IsXRef = self.IsLayout = False
        self.ObjectID = 42 + len(doc.Blocks)
        doc.Blocks.append(self)

    def AddAttribute(self, height, mode, prompt, position, tag, value):
        obj = SimpleNamespace(
            Handle=f"D{len(self)}",
            ObjectName="AcDbAttributeDefinition",
            TagString=tag.upper(),
            TextString=value,
            Height=height,
            OwnerID=self.ObjectID,
            Rotation=0,
            Invisible=bool(mode & 1),
            Constant=bool(mode & 2),
            InsertionPoint=position,
            PromptString=prompt,
            StyleName="Standard",
        )
        self.append(obj)
        return obj

    def Delete(self):
        self.doc.Blocks.remove(self)


class Document:
    def __init__(self):
        self.Blocks = Entities()
        self.Blocks.Add = MagicMock(side_effect=lambda point, name: Definition(self, point, name))
        self.ModelSpace = Entities()
        self.ModelSpace.ObjectID = 7
        self.ModelSpace.InsertBlock = MagicMock(side_effect=self.insert)
        self.ModelSpace.AddAttribute = MagicMock(side_effect=AssertionError("Definition belongs to its block"))
        self.CopyObjects = MagicMock(side_effect=self.copy_objects)
        self.by_handle = {}

    def add(self, kind="AcDbLine", **kwargs):
        handle = f"{len(self.by_handle) + 10:X}"
        entity = SimpleNamespace(
            Handle=handle,
            ObjectID=len(self.by_handle) + 10,
            ObjectName=kind,
            OwnerID=7,
            Copy=MagicMock(side_effect=AssertionError("No extra copy in ModelSpace")),
            Update=MagicMock(),
            **kwargs,
        )
        self.by_handle[handle] = entity
        self.ModelSpace.append(entity)
        entity.Delete = MagicMock(side_effect=lambda: (self.ModelSpace.remove(entity), self.by_handle.pop(handle)))
        return entity

    def HandleToObject(self, handle):
        return self.by_handle[handle]

    @staticmethod
    def copy_objects(objects, block):
        for obj in objects:
            block.append(SimpleNamespace(OwnerID=block.ObjectID, ObjectName=obj.ObjectName))

    def insert(self, point, name, x, y, z, angle):
        assert min(x, y, z) > 0
        definition = self.Blocks.Item(name)
        tags = [item for item in definition if item.ObjectName == "AcDbAttributeDefinition"]
        editable = []
        for tag in tags:
            if tag.Constant:
                continue
            attrs = vars(tag).copy()
            attrs.pop("PromptString")
            attrs["ObjectName"] = "AcDbAttribute"
            editable.append(SimpleNamespace(**attrs, Update=MagicMock()))
        constants = [item for item in tags if item.Constant]
        return self.add(
            "AcDbBlockReference",
            Name=name,
            EffectiveName=name,
            InsertionPoint=point,
            Rotation=angle,
            XScaleFactor=x,
            YScaleFactor=y,
            ZScaleFactor=z,
            Layer="0",
            Color=256,
            HasAttributes=bool(tags),
            GetAttributes=lambda: tuple(editable),
            GetConstantAttributes=lambda: tuple(constants),
        )


@pytest.fixture
def drawing(monkeypatch):
    doc = Document()
    ctrl = object.__new__(cad_controller.CADController)
    ctrl.doc = doc
    ctrl.acad = SimpleNamespace(ActiveDocument=doc, Documents=SimpleNamespace(Count=1))
    ctrl._ensure_connected = lambda: None
    ctrl._record_write = MagicMock()
    monkeypatch.setattr(cad_controller, "to_variant_point", lambda *values: values)
    monkeypatch.setattr(cad_controller.win32com.client, "VARIANT", lambda _type, values: values)
    for module in (block_tools, attribute_tools, edit_tools):
        monkeypatch.setattr(module, "ctrl", ctrl)
        monkeypatch.setattr(module, "db", MagicMock())
    return doc, ctrl


DEFINITIONS = [
    {"tag": "part", "value": "P00", "prompt": "Part ID", "height": 2, "x": 3},
    {"tag": "REV", "value": "00", "invisible": True},
    {"tag": "TYPE", "value": "M", "constant": True},
]


def block_plan(specs):
    return {
        "steps": [
            {
                "op": "create_block",
                "args": {
                    "name": "Panel",
                    "base_x": 1,
                    "base_y": 2,
                    "base_z": 0,
                    "entity_handles": ["A"],
                    "attribute_definitions": specs,
                },
            }
        ]
    }


@pytest.mark.parametrize(
    "specs",
    [
        [{}],
        [{"tag": 1}],
        [{"tag": "X", "height": 0}],
        [{"tag": "X", "height": "2"}],
        [{"tag": "X", "y": False}],
        [{"tag": "X", "x": float("nan")}],
        [{"tag": "X", "z": float("inf")}],
        [{"tag": "X", "extra": 2}],
        [{"tag": "A B"}],
        [{"tag": "A!"}],
        [{"tag": "A\x00"}],
        [{"tag": "X"}, {"tag": "x"}],
        [{"tag": "X", "constant": "false"}],
        [{"tag": "X", "value": "P" * 257}],
    ],
)
def test_bad_definitions_are_rejected_before_com_in_both_paths(drawing, specs):
    doc, _ = drawing
    plan = block_plan(specs)
    assert not validate_cad_plan(plan)["ok"]
    assert not dry_run_cad_plan(plan)["ok"]
    assert not block_tools.create_block("Panel", 1, 2, 0, ["A"], specs).ok
    doc.Blocks.Add.assert_not_called()


def test_definition_copies_once_without_changing_the_source_or_skipping_missing_handles(drawing):
    doc, _ = drawing
    line, circle = doc.add(), doc.add("AcDbCircle")
    assert dry_run_cad_plan(block_plan(DEFINITIONS))["ok"]
    assert not block_tools.create_block("Panel", 1, 2, 0, ["A", "FF"]).ok
    assert not block_tools.create_block("Panel", 1, 2, 0, ["A", "a"]).ok
    circle.OwnerID = 12
    assert not block_tools.create_block("Panel", 1, 2, 0, ["A", "B"]).ok
    doc.Blocks.Add.assert_not_called()
    circle.OwnerID = 7
    result = block_tools.create_block("Panel", 1, 2, 0, ["A", "B"], DEFINITIONS)
    assert result.ok and result.fields["entity_count"] == 5
    block = doc.Blocks.Item("Panel")
    assert block[2].InsertionPoint == (3, 2, 0) and block[3].InsertionPoint == (1, 2, 0)
    assert block[2].PromptString == "Part ID" and block[4].Constant
    assert doc.ModelSpace == [line, circle]
    line.Copy.assert_not_called()
    circle.Copy.assert_not_called()
    doc.CopyObjects.assert_called_once_with([line, circle], block)
    doc.ModelSpace.AddAttribute.assert_not_called()
    assert not block_tools.create_block("panel", 1, 2, 0, ["A"]).ok
    assert doc.Blocks.Count == 1


@pytest.mark.parametrize("failure", ["short_copy", "exception"])
def test_failed_copy_removes_only_the_incomplete_definition(drawing, failure):
    doc, ctrl = drawing
    line = doc.add()
    doc.CopyObjects.side_effect = (lambda *_: None) if failure == "short_copy" else RuntimeError("blocked")
    assert not block_tools.create_block("Panel", 1, 2, 0, ["A"]).ok
    assert doc.ModelSpace == [line] and doc.Blocks.Count == 0
    ctrl._record_write.assert_called()


def test_attributes_are_read_from_the_correct_definition_and_edit_only_one_reference(drawing):
    doc, ctrl = drawing
    doc.add()
    assert block_tools.create_block("Panel", 1, 2, 0, ["A"], DEFINITIONS).ok
    result = attribute_tools.insert_block_with_attributes(
        "Panel", 2, 5, x_scale=-2, rotation=90, attributes=[{"tag": "Part", "value": "A19"}]
    )
    assert result.ok, result
    handle = result.fields["handle"]
    assert block_tools.insert_block("Panel", 10, 5).ok
    item = doc.HandleToObject(handle)
    assert item.Rotation == pi / 2 and item.XScaleFactor == -2
    assert not hasattr(item.GetAttributes()[0], "PromptString")
    values = ctrl.get_block_attributes(handle)["attributes"]
    assert values[0]["value"] == "A19" and values[0]["prompt"] == "Part ID"
    assert values[1]["invisible"] and values[2]["constant"]
    assert attribute_tools.set_block_attribute(handle, "paRT", "零件").ok
    assert not attribute_tools.set_block_attribute(handle, "TYPE", "X").ok
    assert not attribute_tools.set_block_attribute(handle, "FOO", "wrong").ok
    assert not attribute_tools.get_block_attributes("A").ok
    assert item.GetAttributes()[0].TextString == "零件"
    assert doc.ModelSpace[-1].GetAttributes()[0].TextString == "P00"
    assert doc.Blocks.Item("Panel")[-1].TextString == "M"


@pytest.mark.parametrize(
    "attrs",
    [
        [{"tag": "TYPE", "value": "X"}],
        [{"tag": "missing", "value": "X"}],
        [{"tag": "part", "value": "X"}, {"tag": "PART", "value": "Y"}],
        [{"tag": "PART"}],
        [{"tag": "PART", "value": "X" * 257}],
        [{"tag": "PART", "value": "a\x00b"}],
    ],
)
def test_invalid_block_assignments_do_not_leave_partial_insertions(drawing, attrs):
    doc, _ = drawing
    line = doc.add()
    assert block_tools.create_block("Panel", 0, 0, 0, ["A"], DEFINITIONS).ok
    assert not attribute_tools.insert_block_with_attributes("Panel", 1, 2, attributes=attrs).ok
    assert doc.ModelSpace == [line]
    attribute_tools.db.upsert_entity.assert_not_called()


def test_attribute_set_detects_lost_write_and_duplicate_tag(drawing):
    doc, ctrl = drawing
    doc.add()
    assert block_tools.create_block("Panel", 0, 0, 0, ["A"], DEFINITIONS).ok
    ref = ctrl.insert_block("Panel", 1, 2)
    first = ref.GetAttributes()[0]
    first.Update.side_effect = lambda: setattr(first, "TextString", "truncated")
    assert not ctrl.set_block_attribute(ref.Handle, "Part", "A16")["success"]
    ref.GetAttributes = lambda: [first, first]
    assert not ctrl.set_block_attribute(ref.Handle, "PART", "A17")["success"]
    first.Update.assert_called_once()


@pytest.mark.parametrize("kind", ["AcDbPolyline", "AcDbRegion", "AcDbBlockReference", "AcDbMInsertBlock"])
def test_explode_verifies_arrays_before_deleting_original(drawing, kind):
    doc, _ = drawing
    block = Definition(doc, (0, 0, 0), "Panel")
    source = doc.add(kind, Name=block.Name)
    a, b = doc.add(), doc.add("AcDbArc")
    source.Explode = MagicMock(return_value=(a, b))
    if kind in {"AcDbPolyline", "AcDbRegion"}:
        assert not block_tools.explode_block(source.Handle).ok
        source.Explode.assert_not_called()
    result = edit_tools.explode_entity(source.Handle)
    assert result.ok and output_handles(result) == [a.Handle, b.Handle]
    assert result.fields["source_retained"] is False and doc.ModelSpace == [a, b]
    source.Delete.assert_called_once()
    edit_tools.db.delete_entity.assert_called_once_with(source.Handle)


@pytest.mark.parametrize("failure", ["empty", "self", "duplicate", "owner", "xref", "absent", "delete"])
def test_explode_does_not_discard_source_if_components_fail_verification(drawing, failure):
    doc, _ = drawing
    block = Definition(doc, (0, 0, 0), "Panel")
    source = doc.add("AcDbBlockReference", Name=block.Name)
    part = doc.add()
    if failure == "owner":
        part.OwnerID = 0
    if failure == "absent":
        del doc.by_handle[part.Handle]
        doc.ModelSpace.remove(part)
    if failure == "delete":
        source.Delete.side_effect = None
    block.IsXRef = failure == "xref"
    outputs = {"empty": [], "self": [source], "duplicate": [part, part]}
    source.Explode = MagicMock(return_value=outputs.get(failure, [part]))
    result = block_tools.explode_block(source.Handle)
    assert not result.ok and source in doc.ModelSpace
    if failure != "delete":
        source.Delete.assert_not_called()
    if failure == "xref":
        source.Explode.assert_not_called()
    block_tools.db.delete_entity.assert_not_called()


@pytest.mark.parametrize("axis", ["x_scale", "y_scale", "z_scale"])
def test_block_plan_rejects_zero_scale_but_accepts_reflections(axis):
    args = {"name": "Panel", "x": 1, "y": 2, axis: 0.0}
    plan = {"steps": [{"op": "insert_block", "args": args}]}
    assert not dry_run_cad_plan(plan)["ok"]
    args[axis] = -1
    assert dry_run_cad_plan(plan)["ok"]


def test_two_different_planned_sources_can_define_a_single_block():
    plan = block_plan(DEFINITIONS)
    plan["steps"][0]["args"]["entity_handles"] = ["$one", "$two"]
    plan["steps"][:0] = [
        {"op": "draw_circle", "args": {"center_x": i, "center_y": 0, "radius": 2}, "save_as": key}
        for i, key in enumerate(("$one", "$two"))
    ]
    assert dry_run_cad_plan(plan)["ok"]


@pytest.fixture
def reference(drawing, tmp_path):
    doc, ctrl = drawing
    source = tmp_path / "Detail.dwg"
    source.write_bytes(b"unit-test-source")
    doc.FullName = str(tmp_path / "Host.dwg")
    database = object()
    block = Definition(doc, (0, 0, 0), "Detail")
    block.IsXRef = True
    block.Path = str(source)
    block.XRefDatabase = database
    block.Unload = MagicMock(side_effect=lambda: setattr(block, "XRefDatabase", None))
    block.Reload = MagicMock(side_effect=lambda: setattr(block, "XRefDatabase", database))

    def attach(path, name, point, sx, sy, sz, rotation, overlay):
        assert path == str(source) and overlay is False
        return doc.insert(point, name, sx, sy, sz, rotation)

    doc.ModelSpace.AttachExternalReference = MagicMock(side_effect=attach)
    return doc, ctrl, block, source


def test_xref_native_transform_attachment_and_definition_state(reference):
    doc, ctrl, block, source = reference
    result = block_tools.attach_xref(str(source), 5, 10, 15, scale=2, rotation=45)
    assert result.ok and result.fields["loaded"] is True
    doc.ModelSpace.AttachExternalReference.assert_called_once_with(
        str(source), "Detail", (5, 10, 15), 2, 2, 2, pi / 4, False
    )
    assert ctrl.get_xrefs() == [{"name": "Detail", "path": str(source), "loaded": True}]
    assert block_tools.unload_xref("DETAIL").ok
    assert "state=unloaded_or_unresolved" in block_tools.get_xrefs()
    assert block_tools.reload_xref("Detail").ok
    assert "state=loaded" in block_tools.get_xrefs()
    block.Reload.assert_called_once()
    block.Unload.assert_called_once()
    assert doc.ModelSpace.Count == 1


@pytest.mark.parametrize("reason", ["unavailable", "wrong_file", "wrong_name", "not_xref", "wrong_scale"])
def test_xref_attach_needs_native_evidence(reference, reason, tmp_path):
    doc, _, block, source = reference
    if reason == "unavailable":
        block.XRefDatabase = None
    elif reason == "wrong_file":
        other = tmp_path / "Other.dwg"
        other.write_bytes(b"other")
        block.Path = str(other)
    elif reason == "wrong_name":
        block.Name = "unrelated"
    elif reason == "not_xref":
        block.IsXRef = False
    elif reason == "wrong_scale":
        doc.ModelSpace.AttachExternalReference.side_effect = lambda *_: doc.insert((0, 0, 0), "Detail", 1, 1, 1, 0)
    assert not block_tools.attach_xref(str(source), scale=2).ok
    if reason in {"wrong_file", "not_xref"}:
        doc.ModelSpace.AttachExternalReference.assert_not_called()


def test_xref_rejects_missing_files_self_reference_and_unverified_state_change(reference):
    doc, ctrl, block, source = reference
    assert not block_tools.attach_xref(str(source.with_name("missing.dwg"))).ok
    assert not block_tools.attach_xref(str(source), scale=0).ok
    doc.FullName = str(source)
    assert not block_tools.attach_xref(str(source)).ok
    doc.ModelSpace.AttachExternalReference.assert_not_called()
    block.Unload.side_effect = None
    assert not block_tools.unload_xref(block.Name).ok
    block.IsXRef = False
    assert not block_tools.reload_xref(block.Name).ok
    block.Reload.assert_not_called()
    assert ctrl.get_xrefs() == []


def test_autocad_2020_unload_can_retain_a_stale_database_during_the_same_call(reference):
    _, ctrl, block, _ = reference
    block.append(object())
    block.Unload.side_effect = block.clear
    result = ctrl.set_xref_loaded("Detail", loaded=False)
    assert result["success"]
    assert result["before"]["count"] == 1 and result["after"]["count"] == 0
    assert result["after"]["database_visible"] is True
    assert result["after"]["evidence"] == "definition_emptied"
    assert result["after"]["loaded"] is False
    # A loaded but empty drawing has a valid database and must stay distinguishable.
    assert ctrl.get_xrefs()[0]["loaded"] is True
    assert not ctrl.set_xref_loaded("Detail", loaded=False)["success"]


@pytest.mark.parametrize(
    ("code", "count", "expected"),
    [
        (-2147352567, 0, False),
        (-2147352567, 1, None),
        (-2147418111, 0, None),
        (-2147024891, 0, None),
        (-2147023174, 0, None),
    ],
)
def test_xref_unavailable_database_distinguishes_disconnected_and_busy(reference, code, count, expected):
    class Unavailable:
        Count = count

        @property
        def XRefDatabase(self):
            raise RuntimeError(code, "External database")

    _, ctrl, _, _ = reference
    state = ctrl._xref_state(Unavailable())
    assert state["loaded"] is expected and "database_error" in state


def test_unload_does_not_claim_success_when_its_final_database_query_was_rejected(reference):
    doc, ctrl, block, _ = reference
    block.append(object())

    class Busy:
        Name = block.Name
        Handle = block.Handle
        IsXRef = True
        Path = block.Path
        Count = 0

        @property
        def XRefDatabase(self):
            raise RuntimeError(-2147418111, "Application is busy")

    doc.Blocks.Item = MagicMock(side_effect=[block, Busy()])
    result = ctrl.set_xref_loaded("Detail", loaded=False)
    assert not result["success"] and "Application is busy" in result["message"]
