"""Static COM audit tests never load a registered type library or call AutoCAD."""

from __future__ import annotations

import json
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace

import pytest

from scripts import audit_autocad_com as audit
from scripts.audit_autocad_com import Library, Parameter, Signature

CONTRACTS = Path(__file__).parent / "fixtures" / "activex-23.1.json"


def test_registered_signatures_cover_production_calls_offline():
    """Refresh the fixture from an installed library when adding an unfamiliar member."""
    lib = audit.load_contracts(CONTRACTS)
    report = audit.audit(Path(__file__).parents[1] / "src", lib)
    calls = {site["member"] for site in report["sites"] if site["access"] == "call"}
    assert {"GetAcadState", "AddDimAligned", "ScaleEntity", "SaveAs", "PlotToFile"} <= calls
    optional = {
        ("CADController._scan_dimension_properties", "read"): {
            "AssociatedHandles", "AssociativeHandles", "TargetHandles", "ChordPoint1", "ChordPoint2",
            "DefPoint", "DimLinePoint", "XLine1Point", "XLine2Point",
        },
        ("CADController._set_auto_row_height", "read"): {"AutoRowHeight", "AutomaticRowHeight"},
        ("CADController._set_auto_row_height", "write"): {"AutoRowHeight", "AutomaticRowHeight"},
    }
    errors = []
    for site in report["sites"]:
        status = site["status"]
        if status == "unknown_member" and site["path"] == "cad_controller.py":
            if site["member"] in optional.get((site["scope"], site["access"]), set()):
                continue
        if status in audit.MISMATCHES or (
            site["access"] == "call"
            and status not in {"interface_match", "member_only"}
            and (status, site["member"]) != ("ambiguous_signature", "GetWidth")
        ):
            errors.append((site["path"], site["line"], site["member"], status))
    assert not errors, f"Check the installed ActiveX library before updating the signature snapshot: {errors}"


def test_proxy_metadata_is_separate_from_native_drawing_interfaces(tmp_path):
    (tmp_path / "scan_dispatch.py").write_text(dedent("""
        class PageDispatch:
            def prepare(self, entity, lazy, client):
                lazy[0].GetTypeAttr()
                client.CDispatch(entity)
                entity.GetTypeAttr()
                entity.CDispatch()
    """), encoding="utf8")
    report = audit.audit(tmp_path, audit.load_contracts(CONTRACTS))
    assert [item["operation"] for item in report["bridges"]] == ["lazy[0].GetTypeAttr", "client.CDispatch"]
    assert {site["member"] for site in report["sites"] if site["status"] == "unknown_member"} == {
        "GetTypeAttr", "CDispatch",
    }


def test_snapshot_catches_dimension_write_and_call_regressions(tmp_path):
    report = scan(
        tmp_path,
        audit.load_contracts(CONTRACTS),
        """
        class Example:
            def annotate(self, p, q):
                dim = self.doc.ModelSpace.AddDimAligned(p, q, p)
                dim.TextOverride = "REF <>"
                dim.TextOveride = "typo"
                dim.Measurement = 20
                dim.Move(p)
        """,
    )
    assert select(report, "TextOverride")[0]["status"] == "interface_match"
    assert select(report, "TextOveride")[0]["status"] == "unknown_member"
    assert select(report, "Measurement")[0]["status"] == "wrong_access"
    assert select(report, "Move")[0]["status"] == "wrong_arity"


def test_portable_audit_preserves_overload_order_and_requires_no_registry(tmp_path, monkeypatch):
    def no_registry(*args):
        pytest.fail("Replay unexpectedly contacted the registry.")

    monkeypatch.setattr(audit, "registered_library", no_registry)
    sample = tmp_path / "input.py"
    sample.write_text("def read(ent): return ent.Item(0)\n", encoding="utf8")
    out, cache = tmp_path / "report.json", tmp_path / "subset.json"
    assert audit.main(["--contracts", str(CONTRACTS), "--source-root", str(tmp_path), "--output", str(out)]) == 0
    report = json.loads(out.read_text("utf8"))
    assert report["mode"] == "recorded_contracts"
    keys = select(report, "Item")[0]["contracts"]
    assert len(keys) > 10 and keys[9] == "Item#10"
    cache.write_text(audit.portable_contracts(report), encoding="utf8")
    second = audit.audit(tmp_path, audit.load_contracts(cache))
    assert second["sites"] == report["sites"]
    with pytest.raises(SystemExit):
        audit.main(["--contracts", str(cache), "--output", str(cache)])
    with pytest.raises(SystemExit):
        audit.main(["--contracts", str(cache), "--save-contracts", str(out)])


