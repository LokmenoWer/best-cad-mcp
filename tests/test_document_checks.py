"""The live document probes must remain safe with no connection to AutoCAD."""

import asyncio
import struct

import pytest

from scripts import check_document as probes


class Session:
    def __init__(self, folder):
        self.folder = folder
        self.active = self.path = folder / "check.dwg"
        self.calls = []
        self.replies = []
        self.groups = {name: {key: 8} for name, (key, _) in probes.PREFERENCE_KEYS.items()}
        self.groups["files"]["support_path"] = "local profile path"
        self.values = {path: self.groups[name][key] for name, (key, path) in probes.PREFERENCE_KEYS.items()}
        self.values["Profiles.ActiveProfile"] = "private profile"
        self.values["Output.UseLastPlotSettings"] = True
        self.cursor_reads = 0
        self.drift = False

    async def invoke(self, tool, *, expect_error=False, **kwargs):
        self.calls.append((tool, kwargs))
        if tool.startswith("get_preferences_"):
            value = self.groups[tool.removeprefix("get_preferences_")]
        elif tool == "get_preference":
            path = kwargs["pref_path"]
            if expect_error:
                assert path == "Display.MissingPropertyForMCP"
                return "Unknown preference"
            if path == "Display.CursorSize":
                self.cursor_reads += 1
                if self.drift and self.cursor_reads == 2:
                    self.values[path] = 17
            value = f"{path} = {self.values[path]}"
        elif tool == "set_preference":
            path = kwargs["pref_path"]
            assert path == "Display.CursorSize" and kwargs["value"] == str(self.values[path])
            value = "OK"
        elif tool == "save_drawing":
            value = "OK"
        else:
            raise AssertionError(f"Unexpected tool {tool}")
        self.replies.append({"tool": tool, "reply": str(value)})
        return value

    async def circle(self, *_):
        return "A"

    async def finish(self):
        self.active = None

    async def new(self, name):
        self.active = self.path = self.folder / f"{name}.dwg"


def test_all_preferences_are_read_and_only_the_identical_cursor_value_is_passed(tmp_path):
    session = Session(tmp_path)
    asyncio.run(probes.document_preferences(session))
    writes = [params for name, params in session.calls if name.startswith("set_")]
    assert writes == [{"pref_path": "Display.CursorSize", "value": "8"}]
    assert session.cursor_reads == 3
    assert "private profile" not in str(session.replies)
    assert "local profile path" not in str(session.replies)
    reads = {args["pref_path"].split(".")[0] for call, args in session.calls if call == "get_preference"}
    assert reads == {"Display", "Drafting", "Files", "OpenSave", "Output", "Profiles", "Selection", "System", "User"}


@pytest.mark.parametrize("value", [False, 0, 101, "8", 8.5])
def test_unknown_or_unsafe_cursor_never_enters_writer(tmp_path, value):
    session = Session(tmp_path)
    session.groups["display"]["cursor_size"] = session.values["Display.CursorSize"] = value
    with pytest.raises(RuntimeError, match="No write attempted"):
        asyncio.run(probes.document_preferences(session))
    assert not any(tool.startswith("set_") for tool, _ in session.calls)


def test_cursor_drift_between_reads_never_attempts_a_write(tmp_path):
    session = Session(tmp_path)
    session.drift = True
    with pytest.raises(RuntimeError, match="Cursor size changed"):
        asyncio.run(probes.document_preferences(session))
    assert not any(tool.startswith("set_") for tool, _ in session.calls)


@pytest.mark.parametrize("case", list(probes.CASES.values()))
def test_every_case_refuses_an_unowned_active_document_before_its_first_call(tmp_path, case):
    session = Session(tmp_path)
    session.active = tmp_path.parent / "preexisting.dwg"
    with pytest.raises(RuntimeError, match="owned by this probe"):
        asyncio.run(case(session))
    assert session.calls == [] and not list(tmp_path.iterdir())


def test_raster_fixture_never_overwrites_existing_data(tmp_path):
    session = Session(tmp_path)
    existing = tmp_path / "native-probe.bmp"
    existing.write_bytes(b"existing data")
    with pytest.raises(FileExistsError):
        asyncio.run(probes.document_dependencies(session))
    assert existing.read_bytes() == b"existing data"


def test_bmp_fixture_has_a_padded_bitmap_and_correct_offsets():
    payload = probes._bmp_fixture()
    signature, size, _, _, offset = struct.unpack_from("<2sIHHI", payload)
    _, width, height, planes, bits, compression, data_size = struct.unpack_from("<IiiHHII", payload, 14)
    assert signature == b"BM" and size == len(payload)
    assert planes == 1 and bits == 24 and compression == 0
    assert offset == 54 and data_size == len(payload) - offset
    assert ((width * 3 + 3) // 4) * 4 * height == data_size
