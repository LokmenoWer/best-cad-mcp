"""Exercise only the proxy metadata boundary. No pywin32 installation or AutoCAD needed."""

from types import MethodType, SimpleNamespace

import pytest

from src.scan_dispatch import PageDispatch, _INTERFACES


class Lazy:
    def __init__(self, *args):
        self.propMapGet = {}
        self.mapFuncs = {}


class Dynamic:
    def __init__(self, native, representation, name, lazydata):
        self._oleobj_ = native
        self._olerepr_ = representation
        self._username_ = name
        self._lazydata_ = lazydata
        self._builtMethods_ = {}
        self._mapCachedItems_ = {}

    def __getattr__(self, name):
        if name in self._builtMethods_:
            return MethodType(self._builtMethods_[name], self)
        if name in self._olerepr_.propMapGet:
            return self._oleobj_[name]
        raise AttributeError(name)


def GetBulge(self, index):
    return self._oleobj_["bulges"][index]


def entry(name, mode="get", args=()):
    return SimpleNamespace(
        names=[name],
        desc=SimpleNamespace(desckind="desc", funckind="func", invkind=mode, args=args),
    )


def entity(kind="AcDbPolyline", cls=Dynamic):
    attr = [_INTERFACES[kind], None, None, None, None, "dispatch"]
    lazy = (SimpleNamespace(GetTypeAttr=lambda: attr), object())
    return cls({"Handle": "A", "bulges": [0, 1]}, Lazy(), "poly", lazy)


@pytest.fixture
def page(monkeypatch):
    monkeypatch.setattr(PageDispatch, "supported", True)
    client = SimpleNamespace(
        CDispatch=Dynamic,
        dynamic=SimpleNamespace(build=SimpleNamespace(LazyDispatchItem=Lazy)),
        gencache=SimpleNamespace(clsidToTypelib={}, CLSIDToClass=SimpleNamespace(HasClass=lambda _: False)),
    )
    constants = SimpleNamespace(
        TKIND_DISPATCH="dispatch",
        DESCKIND_FUNCDESC="desc",
        FUNC_DISPATCH="func",
        INVOKE_PROPERTYGET="get",
        INVOKE_FUNC="call",
    )
    return PageDispatch(client, constants)


def prime(page):
    obj = entity()
    obj._olerepr_.propMapGet.update(
        Handle=entry("Handle"),
        TextString=entry("TextString", "put"),
        Layer=entry("Layer", args=(1,)),
        Extension=entry("Extension"),
        Color=entry("TrueColor"),
        Linetype=SimpleNamespace(desc=None),
    )
    obj._olerepr_.mapFuncs.update(GetBulge=entry("GetBulge", "call"), Delete=entry("Delete", "call"))
    obj._builtMethods_.update(GetBulge=GetBulge, Delete=lambda self: None, GetBoundingBox=MethodType(GetBulge, obj))
    obj._mapCachedItems_["Handle"] = "wrong"
    original, key = page.prepare(obj, "AcDbPolyline")
    assert key and original is obj
    page.remember(key, original)
    return key, obj


def test_metadata_is_rebound_without_transferring_identity_values_or_writable_methods(page):
    key, original = prime(page)
    second = entity()
    second._oleobj_.update(Handle="B", bulges=[-0.5, -1.0])
    bound, other = page.prepare(second, "AcDbPolyline")
    assert other == key and page.hits == 1
    assert bound._lazydata_ is second._lazydata_
    assert bound._oleobj_ is second._oleobj_
    assert bound._mapCachedItems_ == {}
    assert set(bound._olerepr_.propMapGet) == {"Handle"}
    assert set(bound._builtMethods_) == {"GetBulge"}
    assert (bound.Handle, bound.GetBulge(1)) == ("B", -1)
    second._oleobj_["bulges"][1] = 0.75
    assert bound.GetBulge(1) == 0.75
    assert (original.Handle, original.GetBulge(1)) == ("A", 1)
    assert not second._builtMethods_ and not second._olerepr_.propMapGet
    bound._builtMethods_.clear()
    bound._olerepr_.propMapGet.clear()
    next_proxy, _ = page.prepare(second, "AcDbPolyline")
    assert (next_proxy.Handle, next_proxy.GetBulge(0)) == ("B", -0.5)
    fresh_page = PageDispatch(page.client, page.constants)
    assert fresh_page.prepare(second, "AcDbPolyline") == (second, key)
    assert not fresh_page.hits
    line = entity("AcDbLine")
    assert page.prepare(line, "AcDbLine") == (line, _INTERFACES["AcDbLine"])


@pytest.mark.parametrize(
    "case",
    [
        "disabled",
        "unknown",
        "subclass",
        "untyped",
        "non_dispatch",
        "wrong_iid",
        "makepy",
        "generated",
        "busy",
        "missing",
        "unhashable",
        "custom",
    ],
)
def test_unverified_proxy_uses_the_normal_dispatch_path(page, case):
    key, _ = prime(page)
    kind = "AcDbPolyline"
    obj = entity()
    if case == "disabled":
        page.supported = False
    elif case == "unknown":
        kind = "AcDbProxyEntity"
    elif case == "subclass":
        obj = entity(cls=type("Derived", (Dynamic,), {}))
    elif case == "untyped":
        obj._lazydata_ = None
    elif case == "non_dispatch":
        obj._lazydata_[0].GetTypeAttr()[5] = "interface"
    elif case == "wrong_iid":
        obj._lazydata_[0].GetTypeAttr()[0] = _INTERFACES["AcDbLine"]
    elif case == "makepy":
        page.client.gencache.clsidToTypelib[key] = object()
    elif case == "generated":
        page.client.gencache.CLSIDToClass.HasClass = lambda _: True
    elif case == "busy":

        def busy():
            raise RuntimeError("temporarily busy")

        obj._lazydata_[0].GetTypeAttr = busy
    elif case == "missing":
        del obj._oleobj_
    elif case == "unhashable":
        kind = []
    elif case == "custom":
        obj._olerepr_ = object()
    assert page.prepare(obj, kind) == (obj, None)
    assert page.hits == 0


def test_incompatible_metadata_does_not_hide_a_read_or_poison_the_next_row(page):
    obj = entity()
    obj._olerepr_.propMapGet["Handle"] = object()
    _, key = page.prepare(obj, "AcDbPolyline")
    page.remember(key, obj)
    second = entity()
    assert page.prepare(second, "AcDbPolyline") == (second, key)
    assert not page.hits
