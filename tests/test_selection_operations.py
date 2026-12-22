"""AutoCAD selection semantics on in-memory dispatch doubles, without starting CAD."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.cad_controller import CADController
from src.cad_database import make_drawing_id
from src.cad_tools import advanced_tools, query_tools, text_tools, utility_tools
from src.operation_result import failure_message, output_handles


class Selection:
    def __init__(self, owner, name):
        self.owner = owner
        self.Name = name
        self.members = []

    @property
    def Count(self):
        return len(self.members)

    def Item(self, index):
        return self.members[index]

    def __iter__(self):
        return iter(self.members)

    def _select(self, *args):
        self.owner.calls.append(args)
        self.members.extend(self.owner.targets)
        if self.owner.fail:
            raise RuntimeError("Call was rejected by callee.")

    def Select(self, mode, *args):
        self._select("select", mode, *args)

    def SelectByPolygon(self, mode, xyz):
        self._select("polygon", mode, xyz)

    def SelectAtPoint(self, pt):
        self._select("point", pt)

    def SelectOnScreen(self, *args):
        self._select("screen", *args)

    def Clear(self):
        self.owner.calls.append(("clear", self.Name))
        self.members.clear()

    def Delete(self):
        self.owner.calls.append(("delete", self.Name))
        del self.owner.sets[self.Name]

    def Erase(self):
        self.owner.calls.append(("erase", self.Name))
        for entity in self.members:
            del self.owner.entities[entity.Handle]
        self.members.clear()

    def Highlight(self, on):
        self.owner.calls.append(("highlight", on))

    def AddItems(self, items):
        self.members.extend(items)


class Sets:
    def __init__(self):
        self.entities = {
            h: SimpleNamespace(Handle=h, Layer="0", ObjectName="AcDbLine", Color=color)
            for h, color in (("A1", 3), ("A2", 5), ("B1", 256))
        }
        self.sets = {}
        self.targets = [self.entities["A1"]]
        self.calls = []
        self.fail = False

    def Add(self, name):
        assert name not in self.sets
        self.sets[name] = Selection(self, name)
        return self.sets[name]

    @property
    def Count(self):
        return len(self.sets)

    def Item(self, name):
        if isinstance(name, int):
            return list(self.sets.values())[name]
        return self.sets[name]


@pytest.fixture
def scene(monkeypatch):
    sets = Sets()
    ctrl = object.__new__(CADController)
    ctrl._initialized = False
    ctrl.__init__()
    ctrl.doc = SimpleNamespace(
        Name="A.dwg",
        FullName="A.dwg",
        ModelSpace=SimpleNamespace(Count=3, Item=lambda i: list(sets.entities.values())[i]),
        SelectionSets=sets,
        HandleToObject=sets.entities.__getitem__,
    )
    ctrl.acad = SimpleNamespace(ActiveDocument=ctrl.doc, Documents=SimpleNamespace(Count=1))
    ctrl._wait_quiescent = MagicMock(return_value=True)
    ctrl._get_active_autocad = MagicMock(side_effect=AssertionError("No live CAD"))
    ctrl._record_write = MagicMock()
    ctrl.get_document_info = lambda: {"name": "A.dwg", "full_name": ""}
    db = MagicMock()
    db.get_context.return_value.drawing_id = make_drawing_id("A.dwg", "")
    db.get_scan_state.return_value = {"stale": False}
    db.execute.return_value = {"columns": ["handle"], "rows": [{"handle": "A1"}]}
    monkeypatch.setattr(query_tools, "db", db)
    monkeypatch.setattr("win32com.client.VARIANT", lambda vt, value: tuple(value))
    for module in (query_tools, utility_tools, advanced_tools, text_tools):
        monkeypatch.setattr(module, "ctrl", ctrl)
    return SimpleNamespace(ctrl=ctrl, sets=sets, db=db, calls=sets.calls, entities=sets.entities)


@pytest.mark.parametrize("show", [True, False])
def test_plan_display_highlights_only_verified_handles_and_preserves_other_sets(scene, show):
    previous = scene.sets.Add("MCP_TEMP_SS")
    previous.AddItems([scene.entities["B1"]])
    assert scene.ctrl.preview_targets([" A1 ", "a1", "a2"], show=show) == ["A1", "A2"]
    assert scene.calls[0] == ("highlight", show)
    assert scene.calls[1][0] == "delete" and scene.calls[1][1].startswith("MCP_PREVIEW_")
    assert scene.sets.sets == {"MCP_TEMP_SS": previous}
    assert previous.members == [scene.entities["B1"]]
    assert [ent.Color for ent in scene.entities.values()] == [3, 5, 256]
    scene.ctrl._record_write.assert_not_called()


@pytest.mark.parametrize("fault", ["missing", "misdirected", "partial", "substituted", "display"])
def test_unconfirmed_preview_never_uses_color_fallback_or_leaves_a_selection(scene, monkeypatch, fault):
    if fault == "missing":
        del scene.entities["A2"]
    elif fault == "misdirected":
        scene.ctrl.doc.HandleToObject = lambda _: scene.entities["B1"]
    elif fault in {"partial", "substituted"}:
        actual = [scene.entities["A1"]]
        if fault == "substituted":
            actual.append(scene.entities["B1"])
        monkeypatch.setattr(Selection, "AddItems", lambda self, items: self.members.extend(actual))
    else:
        monkeypatch.setattr(Selection, "Highlight", MagicMock(side_effect=RuntimeError("Display refused")))
    with pytest.raises((KeyError, ValueError, RuntimeError)):
        scene.ctrl.preview_targets(["A1", "A2"], show=True)
    assert not scene.sets.sets
    assert all(command == "delete" for command, _ in scene.calls)
    scene.ctrl._record_write.assert_not_called()


def test_target_display_is_opt_in_and_validates_the_live_drawing_before_highlighting(scene):
    from src import server

    scene.db.get_scan_drawing_id.return_value = make_drawing_id("A.dwg", "")
    move = {"op": "move_entity", "args": {"handle": "A1", "from_point": [0, 0, 0], "to_point": [2, 3, 0]}}
    source = {"steps": [move, move]}
    static = server.dry_run_cad_plan(None, source)
    assert static["ok"] and "target_display" not in static["data"]
    scene.db.get_scan_drawing_id.assert_not_called()
    assert not scene.calls
    result = server.dry_run_cad_plan(None, source, target_display="show")
    assert result["ok"], result
    assert result["data"]["target_display"] == {"mode": "show", "handles": ["A1"]}
    assert result["data"]["steps"] == static["data"]["steps"]
    assert scene.calls[0] == ("highlight", True)
    scene.calls.clear()
    scene.db.get_scan_drawing_id.return_value = make_drawing_id("B.dwg", "")
    result = server.dry_run_cad_plan(None, source, target_display="show")
    assert not result["ok"] and result["data"]["error_code"] == "target_display_failed"
    assert not scene.calls
    scene.ctrl._record_write.assert_not_called()


@pytest.mark.parametrize(
    "op, args, slot",
    [
        ("delete_entities", {}, "handles"),
        ("add_hatch", {"pattern_name": "ANSI31"}, "boundary_handles"),
        ("create_block", {"name": "Part", "base_x": 0, "base_y": 0, "base_z": 0}, "entity_handles"),
    ],
)
def test_preview_includes_scalar_handle_variables_in_list_slots(scene, op, args, slot):
    from src import server

    scene.db.get_scan_drawing_id.return_value = make_drawing_id("A.dwg", "")
    source = {
        "variables": {"other": "A2"},
        "steps": [
            {"op": "move_entity", "args": {"handle": "A1", "from_point": [0, 0, 0], "to_point": [2, 3, 0]}},
            {"op": op, "args": {slot: "$other", **args}},
        ],
    }
    result = server.dry_run_cad_plan(None, source, target_display="show")
    assert result["ok"], result
    assert source["steps"][1]["args"][slot] == "$other"
    assert result["handles"] == ["A1", "A2"]
    assert result["data"]["steps"][1]["args"][slot] == ["A2"]
    assert result["data"]["steps"][1]["affected_handles"] == ["A2"]
    assert result["data"]["target_display"]["handles"] == ["A1", "A2"]
    assert set(scene.entities) == {"A1", "A2", "B1"}
    scene.ctrl._record_write.assert_not_called()


@pytest.mark.parametrize(
    "op, key, value",
    [
        ("delete_entities", "handles", ["A1", "$second"]),
        ("delete_entities", "handles", "$second"),
        ("delete_entity", "handle", " $second "),
    ],
)
def test_unresolved_aliases_do_not_allow_partial_display_or_partial_deletion(scene, op, key, value):
    from src import server

    source = {"variables": {"second": "A2", "victim": value}, "steps": [{"op": op, "args": {key: "$victim"}}]}
    check = server.validate_cad_plan(None, source)
    assert not check["ok"] and "Unresolved handle" in str(check)
    assert not server.dry_run_cad_plan(None, source, target_display="show")["ok"]
    assert not server.execute_cad_plan(None, source, allow_modify=True)["ok"]
    assert not scene.calls
    assert set(scene.entities) == {"A1", "A2", "B1"}
    scene.ctrl._record_write.assert_not_called()


@pytest.mark.parametrize("fault", ["stale", "missing_scan", "geometry", "create_only", "mode"])
def test_blocked_previews_never_highlight_or_dispatch(scene, monkeypatch, fault):
    from src import server
    from src.cad_understanding import plan

    scene.db.get_scan_drawing_id.return_value = make_drawing_id("A.dwg", "")
    step = {"op": "scale_entity", "args": {"handle": "A1", "base_point": [0, 0, 0], "scale": 2}}
    source = {"steps": [step]}
    mode = "show"
    if fault == "stale":
        scene.db.get_scan_state.return_value = {"stale": True}
    elif fault == "missing_scan":
        scene.db.get_scan_drawing_id.return_value = None
    elif fault == "geometry":
        source["preconditions"] = [{"type": "exists", "target": "A1"}]
        monkeypatch.setattr(plan, "check_condition", lambda _: {"ok": False})
    elif fault == "create_only":
        source["steps"] = [{"op": "draw_circle", "args": {"center_x": 1, "center_y": 2, "radius": 1}}]
    else:
        mode = "bad"
    assert server.dry_run_cad_plan(None, source)["ok"]
    assert not server.dry_run_cad_plan(None, source, target_display=mode)["ok"]
    assert not scene.calls
    scene.ctrl._record_write.assert_not_called()


@pytest.mark.parametrize(
    ("tool", "mode"),
    [
        (advanced_tools.select_by_fence, 2),
        (advanced_tools.select_by_wpolygon, 6),
        (advanced_tools.select_by_cpolygon, 7),
    ],
)
def test_polygon_receives_native_xyz_and_clears_previous_members(scene, tool, mode):
    xy = [1, 2, 4, 2, 4, 7]
    result = tool(xy if mode == 2 else xy + xy[:2])
    assert result.ok and result.fields["ss_name"] == "MCP_POLY_SS"
    assert output_handles(result) == ["A1"]
    assert scene.calls == [("polygon", mode, (1, 2, 0, 4, 2, 0, 4, 7, 0))]
    scene.sets.targets = [scene.entities["A2"]]
    xyz = [1, 2, 8, 4, 2, 8, 4, 7, 8]
    assert output_handles(tool(xyz, stride=3)) == ["A2"]
    assert scene.calls[-2:] == [("clear", "MCP_POLY_SS"), ("polygon", mode, tuple(xyz))]


@pytest.mark.parametrize(
    ("mode", "points", "stride"),
    [
        (2, [0, 0, 0, 0], 2),
        (2, [0, 0, 1], 2),
        (2, [0, 0, 1, float("nan")], 2),
        (6, [1, 2, 3, 4], 2),
        (7, [1, 2, 3, 4, 3, 4, 5, 6], 2),
        (7, [1, 2, 3, 4, 5, 6], 3),
        (5, [1, 2, 3, 4], 2),
        (2, [1, 2, 3, 4], 4),
    ],
)
def test_invalid_polygon_never_touches_existing_sets(scene, mode, points, stride):
    scene.sets.Add("MCP_POLY_SS")
    result = scene.ctrl.select_by_polygon(mode, points, stride=stride)
    assert not result["success"] and not scene.calls


def test_native_modes_and_selection_preview(scene):
    assert output_handles(query_tools.select_by_window(1, 2, 3, 4)) == ["A1"]
    assert output_handles(query_tools.select_by_crossing(1, 2, 3, 4)) == ["A1"]
    assert output_handles(advanced_tools.select_at_point(8, 9, 10)) == ["A1"]
    assert output_handles(query_tools.select_all()) == ["A1"]
    assert scene.calls == [
        ("select", 0, (1, 2, 0), (3, 4, 0)),
        ("clear", "MCP_TEMP_SS"),
        ("select", 1, (1, 2, 0), (3, 4, 0)),
        ("point", (8, 9, 10)),
        ("clear", "MCP_TEMP_SS"),
        ("select", 5),
    ]
    scene.sets.targets = [SimpleNamespace(Handle=f"{i:X}") for i in range(1, 26)]
    preview = query_tools.select_all().fields
    assert len(preview["handles"]) == 20 and preview["count"] == 25
    assert preview["selected"] and preview["truncated"]
    assert scene.sets.Item("MCP_TEMP_SS").Count == 25
    scene.ctrl._record_write.assert_not_called()


def test_sampled_select_all_cannot_erase_members_from_previous_selection(scene):
    query_tools.select_all()
    result = scene.ctrl.select_all(max_handles=2, max_com_selection=2)
    assert result["success"] and not result["selected"] and result["name"] is None
    assert result["count"] == 3 and result["handles"] == ["A1", "A2"]
    assert not scene.sets.sets and failure_message(utility_tools.erase_selection_entities())
    assert len(scene.entities) == 3


def test_selection_lifetimes_and_only_explicit_erase_deletes_geometry(scene):
    query_tools.select_all()
    assert scene.ctrl.selection_highlight("MCP_TEMP_SS", True)["success"]
    assert utility_tools.clear_selection_set().ok
    assert scene.sets.Item("MCP_TEMP_SS").Count == 0
    assert utility_tools.erase_selection_entities().ok
    query_tools.select_all()
    assert utility_tools.delete_selection_set().ok
    assert not scene.sets.sets and len(scene.entities) == 3
    for fn in (
        utility_tools.delete_selection_set,
        utility_tools.clear_selection_set,
        utility_tools.erase_selection_entities,
    ):
        assert failure_message(fn())
    assert not any(call[0] == "erase" for call in scene.calls)
    scene.ctrl._record_write.assert_not_called()

    query_tools.select_all()
    assert utility_tools.erase_selection_entities().ok
    assert scene.sets.Item("MCP_TEMP_SS").Count == 0
    assert set(scene.entities) == {"A2", "B1"}
    assert scene.calls.count(("erase", "MCP_TEMP_SS")) == 1
    scene.ctrl._record_write.assert_called_once()


def test_wrong_set_or_drawing_blocks_erase(scene):
    query_tools.select_all()
    ss = scene.sets.Item("MCP_TEMP_SS")
    ss.Name = "OTHER"
    assert failure_message(utility_tools.erase_selection_entities())
    ss.Name = "MCP_TEMP_SS"
    scene.ctrl._undo_group = SimpleNamespace(document=SimpleNamespace(Name="B.dwg", FullName="B.dwg"))
    assert failure_message(utility_tools.erase_selection_entities())
    assert len(scene.entities) == 3 and ss.Count == 1


@pytest.mark.parametrize("action", ["Clear", "Delete", "Erase"])
def test_no_op_native_mutation_does_not_report_success(scene, action):
    query_tools.select_all()
    ss = scene.sets.Item("MCP_TEMP_SS")
    setattr(ss, action, MagicMock())
    tool = {
        "Clear": utility_tools.clear_selection_set,
        "Delete": utility_tools.delete_selection_set,
        "Erase": utility_tools.erase_selection_entities,
    }[action]
    assert failure_message(tool())
    getattr(ss, action).assert_called_once()
    assert len(scene.entities) == 3


def test_screen_prompt_is_never_retried_and_incomplete_set_is_removed(scene):
    assert not scene.ctrl.select_on_screen(filter_type=[0], filter_data=[])["success"]
    assert not scene.calls
    assert scene.ctrl.select_on_screen(filter_type=[0], filter_data=["LINE"])["success"]
    assert scene.calls == [("screen", (0,), ("LINE",))]
    scene.sets.fail = True
    assert failure_message(utility_tools.select_on_screen())
    assert scene.calls.count(("screen",)) == 1 and not scene.sets.sets
    assert len(scene.entities) == 3


def test_area_query_preserves_named_selection_and_cleans_up_even_on_failure(scene):
    query_tools.select_all()
    scene.sets.targets = [scene.entities["A2"]]
    assert output_handles(query_tools.scan_entities_in_area(1, 2, 3, 4)) == ["A2"]
    del scene.entities["A2"].Color
    with pytest.raises(RuntimeError, match="color"):
        scene.ctrl.scan_entities_in_area(1, 2, 3, 4)
    assert list(scene.sets.sets) == ["MCP_TEMP_SS"]
    assert scene.sets.Item("MCP_TEMP_SS").Item(0).Handle == "A1"
    assert len(scene.entities) == 3


def test_highlight_preserves_restore_data_even_for_partial_failure(scene):
    result = query_tools.highlight_entities(["a1", " A1 ", "A2"], 2)
    assert result.ok and result.fields["original_colors"] == {"A1": 3, "A2": 5}
    assert scene.entities["A1"].Color == scene.entities["A2"].Color == 2
    assert query_tools.reset_entity_color("A1", 3).ok
    assert failure_message(query_tools.reset_entity_color("A1", 257))
    assert failure_message(query_tools.highlight_entity("A1", -1))
    assert scene.entities["A1"].Color == 3
    error = failure_message(query_tools.highlight_entities(["A1", "FFFF"], 1))
    assert "1/2" in error and "FFFF" in error and "'A1': 3" in error


def test_truecolor_receipt_contains_exact_rgb_to_restore(scene):
    scene.entities["A1"].TrueColor = SimpleNamespace(ColorMethod=194, Red=31, Green=65, Blue=120)
    result = query_tools.highlight_entity("A1")
    assert result.fields["original_rgb"] == {"red": 31, "green": 65, "blue": 120}
    assert result.fields["restore_with"] == "set_entity_truecolor"
    del scene.entities["A1"].TrueColor.Blue
    assert failure_message(query_tools.highlight_entity("A1", 6))
    assert scene.entities["A1"].Color == 1


@pytest.mark.parametrize("fault", ["drawing", "stale", "column", "blank", "truncated"])
def test_unsafe_query_never_mutates_entities(scene, fault):
    if fault == "drawing":
        scene.ctrl.get_document_info = lambda: {"name": "Other.dwg", "full_name": ""}
    elif fault == "stale":
        scene.db.get_scan_state.return_value = {"stale": True}
    elif fault == "column":
        scene.db.execute.return_value["columns"] = ["layer"]
    elif fault == "blank":
        scene.db.execute.return_value["rows"].append({"handle": None})
    else:
        scene.db.execute.return_value["truncated"] = True
    assert failure_message(query_tools.highlight_query_results("SELECT handle FROM cad_entities"))
    assert scene.entities["A1"].Color == 3
    if fault in ("drawing", "stale"):
        scene.db.execute.assert_not_called()
    if fault == "drawing":
        scene.db.activate_drawing.assert_not_called()
    scene.ctrl._record_write.assert_not_called()


def test_valid_sql_highlights_only_returned_handles(scene):
    sql = "SELECT handle FROM cad_entities WHERE handle='A1'"
    result = query_tools.highlight_query_results(sql, 2)
    assert result.ok and result.fields["original_colors"] == {"A1": 3}
    scene.db.execute.assert_called_once_with(sql, read_only=True)
    assert scene.entities["A1"].Color == 2 and scene.entities["A2"].Color == 5


@pytest.mark.parametrize("missing", ["Add.Count", "Add.Item", "Item.Handle"])
def test_busy_selection_retries_mandatory_read_without_selecting_again(scene, monkeypatch, missing):
    attempts = []

    def fetch(ss, index=0):
        attempts.append(index)
        if len(attempts) == 1:
            raise AttributeError(missing)
        return len(ss.members) if missing == "Add.Count" else ss.members[index]

    if missing == "Add.Count":
        monkeypatch.setattr(Selection, "Count", property(fetch))
    else:
        monkeypatch.setattr(Selection, "Item", fetch)
    result = scene.ctrl.select_all()
    assert result["success"] and result["handles"] == ["A1"]
    assert attempts == [0, 0]
    assert [event[0] for event in scene.calls] == ["select"]
    assert scene.ctrl._wait_quiescent.call_count == 2


@pytest.mark.parametrize("missing, attempts", [("Add.Item", 2), ("Add.Other", 1)])
def test_incomplete_selection_fails_and_releases_the_set_once(scene, monkeypatch, missing, attempts):
    item = MagicMock(side_effect=AttributeError(missing))
    monkeypatch.setattr(Selection, "Item", item)
    result = scene.ctrl.select_all()
    assert not result["success"] and missing in result["message"]
    assert item.call_count == attempts
    assert [event[0] for event in scene.calls] == ["select", "delete"]
    assert not scene.sets.sets and len(scene.entities) == 3


def test_unfinished_native_selection_returns_no_handles(scene):
    scene.ctrl._wait_quiescent.side_effect = [False, True]
    result = scene.ctrl.select_all()
    assert not result["success"] and "handles" not in result
    assert [event[0] for event in scene.calls] == ["select", "delete"]


@pytest.fixture
def labels(scene):
    scene.sets.targets = list(scene.entities.values())
    for obj, text in zip(scene.sets.targets, ("part-1", "part-2", "other")):
        obj.ObjectName = "AcDbText"
        obj.TextString = text
        obj.Layer = "NOTES"
    scene.entities["A2"].ObjectName = "AcDbMText"
    return scene


def test_search_highlight_and_replace_route_through_filtered_temporary_set(labels):
    previous = labels.sets.Add("MCP_TEXT_SEARCH_SS")
    read = text_tools.find_text("part", 0)
    assert read.ok and read.fields["handles"] == ["A1", "A2"]
    labels.ctrl._record_write.assert_not_called()
    assert labels.calls[0] == ("select", 5, None, None, (0,), ("TEXT,MTEXT,ATTDEF",))
    assert labels.calls[1][0] == "delete"
    labels.entities["A2"].TrueColor = SimpleNamespace(ColorMethod=194, Red=1, Green=2, Blue=3)
    highlight = text_tools.find_text("part", 2)
    assert highlight.ok and highlight.fields["highlighted"] == 2
    assert highlight.fields["original_colors"] == {"A1": 3, "A2": 5}
    assert highlight.fields["original_rgb"] == {"A2": {"red": 1, "green": 2, "blue": 3}}
    assert [obj.Color for obj in labels.sets.targets] == [2, 2, 256]
    update = text_tools.replace_text("part", "valve")
    assert update.ok and update.fields["count"] == 2
    assert [obj.TextString for obj in labels.sets.targets] == ["valve-1", "valve-2", "other"]
    assert labels.ctrl._record_write.call_count == 4
    assert labels.sets.sets == {"MCP_TEXT_SEARCH_SS": previous}
    assert not any(call[0] == "erase" for call in labels.calls)


@pytest.mark.parametrize("pattern,color", [("", 1), ("part\x00", 1), ("part", -1), ("part", 257)])
def test_invalid_text_query_is_refused_before_selection(labels, pattern, color):
    assert failure_message(text_tools.find_text(pattern, color))
    assert not labels.calls
    labels.ctrl._record_write.assert_not_called()


@pytest.mark.parametrize("tool", [lambda: text_tools.find_text("part"), lambda: text_tools.replace_text("part", "v")])
def test_filter_dispatch_failure_does_not_leave_a_selection_or_mutate_text(labels, tool):
    labels.sets.fail = True
    assert failure_message(tool())
    assert not labels.sets.sets
    assert [event[0] for event in labels.calls] == ["select", "delete"]
    labels.ctrl._record_write.assert_not_called()


def test_search_refuses_incomplete_preview_before_changing_colors(labels):
    del labels.entities["A2"].TextString
    assert failure_message(text_tools.find_text("part"))
    assert not labels.sets.sets and labels.entities["A1"].Color == 3
    labels.ctrl._record_write.assert_not_called()


def test_replace_retries_only_a_missing_delete_lookup_after_redraw(labels, monkeypatch):
    remove = Selection.Delete
    lookups = []

    def lookup(ss):
        lookups.append(ss.Name)
        if len(lookups) == 1:
            raise AttributeError("Add.Delete")
        return lambda: remove(ss)

    monkeypatch.setattr(Selection, "Delete", property(lookup))
    result = text_tools.replace_text("part", "part-A")
    assert result.ok and result.fields["count"] == 2
    assert len(lookups) == 2 and lookups[0] == lookups[1]
    assert [call[0] for call in labels.calls] == ["select", "delete"]
    assert [e.TextString for e in labels.sets.targets] == ["part-A-1", "part-A-2", "other"]
    assert labels.ctrl._record_write.call_count == 2


@pytest.mark.parametrize("select_fails", [False, True])
def test_uncertain_deletion_is_not_repeated_and_preserves_both_errors(labels, monkeypatch, select_fails):
    labels.sets.fail = select_fails
    removal = MagicMock(side_effect=AttributeError("Add.Delete"))
    monkeypatch.setattr(Selection, "Delete", removal)
    error = failure_message(text_tools.replace_text("part", "new"))
    assert "MCP_TEXT_SEARCH_" in error and "Add.Delete" in error
    assert ("Call was rejected" in error) == select_fails
    removal.assert_called_once()
    labels.ctrl._record_write.assert_not_called()
    assert [e.TextString for e in labels.sets.targets] == ["part-1", "part-2", "other"]


@pytest.mark.parametrize("busy", ["before", "after"])
def test_busy_text_selection_never_starts_an_edit(labels, busy):
    labels.ctrl._wait_quiescent.side_effect = [False] if busy == "before" else [True, False, True]
    assert failure_message(text_tools.replace_text("part", "new"))
    assert [event[0] for event in labels.calls] == ([] if busy == "before" else ["select", "delete"])
    assert not labels.sets.sets
    labels.ctrl._record_write.assert_not_called()


def test_short_native_text_iterator_stops_before_writing(labels, monkeypatch):
    monkeypatch.setattr(Selection, "__iter__", lambda ss: iter(ss.members[:1]))
    error = failure_message(text_tools.replace_text("part", "new"))
    assert "Expected 3 text entities, received 1" in error
    assert not labels.sets.sets
    labels.ctrl._record_write.assert_not_called()


def test_text_change_during_selection_is_not_overwritten(labels, monkeypatch):
    remove = Selection.Delete

    def edit(ss):
        remove(ss)
        labels.entities["A1"].TextString = "manual revision"

    monkeypatch.setattr(Selection, "Delete", edit)
    error = failure_message(text_tools.replace_text("part", "new"))
    assert "Text changed since selection" in error and "Verified 1" in error
    assert [e.TextString for e in labels.sets.targets] == ["manual revision", "new-2", "other"]
    labels.ctrl._record_write.assert_called_once()


@pytest.mark.parametrize("field", ["TextString", "Color", "TrueColor", "Layer"])
def test_search_validates_all_matches_after_redraw_before_highlighting(labels, monkeypatch, field):
    remove = Selection.Delete
    target = labels.entities["A2"]
    if field == "TrueColor":
        target.TrueColor = SimpleNamespace(ColorMethod=194, Red=1, Green=2, Blue=3)
    update = {
        "TextString": "manual revision", "Color": 4, "Layer": "NEW",
        "TrueColor": SimpleNamespace(ColorMethod=194, Red=1, Green=3, Blue=3),
    }

    def edit(ss):
        remove(ss)
        setattr(target, field, update[field])

    monkeypatch.setattr(Selection, "Delete", edit)
    error = failure_message(text_tools.find_text("part", 2))
    assert "A2 changed since selection" in error and "original_colors" not in error
    assert labels.entities["A1"].Color == 3 and getattr(target, field) == update[field]
    labels.ctrl._record_write.assert_not_called()


def test_foreign_undo_group_allows_search_but_refuses_text_and_color_changes(labels):
    labels.ctrl._undo_group = SimpleNamespace(document=SimpleNamespace(Name="B.dwg"), wrote=False)
    assert text_tools.find_text("part", 0).ok
    for result in (text_tools.find_text("part", 2), text_tools.replace_text("part", "other")):
        assert "undo group" in failure_message(result)
    assert [obj.Color for obj in labels.sets.targets] == [3, 5, 256]
    assert [obj.TextString for obj in labels.sets.targets] == ["part-1", "part-2", "other"]
    assert not labels.ctrl._undo_group.wrote and not labels.sets.sets
    labels.ctrl._record_write.assert_not_called()


@pytest.mark.parametrize("selection_error", ["write", "readback", "cleanup", "switch"])
def test_search_reports_false_success_and_drawing_change(labels, monkeypatch, selection_error):
    if selection_error == "write":
        monkeypatch.setattr(text_tools, "_com_set", lambda *args: False)
    elif selection_error == "readback":
        monkeypatch.setattr(text_tools, "_com_set", lambda *args: True)
    elif selection_error == "cleanup":
        monkeypatch.setattr(Selection, "Delete", MagicMock(side_effect=RuntimeError("cannot remove set")))
    else:
        original = Selection.Delete

        def switch(selection):
            original(selection)
            labels.ctrl.acad.ActiveDocument = SimpleNamespace(Name="Other.dwg")

        monkeypatch.setattr(Selection, "Delete", switch)
    error = failure_message(text_tools.find_text("part", 2))
    assert error and "Verified 0" in error and "'A1': 3" in error
    assert [obj.Color for obj in labels.sets.targets] == [3, 5, 256]


def test_search_marks_truncation_and_only_highlights_returned_entities(labels):
    labels.sets.targets = [
        SimpleNamespace(Handle=f"{i:X}", Layer="0", TextString="part", Color=3) for i in range(1, 23)
    ]
    receipt = text_tools.find_text("part", 2)
    assert receipt.ok and receipt.fields["truncated"]
    assert len(output_handles(receipt)) == receipt.fields["highlighted"] == 20
    assert [obj.Color for obj in labels.sets.targets] == [2] * 20 + [3, 3]


@pytest.fixture
def viewport(scene):
    scene.vars = {"PERSPECTIVE": 0, "VIEWSIZE": 100, "SCREENSIZE": (2000, 1000), "VIEWCTR": (0, 0, 0)}
    scene.ctrl.doc.GetVariable = scene.vars.__getitem__
    scene.ctrl.doc.Utility = SimpleNamespace(
        TranslateCoordinates=MagicMock(side_effect=lambda point, src, dst, displacement: point)
    )
    return scene


@pytest.mark.parametrize(
    "tool",
    [
        lambda: query_tools.select_by_window(-110, -10, 20, 10),
        lambda: query_tools.select_by_crossing(-10, -50, 20, 10),
        lambda: advanced_tools.select_by_fence([0, 0, 101, 0]),
        lambda: advanced_tools.select_by_wpolygon([0, 0, 101, 0, 60, 10]),
        lambda: advanced_tools.select_by_cpolygon([0, 0, 1, 0, 60, 100]),
        lambda: advanced_tools.select_at_point(-108, 40),
        lambda: query_tools.scan_entities_in_area(-10, -20, 10, 70),
    ],
)
def test_viewport_warning_preserves_nonempty_native_results(viewport, tool):
    result = tool()
    assert result.ok and result.fields["count"] == 1
    assert output_handles(result) == ["A1"]
    assert "viewport edge" in result.fields["warning"] and "warning:" in result
    if result.fields.get("ss_name"):
        assert viewport.sets.Item(result.fields["ss_name"]).Count == 1
    assert viewport.ctrl.doc.Utility.TranslateCoordinates.call_count == 3
    viewport.ctrl._record_write.assert_not_called()
    assert viewport.vars["VIEWCTR"] == (0, 0, 0) and viewport.vars["VIEWSIZE"] == 100


def test_empty_out_of_view_selection_is_explicitly_qualified_without_refusal(viewport):
    viewport.sets.targets = []
    result = query_tools.select_by_window(-110, 0, -90, 1)
    assert result.ok and result.fields["handles"] == [] and result.fields["count"] == 0
    assert result.fields["ss_name"] == "MCP_TEMP_SS" and result.fields["selected"]
    assert "even when the count is zero" in result and "zoom_window" in result
    assert viewport.sets.Item("MCP_TEMP_SS").Count == 0


def test_visible_window_no_warning_and_large_fence_uses_constant_com_reads(viewport):
    result = query_tools.select_by_window(-99, -49, 99, 49)
    assert result.ok and "warning" not in result.fields
    assert "warning" not in query_tools.scan_entities_in_area(-20, -10, 10, 20).fields
    transform = viewport.ctrl.doc.Utility.TranslateCoordinates
    transform.reset_mock()
    points = [v for i in range(1000) for v in (i / 100, i % 4)]
    assert "warning" not in advanced_tools.select_by_fence(points).fields
    assert transform.call_count == 3
    assert "warning" not in query_tools.select_all().fields
    assert transform.call_count == 3


def test_view_projection_accounts_for_ucs_center_and_display_twist(viewport):
    viewport.vars["VIEWCTR"] = (3, 4, 0)

    def translate(pt, src, dst, displacement):
        assert dst == 0
        if src == 1:
            assert not displacement and pt == (3, 4, 0)
            return (100, 100, 0)
        assert src == 2 and displacement
        return (-pt[1], pt[0], 0)

    viewport.ctrl.doc.Utility.TranslateCoordinates.side_effect = translate
    assert "warning" not in query_tools.select_by_window(70, 15, 120, 165).fields
    assert "viewport edge" in query_tools.select_by_window(20, 90, 110, 120)


def test_perspective_missing_and_subpixel_views_keep_results_with_warning(viewport):
    assert "smaller than one" in query_tools.select_by_window(0, 0, 0.001, 1)
    viewport.vars["PERSPECTIVE"] = 1
    assert "Perspective viewport" in query_tools.select_by_window(0, 0, 1, 1)
    viewport.vars.clear()
    result = query_tools.scan_entities_in_area(0, 0, 1, 1)
    assert result.ok and "Could not verify viewport" in result and output_handles(result) == ["A1"]
