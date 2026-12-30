"""Defensive image access tests. All files and all CAD output are synthetic."""

import base64
import builtins
from contextlib import contextmanager
import io
from io import BytesIO
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from image_fixtures import install_view_export
from src import cad_export, image_artifacts, server
from src.cad_database import CADDatabase
from src.cad_tools import advanced_tools, drawing_tools, file_tools
from src.cad_understanding import image_evidence, image_trace, view_grounding as view, vision
from src.cad_understanding.ir_builder import build_drawing_ir
from src.operation_result import OperationText, failure_message

Image = pytest.importorskip("PIL.Image")


@pytest.fixture
def folders(tmp_path, monkeypatch):
    source = tmp_path / "references"
    output = tmp_path / "exports"
    source.mkdir()
    output.mkdir()
    monkeypatch.setenv("CAD_MCP_IMAGE_INPUT_ROOTS", str(source))
    monkeypatch.setenv("CAD_MCP_IMAGE_OUTPUT_ROOTS", str(output))
    db = CADDatabase(str(tmp_path / "synthetic.db"))
    db.configure_context(workspace_root=str(tmp_path), drawing_name="synthetic.dwg")
    for module in (vision, view, image_trace):
        monkeypatch.setattr(module, "get_db", lambda database=None: db)
    return SimpleNamespace(source=source, output=output, db=db)


def png(path, color="orange", size=(240, 120)):
    Image.new("RGB", size, color).save(path)
    return path


def unexpected(*args, **kwargs):
    pytest.fail("Rejected path reached a file, renderer, database write, COM or MCP Image")


@contextmanager
def forbid_open(*paths):
    """Permit no-follow attribute checks, never opening any of these leaves."""
    blocked = set(paths)

    def guard(opener):
        def checked(path, *args, **kwargs):
            if isinstance(path, (Path, str, bytes)) and Path(os.fsdecode(path)) in blocked:
                pytest.fail("Opened an existing or untrusted file")
            return opener(path, *args, **kwargs)
        return checked

    with pytest.MonkeyPatch.context() as patch:
        for module in (builtins, io, os):
            patch.setattr(module, "open", guard(module.open))
        yield


@contextmanager
def no_image_io(*, before_dispatch=True):
    """Block work at its first boundary, including probes before lexical denial."""
    with pytest.MonkeyPatch.context() as patch:
        for module, names in (
            (view, ["_image_size", "_read_wmf_size", "_read_bmp_size", "_try_convert_wmf_to_raster",
                    "create_overlay_artifact", "_build_tile_index", "_store_snapshot"]),
            (vision, ["_pillow", "_try_convert_wmf_to_raster"]),
            (image_trace, ["_normalize"]),
            (image_artifacts.ImageFile, ["capture", "read", "_open"]),
            (image_evidence, ["register"]),
            (cad_export, ["render_metafile", "publish"]),
            (Image, ["open"]),
            (server, ["_MCPImage"]),
        ):
            for name in names:
                patch.setattr(module, name, unexpected)
        if before_dispatch:
            for module in (builtins, io, os):
                patch.setattr(module, "open", unexpected)
            patch.setattr(view, "get_db", unexpected)
            patch.setattr(image_trace, "get_db", unexpected)
            patch.setattr(cad_export, "staging_path", unexpected)
            patch.setattr(file_tools, "ctrl", SimpleNamespace(
                has_document=True, get_active_space=unexpected, zoom_extents=unexpected, export_drawing=unexpected,
            ))
            patch.setattr(advanced_tools, "ctrl", SimpleNamespace(plot_to_file=unexpected))
            patch.setattr(drawing_tools, "_prepare_drawing_layer", unexpected)
            patch.setattr(drawing_tools, "ctrl", SimpleNamespace(add_raster_image=unexpected))
            for method in ("open", "mkdir", "write_bytes", "write_text", "replace", "unlink"):
                patch.setattr(Path, method, unexpected)
        yield patch


def assert_no_images(result):
    assert isinstance(result, list)
    assert all(isinstance(block, dict) for block in result)
    assert not any(block.get("ok") for block in result)