@pytest.fixture
def library():
    lib = Library()
    lib.add("IAcadDocument", Signature("ModelSpace", "read", "PTR(IAcadModelSpace)"))
    lib.add("IAcadDocument", Signature("Plot", "read", "PTR(IAcadPlot)"))
    lib.add("IAcadDocument", Signature("ActiveLayout", "read", "PTR(IAcadLayout)"))
    lib.add("IAcadLayout", Signature("GetPlotDeviceNames", "call", "VARIANT"))
    lib.add(
        "IAcadModelSpace",
        Signature("AddCircle", "call", "PTR(IAcadCircle)", (Parameter("Center", "VARIANT"), Parameter("Radius", "R8"))),
    )
    for name in ("IAcadCircle", "IAcadEntity", "IAcadLine"):
        lib.add(name, Signature("Handle", "read", "BSTR"))
        lib.add(name, Signature("ObjectName", "read", "BSTR"))
        lib.add(name, Signature("Update", "call", "VOID"))
    lib.add("IAcadCircle", Signature("Radius", "read", "R8"))
    lib.add("IAcadCircle", Signature("Radius", "write", "VOID", (Parameter("value", "R8"),)))
    return lib


def scan(tmp_path, library, source):
    (tmp_path / "sample.py").write_text(dedent(source), encoding="utf-8")
    return audit.audit(tmp_path, library)


def select(report, name):
    return [site for site in report["sites"] if site["member"] == name]


def test_indirect_receiver_wrong_class_bad_arity_read_only_and_no_value(tmp_path, library):
    report = scan(
        tmp_path,
        library,
        """
        class ToolsMixin:
            def create(self, point):
                ms = self.doc.ModelSpace
                circle = ms.AddCircle(point, 5)
                circle.Handle = "A"
                circle.Radius = 2
                invalid = circle.Update()
                ms.AddCircle(point)
                self.doc.Plot.GetPlotDeviceNames()
                self.doc.ActiveLayout.GetPlotDeviceNames()
                self.doc.UnregisteredMember()
    """,
    )
    assert [s["status"] for s in select(report, "AddCircle")] == ["interface_match", "wrong_arity"]
    assert [s["status"] for s in select(report, "GetPlotDeviceNames")] == ["wrong_interface", "interface_match"]
    assert select(report, "Handle")[0]["status"] == "wrong_access"
    assert select(report, "Radius")[0]["interfaces"] == ["IAcadCircle"]
    assert select(report, "Update")[0]["warnings"] == ["void_result_used"]
    assert select(report, "UnregisteredMember")[0]["status"] == "unknown_member"
    assert report["summary"]["mismatches"] == 4
    assert report["summary"]["locations"] == len(report["sites"])
    assert all(s["scope"] == "ToolsMixin.create" for s in report["sites"])


def test_pythoncom_distinguishes_in_out_optional_and_retval():
    info = SimpleNamespace(
        GetTypeAttr=lambda: SimpleNamespace(cFuncs=1),
        GetNames=lambda memid: ("CheckInterference", "Object", "Create", "Interferes"),
        GetRefTypeInfo=lambda ref: SimpleNamespace(GetDocumentation=lambda x: ("IAcad3DSolid",)),
        GetFuncDesc=lambda index: SimpleNamespace(
            memid=123,
            invkind=1,
            cParamsOpt=0,
            args=(((26, (29, 19)), 1, None), (11, 1, None), ((26, 11), 2, None)),
            rettype=((26, (29, 19)), 0, None),
        ),
    )
    tlb = SimpleNamespace(
        GetTypeInfoCount=lambda: 1,
        GetTypeInfoType=lambda index: 4,
        GetDocumentation=lambda index: ("IAcad3DSolid",),
        GetTypeInfo=lambda index: info,
    )
    lib = audit.read_library(tlb, {11: "BOOL", 26: "PTR"}, {})
    sig = next(iter(lib.signatures.values()))
    assert sig.result == "PTR(IAcad3DSolid)"
    assert sig.outputs == ["Interferes"]
    assert sig.params[-1] == Parameter("Interferes", "PTR(BOOL)", "out")
    assert [sig.accepts(i) for i in range(1, 5)] == [False, True, True, False]
    optional = Signature(
        "SaveAs", "call", "VOID", (Parameter("Path", "BSTR"), Parameter("Type", "VARIANT", optional=True))
    )
    assert [optional.accepts(i) for i in range(4)] == [False, True, True, False]
    bbox = Signature(
        "GetBoundingBox",
        "call",
        "VOID",
        (Parameter("Min", "PTR(VARIANT)", "out"), Parameter("Max", "PTR(VARIANT)", "out")),
    )
    assert [bbox.accepts(i) for i in range(4)] == [True, False, True, False]


