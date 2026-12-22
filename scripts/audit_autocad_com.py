"""Inventory AutoCAD ActiveX calls in Python source without starting or attaching to CAD.

    python scripts/audit_autocad_com.py --progid AutoCAD.Application.23.1 --output audit.json --markdown audit.md
    python scripts/audit_autocad_com.py --inventory-only --output sites.json
    python scripts/audit_autocad_com.py --contracts tests/fixtures/activex-23.1.json

Only imports pythoncom to read the registered type library. No Dispatch,
GetActiveObject, makepy, registry writes, or imports of the code under audit.
An interface match is static evidence, not an execution test. A member-only
match does not establish the runtime class of a handle or a VARIANT.
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path


# IDispatch plumbing on a pywin32 _oleobj_ uses a different Python call shape.
DISPATCH = {"QueryInterface", "AddRef", "Release", "GetTypeInfoCount", "GetTypeInfo", "GetIDsOfNames", "Invoke"}
# These belong to pywin32's dynamic proxy, code generator and ITypeInfo.
# Do not exempt same-named accesses on entities or other receivers.
SCAN_BRIDGES = {
    "client.CDispatch", "build.LazyDispatchItem", "lazy[0].GetTypeAttr",
    "generated.CLSIDToClass", "generated.CLSIDToClass.HasClass",
}
INVOKES = {1: "call", 2: "read", 4: "write", 8: "write"}
HELPERS = {
    "getattr": "read",
    "hasattr": "probe",
    "setattr": "write",
    "com_get": "read",
    "com_set": "write",
    "_set_com_property": "write",
    "_set_pdf_layout_value": "write",
}
MISMATCHES = {"unknown_member", "wrong_interface", "wrong_access", "wrong_arity", "partial_interface"}


@dataclass(frozen=True)
class Parameter:
    name: str
    type: str
    mode: str = "in"
    optional: bool = False


@dataclass(frozen=True)
class Signature:
    name: str
    access: str
    result: str
    params: tuple[Parameter, ...] = ()
    variadic: bool = False

    @property
    def outputs(self) -> list[str]:
        return [p.name for p in self.params if p.mode in {"out", "inout"}]

    @property
    def inputs(self) -> list[Parameter]:
        return [p for p in self.params if p.mode != "out"]

    def accepts(self, count: int, *, allow_unspecified_out: bool = False) -> bool:
        # Generated wrappers omit pure-out arguments. Late binding can instead
        # require explicit byrefs. Partial omission is not considered proof.
        for params in (self.inputs, self.params):
            required = sum(not p.optional and not (allow_unspecified_out and p.mode == "unspecified") for p in params)
            if required <= count and (self.variadic or count <= len(params)):
                return True
        return False


class Library:
    """Group inherited IDispatch signatures once, retain all declaring interfaces."""

    def __init__(self, metadata: dict | None = None):
        self.metadata = metadata or {}
        self.members: dict[str, list[str]] = defaultdict(list)
        self.signatures: dict[str, Signature] = {}
        self.interfaces: dict[str, set[str]] = defaultdict(set)
        self.enums: dict[str, dict[str, int]] = {}

    def add(self, interface: str, sig: Signature) -> None:
        ids = self.members[sig.name.casefold()]
        key = next((key for key in ids if self.signatures[key] == sig), None)
        if key is None:
            key = f"{sig.name}#{len(ids) + 1}"
            self.signatures[key] = sig
            ids.append(key)
        self.interfaces[key].add(interface)

    def candidates(self, name: str, owners: set[str]) -> list[str]:
        return [key for key in self.members.get(name.casefold(), ()) if not owners or owners & self.interfaces[key]]

    def contracts(self, keys: set[str]) -> dict:
        return {k: {**asdict(self.signatures[k]), "interfaces": sorted(self.interfaces[k])} for k in sorted(keys)}


def portable_contracts(report: dict) -> str:
    """Persist only the signatures and enums in use, one signature per line for review."""
    if not report["type_library"]:
        raise ValueError("A type library is required to record contracts.")
    sections = ['  "version": 1']
    for field in ("type_library", "enums", "contracts"):
        entries = [
            f"    {json.dumps(key)}: {json.dumps(value, ensure_ascii=False, sort_keys=True)}"
            for key, value in sorted(report[field].items())
        ]
        sections.append(f'  "{field}": ' + "{\n" + ",\n".join(entries) + "\n  }")
    return "{\n" + ",\n".join(sections) + "\n}\n"


def load_contracts(path: Path) -> Library:
    """Reconstruct the audited subset without importing pythoncom or touching the registry."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("version") != 1:
        raise ValueError("Unsupported ActiveX contract format.")
    library = Library(data["type_library"])
    library.enums = data["enums"]
    for key, entry in data["contracts"].items():
        params = tuple(Parameter(**p) for p in entry["params"])
        sig = Signature(entry["name"], entry["access"], entry["result"], params, entry["variadic"])
        library.members[sig.name.casefold()].append(key)
        library.interfaces[key].update(entry["interfaces"])
        library.signatures[key] = sig
    # Preserve the original overload order even for Item#10 and later.
    for ids in library.members.values():
        ids.sort(key=lambda key: int(key.rsplit("#", 1)[1]))
    return library