@pytest.mark.parametrize("name", [
    "../outside.png", r"..\outside.png", "child/../../outside.png",
    r"\\remote\share\image.png", "//remote/share/abc.png", r"\\?\C:\exports\view.png",
    r"\\.\C:\exports\view.png", r"C:relative.png", r"\rooted.png",
    "file:stream.png", "aux.png", "COM1.png", "nul .png", "bad./file.png", "bad /file.png",
    "bad\x00name.png", "test.png.", "file:///tmp/test.png",
])
def test_invalid_syntax_never_probes_a_path_or_dispatches(folders, name):
    with no_image_io() as patch:
        patch.setattr(image_artifacts, "_check_components", unexpected)
        patch.setattr(Path, "stat", unexpected)
        patch.setattr(Path, "resolve", unexpected)
        assert not view.export_view_image_with_mapping(filepath=name)["ok"]
        assert_no_images(server.render_drawing_view(None, name))
        assert_no_images(server.view_image(None, name))
        assert failure_message(drawing_tools.draw_raster_image(name, 0, 0, layer="TEST"))
        assert not image_trace.prepare_image_trace(name)["ok"]


@pytest.mark.parametrize("alias", ["image.bmp. ", "view.wmf.", "picture.png::$DATA", "map.png:other"])
def test_generic_plot_cannot_bypass_image_rules_with_windows_aliases(folders, alias):
    with no_image_io() as patch:
        patch.setattr(image_artifacts, "_check_components", unexpected)
        assert failure_message(advanced_tools.plot_to_file(alias))
        with pytest.raises(image_artifacts.ImageAccessError):
            cad_export.output_path(alias)


def test_root_boundaries_are_component_based_and_directional(folders, tmp_path):
    lookalike = tmp_path / "exports-old"
    lookalike.mkdir()
    outside = png(lookalike / "document.png")
    reference = png(folders.source / "reference.png")
    output = png(folders.output / "old.png")
    with no_image_io() as patch:
        patch.setattr(image_artifacts, "_check_components", unexpected)
        for target in (outside, reference):
            assert failure_message(advanced_tools.plot_to_file(str(target)))
            with pytest.raises(image_artifacts.ImageAccessError):
                cad_export.output_path(str(target))
            assert not view.export_view_image_with_mapping(str(target))["ok"]
            assert_no_images(server.render_drawing_view(None, str(target)))
            assert failure_message(file_tools.export_view_image(str(target.with_suffix(".wmf")), True))
            assert failure_message(file_tools.export_image(str(target.with_suffix(".bmp"))))
            with pytest.raises(image_artifacts.ImageAccessError):
                cad_export.output_path(str(target.with_suffix(".wmf")), "WMF")
        for target in (outside, output):
            assert_no_images(server.view_image(None, str(target)))
            assert failure_message(drawing_tools.draw_raster_image(str(target), 1, 2))
            assert not image_trace.prepare_image_trace(str(target))["ok"]
            with pytest.raises(image_artifacts.ImageAccessError):
                view.get_current_view_context(str(target))


def test_configured_roots_replace_defaults_and_preserve_legacy_absolute_paths(folders, tmp_path, monkeypatch):
    other = tmp_path / "第二个 目录"
    other.mkdir()
    for env, default in (("CAD_MCP_IMAGE_INPUT_ROOTS", folders.source), ("CAD_MCP_IMAGE_OUTPUT_ROOTS", folders.output)):
        monkeypatch.setenv(env, os.pathsep.join(map(str, (default, other))))
    install_view_export(monkeypatch)
    source = png(other / "参考.png")
    assert server.view_image(None, str(source), 256, "reference")[1].to_image_content().type == "image"
    assert server.export_view_image_with_mapping(None, str(other / "新图.wmf"), False)["ok"]
    monkeypatch.setenv("CAD_MCP_IMAGE_INPUT_ROOTS", "relative")
    with no_image_io():
        assert_no_images(server.view_image(None, str(source)))