def test_bindings_aliases_and_finite_names_keep_dynamic_calls_separate(tmp_path, library):
    report = scan(
        tmp_path,
        library,
        """
        from src.cad_utils import com_get as read_prop, com_set as write_prop
        def scan(doc, name):
            entity = doc.ModelSpace.AddCircle([0,0,0], 4)
            for key, prop in (("handle", "Handle"), ("radius", "Radius")):
                read_prop(entity, prop)
            fields = {"handle": "Handle", "radius": "Radius"}
            for key, prop in fields.items():
                read_prop(entity, prop)
            write_prop(entity, "radius", 5)
            if not write_prop(entity, "Radius", 6):
                return False
            getattr(entity, name)
            return [read_prop(entity, key) for key in ("Handle", "Radius")]
    """,
    )
    reads = [s for s in report["sites"] if s["via"] == "com_get"]
    assert [s["member"] for s in reads] == ["Handle", "Radius"] * 3
    assert all(s["possible_name"] and s["status"] == "interface_match" for s in reads)
    writes = [s for s in report["sites"] if s["access"] == "write"]
    assert [s["warnings"] for s in writes] == [["unchecked_set_result"], []]
    assert [s["status"] for s in writes] == ["interface_match"] * 2
    assert select(report, None)[0]["status"] == "dynamic_member"
    assert report["summary"]["locations"] == len(report["sites"]) - 3


def test_directionless_pointer_keeps_both_polyline_signatures_for_review(tmp_path, library):
    for owner, direction in (("IAcadLWPolyline", "out"), ("IAcadPolyline", "unspecified")):
        library.add(
            owner,
            Signature(
                "GetWidth",
                "call",
                "VOID",
                (
                    Parameter("Index", "INT"),
                    Parameter("StartWidth", "PTR(R8)", "out"),
                    Parameter("EndWidth", "PTR(R8)", direction),
                ),
            ),
        )
    report = scan(
        tmp_path,
        library,
        """
        def check(ent):
            if ent.ObjectName in ("AcDbPolyline", "AcDb2dPolyline"):
                ent.GetWidth(0)
                ent.GetWidth()
                ent.GetWidth(0, 1, 2, 3)
    """,
    )
    one, none, excessive = select(report, "GetWidth")
    assert one["status"] == "ambiguous_signature" and len(one["contracts"]) == 2
    assert "unspecified_pointer_direction" in one["warnings"]
    assert none["status"] == excessive["status"] == "wrong_arity"
    public = audit.markdown_summary(report)
    assert "IAcadPolyline.GetWidth" in public and "IAcadLWPolyline.GetWidth" in public
    assert "unspecified" in public and "ambiguous_signature" in public


def test_bound_methods_and_low_level_dispatch_do_not_use_raw_idispatch_arity(tmp_path, library):
    report = scan(
        tmp_path,
        library,
        """
        def act(doc, point, args):
            ms = doc.ModelSpace
            circle = getattr(ms, "AddCircle")
            circle(point, 1)
            other = ms.AddCircle
            other(point)
            getattr(ms, "AddCircle")(point, 2)
            ms.AddCircle(*args)
            if hasattr(ms, "AddCircle"):
                oleobj = ms._oleobj_
                oleobj.GetIDsOfNames("AddCircle")
                oleobj.Invoke(1,0,4,0,point)
    """,
    )
    assert [s["status"] for s in select(report, "AddCircle")] == [
        "method_reference",
        "interface_match",
        "method_reference",
        "wrong_arity",
        "interface_match",
        "dynamic_arity",
        "interface_match",
    ]
    assert report["summary"]["bridge_calls_and_accesses"] == 3


def test_callable_recognizes_a_bound_method_without_hiding_property_misuse(tmp_path, library):
    report = scan(
        tmp_path,
        library,
        """
        def check(doc):
            ms = doc.ModelSpace
            return (callable(ms.AddCircle), bool(ms.AddCircle), callable(ms.NoSuchMethod))
    """,
    )
    assert [s["status"] for s in select(report, "AddCircle")] == ["method_reference", "wrong_access"]
    assert select(report, "NoSuchMethod")[0]["status"] == "unknown_member"


