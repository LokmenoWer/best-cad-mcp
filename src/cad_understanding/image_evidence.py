"""Short-lived, scoped image receipts. SQLite stores metadata, not read grants."""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
from threading import Lock
from typing import Any

from src.image_artifacts import ImageAccessError, ImageFile


_lock = Lock()
_recent: OrderedDict[tuple, tuple[dict[str, ImageFile], str | None]] = OrderedDict()
_MAX_RECEIPTS = 256
_SNAPSHOT_PATHS = (
    "image_path", "autocad_export_path", "clean_image_path", "vlm_image_path",
    "overlay_image_path", "context_json_path", "overlay_items_path", "tile_index_path",
)


def snapshot_key(snapshot: dict[str, Any]) -> str:
    """Bind the persisted image names, roles and coordinates to the same export."""
    manifest = {key: snapshot.get(key) for key in (
        "snapshot_id", "visual_evidence_generated", "vlm_ready", "overlay_vlm_ready", "stages",
        *_SNAPSHOT_PATHS, "export_message", "image", "tiles", "world_to_pixel", "pixel_to_world",
    )}
    encoded = json.dumps(manifest, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _key(scope: dict[str, Any], kind: str, identifier: str) -> tuple:
    return (kind, identifier, *(scope[field] for field in (
        "workspace_id", "drawing_id", "conversation_id", "thread_id",
    )))


def register(scope: dict[str, Any], kind: str, identifier: str, files: dict[str, ImageFile], *,
             overlay_stamp: str | None = None) -> None:
    """Called only after publication and storage of a fresh snapshot or trace."""
    key = _key(scope, kind, identifier)
    with _lock:
        _recent[key] = files.copy(), overlay_stamp
        _recent.move_to_end(key)
        if len(_recent) > _MAX_RECEIPTS:
            _recent.popitem(last=False)


def lookup(scope: dict[str, Any], kind: str, identifier: str) -> dict[str, ImageFile]:
    with _lock:
        return _recent.get(_key(scope, kind, identifier), ({}, None))[0].copy()


def overlay_stamp(snapshot: dict, scan_id: str) -> str:
    evidence = [scan_id, snapshot.get("overlay_items"), snapshot.get("status"), snapshot.get("space")]
    return hashlib.sha256(json.dumps(evidence, sort_keys=True, default=str).encode()).hexdigest()


def verified_overlay(scope: dict, snapshot: dict, scan_id: str) -> bool:
    """A saved mapping alone does not authorize a geometric pick."""
    key = _key(scope, "snapshot", snapshot_key(snapshot))
    with _lock:
        files, stamp = _recent.get(key, ({}, None))
    if not stamp or stamp != overlay_stamp(snapshot, scan_id):
        return False
    try:
        require(files, "clean", snapshot.get("clean_image_path"))
        require(files, "overlay", snapshot.get("overlay_image_path"))
    except (OSError, ImageAccessError):
        return False
    return True


def require(files: dict[str, ImageFile], role: str, path: str) -> ImageFile:
    """Bind each declared path to its exact role (including the tile ID)."""
    entry = files.get(role)
    if not entry or str(entry.path) != path:
        raise ImageAccessError("Unverified image artifact. Export the view or prepare the trace again.")
    entry.check()
    return entry


def snapshot_metadata(scope: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    """Historical IR and visibility queries retain coordinates without reviving file grants."""
    files = lookup(scope, "snapshot", snapshot_key(snapshot))
    if files:
        try:
            for entry in files.values():
                entry.check()
            return snapshot
        except ImageAccessError:
            pass

    metadata = snapshot.copy()
    for key in (*_SNAPSHOT_PATHS, "export_message"):
        if key in metadata:
            metadata[key] = ""
    if metadata.get("vlm_ready") or metadata.get("visual_evidence_generated"):
        metadata["vlm_blocked_reason"] = "Historical mapping only. Export a new view to see the image."
        metadata["status"] = "degraded"
    metadata.update(vlm_ready=False, overlay_vlm_ready=False, visual_evidence_generated=False)
    if isinstance(metadata.get("tiles"), list):
        metadata["tiles"] = [
            {k: v for k, v in tile.items() if k not in ("clean_tile_path", "overlay_tile_path")}
            for tile in metadata["tiles"] if isinstance(tile, dict)
        ]
    if isinstance(metadata.get("stages"), dict):
        metadata["stages"] = {
            key: {**stage, "path": "", "message": ""} if "path" in stage else stage
            for key, stage in metadata["stages"].items() if isinstance(stage, dict)
        }
    return metadata