def test_default_directories_are_private_to_the_server_workspace(tmp_path, monkeypatch):
    # A semicolon in a Windows workspace must not become a second root.
    workspace = tmp_path / "dedicated;workspace"
    workspace.mkdir()
    monkeypatch.setenv("CAD_MCP_WORKSPACE_ROOT", str(workspace))
    monkeypatch.delenv("CAD_MCP_IMAGE_INPUT_ROOTS", raising=False)
    monkeypatch.delenv("CAD_MCP_IMAGE_OUTPUT_ROOTS", raising=False)
    assert image_artifacts.output_path("test.wmf") == workspace / "cad_visual_exports" / "test.wmf"
    assert not (workspace / "cad_visual_exports").exists()
    with pytest.raises(image_artifacts.ImageAccessError):
        image_artifacts.input_path(png(workspace / "unrelated.png"))
    inputs = workspace / "cad_image_inputs"
    inputs.mkdir()
    assert image_artifacts.input_path(png(inputs / "yes.png")) == inputs / "yes.png"


def link_directory(link, target):
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


@pytest.mark.parametrize("kind", ["parent", "root", "inside", "tiles", "trace"])
def test_directory_links_including_windows_junctions_are_rejected_before_io(folders, tmp_path, monkeypatch, kind):
    directory = tmp_path / "redirected"
    directory.mkdir()
    if kind == "tiles":
        link_directory(folders.output / "view_tiles", directory)
        with no_image_io():
            assert_no_images(server.render_drawing_view(None, "view.wmf", include_tiles=True))
    elif kind == "trace":
        link_directory(folders.output / "cad_image_traces", directory)
        source = png(folders.source / "ref.png")
        with no_image_io():
            assert not image_trace.prepare_image_trace(str(source))["ok"]
    else:
        if kind == "inside":
            directory = folders.output / "real"
            directory.mkdir()
        link = folders.output / "linked"
        link_directory(link, directory)
        root = link if kind == "root" else folders.output
        monkeypatch.setenv("CAD_MCP_IMAGE_INPUT_ROOTS", str(root))
        monkeypatch.setenv("CAD_MCP_IMAGE_OUTPUT_ROOTS", str(root))
        with no_image_io():
            assert_no_images(server.view_image(None, str(link / "missing.png")))
            assert failure_message(drawing_tools.draw_raster_image(str(link / "missing.png"), 1, 2))
            assert_no_images(server.render_drawing_view(None, str(link / "new" / "view.wmf")))
            assert failure_message(file_tools.export_view_image(str(link / "view.bmp"), True))
    assert not list(directory.iterdir())


@pytest.mark.parametrize("kind", ["hard", "symbolic", "broken"])
def test_linked_leaves_and_sidecars_never_overwrite_files(folders, tmp_path, kind):
    original = png(tmp_path / "original.png")
    old = original.read_bytes()
    for linked in (folders.source / "ref.png", folders.output / "view.png", folders.output / "mapped_mapping.json"):
        if kind == "hard":
            linked.hardlink_to(original)
        else:
            try:
                linked.symlink_to(original if kind == "symbolic" else tmp_path / "missing.png")
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    pytest.skip("Windows requires symbolic-link privilege. Junctions are tested separately.")
                raise
    with no_image_io():
        assert_no_images(server.view_image(None, "ref.png"))
        assert failure_message(drawing_tools.draw_raster_image("ref.png", 1, 2))
        assert_no_images(server.render_drawing_view(None, "view.wmf"))
        assert_no_images(server.render_drawing_view(None, "mapped.wmf"))
    assert original.read_bytes() == old