def test_objectname_guard_and_generic_dispatch_are_not_equivalent(tmp_path, library):
    report = scan(
        tmp_path,
        library,
        """
        def inspect(ent, other):
            kind = ent.ObjectName
            if kind == "AcDbLine":
                return ent.Radius
            if kind in ("AcDbLine", "AcDbCircle"):
                value = ent.Radius
            return other.Radius
    """,
    )
    assert [s["status"] for s in select(report, "Radius")] == [
        "wrong_interface",
        "partial_interface",
        "member_only",
    ]


def test_python_docstring_and_dispatch_probes_are_not_activex_calls(tmp_path, library):
    library.add("IAcadTable", Signature("Split", "call", "VOID"))
    report = scan(
        tmp_path,
        library,
        """
        import inspect
        def help_text(obj):
            doc = inspect.getdoc(obj) or ""
            return doc.split(" ", 1)
        def probe(block):
            if hasattr(block, "_oleobj_"):
                return getattr(block, "_oleobj_")
        def genuine(table):
            table.split()
    """,
    )
    assert [site["status"] for site in report["sites"]] == ["interface_match"]
    assert report["sites"][0]["scope"] == "genuine"
    assert report["summary"]["bridge_calls_and_accesses"] == 2


def test_string_guards_route_special_keys_away_from_generic_com_properties(tmp_path, library):
    report = scan(
        tmp_path,
        library,
        """
        def restore(doc, previous):
            circle = doc.ModelSpace.AddCircle([0,0,0], 10)
            keys = ("ScaleAlias", "WindowAlias", "Radius", "OptionalProbe")
            for key in keys:
                if key not in previous:
                    continue
                if key == "ScaleAlias":
                    circle.Update()
                elif "WindowAlias" == key:
                    circle.Update()
                elif getattr(circle, key) != previous[key]:
                    setattr(circle, key, previous[key])
            for prop in ("A", "B", "Handle", "Radius"):
                if prop in ("A", "B"):
                    continue
                if prop not in {"Radius"}:
                    getattr(circle, prop)
                else:
                    setattr(circle, prop, 3)
    """,
    )
    helper_sites = [(s["via"], s["member"]) for s in report["sites"] if s["via"] in ("getattr", "setattr")]
    assert helper_sites == [
        ("getattr", "OptionalProbe"),
        ("getattr", "Radius"),
        ("setattr", "OptionalProbe"),
        ("setattr", "Radius"),
        ("getattr", "Handle"),
        ("setattr", "Radius"),
    ]
    assert report["summary"]["statuses"]["unknown_member"] == 2
    assert len(select(report, "Update")) == 2


def test_dynamic_guards_and_rebound_aliases_stay_conservative(tmp_path, library):
    report = scan(
        tmp_path,
        library,
        """
        def probe(doc, external):
            circle = doc.ModelSpace.AddCircle([0,0,0], 10)
            for property_name in ("Radius", "NotSupported"):
                if property_name != external:
                    getattr(circle, property_name)
                if property_name == "NotSupported":
                    property_name = "Handle"
                getattr(circle, property_name)
            if external != "Radius":
                getattr(circle, external)
            for key in ("Alias", external):
                if key == "Alias":
                    circle.Update()
                else:
                    getattr(circle, key)
                    circle.UnregisteredMember()
    """,
    )
    assert len(select(report, "NotSupported")) == 2
    assert len(select(report, "Handle")) == 1
    assert len(select(report, None)) == 2
    assert select(report, "UnregisteredMember")[0]["status"] == "unknown_member"


def test_factory_union_is_narrowed_only_inside_a_guarded_expression(tmp_path, library):
    report = scan(
        tmp_path,
        library,
        """
        class CadMixin:
            def choose(self, ent):
                if ent.ObjectName not in ("AcDbLine", "AcDbCircle"):
                    return None
                return ent
            def read(self):
                ent = self.choose()
                kind = ent.ObjectName
                curved = kind != "AcDbLine"
                guarded = ent.Radius if curved else 0
                unguarded = ent.Radius
    """,
    )
    assert [site["status"] for site in select(report, "Radius")] == ["interface_match", "partial_interface"]


def test_property_putref_and_enum_literals(tmp_path, library):
    library.enums["AcCellMargin"] = {"Top": 1, "Left": 2, "Bottom": 4, "Right": 8}
    library.add("IAcadTable", Signature("SetMargin", "call", "VOID", (Parameter("margin", "AcCellMargin"),)))
    report = scan(
        tmp_path,
        library,
        """
        def update(table):
            for margin in (0, 1):
                table.SetMargin(margin)
            table.SetMargin(8)
    """,
    )
    assert report["enums"]["AcCellMargin"]["Right"] == 8
    assert [s["warnings"] for s in select(report, "SetMargin")] == [["enum_literal:margin=0"], []]


