"""Layer visibility and group membership round trips on a document-local ActiveX double."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import cad_controller
from src.cad_tools import layer_tools, utility_tools
from src.document_scope import UndoGroup, document_scope
from src.operation_result import failure_message


class Collection(list):
    @property
    def Count(self):
        return len(self)

    def Item(self, index):
        if isinstance(index, int):
            return self[index]
        for item in self:
            if item.Name.casefold() == index.casefold():
                return item
        raise KeyError(index)


class Layer:
    def __init__(self, name, handle, on=True, frozen=False):
        self.Name = name
        self.Handle = handle
        self.Freeze = frozen
        self.Lock = False
        self.on = on
        self.writes = []
        self.put = lambda value: setattr(self, "on", value)

    @property
    def LayerOn(self):
        return self.on

    @LayerOn.setter
    def LayerOn(self, value):
        self.writes.append(value)
        self.put(value)


class Document:
    def __init__(self):
        self.Name = "Drawing1.dwg"
        self.Layers = Collection(
            [
                Layer("0", "10"),
                Layer("Work", "11"),
                Layer("Aux", "12"),
                Layer("Off", "13", on=False),
                Layer("Frozen", "14", frozen=True),
            ]
        )
        self.active = self.Layers.Item("0")
        self.activate = lambda layer: setattr(self, "active", layer)
        self.Groups = Collection()
        self.Groups.Add = Mock(side_effect=self.add_group)
        self.prepare_group = lambda group: None
        self.entities = {
            key: SimpleNamespace(Handle=key, ObjectName="AcDbLine", Delete=Mock()) for key in ("A1", "B2", "C3")
        }
        self.HandleToObject = Mock(side_effect=self.entities.__getitem__)
        self.ModelSpace = Collection(self.entities.values())
        self.PaperSpace = Collection()

    @property
    def ActiveLayer(self):
        return self.active

    @ActiveLayer.setter
    def ActiveLayer(self, layer):
        if layer.Freeze:
            raise ValueError("Cannot make a frozen layer current.")
        self.activate(layer)

    def add_group(self, name):
        if any(group.Name.casefold() == name.casefold() for group in self.Groups):
            raise ValueError("Group already exists.")
        group = Collection()
        group.Name = name.upper()
        group.AppendItems = Mock(side_effect=group.extend)
        group.Delete = Mock(side_effect=lambda: self.Groups.remove(group))
        self.Groups.append(group)
        self.last_created = group
        self.prepare_group(group)
        return group

    def flags(self):
        return {layer.Name: (layer.LayerOn, layer.Freeze, layer.Lock) for layer in self.Layers}


@pytest.fixture
def cad(monkeypatch):
    doc = Document()
    ctrl = object.__new__(cad_controller.CADController)
    ctrl.doc = doc
    documents = Collection([doc])
    ctrl.acad = SimpleNamespace(ActiveDocument=doc, Documents=documents)
    ctrl._get_active_autocad = Mock(side_effect=AssertionError("Offline fixture must not attach to AutoCAD"))
    ctrl._undo_group = None
    for module in (layer_tools, utility_tools):
        monkeypatch.setattr(module, "ctrl", ctrl)
    monkeypatch.setattr(cad_controller.win32com.client, "VARIANT", lambda vt, values: tuple(values))
    return SimpleNamespace(doc=doc, ctrl=ctrl, layer=doc.Layers.Item)


def test_roundtrip_preserves_previously_hidden_and_frozen_layers(cad):
    cad.layer("Aux").Lock = True
    before = cad.doc.flags()
    stale = Mock()
    with document_scope(invalidate=stale):
        assert not failure_message(layer_tools.isolate_layer("wOrK"))
    assert cad.doc.ActiveLayer is cad.layer("Work")
    assert [layer.Name for layer in cad.doc.Layers if layer.LayerOn and not layer.Freeze] == ["Work"]
    stale.assert_called_once()
    assert not failure_message(layer_tools.unisolate_layers())
    assert cad.doc.flags() == before
    assert cad.doc.ActiveLayer is cad.layer("0")
    assert cad.layer("Frozen").writes == cad.layer("Off").writes == []
    assert cad.layer("Aux").writes == [False, True]


def test_standalone_unisolate_respects_frozen_layers_and_variant_bools(cad):
    cad.layer("Frozen").on = 0
    cad.layer("Frozen").Freeze = -1
    cad.layer("Aux").on = -1
    assert not failure_message(layer_tools.unisolate_layers())
    assert cad.layer("Off").LayerOn is True
    assert not cad.layer("Frozen").LayerOn
    assert cad.layer("Frozen").writes == cad.layer("Aux").writes == []


def test_repeated_isolation_restores_original_visibility_by_handle(cad):
    assert not failure_message(layer_tools.isolate_layer("Off"))
    assert not failure_message(layer_tools.isolate_layer("Off"))
    assert cad.layer("Off").LayerOn
    cad.layer("Aux").Name = "Renamed"
    replacement = Layer("Aux", "1B", on=False)
    cad.doc.Layers.append(replacement)
    cad.doc.ActiveLayer = cad.layer("Work")
    assert not failure_message(layer_tools.unisolate_layers())
    assert cad.doc.ActiveLayer is cad.layer("Work")
    assert cad.layer("Renamed").LayerOn and not cad.layer("Off").LayerOn
    assert not replacement.LayerOn and replacement.writes == []


@pytest.mark.parametrize("closed", [True, False])
def test_unisolate_does_not_cross_document_boundaries_or_reuse_a_filename(cad, closed):
    original = cad.doc.flags()
    assert not failure_message(layer_tools.isolate_layer("Work"))
    other = Document()
    if closed:
        cad.ctrl.acad.Documents.remove(cad.doc)
    cad.ctrl.acad.Documents.append(other)
    cad.ctrl.acad.ActiveDocument = other
    untouched = other.flags()
    assert failure_message(layer_tools.unisolate_layers())
    assert other.flags() == untouched and not any(layer.writes for layer in other.Layers)
    if not closed:
        cad.ctrl.acad.ActiveDocument = cad.doc
        assert not failure_message(layer_tools.unisolate_layers())
        assert cad.doc.flags() == original


def test_multiple_live_drawings_keep_independent_isolations(cad):
    other = Document()
    other.Layers.Item("Aux").on = False
    cad.ctrl.acad.Documents.append(other)
    original, secondary = cad.doc.flags(), other.flags()
    assert not failure_message(layer_tools.isolate_layer("Work"))
    cad.ctrl.acad.ActiveDocument = other
    assert not failure_message(layer_tools.isolate_layer("Off"))
    cad.ctrl.acad.ActiveDocument = cad.doc
    assert not failure_message(layer_tools.unisolate_layers())
    assert cad.doc.flags() == original
    assert other.ActiveLayer is other.Layers.Item("Off")
    cad.ctrl.acad.ActiveDocument = other
    assert not failure_message(layer_tools.unisolate_layers())
    assert other.flags() == secondary


@pytest.mark.parametrize("target", ["Missing", "Frozen", ""])
def test_refused_isolation_never_changes_other_layer_flags(cad, target):
    before = cad.doc.flags()
    assert failure_message(layer_tools.isolate_layer(target))
    assert cad.doc.flags() == before and cad.doc.ActiveLayer is cad.layer("0")
    assert not any(layer.writes for layer in cad.doc.Layers)


@pytest.mark.parametrize("field,value", [("on", None), ("on", "False"), ("Freeze", 2)])
def test_unreadable_layer_state_fails_before_any_write(cad, field, value):
    setattr(cad.layer("Aux"), field, value)
    assert failure_message(layer_tools.isolate_layer("Work"))
    assert cad.doc.ActiveLayer is cad.layer("0")
    assert not any(layer.writes for layer in cad.doc.Layers)


@pytest.mark.parametrize("mode", ["ignored", "raised", "wrote_then_raised"])
def test_failed_layer_put_restores_confirmed_writes_and_original_current_layer(cad, mode):
    aux = cad.layer("Aux")

    def put(value):
        if mode == "ignored":
            return
        if mode == "wrote_then_raised":
            aux.on = value
        if not value:
            raise RuntimeError("Visibility unavailable.")

    aux.put = put
    before = cad.doc.flags()
    cad.ctrl._undo_group = UndoGroup("visibility", cad.doc)
    assert failure_message(layer_tools.isolate_layer("Work"))
    assert cad.doc.ActiveLayer is cad.layer("0") and cad.doc.flags() == before
    assert cad.layer("0").writes == [False, True]
    assert aux.writes == ([False, True] if mode == "wrote_then_raised" else [False])
    assert cad.ctrl._undo_group.wrote


def test_active_layer_put_that_raises_after_switch_is_reversed(cad):
    def activate(layer):
        cad.doc.active = layer
        if layer.Name == "Work":
            raise RuntimeError("Setter changed the active layer before raising.")

    cad.doc.activate = activate
    assert failure_message(layer_tools.isolate_layer("Work"))
    assert cad.doc.ActiveLayer is cad.layer("0")
    assert not any(layer.writes for layer in cad.doc.Layers)


def test_failed_visibility_restore_is_reported_explicitly(cad):
    cad.layer("0").put = lambda value: setattr(cad.layer("0"), "on", False)
    cad.layer("Aux").put = lambda value: None
    result = layer_tools.isolate_layer("Work")
    assert failure_message(result) and "restoration" in result
    assert not cad.layer("0").LayerOn


@pytest.mark.parametrize("raises", [False, True])
def test_restoring_the_active_layer_must_also_be_verified(cad, raises):
    def activate(layer):
        if layer.Name == "Work":
            cad.doc.active = layer
        elif raises:
            raise RuntimeError("ActiveLayer blocked")

    cad.doc.activate = activate
    cad.layer("Aux").put = lambda value: None
    result = layer_tools.isolate_layer("Work")
    assert failure_message(result) and "restoration" in result and "ActiveLayer" in result
    assert cad.doc.ActiveLayer is cad.layer("Work") and cad.layer("0").LayerOn


def test_unconfirmed_first_layer_write_invalidates_scan_even_if_recovery_raises(cad):
    def fail(value):
        if not value:
            cad.layer("Work").on = False
        raise RuntimeError("Compositor refused visibility.")

    cad.layer("Work").put = fail
    stale = Mock()
    with document_scope(invalidate=stale):
        result = layer_tools.isolate_layer("0")
    assert failure_message(result) and "restoration" in result
    assert not cad.layer("Work").LayerOn
    stale.assert_called_once()


def test_undo_group_owned_by_another_drawing_blocks_visibility_changes(cad):
    cad.ctrl._undo_group = UndoGroup("unrelated", Document())
    assert failure_message(layer_tools.isolate_layer("0"))
    assert not any(layer.writes for layer in cad.doc.Layers)
    assert not cad.ctrl._undo_group.wrote


def test_unauthorized_active_layer_switch_does_not_get_overwritten_on_failure(cad):
    def change_active(value):
        cad.layer("Aux").on = value
        cad.doc.active = cad.layer("Aux")

    cad.layer("Aux").put = change_active
    before = cad.doc.flags()
    assert failure_message(layer_tools.isolate_layer("Work"))
    assert cad.doc.flags() == before
    assert cad.doc.ActiveLayer is cad.layer("Aux")


def test_unisolate_can_be_retried_after_a_refused_write(cad):
    before = cad.doc.flags()
    assert not failure_message(layer_tools.isolate_layer("Work"))
    hidden = cad.doc.flags()
    aux = cad.layer("Aux")
    restore = aux.put
    aux.put = lambda value: None
    assert failure_message(layer_tools.unisolate_layers())
    assert cad.doc.flags() == hidden and cad.doc.ActiveLayer is cad.layer("Work")
    aux.put = restore
    assert not failure_message(layer_tools.unisolate_layers())
    assert cad.doc.flags() == before


def test_later_put_cannot_silently_overturn_a_verified_earlier_change(cad):
    def change_other_flag(value):
        cad.layer("Aux").on = value
        cad.layer("0").on = True

    cad.layer("Aux").put = change_other_flag
    before = cad.doc.flags()
    assert failure_message(layer_tools.isolate_layer("Work"))
    assert cad.doc.flags() == before
    assert cad.layer("0").writes == [False]


def test_drawing_switch_interrupts_visibility_edits_and_leaves_other_document_alone(cad):
    other = Document()
    before, untouched = cad.doc.flags(), other.flags()

    def switch(value):
        cad.layer("0").on = value
        cad.ctrl.acad.ActiveDocument = other

    cad.layer("0").put = switch
    assert failure_message(layer_tools.isolate_layer("Work"))
    assert cad.doc.flags() == before and other.flags() == untouched
    assert not any(layer.writes for layer in other.Layers)
    assert not cad.layer("Aux").writes


def test_group_roundtrip_matches_each_requested_handle_in_native_order(cad):
    stale = Mock()
    with document_scope(invalidate=stale):
        result = utility_tools.create_group("Pair", [" b2 ", "A1"])
    assert not failure_message(result)
    group = cad.doc.Groups.Item("pair")
    assert [entity.Handle for entity in group] == ["B2", "A1"]
    group.AppendItems.assert_called_once_with((cad.doc.entities["B2"], cad.doc.entities["A1"]))
    group.Delete.assert_not_called()
    assert cad.ctrl.get_all_groups() == [{"name": "PAIR", "count": 2}]
    assert "PAIR" in utility_tools.get_all_groups()
    stale.assert_called_once()


@pytest.mark.parametrize(
    ("name", "handles"),
    [(" ", ["A1"]), ("G", []), ("G", [""]), ("G", ["a1", " A1 "]), ("G", ["A1", "FF"])],
)
def test_invalid_or_missing_group_members_are_refused_before_creation(cad, name, handles):
    assert failure_message(utility_tools.create_group(name, handles))
    cad.doc.Groups.Add.assert_not_called()
    assert not cad.doc.Groups


def test_lookup_returning_the_wrong_entity_is_refused_before_creation(cad):
    cad.doc.HandleToObject.side_effect = lambda _: cad.doc.entities["C3"]
    assert failure_message(utility_tools.create_group("Pair", ["A1", "B2"]))
    cad.doc.Groups.Add.assert_not_called()


@pytest.mark.parametrize("reuse", [False, True])
def test_existing_group_is_never_deleted_on_duplicate_name(cad, reuse):
    group = cad.doc.add_group("Pair")
    group.append(cad.doc.entities["C3"])
    if reuse:
        cad.doc.Groups.Add.side_effect = lambda name: group
    assert failure_message(utility_tools.create_group("pair", ["A1", "B2"]))
    assert cad.doc.Groups.Item("Pair") is group and group[0].Handle == "C3"
    group.AppendItems.assert_not_called()
    group.Delete.assert_not_called()


def test_switch_between_member_resolution_and_creation_does_not_write_either_drawing(cad):
    other = Document()

    def resolve(key):
        if key == "B2":
            cad.ctrl.acad.ActiveDocument = other
        return cad.doc.entities[key]

    cad.doc.HandleToObject.side_effect = resolve
    assert failure_message(utility_tools.create_group("Pair", ["A1", "B2"]))
    cad.doc.Groups.Add.assert_not_called()
    other.Groups.Add.assert_not_called()


def test_drawing_switch_after_add_removes_only_the_new_definition(cad):
    other = Document()
    untouched = other.add_group("Pair")
    cad.doc.prepare_group = lambda group: setattr(cad.ctrl.acad, "ActiveDocument", other)
    assert failure_message(utility_tools.create_group("Pair", ["A1", "B2"]))
    cad.doc.last_created.AppendItems.assert_not_called()
    cad.doc.last_created.Delete.assert_called_once()
    assert other.Groups.Item("Pair") is untouched
    untouched.Delete.assert_not_called()


@pytest.mark.parametrize("actual", [("A1",), ("A1", "C3"), ("A1", "A1"), ("B2", "A1")])
def test_bad_native_membership_removes_only_the_new_definition(cad, actual):
    def prepare(group):
        group.AppendItems.side_effect = lambda _: group.extend(cad.doc.entities[h] for h in actual)

    cad.doc.prepare_group = prepare
    stale = Mock()
    with document_scope(invalidate=stale):
        result = utility_tools.create_group("Pair", ["A1", "B2"])
    assert failure_message(result)
    assert not cad.doc.Groups
    cad.doc.last_created.Delete.assert_called_once()
    for entity in cad.doc.entities.values():
        entity.Delete.assert_not_called()
    stale.assert_called_once()


def test_group_name_readback_must_match_the_requested_definition(cad):
    cad.doc.Groups.Add.side_effect = lambda name: cad.doc.add_group("Unexpected")
    assert failure_message(utility_tools.create_group("Pair", ["A1", "B2"]))
    assert not cad.doc.Groups


@pytest.mark.parametrize("delete_error", [None, RuntimeError("busy")])
def test_incomplete_group_cleanup_failure_includes_recovery_hint(cad, delete_error):
    def prepare(group):
        group.AppendItems.side_effect = RuntimeError("Append failed")
        group.Delete.side_effect = delete_error

    cad.doc.prepare_group = prepare
    result = utility_tools.create_group("Pair", ["A1", "B2"])
    assert failure_message(result)
    assert "Pair" in result and "Inspect" in result
    cad.doc.last_created.Delete.assert_called_once()
    assert cad.doc.Groups.Item("Pair") is cad.doc.last_created