def read_library(tlb, vt_names: dict[int, str], metadata: dict) -> Library:
    """Decode pywin32 ITypeInfo descriptors, including pointers and out parameters."""
    lib = Library(metadata)
    for i in range(tlb.GetTypeInfoCount()):
        kind = tlb.GetTypeInfoType(i)
        if kind not in (0, 4):  # TKIND_ENUM, TKIND_DISPATCH
            continue
        interface = tlb.GetDocumentation(i)[0]
        ti = tlb.GetTypeInfo(i)
        attrs = ti.GetTypeAttr()
        if kind == 0:
            values = [ti.GetVarDesc(j) for j in range(attrs.cVars)]
            lib.enums[interface] = {ti.GetNames(v.memid)[0]: v.value for v in values}
            continue

        def typename(t, info=ti):
            if isinstance(t, tuple):
                tag, child = t
                if tag == 29:  # VT_USERDEFINED, scoped to this ITypeInfo
                    return info.GetRefTypeInfo(child).GetDocumentation(-1)[0]
                return f"{vt_names.get(tag, tag)}({typename(child)})"
            return vt_names.get(t, str(t))

        for j in range(attrs.cFuncs):
            fd = ti.GetFuncDesc(j)
            names = ti.GetNames(fd.memid)
            if names[0] in DISPATCH:
                continue
            params = []
            for k, (arg_type, flags, _) in enumerate(fd.args):
                mode = {0: "in", 1: "in", 2: "out", 3: "inout"}[flags & 3]
                # In the AutoCAD 23 library IAcadPolyline.GetWidth.EndWidth
                # is a pointer with no direction flags. Its LW equivalent is
                # explicitly out. Do not assume both wrappers omit this input.
                if flags & 3 == 0 and isinstance(arg_type, tuple) and arg_type[0] == 26:
                    mode = "unspecified"
                name = names[k + 1] if k + 1 < len(names) else "value"
                optional = bool(flags & (16 | 32)) or k >= len(fd.args) - fd.cParamsOpt
                params.append(Parameter(name, typename(arg_type), mode, optional))
            lib.add(
                interface,
                Signature(names[0], INVOKES[fd.invkind], typename(fd.rettype[0]), tuple(params), fd.cParamsOpt == -1),
            )
    return lib


def registered_library(progid: str) -> Library:
    import winreg
    import pythoncom

    def value(key):
        return winreg.QueryValue(winreg.HKEY_CLASSES_ROOT, key)

    clsid = value(progid + r"\CLSID")
    guid = value(rf"CLSID\{clsid}\TypeLib")
    base = rf"TypeLib\{guid}"
    # The application version in its ProgID is not the TypeLib version.
    with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, base) as key:
        versions = [winreg.EnumKey(key, i) for i in range(winreg.QueryInfoKey(key)[0])]
    major, minor = max(tuple(int(x, 16) for x in v.split(".")) for v in versions if "." in v)
    tlb = pythoncom.LoadRegTypeLib(guid, major, minor, 0)
    metadata = {
        "progid": progid,
        "clsid": clsid,
        "guid": guid,
        "version": f"{major:x}.{minor:x}",
        "description": tlb.GetDocumentation(-1)[1],
    }
    for platform in ("win64", "win32"):
        try:
            path = Path(value(rf"{base}\{major:x}.{minor:x}\0\{platform}"))
            metadata["file"] = path.name
            metadata["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
            break
        except OSError:
            continue
    vt_names = {v: k[3:] for k, v in vars(pythoncom).items() if k.startswith("VT_")}
    return read_library(tlb, vt_names, metadata)


# Anchors are source conventions, not guaranteed runtime types. Unknown receivers
# keep the weaker member-only status even when the signature is unique.
ROOTS = {
    "acad": "IAcadApplication",
    "doc": "IAcadDocument",
    "document": "IAcadDocument",
    "model_space": "IAcadModelSpace",
    "paper_space": "IAcadPaperSpace",
    "layout": "IAcadLayout",
    "table": "IAcadTable",
    "hatch": "IAcadHatch",
    "ss": "IAcadSelectionSet",
    "selection_set": "IAcadSelectionSet",
    "layer": "IAcadLayer",
    "reference": "IAcadBlockReference",
    "minsert_ref": "IAcadMInsertBlock",
    "block": "IAcadBlock",
    "ent": "IAcadEntity",
    "entity": "IAcadEntity",
    "typed_ent": "IAcadEntity",
    "mleader": "IAcadMLeader",
    "true_color": "IAcadAcCmColor",
    "hatch_obj": "IAcadHatch",
    "ucs": "IAcadUCS",
}
WRAPPERS = {
    "_get_3dsolid": "IAcad3DSolid",
    "_get_dim_style": "IAcadDimStyle",
    "_create_ac_cm_color": "IAcadAcCmColor",
    "GetActiveObject": "IAcadApplication",
    "_get_entity": "IAcadEntity",
    "create_selection_set": "IAcadSelectionSet",
}
BASE_TYPES = {"IAcadObject", "IAcadEntity", "IAcadDimension"}
DB_NAMES = {
    "AcDbPolyline": "IAcadLWPolyline",
    "AcDb2dPolyline": "IAcadPolyline",
    "AcDb3dPolyline": "IAcad3DPolyline",
    "AcDb3dSolid": "IAcad3DSolid",
    "AcDbViewport": "IAcadPViewport",
    "AcDbRotatedDimension": "IAcadDimRotated",
    "AcDbAlignedDimension": "IAcadDimAligned",
    "AcDb2LineAngularDimension": "IAcadDimAngular",
    "AcDb3PointAngularDimension": "IAcadDim3PointAngular",
    "AcDbDiametricDimension": "IAcadDimDiametric",
    "AcDbOrdinateDimension": "IAcadDimOrdinate",
    "AcDbRadialDimension": "IAcadDimRadial",
    "AcDbRadialDimensionLarge": "IAcadDimRadialLarge",
    "AcDbArcDimension": "IAcadDimArcLength",
    "AcDbViewTableRecord": "IAcadView",
    "AcDbViewportTableRecord": "IAcadViewport",
    "AcDbAttribute": "IAcadAttributeReference",
    "AcDbAttributeDefinition": "IAcadAttribute",
    "AcDbDwfReference": "IAcadDwfUnderlay",
    "AcDbPdfReference": "IAcadUnderlay",
    "AcDbDgnReference": "IAcadUnderlay",
}


def leaf(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def literal(node):
    if isinstance(node, ast.Constant):
        return node.value
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.USub)
        and isinstance(literal(node.operand), (float, int))
    ):
        return -literal(node.operand)
    return None