def test_inventory_only_never_imports_code_or_loads_com(tmp_path, monkeypatch):
    def forbidden(*args):
        pytest.fail("Registry access in source-only mode")

    monkeypatch.setattr(audit, "registered_library", forbidden)
    (tmp_path / "cad_controller.py").write_text(
        dedent("""
        import ctypes, sqlite3
        raise AssertionError("Must never import the source")
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.SetConsoleCP(65001)
        db = sqlite3.Connection("ignored.db")
        def helper(ctrl):
            return ctrl.doc.ModelSpace.AddCircle([0,0,0], 1)
    """),
        encoding="utf-8",
    )
    output = tmp_path / "report.json"
    args = ["--inventory-only", "--source-root", str(tmp_path), "--output", str(output)]
    assert audit.main(args) == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["mode"] == "inventory_only"
    assert report["summary"]["statuses"] == {"inventory_only": 2}
    assert [s["member"] for s in report["sites"]] == ["AddCircle", "ModelSpace"]
    assert not (tmp_path / "ignored.db").exists()
    assert report == audit.audit(tmp_path, None)


def test_shareable_summary_distinguishes_dynamic_names_and_zip_aliases(tmp_path, monkeypatch):
    library = Library({"progid": "AutoCAD.Application.23.1", "description": "AutoCAD sample"})
    library.add("IAcadBlockReference", Signature("XScaleFactor", "read", "R8"))
    library.add("IAcadBlockReference", Signature("YScaleFactor", "read", "R8"))
    monkeypatch.setattr(audit, "registered_library", lambda progid: library)
    source = dedent("""
        def verify(reference, names, dynamic):
            for key, expected in zip(("XScaleFactor", "YScaleFactor"), names):
                getattr(reference, key)
            getattr(reference, dynamic)
            reference.WrongName()
    """)
    path = tmp_path / "sample.py"
    path.write_bytes(source.replace("\n", "\r\n").encode())
    output = tmp_path / "reports" / "audit.json"
    markdown = output.with_suffix(".md")
    args = ["--source-root", str(tmp_path), "--output", str(output), "--markdown", str(markdown), "--strict"]
    assert audit.main(args) == 1
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["summary"]["statuses"] == {"interface_match": 2, "dynamic_member": 1, "unknown_member": 1}
    public = markdown.read_text(encoding="utf-8")
    assert str(tmp_path) not in public and "sample.py" in public
    assert "WrongName" in public and "dynamic_member" in public
    assert "--progid AutoCAD.Application.23.1" in public
    assert report["source_sha256"] in public and report["scanner_sha256"] in public
    path.write_bytes(source.encode())
    assert report["source_sha256"] == audit.audit(tmp_path, library)["source_sha256"]
    with pytest.raises(SystemExit):
        audit.main(["--output", str(output), "--markdown", str(output)])


def test_normal_returns_and_raised_exceptions_are_separate_from_static_coverage():
    from collections import Counter

    from scripts.record_autocad_dispatch import inventory

    source = {
        "source_sha256": "example",
        "sites": [
            {"access": access, "member": member}
            for access, member in (
                ("call", "AddCircle"),
                ("call", "addcircle"),
                ("call", "Item"),
                ("read", "Handle"),
                ("call", "GetWidth"),
                ("call", "LoadArx"),
            )
        ],
    }
    result = inventory(
        source,
        [
            (Counter(AddCircle=3, Handle=4), Counter(Item=1, GetWidth=1)),
            (Counter(addcircle=2, Item=6), Counter(GetWidth=1)),
        ],
    )
    assert result["distinct_source_names"] == 4
    assert result["names_with_normal_return"] == 2
    assert result["exception_only"] == ["GetWidth"]
    assert result["unobserved"] == ["LoadArx"]
    assert result["methods"] == {
        "AddCircle": {"returned": 5},
        "GetWidth": {"raised": 2},
        "Item": {"returned": 6, "raised": 1},
        "LoadArx": {},
    }


