"""Private spatial memory and the independent evidence needed to use it."""
from __future__ import annotations

import json

from .common import decode_json
from .geometry_read import GeometrySnapshot, Unavailable
from .geometry_signatures import POLYLINES, matches


def remember(db, conn, key, kind, handle, primitive):
    """Run inside the annotation UPSERT. A replacement never inherits the old target."""
    conn.execute("DELETE FROM cad_annotation_signatures WHERE annotation_id=?", (key,))
    if (kind not in ("entity", "primitive") or not isinstance(handle, str) or not handle
            or kind == "primitive" and not primitive or primitive and not isinstance(primitive, str)):
        return
    reader = GeometrySnapshot(db, conn)
    if not reader.complete:
        return
    try:
        facts = reader.evidence(handle, primitive.lower() if primitive else None)
        encoded = json.dumps(facts, allow_nan=False, separators=(",", ":"))
    except ValueError:
        return  # Preserve ordinary private labels even when they cannot authorize a pick.
    conn.execute("INSERT INTO cad_annotation_signatures(annotation_id,scan_id,signature) VALUES(?,?,?)",
                 (key, reader.scan["scan_id"], encoded))


def _direction(original, candidate):
    """Return orientation relative to the old edge. A reversed arc also reverses its sweep."""
    old = {k: v for k, v in original.items() if k not in ("primitive_key", "neighbors")}
    new = {k: v for k, v in candidate.items() if k not in ("primitive_key", "neighbors")}
    if matches(old, new):
        return "same"
    new["start"], new["end"] = new["end"], new["start"]
    if "sweep" in new:
        new["sweep"] *= -1
    return "reversed" if matches(old, new) else None


def _locate(reader, original, source_scan_id, retired):
    handle, key = original["handle"], original.get("primitive_key")
    parent = reader.parent(handle)
    if retired:
        raise Unavailable("The original parent disappeared. Explicitly confirm the replacement.")
    if not key or original["type"] not in POLYLINES:
        if not matches(reader.evidence(handle, key), original):
            raise Unavailable("The annotated entity geometry changed.")
        return
    if not reader.edges(handle):
        raise Unavailable("Edge topology unavailable. Rescan with topology_detail=full.")
    if parent["type"] != original["type"] or parent["layer"] != original["layer"]:
        raise Unavailable("The native parent type or layer changed.")
    # A known directed edge with its original neighborhood has not moved.
    if key in reader.edges(handle) and matches(original, reader.evidence(handle, key)):
        return
    candidates = []
    for candidate_key in reader.edges(handle):
        current = reader.evidence(handle, candidate_key)
        direction = _direction(original, current)
        if direction:
            candidates.append({**current, "reversed": direction == "reversed"})
            if len(candidates) == 8:
                break
    details = {"old_key": key, "source_scan_id": source_scan_id, "candidates": candidates}
    if len(candidates) > 1:
        raise Unavailable("Several edges match the old geometry.", "ambiguous", **details)
    if not candidates:
        raise Unavailable("No edge matches the historical geometry.", **details)
    raise Unavailable("Review the edge direction and explicitly update the annotation.", "rebound",
                      new_key=candidates[0]["primitive_key"], **details,
                      next_action="Confirm the new key, update the same annotation_id and preview again.")


def inspect_one(reader, mark, record):
    if not record or not record["scan_id"]:
        raise Unavailable("No historical geometric evidence. Confirm and update the annotation.")
    if not reader.complete:
        raise Unavailable("A current complete replacement scan is required.")
    original = decode_json(record["signature"])
    if (not isinstance(original, dict) or not original.get("handle") or not original.get("type")
            or original["handle"] != mark["entity_handle"].upper()
            or original.get("primitive_key", "") != mark["primitive_key"].lower()):
        raise Unavailable("Invalid historical geometric evidence.")
    try:
        _locate(reader, original, record["scan_id"], record["retired"])
    except Unavailable:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise Unavailable("Unverifiable annotation. Rescan with full topology.") from exc
    return original["handle"], original.get("primitive_key")


def inspect_annotations(db, conn, rows):
    reader = GeometrySnapshot(db, conn)
    keys = [db._annotation_key(row["annotation_id"]) for row in rows]
    records = {}
    for offset in range(0, len(keys), 500):
        group = keys[offset:offset+500]
        records.update((r["annotation_id"], r) for r in conn.execute(
            f"SELECT * FROM cad_annotation_signatures WHERE annotation_id IN ({','.join('?' for _ in group)})", group
        ))
    reader.prime(row["entity_handle"] for key, row in zip(keys, rows) if key in records and row["entity_handle"])
    reused = {}
    for key, row in zip(keys, rows):
        record = records.get(key)
        identity = (row["entity_handle"], row["primitive_key"], record and record["signature"],
                    record and record["scan_id"], record and record["retired"])
        if identity not in reused:
            try:
                handle, primitive = inspect_one(reader, row, record)
                reused[identity] = {"status": "valid", "handle": handle, "primitive_key": primitive,
                                    "source_scan_id": record["scan_id"], "scan_id": reader.scan["scan_id"]}
            except Unavailable as exc:
                reused[identity] = exc.result
        row["validity"] = dict(reused[identity])