def string_options(node, bindings: dict, column: int | None = None, depth: int = 0) -> set[str]:
    """Resolve finite alternatives in tuple loops, property maps and append lists."""
    if depth > 8:
        return set()

    def collect(nodes, index=None):
        return set().union(*(string_options(item, bindings, index, depth + 1) for item in nodes))

    if isinstance(node, ast.Name):
        return collect(bindings.get(node.id, []), column)
    if isinstance(node, ast.IfExp):
        return collect((node.body, node.orelse), column)
    if isinstance(node, ast.Subscript):
        return collect([node.value], column)
    if isinstance(node, ast.Call) and leaf(node.func) == "zip" and column is not None and column < len(node.args):
        return collect([node.args[column]])
    if (
        isinstance(node, ast.Call)
        and leaf(node.func) in {"items", "values", "get"}
        and isinstance(node.func, ast.Attribute)
    ):
        return collect([node.func.value], column)
    if isinstance(node, ast.Dict):
        return collect(node.keys if column == 0 else node.values)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        if (
            column is not None
            and isinstance(node, ast.Tuple)
            and column < len(node.elts)
            and not all(isinstance(item, (ast.Tuple, ast.List)) for item in node.elts)
        ):
            return collect([node.elts[column]])
        return collect(node.elts, column)
    name = literal(node)
    return {name} if isinstance(name, str) and name.isidentifier() else set()


def check_access(lib, name, owners, access, args):
    if not name:
        return "dynamic_member", []
    if lib is None:
        return "inventory_only", []
    all_ids = lib.candidates(name, set())
    if not all_ids:
        return "unknown_member", []
    ids = lib.candidates(name, owners)
    if not ids and owners and owners <= BASE_TYPES:
        owners = set()
        ids = all_ids
    if not ids:
        return "wrong_interface", all_ids
    selected = [k for k in ids if access == "probe" or lib.signatures[k].access == access]
    if not selected:
        return "wrong_access", ids
    if access != "probe":
        if args is None:
            return "dynamic_arity", selected
        matches = [k for k in selected if lib.signatures[k].accepts(len(args))]
        if not matches or owners - set().union(*(lib.interfaces[k] for k in matches)):
            # A pointer with no direction flag can behave as an output in
            # pywin32. Keep the ambiguity distinct from a proven arity error.
            possible = [k for k in selected if lib.signatures[k].accepts(len(args), allow_unspecified_out=True)]
            if possible and not owners - set().union(*(lib.interfaces[k] for k in possible)):
                return "ambiguous_signature", possible
        if not matches:
            return "wrong_arity", selected
        selected = matches
    if owners - set().union(*(lib.interfaces[k] for k in selected)):
        # Include the rejected overload too, so a reader can see why one of
        # the possible receiver classes did not support this call.
        return "partial_interface", ids
    return ("interface_match" if owners else "member_only"), selected


def call_args(call):
    if any(isinstance(arg, ast.Starred) for arg in call.args) or any(kw.arg is None for kw in call.keywords):
        return None
    return [*call.args, *(kw.value for kw in call.keywords)]


def call_warnings(lib, ids, args, parent, access, bindings):
    if lib is None or not ids:
        return []
    sigs = [lib.signatures[k] for k in ids if lib.signatures[k].access == access]
    if not sigs:
        return []
    warnings = []
    if access == "call":
        if any(sig.outputs for sig in sigs):
            warnings.append("out_parameters")
        if any(p.mode == "unspecified" for sig in sigs for p in sig.params):
            warnings.append("unspecified_pointer_direction")
        if all(sig.result == "VOID" and not sig.outputs for sig in sigs) and not isinstance(
            parent, (ast.Expr, ast.Lambda)
        ):
            warnings.append("void_result_used")
    if args is not None and len(sigs) == 1:
        sig = sigs[0]
        params = sig.inputs if len(args) == len(sig.inputs) else sig.params
        for arg, param in zip(args, params):
            if param.type in lib.enums:
                candidates = bindings.get(arg.id, ()) if isinstance(arg, ast.Name) else [arg]
                for candidate in candidates:
                    value = literal(candidate)
                    if isinstance(value, int) and value not in lib.enums[param.type].values():
                        warnings.append(f"enum_literal:{param.name}={value}")
    return warnings