def test_dispatch_tracer_preserves_void_returns_and_does_not_capture_values():
    import sys
    from scripts.record_autocad_dispatch import observe

    if not hasattr(sys, "monitoring"):
        with pytest.raises(RuntimeError, match="3.12"), observe():
            pass
        return
    private = "data-that-must-not-be-in-the-report"
    fake = {}
    source = "def Add(value):\n    if not value: raise ValueError('record')\n"
    exec(compile(source, "<COMObject Document>", "exec"), fake)
    slots = [sys.monitoring.get_tool(i) for i in range(6)]
    with observe() as (good, bad):
        assert fake["Add"](private) is None
        with pytest.raises(ValueError):
            fake["Add"](None)
    fake["Add"](private)
    assert [sys.monitoring.get_tool(i) for i in range(6)] == slots
    assert good == {"Add": 1} and bad == {"Add": 1}
    assert private not in str((good, bad))


def test_dispatch_records_direct_source_locations_and_ignores_ambiguous_calls(tmp_path):
    import sys
    from scripts.record_autocad_dispatch import CallSites, observe

    source = {"sites": [
        {"path": "controller.py", "line": line, "column": col, "member": "Item", "access": "call"}
        for line, col in [(2, 5), (3, 5), (3, 15), (4, 5)]
    ]}
    sites = CallSites(source, tmp_path)
    if hasattr(sys, "monitoring"):
        namespace = {}
        dispatch = "def Item(v):\n    if not v: raise LookupError('no item')\n"
        exec(compile(dispatch, "<COMObject Groups>", "exec"), namespace)
        script = (
            "def read(secret):\n"
            "    Item(secret)\n"
            "    Item(1), Item(2)\n"
            "    Item(None)\n"
        )
        exec(compile(script, str(tmp_path / "controller.py"), "exec"), namespace)
        with observe(sites) as (good, bad), pytest.raises(LookupError):
            namespace["Item"](1)  # In the calling test file.
            namespace["read"]("local-only")
        assert good == {"Item": 4} and bad == {"Item": 1}
    else:
        sites.merge({
            "controller.py:2:5 Item": {"returned": 1}, "controller.py:4:5 Item": {"raised": 1},
            "controller.py:3:5 Item": {}, "controller.py:3:15 Item": {},
        })
    result = sites.report()
    assert result["total"] == 4 and result["with_normal_return"] == 1
    assert result["exception_only"] == 1 and result["unobserved"] == 2
    assert result["counts"]["controller.py:2:5 Item"] == {"returned": 1}
    assert result["counts"]["controller.py:4:5 Item"] == {"raised": 1}
    public = json.dumps(result)
    assert tmp_path.name not in public and "local-only" not in public
    combined = CallSites(source, tmp_path)
    combined.merge(json.loads(public)["counts"])
    combined.merge(result["counts"])
    assert combined.report()["counts"]["controller.py:2:5 Item"] == {"returned": 2}
    with pytest.raises(ValueError, match="sites differ"):
        combined.merge({})
    with pytest.raises(ValueError, match="counts"):
        combined.merge({**result["counts"], "controller.py:2:5 Item": {"other": 1}})


def test_method_table_keeps_indirect_exceptions_and_unobserved_sites_distinct():
    from scripts.record_autocad_dispatch import markdown

    report = {
        "source_sha256": "a" * 64,
        "distinct_source_names": 3,
        "names_with_normal_return": 1,
        "methods": {"Item": {"returned": 3}, "Move": {"raised": 1}, "SelectOnScreen": {}},
        "call_sites": {
            "total": 4,
            "with_normal_return": 1,
            "counts": {
                "cad_controller.py:1:4 Item": {"returned": 2},
                "cad_controller.py:7:12 item": {},
                "cad_controller.py:25:11 Move": {"raised": 1},
                "cad_tools/selection.py:8:12 SelectOnScreen": {},
            },
        },
    }
    table = markdown(report, "../../../src")
    assert "Item | 3 | 0 | 1/2" in table
    assert "Move | 0 | 1 | 0/1" in table
    assert table.index("SelectOnScreen | 0 | 0") < table.index("Item | 3")
    assert "cad_controller.py#L1)" not in table
    assert "](../../../src/cad_controller.py#L7)" in table
    assert "](../../../src/cad_tools/selection.py#L8)" in table
    assert "| Move | 1 | [cad_controller.py L25.11]" in table
    assert "](../../../" not in markdown(report)


def dispatch_library(progid="AutoCAD.Application"):
    return {
        "progid": progid,
        "guid": "{AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA}",
        "version": "17.1",
        "sha256": "b" * 64,
    }