@pytest.mark.parametrize("ext", ["png", "bmp", "wmf"])
@pytest.mark.parametrize("outcome", ["offline", "error", "partial", "raises", "success_without_file", "unconfirmed"])
def test_old_target_is_never_proof_of_a_live_export(folders, monkeypatch, ext, outcome):
    target = folders.output / f"occupied.{ext}"
    if ext == "wmf":
        target.write_bytes(b"\xd7\xcd\xc6\x9a" + bytes(64))
        png(target.with_suffix(".png"))
    else:
        png(target)
    (folders.output / "occupied_mapping.json").write_text("preserve me", encoding="utf-8")
    before = {f.name: f.read_bytes() for f in folders.output.iterdir()}

    def export(name):
        path = Path(name)
        assert path.parent != target.parent and not path.exists()
        if outcome == "partial":
            path.write_bytes(b"failed producer")
            return OperationText("reported success", ok=False)
        if outcome == "unconfirmed":
            path.write_bytes(before[target.name])
            return "Unknown result"
        if outcome == "raises":
            raise Exception("synthetic COM failure")
        return OperationText("OK") if outcome == "success_without_file" else "ERROR: synthetic refusal"

    fake = Mock(side_effect=export)
    monkeypatch.setattr(file_tools, "ctrl", SimpleNamespace(has_document=outcome != "offline"))
    monkeypatch.setattr(file_tools, "export_view_image", fake)
    if outcome == "offline" and ext == "wmf":
        for method in ("_image_size", "_try_convert_wmf_to_raster", "create_overlay_artifact"):
            monkeypatch.setattr(view, method, unexpected)
        monkeypatch.setattr(image_artifacts.ImageFile, "capture", unexpected)
        monkeypatch.setattr(image_evidence, "register", unexpected)
        monkeypatch.setattr(vision, "resolve_snapshot_images", unexpected)
        with forbid_open(*folders.output.iterdir()):
            result, = server.render_drawing_view(None, str(target), include_tiles=True)
        assert result["ok"] and result["data"]["status"] == "degraded"
        snapshot = result["data"]["snapshot"]
        assert not any(t.get("clean_tile_path") or t.get("overlay_tile_path") for t in snapshot["tiles"])
        assert view.map_pixel_to_world(snapshot["snapshot_id"], 1, 1, folders.db)["ok"]
    else:
        with no_image_io(before_dispatch=False), forbid_open(*folders.output.iterdir()):
            blocks = server.render_drawing_view(None, str(target), include_tiles=True)
            assert_no_images(blocks)
            snapshot = blocks[0]["data"]["snapshot"]
            assert not snapshot["snapshot_id"]
        assert not vision.resolve_snapshot_images(None, database=folders.db)["ok"]
    assert not snapshot["visual_evidence_generated"] and not snapshot["vlm_ready"]
    assert all(not snapshot[k] for k in (
        "image_path", "clean_image_path", "overlay_image_path", "vlm_image_path", "autocad_export_path",
    ))
    assert snapshot["stages"]["cad_export"]["status"] == ("not_run" if outcome == "offline" else "failed")
    assert fake.call_count == int(outcome != "offline")
    assert {f.name: f.read_bytes() for f in folders.output.iterdir()} == before


def test_fresh_wmf_overwrites_only_on_success_and_binds_pixels_to_the_call(folders, monkeypatch):
    install_view_export(monkeypatch, (640, 480))
    target = folders.output / "part.wmf"
    target.write_bytes(b"earlier")
    png(target.with_suffix(".png"))
    blocks = server.render_drawing_view(None, str(target), which="both", include_tiles=True, tile_size=256, max_dim=320)
    snapshot = blocks[0]["data"]["snapshot"]
    assert snapshot["visual_evidence_generated"] and snapshot["overlay_vlm_ready"]
    assert Path(snapshot["clean_image_path"]) == target.with_suffix(".png")
    assert len(blocks) == 4
    assert target.read_bytes()[:4] == b"\xd7\xcd\xc6\x9a"
    for block in blocks[2:]:
        assert block.path is None
        with Image.open(BytesIO(base64.b64decode(block.to_image_content().data))) as image:
            assert image.size == (320, 240)
    assert blocks[1]["data"]["images"][0]["observed_to_global"] == [[2, 0, 0], [0, 2, 0], [0, 0, 1]]
    tile = snapshot["tiles"][-1]
    result = server.get_snapshot_image(None, snapshot["snapshot_id"], "both", 128, tile["tile_id"])
    assert len(result) == 3
    transform = result[0]["data"]["images"][1]["observed_to_global"]
    assert [transform[0][2], transform[1][2]] == tile["global_pixel_bbox"][:2]
    assert transform[0][0] == transform[1][1] == 2
    assert server.render_drawing_view(None, str(target))[0]["ok"]
    # Re-exporting to the same name invalidates the previous file identity.
    with no_image_io(before_dispatch=False):
        assert_no_images(server.get_snapshot_image(None, snapshot["snapshot_id"], "clean"))
        assert_no_images(server.get_snapshot_image(None, snapshot["snapshot_id"], "overlay", tile_id=tile["tile_id"]))


