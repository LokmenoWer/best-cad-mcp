"""Document ownership for one synchronous AutoCAD command or CADPlan."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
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
        return bool(first._oleobj_ == second._oleobj_)
    except Exception:
        return False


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