@pytest.fixture
def combine_dispatch(tmp_path, monkeypatch):
    """Run the real combine CLI using two recorder-format inventories and no COM installation."""
    import sys
    from scripts import record_autocad_dispatch as recorder

    source = {
        "source_sha256": "a" * 64,
        "type_library": dispatch_library(),
        "sites": [
            {"path": "cad.py", "line": line, "column": 4, "member": member, "access": "call"}
            for line, member in enumerate(("Item", "item", "Move", "Erase"), 1)
        ],
    }
    monkeypatch.setattr(audit, "registered_library", lambda _: None)
    monkeypatch.setattr(audit, "audit", lambda *_: source)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    sites = recorder.CallSites(source, tmp_path)
    sites.counts["cad.py:1:4 Item"]["returned"] = 2
    sites.counts["cad.py:2:4 item"]["returned"] = 1
    sites.counts["cad.py:3:4 Move"]["raised"] = 1
    part = {
        "client": "capabilities",
        **recorder.inventory(source, [({"item": 4}, {"Move": 1})]),
        "call_sites": sites.report(),
    }
    part["type_library"] = dict(part["type_library"])
    first, second, output = (tmp_path / name for name in ("a.json", "b.json", "combined.json"))
    second.write_text(json.dumps({**part, "client": "workflow"}), encoding="utf-8")

    def combine(*, duplicate=None):
        first.write_text(json.dumps(part), encoding="utf-8")
        target = second
        if duplicate == "alias":
            (tmp_path / "alias").mkdir()
            target = tmp_path / "alias" / ".." / first.name
        elif duplicate == "hardlink":
            target = tmp_path / "linked.json"
            try:
                target.hardlink_to(first)
            except OSError:
                pytest.skip("This filesystem does not provide hard links.")
        monkeypatch.setattr(sys, "argv", ["record", str(output), "combine", str(first), str(target)])
        recorder.main()
        return json.loads(output.read_text(encoding="utf-8"))

    return combine, part, output


def test_dispatch_combines_distinct_files_and_keeps_indirect_returns(combine_dispatch):
    combine, part, _ = combine_dispatch
    part["methods"]["Erase"]["returned"] = 0
    part["call_sites"]["counts"]["cad.py:4:4 Erase"]["raised"] = 0
    combined = combine()
    assert combined["methods"] == {"Item": {"returned": 8}, "Move": {"raised": 2}, "Erase": {}}
    assert combined["names_with_normal_return"] == 1
    assert combined["exception_only"] == ["Move"]
    assert combined["unobserved"] == ["Erase"]
    assert combined["call_sites"]["counts"]["cad.py:1:4 Item"] == {"returned": 4}
    assert combined["call_sites"]["with_normal_return"] == 2
    assert combined["call_sites"]["exception_only"] == 1
    assert combined["call_sites"]["unobserved"] == 1


@pytest.mark.parametrize("duplicate", ["alias", "hardlink"])
def test_dispatch_rejects_two_paths_to_the_same_inventory(combine_dispatch, capsys, duplicate):
    combine, _, output = combine_dispatch
    with pytest.raises(SystemExit) as exc:
        combine(duplicate=duplicate)
    assert exc.value.code == 2 and "duplicate" in capsys.readouterr().err.lower()
    assert not output.exists()


@pytest.mark.parametrize(
    "bad",
    [{"returned": -1}, {"raised": True}, {"raised": 3.0}, {"returned": "1"}, {"success": 1}, [], None],
)
@pytest.mark.parametrize("level", ["methods", "call_sites"])
def test_dispatch_rejects_non_integer_or_unknown_counts(combine_dispatch, bad, level, capsys):
    combine, part, output = combine_dispatch
    if level == "methods":
        part["methods"]["Erase"] = bad
    else:
        part["call_sites"]["counts"]["cad.py:4:4 Erase"] = bad
    with pytest.raises(SystemExit) as exc:
        combine()
    assert exc.value.code == 2 and "counts" in capsys.readouterr().err
    assert not output.exists()


def test_dispatch_detects_contradictory_totals_before_merging_other_clients(combine_dispatch):
    combine, part, output = combine_dispatch
    # Only two normal exits cannot account for the three matched direct calls.
    # Surplus indirect returns in the second inventory must not hide this.
    part["methods"]["Item"]["returned"] = 2
    with pytest.raises(SystemExit) as exc:
        combine()
    assert exc.value.code == 2 and not output.exists()


@pytest.mark.parametrize("missing", ["methods", "call_sites"])
def test_dispatch_rejects_an_incomplete_inventory(combine_dispatch, missing):
    combine, part, output = combine_dispatch
    del part[missing]
    with pytest.raises(SystemExit) as exc:
        combine()
    assert exc.value.code == 2 and not output.exists()