@pytest.mark.parametrize("role", ["clean", "overlay", "tile_clean", "tile_overlay"])
def test_database_paths_do_not_grant_read_permission_even_inside_root(folders, monkeypatch, role):
    install_view_export(monkeypatch, (320, 160))
    snapshot = view.export_view_image_with_mapping("mapped.wmf", include_tiles=True)["data"]["snapshot"]
    identifier = snapshot["snapshot_id"]
    other = png(folders.output / "unrelated.png")
    tile_id = None
    if role.startswith("tile_"):
        tile = snapshot["tiles"][0]
        tile_id = tile["tile_id"]
        tile[role[5:] + "_tile_path"] = str(other)
    else:
        snapshot[role + "_image_path"] = str(other)
    view._store_snapshot(folders.db, snapshot)
    with no_image_io(before_dispatch=False):
        assert_no_images(server.get_snapshot_image(None, identifier, "both", tile_id=tile_id))


def test_old_snapshot_flags_alone_cannot_authorize_a_read(folders):
    path = png(folders.output / "legacy.png")
    view._store_snapshot(folders.db, {
        "snapshot_id": "legacy", "visual_evidence_generated": True, "vlm_ready": True,
        "stages": {"cad_export": {"status": "success"}}, "image_path": str(path), "clean_image_path": str(path),
    })
    with no_image_io(before_dispatch=False):
        assert_no_images(server.get_snapshot_image(None))


def test_mcp_rechecks_after_preparation_and_never_reopens_the_path(folders, monkeypatch):
    source = png(folders.source / "reference.png")
    result = vision.view_image(str(source))
    forged = json.loads(json.dumps(result))
    with no_image_io(before_dispatch=False):
        assert not server._vision_image_blocks(forged)
    old = source.read_bytes()
    block, = server._vision_image_blocks(result)
    png(folders.source / "replacement.png", "blue").replace(source)
    with no_image_io(before_dispatch=False):
        assert not server._vision_image_blocks(result)
        assert base64.b64decode(block.to_image_content().data) == old
    result = vision.view_image(str(source), max_dim=64)
    result["data"]["vision"]["image_path"] = str(source)
    with no_image_io(before_dispatch=False):
        assert not server._vision_image_blocks(result)


def test_authorized_input_does_not_grant_sibling_writes(folders, monkeypatch):
    install_view_export(monkeypatch)
    source = folders.source / "reference.wmf"
    source.write_bytes(b"\xd7\xcd\xc6\x9a" + bytes(40))
    sibling = png(source.with_suffix(".png"))
    before = sibling.read_bytes()
    result, block = server.view_image(None, "reference.wmf", 320, "WMF")
    assert block.to_image_content().mime_type == "image/png"
    assert Path(result["data"]["vision"]["image_path"]).is_relative_to(folders.output)
    assert sibling.read_bytes() == before
    assert set(folders.source.iterdir()) == {source, sibling}
    monkeypatch.setattr(view, "_convert_wmf_to_png", lambda path: path.with_suffix(".png"))
    assert len(server.view_image(None, str(source))) == 1
    assert sibling.read_bytes() == before


def test_trace_index_cannot_redirect_to_an_unrelated_crop(folders, monkeypatch):
    source = png(folders.source / "ref.png")
    trace = image_trace.prepare_image_trace(str(source))["data"]
    assert len(server.get_trace_source_image(None, trace["image_id"], tile_id="T001")) == 2
    index = Path(trace["tile_index_path"])
    payload = json.loads(index.read_text(encoding="utf-8"))
    payload["tiles"][0]["image_path"] = str(png(folders.output / "unregistered.png"))
    index.write_text(json.dumps(payload), encoding="utf-8")
    with no_image_io(before_dispatch=False):
        assert_no_images(server.get_trace_source_image(None, trace["image_id"], tile_id="T001"))
    monkeypatch.setenv("CAD_MCP_IMAGE_INPUT_ROOTS", str(folders.output))
    with no_image_io(before_dispatch=False):
        assert_no_images(server.get_trace_source_image(None, trace["image_id"], role="source"))
        assert_no_images(server.get_trace_source_image(None, trace["image_id"], role="normalized"))