class Scanner(ast.NodeVisitor):
    """A single source-order pass per module, with local alias tracking."""

    def __init__(self, path, tree, library, wrappers):
        self.path, self.lib, self.wrappers = path, library, wrappers
        self.sites, self.bridges = [], []
        self.parent = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
        self.modules, self.aliases = set(), {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.modules.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    self.aliases[alias.asname or alias.name] = alias.name
                    self.modules.add(alias.asname or alias.name)
        self.scope = []
        self.types, self.bindings, self.bound = {}, defaultdict(list), {}
        self.visit(tree)

    def visit_ClassDef(self, node):
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_FunctionDef(self, node):
        state = self.types, self.bindings, self.bound
        self.types, self.bindings, self.bound = {}, defaultdict(list), {}
        self.scope.append(node.name)
        if node.name == "_dim_style_info":
            self.types["style"] = {"IAcadDimStyle"}
        elif node.name == "_pviewport_properties":
            self.types["ent"] = {"IAcadPViewport"}
        elif node.name == "_view_properties":
            self.types["view"] = {"IAcadView", "IAcadViewport"}
        self.generic_visit(node)
        self.scope.pop()
        self.types, self.bindings, self.bound = state

    visit_AsyncFunctionDef = visit_FunctionDef

    def helper(self, call):
        name = leaf(call.func)
        return self.aliases.get(name, name)

    def result_types(self, owner, member):
        if not self.lib or not owner:
            return set()
        types = set()
        for key in self.lib.candidates(member, owner):
            result = self.lib.signatures[key].result.removeprefix("PTR(").removesuffix(")")
            if result.startswith("IAcad"):
                types.add(result)
        return types

    def infer(self, node):
        if isinstance(node, ast.Name):
            if self.bindings.get(node.id):
                expr = self.bindings[node.id][-1]
                # Names such as "doc" also occur in Python documentation helpers.
                # An explicit string binding takes precedence over a name hint.
                value = expr.values[0] if isinstance(expr, ast.BoolOp) else expr
                if isinstance(literal(value), str) or (
                    isinstance(value, ast.Call) and leaf(value.func) in {"str", "getdoc"}
                ):
                    return set()
                if isinstance(expr, ast.Call) and leaf(expr.func) == "Dispatch" and expr.args:
                    return self.types.get(leaf(expr.args[0]), set())
            return self.types.get(node.id) or ({ROOTS[node.id]} if node.id in ROOTS else set())
        if isinstance(node, ast.Attribute):
            if node.attr in {"doc", "document", "acad"}:
                return {ROOTS[node.attr]}
            return self.result_types(self.infer(node.value), node.attr)
        if isinstance(node, ast.Call):
            func = self.helper(node)
            if func == "_get_3dsolid" and any(kw.arg == "allow_region" and literal(kw.value) for kw in node.keywords):
                # Volume on a solid and Area on a region are mutually exclusive.
                return set()
            if func in self.wrappers:
                result = self.wrappers[func]
                return {result} if isinstance(result, str) else set(result)
            if func in {"getattr", "com_get"} and len(node.args) > 1 and isinstance(literal(node.args[1]), str):
                return self.result_types(self.infer(node.args[0]), literal(node.args[1]))
            if isinstance(node.func, ast.Attribute):
                return self.infer(node.func)
        return set()

    def visit_Return(self, node):
        # Export controller factory results to cad_tools without importing it.
        if len(self.scope) >= 2 and self.scope[-2].endswith(("Controller", "Mixin")):
            types = self.infer(node.value)
            if types and self.scope[-1] not in WRAPPERS:
                self.wrappers.setdefault(self.scope[-1], set()).update(types)
        self.generic_visit(node)

    def visit_Assign(self, node):
        self.generic_visit(node)
        for target in node.targets:
            if not isinstance(target, ast.Name):
                continue
            name = target.id
            self.bindings[name].append(node.value)
            self.types[name] = self.infer(node.value)
            self.bound.pop(name, None)
            value = node.value
            if isinstance(value, ast.Call) and leaf(value.func) == "WinDLL":
                self.modules.add(name)
            elif isinstance(value, ast.Attribute) and value.attr[:1].isupper():
                self.bound[name] = value.value, ast.Constant(value.attr)
            elif isinstance(value, ast.Call) and len(value.args) > 1:
                if self.helper(value) == "com_get" or (
                    self.helper(value) == "getattr" and self.is_cad_helper(value.args[0], literal(value.args[1]))
                ):
                    self.bound[name] = value.args[:2]

    def visit_AnnAssign(self, node):
        self.generic_visit(node)
        if isinstance(node.target, ast.Name) and node.value:
            self.bindings[node.target.id].append(node.value)
            self.types[node.target.id] = self.infer(node.value)

    def bind_loop(self, node):
        targets = node.target.elts if isinstance(node.target, ast.Tuple) else [node.target]
        for column, target in enumerate(targets):
            if isinstance(target, ast.Name):
                options = string_options(node.iter, self.bindings, column if len(targets) > 1 else None)
                self.bindings[target.id] = [ast.Constant(s) for s in sorted(options)]
                if isinstance(node.iter, (ast.Tuple, ast.List)) and len(targets) == 1:
                    self.bindings[target.id].extend(e for e in node.iter.elts if isinstance(literal(e), int))
                self.types[target.id] = self.result_types(self.infer(node.iter), "Item")
                if isinstance(node.iter, ast.Call) and leaf(node.iter.func) == "GetAttributes":
                    self.types[target.id] = {"IAcadAttributeReference"}

    def visit_For(self, node):
        self.visit(node.iter)
        self.bind_loop(node)
        for child in node.body + node.orelse:
            self.visit(child)

    def visit_ListComp(self, node):
        state = self.types, self.bindings
        self.types, self.bindings = self.types.copy(), self.bindings.copy()
        for generator in node.generators:
            self.visit(generator.iter)
            self.bind_loop(generator)
            for condition in generator.ifs:
                self.visit(condition)
        if isinstance(node, ast.DictComp):
            self.visit(node.key)
            self.visit(node.value)
        else:
            self.visit(node.elt)
        self.types, self.bindings = state

    visit_GeneratorExp = visit_SetComp = visit_DictComp = visit_ListComp

    def object_name_test(self, test):
        """Narrow an explicit ObjectName check, including local property aliases."""
        if isinstance(test, ast.Name) and self.bindings.get(test.id):
            test = self.bindings[test.id][-1]
        if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):
            # 'if obj is None or obj.ObjectName != ...: return'
            test = test.values[-1]
            if not isinstance(test, ast.Compare) or not isinstance(test.ops[0], ast.NotEq):
                return None
        if not isinstance(test, ast.Compare) or len(test.ops) != 1:
            return None
        if not isinstance(test.ops[0], (ast.Eq, ast.In, ast.NotEq, ast.NotIn)):
            return None
        names = string_options(test.comparators[0], self.bindings)
        if not names or not all(n.startswith("AcDb") for n in names):
            return None
        expr = test.left
        if isinstance(expr, ast.Name) and self.bindings.get(expr.id):
            expr = self.bindings[expr.id][-1]
        for sub in ast.walk(expr):
            if isinstance(sub, ast.Attribute) and sub.attr == "ObjectName":
                receiver = sub.value
            elif isinstance(sub, ast.Call) and len(sub.args) >= 2 and literal(sub.args[1]) == "ObjectName":
                receiver = sub.args[0]
            else:
                continue
            if isinstance(receiver, ast.Name):
                classes = {DB_NAMES.get(name, "IAcad" + name[4:]) for name in names}
                return receiver.id, classes, isinstance(test.ops[0], (ast.Eq, ast.In))
        return None

    def string_branches(self, node):
        """Partition a finite set of property names across if/elif/else branches."""
        test = node.test
        if not isinstance(test, ast.Compare) or len(test.ops) != 1:
            return None
        op, left, right = test.ops[0], test.left, test.comparators[0]
        if isinstance(op, (ast.Eq, ast.NotEq)):
            if isinstance(right, ast.Name):
                left, right = right, left
            values = [literal(right)]
        elif isinstance(op, (ast.In, ast.NotIn)) and isinstance(right, (ast.List, ast.Tuple, ast.Set)):
            values = [literal(item) for item in right.elts]
        else:
            return None
        if not isinstance(left, ast.Name) or not values or not all(isinstance(v, str) for v in values):
            return None
        name = left.id
        bound = self.bindings.get(name)
        if not bound or not all(isinstance(literal(v), str) for v in bound):
            return None
        # Reassignment or an unresolved comparison invalidates a static partition.
        if any(isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Store) for n in ast.walk(node)):
            return None
        positive = isinstance(op, (ast.Eq, ast.In))
        yes, no = [], []
        for value in bound:
            (yes if (literal(value) in values) == positive else no).append(value)
        return name, yes, no

    def visit_If(self, node):
        narrowed = self.object_name_test(node.test)
        if not narrowed:
            self.visit(node.test)
            before = self.types.copy()
            split = self.string_branches(node)
            if split:
                name, yes, no = split
                original = self.bindings[name]
                self.bindings[name] = yes
            # A loop can mix literals with caller-supplied values. Narrow the
            # helper's candidate names, but still inventory both bodies.
            for child in node.body:
                self.visit(child)
            exits = isinstance(node.body[-1], (ast.Return, ast.Raise, ast.Continue))
            if exits:
                self.types = before
            if split:
                self.bindings[name] = no
            for child in node.orelse:
                self.visit(child)
            if split and not exits:
                self.bindings[name] = original
            return
        self.visit(node.test)
        name, classes, positive = narrowed
        before = self.types.get(name, set())
        remaining = before - classes if not before & BASE_TYPES else before
        true_types, false_types = (classes, remaining) if positive else (remaining, classes)
        for branch, types in ((node.body, true_types), (node.orelse, false_types)):
            self.types[name] = types
            for stmt in branch:
                self.visit(stmt)
        self.types[name] = false_types if isinstance(node.body[-1], (ast.Return, ast.Raise, ast.Continue)) else before

    def visit_IfExp(self, node):
        narrowed = self.object_name_test(node.test)
        if not narrowed:
            self.generic_visit(node)
            return
        self.visit(node.test)
        name, classes, positive = narrowed
        before = self.types.get(name, set())
        remaining = before - classes if not before & BASE_TYPES else before
        self.types[name] = classes if positive else remaining
        self.visit(node.body)
        self.types[name] = remaining if positive else classes
        self.visit(node.orelse)
        self.types[name] = before

    def visit_BoolOp(self, node):
        # A short-circuit test narrows only operands that are actually reached.
        before = self.types.copy()
        for operand in node.values:
            self.visit(operand)
            narrowed = self.object_name_test(operand)
            if narrowed:
                name, classes, positive = narrowed
                if positive == isinstance(node.op, ast.And):
                    self.types[name] = classes
                elif name in self.types:
                    self.types[name] = self.types[name] - classes
        self.types = before

    def location(self, node):
        return {
            "path": self.path,
            "line": node.lineno,
            "column": node.col_offset + 1,
            "end_line": node.end_lineno,
            "end_column": node.end_col_offset,
            "scope": ".".join(self.scope) or "<module>",
        }

    def record(self, node, owner, member, access, args, via, *, possible=False):
        owner_text = ast.unparse(owner)
        if owner_text.split(".")[0] in self.modules:
            return
        owners = self.infer(owner)
        parent = self.parent.get(node)
        status, ids = check_access(self.lib, member, owners, access, args)
        warnings = call_warnings(self.lib, ids, args, parent, access, self.bindings)
        if via in {"com_set", "_set_com_property"} and isinstance(parent, ast.Expr):
            warnings.append("unchecked_set_result")
        if (
            access == "read"
            and (
                isinstance(parent, (ast.Assign, ast.AnnAssign))
                or (
                    isinstance(parent, ast.Call)
                    and isinstance(parent.func, ast.Name)
                    and parent.func.id == "callable"
                    and parent.args == [node]
                    and not parent.keywords
                )
            )
            and status == "wrong_access"
            and all(self.lib.signatures[k].access == "call" for k in ids)
        ):
            status = "method_reference"
        self.sites.append(
            {
                **self.location(node),
                "receiver": owner_text,
                "interfaces": sorted(owners),
                "member": member,
                "access": access,
                "via": via,
                "possible_name": possible,
                "argument_count": None if args is None else len(args),
                "status": status,
                "contracts": ids,
                "warnings": warnings,
            }
        )

    def visit_Attribute(self, node):
        name, parent = node.attr, self.parent.get(node)
        is_call = isinstance(parent, ast.Call) and parent.func is node
        root = ast.unparse(node.value).split(".")[0]
        proxy_metadata = (
            self.path == "scan_dispatch.py"
            and self.scope == ["PageDispatch", "prepare"]
            and ast.unparse(node) in SCAN_BRIDGES
        )
        if proxy_metadata or name in DISPATCH or name == "_oleobj_" or (is_call and root in {"win32com", "pythoncom"}):
            self.bridges.append({**self.location(node), "operation": ast.unparse(node)})
        elif root not in self.modules and (
            name[0].isupper()
            or name in {"color", "fontFile"}
            or (self.lib is not None and name.casefold() in self.lib.members and self.infer(node.value))
        ):
            # Omit Python class constants, retaining AutoCAD abbreviations.
            if not name.isupper() or name in {"URL", "HWND", "UCS"} or self.infer(node.value):
                if is_call:
                    self.record(parent, node.value, name, "call", call_args(parent), "direct")
                elif isinstance(node.ctx, ast.Store):
                    self.record(node, node.value, name, "write", [getattr(parent, "value", None)], "direct")
                else:
                    self.record(node, node.value, name, "read", [], "direct")
        self.generic_visit(node)

    def visit_Call(self, node):
        func = self.helper(node)
        if func == "append" and isinstance(node.func, ast.Attribute) and node.args:
            self.bindings[leaf(node.func.value)].append(node.args[0])
        bound = isinstance(node.func, ast.Name) and node.func.id in self.bound
        if bound or (func in HELPERS and len(node.args) >= 2):
            owner, key = self.bound[node.func.id] if bound else node.args[:2]
            member = literal(key)
            names = string_options(key, self.bindings)
            parent = self.parent.get(node)
            site = node
            if bound:
                access, args, via = "call", call_args(node), "bound_method"
            elif isinstance(parent, ast.Call) and parent.func is node:
                access, args, via = "call", call_args(parent), func
                site = parent
            else:
                access, via = HELPERS[func], func
                args = node.args[2:3] if access == "write" else []
            if func not in {"getattr", "setattr", "hasattr"} or self.is_cad_helper(owner, member):
                for name in sorted(names) or [None]:
                    if name == "_oleobj_" or name in DISPATCH:
                        self.bridges.append({**self.location(node), "operation": ast.unparse(node)})
                        continue
                    self.record(site, owner, name, access, args, via, possible=not isinstance(member, str))
        self.generic_visit(node)

    def is_cad_helper(self, owner, name):
        if isinstance(name, str):
            return name[:1].isupper() or name in {"color", "fontFile", "handle"} or bool(self.infer(owner))
        return (
            bool(self.infer(owner))
            or leaf(owner) in {"si", "obj", "entity", "ent"}
            or self.path.endswith("cad_controller.py")
        )