def test_dispatch_combine_allows_same_library_via_versioned_alias(combine_dispatch):
    from scripts.record_autocad_dispatch import markdown

    combine, part, _ = combine_dispatch
    part["type_library"]["progid"] = "AutoCAD.Application.23.1"
    part["type_library"]["sha256"] = "B" * 64
    merged = combine()
    assert merged["type_library"] == dispatch_library()
    table = markdown(merged)
    assert all(value in table for value in dispatch_library().values())


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("guid", "{BBBBBBBB-BBBB-BBBB-BBBB-BBBBBBBBBBBB}"),
        ("version", "17.2"),
        ("sha256", "c" * 64),
        ("sha256", "broken"),
        ("sha256", None),
    ],
)
def test_dispatch_rejects_different_or_invalid_type_library(combine_dispatch, key, value, capsys):
    combine, part, output = combine_dispatch
    part["type_library"][key] = value
    with pytest.raises(SystemExit) as exc:
        combine()
    assert exc.value.code == 2 and "type library" in capsys.readouterr().err
    assert not output.exists()


def test_dispatch_rejects_an_unidentified_library_instead_of_assuming_the_local_one(combine_dispatch, capsys):
    combine, part, output = combine_dispatch
    del part["type_library"]
    with pytest.raises(SystemExit) as exc:
        combine()
    assert exc.value.code == 2 and "fingerprint" in capsys.readouterr().err
    assert not output.exists()


@pytest.mark.parametrize(
    ("argv", "env", "expected"),
    [
        ([], None, "AutoCAD.Application"),
        ([], " AutoCAD.Application.23.1 ", "AutoCAD.Application.23.1"),
        (["--progid", "AutoCAD.Application.24.3"], "AutoCAD.Application.23.1", "AutoCAD.Application.24.3"),
    ],
)
@pytest.mark.parametrize("exit_code", [0, 7])
def test_dispatch_progid_controls_both_audit_and_client_and_is_restored(
    tmp_path, monkeypatch, argv, env, expected, exit_code
):
    from contextlib import nullcontext
    import os
    import sys
    from scripts import record_autocad_dispatch as recorder

    output = tmp_path / "capture.json"
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(sys, "argv", ["record", *argv, str(output), "dimensions", "--styles"])
    if env is None:
        monkeypatch.delenv(recorder.PROGID_ENV, raising=False)
    else:
        monkeypatch.setenv(recorder.PROGID_ENV, env)
    monkeypatch.setattr(audit, "registered_library", dispatch_library)
    monkeypatch.setattr(audit, "audit", lambda _, lib: {"source_sha256": "a" * 64, "type_library": lib, "sites": []})
    monkeypatch.setattr(recorder, "observe", lambda _: nullcontext(({"Item": 1}, {})))

    def verify(_, run_name):
        assert run_name == "__main__" and sys.argv[1:] == ["--styles"]
        assert os.environ[recorder.PROGID_ENV] == expected
        raise SystemExit(exit_code)

    monkeypatch.setattr(recorder.runpy, "run_path", verify)
    if exit_code:
        with pytest.raises(SystemExit) as exc:
            recorder.main()
        assert exc.value.code == exit_code and not output.exists()
    else:
        recorder.main()
        assert json.loads(output.read_text(encoding="utf-8"))["type_library"] == dispatch_library(expected)
    assert os.getenv(recorder.PROGID_ENV) == env


def test_dispatch_uses_registered_version_order_when_neutral_alias_is_missing(monkeypatch):
    from scripts import record_autocad_dispatch as recorder
    from src.cad_controller import CADController

    attempts = []
    candidates = ["AutoCAD.Application", "AutoCAD.Application.24.3", "AutoCAD.Application.23.1"]

    def registered(progid):
        attempts.append(progid)
        if progid != candidates[-1]:
            raise FileNotFoundError
        return dispatch_library(progid)

    monkeypatch.delenv(recorder.PROGID_ENV, raising=False)
    monkeypatch.setattr(CADController, "_autocad_prog_id_candidates", staticmethod(lambda: candidates))
    monkeypatch.setattr(audit, "registered_library", registered)
    assert recorder._registered_library(None)["progid"] == candidates[-1]
    assert attempts == candidates
    attempts.clear()
    with pytest.raises(FileNotFoundError):
        recorder._registered_library("AutoCAD.Application.99.9")
    assert attempts == ["AutoCAD.Application.99.9"]