def test_renderer_cannot_supply_an_existing_png_on_conversion_failure(folders, monkeypatch):
    install_view_export(monkeypatch, convert=False)
    old = png(folders.output / "view.png")
    overlay = png(folders.output / "view_overlay.png")
    original = (old.read_bytes(), overlay.read_bytes())
    monkeypatch.setattr(image_evidence, "register", unexpected)
    monkeypatch.setattr(server, "_MCPImage", unexpected)
    with forbid_open(old, overlay):
        result, = server.render_drawing_view(None, "view.wmf", include_tiles=True)
        snapshot = result["data"]["snapshot"]
        assert snapshot["stages"]["cad_export"]["status"] == "success"
        assert snapshot["stages"]["rasterization"]["status"] == "failed"
        assert not snapshot["clean_image_path"] and not snapshot["visual_evidence_generated"]
        assert_no_images(server.get_snapshot_image(None, snapshot["snapshot_id"]))
    assert (old.read_bytes(), overlay.read_bytes()) == original


def test_staged_link_from_a_producer_is_rejected_before_any_read(folders, tmp_path, monkeypatch):
    other = png(tmp_path / "other.png")
    target = png(folders.output / "view.png")
    before = target.read_bytes()

    def linked_output(name):
        Path(name).hardlink_to(other)
        return OperationText("OK")

    monkeypatch.setattr(file_tools, "ctrl", SimpleNamespace(has_document=True))
    monkeypatch.setattr(file_tools, "export_view_image", linked_output)
    with no_image_io(before_dispatch=False), forbid_open(other, target):
        assert_no_images(server.render_drawing_view(None, str(target)))
    assert target.read_bytes() == before
    assert set(folders.output.iterdir()) == {target}


def test_junction_substitution_after_preparation_is_rejected_again(folders, tmp_path, monkeypatch):
    install_view_export(monkeypatch)
    enclosing = folders.output / "sub"
    destination = enclosing / "view.png"
    snapshot = view.export_view_image_with_mapping(str(destination), include_overlay=False)["data"]["snapshot"]
    result = vision.resolve_snapshot_images(snapshot["snapshot_id"], which="clean")
    assert result["ok"]
    former = tmp_path / "former"
    former.mkdir()
    for leaf in enclosing.iterdir():
        leaf.replace(former / leaf.name)
    enclosing.rmdir()
    link_directory(enclosing, former)
    with no_image_io(before_dispatch=False), forbid_open(destination, former / destination.name):
        assert_no_images(server.get_snapshot_image(None, snapshot["snapshot_id"], "clean"))
        assert not server._vision_image_blocks(result)


@pytest.mark.parametrize("replacement", ["native", "clean", "overlay"])
def test_tile_requires_the_original_parent_images(folders, monkeypatch, replacement):
    install_view_export(monkeypatch, (300, 200))
    snapshot = view.export_view_image_with_mapping("sheet.wmf", include_tiles=True)["data"]["snapshot"]
    role = {"native": "autocad_export_path", "clean": "clean_image_path", "overlay": "overlay_image_path"}
    parent = Path(snapshot[role[replacement]])
    parent.write_bytes(b"synthetic replacement")
    with no_image_io(before_dispatch=False):
        assert_no_images(server.get_snapshot_image(None, snapshot["snapshot_id"], "overlay", tile_id="T001"))


def test_modified_tile_transform_cannot_be_attached_to_a_real_tile(folders, monkeypatch):
    install_view_export(monkeypatch)
    snapshot = view.export_view_image_with_mapping("sheet.wmf", include_tiles=True)["data"]["snapshot"]
    snapshot["tiles"][0]["local_to_global"][0][2] += 7
    view._store_snapshot(folders.db, snapshot)
    with no_image_io(before_dispatch=False):
        assert_no_images(server.get_snapshot_image(None, snapshot["snapshot_id"], tile_id="T001"))


def test_in_place_change_with_preserved_size_and_timestamp_never_reaches_decoder(folders, monkeypatch):
    install_view_export(monkeypatch)
    snapshot = view.export_view_image_with_mapping("view.png")["data"]["snapshot"]
    source = Path(snapshot["clean_image_path"])
    before = source.stat()
    content = bytearray(source.read_bytes())
    content[-1] ^= 1
    source.write_bytes(content)
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    monkeypatch.setattr(Image, "open", unexpected)
    monkeypatch.setattr(server, "_MCPImage", unexpected)
    assert_no_images(server.get_snapshot_image(None, snapshot["snapshot_id"], "clean"))