def audit(source_root: Path, library: Library | None) -> dict:
    files = sorted(source_root.rglob("*.py"), key=lambda p: (p.name != "cad_controller.py", p.as_posix()))
    if not files:
        raise ValueError(f"No Python sources under {source_root}")
    sites, bridges, wrappers, digest = [], [], dict(WRAPPERS), hashlib.sha256()
    for path in files:
        relative = path.relative_to(source_root).as_posix()
        content = path.read_bytes().replace(b"\r\n", b"\n")
        digest.update(relative.encode() + b"\0" + hashlib.sha256(content).digest())
        scanner = Scanner(relative, ast.parse(content, filename=relative), library, wrappers)
        sites.extend(scanner.sites)
        bridges.extend(scanner.bridges)
    sites.sort(key=lambda s: (s["path"], s["line"], s["column"], s["member"] or ""))
    ids = {k for site in sites for k in site["contracts"]}
    statuses = Counter(site["status"] for site in sites)
    calls = [s for s in sites if s["access"] == "call"]
    locations = {(s["path"], s["line"], s["column"], s["end_line"], s["end_column"]) for s in sites}
    return {
        "mode": "static_typelib" if library is not None else "inventory_only",
        "source_sha256": digest.hexdigest(),
        "scanner_sha256": hashlib.sha256(Path(__file__).read_bytes().replace(b"\r\n", b"\n")).hexdigest(),
        "type_library": library.metadata if library is not None else None,
        "summary": {
            "files_scanned": len(files),
            "files_with_sites": len({s["path"] for s in sites}),
            "scopes_with_sites": len({(s["path"], s["scope"]) for s in sites}),
            "locations": len(locations),
            "candidate_accesses": len(sites),
            "distinct_names": len({s["member"].casefold() for s in sites if s["member"]}),
            "distinct_methods": len({s["member"].casefold() for s in calls if s["member"]}),
            "method_statuses": dict(Counter(s["status"] for s in calls)),
            "bridge_calls_and_accesses": len(bridges),
            "accesses": dict(Counter(s["access"] for s in sites)),
            "statuses": dict(statuses),
            "mismatches": sum(statuses[k] for k in MISMATCHES),
            "warnings": dict(Counter(w for s in sites for w in s["warnings"])),
        },
        "contracts": library.contracts(ids) if library is not None else {},
        "enums": {
            name: library.enums[name]
            for name in sorted(
                {p.type for k in ids for p in library.signatures[k].params}
                | {library.signatures[k].result for k in ids}
                | {"AcRowType", "AcPatternType"}  # SetTextHeight and AddHatch declare these as INT.
            )
            if name in library.enums
        }
        if library is not None
        else {},
        "sites": sites,
        "bridges": bridges,
    }


