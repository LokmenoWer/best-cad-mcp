"""Reuse only type-library metadata while reading one page of AutoCAD entities.

pywin32 builds a fresh property map and compiles method wrappers for every
late-bound proxy. On the checked interfaces those descriptors are constant.
Entity values, bound methods, COM references and missing fields never belong
in the page cache. Editing and single-object readback use normal dispatch.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from types import FunctionType


# Interface IDs from acax23enu.tlb, not the class IDs of the entities. An
# object enabler that happens to return the same ObjectName is insufficient.
_INTERFACES = {
    "AcDbArc": "{315B1140-15A4-4C5A-A5EB-9B48D3F215DD}",
    "AcDbCircle": "{55FAC7C1-D956-4DCE-A889-543A6DC545AE}",
    "AcDbLine": "{168E880E-F8D0-4C61-9DFE-65D03908B69B}",
    "AcDbMText": "{652D59B8-C0C3-4BAB-B210-C7E6EB343970}",
    "AcDbPolyline": "{A530D58E-6EA3-49D3-B3BB-163755C57DAC}",
    "AcDbText": "{71EE3AA8-3997-4474-A916-CAAAC7275301}",
}
_FIELDS = frozenset(
    {
        "Handle",
        "Layer",
        "Lineweight",
        "Color",
        "Linetype",
        "StartPoint",
        "EndPoint",
        "Length",
        "Center",
        "Normal",
        "Radius",
        "StartAngle",
        "EndAngle",
        "TextString",
        "Closed",
        "Elevation",
        "Coordinates",
    }
)
_METHODS = frozenset({"GetBoundingBox", "GetBulge"})


class PageDispatch:
    """Optional fast path for the audited dynamic proxy layout, local to a single scan."""

    try:
        supported = version("pywin32") == "312"
    except PackageNotFoundError:
        supported = False

    def __init__(self, client, constants):
        self.client = client
        self.constants = constants
        self._maps: dict[str, tuple[dict, dict]] = {}
        self.hits = 0

    def prepare(self, entity, kind):
        """Return a page-local proxy and key, or (original, None) for regular Dispatch."""
        if not self.supported or not isinstance(kind, str) or kind not in _INTERFACES:
            return entity, None
        client = self.client
        try:
            if type(entity) is not client.CDispatch:
                return entity, None
            data = vars(entity)
            lazy, rep = data.get("_lazydata_"), data.get("_olerepr_")
            build = client.dynamic.build
            if type(rep) is not build.LazyDispatchItem or not lazy or len(lazy) != 2:
                return entity, None
            attr = lazy[0].GetTypeAttr()
            iid = str(attr[0])
            if iid != _INTERFACES[kind] or attr[5] != self.constants.TKIND_DISPATCH:
                return entity, None
            generated = client.gencache
            if iid in generated.clsidToTypelib or generated.CLSIDToClass.HasClass(iid):
                return entity, None
            if iid not in self._maps:
                return entity, iid
            props, methods = self._maps[iid]
            # Never share the mutable maps. Each proxy invokes only this entity's IDispatch.
            fresh = build.LazyDispatchItem(attr, None)
            fresh.propMapGet.update(props)
            proxy = client.CDispatch(data["_oleobj_"], fresh, data["_username_"], lazydata=lazy)
            vars(proxy)["_builtMethods_"].update(methods)
            self.hits += 1
            return proxy, iid
        except Exception:
            # Missing or incompatible type information cannot block a normal read.
            return entity, None

    def remember(self, key, entity):
        """Keep typed, parameterless getters and unbound read methods from a complete row."""
        if key is None or key in self._maps:
            return
        c = self.constants
        try:
            data = vars(entity)
            rep = data["_olerepr_"]
            props, methods = {}, {}
            for name, entry in rep.propMapGet.items():
                desc = entry.desc
                if (
                    name in _FIELDS
                    and desc is not None
                    and entry.names[0] == name
                    and desc.desckind == c.DESCKIND_FUNCDESC
                    and desc.funckind == c.FUNC_DISPATCH
                    and desc.invkind == c.INVOKE_PROPERTYGET
                    and not desc.args
                ):
                    props[name] = entry
            for name, fn in data["_builtMethods_"].items():
                if name not in _METHODS or not isinstance(fn, FunctionType):
                    continue
                entry = rep.mapFuncs.get(name)
                desc = entry.desc if entry else None
                if (
                    desc is not None
                    and entry.names[0] == name
                    and desc.desckind == c.DESCKIND_FUNCDESC
                    and desc.funckind == c.FUNC_DISPATCH
                    and desc.invkind == c.INVOKE_FUNC
                    and not fn.__closure__
                    and fn.__name__ == name
                    and fn.__code__.co_varnames[:1] == ("self",)
                ):
                    methods[name] = fn
            self._maps[key] = props, methods
        except Exception:
            # A descriptor mismatch only disables reuse. The entity has already been read.
            return