def test_final_mcp_policy_checks_entire_set_before_creating_any_block(folders, monkeypatch):
    install_view_export(monkeypatch)
    snapshot = view.export_view_image_with_mapping("view.png")["data"]["snapshot"]
    result = vision.resolve_snapshot_images(snapshot["snapshot_id"], which="both")
    first, second = result["data"]["images"]
    assert first["embeddable"] and second["embeddable"]
    second.content = bytes(len(second.content))
    with no_image_io(before_dispatch=False):
        assert not server._vision_image_blocks(result)
        assert not result["ok"]


def test_disabled_input_root_and_missing_pillow_fail_closed(folders, monkeypatch):
    source = png(folders.source / "reference.png")
    monkeypatch.setenv("CAD_MCP_IMAGE_INPUT_ROOTS", "")
    with no_image_io():
        assert_no_images(server.view_image(None, str(source)))
    monkeypatch.setenv("CAD_MCP_IMAGE_INPUT_ROOTS", str(folders.source))
    monkeypatch.setattr(vision, "_pillow", lambda: None)
    assert len(server.view_image(None, str(source))) == 2
    bad = folders.source / "invalid.png"
    bad.write_bytes(b"not an image")
    assert_no_images(server.view_image(None, str(bad)))
    monkeypatch.setattr(vision, "MAX_EMBED_BYTES", 10)
    monkeypatch.setattr(image_artifacts.ImageFile, "read", unexpected)
    result, = server.view_image(None, str(source))
    assert not result["data"]["vision"]["embeddable"]


@pytest.mark.parametrize("cause", ["expired", "different_thread", "replaced", "forged"])
def test_historical_metadata_retains_coordinates_without_image_access(folders, tmp_path, monkeypatch, cause):
    install_view_export(monkeypatch, (320, 240))
    snapshot = view.export_view_image_with_mapping("metadata.wmf", include_tiles=True)["data"]["snapshot"]
    identifier = snapshot["snapshot_id"]

    def read_view():
        return build_drawing_ir(database=folders.db, sections=["views"])["sections"]["views"]["items"][0]

    assert read_view()["vlm_ready"]
    assert view.get_visible_entities_in_view(identifier)["data"]["tiles"][0].get("clean_tile_path")
    if cause == "expired":
        monkeypatch.setattr(image_evidence, "_recent", {})
    elif cause == "different_thread":
        folders.db.configure_context(workspace_root=str(tmp_path), drawing_name="synthetic.dwg", thread_id="another")
        view._store_snapshot(folders.db, snapshot)
    elif cause == "replaced":
        Path(snapshot["clean_image_path"]).write_bytes(b"synthetic replacement")
    else:
        snapshot["tiles"][0]["clean_tile_path"] = str(tmp_path / "untrusted.png")
        view._store_snapshot(folders.db, snapshot)
    with no_image_io(before_dispatch=False):
        assert_no_images(server.get_snapshot_image(None, identifier, tile_id="T001"))
        archived = read_view()
        assert archived["world_to_pixel"] == snapshot["world_to_pixel"]
        assert not archived["vlm_ready"] and not archived["visual_evidence_generated"]
        assert not archived["image_path"] and not archived["overlay_image_path"]
        assert not archived["stages"]["rasterization"]["path"]
        tiles = view.get_visible_entities_in_view(identifier)["data"]["tiles"]
        assert tiles == archived["tiles"]
        assert tiles[0]["global_pixel_bbox"] == snapshot["tiles"][0]["global_pixel_bbox"]
        assert all("clean_tile_path" not in t and "overlay_tile_path" not in t for t in tiles)


def test_corrupt_overlay_blocks_a_combined_response_even_with_identical_metadata(folders, monkeypatch):
    install_view_export(monkeypatch, (320, 240))
    snapshot = view.export_view_image_with_mapping("pair.wmf")["data"]["snapshot"]
    path = Path(snapshot["overlay_image_path"])
    before = path.stat()
    path.write_bytes(bytes(before.st_size))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    monkeypatch.setattr(server, "_MCPImage", unexpected)
    assert_no_images(server.get_snapshot_image(None, snapshot["snapshot_id"], "both"))