STATUS_NOTES = {
    "interface_match": "Member, access and argument count fit the inferred receiver.",
    "member_only": "Member exists. The exact receiver class requires runtime evidence.",
    "method_reference": "Method reference assigned to a variable or checked with callable().",
    "dynamic_arity": "Argument unpacking prevents a static count.",
    "ambiguous_signature": "The count depends on how pywin32 handles an unflagged pointer.",
    "dynamic_member": "The property or method name is supplied at runtime.",
    "partial_interface": "Only some inferred receiver types support the access.",
    "unknown_member": "The registered library has no such member. Includes optional probes.",
    "wrong_interface": "The inferred receiver lacks this member.",
    "wrong_access": "The requested read, write or call is unsupported.",
    "wrong_arity": "The argument count falls outside the declared signature.",
    "inventory_only": "Source discovery only. The registered library was not loaded.",
}


def markdown_summary(report: dict) -> str:
    """Summarize review items using source-relative paths and no registry paths or source expressions."""
    summary = report["summary"]
    lib = report["type_library"] or {}
    accesses = summary["accesses"]
    lines = [
        "# AutoCAD ActiveX static audit",
        "",
        "This source scan never starts AutoCAD. A match cannot confirm a DWG result, "
        "a handle's runtime class, VARIANT contents or a successful write.",
        "",
        f"Scanned {summary['files_scanned']} Python files. Found {summary['locations']} source locations "
        f"and {summary['candidate_accesses']} candidate accesses after expanding property aliases. "
        f"These include {accesses.get('call', 0)} calls to {summary['distinct_methods']} distinct method names. "
        f"Another {summary['bridge_calls_and_accesses']} Python COM bridge operations are listed separately in JSON.",
        "",
        "| Classification | Calls | All accesses | Interpretation |",
        "| --- | ---: | ---: | --- |",
    ]
    for key, note in STATUS_NOTES.items():
        if total := summary["statuses"].get(key):
            lines.append(f"| `{key}` | {summary['method_statuses'].get(key, 0)} | {total} | {note} |")
    if summary["warnings"]:
        lines.extend(["", "## Additional checks", ""])
        for key, count in sorted(summary["warnings"].items()):
            lines.append(f"- `{key}` appears at {count} candidate accesses.")
    pointers = []
    for sig in report["contracts"].values():
        if sig["access"] != "call":
            continue
        params = [p for p in sig["params"] if p["mode"] != "in"]
        if params:
            outputs = ", ".join(f"`{p['name']}` ({p['mode']})" for p in params)
            interfaces = sig["interfaces"]
            owner = f"{interfaces[0]}." if len(interfaces) == 1 else ""
            pointers.append(f"| `{owner}{sig['name']}` | `{sig['result']}` | {outputs} |")
    if pointers:
        lines.extend(
            [
                "",
                "## Output parameters",
                "",
                "Generated pywin32 wrappers can return output values alongside the native return value. "
                "Late-bound calls may need explicit by-reference arguments. An unspecified direction requires a runtime check.",
                "",
                "| Method | Native return | Other parameters to verify |",
                "| --- | --- | --- |",
                *pointers,
            ]
        )
    groups = defaultdict(lambda: defaultdict(set))
    for site in report["sites"]:
        status = site["status"]
        if status not in MISMATCHES | {"dynamic_arity", "dynamic_member", "ambiguous_signature"}:
            continue
        key = (status, site["path"], site["scope"])
        groups[key]["lines"].add(site["line"])
        groups[key]["names"].add(site["member"] or site["via"])
    if groups:
        lines.extend(
            [
                "",
                "## Unresolved names, argument counts and interface mismatches",
                "",
                "Line numbers are relative to each source file under the scanned root. "
                "The JSON includes receiver candidates, per-site signatures and output parameters.",
                "",
                "| Classification | Source | Scope | Members or access helpers |",
                "| --- | --- | --- | --- |",
            ]
        )
        for (status, path, scope), data in sorted(groups.items()):
            rows = ", ".join(str(n) for n in sorted(data["lines"]))
            members = ", ".join(f"`{n}`" for n in sorted(data["names"]))
            lines.append(f"| `{status}` | `{path}` ({rows}) | `{scope}` | {members} |")
    lines.extend(
        [
            "",
            "## Reproduction",
            "",
            "Use the same project revision and the indicated registered library for a type check. "
            "Both source fingerprints use LF line endings.",
            "",
            f"- Source SHA-256 `{report['source_sha256']}`",
            f"- Scanner SHA-256 `{report['scanner_sha256']}`",
        ]
    )
    for field in ("progid", "description", "guid", "version", "file", "sha256"):
        if field in lib:
            lines.append(f"- Type library {field} `{lib[field]}`")
    mode = f"--progid {lib['progid']}" if lib.get("progid") else "--inventory-only"
    if report["mode"] == "recorded_contracts":
        mode = "--contracts contracts.json"
        lines.extend(["", "This check used a recorded subset. Use the same snapshot as contracts.json."])
    lines.extend(
        [
            "",
            "```console",
            f"python scripts/audit_autocad_com.py {mode} --output audit.json --markdown audit.md",
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=Path(__file__).resolve().parents[1] / "src")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--progid", default="AutoCAD.Application.23.1", help="Registered AutoCAD application ProgID")
    source.add_argument("--inventory-only", action="store_true", help="Collect call sites without Windows or AutoCAD")
    source.add_argument("--contracts", type=Path, help="Check recorded signatures without a local AutoCAD installation")
    parser.add_argument("--save-contracts", type=Path, help="Record the registered signatures used by this source tree")
    parser.add_argument("--output", type=Path, help="Write source locations and contracts to a UTF-8 JSON file")
    parser.add_argument("--markdown", type=Path, help="Write a shareable Markdown summary with unresolved sites")
    parser.add_argument("--strict", action="store_true", help="Exit 1 on static mismatches including optional probes")
    args = parser.parse_args(argv)
    if args.inventory_only and args.strict:
        parser.error("--strict needs a registered type library")
    if args.save_contracts and (args.inventory_only or args.contracts):
        parser.error("--save-contracts needs a registered type library")
    paths = [p.resolve() for p in (args.output, args.markdown, args.contracts, args.save_contracts) if p]
    if len(set(paths)) != len(paths):
        parser.error("Choose separate paths for the JSON, Markdown and contract files.")
    try:
        if args.contracts:
            library = load_contracts(args.contracts)
        else:
            library = None if args.inventory_only else registered_library(args.progid)
        report = audit(args.source_root, library)
        if args.contracts:
            report["mode"] = "recorded_contracts"
        if args.save_contracts:
            args.save_contracts.parent.mkdir(exist_ok=True, parents=True)
            args.save_contracts.write_text(portable_contracts(report), encoding="utf-8", newline="\n")
        for output in (args.output, args.markdown):
            if output is not None:
                output.parent.mkdir(exist_ok=True, parents=True)
                content = (
                    markdown_summary(report)
                    if output == args.markdown
                    else json.dumps(report, indent=2, ensure_ascii=False) + "\n"
                )
                output.write_text(content, encoding="utf-8")
    except (ImportError, OSError, ValueError) as exc:
        parser.error(f"{exc}. For source discovery only, use --inventory-only.")
    print(json.dumps(report["summary"], indent=2))
    return int(args.strict and report["summary"]["mismatches"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())
