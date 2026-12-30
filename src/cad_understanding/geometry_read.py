"""One scoped SQLite transaction for a batch of native identities and edge evidence."""
from __future__ import annotations

from .common import current_scope, decode_json
from .geometry_signatures import edge_signature, signature


class Unavailable(ValueError):
    def __init__(self, reason: str, status: str = "stale", **details):
        super().__init__(reason)
        self.result = {"status": status, "reason": reason, "candidates": [],
                       "next_action": "Review the target and rescan with standard detail and full topology.", **details}


class GeometrySnapshot:
    """Short-lived cache. Never reuse across connections, thread contexts or revisions."""

    def __init__(self, db, conn):
        self.db, self.conn = db, conn
        self.scope = current_scope(db)
        self.scan = db._read_scan_state(conn)
        self._parents = {}
        self._edges = {}
        self._overlays = {}

    @property
    def complete(self):
        return bool(self.scan.get("complete") and self.scan.get("scan_id") and not self.scan.get("stale"))

    def prime(self, handles):
        names = {name.upper() for name in handles} - self._parents.keys()
        if not names:
            return
        where, params = self.db._entity_scope_clause()
        # Read case variants together so a corrupt scan cannot silently pick one.
        rows = self.conn.execute(
            f"SELECT handle,native_handle,type,layer,geometry,properties FROM cad_entities WHERE {where} "
            f"AND native_handle COLLATE NOCASE IN ({','.join('?' for _ in names)})", (*params, *names)
        )
        found = set()
        for row in rows:
            key = row["native_handle"].upper()
            if key in found:
                self._parents[key] = Unavailable("Conflicting native handles.", "ambiguous")
                continue
            found.add(key)
            try:
                self._parents[key] = (row["handle"], signature(self.db._public_entity_row(row)))
            except ValueError as exc:
                self._parents[key] = Unavailable(str(exc))
        for key in names - found:
            self._parents[key] = Unavailable("No matching entity.", "missing")

    def parent(self, handle):
        self.prime([handle])
        entry = self._parents[handle.upper()]
        if isinstance(entry, Unavailable):
            raise entry
        return entry[1]

    def edges(self, handle):
        name = handle.upper()
        if name not in self._edges:
            self.parent(name)
            rows = self.conn.execute(
                "SELECT primitive_key, primitive_type FROM cad_geometry_primitives "
                "WHERE entity_handle=? AND (primitive_key GLOB 'e[0-9]*' OR primitive_key='c0') ORDER BY sequence_index",
                (self._parents[name][0],),
            )
            self._edges[name] = dict(rows)
        return self._edges[name]

    def evidence(self, handle, key=None):
        parent = self.parent(handle)
        if not key:
            return parent
        edges = self.edges(handle)
        if key not in edges:
            raise Unavailable("Edge unavailable. Rescan with topology_detail=full.")
        edge = edge_signature(parent, key)
        if edges[key] != ("line" if edge.get("segment") == "line" else "curve"):
            raise Unavailable("Inconsistent edge topology. Rescan with topology_detail=full.")
        return edge

    def annotation(self, identifier):
        from .annotation_signatures import inspect_one

        where, params = self.db._thread_scope_clause()
        row = self.conn.execute(
            f"SELECT * FROM cad_spatial_annotations WHERE {where} AND annotation_id=?",
            (*params, self.db._annotation_key(identifier)),
        ).fetchone()
        if not row:
            raise Unavailable("No such private annotation.", "missing")
        record = self.conn.execute("SELECT * FROM cad_annotation_signatures WHERE annotation_id=?",
                                   (row["annotation_id"],)).fetchone()
        return inspect_one(self, self.db._public_annotation_row(row), record)

    def overlay(self, snapshot_id, overlay_id):
        from .image_evidence import verified_overlay

        if snapshot_id not in self._overlays:
            where, params = self.db._thread_scope_clause()
            if not self.db._table_exists(self.conn, "cad_view_snapshots"):
                raise Unavailable("Snapshot unavailable.", "missing")
            row = self.conn.execute(
                f"SELECT snapshot_data FROM cad_view_snapshots WHERE {where} AND snapshot_id=?",
                (*params, snapshot_id),
            ).fetchone()
            if not row:
                raise Unavailable("Snapshot unavailable.", "missing")
            snapshot = decode_json(row[0])
            if (not isinstance(snapshot, dict) or snapshot.get("snapshot_id") != snapshot_id
                    or not snapshot.get("overlay_vlm_ready") or not snapshot.get("visual_evidence_generated")
                    or snapshot.get("space") != "model" or snapshot.get("status") != "ready"
                    or not verified_overlay(self.scope, snapshot, self.scan["scan_id"])):
                raise Unavailable("Export a verified overlay from the current scan.")
            self._overlays[snapshot_id] = snapshot["overlay_items"]
        entries = [item for item in self._overlays[snapshot_id] if item["overlay_id"].upper() == overlay_id.upper()]
        if not entries:
            raise Unavailable("Overlay unavailable.", "missing")
        item = entries[0]
        handle = item.get("handle")
        if (len(entries) != 1 or item.get("item_kind") not in ("entity", "primitive")
                or not handle or handle != item.get("native_handle") or item.get("handles", [handle]) != [handle]
                or not item.get("pixel_bbox") or item.get("item_kind") == "primitive" and not item.get("primitive_key")):
            raise Unavailable("Select one explicit entity or edge overlay.", "ambiguous")
        return handle.upper(), item.get("primitive_key")
