"""Document ownership for one synchronous AutoCAD command or CADPlan."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import secrets
from threading import RLock
from typing import Any, Callable, Iterator


class DocumentChangedError(RuntimeError):
    """The active document no longer matches the one at operation start."""


def same_document(first: Any, second: Any) -> bool:
    """Compare live proxies, never file names (ambiguous for unsaved/read-only copies)."""
    if first is None or second is None:
        return False
    if first is second:
        return True
    try:
        # pywin32 can create multiple wrappers for the same IDispatch object.
        # Python value equality (including two objects with identical filenames) is insufficient.
        identity = first._oleobj_
        return identity is not None and bool(identity == second._oleobj_)
    except Exception:
        return False


class UnsavedDrawings:
    """Give live untitled documents separate, process-local scan and receipt scopes.

    Names can be recycled after Close or a restart. Keep a bounded set of
    native identities, never an address or a file name that could be reused.
    Eviction requires a new scan, just like reconnecting from a new process.
    """

    def __init__(self) -> None:
        self._recent: list[tuple[Any, str]] = []
        self._lock = RLock()

    def identify(self, document: Any) -> str:
        if document is None:
            raise DocumentChangedError("An unsaved drawing requires a live document.")
        with self._lock:
            for index, (known, key) in enumerate(self._recent):
                if same_document(known, document):
                    self._recent.pop(index)
                    break
            else:
                key = "dwg_" + secrets.token_hex(16)
            self._recent.insert(0, (document, key))
            del self._recent[16:]
            return key

    def discard(self, document: Any) -> None:
        with self._lock:
            self._recent[:] = [pair for pair in self._recent if not same_document(pair[0], document)]


@dataclass
class DocumentScope:
    document: Any = None
    invalidate: Callable[[], None] | None = None
    dirty: bool = False

    def check(self, active: Any) -> None:
        if active is None:
            raise DocumentChangedError("No active document. Operation stopped.")
        if self.document is None:
            self.document = active
        elif not same_document(self.document, active):
            raise DocumentChangedError("Active document changed. Reactivate the original drawing and rescan.")


@dataclass
class UndoGroup:
    name: str
    document: Any
    wrote: bool = False


_scope: ContextVar[DocumentScope | None] = ContextVar("cad_document_scope", default=None)


@contextmanager
def document_scope(invalidate: Callable[[], None] | None = None) -> Iterator[DocumentScope]:
    """Pin the first document touched, also across nested tool calls."""
    scope = _scope.get() or DocumentScope()
    if invalidate and scope.invalidate is None:
        scope.invalidate = invalidate
    token = _scope.set(scope)
    try:
        yield scope
    finally:
        _scope.reset(token)


def check_document(active: Any) -> None:
    scope = _scope.get()
    if scope is not None:
        scope.check(active)


def record_document_write() -> None:
    """Invalidate a snapshot once per write batch and again after a fresh scan."""
    scope = _scope.get()
    if scope and not scope.dirty and scope.invalidate:
        scope.invalidate()
        scope.dirty = True


def scan_published() -> None:
    scope = _scope.get()
    if scope:
        scope.dirty = False
