"""
CAD Controller — Low-level COM bridge to AutoCAD Application.

Provides a singleton controller that wraps all AutoCAD COM automation calls.
Handles connection lifecycle, coordinate conversion, and error management.
Designed for AutoCAD 2020+ (also works with 2018+).

Architecture:
    This is the ONLY module that directly touches win32com.
    All MCP tool modules go through this controller — never COM directly.
    That gives us: testability, error isolation, and a clean migration path.
"""

import win32com.client
import pythoncom
import math
import json
import logging
import os
import secrets
import shutil
import time
from contextlib import ExitStack, contextmanager
from functools import wraps
from typing import Optional, List, Tuple, Dict, Any
from src.cad_tools.pdf_validation import validate_pdf_export
from src.com_errors import classify_com_error
from src.font_names import same_typeface
from src.scan_dispatch import PageDispatch
from src import cad_export, hatch_gradient, image_artifacts, minsert, polyline_geometry, transform_checks, xdata
from src.document_scope import (
    DocumentChangedError, UndoGroup, UnsavedDrawings, check_document, document_scope, record_document_write, same_document,
)
from src.cad_utils import (
    DetailLevel,
    apply_entity_color,
    checked_color_index,
    com_get,
    com_set,
    created_handle,
    lisp_handent,
    lisp_number,
    lisp_point,
    lisp_quoted,
    lisp_string,
    prepare_drawing_layer,
)

try:
    import winreg
except ImportError:  # pragma: no cover - Windows-only runtime dependency
    winreg = None

logger = logging.getLogger(__name__)

_DIMENSION_TYPES = frozenset({
    "AcDbAlignedDimension", "AcDbRotatedDimension", "AcDb2LineAngularDimension",
    "AcDb3PointAngularDimension", "AcDbArcDimension", "AcDbDiametricDimension",
    "AcDbOrdinateDimension", "AcDbRadialDimension", "AcDbRadialDimensionLarge",
})


class _DocumentVariables(dict):
    """Keep the owning COM document with the captured values across a focus change."""

    def __init__(self, document):
        super().__init__()
        self.document = document


class PDFExportValidationError(RuntimeError):
    def __init__(self, report: Dict[str, Any]):
        self.report = report
        super().__init__(
            "PDF post-export validation failed: "
            + ", ".join(report.get("errors", ["unknown_error"]))
        )


# ── Coordinate helpers ──────────────────────────────────────────

def _original_entity_color(ent: Any) -> Dict[str, Any]:
    """Capture the exact color before applying an indexed highlight."""
    original = com_get(ent, "Color")
    if original is None:
        raise ValueError("Unable to read original color.")
    restore = {"original_color": original}
    tc = com_get(ent, "TrueColor")
    if tc is not None and com_get(tc, "ColorMethod") == 194:  # acColorMethodByRGB
        rgb = {component.lower(): com_get(tc, component) for component in ("Red", "Green", "Blue")}
        if None in rgb.values():
            raise ValueError("Unable to read original RGB color.")
        restore["original_rgb"] = rgb
    return restore


def to_variant_point(x: float, y: float, z: float = 0.0):
    """Convert x,y,z to a COM-safe VARIANT double array."""
    return win32com.client.VARIANT(
        pythoncom.VT_ARRAY | pythoncom.VT_R8,
        [float(x), float(y), float(z)]
    )

def to_variant_array(values: List[float]):
    """Convert a flat list of floats to a COM-safe VARIANT double array."""
    return win32com.client.VARIANT(
        pythoncom.VT_ARRAY | pythoncom.VT_R8,
        [float(v) for v in values]
    )

def from_variant_point(variant) -> Tuple[float, float, float]:
    """Extract (x,y,z) from a COM variant point."""
    return (float(variant[0]), float(variant[1]), float(variant[2]))


def _release_selection_set(ss, wait_idle) -> None:
    """Remove only the set, with at most one dispatch of Delete."""
    # pywin32 can report Add.Delete when a redraw rejects the name lookup.
    # Retry only that lookup. A failure *inside* Delete is ambiguous.
    wait_idle(timeout=2.0)
    try:
        release = ss.Delete
    except AttributeError as exc:
        if not str(exc).endswith(".Delete") or not wait_idle(timeout=2.0):
            raise
        release = ss.Delete
    release()


# ── Decorators ──────────────────────────────────────────────────

def require_document(func):
    """Decorator ensuring an AutoCAD document is open before the tool runs."""
    @wraps(func)
    @document_scope()
    def wrapper(self, *args, **kwargs):
        self._ensure_connected()
        if self.acad is None:
            classification = getattr(self, "last_com_error", None) or {
                "category": "not_running", "retryable": False,
            }
            return {
                "success": False,
                "message": (
                    "AutoCAD is busy or waiting for input. Finish the current command before retrying."
                    if classification.get("category") == "temporarily_busy"
                    else "Unable to connect to AutoCAD. Make sure AutoCAD is running."
                ),
                "error_category": classification.get("category"),
                "com_error": classification,
            }
        # _ensure_connected resolves the current document on every call.
        # A second lookup here could retarget an edit during a layout switch.
        if self.doc is None:
            return {"success": False,
                    "message": "No drawing is open. Create or open a drawing first."}
        check_document(self.doc)
        return func(self, *args, **kwargs)
    return wrapper


def document_write(func):
    """Record successful writes, including creation before a later readback fails."""
    @require_document
    @wraps(func)
    def write(self, *args, **kwargs):
        self._require_undo_owner()
        result = func(self, *args, **kwargs)
        if result is not None and (not isinstance(result, dict) or (
            result.get("success") is True and not result.get("existing")
        )):
            self._record_write()
        return result
    return write


# ── Controller ──────────────────────────────────────────────────

class CADController:
    """Singleton controller for all AutoCAD COM interactions."""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return
        self.acad = None
        self.doc = None
        self.last_attach_progid: Optional[str] = None
        self.last_com_error: Optional[Dict[str, Any]] = None
        self._undo_group: Optional[UndoGroup] = None
        self._unsaved = UnsavedDrawings()
        self._pending_hatches: Dict[str, tuple] = {}
        self._initialized = True
        logger.info("CAD控制器已初始化")

    # ── Connection ───────────────────────────────────────────

    @staticmethod
    def _autocad_prog_id_candidates() -> List[str]:
        """Return version-neutral and registered versioned AutoCAD ProgIDs.

        Some AutoCAD installations register only ``AutoCAD.Application.<ver>``
        and omit the version-neutral alias.  Try an explicit operator override
        first, then the neutral alias, then registered versions newest-first.
        """
        candidates: List[str] = []
        override = str(os.environ.get("CAD_MCP_AUTOCAD_PROGID", "") or "").strip()
        if override:
            candidates.append(override)
        candidates.append("AutoCAD.Application")

        if winreg is not None:
            for major in range(40, 14, -1):
                # A registered .0 (e.g. AutoCAD 2021's .24.0) can differ from the major alias.
                for minor in range(9, -1, -1):
                    prog_id = f"AutoCAD.Application.{major}.{minor}"
                    try:
                        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, prog_id):
                            candidates.append(prog_id)
                    except OSError:
                        continue
                prog_id = f"AutoCAD.Application.{major}"
                try:
                    with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, prog_id):
                        candidates.append(prog_id)
                except OSError:
                    pass
        return list(dict.fromkeys(candidates))

    def _get_active_autocad(self):
        """Attach to the running AutoCAD instance through any registered ProgID."""
        self.last_attach_progid = None
        last_error: Optional[Exception] = None
        for prog_id in self._autocad_prog_id_candidates():
            try:
                application = win32com.client.GetActiveObject(prog_id)
                self.last_attach_progid = prog_id
                logger.info("已通过 ProgID %s 连接到 AutoCAD", prog_id)
                return application
            except Exception as exc:
                last_error = exc
        if last_error is not None:
            raise last_error
        raise RuntimeError("No registered AutoCAD Application ProgID was found")

    def connect(self, visible: bool = True) -> bool:
        """Attach once and classify connection failure without blind retries."""
        try:
            self.acad = self._get_active_autocad()
            if visible and not com_get(self.acad, "Visible", False):
                # Visibility can be temporarily read-only while a document opens.
                # A successful document query is the actual connectivity check.
                try:
                    self.acad.Visible = True
                except Exception as exc:
                    logger.warning("AutoCAD visibility could not be changed: %s", exc)
            self.doc = self._active_document()
            self.last_com_error = None
            logger.info("已连接到 AutoCAD")
            return True
        except Exception as exc:
            self.last_attach_progid = None
            self.last_com_error = classify_com_error(exc)
            if isinstance(exc, AttributeError) and self.acad is not None:
                # A modal SelectOnScreen can reject IDispatch name resolution.
                # pywin32 then reports <unknown>.Count instead of RPC_E_CALL_REJECTED.
                try:
                    if not self.acad.GetAcadState().IsQuiescent:
                        self.last_com_error = classify_com_error("AutoCAD application is busy or waiting for input")
                except Exception as state_error:
                    if classify_com_error(state_error)["retryable"]:
                        self.last_com_error = classify_com_error(state_error)
            self.acad = None
            self.doc = None
            logger.error(
                "连接AutoCAD失败 category=%s hresult=%s error=%s",
                self.last_com_error["category"], self.last_com_error["hresult"], exc,
            )
            return False

    _ACTIVE_READS = (".Documents", ".Count", ".ActiveDocument")

    def _active_document(self):
        """Observe the active document once, including a valid zero-document state."""
        acad = self.acad
        return self._retry_com_call(
            lambda: acad.ActiveDocument if acad.Documents.Count > 0 else None,
            mandatory_reads=self._ACTIVE_READS,
        )

    def _ensure_connected(self):
        """Resolve the active drawing even on an existing connection."""
        if self.acad is None:
            self.connect()
            return
        try:
            self.doc = self._active_document()
        except Exception as exc:
            self.doc = None
            if (classify_com_error(exc)["retryable"]
                    or isinstance(exc, AttributeError) and str(exc).endswith(self._ACTIVE_READS)):
                raise
            self.acad = None
            self.connect()

    def _refresh_active_document(self) -> None:
        """Prefer the connected session. Rebinding through the ROT while closing can be rejected."""
        self.doc = None
        if self.acad is not None:
            try:
                self.doc = self._active_document()
                return
            except Exception as exc:
                if classify_com_error(exc)["retryable"]:
                    raise
        self.acad = self._get_active_autocad()
        self.doc = self._active_document()

    @property
    def is_connected(self) -> bool:
        try:
            if self.acad is None:
                return False
            _ = self.acad.Name  # probe
            return True
        except Exception:
            self.acad = None
            self.doc = None
            return False

    @property
    def has_document(self) -> bool:
        try:
            return self.acad is not None and self.acad.Documents.Count > 0
        except Exception:
            # MCP tools may execute on different worker threads.  A COM proxy
            # retained from the preflight thread can be unusable even though
            # AutoCAD and its active document are still alive.  Reacquire the
            # application from the current thread before reporting no document.
            try:
                self._refresh_active_document()
                return self.acad is not None and self.acad.Documents.Count > 0
            except Exception:
                return False

    def _default_template_candidates(self) -> List[str]:
        """Find local AutoCAD templates for Documents.Add fallbacks."""
        candidates: List[str] = []
        try:
            files = getattr(getattr(self.acad, "Preferences", None), "Files", None)
            for attr in ("QNewTemplateFile", "TemplateDwgPath"):
                value = com_get(files, attr, "") if files is not None else ""
                if isinstance(value, str) and value.lower().endswith(".dwt"):
                    candidates.append(value)
        except Exception:
            pass

        roots: List[str] = []
        for env_name in ("LOCALAPPDATA", "APPDATA", "PROGRAMDATA"):
            value = os.environ.get(env_name)
            if value:
                roots.append(os.path.join(value, "Autodesk"))
        for root in roots:
            if not os.path.isdir(root):
                continue
            try:
                for dirpath, dirnames, filenames in os.walk(root):
                    if "template" not in dirpath.lower():
                        continue
                    name_map = {name.lower(): name for name in filenames}
                    for preferred in (
                        "acadiso.dwt",
                        "acad.dwt",
                        "acadiso -named plot styles.dwt",
                        "acad -named plot styles.dwt",
                    ):
                        actual = name_map.get(preferred)
                        if actual:
                            candidates.append(os.path.join(dirpath, actual))
                    if len(candidates) >= 16:
                        break
                    dirnames[:] = [
                        name for name in dirnames
                        if name.lower() not in {"webdepot", "help", "sample", "samples"}
                    ]
            except Exception:
                continue

        existing: List[str] = []
        for path in candidates:
            try:
                if path and os.path.isfile(path):
                    existing.append(os.path.abspath(path))
            except Exception:
                pass
        return list(dict.fromkeys(existing))

    def _open_document_handles(self) -> tuple:
        """Capture document identities before dispatching a creation operation."""
        def read():
            documents = self.acad.Documents
            count = int(documents.Count)
            snapshot = tuple(documents.Item(i) for i in range(count))
            if len(snapshot) != int(documents.Count):
                raise RuntimeError("Open drawings changed during inspection.")
            return snapshot

        return self._retry_com_call(read)

    def _observe_added_document(self, before: tuple) -> tuple:
        """Poll only read-only properties while AutoCAD finishes a document switch."""
        deadline = time.monotonic() + 40.0
        while True:
            try:
                after = self._open_document_handles()
                if len(after) != len(before):
                    active = self.acad.ActiveDocument
                    name, path = active.Name, active.FullName
                    _ = active.ModelSpace.Count  # Probe readiness, even for an empty model.
                    if self.acad.GetAcadState().IsQuiescent:
                        return after, active, name, path
            except Exception as exc:
                # AutoCAD 2020 can temporarily return a bare dispatch with
                # no Documents.Item, ModelSpace or Name during activation.
                if not isinstance(exc, AttributeError) and not classify_com_error(exc)["retryable"]:
                    raise
            if time.monotonic() >= deadline:
                raise TimeoutError("AutoCAD did not expose a new, idle drawing.")
            time.sleep(0.1)

    def _creation_can_fallback(self, before: tuple) -> bool:
        """A failed COM dispatch may already have added a drawing. Never replay it blindly."""
        try:
            if not self._wait_quiescent(timeout=2.0):
                return False
            after = self._open_document_handles()
            return len(before) == len(after) and all(same_document(a, b) for a, b in zip(before, after))
        except Exception:
            return False

    @staticmethod
    def _creation_unconfirmed(reason) -> Dict[str, Any]:
        return {"success": False, "phase": "confirm_new_drawing",
                "message": f"New drawing not confirmed: {reason}. Inspect open drawings before retrying."}

    def _created_document_result(self, doc: Any, template_used: Optional[str],
                                 attempts: List[Dict[str, str]], before: tuple,
                                 expected_path: Optional[str] = None) -> Dict[str, Any]:
        """Require exactly one new active document, even when Add returns a stale proxy."""
        try:
            after, current, name, full_name = self._observe_added_document(before)
            if len(after) != len(before) + 1 or any(
                not any(same_document(old, item) for item in after) for old in before
            ):
                return self._creation_unconfirmed("the set of open drawings changed unexpectedly")
            if any(same_document(current, old) for old in before) or not any(
                same_document(current, item) for item in after
            ):
                return self._creation_unconfirmed("another document is active")
            if not isinstance(name, str) or not name.strip() or not isinstance(full_name, str):
                return self._creation_unconfirmed("the new drawing has no readable identity")
            if self._normalized_document_path(full_name) != self._normalized_document_path(expected_path):
                return self._creation_unconfirmed("the active drawing has an unexpected file path")
            # On some releases the object returned by Add has no readable Name.
            if doc is not None and not same_document(doc, current):
                returned_name = com_get(doc, "Name")
                if isinstance(returned_name, str) and returned_name:
                    return self._creation_unconfirmed("the returned and active documents do not match")
            if not same_document(current, self.acad.ActiveDocument):
                return self._creation_unconfirmed("the drawing changed during confirmation")
            self.doc = current
        except Exception as exc:
            return self._creation_unconfirmed(exc)
        result = {"success": True, "message": "Created new drawing", "name": name}
        if full_name:
            result["full_name"] = full_name
        else:
            result["unsaved_drawing_id"] = self._unsaved.identify(current)
        if template_used:
            result["template"] = template_used
        if attempts:
            result["fallback_attempts"] = attempts
        return result

    def _restore_file_settings(self, values: dict, result: dict) -> None:
        """Report partial success in place without repeating the file operation."""
        try:
            errors = self._restore_vars(values)
        except Exception as exc:
            errors = [str(exc)]
        if errors:
            result["operation_succeeded"] = result.get("success") is True
            result["restoration_errors"] = errors
            result["success"] = False
            result["message"] = f"{result.get('message', 'File operation dispatched')}. " \
                                f"Settings could not be restored: {errors}. Inspect before retrying."

    def _set_file_dialog_vars(self, value: int = 0) -> Dict[str, Any]:
        if self.doc is None:
            try:
                self.doc = self.acad.ActiveDocument
            except Exception:
                return {}
        document = self.doc
        old_vars = _DocumentVariables(document)
        for name in ("FILEDIA", "CMDDIA"):
            try:
                old_vars[name] = document.GetVariable(name)
                if old_vars[name] != value:
                    document.SetVariable(name, value)
            except Exception:
                logger.warning("Unable to prepare %s for the file operation.", name, exc_info=True)
        return old_vars

    def _restore_vars(self, values: Dict[str, Any]) -> List[str]:
        """Restore each variable on its original document and report any mismatch."""
        document = getattr(values, "document", self.doc)

        def restore(name, value):
            # A busy reply can follow a successful write. Re-read the original
            # document first, including on retry, without repeating the file operation.
            if document.GetVariable(name) == value:
                return
            document.SetVariable(name, value)
            if document.GetVariable(name) != value:
                raise RuntimeError("readback mismatch")

        errors = []
        for name, value in values.items():
            try:
                self._retry_com_call(lambda: restore(name, value))
            except Exception as exc:
                errors.append(f"{name}: {exc}")
        if errors:
            logger.warning("AutoCAD system variable restoration failed: %s", ", ".join(errors))
        return errors

    def _prepare_application_for_file_operation(self) -> None:
        """Best-effort activation before AutoCAD document file operations."""
        try:
            self.acad.Visible = True
        except Exception:
            pass
        try:
            self.acad.WindowState = 3
        except Exception:
            pass
        try:
            self.acad.Update()
        except Exception:
            pass
        self._wait_quiescent(timeout=2.0)

    def _open_copied_template_drawing(self, template_path: str) -> Dict[str, Any]:
        if not template_path or not os.path.isfile(template_path):
            raise FileNotFoundError(template_path)
        out_dir = os.path.join(os.getcwd(), ".cad_mcp", "generated_drawings")
        os.makedirs(out_dir, exist_ok=True)
        stem = os.path.splitext(os.path.basename(template_path))[0] or "template"
        safe_stem = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in stem)
        dwg_path = os.path.abspath(
            os.path.join(out_dir, f"{safe_stem}_{int(time.time() * 1000)}.dwg")
        )
        with open(template_path, "rb") as source, open(dwg_path, "xb") as target:
            shutil.copyfileobj(source, target)
        old_vars = self._set_file_dialog_vars(0)
        result = {}
        try:
            self._prepare_application_for_file_operation()
            before = self._open_document_handles()
            doc = self.acad.Documents.Open(dwg_path)
            result = self._created_document_result(doc, template_path, [], before, dwg_path)
            if result["success"]:
                result["message"] = "Created new drawing from copied template"
                result["fallback_method"] = "open_copied_template"
                result["path"] = dwg_path
            return result
        finally:
            self._restore_file_settings(old_vars, result)

    def _create_drawing_with_qnew(self) -> Dict[str, Any]:
        """Last resort for a profile where the default Documents.Add failed."""
        before = self._open_document_handles()
        if not before or not same_document(self.doc, self.acad.ActiveDocument):
            return self._creation_unconfirmed("QNEW needs the original active document")
        old_vars = self._set_file_dialog_vars(0)
        result = {}
        try:
            self.doc.SendCommand("_.QNEW\n")
            self._wait_quiescent(timeout=8.0)
            result = self._created_document_result(None, None, [], before)
            if result["success"]:
                result["message"] = "Created new drawing with QNEW fallback"
                result["fallback_method"] = "qnew_command"
            return result
        finally:
            self._restore_file_settings(old_vars, result)

    # ── File Operations ──────────────────────────────────────

    def create_drawing(self, template: Optional[str] = None) -> Dict[str, Any]:
        self._ensure_connected()
        if self.acad is None:
            return {"success": False,
                    "message": "Unable to connect to AutoCAD. Please make sure AutoCAD is running."}
        attempts: List[Dict[str, str]] = []
        candidates: List[Optional[str]]
        if template:
            candidates = [template]
        else:
            candidates = [None] + self._default_template_candidates() + [""]

        before = self._open_document_handles()
        old_vars = self._set_file_dialog_vars(0)
        result = {}
        try:
            for candidate in candidates:
                label = "<default>" if candidate is None else (candidate or "<empty-template>")
                self._prepare_application_for_file_operation()
                try:
                    doc = self.acad.Documents.Add(candidate) if candidate is not None else self.acad.Documents.Add()
                except Exception as exc:
                    attempts.append({"template": label, "error": str(exc)})
                    if not self._creation_can_fallback(before):
                        result = self._creation_unconfirmed(exc)
                        break
                    continue
                result = self._created_document_result(doc, candidate, attempts, before)
                break
        finally:
            self._restore_file_settings(old_vars, result)
        if result:
            return result

        for candidate in [path for path in candidates if path]:
            try:
                self._wait_quiescent(timeout=2.0)
                result = self._open_copied_template_drawing(candidate)
                if attempts:
                    result["fallback_attempts"] = [attempt for attempt in attempts if attempt.get("error")]
                return result
            except Exception as e:
                if not self._creation_can_fallback(before):
                    return self._creation_unconfirmed(e)
                attempts.append({
                    "template": str(candidate),
                    "method": "open_copied_template",
                    "error": str(e),
                })

        if template:
            return {"success": False, "message": f"Unable to create drawing from {template}.", "attempts": attempts}
        try:
            result = self._create_drawing_with_qnew()
            if attempts:
                result["fallback_attempts"] = [attempt for attempt in attempts if attempt.get("error")]
            return result
        except Exception as e:
            attempts.append({
                "template": "<qnew>",
                "method": "qnew_command",
                "error": str(e),
            })

        errors = "; ".join(
            f"{item['template']}: {item['error']}" for item in attempts[-5:]
        )
        return {
            "success": False,
            "message": f"Create failed after {len(attempts)} attempt(s): {errors}",
            "attempts": attempts,
        }

    def _confirm_open_document(self, filepath: str, timeout: float = 8.0) -> str:
        """Open is dispatched exactly once. Poll only the active document's native identity."""
        expected = self._normalized_document_path(filepath)
        deadline = time.monotonic() + timeout
        ready = False
        while True:
            try:
                active = self.acad.ActiveDocument
                full_name = active.FullName
                if isinstance(full_name, str) and self._normalized_document_path(full_name) == expected:
                    name = active.Name
                    # Names become available before the model space on AutoCAD 2020.
                    # Observe readiness on two consecutive polls across event processing.
                    _ = active.ModelSpace.Count
                    if isinstance(name, str) and name and self.acad.GetAcadState().IsQuiescent:
                        if ready:
                            self.doc = active
                            return name
                        ready = True
                    else:
                        ready = False
                else:
                    ready = False
            except Exception:
                # During activation pywin32 may report Open.Name or RPC_E_CALL_REJECTED.
                ready = False
            if time.monotonic() >= deadline:
                raise RuntimeError("Open was sent but the active path could not be verified. Inspect open documents before retrying.")
            time.sleep(0.1)

    def open_drawing(self, filepath: str, password: Optional[str] = None) -> Dict[str, Any]:
        """Open a drawing even when AutoCAD is only showing the Start tab."""
        if os.path.splitext(os.fspath(filepath))[1].lower() == ".dxf":
            return {"success": False,
                    "message": "DXF requires import_dxf, not Documents.Open. Use import_dxf with allow_modify=True to create a separate drawing."}
        self._ensure_connected()
        if self.acad is None:
            return {"success": False,
                    "message": "Unable to connect to AutoCAD. Please make sure AutoCAD is running."}
        old_vars: Dict[str, Any] = {}
        result = {}
        try:
            old_vars = self._set_file_dialog_vars(0)
            self._prepare_application_for_file_operation()
            if password:
                self.acad.Documents.Open(filepath, False, password)
            else:
                self.acad.Documents.Open(filepath)
            name = self._confirm_open_document(filepath)
            result = {"success": True, "message": f"已打开: {filepath}", "name": name}
        except Exception as e:
            result = {"success": False, "message": f"打开失败: {e}"}
        finally:
            self._restore_file_settings(old_vars, result)
        return result

    def import_dxf(self, filepath: str, allow_modify: bool = False) -> Dict[str, Any]:
        """Import a DXF at the origin into a newly created, unsaved drawing.

        Documents.Open is DWG-only. Import's NULL return for DXF is normal;
        the active document must be rescanned after a successful import.
        """
        if allow_modify is not True:
            return {"success": False, "message": "DXF import requires allow_modify=True."}
        source = os.path.abspath(os.fspath(filepath))
        if os.path.splitext(source)[1].lower() != ".dxf" or not os.path.isfile(source):
            return {"success": False, "message": "Provide an existing .dxf file."}
        created = self.create_drawing()
        if not created.get("success"):
            return created
        # Hold the identity confirmed by create_drawing. Names can repeat
        # across documents and do not prove the new drawing still has focus.
        document = self.doc
        old_vars: Dict[str, Any] = {}
        phase = "prepare_new_document"
        result = {}
        try:
            if (not created.get("name") or document.Name != created["name"] or document.FullName
                    or not same_document(document, self.acad.ActiveDocument)):
                return {"success": False, "message": "Cannot confirm the new unsaved DWG. No DXF import attempted."}
            if int(document.ModelSpace.Count) != 0:
                return {"success": False, "message": "The new template contains model-space entities. No DXF import attempted."}
            old_vars = self._set_file_dialog_vars(0)
            self._prepare_application_for_file_operation()
            if not same_document(document, self.acad.ActiveDocument) or document.FullName or document.ModelSpace.Count:
                raise RuntimeError("Import target changed before dispatch.")
            phase = "native_import"
            document.Import(source, to_variant_point(0.0, 0.0, 0.0), 1.0)
            phase = "read_import_result"
            if not same_document(document, self.acad.ActiveDocument):
                raise RuntimeError("The active drawing changed during import.")
            result = {"success": True, "message": "Imported DXF into a separate unsaved drawing. Rescan before editing.",
                      "source_path": source, "name": document.Name,
                      "entity_count": int(document.ModelSpace.Count)}
        except Exception as exc:
            result = {"success": False, "message": f"DXF import failed: {exc}",
                      "source_path": source, "phase": phase,
                      "warning": "The new document may contain partial import data. Inspect it before reuse. No drawing was saved or closed."}
        finally:
            self._restore_file_settings(old_vars, result)
        return result

    def _confirm_saved_document(self, document: Any, expected: str) -> str:
        """Read the native save result once the command has returned. Never redispatch it."""
        if not self._wait_quiescent(timeout=5.0):
            raise RuntimeError("AutoCAD did not become idle after save.")

        def read():
            if not same_document(document, self.acad.ActiveDocument):
                raise DocumentChangedError("Active drawing changed after save.")
            return document.FullName, document.Saved

        path, saved = self._retry_com_call(read)
        if not isinstance(path, str) or not path.strip():
            raise RuntimeError("The saved drawing has no full path.")
        if self._normalized_document_path(path) != self._normalized_document_path(expected):
            if not os.path.isfile(expected) or not os.path.samefile(path, expected):
                raise RuntimeError(f"Expected {expected}, but AutoCAD reports {path}.")
        if not saved:
            raise RuntimeError("AutoCAD still reports unsaved changes.")
        if not os.path.isfile(path) or os.path.getsize(path) == 0:
            raise RuntimeError(f"Missing or empty drawing file: {path}.")
        return path

    def _save_drawing_with_retries(self, filepath: Optional[str] = None) -> Dict[str, Any]:
        # A retry must never follow a newly activated DWG.
        document = self.doc
        old_vars: Dict[str, Any] = {}
        result = {}
        attempts: List[str] = []
        target = os.path.abspath(os.fspath(filepath)) if filepath else None
        returned = False
        try:
            expected = target or self._retry_com_call(lambda: document.FullName)
            if not expected:
                raise ValueError("Supply a DWG path to save an untitled drawing.")
            if target:
                if not os.path.splitext(target)[1]:
                    target = expected = target + ".dwg"
                self._ensure_export_parent(target)
            old_vars = self._set_file_dialog_vars(0)
            self._prepare_application_for_file_operation()
            for attempt in range(2):
                try:
                    if not self._wait_quiescent(timeout=3.0):
                        raise RuntimeError("AutoCAD is busy before save.")
                    if not same_document(document, self.acad.ActiveDocument):
                        raise DocumentChangedError("Active drawing changed before save. No retry attempted.")
                    if target:
                        document.SaveAs(target)
                    else:
                        document.Save()
                    returned = True
                    break
                except Exception as e:
                    attempts.append(str(e))
                    self.last_com_error = classify_com_error(e)
                    if attempt >= 1 or not self.last_com_error["retryable"]:
                        raise
                    time.sleep(0.5)
            # No exception after Save/SaveAs returns can trigger another write.
            path = self._confirm_saved_document(document, expected)
            self._unsaved.discard(document)
            name = os.path.basename(path)
            result = {"success": True, "message": f"Saved: {name}", "name": name}
            if target:
                result["path"] = path
            if attempts:
                result["retry_attempts"] = attempts
        except Exception as e:
            result = {
                "success": False,
                "message": (f"Save unconfirmed: {e} Inspect the drawing and file before retrying."
                            if returned else f"Save failed: {e}"),
                "attempts": attempts,
                "com_error": classify_com_error(e),
            }
        finally:
            self._restore_file_settings(old_vars, result)
        return result

    @require_document
    def save_drawing(self, filepath: Optional[str] = None) -> Dict[str, Any]:
        return self._save_drawing_with_retries(filepath)

    @require_document
    def export_drawing(self, filepath: str, format_type: str = "PDF",
                       *, paper_size: str = "", fit_to_extents: bool = False,
                       center_plot: bool = False,
                       landscape: Optional[bool] = None,
                       plot_window: Optional[List[float]] = None,
                       custom_scale: Optional[float] = None,
                       required_text: Optional[List[str]] = None,
                       strict_pdf_check: bool = False) -> Dict[str, Any]:
        format_type = format_type.upper()
        valid = {"DWG", "DXF", "PDF", "DWF", "DGN", "FBX", "IGS", "SAT", "STL", "WMF", "BMP"}
        if format_type not in valid:
            return {"success": False, "message": f"不支持格式: {format_type}。支持: {valid}"}
        validation: Optional[Dict[str, Any]] = None
        retained: List[str] = []
        try:
            if format_type == "DWG":
                if not filepath:
                    return {"success": False, "message": "A DWG export path is required."}
                return self._save_drawing_with_retries(filepath)
            elif format_type == "PDF":
                validation = self._export_pdf(
                    filepath,
                    paper_size=paper_size,
                    fit_to_extents=fit_to_extents,
                    center_plot=center_plot,
                    landscape=landscape,
                    plot_window=plot_window,
                    custom_scale=custom_scale,
                    required_text=required_text,
                    strict_pdf_check=strict_pdf_check,
                    retained=retained,
                )
            elif format_type == "DWF":
                self._export_dwf(filepath)
            else:
                self._export_with_selection_set(filepath, format_type)
            result = {"success": True, "message": f"已导出为 {format_type}: {filepath}"}
            if validation is not None:
                result["validation"] = validation
                if strict_pdf_check:
                    result["warnings"] = validation.get("warnings", [])
            return cad_export.with_retained_files(result, retained)
        except PDFExportValidationError as exc:
            return cad_export.with_retained_files({
                "success": False,
                "message": f"导出失败: {exc}",
                "validation": exc.report,
                **({"warnings": exc.report.get("warnings", [])} if strict_pdf_check else {}),
            }, retained)
        except Exception as e:
            return cad_export.with_retained_files({"success": False, "message": f"导出失败: {e}"}, retained)

    @staticmethod
    def _pdf_media_score(media_name: str, paper_size: str,
                         landscape: Optional[bool]) -> int:
        """Rank an AutoCAD canonical media name for a requested ISO size."""
        requested = str(paper_size or "").strip().upper()
        if not requested:
            return -1
        candidate = str(media_name or "")
        upper = candidate.upper()
        dimensions = {
            "A0": (841, 1189),
            "A1": (594, 841),
            "A2": (420, 594),
            "A3": (297, 420),
            "A4": (210, 297),
        }
        score = 0
        if requested in upper:
            score += 100
        dims = dimensions.get(requested)
        if dims and all(str(value) in upper for value in dims):
            score += 50
        if score == 0:
            return -1
        if "ISO" in upper:
            score += 5
        if "FULL_BLEED" in upper or "FULL BLEED" in upper:
            # Prefer printable media so fit-to-extents retains physical margins.
            score -= 25
        if dims and landscape is not None:
            portrait_pos = upper.find(str(dims[0]))
            landscape_pos = upper.find(str(dims[1]))
            if portrait_pos >= 0 and landscape_pos >= 0:
                media_is_landscape = landscape_pos < portrait_pos
                if media_is_landscape == bool(landscape):
                    score += 10
        return score

    @staticmethod
    def _capture_pdf_layout(layout) -> Dict[str, Any]:
        previous: Dict[str, Any] = {}
        for name in (
            "CanonicalMediaName",
            "PlotType",
            "CenterPlot",
            "UseStandardScale",
            "StandardScale",
            "PlotRotation",
        ):
            try:
                previous[name] = getattr(layout, name)
            except Exception:
                pass
        if previous.get("PlotType") == 3:
            previous["ViewToPlot"] = layout.ViewToPlot
        try:
            ratio = layout.GetCustomScale()
            if ratio is not None and len(ratio) >= 2 and not previous.get("UseStandardScale"):
                previous["CustomScaleRatio"] = (float(ratio[0]), float(ratio[1]))
        except Exception:
            pass
        try:
            window = layout.GetWindowToPlot()
            bounds = [
                float(window[0][0]), float(window[0][1]),
                float(window[1][0]), float(window[1][1]),
            ]
            if bounds[2] > bounds[0] and bounds[3] > bounds[1]:
                previous["PlotWindow"] = bounds
        except Exception:
            pass
        return previous

    @staticmethod
    def _set_pdf_layout_value(layout, name: str, value: Any) -> None:
        try:
            setattr(layout, name, value)
        except Exception as exc:
            raise RuntimeError(f"PDF layout {name}={value!r} failed: {exc}") from exc

    def _configure_pdf_layout(self, layout, *, paper_size: str,
                              fit_to_extents: bool, center_plot: bool,
                              landscape: Optional[bool],
                              plot_window: Optional[List[float]],
                              custom_scale: Optional[float]) -> None:
        """Apply bounded PDF plot settings to the active AutoCAD layout."""
        selected_media = ""
        if paper_size:
            try:
                names = [str(item) for item in layout.GetCanonicalMediaNames()]
            except Exception:
                names = []
            ranked = sorted(
                (
                    (self._pdf_media_score(name, paper_size, landscape), name)
                    for name in names
                ),
                reverse=True,
            )
            if ranked and ranked[0][0] >= 0:
                selected_media = ranked[0][1]
                self._set_pdf_layout_value(layout, "CanonicalMediaName", selected_media)

        if plot_window:
            if len(plot_window) != 4:
                raise ValueError("plot_window must be [x1, y1, x2, y2].")
            x1, y1, x2, y2 = (float(value) for value in plot_window)
            if x2 <= x1 or y2 <= y1:
                raise ValueError("plot_window must have positive width and height.")
            # AcPlotType.acWindow = 4.
            # AutoCAD 2020 can reject acWindow while the layout still holds an
            # invalid/default window. Store the requested bounds first.
            try:
                layout.SetWindowToPlot(
                    to_variant_array([x1, y1]),
                    to_variant_array([x2, y2]),
                )
            except Exception as exc:
                raise RuntimeError(f"PDF SetWindowToPlot({plot_window!r}) failed: {exc}") from exc
            self._set_pdf_layout_value(layout, "PlotType", 4)
        elif fit_to_extents:
            # AcPlotType.acExtents = 1; AcPlotScale.acScaleToFit = 0.
            self._set_pdf_layout_value(layout, "PlotType", 1)
        if custom_scale is not None:
            scale = float(custom_scale)
            if not math.isfinite(scale) or scale <= 0:
                raise ValueError("custom_scale must be finite and positive.")
            self._set_pdf_layout_value(layout, "UseStandardScale", False)
            try:
                layout.SetCustomScale(scale, 1.0)
                actual_scale = layout.GetCustomScale()
                if actual_scale is not None and len(actual_scale) >= 2:
                    actual = float(actual_scale[0]) / float(actual_scale[1])
                    if not math.isclose(actual, scale, rel_tol=0.0, abs_tol=1e-9):
                        raise RuntimeError(
                            f"custom scale readback mismatch: requested={scale:g}, actual={actual:g}"
                        )
            except Exception as exc:
                raise RuntimeError(f"PDF SetCustomScale({scale:g}, 1) failed: {exc}") from exc
        elif plot_window or fit_to_extents:
            self._set_pdf_layout_value(layout, "UseStandardScale", True)
            self._set_pdf_layout_value(layout, "StandardScale", 0)
        if center_plot or (plot_window and custom_scale is not None):
            # A fixed-scale window must be centered on the physical page;
            # preserving an inherited origin shifts it into the printable edge.
            self._set_pdf_layout_value(layout, "CenterPlot", True)
        if landscape is not None:
            dims = {
                "A0": (841, 1189),
                "A1": (594, 841),
                "A2": (420, 594),
                "A3": (297, 420),
                "A4": (210, 297),
            }.get(str(paper_size or "").strip().upper())
            media_upper = selected_media.upper()
            media_is_landscape = False
            if dims:
                portrait_pos = media_upper.find(str(dims[0]))
                landscape_pos = media_upper.find(str(dims[1]))
                if portrait_pos >= 0 and landscape_pos >= 0:
                    media_is_landscape = landscape_pos < portrait_pos
            self._set_pdf_layout_value(layout, "PlotRotation", 0 if media_is_landscape == bool(landscape) else 1)

    @staticmethod
    def _plot_setting_summary(key: str, value: Any) -> str:
        """Limit diagnostics to built-in device/media names and numeric settings."""
        if value is None or isinstance(value, (int, float, bool)):
            return repr(value)
        if not isinstance(value, str):
            return "<unavailable>"
        if value in {"", "None", "无", "DWG To PDF.pc3", "DWF6 ePlot.pc3", "DWFx ePlot (XPS Compatible).pc3"}:
            return repr(value)
        if key == "CanonicalMediaName" and value.startswith(("ISO_", "ANSI_", "ARCH_", "JIS_", "DIN_")):
            if not any(char in value for char in "/\\:\r\n"):
                return repr(value[:120])
        return f"<custom {key}, length={len(value)}>"

    @staticmethod
    def _log_plot_settings(label: str, layout) -> None:
        fields = ("ConfigName", "CanonicalMediaName", "ModelType", "PlotType", "UseStandardScale", "PlotRotation")
        snapshot = {key: CADController._plot_setting_summary(key, com_get(layout, key)) for key in fields}
        logger.info("Plot settings %s: %s", label, snapshot)

    @staticmethod
    def _restore_pdf_layout(layout, previous: Dict[str, Any]) -> List[str]:
        """Restore the window/view before PlotType and verify the resulting layout."""
        errors = []
        order = (
            "CanonicalMediaName", "PlotWindow", "ViewToPlot", "PlotType", "CenterPlot",
            "UseStandardScale", "StandardScale", "CustomScaleRatio", "PlotRotation",
        )
        for name in order:
            if name not in previous:
                continue
            value = previous[name]
            try:
                if name == "CustomScaleRatio":
                    layout.SetCustomScale(float(value[0]), float(value[1]))
                elif name == "PlotWindow":
                    layout.SetWindowToPlot(
                        to_variant_array(value[:2]), to_variant_array(value[2:]),
                    )
                elif getattr(layout, name) != value:
                    setattr(layout, name, value)
            except Exception as exc:
                errors.append(f"{name}: {exc}")
        return errors + CADController._verify_plot_layout(layout, previous)

    @staticmethod
    def _verify_plot_layout(layout, previous: Dict[str, Any]) -> List[str]:
        errors = []
        restored = CADController._capture_pdf_layout(layout)
        for name, value in previous.items():
            observed = restored.get(name)
            if name == "CustomScaleRatio" and observed and value[1] and observed[1]:
                matches = math.isclose(value[0] / value[1], observed[0] / observed[1], abs_tol=1e-9)
            elif name == "PlotWindow" and observed:
                matches = all(math.isclose(a, b, abs_tol=1e-7) for a, b in zip(value, observed))
            else:
                matches = observed == value
            if not matches:
                expected = CADController._plot_setting_summary(name, value)
                actual = CADController._plot_setting_summary(name, observed)
                errors.append(f"{name}: expected {expected}, read back {actual}")
        return errors

    @staticmethod
    def _pdf_layout_readback(layout) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            name.lower(): com_get(layout, name, None)
            for name in (
                "CanonicalMediaName", "PlotType", "CenterPlot", "UseStandardScale",
                "StandardScale", "PlotRotation", "PaperUnits",
            )
        }
        try:
            ratio = layout.GetCustomScale()
            result["custom_scale_ratio"] = [float(ratio[0]), float(ratio[1])]
            result["custom_scale"] = float(ratio[0]) / float(ratio[1])
        except Exception:
            result["custom_scale_ratio"] = None
            result["custom_scale"] = None
        try:
            window = layout.GetWindowToPlot()
            result["plot_window"] = [
                float(window[0][0]), float(window[0][1]),
                float(window[1][0]), float(window[1][1]),
            ]
        except Exception:
            result["plot_window"] = None
        return result

    @contextmanager
    def _temporary_plot(self, *, change_layout: bool):
        """Use synchronous plotting and restore the active layout on every exit."""
        document = self.doc
        check_document(self.acad.ActiveDocument)
        layout = document.ActiveLayout if change_layout else None
        previous = {}
        previous_config = None
        backup = None
        old_vars = _DocumentVariables(document)
        prepared = False
        try:
            if change_layout:
                previous_config = layout.ConfigName
                previous = self._capture_pdf_layout(layout)
                self._log_plot_settings("original", layout)
                # Both an unconfigured template and a named PC3 can report an
                # empty, non-assignable CanonicalMediaName. Preserve the full
                # native setup in those cases, including localized device names.
                if not str(previous.get("CanonicalMediaName") or "").strip() or not previous_config or (
                    isinstance(previous_config, str) and not previous_config.lower().endswith(".pc3")
                ):
                    backup = document.PlotConfigurations.Add(
                        "MCP_" + secrets.token_hex(8), bool(layout.ModelType)
                    )
                    backup.CopyFrom(layout)
                    self._log_plot_settings("native backup", backup)
            for name in ("BACKGROUNDPLOT", "FILEDIA", "CMDDIA"):
                old_vars[name] = document.GetVariable(name)
                document.SetVariable(name, 0)
            if document.GetVariable("BACKGROUNDPLOT") != 0:
                raise RuntimeError("AutoCAD did not enable foreground plotting.")
            check_document(self.acad.ActiveDocument)
            prepared = True
            yield layout
        finally:
            errors = []
            if layout is not None and prepared:
                try:
                    self._log_plot_settings("before restore", layout)
                    if backup is not None:
                        layout.CopyFrom(backup)
                    elif layout.ConfigName != previous_config:
                        layout.RefreshPlotDeviceInfo()
                        layout.ConfigName = previous_config
                        layout.RefreshPlotDeviceInfo()
                    if layout.ConfigName != previous_config:
                        expected = self._plot_setting_summary("ConfigName", previous_config)
                        actual = self._plot_setting_summary("ConfigName", layout.ConfigName)
                        raise RuntimeError(f"expected {expected}, read back {actual}")
                except Exception as exc:
                    errors.append(f"ConfigName: {exc}")
                try:
                    if backup is not None:
                        errors.extend(self._verify_plot_layout(layout, previous))
                    else:
                        errors.extend(self._restore_pdf_layout(layout, previous))
                    self._log_plot_settings("after restore", layout)
                except Exception as exc:
                    errors.append(f"layout: {exc}")
            if backup is not None:
                try:
                    backup.Delete()
                except Exception as exc:
                    errors.append(f"temporary plot configuration: {exc}")
            errors.extend(self._restore_vars(old_vars))
            try:
                if not same_document(document, self.acad.ActiveDocument):
                    errors.append("Active document changed during plotting.")
            except Exception as exc:
                errors.append(f"Active document verification: {exc}")
            if errors:
                raise RuntimeError("Plot restoration or document check failed. " + " | ".join(errors))

    @staticmethod
    def _select_plot_device(layout, device: str) -> None:
        """Reject silent driver fallback before calling one-argument PlotToFile."""
        if not device or device.casefold() == "none":
            raise ValueError("An explicit plot configuration is required.")
        layout.RefreshPlotDeviceInfo()
        layout.ConfigName = device
        layout.RefreshPlotDeviceInfo()
        if str(layout.ConfigName).casefold() != device.casefold():
            raise RuntimeError(f"AutoCAD did not activate {device}.")

    def _export_pdf(self, filepath: str, *, paper_size: str = "",
                    fit_to_extents: bool = False,
                    center_plot: bool = False,
                    landscape: Optional[bool] = None,
                    plot_window: Optional[List[float]] = None,
                    custom_scale: Optional[float] = None,
                    required_text: Optional[List[str]] = None,
                    strict_pdf_check: bool = False,
                    retained: Optional[List[str]] = None) -> Dict[str, Any]:
        target = cad_export.output_path(filepath, "PDF")
        plotters = [
            "DWG To PDF.pc3",
            "AutoCAD PDF (General Documentation).pc3",
            "AutoCAD PDF (High Quality Print).pc3",
        ]
        last_error = None
        with ExitStack() as outputs:
            with self._temporary_plot(change_layout=True) as layout:
                for plotter in plotters:
                    try:
                        self._select_plot_device(layout, plotter)
                    except Exception as exc:
                        last_error = exc
                        continue
                    self._configure_pdf_layout(
                        layout,
                        paper_size=paper_size,
                        fit_to_extents=fit_to_extents,
                        center_plot=center_plot,
                        landscape=landscape,
                        plot_window=plot_window,
                        custom_scale=custom_scale,
                    )
                    for pass_config in (True, False):
                        path = outputs.enter_context(cad_export.staging_path(target, retained=retained))
                        check_document(self.acad.ActiveDocument)
                        if str(layout.ConfigName).casefold() != plotter.casefold():
                            raise RuntimeError("PDF plot device changed before dispatch.")
                        try:
                            if pass_config:
                                ok = self.doc.Plot.PlotToFile(str(path), plotter)
                            else:
                                ok = self.doc.Plot.PlotToFile(str(path))
                            if not ok:
                                raise RuntimeError(f"PlotToFile returned False for {plotter}")
                        except Exception as exc:
                            last_error = exc
                            continue
                        self._wait_for_export_file(str(path), "PDF")
                        self._wait_quiescent(timeout=5.0)
                        cad_export.check_output(path)
                        validation = validate_pdf_export(
                            path, paper_size=paper_size, landscape=landscape, required_text=required_text,
                            strict_pdf_check=strict_pdf_check,
                        )
                        validation["filepath"] = str(target)
                        validation["plot_configuration"] = self._pdf_layout_readback(layout)
                        if not validation.get("ok"):
                            raise PDFExportValidationError(validation)
                        break
                    else:
                        continue
                    break
                else:
                    raise RuntimeError(last_error or "No PDF plotter available.")
            # Restoring the original page setup is part of the operation.
            # An unsuccessful restore must not replace the last good drawing.
            cad_export.publish(path, target)
            return validation

    def _export_dwf(self, filepath: str) -> None:
        target = cad_export.output_path(filepath, "DWF", "DWFx")
        plotter = "DWFx ePlot (XPS Compatible).pc3" if target.suffix.lower() == ".dwfx" else "DWF6 ePlot.pc3"
        with cad_export.staged_output(target) as path:
            with self._temporary_plot(change_layout=True) as layout:
                self._select_plot_device(layout, plotter)
                check_document(self.acad.ActiveDocument)
                if not self.doc.Plot.PlotToFile(str(path)):
                    raise RuntimeError(f"PlotToFile returned False for {plotter}")
                self._wait_for_export_file(str(path), target.suffix[1:])

    def _export_with_selection_set(self, filepath: str, format_type: str) -> None:
        target = cad_export.output_path(filepath, format_type)
        # Native BMP export can wait indefinitely for input. Use the same WMF
        # selection and render it through Windows GDI+ without invoking BMP.
        native = "WMF" if format_type == "BMP" else format_type
        with cad_export.staged_output(target) as path:
            source = path.with_suffix(".wmf") if format_type == "BMP" else path
            document = self.doc
            if native == "WMF":
                # Regen returns before AutoCAD has finished updating its display.
                # During that interval even IDispatch name lookups can be rejected.
                document.Regen(1)
                if not self._wait_quiescent(timeout=2.0):
                    raise RuntimeError("AutoCAD did not finish regenerating the view.")
                space = document.ModelSpace
                items = [space.Item(index) for index in range(space.Count)]
                if not items:
                    raise ValueError("No model-space entities to export.")
            check_document(self.acad.ActiveDocument)
            selection_set = document.SelectionSets.Add("MCP_EXPORT_" + secrets.token_hex(8))
            try:
                if native == "WMF":
                    selection_set.AddItems(win32com.client.VARIANT(
                        pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, items
                    ))
                check_document(self.acad.ActiveDocument)
                document.Export(str(source.with_suffix("")), native, selection_set)
                self._wait_for_export_file(str(source), native)
            finally:
                _release_selection_set(selection_set, self._wait_quiescent)
            if format_type == "BMP":
                cad_export.check_output(source)
                cad_export.render_metafile(source, path)

    def _strip_export_extension(self, filepath: str, format_type: str) -> str:
        root, ext = os.path.splitext(filepath)
        if ext.lower() == f".{format_type.lower()}":
            return root
        return filepath

    def _ensure_export_parent(self, filepath: str) -> None:
        parent = os.path.dirname(os.path.abspath(filepath))
        if parent:
            os.makedirs(parent, exist_ok=True)

    def _export_file_candidates(self, filepath: str, format_type: str) -> List[str]:
        export_path = self._strip_export_extension(filepath, format_type)
        root, ext = os.path.splitext(filepath)
        candidates = [filepath]
        if ext.lower() != f".{format_type.lower()}":
            candidates.append(f"{export_path}.{format_type.lower()}")
        candidates.append(export_path)
        return list(dict.fromkeys(candidates))

    def _wait_for_export_file(self, filepath: str, format_type: str) -> None:
        candidates = self._export_file_candidates(filepath, format_type)
        for _ in range(20):
            for candidate in candidates:
                if format_type.upper() in {"BMP", "WMF"}:
                    if image_artifacts.output_size(candidate):
                        return
                elif os.path.exists(candidate) and os.path.getsize(candidate) > 0:
                    return
            time.sleep(0.1)
        raise RuntimeError(
            "Export completed without creating a non-empty file. "
            f"Checked: {', '.join(candidates)}"
        )

    @staticmethod
    def _normalized_document_path(value: Any) -> str:
        raw = str(value or "").strip()
        return os.path.normcase(os.path.abspath(raw)) if raw else ""

    def _document_inventory(self, acad) -> tuple:
        """Read stable identities and attributes on the same application, without rebinding."""
        def read():
            documents = acad.Documents
            count = int(documents.Count)
            active = acad.ActiveDocument if count else None
            proxies = []
            rows = []
            for index in range(count):
                doc = documents.Item(index)
                proxies.append(doc)
                read_only = doc.ReadOnly
                if read_only is None:
                    raise RuntimeError("Cannot determine whether an open drawing is read-only.")
                rows.append({
                    "document_index": index,
                    "name": str(doc.Name or ""),
                    "full_name": self._normalized_document_path(doc.FullName),
                    "read_only": bool(read_only),
                    "saved": bool(doc.Saved),
                    "active": same_document(doc, active),
                })
            if acad is not self.acad or count != int(documents.Count):
                raise DocumentChangedError("Open drawings changed during inspection.")
            if count and (sum(row["active"] for row in rows) != 1 or not same_document(active, acad.ActiveDocument)):
                raise DocumentChangedError("Active drawing changed during inspection.")
            return active, proxies, rows

        # pywin32 may surface a rejected name lookup during activation as
        # AttributeError. Only these mandatory reads can be retried, once.
        return self._retry_com_call(
            read, mandatory_reads=(".Documents", ".ActiveDocument", ".Count", ".Item",
                                  ".Name", ".FullName", ".ReadOnly", ".Saved"),
        )

    def list_open_documents(self) -> Dict[str, Any]:
        """Enumerate real Application.Documents, including read-only copies."""
        self._ensure_connected()
        if self.acad is None:
            return {
                "success": False,
                "message": "AutoCAD is not running.",
                "com_error": self.last_com_error,
                "documents": [],
            }
        try:
            self.doc, _, documents = self._document_inventory(self.acad)
            return {"success": True, "documents": documents, "count": len(documents)}
        except Exception as exc:
            self.last_com_error = classify_com_error(exc)
            return {
                "success": False,
                "message": f"Document enumeration failed: {exc}",
                "com_error": self.last_com_error,
                "documents": [],
            }

    def get_drawing_lock_status(self, filepath: str) -> Dict[str, Any]:
        path = os.path.abspath(os.fspath(filepath))
        normalized = self._normalized_document_path(path)
        listed = self.list_open_documents()
        open_documents = [
            item for item in listed.get("documents", [])
            if item.get("full_name") == normalized
        ]
        result: Dict[str, Any] = {
            "success": True,
            "path": normalized,
            "exists": os.path.exists(path),
            "open_in_autocad": bool(open_documents),
            "open_documents": open_documents,
            "dwl_files": [
                str(candidate) for candidate in (path + ".dwl", os.path.splitext(path)[0] + ".dwl",
                                                 path + ".dwl2", os.path.splitext(path)[0] + ".dwl2")
                if os.path.exists(candidate)
            ],
            "locked": False,
            "lock_source": None,
        }
        result["dwl_files"] = list(dict.fromkeys(result["dwl_files"]))
        if result["exists"]:
            try:
                descriptor = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0))
                os.close(descriptor)
            except OSError as exc:
                if getattr(exc, "winerror", None) in {32, 33} or getattr(exc, "errno", None) in {13, 26, 32, 33}:
                    result["locked"] = True
                    result["lock_source"] = "windows_sharing_violation"
                else:
                    result["lock_probe_error"] = str(exc)
        if open_documents and not result["locked"]:
            result["lock_source"] = "autocad_open_document"
        result["can_replace"] = bool(
            result["exists"] and not result["locked"] and not open_documents
            and not result["dwl_files"] and listed.get("success") and not result.get("lock_probe_error")
        )
        return result

    def close_drawing(self, save: bool = False,
                      filepath: Optional[str] = None) -> Dict[str, Any]:
        """Close the active document or exactly one document selected by full path."""
        self._ensure_connected()
        acad = self.acad
        if acad is None:
            return {"success": False, "message": "AutoCAD is not running.", "error_code": "not_running"}
        try:
            self.doc, proxies, documents = self._document_inventory(acad)
        except Exception as exc:
            self.last_com_error = classify_com_error(exc)
            return {"success": False, "message": f"Cannot identify the drawing to close: {exc}",
                    "error_code": "document_inspection_failed", "com_error": self.last_com_error}
        if not documents:
            return {"success": False, "message": "No drawing is open.", "error_code": "no_open_document"}
        if filepath:
            normalized = self._normalized_document_path(filepath)
            matches = [row for row in documents if row["full_name"] == normalized]
            if len(matches) != 1:
                return {
                    "success": False,
                    "message": (f"Multiple open documents match full path: {normalized}" if matches
                                else f"No open document matches full path: {normalized}"),
                    "error_code": "ambiguous_document_path" if matches else "document_path_not_open",
                    "documents": documents,
                }
            selected = matches[0]
        else:
            selected = next(row for row in documents if row["active"])
        document = proxies[selected["document_index"]]
        closed_info = {key: selected[key] for key in ("name", "full_name", "read_only")}
        if save and closed_info["read_only"]:
            return {
                "success": False,
                "message": "Read-only document was not saved or closed; close it with save=False.",
                "error_code": "read_only_document",
                "document": closed_info,
            }
        try:
            document.Close(bool(save))
        except Exception as exc:
            self.last_com_error = classify_com_error(exc)
            return {
                "success": False,
                "message": f"关闭失败: {exc}",
                "com_error": self.last_com_error,
                "document": closed_info,
            }

        # The method has returned. Distinguish a failed inspection from positive
        # evidence that the same native document is still in the collection.
        post_close_error: Optional[Dict[str, Any]] = None
        remaining: List[Dict[str, Any]] = []
        # Never replay Close or bind a different instance to verify its result.
        self.doc = None
        try:
            self.doc, proxies, remaining = self._document_inventory(acad)
            if any(same_document(document, doc) for doc in proxies):
                return {
                    "success": False,
                    "message": "AutoCAD still lists the same document after Close. Inspect before retrying.",
                    "error_code": "document_still_open",
                    "close_verified": False,
                    "document": closed_info,
                }
        except Exception as exc:
            post_close_error = classify_com_error(exc)
            self.last_com_error = post_close_error
        result: Dict[str, Any] = {
            "success": True,
            "message": f"已关闭图纸: {closed_info['full_name'] or closed_info['name']}",
            "closed_document": closed_info,
            "remaining_document_count": len(remaining) if post_close_error is None else None,
            "documents": remaining,
            "close_verified": post_close_error is None,
        }
        if post_close_error is not None:
            result["message"] = (
                "Close returned but could not be verified. Inspect the open documents before retrying. "
                f"Readback failed: {post_close_error['message']}"
            )
            result["warnings"] = [
                "Post-close document refresh or enumeration failed."
            ]
            result["post_close_com_error"] = post_close_error
        else:
            self._unsaved.discard(document)
        return result

    # ── Document Information ─────────────────────────────────

    @require_document
    def get_document_info(self) -> Dict[str, Any]:
        try:
            info = self._read_document_snapshot()
            if info["full_name"] == "":
                info["unsaved_drawing_id"] = self._unsaved.identify(self.doc)
            return info
        except Exception as exc:
            return {"error": str(exc)}

    def _read_document_snapshot(self) -> Dict[str, Any]:
        """Read the snapshot as one unit. Retry once on the same drawing after a redraw."""
        original = self.doc
        try:
            return self._document_snapshot()
        except Exception as exc:
            self.last_com_error = classify_com_error(exc)
            # During REGEN the dynamic pywin32 wrapper can swallow
            # RPC_E_CALL_REJECTED and report "<unknown>.SummaryInfo".
            # Restrict this recovery to the read-only document snapshot.
            hidden = isinstance(exc, AttributeError) and str(exc).endswith((
                ".SummaryInfo", ".Name", ".Path", ".FullName", ".Saved", ".ReadOnly",
                ".Count", ".ModelSpace", ".Blocks", ".Layers", ".TextStyles", ".DimStyles",
                ".Title", ".Subject", ".Author", ".Comments", ".Keywords", ".GetVariable",
                ".ActiveLayer", ".ActiveTextStyle", ".ActiveDimStyle",
            ))
            if not (hidden or self.last_com_error["retryable"]):
                raise
            if not self._wait_quiescent(timeout=2.0):
                raise
            if self.doc is not original or not same_document(original, self.acad.ActiveDocument):
                raise DocumentChangedError("Active drawing changed during the document read.") from exc
            return self._document_snapshot()

    def _document_snapshot(self) -> Dict[str, Any]:
        summary = self.doc.SummaryInfo
        return {
            "name": self.doc.Name,
            "path": self.doc.Path,
            "full_name": self.doc.FullName,
            "saved": self.doc.Saved,
            "read_only": self.doc.ReadOnly,
            "entity_count": self.doc.ModelSpace.Count,
            "blocks_count": self.doc.Blocks.Count,
            "layers_count": self.doc.Layers.Count,
            "text_styles_count": self.doc.TextStyles.Count,
            "dim_styles_count": self.doc.DimStyles.Count,
            "title": summary.Title if summary else "",
            "subject": summary.Subject if summary else "",
            "author": summary.Author if summary else "",
            "comments": summary.Comments if summary else "",
            "keywords": summary.Keywords if summary else "",
            "units": self.doc.GetVariable("INSUNITS") if hasattr(self.doc, 'GetVariable') else -1,
            "limits": self._get_limits(),
            "active_layer": self.doc.ActiveLayer.Name,
            "active_text_style": self.doc.ActiveTextStyle.Name,
            "active_dim_style": self.doc.ActiveDimStyle.Name,
        }

    def _get_limits(self) -> Dict[str, List[float]]:
        try:
            return {
                "min": list(self.doc.Limits[:2]),
                "max": list(self.doc.Limits[2:]),
            }
        except Exception:
            return {"min": [0,0], "max": [0,0]}

    @require_document
    def get_variable(self, name: str) -> Any:
        try:
            return self.doc.GetVariable(name)
        except Exception as e:
            return {"success": False, "message": f"获取变量失败: {e}"}

    @require_document
    def set_variable(self, name: str, value: Any) -> Dict[str, Any]:
        """Use the variable's native type and never retry an ambiguous COM write."""
        from decimal import Decimal, InvalidOperation

        def numeric(raw):
            try:
                number = Decimal(str(raw))
            except InvalidOperation:
                raise ValueError("需要有限数字") from None
            if not number.is_finite():
                raise ValueError("需要有限数字")
            return number

        def real(raw):
            number = numeric(raw)
            converted = float(number)
            if not math.isfinite(converted) or (converted == 0 and number != 0):
                raise ValueError("数字超出浮点数范围")
            return converted

        def matches(original, expected, actual):
            if isinstance(expected, tuple):
                return (
                    isinstance(actual, (tuple, list)) and len(actual) == len(expected)
                    and all(matches(*item) for item in zip(original, expected, actual))
                )
            if isinstance(expected, float):
                # Allow round-off, but never mistake an ignored change for success.
                return type(actual) in (float, int) and (
                    actual == expected or (actual != original and math.isclose(actual, expected, rel_tol=1e-12))
                )
            if type(actual) is not type(expected):
                return False
            # AutoCAD returns the registered spelling of symbol names. Free
            # text such as DIMPOST and USERS1 must still match exactly.
            if isinstance(expected, str) and name.upper() in {
                "CLAYER", "CELTYPE", "CECOLOR", "CTAB", "CANNOSCALE", "CMLSTYLE", "CTABLESTYLE",
                "CMLEADERSTYLE", "TEXTSTYLE", "DIMTXSTY", "DIMLAYER", "DIMBLK", "DIMBLK1",
                "DIMBLK2", "DIMLDRBLK", "DIMLTYPE", "DIMLTEX1", "DIMLTEX2", "HPLAYER", "HPNAME",
            }:
                return actual.casefold() == expected.casefold()
            return actual == expected

        attempted = False
        doc = self.doc
        try:
            original = self._retry_com_call(lambda: doc.GetVariable(name))
            if isinstance(original, str):
                if not isinstance(value, str):
                    real(value)
                expected = str(value)
            elif isinstance(original, bool):
                key = str(value).strip().lower()
                flag = int(key == "true") if key in {"false", "true"} else numeric(value)
                if flag not in (0, 1):
                    raise ValueError("布尔变量仅支持 0、1、false 或 true")
                expected = bool(flag)
            elif isinstance(original, int):
                number = numeric(value)
                if not (-(2**63) <= number < 2**63 and number == number.to_integral_value()):
                    raise ValueError("需要有限整数")
                expected = int(number)
            elif isinstance(original, float):
                expected = real(value)
            elif isinstance(original, (tuple, list)):
                point = getattr(value, "value", value)
                if not isinstance(point, (tuple, list)) or len(point) != len(original):
                    raise ValueError("坐标维数不匹配")
                expected = tuple(real(v) for v in point)
            else:
                raise ValueError("无法确认系统变量的原始类型")

            argument = to_variant_array(list(expected)) if isinstance(expected, tuple) else expected
            check_document(self._retry_com_call(lambda: self.acad.ActiveDocument))
            attempted = True
            doc.SetVariable(name, argument)
            actual = self._retry_com_call(lambda: doc.GetVariable(name))
            check_document(self._retry_com_call(lambda: self.acad.ActiveDocument))
            if not matches(original, expected, actual):
                raise ValueError("读回值与请求不一致")
            return {"success": True, "message": f"已设置 {name} = {actual}"}
        except Exception as e:
            detail = "写入结果未确认，请先重新读取" if attempted else "未写入"
            return {"success": False, "message": f"设置变量失败: {e}。{detail}"}

    # ── Drawing Primitives ──────────────────────────────────

    @document_write
    def add_line(self, x1: float, y1: float, x2: float, y2: float,
                 z1: float = 0.0, z2: float = 0.0) -> Any:
        start = to_variant_point(x1, y1, z1)
        end = to_variant_point(x2, y2, z2)
        return self.doc.ModelSpace.AddLine(start, end)

    @document_write
    def add_circle(self, cx: float, cy: float, radius: float) -> Any:
        center = to_variant_point(cx, cy, 0)
        return self.doc.ModelSpace.AddCircle(center, radius)

    @document_write
    def add_arc(self, cx: float, cy: float, radius: float,
                start_angle_deg: float, end_angle_deg: float) -> Any:
        center = to_variant_point(cx, cy, 0)
        start_rad = start_angle_deg * math.pi / 180.0
        end_rad = end_angle_deg * math.pi / 180.0
        return self.doc.ModelSpace.AddArc(center, radius, start_rad, end_rad)

    @document_write
    def add_ellipse(self, cx: float, cy: float, major_axis: Tuple[float, float],
                    radius_ratio: float) -> Any:
        center = to_variant_point(cx, cy, 0)
        major = to_variant_point(major_axis[0], major_axis[1], 0)
        return self.doc.ModelSpace.AddEllipse(center, major, radius_ratio)

    @document_write
    def add_ellipse_arc(self, cx: float, cy: float, major_axis: Tuple[float, float],
                        radius_ratio: float, start_angle_deg: float,
                        end_angle_deg: float) -> Any:
        ell = self.add_ellipse(cx, cy, major_axis, radius_ratio)
        start_rad = start_angle_deg * math.pi / 180.0
        end_rad = end_angle_deg * math.pi / 180.0
        try:
            ell.StartParameter = start_rad
            ell.EndParameter = end_rad
        except Exception:
            ell.StartAngle = start_rad
            ell.EndAngle = end_rad
        return ell

    @document_write
    def add_polyline(self, points: List[float], closed: bool = False) -> Any:
        pt_array = to_variant_array(points)
        pline = self.doc.ModelSpace.AddLightWeightPolyline(pt_array)
        return self._finish_polyline(pline, closed)

    @document_write
    def add_polyline_3d(self, points: List[float], closed: bool = False) -> Any:
        """points: [x1,y1,z1, x2,y2,z2, ...] (flat list of triplets)"""
        pt_array = to_variant_array(points)
        pline = self.doc.ModelSpace.Add3DPoly(pt_array)
        return self._finish_polyline(pline, closed)

    def _finish_polyline(self, pline: Any, closed: bool) -> Any:
        if pline is None:
            raise RuntimeError("No polyline returned by AutoCAD. Rescan before retrying.")
        self._record_write()
        try:
            pline.Closed = closed
            actual = self._retry_com_call(lambda: pline.Closed)
            # VARIANT_BOOL can also be exposed as -1/0 by an automation bridge.
            if type(actual) not in (int, bool) or actual not in (-1, 0, 1) or bool(actual) != closed:
                raise ValueError(f"Closed readback mismatch. Expected {closed}, got {actual!r}.")
        except Exception as exc:
            handle = com_get(pline, "Handle", "unknown")
            raise RuntimeError(f"Polyline {handle} was created. Inspect Closed before retrying. {exc}") from exc
        return pline

    # ── Polyline Vertex Operations ─────────────────────────

    def _get_polyline(self, handle: str) -> Optional[Any]:
        """Get entity and verify it's a polyline."""
        ent = self._get_entity(handle)
        if ent is None:
            return None
        if ent.ObjectName not in ("AcDbPolyline", "AcDb2dPolyline", "AcDb3dPolyline"):
            return None
        return ent

    @document_write
    def polyline_set_bulge(self, handle: str, index: int, bulge: float) -> Dict[str, Any]:
        """Set the bulge factor at a vertex. bulge=0 means straight, positive=CCW arc, negative=CW arc."""
        pline = self._get_polyline(handle)
        if pline is None:
            return {"success": False, "message": f"未找到多段线: {handle}"}
        if pline.ObjectName == "AcDb3dPolyline":
            return {"success": False, "message": "三维多段线不支持顶点凸度或线宽。"}
        try:
            if not math.isfinite(bulge) or index < 0:
                raise ValueError("Invalid index or bulge.")
            pline.SetBulge(index, float(bulge))
            if not math.isclose(pline.GetBulge(index), bulge, abs_tol=1e-12):
                raise RuntimeError("Bulge readback mismatch.")
            return {"success": True, "message": f"已设置顶点 {index} 凸度={bulge}",
                    "handle": handle, "index": index, "bulge": bulge}
        except Exception as e:
            return {"success": False, "message": f"设置凸度失败: {e}"}

    @require_document
    def polyline_get_bulge(self, handle: str, index: int) -> Dict[str, Any]:
        """Get the bulge factor at a vertex."""
        pline = self._get_polyline(handle)
        if pline is None:
            return {"success": False, "message": f"未找到多段线: {handle}"}
        if pline.ObjectName == "AcDb3dPolyline":
            return {"success": False, "message": "三维多段线不支持顶点凸度或线宽。"}
        try:
            bulge = pline.GetBulge(index)
            return {"success": True, "handle": handle, "index": index, "bulge": bulge}
        except Exception as e:
            return {"success": False, "message": f"获取凸度失败: {e}"}

    @document_write
    def polyline_set_width(self, handle: str, seg_index: int,
                            start_width: float, end_width: float) -> Dict[str, Any]:
        """Set the start and end width of a polyline segment."""
        pline = self._get_polyline(handle)
        if pline is None:
            return {"success": False, "message": f"未找到多段线: {handle}"}
        if pline.ObjectName == "AcDb3dPolyline":
            return {"success": False, "message": "三维多段线不支持顶点凸度或线宽。"}
        try:
            if seg_index < 0 or not all(math.isfinite(w) and w >= 0 for w in (start_width, end_width)):
                raise ValueError("Invalid index or segment widths.")
            pline.SetWidth(seg_index, float(start_width), float(end_width))
            sw, ew = pline.GetWidth(seg_index)
            if not math.isclose(sw, start_width, abs_tol=1e-12) or not math.isclose(ew, end_width, abs_tol=1e-12):
                raise RuntimeError("Segment width readback mismatch.")
            return {"success": True,
                    "message": f"已设置段 {seg_index} 宽度: {start_width}→{end_width}",
                    "handle": handle}
        except Exception as e:
            return {"success": False, "message": f"设置宽度失败: {e}"}

    @require_document
    def polyline_get_width(self, handle: str, seg_index: int) -> Dict[str, Any]:
        """Get the start and end width of a polyline segment (returns start,end)."""
        pline = self._get_polyline(handle)
        if pline is None:
            return {"success": False, "message": f"未找到多段线: {handle}"}
        if pline.ObjectName == "AcDb3dPolyline":
            return {"success": False, "message": "三维多段线不支持顶点凸度或线宽。"}
        try:
            sw = pline.GetWidth(seg_index)  # returns tuple (startWidth, endWidth)
            return {"success": True, "handle": handle, "start_width": sw[0], "end_width": sw[1]}
        except Exception as e:
            return {"success": False, "message": f"获取宽度失败: {e}"}

    @document_write
    def polyline_add_vertex(self, handle: str, index: int,
                             x: float, y: float) -> Dict[str, Any]:
        """Add a vertex to an LWPOLYLINE at the given index."""
        pline = self._get_polyline(handle)
        if pline is None:
            return {"success": False, "message": f"未找到多段线: {handle}"}
        if pline.ObjectName != "AcDbPolyline":
            return {"success": False, "message": "插入顶点只支持轻量二维多段线 (AcDbPolyline)。"}
        try:
            count = len(pline.Coordinates) // 2
            if index == -1:
                index = count
            if not 0 <= index <= count or not math.isfinite(x) or not math.isfinite(y):
                raise ValueError("Invalid vertex index or point.")
            pt = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8,
                                         [float(x), float(y)])
            pline.AddVertex(index, pt)
            points = pline.Coordinates
            if len(points) != 2 * (count + 1) or not all(
                math.isclose(points[2 * index + i], value, abs_tol=1e-12) for i, value in enumerate((x, y))
            ):
                raise RuntimeError("Inserted vertex readback mismatch.")
            return {"success": True,
                    "message": f"已在位置 {index} 添加顶点 ({x},{y})",
                    "handle": handle}
        except Exception as e:
            return {"success": False, "message": f"添加顶点失败: {e}"}

    @document_write
    def polyline_constant_width(self, handle: str,
                                  width: Optional[float] = None) -> Dict[str, Any]:
        """Get or set the polyline's constant width. Pass None to get, a float to set."""
        pline = self._get_polyline(handle)
        if pline is None:
            return {"success": False, "message": f"未找到多段线: {handle}"}
        if pline.ObjectName == "AcDb3dPolyline":
            return {"success": False, "message": "三维多段线不支持顶点凸度或线宽。"}
        try:
            if width is None:
                return {"success": True, "handle": handle,
                        "constant_width": pline.ConstantWidth}
            if not math.isfinite(width) or width < 0:
                raise ValueError("Width must be a finite nonnegative number.")
            pline.ConstantWidth = float(width)
            if not math.isclose(pline.ConstantWidth, width, abs_tol=1e-12):
                raise RuntimeError("Constant width readback mismatch.")
            return {"success": True,
                    "message": f"已设置多段线统一宽度={width}",
                    "handle": handle, "constant_width": width}
        except Exception as e:
            return {"success": False, "message": f"操作失败: {e}"}

    @require_document
    def polyline_num_vertices(self, handle: str) -> Dict[str, Any]:
        """Get the number of vertices in a polyline."""
        pline = self._get_polyline(handle)
        if pline is None:
            return {"success": False, "message": f"未找到多段线: {handle}"}
        try:
            return {"success": True, "handle": handle, "vertices": len(polyline_geometry.vertices(pline))}
        except Exception as e:
            return {"success": False, "message": f"获取顶点数失败: {e}"}

    @require_document
    def polyline_get_point_at_param(self, handle: str,
                                       param: float) -> Dict[str, Any]:
        """Get 3D point on polyline at parameter."""
        pline = self._get_polyline(handle)
        if pline is None:
            return {"success": False, "message": f"未找到多段线: {handle}"}
        try:
            point = polyline_geometry.point_at_parameter(pline, float(param))
            if pline.ObjectName != "AcDb3dPolyline":
                point = self._scan_ocs_points_to_wcs(
                    [point], step=2, normal=pline.Normal, elevation=pline.Elevation
                )[0]
            return {"success": True, "point": list(point)}
        except Exception as e:
            return {"success": False, "message": f"获取点失败: {e}"}

    @require_document
    def polyline_get_segment_type(self, handle: str,
                                     index: int) -> Dict[str, Any]:
        """Get segment type. 0=line, 1=arc."""
        pline = self._get_polyline(handle)
        if pline is None:
            return {"success": False, "message": f"未找到多段线: {handle}"}
        try:
            count = len(polyline_geometry.vertices(pline))
            seg_name = "arc" if polyline_geometry.segment_bulge(pline, index, count) else "line"
            return {"success": True, "handle": handle, "index": index, "type": seg_name}
        except Exception as e:
            return {"success": False, "message": f"获取段类型失败: {e}"}

    @document_write
    def add_rectangle(self, x1: float, y1: float, x2: float, y2: float) -> Any:
        pts = [x1, y1, x2, y1, x2, y2, x1, y2]
        return self.add_polyline(pts, closed=True)

    @document_write
    def add_polygon(self, cx: float, cy: float, radius: float, sides: int) -> Any:
        pts = []
        for i in range(sides):
            angle = 2 * math.pi * i / sides - math.pi / 2
            pts.append(cx + radius * math.cos(angle))
            pts.append(cy + radius * math.sin(angle))
        return self.add_polyline(pts, closed=True)

    @staticmethod
    def _unit_direction(vector):
        if len(vector) != 3 or not all(map(math.isfinite, vector)):
            raise ValueError("Expected three finite direction components.")
        length = math.hypot(*vector)
        if not length or not math.isfinite(length):
            raise ValueError("Expected a nonzero finite direction.")
        return tuple(v / length for v in vector)

    @classmethod
    def _check_direction(cls, name, actual, expected, *, bidirectional=False):
        """AutoCAD can store a unit vector, with either orientation for an XLine."""
        unit = cls._unit_direction(actual)
        target = cls._unit_direction(expected)
        if math.dist(unit, target) <= 1e-9:
            return
        if bidirectional and math.dist(unit, tuple(-v for v in target)) <= 1e-9:
            return
        raise ValueError(f"{name} readback mismatch.")

    def add_spline(self, points: List[Tuple[float, float, float]],
                   start_tangent: Optional[Tuple[float,float,float]] = None,
                   end_tangent: Optional[Tuple[float,float,float]] = None) -> Any:
        result = self._create_spline_with_geometry(points, start_tangent, end_tangent)
        return result if isinstance(result, dict) else result[0]

    @document_write
    def _create_spline_with_geometry(self, points, start_tangent, end_tangent):
        flat = [v for p in points for v in (float(p[0]), float(p[1]), float(p[2]) if len(p) > 2 else 0.0)]
        if len(flat) < 6 or not all(map(math.isfinite, flat)):
            raise ValueError("Expected at least two finite spline fit points.")
        start = start_tangent if start_tangent is not None else (0, 0, 0)
        end = end_tangent if end_tangent is not None else (0, 0, 0)
        for tangent in (start, end):
            if len(tangent) != 3 or not all(map(math.isfinite, tangent)):
                raise ValueError("Expected three finite tangent components.")
        spline = self.doc.ModelSpace.AddSpline(to_variant_array(flat), to_variant_point(*start), to_variant_point(*end))
        if spline is None:
            raise RuntimeError("No spline returned by AutoCAD. Rescan before retrying.")
        self._record_write()
        try:
            fit = self._retry_com_call(lambda: spline.FitPoints)
            if (len(fit) != len(flat) or not all(map(math.isfinite, fit))
                    or any(abs(a - b) > 1e-7 for a, b in zip(fit, flat))):
                raise ValueError("FitPoints readback mismatch.")
            closed = bool(self._retry_com_call(lambda: spline.Closed))

            def read_tangent(name, requested):
                # A zero vector lets AutoCAD choose the tangent at just this end.
                if not any(requested):
                    return None
                actual = self._retry_com_call(lambda: getattr(spline, name))
                self._check_direction(name, actual, requested)
                return list(actual)

            return spline, {
                "fit_points": [tuple(fit[i:i + 3]) for i in range(0, len(fit), 3)],
                "start_tangent": read_tangent("StartTangent", start),
                "end_tangent": read_tangent("EndTangent", end),
                "closed": closed,
                "is_closed": closed,
            }
        except Exception as exc:
            handle = com_get(spline, "Handle", "unknown")
            raise RuntimeError(f"Spline {handle} was created. Inspect it before retrying. {exc}") from exc

    @document_write
    def add_point(self, x: float, y: float, z: float = 0.0) -> Any:
        pt = to_variant_point(x, y, z)
        return self.doc.ModelSpace.AddPoint(pt)

    def add_ray(self, origin: Tuple[float,float,float],
                direction: Tuple[float,float,float]) -> Any:
        result = self._create_construction_line(*self._construction_points(origin, direction, ray=True), ray=True)
        return result if isinstance(result, dict) else result[0]

    def add_xline(self, pt1: Tuple[float,float,float],
                  pt2: Tuple[float,float,float]) -> Any:
        result = self._create_construction_line(*self._construction_points(pt1, pt2, ray=False), ray=False)
        return result if isinstance(result, dict) else result[0]

    @classmethod
    def _construction_points(cls, base, value, *, ray):
        """Both ActiveX methods take two WCS points. Only draw_ray accepts a vector."""
        if len(base) != 3 or len(value) != 3 or not all(map(math.isfinite, (*base, *value))):
            raise ValueError("Expected two finite XYZ triples.")
        through = tuple(a + b for a, b in zip(base, value)) if ray else value
        delta = tuple(b - a for a, b in zip(base, through))
        # Reject zero vectors and additions that lose direction at large offsets.
        cls._check_direction("Representable direction", delta, value if ray else delta)
        return base, through, delta

    @document_write
    def _create_construction_line(self, base, through, delta, *, ray):
        p1 = to_variant_point(*base)
        p2 = to_variant_point(*through)
        entity = self.doc.ModelSpace.AddRay(p1, p2) if ray else self.doc.ModelSpace.AddXline(p1, p2)
        kind = "AcDbRay" if ray else "AcDbXline"
        if entity is None:
            raise RuntimeError(f"No {kind} returned by AutoCAD. Rescan before retrying.")
        self._record_write()
        try:
            if self._retry_com_call(lambda: entity.ObjectName).casefold() != kind.casefold():
                raise ValueError("ObjectName readback mismatch.")
            point = list(self._retry_com_call(lambda: entity.BasePoint))
            if len(point) != 3 or not all(map(math.isfinite, point)) or math.dist(point, base) > 1e-7:
                raise ValueError("BasePoint readback mismatch.")
            vector = list(self._retry_com_call(lambda: entity.DirectionVector))
            self._check_direction("DirectionVector", vector, delta, bidirectional=not ray)
            if ray:
                return entity, {"origin": point, "direction": vector}
            second = list(self._retry_com_call(lambda: entity.SecondPoint))
            actual_delta = tuple(b - a for a, b in zip(point, second, strict=True))
            self._check_direction("SecondPoint", actual_delta, delta, bidirectional=True)
            return entity, {"point1": point, "point2": second}
        except Exception as exc:
            handle = com_get(entity, "Handle", "unknown")
            raise RuntimeError(f"{kind} {handle} was created. Inspect it before retrying. {exc}") from exc

    @document_write
    def add_mline(self, points: List[Tuple[float, float]]):
        """Add a multi-line. points: list of (x,y) tuples."""
        flat = []
        for p in points:
            flat.extend([float(p[0]), float(p[1]), 0.0])
        pts_array = to_variant_array(flat)
        return self.doc.ModelSpace.AddMLine(pts_array)

    @document_write
    def add_solid(self, pts: List[Tuple[float,float,float]]) -> Any:
        """Add a 2D solid (3 or 4 points)."""
        return self.doc.ModelSpace.AddSolid(
            to_variant_point(*pts[0]),
            to_variant_point(*pts[1]),
            to_variant_point(*pts[2]),
            to_variant_point(*pts[3]) if len(pts) > 3 else to_variant_point(*pts[2])
        )

    @document_write
    def add_donut(self, cx: float, cy: float, inner_radius: float,
                  outer_radius: float) -> List[Any]:
        """Draw the inner and outer circles of an annulus."""
        if not 0 < inner_radius < outer_radius:
            raise ValueError("Expected 0 < inner_radius < outer_radius.")
        center = to_variant_point(cx, cy, 0)
        inner = self.doc.ModelSpace.AddCircle(center, inner_radius)
        if inner is not None:
            self._record_write()
        outer = self.doc.ModelSpace.AddCircle(center, outer_radius)
        return [inner, outer]

    # ── Text & Annotation ───────────────────────────────────

    def add_text(self, text: str, x: float, y: float, height: float = 2.5,
                 rotation_deg: float = 0.0, z: float = 0.0) -> Any:
        result = self._create_text_with_geometry(text, x, y, height, rotation_deg, z=z)
        return result if isinstance(result, dict) else result[0]

    def add_mtext(self, text: str, x: float, y: float, width: float = 0.0,
                  height: float = 2.5, rotation_deg: float = 0.0) -> Any:
        result = self._create_text_with_geometry(text, x, y, height, rotation_deg, width=width)
        return result if isinstance(result, dict) else result[0]

    @staticmethod
    def _equivalent_text(expected: str, actual: str, multiline: bool) -> bool:
        """Allow native symbol and paragraph encodings. Keep inline formatting significant."""
        import re

        if not isinstance(actual, str):
            return False
        if expected == actual:
            return True

        def symbol(match):
            if match[1]:
                return chr(int(match[1], 16))
            if match[2]:
                return {"c": "∅", "d": "°", "p": "±"}[match[2].lower()]
            return match[0]  # An escaped backslash cannot introduce a Unicode escape.

        def normalized(value):
            if multiline:
                value = value.replace("\r\n", "\n").replace("\r", "\n").replace("\n", r"\P")
            return re.sub(r"\\\\|\\U\+([0-9a-fA-F]{4})|%%([cCdDpP])", symbol, value)

        return normalized(expected) == normalized(actual)

    @document_write
    def _create_text_with_geometry(self, text: str, x: float, y: float, height: float,
                                   rotation_deg: float, *, z: float = 0.0, width: Optional[float] = None):
        """Return the new native object and the same verified values used for the cache."""
        multiline = width is not None
        if not text or "\x00" in text:
            raise ValueError("Expected nonempty text without NULs.")
        if not all(map(math.isfinite, (x, y, z, height, rotation_deg))) or height <= 0:
            raise ValueError("Expected finite coordinates, a positive height and a finite angle.")
        if multiline:
            if not math.isfinite(width) or width < 0:
                raise ValueError("Expected a nonnegative finite MTEXT width.")
            text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", r"\P")
        pt = to_variant_point(x, y, z)
        angle = math.radians(rotation_deg % 360.0)
        if multiline:
            entity = self.doc.ModelSpace.AddMText(pt, width, text)
        else:
            entity = self.doc.ModelSpace.AddText(text, pt, height)
        if entity is None:
            raise RuntimeError("No text entity returned by AutoCAD. Rescan before retrying.")
        self._record_write()

        def number(name):
            value = self._retry_com_call(lambda: getattr(entity, name))
            if type(value) not in (float, int) or not math.isfinite(value):
                raise ValueError(f"Unreadable {name}.")
            return value

        try:
            if multiline:
                entity.Height = height
            if angle:
                entity.Rotation = angle
            # Retry reads in isolation, never AddText, AddMText or their setters.
            body = self._retry_com_call(lambda: entity.TextString)
            if not self._equivalent_text(text, body, multiline):
                raise ValueError("TextString readback mismatch.")
            size = number("Height")
            if not math.isclose(size, height, rel_tol=1e-9):
                raise ValueError("Height readback mismatch.")
            rotation = number("Rotation")
            if abs(math.remainder(rotation - angle, math.tau)) > 1e-9:
                raise ValueError("Rotation readback mismatch.")
            point = self._retry_com_call(lambda: entity.InsertionPoint)
            if (point is None or len(point) != 3 or not all(map(math.isfinite, point))
                    or math.dist(point, (x, y, z)) > 1e-7):
                raise ValueError("InsertionPoint readback mismatch.")
            geometry = {
                "text_string": body, "height": size, "rotation": math.degrees(rotation),
                "insertion_point": list(point),
            }
            if multiline:
                actual_width = number("Width")
                if actual_width < 0 or (width and not math.isclose(actual_width, width, rel_tol=1e-9)):
                    raise ValueError("Width readback mismatch.")
                geometry["width"] = actual_width
            return entity, geometry
        except Exception as exc:
            handle = com_get(entity, "Handle", "unknown")
            raise RuntimeError(f"Text {handle} was created. Inspect it before retrying. {exc}") from exc

    @document_write
    def add_leader(self, points: List[Tuple[float,float,float]],
                   annotation: Optional[str] = None,
                   arrowhead_type: int = 2) -> Any:
        """Add a straight leader with an arrow by default (acLineWithArrow)."""
        flat = []
        for p in points:
            flat.extend([float(p[0]), float(p[1]), float(p[2]) if len(p)>2 else 0.0])
        pts_array = to_variant_array(flat)
        # AddLeader expects an annotation object (or null), never a string.
        note = leader = None
        try:
            if annotation:
                note = self.doc.ModelSpace.AddMText(to_variant_point(*points[-1]), 0.0, annotation)
                self._record_write()
            leader = self.doc.ModelSpace.AddLeader(pts_array, note, arrowhead_type)
            self._record_write()
            if note is not None and str(leader.Annotation.Handle).upper() != str(note.Handle).upper():
                raise RuntimeError("Leader annotation readback failed.")
            return leader
        except Exception as exc:
            failures = []
            for entity in (leader, note):
                if entity is not None:
                    try:
                        entity.Delete()
                    except Exception as cleanup:
                        failures.append(str(cleanup))
            message = f"Leader creation failed. {exc}"
            if failures:
                message += f" Cleanup failed. {', '.join(failures)}"
            return {"success": False, "message": message}

    @document_write
    def add_mleader(self, text: str, points: List[Tuple[float,float,float]],
                    text_height: Optional[float] = None,
                    arrow_type: Optional[int] = None,
                    arrow_size: Optional[float] = None,
                    attachment_side: Optional[str] = None,
                    attachment_type: Optional[int] = None,
                    landing_length: Optional[float] = None,
                    text_direction: Optional[Any] = None,
                    text_rotation_deg: Optional[float] = None,
                    style_name: Optional[str] = None) -> Any:
        """Add a multileader with explicit, read-backable presentation controls."""
        try:
            flat = []
            for p in points:
                flat.extend([float(p[0]), float(p[1]), float(p[2]) if len(p)>2 else 0.0])
            pts_array = to_variant_array(flat)
            mleader = self.doc.ModelSpace.AddMLeader(pts_array, 0)
            if mleader is not None:
                self._record_write()
            if isinstance(mleader, (list, tuple)):
                mleader = next((item for item in mleader if hasattr(item, "Handle")), mleader[0])
            mleader.ContentType = 2  # MText content
            mleader.TextString = text
            assignments: List[Tuple[str, Any]] = []
            if style_name is not None:
                assignments.append(("StyleName", str(style_name)))
            if text_height is not None:
                if float(text_height) <= 0:
                    raise ValueError("text_height must be positive")
                assignments.append(("TextHeight", float(text_height)))
            if arrow_type is not None:
                assignments.append(("ArrowheadType", int(arrow_type)))
            if arrow_size is not None:
                if float(arrow_size) < 0:
                    raise ValueError("arrow_size must be non-negative")
                assignments.append(("ArrowheadSize", float(arrow_size)))
            if attachment_side is not None or attachment_type is not None:
                side = str(attachment_side or "both").lower()
                property_names = {
                    "left": ["TextLeftAttachmentType"],
                    "right": ["TextRightAttachmentType"],
                    "both": ["TextLeftAttachmentType", "TextRightAttachmentType"],
                }.get(side)
                if not property_names:
                    raise ValueError("attachment_side must be left, right, or both")
                for property_name in property_names:
                    assignments.append((property_name, int(attachment_type or 0)))
            if landing_length is not None:
                if float(landing_length) < 0:
                    raise ValueError("landing_length must be non-negative")
                assignments.append(("DoglegLength", float(landing_length)))
            if text_direction is not None:
                direction_map = {"left_to_right": 1, "right_to_left": 2, "ltr": 1, "rtl": 2}
                direction = direction_map.get(str(text_direction).lower(), text_direction)
                assignments.append(("TextDirection", int(direction)))
            if text_rotation_deg is not None:
                assignments.append(("TextRotation", float(text_rotation_deg) * math.pi / 180.0))
            for property_name, value in assignments:
                if not com_set(mleader, property_name, value):
                    raise RuntimeError(f"MLeader property is not writable: {property_name}")
            try:
                mleader.Update()
            except Exception:
                pass
            return mleader
        except Exception as e:
            return {"success": False, "message": f"多重引线失败: {e}"}

    @document_write
    def add_table(self, insert_point: Tuple[float,float,float],
                  rows: int, cols: int, row_height: float = 1.0,
                  col_width: float = 5.0, *, unmerge_title: bool = False,
                  cell_alignment: Optional[int] = None) -> Any:
        if type(unmerge_title) is not bool or (cell_alignment is not None and (
            type(cell_alignment) is not int or not 1 <= cell_alignment <= 9
        )):
            raise ValueError("Use a boolean unmerge_title and AcCellAlignment from 1 to 9.")
        pt = to_variant_point(*insert_point)
        table = self.doc.ModelSpace.AddTable(pt, rows, cols, row_height, col_width)
        if not unmerge_title and cell_alignment is None:
            return table
        self._record_write()
        handle = created_handle(table)
        phase, row, col = "identify_table", None, None
        try:
            table, actual_rows, actual_cols = self._table_target(handle)
            if (actual_rows, actual_cols) != (rows, cols):
                raise RuntimeError("Unexpected table shape after AddTable.")
            check_document(self._active_document())
            if unmerge_title and cols > 1:
                phase, row, col = "unmerge_title", 0, 0
                table.UnmergeCells(0, 0, 0, cols - 1)
            if cell_alignment is not None:
                phase = "set_alignment"
                for row in range(rows):
                    check_document(self._active_document())
                    for col in range(cols):
                        table.SetCellAlignment(row, col, cell_alignment)
            phase, row, col = "update", None, None
            table.Update()
            if unmerge_title:
                phase, row = "verify_title", 0
                for col in range(cols):
                    merged = self._retry_com_call(lambda: table.IsMergedCell(0, col))
                    # Generated wrappers return the BOOL followed by four output indices.
                    if isinstance(merged, tuple) and len(merged) == 5:
                        merged = merged[0]
                    if not isinstance(merged, int) or merged != 0:
                        raise RuntimeError("Could not confirm an unmerged title cell.")
            if cell_alignment is not None:
                phase = "verify_alignment"
                for row in range(rows):
                    for col in range(cols):
                        actual = self._retry_com_call(lambda: table.GetCellAlignment(row, col))
                        if type(actual) is not int or actual != cell_alignment:
                            raise RuntimeError("Cell alignment readback mismatch.")
            check_document(self._active_document())
            return {"success": True, "handle": handle}
        except Exception as exc:
            return {"success": False, "handle": handle, "phase": phase, "row": row, "column": col,
                    "message": str(exc), "replay_allowed": False}

    @staticmethod
    def _boxes_overlap(first: Optional[List[float]], second: Optional[List[float]]) -> bool:
        if not first or not second:
            return False
        return not (
            first[2] <= second[0] or second[2] <= first[0]
            or first[3] <= second[1] or second[3] <= first[1]
        )

    def _table_target(self, handle: str):
        key = handle.strip().upper()
        table = self._retry_com_call(lambda: self.doc.HandleToObject(key))
        if table.ObjectName != "AcDbTable" or table.Handle.upper() != key:
            raise ValueError(f"Expected an AcDbTable with handle {key}.")
        rows, columns = table.Rows, table.Columns
        if any(type(n) is not int or n <= 0 for n in (rows, columns)):
            raise ValueError("Cannot verify the table row and column counts.")
        return table, rows, columns

    @staticmethod
    def _table_measure(value, name, *, allow_zero=False):
        if (type(value) not in (float, int) or not math.isfinite(value)
                or value < 0 or (value == 0 and not allow_zero)):
            raise ValueError(f"Invalid table {name}: {value!r}.")
        return float(value)

    @staticmethod
    def _table_matches(actual, expected):
        return actual is not None and math.isclose(actual, expected, rel_tol=1e-9, abs_tol=1e-6)

    def _check_table_measure(self, getter, expected, label, *, allow_zero=False):
        try:
            observed = self._table_measure(self._retry_com_call(getter), label, allow_zero=allow_zero)
        except Exception as exc:
            raise RuntimeError(f"Cannot verify {label}: {exc}") from exc
        if not self._table_matches(observed, expected):
            raise RuntimeError(f"{label} readback mismatch: {observed} vs {expected}.")
        return observed

    def _table_text_targets(
        self, table: Any, rows: int, requested: dict[int, tuple[str, float]]
    ) -> tuple[dict[int, tuple[str, float]], list[str]]:
        """Resolve native row types before writing. A two-row table can lack a data row."""
        missing = set(requested)
        if not missing:
            return {}, []
        # Do not infer roles from row indices. A style can suppress titles or headers.
        for index in range(rows):
            try:
                kind = self._retry_com_call(lambda index=index: table.GetRowType(index))
            except Exception as exc:
                raise RuntimeError(f"Cannot verify GetRowType for row {index}: {exc}") from exc
            if type(kind) is not int or kind not in (1, 2, 4):
                raise RuntimeError(f"Unknown table row type {kind!r} at row {index}.")
            missing.discard(kind)
            if not missing:
                break
        selected = {kind: size for kind, size in requested.items() if kind not in missing}
        skipped = [name for kind, (name, _) in requested.items() if kind in missing]
        if not selected:
            raise ValueError(f"No matching table rows for requested text heights: {', '.join(skipped)}.")
        return selected, skipped

    def _table_layout(self, table, handle: str, rows: int, columns: int,
                      check_collisions: bool = True) -> Dict[str, Any]:
        warnings: List[str] = []

        def measure(index, row):
            try:
                value = self._retry_com_call(
                    lambda: table.GetRowHeight(index) if row else table.GetColumnWidth(index)
                )
                return self._table_measure(value, "row height" if row else "column width")
            except Exception as exc:
                warnings.append(f"Cannot read {'row' if row else 'column'} {index}: {exc}")
                return None

        row_heights = [measure(i, True) for i in range(rows)]
        column_widths = [measure(i, False) for i in range(columns)]
        bbox = self._scan_bbox(table)
        if not bbox or not all(map(math.isfinite, bbox)):
            warnings.append("Cannot verify the table bounding box.")
            bbox = None
        complete = not warnings
        collisions: List[Dict[str, Any]] = []
        if check_collisions and bbox:
            try:
                model_space = self.doc.ModelSpace
                for index in range(int(model_space.Count)):
                    try:
                        entity = model_space.Item(index)
                        entity_handle = entity.Handle
                        object_name = entity.ObjectName
                        if entity_handle.upper() == handle.strip().upper() or object_name not in {
                            "AcDbText", "AcDbMText", "AcDbTable", "AcDbBlockReference"
                        }:
                            continue
                        other_bbox = self._scan_bbox(entity)
                        if not other_bbox or not all(map(math.isfinite, other_bbox)):
                            warnings.append(f"Cannot check the bounding box of {entity_handle}.")
                            continue
                        if not self._boxes_overlap(bbox, other_bbox):
                            continue
                        identity = " ".join([
                            str(com_get(entity, "TextString", "") or ""),
                            str(com_get(entity, "Name", "") or ""),
                            str(com_get(entity, "EffectiveName", "") or ""),
                            str(com_get(entity, "Layer", "") or ""),
                        ]).casefold()
                        if "技术要求" in identity or "technical requirement" in identity:
                            role = "technical_requirements"
                        elif "title" in identity or "标题" in identity:
                            role = "title_block"
                        elif "bom" in identity or "明细" in identity:
                            role = "bill_of_materials"
                        elif object_name == "AcDbTable":
                            role = "table"
                        else:
                            role = "annotation"
                        collisions.append({
                            "handle": entity_handle,
                            "entity_type": object_name,
                            "role": role,
                            "bbox": other_bbox,
                        })
                    except Exception as exc:
                        warnings.append(f"Nearby entity {index} collision read failed: {exc}")
            except Exception as exc:
                warnings.append(f"Table collision scan failed: {exc}")
        return {
            "actual_row_heights": row_heights,
            "actual_column_widths": column_widths,
            "bbox": bbox,
            "width": bbox[2] - bbox[0] if bbox else None,
            "height": bbox[3] - bbox[1] if bbox else None,
            "collisions": collisions,
            "collision_count": len(collisions),
            "layout_complete": complete,
            "collision_check_complete": not warnings if check_collisions else None,
            "layout_warnings": warnings,
        }

    @staticmethod
    def _table_auto_value(value, name):
        if not isinstance(value, int) or value not in (-1, 0, 1):
            raise ValueError(f"Invalid {name} value {value!r}.")
        return bool(value)

    def _set_auto_row_height(self, table, enabled: bool, details=None) -> bool:
        if not isinstance(enabled, bool):
            raise ValueError("auto_row_height must be a boolean.")
        for name in ("AutoRowHeight", "AutomaticRowHeight"):
            current = getattr(table, name, None)
            if current is None:
                continue
            if details is not None:
                details.update(auto_row_height_supported=True, auto_row_height_property=name)
            if self._table_auto_value(current, name) == enabled:
                return True
            if details is not None:
                details["write_attempted"] = True
            try:
                setattr(table, name, enabled)
            except Exception:
                record_document_write()
                raise
            self._record_write()
            if self._table_auto_value(getattr(table, name), name) != enabled:
                raise RuntimeError(f"{name} readback mismatch.")
            return True
        if details is not None:
            details["auto_row_height_supported"] = False
        return False

    def _table_auto_warning(self, table, layout, expected):
        if layout["auto_row_height_supported"] is False:
            layout["layout_warnings"].append(
                "AutoCAD has no automatic row-height switch. Fixed heights apply to this operation only. "
                "当前接口不支持持续切换自动行高。本次行高以 actual_row_heights 为准。"
            )
        elif layout["auto_row_height_supported"] is True:
            name = layout["auto_row_height_property"]
            current = getattr(table, name, None)
            if current is None:
                raise RuntimeError(f"Cannot verify {name} after Update.")
            if self._table_auto_value(current, name) != expected:
                raise RuntimeError(f"{name} readback mismatch after Update.")

    @require_document
    def get_table_layout(self, handle: str,
                         check_collisions: bool = True) -> Dict[str, Any]:
        try:
            table, rows, columns = self._table_target(handle)
            layout = self._table_layout(table, handle, rows, columns, check_collisions)
            if not layout["layout_complete"]:
                return {"success": False, "handle": handle, "message": layout["layout_warnings"][0], **layout}
            return {"success": True, "handle": handle, **layout}
        except Exception as exc:
            return {"success": False, "message": f"Failed to read table {handle}: {exc}"}

    @document_write
    def edit_table_cell(self, handle: str, row: int, col: int, text: str,
                        auto_row_height: Optional[bool] = None,
                        minimum_row_height: Optional[float] = None,
                        check_collisions: bool = True) -> Dict[str, Any]:
        details = {"handle": handle, "cell_text_matches": None, "auto_row_height_supported": None,
                   "write_attempted": False}
        try:
            table, rows, columns = self._table_target(handle)
            if not (type(row) is int and type(col) is int and 0 <= row < rows and 0 <= col < columns):
                raise ValueError(f"Cell [{row},{col}] is outside this {rows}x{columns} table.")
            if not isinstance(text, str) or "\x00" in text:
                raise ValueError("Expected table text without NULs.")
            if minimum_row_height is not None:
                self._table_measure(minimum_row_height, "minimum_row_height")
            if not callable(getattr(table, "GetText", None)):
                raise RuntimeError("GetText is unavailable. Cannot verify the cell before editing.")
            use_value = callable(getattr(table, "SetCellValue", None))
            if not use_value and not callable(getattr(table, "SetText", None)):
                raise RuntimeError("Neither SetCellValue nor SetText is available.")
            fixed = None
            if auto_row_height is False or minimum_row_height is not None:
                if not callable(getattr(table, "SetRowHeight", None)):
                    raise RuntimeError("SetRowHeight is unavailable. Cannot apply the requested height.")
                previous = self._table_measure(table.GetRowHeight(row), "row height")
                if auto_row_height is False:
                    fixed = max(previous, minimum_row_height or 0)

            def verify_text():
                details["cell_text_matches"] = None
                try:
                    observed = self._retry_com_call(lambda: table.GetText(row, col))
                except Exception as exc:
                    raise RuntimeError(f"Cannot verify GetText at [{row},{col}]: {exc}") from exc
                if not isinstance(observed, str):
                    raise RuntimeError(f"GetText returned no readable text at [{row},{col}].")
                details["cell_text_matches"] = self._equivalent_text(text, observed, True)
                if not details["cell_text_matches"]:
                    raise RuntimeError(f"GetText readback mismatch at [{row},{col}].")

            check_document(self.acad.ActiveDocument)
            if auto_row_height is not None:
                supported = self._set_auto_row_height(table, auto_row_height, details)
                if not supported and auto_row_height:
                    raise ValueError("Automatic row height is unavailable. Omit auto_row_height or use a fixed height.")
            # Both ActiveX methods return void. Never replay a setter if it raised.
            details["write_attempted"] = True
            if use_value:
                table.SetCellValue(row, col, text)
            else:
                table.SetText(row, col, text)
            self._record_write()
            table.Update()
            verify_text()
            target = fixed
            if target is None and minimum_row_height is not None:
                current = self._table_measure(table.GetRowHeight(row), "row height")
                if current < minimum_row_height:
                    target = float(minimum_row_height)
            if target is not None:
                table.SetRowHeight(row, target)
                table.Update()
                verify_text()
            details.update(self._table_layout(table, handle, rows, columns, check_collisions))
            self._table_auto_warning(table, details, auto_row_height)
            actual = details["actual_row_heights"][row]
            if actual is None and (fixed is not None or minimum_row_height is not None):
                raise RuntimeError(f"Cannot verify row {row} height.")
            if fixed is not None and not self._table_matches(actual, fixed):
                raise RuntimeError(f"Row {row} height {actual} did not match the fixed height {fixed}.")
            if minimum_row_height is not None and actual < minimum_row_height - 1e-6:
                raise RuntimeError(f"Row {row} did not retain minimum_row_height.")
            return {"success": True, "message": f"Edited table cell [{row},{col}]", **details}
        except Exception as exc:
            if details["write_attempted"]:
                record_document_write()
            hint = " Inspect the existing table before retrying." if details["write_attempted"] else ""
            return {"success": False, "message": f"Failed to edit table {handle}: {exc}{hint}", **details}

    @document_write
    def format_table(self, handle: str,
                     column_widths: Optional[List[float]] = None,
                     row_heights: Optional[List[float]] = None,
                     title_text_height: Optional[float] = None,
                     header_text_height: Optional[float] = None,
                     data_text_height: Optional[float] = None,
                     auto_row_height: Optional[bool] = None,
                     minimum_row_height: Optional[float] = None,
                     cell_margin_horizontal: Optional[float] = None,
                     cell_margin_vertical: Optional[float] = None,
                     check_collisions: bool = True) -> Dict[str, Any]:
        """Apply widths, text and margins first, then verify the resulting table."""
        details = {"handle": handle, "row_height_matches": None, "column_width_matches": None,
                   "auto_row_height_supported": None, "write_attempted": False}
        try:
            table, rows, columns = self._table_target(handle)
            widths = [self._table_measure(v, "column width") for v in column_widths or []]
            heights = [self._table_measure(v, "row height") for v in row_heights or []]
            if len(widths) > columns or len(heights) > rows:
                raise ValueError(f"Requested dimensions exceed this {rows}x{columns} table.")
            if minimum_row_height is not None:
                self._table_measure(minimum_row_height, "minimum_row_height")
            effective = [max(v, minimum_row_height or 0) for v in heights]
            details.update(column_widths=widths, row_heights=heights, effective_row_heights=effective)
            # AcRowType and AcCellMargin bit flags. Validate all options before the first setter.
            requested_text = {
                kind: (name, self._table_measure(value, "text height"))
                for kind, name, value in (
                    (2, "title", title_text_height), (4, "header", header_text_height), (1, "data", data_text_height)
                ) if value is not None
            }
            margins = [(side, self._table_measure(v, "margin", allow_zero=True)) for sides, v in (
                ((2, 8), cell_margin_horizontal), ((1, 4), cell_margin_vertical)
            ) if v is not None for side in sides]
            text_sizes, skipped = self._table_text_targets(table, rows, requested_text)
            if requested_text:
                details.update(actual_text_heights={}, skipped_text_heights=skipped)

            def cell_margins():
                if margins:
                    for row in range(rows):
                        for col in range(columns):
                            for side, value in margins:
                                yield row, col, side, value

            for needed, getter, setter in (
                (widths, "GetColumnWidth", "SetColumnWidth"),
                (heights or minimum_row_height, "GetRowHeight", "SetRowHeight"),
                (text_sizes, "GetTextHeight", "SetTextHeight"),
                (margins, "GetMargin", "SetMargin"),
            ):
                if needed and not callable(getattr(table, getter, None)):
                    raise RuntimeError(f"{getter} is unavailable. Cannot verify the requested format.")
                if needed and not callable(getattr(table, setter, None)):
                    raise RuntimeError(f"{setter} is unavailable. Cannot apply the requested format.")
            check_document(self.acad.ActiveDocument)
            if auto_row_height is not None:
                supported = self._set_auto_row_height(table, auto_row_height, details)
                if not supported and (auto_row_height or not heights):
                    raise ValueError("Automatic row height is unavailable. Supply explicit row_heights instead.")
            if widths or text_sizes or margins or heights:
                details["write_attempted"] = True
            for index, value in enumerate(widths):
                table.SetColumnWidth(index, value)
                self._record_write()
            for kind, (_, value) in text_sizes.items():
                table.SetTextHeight(kind, value)
                self._record_write()
            for row, col, side, value in cell_margins():
                table.SetMargin(row, col, side, value)
                self._record_write()
            if details["write_attempted"]:
                table.Update()
            if minimum_row_height is not None:
                for row in range(len(effective), rows):
                    actual = self._table_measure(table.GetRowHeight(row), "row height")
                    if actual < minimum_row_height:
                        details["write_attempted"] = True
                        table.SetRowHeight(row, float(minimum_row_height))
                        self._record_write()
            for index, value in enumerate(effective):
                table.SetRowHeight(index, value)
                self._record_write()
            if details["write_attempted"]:
                table.Update()
            details.update(self._table_layout(table, handle, rows, columns, check_collisions))
            self._table_auto_warning(table, details, auto_row_height)
            if skipped:
                details["layout_warnings"].append(
                    f"Skipped text heights for absent row types: {', '.join(skipped)}."
                )
            for dimension, requested in (("row_height", heights), ("column_width", widths)):
                if requested:
                    actual = details[f"actual_{dimension}s"][:len(requested)]
                    if None not in actual:
                        details[f"{dimension}_matches"] = all(
                            self._table_matches(actual[i], v) for i, v in enumerate(requested)
                        )
            if (heights and details["row_height_matches"] is None) or (
                widths and details["column_width_matches"] is None
            ):
                raise RuntimeError(f"Cannot verify requested table dimensions. {details['layout_warnings'][0]}")
            if details["row_height_matches"] is False:
                raise RuntimeError("Requested row heights were not preserved. Check minimum heights and cell content.")
            if details["column_width_matches"] is False:
                raise RuntimeError("Requested column widths were not preserved.")
            if minimum_row_height is not None:
                if None in details["actual_row_heights"]:
                    raise RuntimeError("Cannot verify minimum_row_height.")
                if any(v < minimum_row_height - 1e-6 for v in details["actual_row_heights"]):
                    raise RuntimeError("Some rows did not retain minimum_row_height.")
            for kind, (name, value) in text_sizes.items():
                details["actual_text_heights"][name] = self._check_table_measure(
                    lambda kind=kind: table.GetTextHeight(kind), value, f"GetTextHeight for row type {kind}"
                )
            for row, col, side, value in cell_margins():
                self._check_table_measure(
                    lambda row=row, col=col, side=side: table.GetMargin(row, col, side),
                    value, f"GetMargin at [{row},{col}] side {side}", allow_zero=True,
                )
            if not details["write_attempted"] and not details["layout_complete"]:
                raise RuntimeError(details["layout_warnings"][0])
            return {"success": True, "message": f"Formatted table {handle}",
                    "existing": not details["write_attempted"], **details}
        except Exception as exc:
            if details["write_attempted"]:
                record_document_write()
            hint = " Inspect the existing table before retrying." if details["write_attempted"] else ""
            return {"success": False, "message": f"Failed to format table {handle}: {exc}{hint}", **details}

    # ── Dimensioning ────────────────────────────────────────

    @document_write
    def add_dimension_linear(self, pt1: Tuple[float,float,float],
                             pt2: Tuple[float,float,float],
                             text_pt: Tuple[float,float,float]) -> Any:
        return self.doc.ModelSpace.AddDimAligned(
            to_variant_point(*pt1),
            to_variant_point(*pt2),
            to_variant_point(*text_pt)
        )

    @document_write
    def add_dimension_rotated(self, pt1: Tuple[float,float,float],
                              pt2: Tuple[float,float,float],
                              text_pt: Tuple[float,float,float],
                              rotation_deg: float) -> Any:
        return self.doc.ModelSpace.AddDimRotated(
            to_variant_point(*pt1),
            to_variant_point(*pt2),
            to_variant_point(*text_pt),
            rotation_deg * math.pi / 180.0
        )

    @document_write
    def add_dimension_angular(self, center: Tuple[float,float,float],
                              pt1: Tuple[float,float,float],
                              pt2: Tuple[float,float,float],
                              text_pt: Tuple[float,float,float]) -> Any:
        return self.doc.ModelSpace.AddDimAngular(
            to_variant_point(*center),
            to_variant_point(*pt1),
            to_variant_point(*pt2),
            to_variant_point(*text_pt)
        )

    @document_write
    def add_dimension_radial(self, center: Tuple[float,float,float],
                             chord_pt: Tuple[float,float,float],
                             leader_len: float = 0.0) -> Any:
        return self.doc.ModelSpace.AddDimRadial(
            to_variant_point(*center),
            to_variant_point(*chord_pt),
            leader_len
        )

    @document_write
    def add_dimension_diametric(self, chord_pt1: Tuple[float,float,float],
                                chord_pt2: Tuple[float,float,float],
                                leader_len: float = 0.0) -> Any:
        return self.doc.ModelSpace.AddDimDiametric(
            to_variant_point(*chord_pt1),
            to_variant_point(*chord_pt2),
            leader_len
        )

    @document_write
    def add_dimension_ordinate(self, pt: Tuple[float,float,float],
                               leader_end: Tuple[float,float,float],
                               use_xaxis: bool) -> Any:
        return self.doc.ModelSpace.AddDimOrdinate(
            to_variant_point(*pt),
            to_variant_point(*leader_end),
            use_xaxis
        )

    @document_write
    def add_dimension_arc(self, center: Tuple[float,float,float],
                            start_pt: Tuple[float,float,float],
                            end_pt: Tuple[float,float,float],
                            text_pt: Tuple[float,float,float]) -> Any:
        """Add arc length dimension."""
        return self.doc.ModelSpace.AddDimArc(
            to_variant_point(*center),
            to_variant_point(*start_pt),
            to_variant_point(*end_pt),
            to_variant_point(*text_pt))

    @document_write
    def add_dimension_3point_angular(self, vertex: Tuple[float,float,float],
                                        x_ref1: Tuple[float,float,float],
                                        x_ref2: Tuple[float,float,float],
                                        text_pt: Tuple[float,float,float]) -> Any:
        """Add 3-point angular dimension."""
        return self.doc.ModelSpace.AddDim3PointAngular(
            to_variant_point(*vertex),
            to_variant_point(*x_ref1),
            to_variant_point(*x_ref2),
            to_variant_point(*text_pt))

    # ── Hatch ───────────────────────────────────────────────

    @require_document
    def add_hatch(self, pattern_type: int = 1, pattern_name: str = "ANSI31",
                  associativity: bool = True, *, boundary_handles: Optional[List[str]] = None,
                  layer: Optional[str] = None, color: str = "bylayer",
                  pending_hatch_id: Optional[str] = None) -> Dict[str, Any]:
        """Stage a legacy request or create and verify a hatch with its first outer loop."""
        now = time.monotonic()
        pending = self._pending_hatches
        for key in list(pending):
            if now - pending[key][0] > 1800:
                del pending[key]
        if pending_hatch_id is not None:
            request = pending.get(pending_hatch_id)
            if request is None:
                raise ValueError("Unknown, expired or already submitted pending hatch ID.")
            if not same_document(request[1], self.doc):
                raise DocumentChangedError("Pending hatch belongs to another drawing. Reactivate the original drawing.")
            pattern_type, pattern_name, associativity, layer, color = request[2]
            if boundary_handles is None:
                raise ValueError("The pending hatch needs a closed outer boundary.")
        if not pattern_name.strip() or (layer is not None and not layer.strip()):
            raise ValueError("Hatch pattern and layer names cannot be blank.")
        checked_color_index(color)
        if boundary_handles is None:
            # Never retain an unfinished native Hatch between client calls.
            if len(pending) >= 64:
                pending.pop(next(iter(pending)))
            key = "pending-hatch:" + secrets.token_hex(16)
            pending[key] = (now, self.doc, (pattern_type, pattern_name, associativity, layer, color))
            return {"success": True, "pending_hatch_id": key, "pattern": pattern_name, "created": False}

        entities = self._hatch_boundary_entities(boundary_handles)
        outer = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, entities)
        if pending_hatch_id is not None:
            # A response lost after a native write must never create a second hatch.
            pending.pop(pending_hatch_id)
        own_mark = self._undo_group is None
        if own_mark:
            started = self.begin_undo_group("MCP hatch")
            if not started["success"]:
                return started
        try:
            if error := prepare_drawing_layer(self, layer, color):
                raise ValueError(error)
            check_document(self.acad.ActiveDocument)
            hatch = self.doc.ModelSpace.AddHatch(pattern_type, pattern_name, associativity)
            # ActiveX requires AppendOuterLoop immediately after AddHatch, before
            # even reading the Handle. Defer all callbacks until the append returns.
            try:
                hatch.AppendOuterLoop(outer)
            finally:
                self._record_write()
            hatch.Evaluate()
            if hatch.NumberOfLoops != 1:
                raise RuntimeError("AutoCAD did not retain exactly one hatch boundary.")
            if str(hatch.PatternName).casefold() != pattern_name.casefold() or bool(hatch.AssociativeHatch) != associativity:
                raise RuntimeError("AutoCAD did not retain the requested hatch pattern or associativity.")
            if layer is not None and str(hatch.Layer).casefold() != layer.casefold():
                raise RuntimeError("AutoCAD did not retain the requested hatch layer.")
            apply_entity_color(hatch, color)
            handle = created_handle(hatch)
        except Exception as exc:
            if own_mark:
                undo = self.rollback_undo_group("MCP hatch")
                raise RuntimeError(f"{exc}. {undo['message']} Inspect the drawing before retrying.") from exc
            raise
        if own_mark:
            ended = self.end_undo_group("MCP hatch")
            if not ended["success"]:
                raise RuntimeError(f"Hatch {handle} exists but the undo mark could not be closed. Inspect before retrying.")
        return {"success": True, "created": True, "handle": handle, "pattern": pattern_name,
                "count": len(entities), "loop_count": 1}

    def _hatch_boundary_entities(self, handles: List[str], *, resolved=None) -> List[Any]:
        """Resolve every curve on this document before creating any native hatch."""
        if not isinstance(handles, (list, tuple)) or not handles:
            raise ValueError("Provide a nonempty list of boundary handles.")
        if resolved is not None and len(handles) != len(resolved):
            raise ValueError("Expected one boundary object for every handle.")
        entities = []
        seen = set()
        for index, raw in enumerate(handles):
            handle = raw.strip().upper() if isinstance(raw, str) else ""
            if not handle or handle in seen:
                raise ValueError("Boundary handles must be nonempty and distinct.")
            seen.add(handle)
            entity = self._get_entity(handle) if resolved is None else resolved[index]
            if entity is None or str(entity.Handle).upper() != handle:
                raise ValueError(f"Cannot resolve boundary handle {handle} in the active drawing.")
            kind = entity.ObjectName
            if kind not in {"AcDbCircle", "AcDbEllipse", "AcDbRegion", "AcDbSpline", "AcDbLine", "AcDbArc",
                            "AcDbPolyline", "AcDb2dPolyline"}:
                raise ValueError(f"{handle} ({kind}) cannot define a hatch boundary.")
            if len(handles) == 1:
                if kind in {"AcDbLine", "AcDbArc"} or (
                    kind in {"AcDbPolyline", "AcDb2dPolyline", "AcDbSpline"} and not entity.Closed
                ) or (kind == "AcDbEllipse" and not math.isclose(
                    abs(entity.EndParameter - entity.StartParameter), math.tau, abs_tol=1e-8
                )):
                    raise ValueError(f"Boundary {handle} is open.")
            entities.append(entity)
        return entities

    @classmethod
    def _hatch_edge_ends(cls, entity):
        """Resolve open boundary endpoints in WCS for a compound loop."""
        kind = entity.ObjectName
        if kind in ("AcDbCircle", "AcDbRegion") or (
            kind in ("AcDbPolyline", "AcDb2dPolyline", "AcDbSpline") and entity.Closed
        ):
            raise ValueError("Append each closed boundary as a separate loop.")
        if kind in ("AcDbPolyline", "AcDb2dPolyline"):
            step = 2 if kind == "AcDbPolyline" else 3
            coords = entity.Coordinates
            if len(coords) < step * 2 or len(coords) % step:
                raise ValueError("Invalid polyline boundary coordinates.")
            ends = cls._scan_ocs_points_to_wcs(
                list(coords[:step]) + list(coords[-step:]),
                step=step,
                normal=entity.Normal,
                elevation=entity.Elevation,
            )
        elif kind == "AcDbSpline":
            coords = com_get(entity, "FitPoints", None) or entity.ControlPoints
            if len(coords) < 6 or len(coords) % 3:
                raise ValueError("Cannot read the spline endpoints.")
            ends = (coords[:3], coords[-3:])
        else:
            ends = (entity.StartPoint, entity.EndPoint)
        if len(ends) != 2 or any(len(p) != 3 or not all(map(math.isfinite, p)) for p in ends):
            raise ValueError("Cannot verify boundary endpoints.")
        if math.dist(*ends) <= 1e-8:
            raise ValueError("Each edge of a compound boundary must have two distinct endpoints.")
        return ends

    @classmethod
    def _check_hatch_chain(cls, entities):
        if len(entities) < 2:
            return
        edges = [cls._hatch_edge_ends(entity) for entity in entities]
        # Edges can run in either direction. Do not join unrelated closed cycles.
        start, tip = edges[0]
        for a, b in edges[1:]:
            if math.dist(start, tip) <= 1e-7:
                raise ValueError("Expected one closed loop, not multiple boundaries.")
            if math.dist(tip, a) <= 1e-7:
                tip = b
            elif math.dist(tip, b) <= 1e-7:
                tip = a
            elif math.dist(start, a) <= 1e-7:
                start = b
            elif math.dist(start, b) <= 1e-7:
                start = a
            else:
                raise ValueError("Boundary endpoints do not meet. Supply adjoining edges in order.")
        if math.dist(start, tip) > 1e-7:
            raise ValueError("Boundary edges do not close.")

    @staticmethod
    def _hatch_loop_key(curves, associative):
        if not curves:
            raise ValueError("Cannot verify an empty hatch loop.")
        if associative:
            keys = [(curve.ObjectName, str(curve.Handle).upper()) for curve in curves]
            if any(not key or key == "0" for _, key in keys):
                raise ValueError("Cannot verify an associative boundary handle.")
            return tuple(sorted(keys))
        # Non-associative loops may expose transient curves with no DWG handle.
        # Compare their WCS edges independently of start vertex and direction.
        from src.cad_block_geometry import _curve_paths

        segments = []
        for curve in curves:
            paths, warning = _curve_paths(curve, curve.ObjectName, 1e-5)
            if warning or not paths:
                raise ValueError(f"Cannot verify non-associative boundary geometry: {warning}")
            for path in paths:
                points = [tuple(round(v, 7) for v in p) for p in path["points"]]
                if path["closed"]:
                    points.extend(points[:1])
                segments.extend(tuple(sorted(pair)) for pair in zip(points, points[1:]))
        if not segments:
            raise ValueError("Cannot verify a boundary without edges.")
        return tuple(sorted(segments))

    def _hatch_loop_keys(self, hatch, count, associative):
        loops = []
        for index in range(count):
            raw = hatch.GetLoopAt(index)
            curves = [raw] if hasattr(raw, "ObjectName") else self._com_entity_array(raw)
            loops.append(self._hatch_loop_key(curves, associative))
        return loops

    def _append_hatch_loop(self, hatch, handle, handles, *, inner, resolved=None):
        key = handle.strip().upper()
        if not key or hatch is None or hatch.ObjectName != "AcDbHatch" or str(hatch.Handle).upper() != key:
            raise ValueError(f"Expected the native hatch at handle {handle}.")
        entities = self._hatch_boundary_entities(handles, resolved=resolved)
        owner = hatch.OwnerID
        if not owner or any(e.OwnerID != owner for e in entities):
            raise ValueError("All boundary entities must share the hatch's drawing space.")
        self._check_hatch_chain(entities)
        count = hatch.NumberOfLoops
        if type(count) is not int or count < 1:
            raise ValueError("Cannot verify a valid existing hatch boundary.")
        associative = hatch.AssociativeHatch
        expected = self._hatch_loop_key(entities, associative)
        loops = self._hatch_loop_keys(hatch, count, associative)
        if expected in loops:
            raise ValueError(f"Hatch {key} already contains this boundary.")
        loop = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, entities)
        check_document(self.acad.ActiveDocument)
        try:
            if inner:
                hatch.AppendInnerLoop(loop)
            else:
                hatch.AppendOuterLoop(loop)
            self._record_write()
            hatch.Evaluate()
            actual = self._get_entity(key)
            if (
                actual is None
                or actual.ObjectName != "AcDbHatch"
                or str(actual.Handle).upper() != key
                or actual.OwnerID != owner
                or actual.AssociativeHatch != associative
            ):
                raise RuntimeError("Hatch identity, owner or associativity changed.")
            observed = actual.NumberOfLoops
            if type(observed) is not int or observed != count + 1:
                raise RuntimeError(f"Expected {count + 1} hatch loops, got {observed!r}.")
            if sorted(self._hatch_loop_keys(actual, observed, associative)) != sorted([*loops, expected]):
                raise RuntimeError("Hatch boundary readback did not match the original and appended loops.")
            return actual
        except Exception as exc:
            # A void setter can raise after AutoCAD has already appended the loop.
            record_document_write()
            raise RuntimeError(f"{exc} Inspect hatch {key} before retrying.") from exc

    @document_write
    def hatch_boundary(self, hatch_obj, outer_loop: List[Any], *, handle=None, boundary_handles=None) -> Any:
        """Append one additional outer loop and retain the native object return contract."""
        target = hatch_obj.Handle if handle is None else handle
        handles = [entity.Handle for entity in outer_loop] if boundary_handles is None else boundary_handles
        return self._append_hatch_loop(hatch_obj, target, handles, inner=False, resolved=outer_loop)

    @document_write
    def hatch_append_inner_loop(self, handle: str, inner_handles: List[str]) -> Dict[str, Any]:
        """Append inner (island) loop to an existing hatch."""
        try:
            hatch = self._append_hatch_loop(self._get_entity(handle), handle, inner_handles, inner=True)
            return {
                "success": True,
                "message": f"已添加 1 个内部环（{len(inner_handles)} 个边界实体）",
                "handle": hatch.Handle,
                "count": len(inner_handles),
                "islands": 1,
                "loop_count": hatch.NumberOfLoops,
            }
        except Exception as e:
            return {"success": False, "message": f"添加内部环失败: {e}", "handle": handle}

    @document_write
    def hatch_set_properties(self, handle: str,
                               pattern_scale: Optional[float] = None,
                               pattern_angle: Optional[float] = None,
                               pattern_double: Optional[bool] = None,
                               hatch_style: Optional[int] = None) -> Dict[str, Any]:
        """Validate pattern applicability and verify each requested property after evaluation."""
        hatch = self._get_entity(handle)
        if hatch is None or hatch.ObjectName != "AcDbHatch":
            return {"success": False, "message": f"未找到填充对象: {handle}"}
        requested = {}
        attempted = []

        def read(key):
            if key == "pattern_double":
                value = hatch.PatternDouble
                if type(value) not in (bool, int) or value not in (-1, 0, 1):
                    raise ValueError("Unreadable PatternDouble.")
                return bool(value)
            if key == "hatch_style":
                value = hatch.HatchStyle
                if type(value) is not int or value not in (0, 1, 2):
                    raise ValueError("Unreadable HatchStyle.")
                return value
            value = hatch.PatternAngle if key == "pattern_angle" else hatch.PatternScale
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(f"Unreadable {key}.")
            return float(value)

        def assign(key, value):
            if key == "pattern_scale":
                hatch.PatternScale = value
            elif key == "pattern_angle":
                hatch.PatternAngle = value
            elif key == "pattern_double":
                hatch.PatternDouble = value
            else:
                hatch.HatchStyle = value
            self._record_write()

        def matches(key, actual, expected):
            if key == "pattern_angle":
                return abs(math.remainder(actual - expected, math.tau)) <= 1e-9
            if key == "pattern_scale":
                return math.isclose(actual, expected, rel_tol=1e-9)
            return actual == expected

        def read_all():
            return {key: read(key) for key in requested}

        try:
            if any(v is not None for v in (pattern_scale, pattern_angle, pattern_double)):
                if hatch.HatchObjectType != 0 or str(hatch.PatternName).strip().lstrip("_").upper() == "SOLID":
                    raise ValueError("Only hatch_style applies to gradients and solid fills.")
            if pattern_scale is not None or pattern_double is not None:
                # ActiveX AcPatternType uses 0 for user defined, 1 for predefined and 2 for custom.
                kind = hatch.PatternType
                if kind not in (0, 1, 2):
                    raise ValueError("Cannot determine the hatch pattern type.")
                if pattern_double is not None and kind != 0:
                    raise ValueError("pattern_double requires a user-defined hatch.")
                if pattern_scale is not None and kind == 0:
                    raise ValueError("pattern_scale requires a predefined or custom pattern.")
            if pattern_scale is not None:
                if not math.isfinite(pattern_scale) or pattern_scale <= 0:
                    raise ValueError("pattern_scale must be positive and finite.")
                requested["pattern_scale"] = float(pattern_scale)
            if pattern_angle is not None:
                if not math.isfinite(pattern_angle):
                    raise ValueError("pattern_angle must be finite.")
                requested["pattern_angle"] = math.radians(pattern_angle % 360.0)
            if pattern_double is not None:
                if type(pattern_double) not in (bool, int) or pattern_double not in (-1, 0, 1):
                    raise ValueError("pattern_double must be a Boolean.")
                requested["pattern_double"] = bool(pattern_double)
            if hatch_style is not None:
                if type(hatch_style) is not int or hatch_style not in (0, 1, 2):
                    raise ValueError("hatch_style must be 0, 1 or 2.")
                requested["hatch_style"] = hatch_style
            if not requested:
                raise ValueError("Specify at least one hatch property.")
            previous = self._retry_com_call(read_all)
            for key, value in requested.items():
                if not matches(key, previous[key], value):
                    attempted.append(key)
                    assign(key, value)
            if attempted:
                hatch.Evaluate()
            actual = self._retry_com_call(read_all) if attempted else previous
            for key, value in requested.items():
                if not matches(key, actual[key], value):
                    raise ValueError(f"{key} readback mismatch.")
            if "pattern_angle" in actual:
                actual["pattern_angle"] = math.degrees(actual["pattern_angle"])
            return {"success": True, "existing": not attempted,
                    "message": "已更新填充属性" if attempted else "填充属性已符合要求", "changed": actual}
        except Exception as exc:
            if not attempted:
                return {"success": False, "message": f"设置填充属性失败: {exc}"}
            record_document_write()
            # A setter can change a property before raising. Restore only the fields
            # attempted on this same native object and verify the original values.
            for key in reversed(attempted):
                try:
                    if matches(key, self._retry_com_call(lambda: read(key)), previous[key]):
                        continue
                except Exception:
                    pass
                try:
                    assign(key, previous[key])
                except Exception:
                    pass  # Continue restoring earlier fields and verify the final state below.
            try:
                hatch.Evaluate()
                restored = self._retry_com_call(read_all)
                if not all(matches(k, restored[k], previous[k]) for k in requested):
                    raise ValueError("Original hatch properties did not survive restoration.")
            except Exception as rollback:
                return {"success": False, "restored": False,
                        "message": f"Hatch {handle} failed. {exc} Restoration unconfirmed. {rollback} Inspect it."}
            return {"success": False, "restored": True,
                    "message": f"Hatch {handle} failed. {exc} Original properties verified."}

    @require_document
    def hatch_get_properties(self, handle: str) -> Dict[str, Any]:
        """Get all readable hatch properties."""
        hatch = self._get_entity(handle)
        if hatch is None or hatch.ObjectName != "AcDbHatch":
            return {"success": False, "message": f"未找到填充对象: {handle}"}
        try:
            return {"success": True, "handle": handle,
                    **hatch_gradient.describe(hatch),
                    "pattern_name": hatch.PatternName,
                    "pattern_scale": hatch.PatternScale,
                    "pattern_angle": hatch.PatternAngle * 180.0 / math.pi,
                    "pattern_double": hatch.PatternDouble,
                    "hatch_style": hatch.HatchStyle,
                    "number_of_loops": hatch.NumberOfLoops,
                    "area": hatch.Area,
                    "associative": hatch.AssociativeHatch,
                    "island_detection_style": hatch.HatchStyle}
        except Exception as e:
            return {"success": False, "message": f"获取填充属性失败: {e}"}

    @document_write
    def hatch_set_gradient(self, handle: str, gradient_type: int = 0,
                             color1: str = "cyan", color2: str = "blue") -> Dict[str, Any]:
        """Set a gradient fill on a hatch. gradient_type: 0=Linear, 1=Cylinder, etc."""
        hatch = self._get_entity(handle)
        if hatch is None or hatch.ObjectName != "AcDbHatch":
            return {"success": False, "message": f"未找到填充对象: {handle}"}
        try:
            actual = hatch_gradient.set_gradient(
                hatch, gradient_type, color1, color2, self._create_ac_cm_color, self._record_write
            )
            return {"success": True, "message": f"已设置渐变填充 ({gradient_type})",
                    "handle": handle, **actual}
        except Exception as e:
            return {"success": False, "message": f"设置渐变填充失败: {e}"}

    # ── 3D Solid Primitives ────────────────────────────────

    @document_write
    def add_box(self, cx: float, cy: float, cz: float,
                length: float, width: float, height: float) -> Any:
        """Add a 3D box solid. length=X, width=Y, height=Z."""
        center = to_variant_point(cx, cy, cz)
        return self.doc.ModelSpace.AddBox(center, length, width, height)

    @document_write
    def add_cone(self, cx: float, cy: float, cz: float,
                 base_radius: float, height: float) -> Any:
        """Add a 3D cone solid."""
        center = to_variant_point(cx, cy, cz)
        return self.doc.ModelSpace.AddCone(center, base_radius, height)

    @document_write
    def add_cylinder(self, cx: float, cy: float, cz: float,
                     radius: float, height: float) -> Any:
        """Add a 3D cylinder solid."""
        center = to_variant_point(cx, cy, cz)
        return self.doc.ModelSpace.AddCylinder(center, radius, height)

    @document_write
    def add_elliptical_cone(self, cx: float, cy: float, cz: float,
                             major_radius: float, minor_radius: float,
                             height: float) -> Any:
        """Add a 3D elliptical cone solid."""
        center = to_variant_point(cx, cy, cz)
        return self.doc.ModelSpace.AddEllipticalCone(center, major_radius, minor_radius, height)

    @document_write
    def add_elliptical_cylinder(self, cx: float, cy: float, cz: float,
                                 major_radius: float, minor_radius: float,
                                 height: float) -> Any:
        """Add a 3D elliptical cylinder solid."""
        center = to_variant_point(cx, cy, cz)
        return self.doc.ModelSpace.AddEllipticalCylinder(center, major_radius, minor_radius, height)

    @document_write
    def add_sphere(self, cx: float, cy: float, cz: float, radius: float) -> Any:
        """Add a 3D sphere solid."""
        center = to_variant_point(cx, cy, cz)
        return self.doc.ModelSpace.AddSphere(center, radius)

    @document_write
    def add_torus(self, cx: float, cy: float, cz: float,
                  torus_radius: float, tube_radius: float) -> Any:
        """Add a 3D torus solid."""
        center = to_variant_point(cx, cy, cz)
        return self.doc.ModelSpace.AddTorus(center, torus_radius, tube_radius)

    @document_write
    def add_wedge(self, cx: float, cy: float, cz: float,
                  length: float, width: float, height: float) -> Any:
        """Add a 3D wedge solid."""
        center = to_variant_point(cx, cy, cz)
        return self.doc.ModelSpace.AddWedge(center, length, width, height)

    # ── Regions ────────────────────────────────────────────

    @document_write
    def add_region(self, entity_handles: List[str]) -> Any:
        """Create regions from closed curves. Original entities are consumed."""
        entities = []
        for h in entity_handles:
            ent = self._get_entity(h)
            if ent is None:
                raise ValueError(f"Region source not found: {h}")
            entities.append(ent)
        if not entities:
            raise ValueError("No valid entities found for region creation")
        objs = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, entities)
        return self.doc.ModelSpace.AddRegion(objs)

    @document_write
    def add_extruded_solid(self, region_handle: str, height: float,
                           taper_angle_deg: float = 0.0) -> Any:
        """Extrude a region into a 3D solid."""
        region = self._get_entity(region_handle)
        if region is None:
            raise ValueError(f"Region not found: {region_handle}")
        taper_rad = taper_angle_deg * math.pi / 180.0
        return self.doc.ModelSpace.AddExtrudedSolid(region, height, taper_rad)

    @document_write
    def add_extruded_solid_along_path(self, region_handle: str,
                                       path_handle: str) -> Any:
        """Extrude a region along a path curve."""
        region = self._get_entity(region_handle)
        path = self._get_entity(path_handle)
        if region is None or path is None:
            raise ValueError("Region or path not found")
        return self.doc.ModelSpace.AddExtrudedSolidAlongPath(region, path)

    @document_write
    def add_revolved_solid(self, region_handle: str,
                           axis_point: Tuple[float, float, float],
                           axis_dir: Tuple[float, float, float],
                           angle_deg: float) -> Any:
        """Revolve a region around an axis to create a 3D solid."""
        region = self._get_entity(region_handle)
        if region is None:
            raise ValueError(f"Region not found: {region_handle}")
        pt = to_variant_point(*axis_point)
        direction = to_variant_point(*axis_dir)
        angle_rad = angle_deg * math.pi / 180.0
        return self.doc.ModelSpace.AddRevolvedSolid(region, pt, direction, angle_rad)

    # ── 3D Solid Editing ──────────────────────────────────

    def _get_3dsolid(self, handle: str, *, allow_region: bool = False) -> Optional[Any]:
        """Only Boolean accepts regions. Other solid operations require a 3DSolid."""
        ent = self._get_entity(handle)
        if ent is None:
            return None
        obj_name = com_get(ent, "ObjectName")
        if obj_name == "AcDb3dSolid" or (allow_region and obj_name == "AcDbRegion"):
            return ent
        return None

    @document_write
    def solid_boolean(self, target_handle: str, tool_handle: str,
                       operation: int) -> Dict[str, Any]:
        """Boolean operation: 0=Union, 1=Intersect, 2=Subtract.
        Modifies target in-place."""
        if operation not in (0, 1, 2) or target_handle.strip().upper() == tool_handle.strip().upper():
            return {"success": False, "message": "Expected a Boolean operation and two distinct handles."}
        target = self._get_3dsolid(target_handle, allow_region=True)
        tool = self._get_3dsolid(tool_handle, allow_region=True)
        if target is None or tool is None:
            return {"success": False, "message": "Solid or region not found"}
        try:
            if target.ObjectName != tool.ObjectName:
                return {"success": False, "message": "Boolean requires two solids or two regions."}
            measure = "Volume" if target.ObjectName == "AcDb3dSolid" else "Area"
            before = float(getattr(target, measure))
            target.Boolean(operation, tool)
            self._record_write()
            # ActiveX can return normally without changing disjoint operands.
            after = float(getattr(target, measure))
            if after == before:
                return {"success": False, "message": f"Boolean left the target {measure} unchanged.",
                        "target": target_handle, "tool": tool_handle}
            op_names = {0: "并集", 1: "交集", 2: "差集"}
            return {"success": True,
                    "message": f"已执行{op_names.get(operation, '布尔')}运算",
                    "target": target_handle, "tool": tool_handle}
        except Exception as e:
            return {"success": False, "message": f"布尔运算失败: {e}"}

    @staticmethod
    def _interference_result(result: Any) -> Tuple[bool, Any]:
        """Decode the 3DSolid retval and SolidsInterfere out flag independently."""
        values = result if isinstance(result, (tuple, list)) else (result,)
        flags = [v for v in values if isinstance(v, bool)]
        if not flags:
            flags = [bool(v) for v in values if isinstance(v, int) and v in (-1, 0, 1)]
        objects = [v for v in values if v is not None and not isinstance(v, (int, float, str, bytes))]
        if len(objects) > 1 or len(set(flags)) > 1 or (objects and False in flags):
            raise ValueError("Inconsistent CheckInterference outputs.")
        if not flags and not objects:
            raise ValueError("AutoCAD returned no interference flag or solid.")
        return (flags[0] if flags else True), (objects[0] if objects else None)

    @require_document
    def solid_check_interference(self, handle1: str, handle2: str,
                                  create_solid: bool = True) -> Dict[str, Any]:
        """Check interference between two solids. Optionally create interference solid."""
        s1 = self._get_3dsolid(handle1)
        s2 = self._get_3dsolid(handle2)
        if s1 is None or s2 is None or handle1.strip().upper() == handle2.strip().upper():
            return {"success": False, "message": "Expected two distinct 3D solids."}
        try:
            # The generated pywin32 wrapper supplies the optional out argument
            # and returns a tuple. A raw dispatch may require an explicit BOOL*.
            from inspect import signature
            check = s1.CheckInterference
            try:
                signature(check).bind(s2, create_solid)
            except TypeError:
                flag = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_BOOL, False)
                result = (check(s2, create_solid, flag), flag.value)
            else:
                result = check(s2, create_solid)
            interferes, solid = self._interference_result(result)
            response = {"success": True, "interferes": interferes}
            if interferes and create_solid:
                self._record_write()
                response["interference_solid_handle"] = created_handle(solid)
            return response
        except Exception as e:
            return {"success": False, "message": f"干涉检查失败: {e}"}

    @document_write
    def solid_slice(self, handle: str, p1: List[float], p2: List[float],
                     p3: List[float], negative_side_only: bool = False) -> Dict[str, Any]:
        """Slice a 3D solid with a plane defined by 3 points."""
        solid = self._get_3dsolid(handle)
        if solid is None:
            return {"success": False, "message": "Solid not found"}
        try:
            # ActiveX keeps the positive half in place. Negative=True also
            # creates the other half. Reverse the plane for a negative-only cut.
            if negative_side_only:
                p2, p3 = p3, p2
                before = float(solid.Volume)
            result = solid.SliceSolid(
                to_variant_point(*p1), to_variant_point(*p2),
                to_variant_point(*p3), not negative_side_only)
            self._record_write()
            if negative_side_only and not 0 < float(solid.Volume) < before:
                return {"success": False, "message": "Slice did not reduce the solid volume."}
            return {"success": True,
                    "message": f"已剖切实体 {handle}",
                    "result_handle": handle if negative_side_only else created_handle(result)}
        except Exception as e:
            return {"success": False, "message": f"剖切失败: {e}"}

    @document_write
    def solid_section(self, handle: str, p1: List[float], p2: List[float],
                       p3: List[float]) -> Dict[str, Any]:
        """Create a cross-section region from a 3D solid."""
        solid = self._get_3dsolid(handle)
        if solid is None:
            return {"success": False, "message": "Solid not found"}
        try:
            region = solid.SectionSolid(
                to_variant_point(*p1), to_variant_point(*p2), to_variant_point(*p3))
            if region is None:
                return {"success": False, "message": "Section plane returned no region."}
            self._record_write()
            return {"success": True,
                    "message": "已创建截面区域",
                    "region_handle": created_handle(region)}
        except Exception as e:
            return {"success": False, "message": f"创建截面失败: {e}"}

    # ── 3D Mesh ───────────────────────────────────────────

    @document_write
    def add_3d_mesh(self, m_size: int, n_size: int,
                     points: List[float]) -> Any:
        """Add a 3D polygon mesh. points: flat list of M*N*3 coordinates."""
        pts_array = to_variant_array(points)
        return self.doc.ModelSpace.Add3DMesh(m_size, n_size, pts_array)

    @document_write
    def add_polyface_mesh(self, vertices: List[float],
                           face_list: List[int]) -> Any:
        """Add a polyface mesh."""
        verts = to_variant_array(vertices)
        faces = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_I2,
                                        [int(f) for f in face_list])
        return self.doc.ModelSpace.AddPolyfaceMesh(verts, faces)

    # ── 3D Face / Additional Primitives ───────────────────

    @document_write
    def add_3d_face(self, p1: Tuple[float, float, float],
                    p2: Tuple[float, float, float],
                    p3: Tuple[float, float, float],
                    p4: Optional[Tuple[float, float, float]] = None) -> Any:
        """Add a 3D face (3 or 4 vertices)."""
        pt1 = to_variant_point(*p1)
        pt2 = to_variant_point(*p2)
        pt3 = to_variant_point(*p3)
        pt4 = to_variant_point(*p4) if p4 else pt3
        return self.doc.ModelSpace.Add3DFace(pt1, pt2, pt3, pt4)

    @document_write
    def add_tolerance(self, text: str, x: float, y: float, z: float = 0.0,
                       direction_x: float = 1.0, direction_y: float = 0.0,
                       direction_z: float = 0.0) -> Any:
        """Add a geometric tolerance (GD&T feature control frame)."""
        pt = to_variant_point(x, y, z)
        direction = to_variant_point(direction_x, direction_y, direction_z)
        return self.doc.ModelSpace.AddTolerance(text, pt, direction)

    @document_write
    def add_raster_image(self, filepath: str, x: float, y: float,
                          scale: float = 1.0, rotation_deg: float = 0.0,
                          z: float = 0.0) -> Any:
        """Add a raster image (PNG, JPG, BMP, TIFF, etc.)."""
        filepath = str(image_artifacts.input_path(filepath))
        pt = to_variant_point(x, y, z)
        rotation_rad = rotation_deg * math.pi / 180.0
        return self.doc.ModelSpace.AddRaster(filepath, pt, scale, rotation_rad)

    @document_write
    def add_trace(self, points: List[float]) -> Any:
        """AutoCAD AddTrace takes a SAFEARRAY of four WCS triples, including planar traces."""
        if len(points) not in (8, 12) or not all(math.isfinite(v) for v in points):
            raise ValueError("Expected four finite XY or XYZ points.")
        flat = [float(v) for v in points]
        if len(flat) == 8:
            flat = [v for i in range(0, 8, 2) for v in (flat[i], flat[i + 1], 0.0)]
        return self.doc.ModelSpace.AddTrace(to_variant_array(flat))

    @document_write
    def add_minert_block(self, block_name: str, x: float, y: float,
                           z: float = 0.0, x_scale: float = 1.0,
                           y_scale: float = 1.0, z_scale: float = 1.0,
                           rotation_deg: float = 0.0, rows: int = 1,
                           cols: int = 1, row_spacing: float = 0.0,
                           col_spacing: float = 0.0) -> Any:
        """Insert a rectangular array of block references (MInsert)."""
        if any(type(count) is not int or not 1 <= count < 2**31 for count in (rows, cols)):
            raise ValueError("MInsert rows and columns must be positive 32-bit integers.")
        row_seed, col_seed = minsert.initial_spacing(row_spacing), minsert.initial_spacing(col_spacing)
        pt = to_variant_point(x, y, z)
        minsert_ref = self.doc.ModelSpace.AddMInsertBlock(
            pt, block_name, x_scale, y_scale, z_scale,
            math.radians(rotation_deg), rows, cols, row_seed, col_seed)
        try:
            if row_seed != row_spacing:
                minsert_ref.RowSpacing = row_spacing
            if col_seed != col_spacing:
                minsert_ref.ColumnSpacing = col_spacing
            minsert.verify(minsert_ref, rows, cols, row_spacing, col_spacing)
        except Exception as exc:
            self._record_write()
            handle = com_get(minsert_ref, "Handle", "?")
            raise RuntimeError(f"MInsert {handle} was inserted but placement verification failed: {exc}. "
                               "Inspect the array before retrying.") from exc
        return minsert_ref

    @document_write
    def add_shape(self, shape_name: str, x: float, y: float,
                   z: float = 0.0, scale: float = 1.0,
                   rotation_deg: float = 0.0) -> Any:
        """Add a shape entity (from loaded .shx shape file)."""
        pt = to_variant_point(x, y, z)
        rotation_rad = rotation_deg * math.pi / 180.0
        return self.doc.ModelSpace.AddShape(shape_name, pt, scale, rotation_rad)

    # ── TrueColor / Transparency / PlotStyle ──────────────

    def _create_ac_cm_color(self):
        candidates = []
        try:
            version = str(com_get(self.acad, "Version", ""))
            major = int(float(version.split()[0]))
            candidates.extend([
                f"AutoCAD.AcCmColor.{major}",
                f"AutoCAD.AcCmColor.{major - 1}",
            ])
        except Exception:
            pass
        candidates.extend([f"AutoCAD.AcCmColor.{n}" for n in range(30, 15, -1)])
        candidates.append("AutoCAD.AcCmColor")
        last_error = None
        for prog_id in dict.fromkeys(candidates):
            try:
                return self.acad.GetInterfaceObject(prog_id)
            except Exception as e:
                last_error = e
        raise last_error or RuntimeError("Unable to create AcCmColor object")

    @document_write
    def set_entity_truecolor(self, handle: str, red: int, green: int,
                              blue: int) -> Dict[str, Any]:
        """Set an entity's true color (RGB). Creates an AcCmColor object."""
        if any(type(value) is not int or not 0 <= value <= 255 for value in (red, green, blue)):
            return {"success": False, "message": "Expected three integer RGB values between 0 and 255."}
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            tc = self._create_ac_cm_color()
            tc.SetRGB(red, green, blue)
            if not com_set(ent, "TrueColor", tc):
                raise RuntimeError("TrueColor is not writable")
            self._record_write()
            actual = ent.TrueColor
            if (actual.Red, actual.Green, actual.Blue) != (red, green, blue):
                raise RuntimeError("TrueColor readback mismatch")
            return {"success": True,
                    "message": f"已设置真彩色 RGB({red},{green},{blue})",
                    "handle": handle}
        except Exception as e:
            return {"success": False, "message": f"设置真彩色失败: {e}"}

    @document_write
    def set_entity_plot_style(self, handle: str, plot_style: str) -> Dict[str, Any]:
        """Set an entity's plot style name."""
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            ent.PlotStyleName = plot_style
            self._record_write()
            if ent.PlotStyleName.casefold() != plot_style.casefold():
                raise RuntimeError(f"Plot style readback mismatch: {ent.PlotStyleName}")
            return {"success": True,
                    "message": f"已设置打印样式 '{plot_style}'",
                    "handle": handle}
        except Exception as e:
            return {"success": False, "message": f"设置打印样式失败: {e}"}

    # ── Block Operations ───────────────────────────────────

    @document_write
    def create_block(self, name: str, base_pt: Tuple[float, float, float],
                     entities: Optional[List[Any]] = None,
                     attribute_definitions: Optional[List[Dict[str, Any]]] = None) -> Any:
        """Deep-clone one owner’s objects into a new definition, retaining all originals."""
        block = None
        try:
            if not name.strip() or name != name.strip() or name.startswith("*") or "|" in name:
                raise ValueError("Use a local, non-anonymous block name.")
            blocks = self.doc.Blocks
            for index in range(blocks.Count):
                if str(blocks.Item(index).Name).casefold() == name.casefold():
                    raise ValueError(f"Block already exists: {name}")
            sources = []
            seen = set()
            tags = set()
            for source in entities or ():
                handle = str(source if isinstance(source, str) else source.Handle).strip().upper()
                if not handle or handle in seen:
                    raise ValueError(f"Repeated or empty source handle: {handle}")
                item = self._get_entity(handle)
                if item is None or str(item.Handle).upper() != handle:
                    raise ValueError(f"Source not found: {handle}")
                if sources and item.OwnerID != sources[0].OwnerID:
                    raise ValueError("CopyObjects requires all sources to have the same owner.")
                if item.ObjectName == "AcDbAttributeDefinition":
                    tags.add(str(item.TagString).casefold())
                sources.append(item)
                seen.add(handle)
            if not sources:
                raise ValueError("At least one source entity is required.")
            for spec in attribute_definitions or ():
                key = spec["tag"].casefold()
                if key in tags:
                    raise ValueError(f"Duplicate attribute tag: {spec['tag']}")
                tags.add(key)
            check_document(self.acad.ActiveDocument)
            block = blocks.Add(to_variant_point(*base_pt), name)
            self._record_write()
            if block.Count or str(block.Name).casefold() != name.casefold():
                block = None
                raise RuntimeError("Blocks.Add did not return an empty block with the requested name.")
            objects = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, sources)
            self.doc.CopyObjects(objects, block)
            if block.Count != len(sources):
                raise RuntimeError(f"CopyObjects created {block.Count} of {len(sources)} entities.")
            for spec in attribute_definitions or ():
                point = [spec.get(axis, base_pt[i]) for i, axis in enumerate("xyz")]
                mode = int(spec.get("invisible", False)) | (2 if spec.get("constant") else 0)
                definition = self.add_attribute(
                    block, spec["tag"], spec.get("value", ""), height=spec.get("height", 2.5),
                    x=point[0], y=point[1], z=point[2], mode=mode, prompt=spec.get("prompt"),
                )
                if isinstance(definition, dict):
                    raise RuntimeError(definition["message"])
            if block.Count != len(sources) + len(attribute_definitions or ()):
                raise RuntimeError("Block definition count readback mismatch.")
            return block
        except Exception as exc:
            message = f"创建图块失败: {exc}"
            if block is not None:
                try:
                    block.Delete()
                except Exception as cleanup:
                    message += f" Could not remove incomplete block {name}. {cleanup}"
            return {"success": False, "message": message}

    @staticmethod
    def _verify_block_transform(ref, name, point, scales, angle):
        effective = str(com_get(ref, "EffectiveName", None) or ref.Name)
        if effective.casefold() != name.casefold() or not str(ref.Handle).strip():
            raise RuntimeError("Block reference identity readback mismatch.")
        if math.dist(tuple(ref.InsertionPoint), point) > 1e-6:
            raise RuntimeError("Block reference insertion point readback mismatch.")
        for expected, key in zip(scales, ("XScaleFactor", "YScaleFactor", "ZScaleFactor")):
            if not math.isclose(float(getattr(ref, key)), expected, rel_tol=1e-9, abs_tol=1e-10):
                raise RuntimeError(f"Block reference {key} readback mismatch.")
        if abs(math.remainder(float(ref.Rotation) - angle, math.tau)) > 1e-8:
            raise RuntimeError("Block reference rotation readback mismatch.")

    @document_write
    def insert_block(self, name: str, x: float, y: float, z: float = 0.0,
                     xscale: float = 1.0, yscale: float = 1.0, zscale: float = 1.0,
                     rotation_deg: float = 0.0) -> Any:
        return self.insert_block_with_attributes(name, x, y, z, xscale, yscale, zscale, rotation_deg)

    @require_document
    def get_all_blocks(self) -> List[Dict[str, Any]]:
        blocks = []
        block_collection = self.doc.Blocks
        count = int(com_get(block_collection, "Count", 0) or 0)
        for i in range(count):
            try:
                blk = block_collection.Item(i)
            except Exception as e:
                logger.warning(f"读取图块定义 {i} 失败: {e}")
                continue
            is_xref = bool(com_get(blk, "IsXRef", False))
            origin = com_get(blk, "Origin", [0, 0, 0])
            try:
                origin = [origin[0], origin[1], origin[2]]
            except Exception:
                origin = [0, 0, 0]
            blocks.append({
                "name": com_get(blk, "Name", ""),
                "count": 0 if is_xref else com_get(blk, "Count", 0),
                "is_layout": bool(com_get(blk, "IsLayout", False)),
                "is_xref": is_xref,
                "origin": origin,
                "path": com_get(blk, "Path", "") if is_xref else "",
            })
        return blocks

    @staticmethod
    def _xref_state(block, *, diagnostic=False) -> Dict[str, Any]:
        """Read the external database independently of the saved path. Keep enumeration inexpensive."""
        state = {"loaded": None}
        try:
            database = block.XRefDatabase
            state["loaded"] = database is not None
            if diagnostic and database is not None:
                state["model_space_id"] = com_get(com_get(database, "ModelSpace"), "ObjectID")
        except Exception as exc:
            state["database_error"] = str(exc)[:280]
            # Some versions throw when the link has no live database. Do not
            # turn a busy AutoCAD instance, an access error or a missing API
            # into a successful unload. A loaded drawing can also be empty.
            category = classify_com_error(exc)["category"]
            if category == "com_error" or (isinstance(exc, AttributeError) and hasattr(block, "_oleobj_")):
                if com_get(block, "Count") == 0:
                    state["loaded"] = False
        if diagnostic:
            state.update(handle=str(block.Handle), path=com_get(block, "Path"), count=com_get(block, "Count"))
        return state

    @require_document
    def get_xrefs(self) -> List[Dict[str, Any]]:
        """Read xref definitions only, without counting or expanding any block entities."""
        xrefs = []
        blocks = self.doc.Blocks
        for index in range(blocks.Count):
            block = blocks.Item(index)
            if block.IsXRef:
                item = {"name": str(block.Name), "path": com_get(block, "Path", "")}
                state = self._xref_state(block)
                if state["loaded"] is not None:
                    item["loaded"] = state["loaded"]
                elif hasattr(block, "_oleobj_"):
                    item["database_error"] = state.get("database_error")
                xrefs.append(item)
        return xrefs

    @staticmethod
    def _check_xref_source(block, filepath: str, active: str):
        if not block.IsXRef:
            raise ValueError(f"An ordinary block already uses the xref name {block.Name}.")
        actual = str(block.Path)
        if not os.path.isabs(actual):
            actual = os.path.join(os.path.dirname(active), actual)
        if not os.path.samefile(actual, filepath):
            raise ValueError(f"The name {block.Name} is linked to a different DWG. Found {actual}.")

    @document_write
    def attach_xref(self, filepath: str, point: Tuple[float, float, float], scale: float, rotation: float):
        name = os.path.splitext(os.path.basename(filepath))[0]
        reference = None
        try:
            if scale <= 0 or not all(math.isfinite(value) for value in (*point, scale, rotation)):
                raise ValueError("Use a finite insertion point, a positive scale and a finite rotation.")
            active = com_get(self.doc, "FullName", "")
            if active and os.path.normcase(os.path.abspath(active)) == os.path.normcase(filepath):
                raise ValueError("A drawing cannot reference itself.")
            # Two DWGs from different directories may share the same stem.
            # AutoCAD can reuse a matching definition before checking its path.
            try:
                existing = self.doc.Blocks.Item(name)
            except Exception as exc:
                if classify_com_error(exc)["category"] not in {"step_error", "com_error"}:
                    raise
                existing = None
            if existing is not None:
                self._check_xref_source(existing, filepath, active)
            angle = math.radians(rotation)
            reference = self.doc.ModelSpace.AttachExternalReference(
                filepath, name, to_variant_point(*point), scale, scale, scale, angle, False,
            )
            self._record_write()
            self._verify_block_transform(reference, name, point, (scale,) * 3, angle)
            block = self.doc.Blocks.Item(name)
            self._check_xref_source(block, filepath, active)
            available = self._xref_state(block)["loaded"]
            if available is not True:
                raise RuntimeError("The attached DWG database could not be verified.")
            return {"success": True, "handle": str(reference.Handle), "name": name, "loaded": available}
        except Exception as exc:
            message = f"附加外部参照失败: {exc}"
            if reference is not None:
                message += f" Inspect reference {com_get(reference, 'Handle', name)} before retrying."
            return {"success": False, "message": message}

    @document_write
    def set_xref_loaded(self, name: str, *, loaded: bool) -> Dict[str, Any]:
        action = "Reload" if loaded else "Unload"
        try:
            block = self.doc.Blocks.Item(name)
            if not block.IsXRef or str(block.Name).casefold() != name.casefold():
                raise ValueError(f"Expected an external reference named {name}.")
            before = self._xref_state(block, diagnostic=True)
            if loaded:
                block.Reload()
            else:
                block.Unload()
            self._record_write()
            del block
            current = self.doc.Blocks.Item(name)
            after = self._xref_state(current, diagnostic=True)
            if not current.IsXRef or after["handle"] != before["handle"] or after["path"] != before["path"]:
                raise RuntimeError("External reference identity changed.")
            # AutoCAD 2020 can expose the previous XRefDatabase immediately
            # after Unload even on a freshly reacquired block. Its definition
            # has already lost every entity. Never infer this from zero alone.
            if (not loaded and before["loaded"] is True and after["loaded"] is True
                    and before["count"] and after["count"] == 0):
                after["database_visible"] = True
                after.update(loaded=False, evidence="definition_emptied")
            if after["loaded"] is not loaded:
                raise RuntimeError(f"External database state mismatch. Before {before}. After {after}.")
            return {"success": True, "message": f"{action} verified for {name}. loaded={loaded}",
                    "loaded": loaded, "before": before, "after": after}
        except Exception as exc:
            return {"success": False, "message": f"{action} failed: {exc}"}

    @document_write
    def add_attribute(self, block_ref, tag: str, value: str = "",
                      height: float = 2.5, x: float = 0, y: float = 0, mode: int = 0,
                      z: float = 0.0, prompt: Optional[str] = None) -> Any:
        """Add ATTDEF to the specified definition before any block reference is inserted."""
        if block_ref.IsLayout or block_ref.IsXRef:
            raise ValueError("Use a local block definition for an attribute.")
        definition = block_ref.AddAttribute(height, mode, prompt or tag, to_variant_point(x, y, z), tag, value)
        self._record_write()
        if str(definition.TagString).casefold() != tag.casefold() or str(definition.TextString) != value:
            raise RuntimeError(f"Attribute definition readback failed for {tag}.")
        return definition

    @staticmethod
    def _com_entity_array(objects) -> list:
        """ActiveX methods may return a SAFEARRAY of IDispatch objects or a collection."""
        if objects is None:
            return []
        if hasattr(objects, "Count") and hasattr(objects, "Item"):
            objects = [objects.Item(i) for i in range(objects.Count)]
        return [obj if hasattr(obj, "Handle") else win32com.client.Dispatch(obj) for obj in objects]

    @staticmethod
    def _attribute_values(attributes) -> Dict[str, str]:
        result = {}
        for item in attributes or ():
            if not isinstance(item, dict) or set(item) != {"tag", "value"}:
                raise ValueError("Each attribute requires exactly tag and value.")
            tag, value = item["tag"], item["value"]
            if not isinstance(tag, str) or not tag.strip() or tag.casefold() in result:
                raise ValueError(f"Empty or duplicate attribute tag: {tag}")
            if not isinstance(value, str) or len(value) > 256 or "\x00" in value:
                raise ValueError(f"Invalid TextString for {tag}. Supply up to 256 characters without NULs.")
            result[tag.casefold()] = value
        return result

    def _reference_attributes(self, ref):
        if not ref.HasAttributes:
            return [], []
        block = self.doc.Blocks.Item(ref.Name)
        editable = [] if block.IsXRef else self._com_entity_array(ref.GetAttributes())
        constants = self._com_entity_array(ref.GetConstantAttributes())
        return editable, constants

    def _write_attributes(self, ref, values: Dict[str, str]) -> None:
        if not values:
            return
        editable, constants = self._reference_attributes(ref)
        targets = {}
        for key in values:
            if any(str(item.TagString).casefold() == key for item in constants):
                raise ValueError(f"Cannot change constant attribute {key}.")
            matches = [item for item in editable if str(item.TagString).casefold() == key]
            if len(matches) != 1:
                raise ValueError(f"Expected one editable attribute {key}, found {len(matches)}.")
            targets[key] = matches[0]
        for key, value in values.items():
            attr = targets[key]
            attr.TextString = value
            self._record_write()
            attr.Update()
            if str(attr.TextString) != value:
                raise RuntimeError(f"Attribute {key} did not retain its requested value.")
        ref.Update()

    @document_write
    def insert_block_with_attributes(self, name: str, x: float, y: float,
                                     z: float = 0.0, xscale: float = 1.0,
                                     yscale: float = 1.0, zscale: float = 1.0,
                                     rotation_deg: float = 0.0,
                                     attributes: Optional[List[Dict[str, str]]] = None) -> Any:
        """Insert one definition. Delete only that new reference if assigning or verifying attributes fails."""
        ref = None
        try:
            values = self._attribute_values(attributes)
            point = (x, y, z)
            scales = (xscale, yscale, zscale)
            if 0 in scales or not all(math.isfinite(value) for value in (*point, *scales, rotation_deg)):
                raise ValueError("Use finite coordinates, a finite rotation and nonzero scale factors.")
            definition = self.doc.Blocks.Item(name)
            if definition.IsXRef or definition.IsLayout or str(definition.Name).casefold() != name.casefold():
                raise ValueError(f"Expected a local block definition named {name}.")
            angle = math.radians(rotation_deg)
            # InsertBlock takes positive factors. A reflected reference uses a signed factor after insertion.
            ref = self.doc.ModelSpace.InsertBlock(
                to_variant_point(*point), name, abs(xscale), abs(yscale), abs(zscale), angle,
            )
            self._record_write()
            for field, scale in zip(("XScaleFactor", "YScaleFactor", "ZScaleFactor"), scales):
                if scale < 0:
                    setattr(ref, field, scale)
            self._verify_block_transform(ref, name, point, scales, angle)
            self._write_attributes(ref, values)
            return ref
        except Exception as exc:
            message = f"插入图块失败: {exc}"
            if ref is not None:
                try:
                    ref.Delete()
                except Exception as cleanup:
                    message += f" Could not remove incomplete reference {com_get(ref, 'Handle', name)}. {cleanup}"
            return {"success": False, "message": message}

    def _block_reference(self, handle):
        ref = self._get_entity(handle)
        if ref is None or str(ref.Handle).upper() != handle.strip().upper():
            raise ValueError(f"Block reference not found: {handle}")
        if ref.ObjectName not in {"AcDbBlockReference", "AcDbMInsertBlock"}:
            raise ValueError(f"Expected a block reference at {handle}.")
        return ref

    @require_document
    def get_block_attributes(self, handle: str) -> Dict[str, Any]:
        """Read editable references and constant definitions. Only ATTDEF exposes PromptString."""
        try:
            ref = self._block_reference(handle)
            editable, constants = self._reference_attributes(ref)
            prompts = {}
            if editable:
                definition = self.doc.Blocks.Item(com_get(ref, "EffectiveName", None) or ref.Name)
                for index in range(definition.Count):
                    item = definition.Item(index)
                    if item.ObjectName == "AcDbAttributeDefinition":
                        key = str(item.TagString).casefold()
                        prompts[key] = None if key in prompts else com_get(item, "PromptString", None)
            attrs = []
            for group, constant in ((editable, False), (constants, True)):
                for item in group:
                    tag = str(item.TagString)
                    attrs.append({
                        "tag": tag, "value": str(item.TextString), "handle": str(item.Handle),
                        "prompt": com_get(item, "PromptString", None) if constant else prompts.get(tag.casefold()),
                        "height": com_get(item, "Height", None),
                        "rotation": math.degrees(float(item.Rotation)),
                        "invisible": bool(item.Invisible),
                        "constant": constant,
                        "style": com_get(item, "StyleName", None),
                    })
            return {"success": True, "handle": str(ref.Handle), "attributes": attrs, "count": len(attrs)}
        except Exception as exc:
            return {"success": False, "message": f"获取属性失败: {exc}"}

    @document_write
    def set_block_attribute(self, handle: str, tag: str, value: str) -> Dict[str, Any]:
        """Edit exactly one case-insensitively matched reference. Constants stay on the shared definition."""
        try:
            values = self._attribute_values([{"tag": tag, "value": value}])
            ref = self._block_reference(handle)
            self._write_attributes(ref, values)
            return {"success": True, "message": f"已设置属性 '{tag}' = '{value}'",
                    "handle": handle, "tag": tag, "value": value}
        except Exception as exc:
            return {"success": False, "message": f"设置属性失败: {exc}"}

    # ── Entity Manipulation ────────────────────────────────

    def _require_undo_owner(self) -> None:
        """Forbid out-of-group edits even when the document has just been rebound."""
        group = getattr(self, "_undo_group", None)
        if group is not None and not same_document(group.document, self.doc):
            raise DocumentChangedError("Active drawing changed during an undo group. Write refused.")

    def _record_write(self) -> None:
        """Record confirmed mutation immediately, before any fallible readback."""
        group = getattr(self, "_undo_group", None)
        if group is not None and same_document(self.doc, group.document):
            group.wrote = True
        record_document_write()

    @require_document
    def read_condition_value(self, handle: str, kind: str) -> Any:
        """Read only the property required by a plan postcondition."""
        entity = self._retry_com_call(lambda: self.doc.HandleToObject(handle))
        actual_handle = self._retry_com_call(lambda: entity.Handle)
        if str(actual_handle).upper() != handle.upper():
            raise RuntimeError("AutoCAD returned a different entity handle.")
        if kind == "exists":
            return True
        if kind in {"text_override", "text_position", "measurement"}:
            if self._retry_com_call(lambda: entity.ObjectName) not in _DIMENSION_TYPES:
                raise ValueError(f"{handle} is not a native dimension.")
            if kind == "text_override":
                return self._retry_com_call(lambda: entity.TextOverride)
            if kind == "text_position":
                return list(self._retry_com_call(lambda: entity.TextPosition))
            return self._retry_com_call(lambda: entity.Measurement)
        if kind == "circle":
            if self._retry_com_call(lambda: entity.ObjectName) != "AcDbCircle":
                raise ValueError(f"{handle} is not an AutoCAD circle.")
            return {
                "center": list(self._retry_com_call(lambda: entity.Center)),
                "normal": list(self._retry_com_call(lambda: entity.Normal)),
                "radius": self._retry_com_call(lambda: entity.Radius),
                "layer": self._retry_com_call(lambda: entity.Layer),
            }
        if kind in {"center", "start_point", "end_point"}:
            attr = {"center": "Center", "start_point": "StartPoint", "end_point": "EndPoint"}[kind]
            return list(self._retry_com_call(lambda: getattr(entity, attr)))
        if kind == "distance":
            # Distance means a line's length or a dimension's measurement.
            attr = "Measurement" if "dimension" in entity.ObjectName.lower() else "Length"
        else:
            attr = {
                "entity_type": "ObjectName", "layer": "Layer", "radius": "Radius",
                "diameter": "Diameter", "closed": "Closed",
            }[kind]
        return self._retry_com_call(lambda: getattr(entity, attr))

    def _get_entity(self, handle: str) -> Optional[Any]:
        """Get a COM entity by handle."""
        if self.doc is None:
            self._ensure_connected()
        if self.doc is None:
            return None
        if self.acad is not None:
            active = self.acad.ActiveDocument
            if not same_document(self.doc, active):
                raise DocumentChangedError("Active document changed before entity lookup. Refresh the drawing.")
        check_document(self.doc)
        group = getattr(self, "_undo_group", None)
        if group and not same_document(group.document, self.doc):
            raise DocumentChangedError("Entity lookup blocked while another drawing owns the undo group.")
        normalized = str(handle or "").strip()
        if not normalized:
            return None
        for candidate in dict.fromkeys([normalized, normalized.upper(), normalized.lower()]):
            try:
                return self.doc.HandleToObject(candidate)
            except Exception:
                pass
        target = normalized.upper()
        for space_name in ("ModelSpace", "PaperSpace"):
            space = com_get(self.doc, space_name, None)
            if space is None:
                continue
            try:
                count = int(com_get(space, "Count", 0) or 0)
            except Exception:
                count = 0
            for index in range(count):
                try:
                    ent = space.Item(index)
                    ent_handle = str(com_get(ent, "Handle", "") or "").strip().upper()
                    if ent_handle == target:
                        return ent
                except Exception:
                    continue
        return None

    def _transform_entity(self, handle: str, operation: str, base: list, value: Any) -> Dict[str, Any]:
        """Compute independent WCS checks before dispatch. Readback never replays a write."""
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        dispatched = False
        try:
            if str(ent.Handle).upper() != handle.strip().upper():
                raise ValueError("AutoCAD returned a different handle.")
            origin = transform_checks.point(base)
            pivot = to_variant_point(*origin)
            before = transform_checks.capture(ent, operation)
            if operation == "move":
                destination = transform_checks.point(value)
                expected = before.transformed(transform_checks.translation(origin, destination))
                target = to_variant_point(*destination)
            elif operation == "rotate":
                angle = math.radians(value)
                x_axis = transform_checks.point(self.doc.GetVariable("UCSXDIR"))
                y_axis = transform_checks.point(self.doc.GetVariable("UCSYDIR"))
                expected = before.transformed(transform_checks.rotation(origin, angle, x_axis, y_axis))
            elif operation == "scale":
                expected = before.transformed(transform_checks.scaling(origin, value), value)
            else:
                raise ValueError("Unknown transform.")
            if not same_document(self.doc, self.acad.ActiveDocument):
                raise DocumentChangedError("Active drawing changed before transform.")
            dispatched = True
            if operation == "move":
                ent.Move(pivot, target)
            elif operation == "rotate":
                ent.Rotate(pivot, angle)
            else:
                ent.ScaleEntity(pivot, value)
            self._record_write()
            if not same_document(self.doc, self.acad.ActiveDocument):
                raise DocumentChangedError("Active drawing changed during transform.")
            if expected.points:
                observed = self._retry_com_call(lambda: transform_checks.capture(ent, operation))
                expected.verify(observed)
            return {"success": True, "message": f"{operation} {handle}", "handle": handle,
                    "geometry_verified": bool(expected.points)}
        except Exception as exc:
            detail = " Inspect the drawing before retrying." if dispatched else ""
            return {"success": False, "message": f"{operation} {handle}: {exc}.{detail}",
                    "write_attempted": dispatched}

    @document_write
    def move_entity(self, handle: str, from_pt: List[float],
                    to_pt: List[float]) -> Dict[str, Any]:
        return self._transform_entity(handle, "move", from_pt, to_pt)

    @document_write
    def rotate_entity(self, handle: str, base_pt: List[float],
                      angle_deg: float) -> Dict[str, Any]:
        return self._transform_entity(handle, "rotate", base_pt, angle_deg)

    @document_write
    def copy_entity(self, handle: str) -> Dict[str, Any]:
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        new_ent = ent.Copy()
        if new_ent is not None:
            self._record_write()
        new_handle = created_handle(new_ent)
        if new_handle.upper() == handle.strip().upper():
            return {"success": False, "message": "Copy returned the source handle. Rescan before continuing."}
        return {"success": True, "message": f"已复制实体 {handle}",
                "source_handle": handle, "new_handle": new_handle}

    def _delete_checked(self, ent: Any, handle: str, *, single: bool = False) -> None:
        """Use the owner's count and direct lookup. Never replay the deletion."""
        canonical = str(ent.Handle).strip()
        if not canonical or canonical.upper() != handle.strip().upper():
            raise ValueError("AutoCAD returned a different handle.")
        owner_id = com_get(ent, "OwnerID")
        owner = self.doc.ModelSpace
        if owner_id is None or com_get(owner, "ObjectID") != owner_id:
            owner = com_get(self.doc, "PaperSpace")
            if owner_id is None or com_get(owner, "ObjectID") != owner_id:
                owner = None
        count = int(owner.Count) if owner is not None else None
        if not same_document(self.doc, self.acad.ActiveDocument):
            raise DocumentChangedError("Active drawing changed before deletion.")
        ent.Delete()
        self._record_write()
        if not same_document(self.doc, self.acad.ActiveDocument):
            raise DocumentChangedError("Active drawing changed after deletion.")
        if owner is not None:
            difference = count - int(owner.Count)
            if difference < 1 or (single and difference != 1):
                raise RuntimeError("Unexpected owner count after deletion.")
            try:
                remaining = self._retry_com_call(lambda: self.doc.HandleToObject(canonical))
            except Exception as exc:
                if classify_com_error(exc)["category"] not in {"step_error", "com_error"}:
                    raise
                remaining = None
        else:
            # Objects inside block definitions can have a different owner.
            remaining = self._get_entity(canonical)
        if remaining is not None:
            raise RuntimeError("The source object was still present after deletion.")

    @document_write
    def delete_entity(self, handle: str) -> Dict[str, Any]:
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            self._delete_checked(ent, handle)
            return {"success": True, "message": f"已删除实体 {handle}"}
        except Exception as exc:
            return {"success": False, "message": f"{exc} Inspect {handle} before retrying."}

    @require_document
    def delete_entities(self, handles: List[str]) -> Dict[str, Any]:
        deleted: List[str] = []
        failed: List[Dict[str, str]] = []
        seen = set()
        for raw_handle in handles or []:
            h = str(raw_handle or "").strip()
            if not h:
                continue
            key = h.upper()
            if key in seen:
                continue
            seen.add(key)
            r = self.delete_entity(h)
            if r.get("success"):
                deleted.append(h)
            else:
                failed.append({"handle": h, "message": str(r.get("message", ""))})
        try:
            self.doc.Regen(0)
        except Exception:
            pass
        return {
            "success": not failed,
            "deleted": deleted,
            "failed": failed,
            "message": f"Deleted {len(deleted)} entities; {len(failed)} failed",
        }

    @document_write
    def mirror_entity(self, handle: str, pt1: List[float],
                      pt2: List[float]) -> Dict[str, Any]:
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        p1 = to_variant_point(*pt1)
        p2 = to_variant_point(*pt2)
        mirrored = ent.Mirror(p1, p2)
        if mirrored is not None:
            self._record_write()
        new_handle = created_handle(mirrored)
        if new_handle.upper() == handle.strip().upper():
            return {"success": False, "message": "Mirror returned the source handle. Rescan before continuing."}
        return {"success": True,
                "message": f"已镜像实体 {handle}",
                "source_handle": handle, "new_handle": new_handle}

    @document_write
    def scale_entity(self, handle: str, base_pt: List[float],
                     scale: float) -> Dict[str, Any]:
        return self._transform_entity(handle, "scale", base_pt, scale)

    @document_write
    def offset_entity(self, handle: str, distance: float) -> Dict[str, Any]:
        """Offset a polyline or curve. Returns the new entity handle."""
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        # Offset takes a distance. For direction, use positive for outside.
        try:
            offset_obj = ent.Offset(distance)
            new_handles = self._collect_object_handles(offset_obj, handle)
            return {"success": True, "source_handle": handle,
                    "message": f"已偏移实体 {handle}，距离: {distance}",
                    "new_handles": new_handles}
        except Exception as e:
            return {"success": False, "message": f"偏移失败: {e}"}

    @document_write
    def array_rectangular(self, handle: str, rows: int, cols: int,
                          row_spacing: float, col_spacing: float) -> Dict[str, Any]:
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            if rows < 1 or cols < 1 or rows * cols < 2:
                return {"success": False, "message": "行数和列数必须为正，阵列至少包含两个对象。"}
            result = ent.ArrayRectangular(rows, cols, 1,
                                          row_spacing, col_spacing, 0.0)
            return self._array_receipt(result, handle, rows * cols - 1, f"已矩形阵列实体 {handle}: {rows}x{cols}")
        except Exception as e:
            return {"success": False, "message": f"阵列失败: {e}"}

    def _array_receipt(self, result: Any, source: str, expected: int, message: str) -> Dict[str, Any]:
        """Keep partial handles for inspection without publishing them as successful outputs."""
        handles = []
        # An unreadable SAFEARRAY still invalidates the scan. Only positive evidence
        # of creation authorizes undo of a group that was previously empty.
        record_document_write()
        try:
            self._collect_object_handles(result, source, array_handles=handles)
            if len(handles) != expected:
                raise ValueError(f"Expected {expected} new handles, got {len(handles)}.")
        except Exception as exc:
            return {"success": False, "source_handle": source, "new_handles": handles,
                    "expected_new_count": expected,
                    "message": f"Array readback failed. {exc} Inspect before retrying.\n  new_handles: {handles}"}
        return {"success": True, "source_handle": source, "new_handles": handles, "message": message}

    def _collect_object_handles(self, result: Any, source: str, *,
                                array_handles: Optional[List[str]] = None) -> List[str]:
        """Read an ActiveX result once. Arrays retain all confirmed copies even on a partial read."""
        if result is None:
            record_document_write()
            raise RuntimeError("AutoCAD returned no new objects. Rescan before retrying.")
        if isinstance(result, (list, tuple)):
            objects = result
            if objects and array_handles is None:
                self._record_write()
        else:
            count = self._retry_com_call(lambda: getattr(result, "Count", None))
            if isinstance(count, int):
                if count > 0 and array_handles is None:
                    self._record_write()
                objects = (self._retry_com_call(lambda index=i: result.Item(index)) for i in range(count))
            else:
                if array_handles is None:
                    self._record_write()
                objects = (result,)

        handles = [] if array_handles is None else array_handles
        source_key = source.strip().upper()
        seen = set()
        problem = None
        for obj in objects:
            try:
                handle = created_handle(obj)
            except Exception as exc:
                if array_handles is None:
                    raise
                problem = problem or str(exc) or "Unreadable array handle."
                continue
            key = handle.upper()
            if key == source_key:
                continue
            if key in seen:
                if array_handles is not None:
                    problem = problem or f"Repeated array handle {handle}."
                continue
            if array_handles is not None and not handles:
                self._record_write()
            handles.append(handle)
            seen.add(key)
        if problem:
            raise RuntimeError(problem)
        if not handles:
            record_document_write()
            raise RuntimeError("AutoCAD returned no distinct new handles. Rescan before retrying.")
        return handles

    @document_write
    def array_polar(self, handle: str, count: int, angle_deg: float,
                    center: List[float]) -> Dict[str, Any]:
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            if count < 2:
                return {"success": False, "message": "环形阵列至少包含两个对象。"}
            pt = to_variant_point(*center)
            result = ent.ArrayPolar(count, angle_deg * math.pi / 180.0, pt)
            return self._array_receipt(result, handle, count - 1, f"已环形阵列 {count} 个，角度: {angle_deg}°")
        except Exception as e:
            return {"success": False, "message": f"阵列失败: {e}"}

    # ── 3D Entity Operations ─────────────────────────────

    @document_write
    def rotate_3d(self, handle: str, axis_p1: List[float],
                   axis_p2: List[float], angle_deg: float) -> Dict[str, Any]:
        """Rotate an entity around a 3D axis defined by two points."""
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            p1 = to_variant_point(*axis_p1)
            p2 = to_variant_point(*axis_p2)
            ent.Rotate3D(p1, p2, angle_deg * math.pi / 180.0)
            return {"success": True, "message": f"已3D旋转实体 {handle} {angle_deg}°"}
        except Exception as e:
            return {"success": False, "message": f"3D旋转失败: {e}"}

    @document_write
    def mirror_3d(self, handle: str, p1: List[float], p2: List[float],
                   p3: List[float]) -> Dict[str, Any]:
        """Mirror an entity across a 3D plane defined by 3 points."""
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            if any(len(point) != 3 or not all(map(math.isfinite, point)) for point in (p1, p2, p3)):
                raise ValueError("Expected three finite XYZ points.")
            u = tuple(b - a for a, b in zip(p1, p2))
            v = tuple(b - a for a, b in zip(p1, p3))
            normal = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0])
            if not any(normal) or not all(map(math.isfinite, normal)):
                raise ValueError("Three non-collinear points are required for a mirror plane.")
            source = created_handle(ent)
            pt1 = to_variant_point(*p1)
            pt2 = to_variant_point(*p2)
            pt3 = to_variant_point(*p3)
            mirrored = ent.Mirror3D(pt1, pt2, pt3)
            record_document_write()
            new_handle = created_handle(mirrored)
            if new_handle.upper() == source.upper():
                raise RuntimeError("Mirror3D returned the source handle. Rescan before continuing.")
            return {"success": True, "message": f"已3D镜像实体 {handle}",
                    "source_handle": source, "new_handle": new_handle}
        except Exception as e:
            return {"success": False, "message": f"3D镜像失败: {e}"}

    # ── Advanced Entity Methods ───────────────────────────

    @require_document
    def get_bounding_box(self, handle: str) -> Dict[str, Any]:
        """Get the axis-aligned bounding box of an entity."""
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            min_pt, max_pt = ent.GetBoundingBox()
            if self._retry_com_call(lambda: getattr(ent, "ObjectName", None)) == "AcDbMInsertBlock":
                min_pt, max_pt = minsert.array_bounds(ent, min_pt, max_pt)
            return {"success": True,
                    "bbox": [min_pt[0], min_pt[1], max_pt[0], max_pt[1]],
                    "min": [min_pt[0], min_pt[1], min_pt[2]],
                    "max": [max_pt[0], max_pt[1], max_pt[2]],
                    "width": max_pt[0] - min_pt[0],
                    "height": max_pt[1] - min_pt[1],
                    "depth": max_pt[2] - min_pt[2]}
        except Exception as e:
            return {"success": False, "message": f"获取包围盒失败: {e}"}

    @require_document
    def intersect_with(self, handle1: str, handle2: str,
                        option: int = 0) -> Dict[str, Any]:
        """Find intersection points between two entities.
        option: 0=extendNone, 1=extendThis, 2=extendOther, 3=extendBoth"""
        ent1 = self._get_entity(handle1)
        ent2 = self._get_entity(handle2)
        if ent1 is None or ent2 is None:
            return {"success": False, "message": "未找到实体"}
        try:
            points = ent1.IntersectWith(ent2, option)
            if points is None:
                return {"success": True, "points": [], "count": 0}
            # Result is flat array [x1,y1,z1, x2,y2,z2, ...]
            pts = []
            for i in range(0, len(points), 3):
                pts.append([round(points[i], 6), round(points[i+1], 6), round(points[i+2], 6)])
            return {"success": True, "points": pts, "count": len(pts)}
        except Exception as e:
            return {"success": False, "message": f"求交失败: {e}"}

    @document_write
    def explode_entity(self, handle: str, *, block_only: bool = False) -> Dict[str, Any]:
        """Replace the source only after resolving every native Explode output."""
        new_handles = []
        retained = True
        try:
            ent = self._get_entity(handle)
            if ent is None or str(ent.Handle).upper() != handle.strip().upper():
                raise ValueError(f"Entity not found: {handle}")
            if ent.ObjectName in {"AcDbBlockReference", "AcDbMInsertBlock"}:
                if self.doc.Blocks.Item(ent.Name).IsXRef:
                    raise ValueError("External references cannot be exploded.")
            elif block_only:
                raise ValueError("Use explode_block on a local block reference.")
            # Explode returns a SAFEARRAY of new entities and retains its source.
            raw = ent.Explode()
            self._record_write()
            outputs = self._com_entity_array(raw)
            if not outputs:
                raise RuntimeError("AutoCAD returned no components. The source was retained.")
            seen = {str(ent.Handle).upper()}
            for item in outputs:
                key = str(item.Handle).upper()
                if not key or key in seen or item.OwnerID != ent.OwnerID:
                    raise RuntimeError("Unexpected component identity or drawing space.")
                seen.add(key)
                native = self._get_entity(key)
                if native is None or str(native.Handle).upper() != key or native.ObjectID != item.ObjectID:
                    raise RuntimeError(f"Could not verify exploded component {key}.")
                new_handles.append(key)
            check_document(self.acad.ActiveDocument)
            retained = None
            self._delete_checked(ent, handle, single=True)
            return {"success": True, "message": f"已分解实体 {handle}，生成 {len(new_handles)} 个实体",
                    "new_handles": new_handles, "source_handle": handle, "source_retained": False}
        except Exception as exc:
            message = f"分解失败: {exc}"
            if new_handles:
                message += f" Inspect components {new_handles} before retrying."
            return {"success": False, "message": message, "new_handles": new_handles,
                    "source_handle": handle, "source_retained": retained}

    # ── Entity Properties ──────────────────────────────────

    @staticmethod
    def _lineweight_mode(value: Any) -> str:
        return {
            -1: "ByLayer",
            -2: "ByBlock",
            -3: "Default",
        }.get(value, "explicit")

    @classmethod
    def _validated_lineweight(cls, value: Any) -> int:
        numeric = int(value)
        allowed = {
            -3, -2, -1, 0, 5, 9, 13, 15, 18, 20, 25, 30, 35, 40,
            50, 53, 60, 70, 80, 90, 100, 106, 120, 140, 158, 200, 211,
        }
        if numeric not in allowed:
            raise ValueError(f"Unsupported AutoCAD lineweight enum: {numeric}")
        return numeric

    @staticmethod
    def _transparency(value: Any) -> str:
        if isinstance(value, str):
            mode = {"bylayer": "ByLayer", "byblock": "ByBlock"}.get(value.strip().lower())
            if mode:
                return mode
        percentage = float(value)
        if isinstance(value, bool) or not percentage.is_integer() or not 0 <= percentage <= 90:
            raise ValueError("Expected an integer from 0 to 90, ByLayer, or ByBlock.")
        return str(int(percentage))

    @document_write
    def set_entity_properties(self, handle: str, **kwargs) -> Dict[str, Any]:
        """Set native properties and verify each requested value by readback."""
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        property_names = {
            "color": "Color", "layer": "Layer", "linetype": "Linetype",
            "linetypescale": "LinetypeScale", "lineweight": "Lineweight",
            "visible": "Visible", "transparency": "EntityTransparency",
            "closed": "Closed",
            "material": "Material", "thickness": "Thickness", "elevation": "Elevation",
        }
        changed: Dict[str, Any] = {}
        errors: List[str] = []
        for key, value in kwargs.items():
            property_name = property_names.get(key)
            if not property_name:
                errors.append(f"Unsupported property: {key}")
                continue
            try:
                native_value = value
                if key == "lineweight":
                    native_value = self._validated_lineweight(value)
                elif key in {"color"}:
                    native_value = int(value)
                elif key == "transparency":
                    native_value = self._transparency(value)
                elif key in {"linetypescale", "thickness", "elevation"}:
                    native_value = float(value)
                elif key in {"visible", "closed"}:
                    native_value = bool(value)
                elif key in {"layer", "linetype", "material"}:
                    native_value = str(value)
                if not com_set(ent, property_name, native_value):
                    raise RuntimeError(f"{property_name} is not writable")
                self._record_write()
                changed[key] = native_value
            except Exception as exc:
                logger.warning("设置属性 %s 失败: %s", key, exc)
                errors.append(f"{key}: {exc}")
        if changed:
            try:
                ent.Update()
            except Exception:
                pass
        native_readback: Dict[str, Any] = {}
        verified_changed = dict(changed)
        for key in changed:
            property_name = property_names[key]
            actual = com_get(ent, property_name, None)
            native_readback[key] = actual
            expected = changed[key]
            equal = (
                actual is not None and math.isclose(float(actual), float(expected), rel_tol=0.0, abs_tol=1e-9)
                if key in {"color", "linetypescale", "lineweight", "thickness", "elevation"}
                else actual == expected
            )
            if actual is None or not equal:
                verified_changed.pop(key, None)
                errors.append(f"{key} readback mismatch: requested={expected}, actual={actual}")
        if "lineweight" in native_readback:
            native_readback["lineweight_mode"] = self._lineweight_mode(native_readback["lineweight"])
        return {
            "success": not errors,
            "message": f"已修改 {len(verified_changed)} 个属性" if not errors else "属性写入或原生回读失败: " + "; ".join(errors),
            "changed": verified_changed,
            "errors": errors,
            "native_readback": native_readback,
        }

    @require_document
    def get_entity_properties(self, handle: str, *,
                              max_detail_items: Optional[int] = None,
                              table_cell_offset: int = 0, table_cell_limit: int = 0) -> Dict[str, Any]:
        """Get readable properties; optionally bound variable-length details.

        Existing callers retain complete geometry. Selection inspection requests
        a bounded preview, with original counts for every truncated field.
        """
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            truncated_fields = {}

            def bounded(value, field, stride=1):
                if value is None or max_detail_items is None:
                    return value
                if value and isinstance(value[0], (list, tuple)):
                    stride = 1
                if len(value) > max_detail_items * stride:
                    truncated_fields[field] = len(value) // stride
                    return value[:max_detail_items * stride]
                return value

            props = {
                "handle": com_get(ent, "Handle", ""),
                "object_name": com_get(ent, "ObjectName", ""),
                "object_id": com_get(ent, "ObjectID", None),
                "layer": com_get(ent, "Layer", "0"),
                "color": com_get(ent, "Color", 256),
                "linetype": com_get(ent, "Linetype", "ByLayer"),
                "linetypescale": com_get(ent, "LinetypeScale", None),
                "lineweight": com_get(ent, "Lineweight", None),
                "visible": com_get(ent, "Visible", None),
            }
            lineweight = props.get("lineweight")
            props["lineweight_mode"] = self._lineweight_mode(lineweight)
            props["effective_lineweight"] = lineweight
            if lineweight == -1:
                try:
                    layer = self.doc.Layers.Item(props["layer"])
                    props["layer_lineweight"] = com_get(layer, "Lineweight", None)
                    props["effective_lineweight"] = props["layer_lineweight"]
                except Exception:
                    props["layer_lineweight"] = None
                    props["effective_lineweight"] = None
            # Extended properties
            try:
                props["has_extension_dictionary"] = ent.HasExtensionDictionary
            except Exception:
                pass
            try:
                props["material"] = ent.Material
            except Exception:
                pass
            try:
                props["plot_style_name"] = ent.PlotStyleName
            except Exception:
                pass
            try:
                props["thickness"] = ent.Thickness
            except Exception:
                pass
            try:
                props["elevation"] = ent.Elevation
            except Exception:
                pass
            try:
                props["entity_transparency"] = ent.EntityTransparency
            except Exception:
                pass
            # TrueColor
            try:
                tc = ent.TrueColor
                props["true_color"] = {"red": tc.Red, "green": tc.Green, "blue": tc.Blue}
            except Exception:
                pass
            # Hyperlinks count
            try:
                props["hyperlink_count"] = ent.Hyperlinks.Count
            except Exception:
                pass
            # Type-specific properties
            obj_name = ent.ObjectName
            if obj_name == "AcDbLine":
                props.update({
                    "start_point": list(ent.StartPoint),
                    "end_point": list(ent.EndPoint),
                    "length": ent.Length,
                    "angle": ent.Angle,
                    "delta": list(ent.Delta),
                })
            elif obj_name.casefold() in ("acdbray", "acdbxline"):
                props["base_point"] = list(ent.BasePoint)
                props["direction_vector"] = list(ent.DirectionVector)
            elif obj_name == "AcDbCircle":
                props.update({
                    "center": list(ent.Center),
                    "radius": ent.Radius,
                    "normal": self._scan_point(com_get(ent, "Normal", None)),
                    "diameter": ent.Diameter,
                    "circumference": ent.Circumference,
                    "area": ent.Area,
                })
            elif obj_name == "AcDbArc":
                start_parameter = float(ent.StartAngle)
                end_parameter = float(ent.EndAngle)
                props.update({
                    "center": list(ent.Center),
                    "radius": ent.Radius,
                    "normal": list(ent.Normal),
                    "start_point": list(ent.StartPoint),
                    "end_point": list(ent.EndPoint),
                    "start_angle": start_parameter,
                    "end_angle": end_parameter,
                    "angle_unit": "radian",
                    "start_parameter": start_parameter,
                    "end_parameter": end_parameter,
                    "parameter_unit": "radian",
                    "arc_length": ent.ArcLength,
                    "area": ent.Area,
                })
            elif obj_name == "AcDbEllipse":
                start_parameter = float(ent.StartParameter)
                end_parameter = float(ent.EndParameter)
                props.update({
                    "center": list(ent.Center),
                    "major_axis": list(ent.MajorAxis),
                    "minor_axis": list(ent.MinorAxis),
                    "radius_ratio": ent.RadiusRatio,
                    "normal": list(ent.Normal),
                    "start_point": list(ent.StartPoint),
                    "end_point": list(ent.EndPoint),
                    "start_angle": start_parameter * 180.0 / math.pi,
                    "end_angle": end_parameter * 180.0 / math.pi,
                    "angle_unit": "degree",
                    "start_parameter": start_parameter,
                    "end_parameter": end_parameter,
                    "parameter_unit": "radian",
                    "is_arc": abs((end_parameter - start_parameter) - (2.0 * math.pi)) > 1e-6,
                    "area": ent.Area,
                })
            elif obj_name in ("AcDbPolyline", "AcDb2dPolyline", "AcDb3dPolyline"):
                coordinate_step = 2 if obj_name == "AcDbPolyline" else 3
                planar = obj_name != "AcDb3dPolyline"
                normal = self._scan_point(com_get(ent, "Normal")) if planar else None
                elevation = com_get(ent, "Elevation", 0.0) if planar else None
                coordinates = com_get(ent, "Coordinates", None)
                coordinates = bounded(coordinates, "vertices", coordinate_step)
                vertices = (
                    self._scan_coordinate_points(coordinates, coordinate_step)
                    if obj_name == "AcDb3dPolyline"
                    else self._scan_ocs_points_to_wcs(
                        coordinates,
                        step=coordinate_step,
                        normal=normal,
                        elevation=elevation,
                    )
                )
                props.update({
                    "length": ent.Length,
                    "area": ent.Area if planar else None,
                    "closed": ent.Closed,
                    "vertices": vertices,
                    "vertices_coordinate_system": "WCS",
                    "normal": normal,
                    "elevation": elevation,
                })
            elif obj_name == "AcDbSpline":
                raw_fit_points = com_get(ent, "FitPoints", None)
                # Preserve the true endpoint/count even when returning a prefix.
                last_fit_point = self._scan_points(raw_fit_points[-3:])[-1:] if raw_fit_points else []
                fit_points = self._scan_points(bounded(raw_fit_points, "fit_points", 3))
                control_points = self._scan_points(bounded(
                    com_get(ent, "ControlPoints", None), "control_points", 3
                ))
                knots = list(bounded(com_get(ent, "Knots", []) or [], "knots"))
                weights = list(bounded(com_get(ent, "Weights", []) or [], "weights"))
                start_tangent = self._scan_point(com_get(ent, "StartTangent", None))
                end_tangent = self._scan_point(com_get(ent, "EndTangent", None))
                closed = bool(com_get(ent, "Closed", com_get(ent, "Closed2", False)))
                props.update({
                    "degree": com_get(ent, "Degree", 0),
                    "number_of_fit_points": truncated_fields.get("fit_points", len(fit_points)),
                    "is_closed": closed,
                    "closed": closed,
                    "start_point": fit_points[0] if fit_points else None,
                    "end_point": last_fit_point[0] if last_fit_point else None,
                    "fit_points": fit_points,
                    "control_points": control_points,
                    "knots": knots,
                    "weights": weights,
                    "start_tangent": start_tangent,
                    "end_tangent": end_tangent,
                })
            elif obj_name in ("AcDbBlockReference", "AcDbMInsertBlock"):
                props.update({
                    "block_name": str(ent.Name),
                    "effective_name": str(com_get(ent, "EffectiveName", None) or ent.Name),
                    "insertion_point": self._scan_point(ent.InsertionPoint),
                    "scale": [float(ent.XScaleFactor), float(ent.YScaleFactor), float(ent.ZScaleFactor)],
                    "rotation": float(ent.Rotation),
                    "has_attributes": bool(ent.HasAttributes),
                })
                if obj_name == "AcDbMInsertBlock":
                    props.update(minsert.properties(ent))
            elif obj_name == "AcDbLeader":
                note = com_get(ent, "Annotation", None)
                props.update({
                    "leader_type": com_get(ent, "Type", None),
                    "annotation_handle": com_get(note, "Handle", None),
                    "annotation_type": com_get(note, "ObjectName", None),
                })
            elif obj_name in ("AcDbText", "AcDbMText"):
                props.update({
                    "text_string": ent.TextString,
                    "height": ent.Height,
                    "rotation": ent.Rotation,
                    "insertion_point": list(ent.InsertionPoint) if hasattr(ent, 'InsertionPoint') else None,
                    "style_name": com_get(ent, "StyleName", None),
                })
                if obj_name == "AcDbText":
                    props.update({
                        "alignment": com_get(ent, "Alignment", None),
                        "alignment_point": self._scan_point(com_get(ent, "TextAlignmentPoint", None)),
                        "oblique_angle": com_get(ent, "ObliqueAngle", None),
                        "scale_factor": com_get(ent, "ScaleFactor", None),
                    })
                else:
                    props["attachment_point"] = com_get(ent, "AttachmentPoint", None)
            elif obj_name in ("AcDb3dSolid", "AcDbRegion"):
                if obj_name == "AcDb3dSolid":
                    props.update({
                        "volume": ent.Volume,
                        "solid_type": com_get(ent, "SolidType"),
                        "position": self._scan_point(com_get(ent, "Position")),
                        "history": com_get(ent, "History"),
                        "show_history": com_get(ent, "ShowHistory"),
                    })
                else:
                    props.update({"area": ent.Area, "perimeter": ent.Perimeter})
                for key, attr in (
                    ("centroid", "Centroid"), ("moment_of_inertia", "MomentOfInertia"),
                    ("principal_directions", "PrincipalDirections"), ("principal_moments", "PrincipalMoments"),
                    ("product_of_inertia", "ProductOfInertia"), ("radius_of_gyration", "RadiiOfGyration"),
                ):
                    value = com_get(ent, attr)
                    # Region.ProductOfInertia is a scalar DOUBLE. A 3DSolid
                    # exposes the same member as a SAFEARRAY of three doubles.
                    props[key] = list(value) if isinstance(value, (list, tuple)) else value
                props["radii_of_gyration"] = props["radius_of_gyration"]
            elif obj_name == "AcDbViewport":
                props.update(self._pviewport_properties(ent))
            elif obj_name in ("AcDbViewTableRecord", "AcDbViewportTableRecord"):
                props.update(self._view_properties(ent))
            elif obj_name == "AcDbUCSTableRecord":
                props.update(self._ucs_properties(ent))
            elif obj_name == "AcDbRasterImage":
                props.update({
                    "image_file": ent.ImageFile,
                    "image_width": ent.ImageWidth,
                    "image_height": ent.ImageHeight,
                    "scale_factor": ent.ScaleFactor,
                    "rotation": ent.Rotation,
                    "fade": ent.Fade if hasattr(ent, 'Fade') else 0,
                    "contrast": ent.Contrast if hasattr(ent, 'Contrast') else 50,
                    "brightness": ent.Brightness if hasattr(ent, 'Brightness') else 50,
                })
            elif obj_name == "AcDbTable":
                rows, columns = int(ent.Rows), int(ent.Columns)
                props.update(rows=rows, columns=columns)
                if table_cell_limit or table_cell_offset:
                    if not 1 <= table_cell_limit <= 256 or not 0 <= table_cell_offset <= rows * columns:
                        raise ValueError("Expected a table cell limit of 1..256 and a valid offset.")
                    end = min(table_cell_offset + table_cell_limit, rows * columns)
                    cells = []
                    for i in range(table_cell_offset, end):
                        row, col = divmod(i, columns)
                        cells.append({"row": row, "col": col, "text": ent.GetText(row, col)})
                    props["cells"] = cells
                    props["next_cell_offset"] = end if end < rows * columns else None
            if (table_cell_offset or table_cell_limit) and obj_name != "AcDbTable":
                raise ValueError("A table page requires a native AutoCAD table.")
            if "dimension" in obj_name.lower():
                props.update(self._scan_dimension_properties(ent))
            props["type"] = obj_name
            if max_detail_items is not None:
                for key, value in list(props.items()):
                    if isinstance(value, str):
                        props[key] = bounded(value, key)
                props["details_truncated"] = bool(truncated_fields)
                props["truncated_fields"] = truncated_fields
            return props
        except Exception as e:
            return {"success": False, "message": f"获取属性失败: {e}", "handle": handle}

    # ── Hyperlinks ────────────────────────────────────────

    @document_write
    def add_hyperlink(self, handle: str, url: str,
                       description: str = "",
                       named_location: str = "") -> Dict[str, Any]:
        """Add a hyperlink to an entity."""
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            ent.Hyperlinks.Add(url, description, named_location)
            return {"success": True, "message": f"已添加超链接: {url}"}
        except Exception as e:
            return {"success": False, "message": f"添加超链接失败: {e}"}

    @require_document
    def get_hyperlinks(self, handle: str) -> Dict[str, Any]:
        """Get all hyperlinks on an entity."""
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            links = []
            for i in range(ent.Hyperlinks.Count):
                hl = ent.Hyperlinks.Item(i)
                links.append({
                    "url": hl.URL,
                    "description": hl.URLDescription,
                    "named_location": hl.URLNamedLocation,
                })
            return {"success": True, "hyperlinks": links, "count": len(links)}
        except Exception as e:
            return {"success": False, "message": f"获取超链接失败: {e}"}

    @document_write
    def remove_hyperlink(self, handle: str, index: int = 0) -> Dict[str, Any]:
        """Remove a hyperlink from an entity by index."""
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            hl = ent.Hyperlinks.Item(index)
            hl.Delete()
            return {"success": True, "message": "已删除超链接"}
        except Exception as e:
            return {"success": False, "message": f"删除超链接失败: {e}"}

    # ── XData (Extended Entity Data) ──────────────────────

    def _xdata_entity(self, handle: str) -> Any:
        target = xdata.canonical_handle(handle.strip() if isinstance(handle, str) else handle)
        if target == "0":
            raise ValueError("The null handle cannot own XData.")
        ent = self._get_entity(target)
        if ent is None or xdata.canonical_handle(ent.Handle) != target:
            raise ValueError(f"XData entity handle not found or mismatched: {handle}")
        return ent

    @require_document
    def get_xdata(self, handle: str, app_name: str = "") -> Dict[str, Any]:
        """Get extended data (XData) from an entity."""
        try:
            if app_name != "":
                xdata.validate_name(app_name)
            rows = xdata.decode(self._xdata_entity(handle).GetXData(app_name), app_name)
            if not rows:
                return {"success": True, "xdata": [], "count": 0,
                        "message": "无扩展数据"}
            pairs = [{"code": code, "value": str(value)} for code, value in rows]
            return {"success": True, "xdata": pairs, "count": len(pairs)}
        except Exception as e:
            return {"success": False, "message": f"获取XData失败: {e}"}

    @document_write
    def set_xdata(self, handle: str, data_pairs: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Register and verify a single application group on the same native entity."""
        phase = "validation"
        try:
            if (not isinstance(data_pairs, list) or not data_pairs or not isinstance(data_pairs[0], dict)
                    or type(data_pairs[0].get("code")) is not int or data_pairs[0]["code"] != 1001):
                raise ValueError("Expected a leading XData application name (1001).")
            app = data_pairs[0].get("value")
            records = xdata.normalize_pairs(app, data_pairs[1:])
            ent = self._xdata_entity(handle)
            if not callable(ent.SetXData) or not callable(ent.GetXData):
                raise ValueError("Entity does not support XData round trips.")
            phase = "registration"
            registration = self.create_registered_application(app)
            if registration.get("success") is not True:
                raise RuntimeError(registration.get("message") or "Registration failed.")
            if not xdata.same_name(registration["name"], app):
                raise RuntimeError("Unexpected registered application name.")
            app = registration["name"]
            codes = [1001] + [p["code"] for p in records]
            values = [app] + [p["value"] for p in records]
            xdata_type = win32com.client.VARIANT(
                pythoncom.VT_ARRAY | pythoncom.VT_I2, codes)
            xdata_value = win32com.client.VARIANT(
                pythoncom.VT_ARRAY | pythoncom.VT_VARIANT, values)
            check_document(self.acad.ActiveDocument)
            if xdata.canonical_handle(ent.Handle) != xdata.canonical_handle(handle.strip()):
                raise RuntimeError("Entity handle changed during registration.")
            phase = "SetXData"
            ent.SetXData(xdata_type, xdata_value)
            self._record_write()
            phase = "GetXData readback"
            rows = xdata.decode(ent.GetXData(app), app)
            check_document(self.acad.ActiveDocument)
            xdata.verify(rows, codes, values)
            return {"success": True, "message": f"已设置 {len(data_pairs)} 条扩展数据"}
        except Exception as e:
            detail = " 请先检查现有扩展数据。" if phase in ("SetXData", "GetXData readback") else ""
            return {"success": False, "message": f"设置XData失败: {handle} ({phase}): {e}{detail}"}

    # ── Extension Dictionary ──────────────────────────────

    @require_document
    def get_extension_dictionary(self, handle: str) -> Any:
        """Get or create the extension dictionary for an entity."""
        ent = self._get_entity(handle)
        if ent is None:
            return None
        # GetExtensionDictionary creates the dictionary when absent.
        existing = bool(ent.HasExtensionDictionary)
        result = ent.GetExtensionDictionary()
        if not existing:
            self._record_write()
        return result

    # ── UCS Management ─────────────────────────────────━━

    @staticmethod
    def _ucs_properties(ucs: Any) -> Dict[str, Any]:
        return {"name": ucs.Name, "origin": list(ucs.Origin),
                "x_vector": list(ucs.XVector), "y_vector": list(ucs.YVector)}

    @document_write
    def create_ucs(self, origin: List[float], x_axis_pt: List[float],
                    y_axis_pt: List[float], name: str) -> Dict[str, Any]:
        """Create a named UCS."""
        try:
            o = to_variant_point(*origin)
            x = to_variant_point(*x_axis_pt)
            y = to_variant_point(*y_axis_pt)
            ucs = self.doc.UserCoordinateSystems.Add(o, x, y, name)
            self._record_write()
            if ucs.Name.casefold() != name.casefold():
                raise ValueError("AutoCAD did not return the requested UCS.")
            return {"success": True, "message": f"已创建UCS '{name}'", "name": name}
        except Exception as e:
            return {"success": False, "message": f"创建UCS失败: {e}"}

    @require_document
    def get_all_ucs(self) -> List[Dict[str, Any]] | Dict[str, Any]:
        """List all named UCS definitions."""
        try:
            ucss = self.doc.UserCoordinateSystems
            return [self._ucs_properties(ucss.Item(i)) for i in range(ucss.Count)]
        except Exception as e:
            return {"success": False, "message": f"读取UCS列表失败: {e}"}

    @document_write
    def set_active_ucs(self, name: str) -> Dict[str, Any]:
        """Set the active UCS by name."""
        try:
            self.doc.ActiveUCS = self.doc.UserCoordinateSystems.Item(name)
            self._record_write()
            active = self._sysvar("UCSNAME")
            if active is None:
                active = self.doc.ActiveUCS.Name
            if active.casefold() != name.casefold():
                raise ValueError(f"AutoCAD reports the active UCS as '{active}'.")
            return {"success": True, "message": f"已激活UCS '{name}'"}
        except Exception as e:
            return {"success": False, "message": f"设置UCS失败: {e}"}

    @require_document
    def get_active_ucs(self) -> Dict[str, Any]:
        """Get the current active UCS."""
        try:
            # ActiveUCS raises for an unnamed frame, including the default WCS.
            # Reading it must never create or activate a temporary named UCS.
            name = self._sysvar("UCSNAME")
            if name != "":
                ucs = com_get(self.doc, "ActiveUCS")
                if ucs is not None:
                    return self._ucs_properties(ucs)
            return {"name": name or "", "origin": list(self.doc.GetVariable("UCSORG")),
                    "x_vector": list(self.doc.GetVariable("UCSXDIR")),
                    "y_vector": list(self.doc.GetVariable("UCSYDIR")),
                    "source": "system_variables"}
        except Exception as e:
            return {"success": False, "error": str(e)}

    # ── Selection ──────────────────────────────────────────

    def _retry_com_call(self, func, attempts: int = 2, delay: float = 0.5, *, mandatory_reads=()):
        # One retry at most. Only known, read-only members may opt in to
        # recovery from a rejected GetIDsOfNames hidden by dynamic dispatch.
        del attempts
        for attempt in range(2):
            try:
                return func()
            except Exception as exc:
                self.last_com_error = classify_com_error(exc)
                if attempt == 1:
                    raise
                if self.last_com_error["retryable"]:
                    time.sleep(delay)
                elif (not isinstance(exc, AttributeError) or not str(exc).endswith(mandatory_reads)
                      or not self._wait_quiescent(timeout=2.0)):
                    raise
        raise RuntimeError("unreachable COM retry state")

    def _selection_count(self, ss) -> int:
        return int(self._retry_com_call(lambda: ss.Count, mandatory_reads=(".Count",)))

    def _selection_handle(self, ss, index: int) -> str:
        return self._retry_com_call(lambda: ss.Item(index).Handle, mandatory_reads=(".Item", ".Handle"))

    def _named_selection(self, name: str, *, optional: bool = False) -> Any:
        """Look up a named set. Missing and temporarily unreadable are different."""
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Selection set name cannot be blank.")
        sets = self.doc.SelectionSets
        try:
            return self._retry_com_call(lambda: sets.Item(name))
        except Exception as exc:
            if classify_com_error(exc)["retryable"]:
                raise
            # Key-not-found error text depends on the AutoCAD language pack.
            for index in range(int(sets.Count)):
                candidate = sets.Item(index)
                if candidate.Name.casefold() == name.casefold():
                    return candidate
        if optional:
            return None
        raise ValueError(f"Selection set {name!r} does not exist in this drawing.")

    @require_document
    def create_selection_set(self, name: str) -> Any:
        # Select adds members to the current contents. Never reuse stale members.
        existing = self._named_selection(name, optional=True)
        if existing is None:
            return self.doc.SelectionSets.Add(name)
        existing.Clear()
        if int(existing.Count):
            raise RuntimeError(f"AutoCAD did not clear selection set {name!r}.")
        return existing

    def _select(self, name: str, select, max_handles: Optional[int] = None) -> Dict[str, Any]:
        """Select once, retry only reads and discard an incomplete set on failure."""
        ss = None
        try:
            ss = self.create_selection_set(name)
            select(ss)
            if not self._wait_quiescent(timeout=2.0):
                raise RuntimeError("AutoCAD did not finish the selection.")
            count = self._selection_count(ss)
            limit = count if max_handles is None else min(count, max_handles)
            handles = []
            for index in range(limit):
                handle = self._selection_handle(ss, index)
                if not handle:
                    raise RuntimeError(f"Missing handle at selection index {index}.")
                handles.append(str(handle))
            return {"success": True, "count": count, "handles": handles, "name": name,
                    "selected": True, "truncated": count > len(handles)}
        except Exception as exc:
            if ss is not None:
                try:
                    _release_selection_set(ss, self._wait_quiescent)
                except Exception as cleanup_error:
                    return {"success": False, "message": f"Selection failed: {exc}. Could not remove {name}: {cleanup_error}"}
            return {"success": False, "message": f"Selection failed: {exc}"}

    def _selection_view_warning(self, points, *, window: bool = False) -> Optional[str]:
        """Check a selection against the live display without zooming or changing system variables."""
        advice = ("AutoCAD screen selection may be incomplete, even when the count is zero. "
                  "Use zoom_window with a margin and regen, then repeat before editing.")
        try:
            if self.doc.GetVariable("PERSPECTIVE"):
                return f"Perspective viewport. {advice}"
            height = float(self.doc.GetVariable("VIEWSIZE"))
            sx, sy = map(float, self.doc.GetVariable("SCREENSIZE")[:2])
            if not all(math.isfinite(n) and n > 0 for n in (height, sx, sy)):
                raise ValueError("Invalid viewport size.")
            # VIEWCTR is UCS. Convert the center and the two display unit
            # vectors to WCS, keeping COM traffic constant for long fences.
            utility = self.doc.Utility
            center = utility.TranslateCoordinates(to_variant_point(*self.doc.GetVariable("VIEWCTR")), 1, 0, False)
            right = utility.TranslateCoordinates(to_variant_point(1, 0, 0), 2, 0, True)
            up = utility.TranslateCoordinates(to_variant_point(0, 1, 0), 2, 0, True)
            if not all(len(v) == 3 and all(math.isfinite(n) for n in v) for v in (center, right, up)):
                raise ValueError("Invalid viewport basis.")
            if not all(math.isclose(math.hypot(*axis), 1, abs_tol=1e-6) for axis in (right, up)):
                raise ValueError("Unreliable display scale.")
            first = None
            pixel = height / sy
            for point in points:
                dx, dy = point[0] - center[0], point[1] - center[1]
                dz = (point[2] if len(point) == 3 else 0) - center[2]
                x = (dx * right[0] + dy * right[1] + dz * right[2]) / pixel
                y = (dx * up[0] + dy * up[1] + dz * up[2]) / pixel
                if not (abs(x) < (sx - 1) / 2 and abs(y) < (sy - 1) / 2):
                    return f"Selection reaches or exceeds the viewport edge. {advice}"
                if window and first is not None and min(abs(x - first[0]), abs(y - first[1])) < 1:
                    return f"Selection window is smaller than one viewport pixel. {advice}"
                first = x, y
        except Exception:
            return f"Could not verify viewport coverage. {advice}"
        return None

    def _view_checked_selection(self, result, points, *, window: bool = False) -> Dict[str, Any]:
        if result.get("success"):
            warning = self._selection_view_warning(points, window=window)
            if warning:
                result["warning"] = warning
        return result

    @require_document
    def select_by_window(self, pt1: List[float], pt2: List[float],
                         ss_name: str = "MCP_TEMP_SS") -> Dict[str, Any]:
        result = self._select(ss_name, lambda ss: ss.Select(0, to_variant_point(*pt1), to_variant_point(*pt2)))
        return self._view_checked_selection(result, [pt1, pt2], window=True)

    @require_document
    def select_by_crossing(self, pt1: List[float], pt2: List[float],
                           ss_name: str = "MCP_TEMP_SS") -> Dict[str, Any]:
        result = self._select(ss_name, lambda ss: ss.Select(1, to_variant_point(*pt1), to_variant_point(*pt2)))
        return self._view_checked_selection(result, [pt1, pt2], window=True)

    @require_document
    def select_all(self, ss_name: str = "MCP_TEMP_SS",
                   max_handles: int = 200,
                   max_com_selection: int = 1000) -> Dict[str, Any]:
        model_space = self.doc.ModelSpace
        entity_count = int(self._retry_com_call(lambda: model_space.Count))
        if entity_count > max_com_selection:
            # A sampled response must not leave an older global selection
            # available to a subsequent erase_selection_entities call.
            prior = self._named_selection(ss_name, optional=True)
            if prior is not None:
                _release_selection_set(prior, self._wait_quiescent)
            handles = []
            sample_count = min(entity_count, max_handles)
            for i in range(sample_count):
                try:
                    ent = model_space.Item(i)
                    handle = com_get(ent, "Handle", "")
                    if handle:
                        handles.append(handle)
                except Exception as e:
                    logger.warning(f"读取模型空间实体 {i} 失败: {e}")
            return {
                "success": True,
                "count": entity_count,
                "handles": handles,
                "name": None,
                "selected": False,
                "truncated": entity_count > len(handles),
                "message": "Drawing is large; returned handle sample without creating a global selection set.",
            }

        return self._select(ss_name, lambda ss: ss.Select(5), max_handles)

    @require_document
    def get_current_selection(self, max_entities: int = 20,
                              detail_level: str = DetailLevel.STANDARD) -> Dict[str, Any]:
        """Read AutoCAD's current PickFirst (implied) selection without modifying it.

        ``minimal`` returns identity fields only, ``standard`` adds compact common
        geometry, and ``full`` also includes the existing detailed property
        snapshot (256 items per variable-length detail, 64 KiB total property
        payload). ``details_truncated`` marks previews; ``partial`` marks read
        errors. An empty selection succeeds; an entirely unreadable one fails.
        """
        level = str(detail_level or DetailLevel.STANDARD).strip().lower()
        allowed_levels = {
            DetailLevel.MINIMAL,
            DetailLevel.STANDARD,
            DetailLevel.FULL,
        }
        if level not in allowed_levels:
            return {
                "success": False,
                "message": (
                    "detail_level must be one of: minimal, standard, full"
                ),
            }

        limit = min(max(int(max_entities), 1), 200)
        selection = com_get(self.doc, "PickfirstSelectionSet", None)
        if selection is None:
            return {
                "success": False,
                "message": "AutoCAD did not expose PickfirstSelectionSet.",
            }

        try:
            # A failed Count read must not masquerade as an empty selection.
            count = int(self._retry_com_call(lambda: selection.Count))
        except Exception as exc:
            return {"success": False, "message": f"Could not read selection count: {exc}"}
        entities: List[Dict[str, Any]] = []
        errors: List[Dict[str, Any]] = []
        property_budget = 64 * 1024
        details_truncated = False

        for index in range(min(count, limit)):
            try:
                ent = self._retry_com_call(
                    lambda item_index=index: selection.Item(item_index)
                )
                handle = str(com_get(ent, "Handle", "") or "")
                if not handle:
                    raise ValueError("Could not read the selected entity handle")
                object_name = str(com_get(ent, "ObjectName", "Unknown") or "Unknown")
                info: Dict[str, Any] = {
                    "index": index,
                    "handle": handle,
                    "object_name": object_name,
                    "name": object_name.replace("AcDb", ""),
                    "layer": str(com_get(ent, "Layer", "0") or "0"),
                }

                if level in {DetailLevel.STANDARD, DetailLevel.FULL}:
                    info["color"] = com_get(ent, "Color", 256)
                    info["linetype"] = com_get(ent, "Linetype", "ByLayer")
                    bbox = self._scan_bbox(ent, object_name)
                    if bbox is not None:
                        info["bbox"] = bbox

                    if object_name == "AcDbLine":
                        info["start"] = self._scan_point(
                            com_get(ent, "StartPoint", None)
                        )
                        info["end"] = self._scan_point(
                            com_get(ent, "EndPoint", None)
                        )
                    elif object_name in {"AcDbCircle", "AcDbArc"}:
                        info["center"] = self._scan_point(
                            com_get(ent, "Center", None)
                        )
                        info["radius"] = float(com_get(ent, "Radius", 0.0) or 0.0)
                    elif "Polyline" in object_name:
                        coordinate_step = 2 if object_name == "AcDbPolyline" else 3
                        coordinates = com_get(ent, "Coordinates", []) or []
                        info["vertex_count"] = len(coordinates) // coordinate_step
                        info["closed"] = bool(com_get(ent, "Closed", False))
                    elif object_name in {"AcDbText", "AcDbMText"}:
                        info["text"] = str(
                            com_get(ent, "TextString", "") or ""
                        )[:500]
                    elif object_name in {"AcDbBlockReference", "AcDbMInsertBlock"}:
                        if object_name == "AcDbMInsertBlock":
                            info.update(minsert.properties(ent))
                        info["block_name"] = str(
                            com_get(
                                ent,
                                "EffectiveName",
                                com_get(ent, "Name", ""),
                            ) or ""
                        )

                    for key, property_name in (
                        ("length", "Length"),
                        ("area", "Area"),
                    ):
                        value = com_get(ent, property_name, None)
                        if value is not None:
                            try:
                                info[key] = float(value)
                            except (TypeError, ValueError, OverflowError):
                                pass

                if level == DetailLevel.FULL and handle:
                    if property_budget == 0:
                        info["details_truncated"] = True
                        details_truncated = True
                    else:
                        try:
                            properties = self.get_entity_properties(handle, max_detail_items=256)
                            if properties.get("success", True) is False:
                                raise ValueError(properties.get("message", "Could not read properties"))
                            size = len(json.dumps(properties, ensure_ascii=False).encode("utf-8"))
                            if size > property_budget:
                                property_budget = 0
                                info["details_truncated"] = True
                            else:
                                property_budget -= size
                                info["properties"] = properties
                                info["details_truncated"] = properties.get("details_truncated", False)
                            details_truncated |= info["details_truncated"]
                        except Exception as exc:
                            errors.append({"index": index, "handle": handle,
                                           "stage": "properties", "error": str(exc)})

                entities.append(info)
            except Exception as exc:
                errors.append({"index": index, "error": str(exc)})

        return {
            "success": count == 0 or bool(entities),
            "partial": bool(entities) and bool(errors),
            "source": "PickfirstSelectionSet",
            "document": str(com_get(self.doc, "Name", "") or ""),
            "count": count,
            "returned": len(entities),
            "truncated": count > limit,
            "details_truncated": details_truncated,
            "detail_level": level,
            "entities": entities,
            "errors": errors,
        }

    # ── Layer Management ───────────────────────────────────

    def _set_layer_color(self, layer, color_idx: int) -> Tuple[bool, Optional[str]]:
        """Set a layer ACI color with fallbacks for older AutoCAD COM bindings."""
        color_idx = int(color_idx)
        variants = [color_idx]
        for vt in (getattr(pythoncom, "VT_I2", None), getattr(pythoncom, "VT_I4", None)):
            if vt is not None:
                try:
                    variants.append(win32com.client.VARIANT(vt, color_idx))
                except Exception:
                    pass

        last_error = None
        for value in variants:
            try:
                layer.Color = value
                if layer.Color != color_idx:
                    raise RuntimeError(f"ACI {color_idx} did not persist")
                return True, None
            except Exception as e:
                last_error = e

        try:
            true_color = self._create_ac_cm_color()
            if not com_set(true_color, "ColorIndex", color_idx):
                aci_rgb = {
                    0: (0, 0, 0),
                    1: (255, 0, 0),
                    2: (255, 255, 0),
                    3: (0, 255, 0),
                    4: (0, 255, 255),
                    5: (0, 0, 255),
                    6: (255, 0, 255),
                    7: (255, 255, 255),
                    8: (128, 128, 128),
                    9: (192, 192, 192),
                }
                rgb = aci_rgb.get(color_idx)
                if rgb is None:
                    raise RuntimeError(
                        f"ColorIndex property was not writable for ACI {color_idx}"
                    )
                red, green, blue = rgb
                true_color.SetRGB(red, green, blue)
            if com_set(layer, "TrueColor", true_color):
                if com_get(layer.TrueColor, "ColorIndex") != color_idx:
                    raise RuntimeError("Layer true color did not retain the requested ACI.")
                return True, None
            raise RuntimeError("Layer.TrueColor property was not writable")
        except Exception as e:
            if last_error:
                return False, f"{last_error}; TrueColor fallback failed: {e}"
            return False, str(e)

    def _lookup_layer(self, layers, name: str):
        """Return None only after a complete enumeration proves absence."""
        read = self._retry_com_call
        try:
            layer = read(lambda: layers.Item(name))
        except Exception as exc:
            if (isinstance(exc, (AttributeError, PermissionError))
                    or classify_com_error(exc)["category"] not in {"step_error", "com_error"}):
                raise
            # AutoCAD's missing-key error is localized. Every drawing has layer 0.
            count = read(lambda: layers.Count)
            if type(count) is not int or count < 1:
                raise RuntimeError("Cannot confirm the layer count.") from exc
            found = {}
            for i in range(count):
                candidate = read(lambda: layers.Item(i))
                key = read(lambda: candidate.Name)
                if not isinstance(key, str) or not key.strip() or key.casefold() in found:
                    raise RuntimeError("Incomplete layer enumeration.") from exc
                found[key.casefold()] = candidate
            if "0" not in found or read(lambda: layers.Count) != count:
                raise RuntimeError("Layer collection changed or is incomplete.") from exc
            return found.get(name.casefold())
        actual = read(lambda: layer.Name)
        if not isinstance(actual, str) or actual.casefold() != name.casefold():
            raise RuntimeError("Layer lookup returned a different name.")
        return layer

    @document_write
    def create_layer(self, name: str, color_idx: int = 7,
                     linetype: str = "Continuous",
                     lineweight: Optional[int] = None) -> Dict[str, Any]:
        try:
            if type(color_idx) is not int or not 1 <= color_idx <= 255:
                raise ValueError("Layer ACI must be between 1 and 255.")
            if lineweight is not None:
                lineweight = self._validated_lineweight(lineweight)
            if not name.strip():
                raise ValueError("Layer name cannot be blank.")
            layers = self._retry_com_call(lambda: self.doc.Layers)
            layer = self._lookup_layer(layers, name)
            existing = layer is not None
            check_document(self._active_document())
            if not existing:
                try:
                    layer = layers.Add(name)
                except Exception:
                    # The server might have created the layer before losing the reply.
                    record_document_write()
                    raise
                self._record_write()
                if self._retry_com_call(lambda: layer.Name).casefold() != name.casefold():
                    raise RuntimeError("Layer name readback mismatch after Add.")
            color_set, color_warning = True, None
            if not existing or color_idx != 7:
                color_set, color_warning = self._set_layer_color(layer, color_idx)
                if not color_set:
                    return {"success": False, "existing": existing, "color_set": False,
                            "color_warning": color_warning,
                            "message": f"Layer {name} exists but its color could not be verified: {color_warning}"}
                self._record_write()
            if not existing:
                if str(com_get(layer, "Linetype", "")).casefold() != linetype.casefold():
                    layer.Linetype = linetype
                    if str(layer.Linetype).casefold() != linetype.casefold():
                        raise RuntimeError("Layer linetype readback mismatch.")
            if lineweight is not None:
                layer.Lineweight = lineweight
                self._record_write()
            actual = com_get(layer, "Lineweight", None)
            if lineweight is not None and actual != lineweight:
                raise RuntimeError(f"Layer lineweight readback mismatch: {actual}")
            return {
                "success": True,
                "message": f"图层 '{name}' 已存在" if existing else f"已创建图层 '{name}'",
                "existing": existing, "color_set": color_set, "color_warning": color_warning,
                "lineweight": actual, "lineweight_mode": self._lineweight_mode(actual),
            }
        except Exception as exc:
            return {"success": False, "message": f"创建图层失败: {exc}"}

    @document_write
    def delete_layer(self, name: str) -> Dict[str, Any]:
        try:
            layer = self.doc.Layers.Item(name)
            if layer.Name == self.doc.ActiveLayer.Name:
                return {"success": False, "message": "不能删除当前图层"}
            layer.Delete()
            return {"success": True, "message": f"已删除图层 '{name}'"}
        except Exception as e:
            return {"success": False, "message": f"删除图层失败: {e}"}

    @classmethod
    def _read_com_member(cls, obj, field: str) -> Tuple[str, Any]:
        """Resolve the spelling before a put. Never retry a failed put through an alias."""
        for member in cls._com_name_candidates(field):
            try:
                return member, getattr(obj, member)
            except AttributeError:
                continue
        raise AttributeError(f"Cannot read {field}.")

    @document_write
    def rename_layer(self, old_name: str, new_name: str) -> Dict[str, Any]:
        try:
            layer = self.doc.Layers.Item(old_name)
            member, before = self._read_com_member(layer, "Name")
            if not new_name.strip():
                raise ValueError("A nonempty layer name is required.")
            if not isinstance(before, str) or before.casefold() != old_name.casefold():
                raise ValueError(f"Unexpected source layer {before!r}.")
            if before == new_name:
                return {"success": True, "existing": True, "message": f"图层名称已为 '{new_name}'"}
            check_document(self.acad.ActiveDocument)
            setattr(layer, member, new_name)
            self._record_write()
            actual = getattr(layer, member)
            if actual == before or not isinstance(actual, str) or actual.casefold() != new_name.casefold():
                raise RuntimeError(f"Name readback mismatch: requested={new_name!r}, actual={actual!r}")
            return {"success": True, "message": f"图层已重命名: {old_name} → {new_name}"}
        except Exception as e:
            return {"success": False, "message": f"重命名失败: {old_name} → {new_name} (Name): {e}"}

    @require_document
    def get_all_layers(self) -> List[Dict[str, Any]]:
        layers = []
        for i in range(self.doc.Layers.Count):
            layer = self.doc.Layers.Item(i)
            layers.append({
                "name": com_get(layer, "Name", ""),
                "color": com_get(layer, "Color", 7),
                "linetype": com_get(layer, "Linetype", "Continuous"),
                "lineweight": com_get(layer, "Lineweight", None),
                "is_frozen": com_get(layer, "Freeze", False),
                "is_locked": com_get(layer, "Lock", False),
                "is_on": com_get(layer, "LayerOn", True),
                "is_plottable": com_get(layer, "Plottable", True),
                "description": com_get(layer, "Description", ""),
                "handle": com_get(layer, "Handle", ""),
            })
        return layers

    @staticmethod
    def _layer_flag(value: Any) -> bool:
        # VARIANT_BOOL uses -1 for true. Missing or malformed data is not false.
        if not isinstance(value, int) or value not in (-1, 0, 1):
            raise ValueError(f"Invalid layer flag {value!r}.")
        return bool(value)

    @document_write
    def set_layer_state(self, name: str, frozen: Optional[bool] = None,
                        locked: Optional[bool] = None, on: Optional[bool] = None) -> Dict[str, Any]:
        fields = (("frozen", "Freeze", frozen), ("locked", "Lock", locked), ("on", "LayerOn", on))
        field = "Layers.Item"
        changed = []
        try:
            layer = self.doc.Layers.Item(name)
            state = {}
            for key, field, requested in fields:
                if requested is None:
                    continue
                expected = self._layer_flag(requested)
                member, current = self._read_com_member(layer, field)
                if self._layer_flag(current) != expected:
                    check_document(self.acad.ActiveDocument)
                    setattr(layer, member, expected)
                    self._record_write()
                    changed.append(field)
                    actual = getattr(layer, member)
                    if self._layer_flag(actual) != expected:
                        raise RuntimeError(f"readback mismatch: requested={expected}, actual={actual!r}")
                state[key] = expected
            for key, field, requested in fields:
                if requested is None:
                    state[key] = com_get(layer, field)
                elif changed and field != changed[-1]:
                    # A later put in a combined update can affect an earlier flag.
                    actual = com_get(layer, field)
                    if self._layer_flag(actual) != state[key]:
                        raise RuntimeError(f"readback mismatch: requested={state[key]}, actual={actual!r}")
            message = f"图层 '{name}' 状态已更新" if changed else f"图层 '{name}' 状态无需更改"
            return {"success": True, "message": message, "state": state, "existing": not changed}
        except Exception as e:
            detail = f" 请先检查已提交的字段 {', '.join(changed)}。" if changed else ""
            return {"success": False, "message": f"设置图层状态失败: {name} ({field}): {e}{detail}"}

    def _lisp_string(self, value: str) -> str:
        return lisp_string(value)

    @staticmethod
    def _reject_lisp(exc: Exception) -> Dict[str, Any]:
        return {"success": False, "message": str(exc)}

    def _apply_layer_visibility(self, target: Optional[str]) -> Dict[str, Any]:
        """Check the real LayerOn flags. Only undo changes still owned by this operation."""
        doc = self.doc
        prior_layer = None
        activate = None
        changed = []
        try:
            group = getattr(self, "_undo_group", None)
            if group is not None and not same_document(group.document, doc):
                raise DocumentChangedError("Another drawing owns the active undo group.")
            # Keep only live document identities. Paths and layer names can both be reused.
            pending = getattr(self, "_layer_isolations", [])
            saved = next((item for item in pending if same_document(item[0], doc)), None)
            others = [item for item in pending if item is not saved]
            if others:
                opened = self._open_document_handles()
                others = [item for item in others if any(same_document(item[0], d) for d in opened)]
            if target is None and saved is None and pending:
                self._layer_isolations = others
                raise ValueError("No isolation belongs to the active drawing. Check the original drawing.")
            baseline = saved[1] if saved else {}
            previous = {}
            layers = doc.Layers
            active = doc.ActiveLayer
            active_key = active.Handle.upper()
            restore_key = saved[2] if saved and active_key == saved[3] else active_key
            desired = []
            checks = []
            for i in range(int(layers.Count)):
                layer = layers.Item(i)
                if self._layer_flag(layer.Freeze):
                    continue
                key = layer.Handle.upper()
                if target is not None:
                    intended = layer.Name.casefold() == target.casefold()
                    if intended:
                        activate = layer
                elif saved:
                    if key == restore_key and active_key != restore_key:
                        activate = layer
                    if key not in baseline:
                        continue
                    intended = baseline[key]
                else:
                    # Preserve standalone unisolate for callers without an earlier isolation.
                    intended = True
                current = self._layer_flag(layer.LayerOn)
                if target is not None and baseline.get(key, current) != intended:
                    previous[key] = baseline.get(key, current)
                checks.append((layer, intended))
                if current == intended:
                    continue
                desired.append((layer, intended))
            if target is not None and activate is None:
                raise ValueError(f"Layer {target!r} is missing or frozen.")
            check_document(self.acad.ActiveDocument)
            if activate is not None and activate.Handle.upper() != active_key:
                prior_layer = active
                result = self.set_current_layer(activate.Name)
                if not result.get("success"):
                    raise RuntimeError(result["message"])
            for layer, intended in desired:
                check_document(self.acad.ActiveDocument)
                changed.append((layer, intended))
                layer.LayerOn = intended
                self._record_write()
                if self._layer_flag(layer.LayerOn) != intended:
                    raise RuntimeError(f"Layer visibility readback mismatch: {layer.Name}")
            # A later assignment can affect an earlier layer through a drawing reactor.
            for layer, intended in checks:
                if self._layer_flag(layer.LayerOn) != intended:
                    raise RuntimeError(f"Layer visibility changed during the update: {layer.Name}")
            if activate is not None and doc.ActiveLayer.Handle.upper() != activate.Handle.upper():
                raise RuntimeError("Unexpected active layer after the visibility update.")
            check_document(self.acad.ActiveDocument)
            if target is not None:
                self._layer_isolations = [*others, (doc, previous, restore_key, activate.Handle.upper())]
                return {"success": True, "message": f"已隔离图层 '{target}'", "name": target}
            self._layer_isolations = others
            if saved:
                return {"success": True, "message": "已恢复本次隔离更改的图层可见性"}
            return {"success": True, "message": "已打开所有未冻结图层"}
        except Exception as exc:
            failures = []
            if prior_layer is not None or changed:
                # A setter may have raised after writing, even if restoration also fails.
                record_document_write()
            if prior_layer is not None:
                try:
                    if doc.ActiveLayer.Handle.upper() == activate.Handle.upper():
                        doc.ActiveLayer = prior_layer
                        self._record_write()
                        if doc.ActiveLayer.Handle.upper() != active_key:
                            failures.append("ActiveLayer")
                except Exception as restore:
                    failures.append(str(restore))
            for layer, intended in reversed(changed):
                try:
                    if self._layer_flag(layer.LayerOn) == intended:
                        layer.LayerOn = not intended
                        self._record_write()
                        if self._layer_flag(layer.LayerOn) == intended:
                            failures.append(layer.Name)
                except Exception as restore:
                    failures.append(str(restore))
            detail = f" Inspect layers after failed restoration: {failures}" if failures else ""
            return {"success": False, "message": f"Layer visibility update failed: {exc}.{detail}"}

    @require_document
    def isolate_layer(self, name: str) -> Dict[str, Any]:
        return self._apply_layer_visibility(name)

    @require_document
    def unisolate_layers(self) -> Dict[str, Any]:
        return self._apply_layer_visibility(None)

    @document_write
    def set_current_layer(self, name: str) -> Dict[str, Any]:
        try:
            doc = self.doc
            current = self._retry_com_call(lambda: doc.ActiveLayer.Name)
            if not isinstance(current, str) or not current.strip():
                raise RuntimeError("Could not read the active layer name.")
            if current.casefold() == name.casefold():
                return {"success": True, "existing": True, "message": f"当前图层: {name}"}
            target = self._retry_com_call(lambda: doc.Layers.Item(name))
            if self._retry_com_call(lambda: target.Name).casefold() != name.casefold():
                raise RuntimeError("Layer lookup returned a different name.")
            check_document(self._active_document())
            doc.ActiveLayer = target
            self._record_write()
            actual = self._retry_com_call(lambda: doc.ActiveLayer.Name)
            check_document(self._active_document())
            if not isinstance(actual, str) or actual.casefold() != name.casefold():
                raise RuntimeError("Active layer readback mismatch.")
            return {"success": True, "message": f"当前图层: {name}"}
        except Exception as e:
            return {"success": False, "message": f"设置图层失败: {e}"}

    # ── Style Management ───────────────────────────────────

    @require_document
    def get_text_styles(self) -> List[Dict[str, Any]]:
        styles = []
        for i in range(self.doc.TextStyles.Count):
            s = self.doc.TextStyles.Item(i)
            # AutoCAD may keep the typeface but leave FontFile empty for a
            # TrueType collection. Do not invent a filename or use the active style.
            try:
                font_info = s.GetFont()
            except Exception:
                font_info = ()
            face = font_info[0] if isinstance(font_info, (tuple, list)) and font_info else None
            styles.append({
                "name": com_get(s, "Name", ""),
                "font_file": com_get(s, "FontFile", ""),
                "typeface": face if isinstance(face, str) else "",
                "big_font_file": com_get(s, "BigFontFile", ""),
                "height": com_get(s, "Height", 0),
                "width": com_get(s, "Width", 1),
                "oblique_angle": com_get(s, "ObliqueAngle", 0),
                "is_vertical": None,  # Unavailable through IAcadTextStyle.
            })
        return styles

    @staticmethod
    def _looks_like_font_file(font: str) -> bool:
        clean = str(font or "").strip().strip('"')
        _, ext = os.path.splitext(clean)
        return ext.lower() in {".shx", ".ttf", ".ttc", ".otf", ".fon"}

    @staticmethod
    def _font_file_candidates(font: str) -> List[str]:
        clean = str(font or "").strip().strip('"')
        if not clean:
            return []
        candidates = [clean]
        _, ext = os.path.splitext(clean)
        if ext.lower() in {".ttf", ".otf", ".ttc", ".fon"} and not os.path.dirname(clean):
            for prefix, subdir in [("WINDIR", "Fonts"), ("LOCALAPPDATA", "Microsoft/Windows/Fonts")]:
                root = os.environ.get(prefix)
                if root:
                    path = os.path.join(root, subdir, clean)
                    if os.path.isfile(path):
                        candidates.append(os.path.normpath(path))
        if not ext and "\\" not in clean and "/" not in clean:
            candidates.append(f"{clean}.shx")
        return list(dict.fromkeys(candidates))

    @staticmethod
    def _com_name_candidates(name: str) -> List[str]:
        candidates = [name]
        lower = name[:1].lower() + name[1:]
        upper = name[:1].upper() + name[1:]
        for candidate in (lower, upper):
            if candidate not in candidates:
                candidates.append(candidate)
        return candidates

    @classmethod
    def _set_com_property(cls, obj, name: str, value: Any) -> bool:
        if com_set(obj, name, value):
            return True

        oleobj = getattr(obj, "_oleobj_", None)
        if oleobj is None:
            return False

        dispatch_put = getattr(pythoncom, "DISPATCH_PROPERTYPUT", 4)
        for candidate in cls._com_name_candidates(name):
            try:
                dispid = oleobj.GetIDsOfNames(candidate)
                if isinstance(dispid, (list, tuple)):
                    dispid = dispid[0]
                oleobj.Invoke(dispid, 0, dispatch_put, 0, value)
                return True
            except Exception:
                continue
        return False

    def _get_text_style_font_defaults(self, style) -> Tuple[str, bool, bool, int, int]:
        for candidate in (style, getattr(self.doc, "ActiveTextStyle", None)):
            if candidate is None:
                continue
            try:
                font_args = candidate.GetFont()
            except Exception:
                continue
            if isinstance(font_args, (list, tuple)) and len(font_args) >= 5:
                typeface, bold, italic, charset, pitch_and_family = font_args[:5]
                return (
                    str(typeface or "Arial"),
                    bool(bold),
                    bool(italic),
                    int(charset or 0),
                    int(pitch_and_family or 34),
                )
        return ("Arial", False, False, 0, 34)

    def _set_text_style_font_file(self, style, font: str) -> str:
        last_error = None
        for candidate in self._font_file_candidates(font):
            if self._set_com_property(style, "FontFile", candidate):
                return candidate
            last_error = f"unable to set FontFile to {candidate}"
        raise RuntimeError(last_error or "no font file candidate")

    def _apply_text_style_font(self, style, font: str) -> Tuple[str, str]:
        clean = str(font or "").strip()
        if not clean:
            return ("unchanged", "")
        if self._looks_like_font_file(clean):
            return ("FontFile", self._set_text_style_font_file(style, clean))

        _, bold, italic, charset, pitch_and_family = self._get_text_style_font_defaults(style)
        try:
            style.SetFont(clean, bold, italic, charset, pitch_and_family)
            return ("SetFont", clean)
        except Exception as setfont_error:
            try:
                font_file = self._set_text_style_font_file(style, clean)
                return ("FontFile", font_file)
            except Exception as fontfile_error:
                raise RuntimeError(
                    f"SetFont failed: {setfont_error}; FontFile fallback failed: {fontfile_error}"
                ) from setfont_error

    @staticmethod
    def _verify_text_style_font(style, method: str, expected: str) -> None:
        if method == "unchanged":
            return
        if method == "SetFont":
            values = style.GetFont()
            actual = values[0] if isinstance(values, (tuple, list)) and values else None
            if isinstance(actual, str) and same_typeface(expected, actual):
                return
        else:
            actual = com_get(style, "FontFile")
            if actual is None:
                # Some generated wrappers hide FontFile even though the
                # underlying IDispatch property supports a put and a get.
                ole = style._oleobj_
                dispid = ole.GetIDsOfNames("FontFile")
                if isinstance(dispid, (list, tuple)):
                    dispid = dispid[0]
                actual = ole.Invoke(dispid, 0, getattr(pythoncom, "DISPATCH_PROPERTYGET", 2), 1)
            if isinstance(actual, str) and actual:
                requested = os.path.basename(expected).casefold()
                found = os.path.basename(actual).casefold()
                # SHX fonts may be returned without the .shx suffix.
                if found == requested or found.removesuffix(".shx") == requested.removesuffix(".shx"):
                    return
        raise RuntimeError(f"{method} readback mismatch: requested={expected!r}, actual={actual!r}")

    @require_document
    def create_text_style(self, name: str, font: str = "Arial",
                          height: float = 0.0, width: float = 1.0) -> Dict[str, Any]:
        created = False
        try:
            name = str(name or "").strip()
            if not name:
                return {"success": False, "message": "创建文字样式失败: 样式名称不能为空"}
            height = float(height)
            width = float(width)
            if not math.isfinite(height) or height < 0:
                return {"success": False, "message": "创建文字样式失败: height 必须为非负有限数"}
            if not math.isfinite(width) or width <= 0:
                return {"success": False, "message": "创建文字样式失败: width 必须为正有限数"}
            style = self.doc.TextStyles.Add(name)
            created = True
            self._record_write()
            font_method, font_value = self._apply_text_style_font(style, font)
            style.Height = height
            style.Width = width
            self._verify_text_style_font(style, font_method, font_value)
            if not (math.isclose(float(style.Height), height) and math.isclose(float(style.Width), width)):
                raise RuntimeError("Text style height or width readback mismatch.")
            message = f"已创建文字样式 '{name}'"
            if font_method != "unchanged":
                message += f" ({font_method}: {font_value})"
            return {"success": True, "message": message}
        except Exception as e:
            if created:
                return {"success": False, "message": f"文字样式 '{name}' 已写入，设置未通过核对，请先检查样式: {e}"}
            return {"success": False, "message": f"创建文字样式失败: {e}"}

    @document_write
    def set_current_text_style(self, name: str) -> Dict[str, Any]:
        try:
            member, current = self._read_com_member(self.doc, "ActiveTextStyle")
            current_name = com_get(current, "Name")
            if isinstance(current_name, str) and current_name.casefold() == name.casefold():
                return {"success": True, "existing": True, "message": f"当前文字样式: {name}"}
            style = self.doc.TextStyles.Item(name)
            check_document(self.acad.ActiveDocument)
            setattr(self.doc, member, style)
            self._record_write()
            _, actual = self._read_com_member(getattr(self.doc, member), "Name")
            if not isinstance(actual, str) or actual.casefold() != name.casefold():
                raise RuntimeError(f"readback mismatch: requested={name!r}, actual={actual!r}")
            return {"success": True, "message": f"当前文字样式: {name}"}
        except Exception as e:
            return {"success": False, "message": f"设置文字样式失败: {name} (ActiveTextStyle): {e}"}

    @staticmethod
    def _dim_style_info(style) -> Dict[str, Any]:
        """IAcadDimStyle exposes identity and CopyFrom, but no dimension fields."""
        return {
            "name": str(style.Name),
            "handle": str(style.Handle),
            "linear_scale_factor": None,
            "measurement_scale": None,
            "text_height": None,
            "arrow_size": None,
            "units_format": None,
            "decimal_separator": None,
            "linear_scale_factor_source": "unavailable_on_IAcadDimStyle",
        }

    def _get_dim_style(self, name: str):
        try:
            style = self.doc.DimStyles.Item(name)
            if str(style.Name).casefold() == name.casefold():
                return style
        except Exception:
            pass
        for index in range(int(self.doc.DimStyles.Count)):
            style = self.doc.DimStyles.Item(index)
            if str(style.Name).casefold() == name.casefold():
                return style
        raise KeyError(f"Dimension style not found: {name}")

    @require_document
    def get_dim_styles(self) -> List[Dict[str, Any]]:
        """List saved identities without activating a style or changing overrides."""
        active = str(self.doc.ActiveDimStyle.Handle).upper()
        styles = []
        for i in range(self.doc.DimStyles.Count):
            info = self._dim_style_info(self.doc.DimStyles.Item(i))
            info["active"] = info["handle"].upper() == active
            if info["active"]:
                info["document_values_including_overrides"] = {
                    name: self._sysvar(name)
                    for name in ("DIMLFAC", "DIMSCALE", "DIMTXT", "DIMASZ", "DIMLUNIT", "DIMDSEP")
                }
            styles.append(info)
        return styles

    @staticmethod
    def _validated_dim_scale(value: float) -> float:
        factor = float(value)
        if not math.isfinite(factor) or factor <= 0:
            raise ValueError("LinearScaleFactor must be finite and positive")
        return factor

    @contextmanager
    def _dim_style_probe(self, name):
        """Read a saved style on a temporary dimension without activating it."""
        if self.doc.ActiveLayer.Lock:
            raise ValueError("Unlock the current layer before probing a dimension style.")
        check_document(self._active_document())
        probe = self.doc.ModelSpace.AddDimAligned(
            to_variant_point(0, 0, 0), to_variant_point(10, 0, 0), to_variant_point(5, 5, 0),
        )
        try:
            self._record_write()
            probe.StyleName = name
            probe.Update()
            if str(probe.StyleName).casefold() != name.casefold():
                raise RuntimeError("Dimension style name readback mismatch")
            yield probe
        finally:
            try:
                probe.Delete()
            except Exception as exc:
                handle = com_get(probe, "Handle", "unknown")
                raise RuntimeError(f"Could not remove temporary dimension {handle}. {exc}") from exc

    def _set_dim_style_scale(self, style, factor: float) -> float:
        """Apply only DIMLFAC to a named style and check it on an independent dimension.

        CopyFrom(document) would bake every current document override into this style.
        An ActiveX dimension starts with the named style alone. The two probes exist
        only during this explicit write and are deleted even on readback failure.
        """
        name = str(style.Name)
        for attempt in range(2):
            with self._dim_style_probe(name) as probe:
                actual = float(probe.LinearScaleFactor)
                if math.isclose(actual, factor, rel_tol=1e-10, abs_tol=1e-12):
                    return actual
                if attempt:
                    break
                probe.LinearScaleFactor = factor
                probe.Update()
                if not math.isclose(float(probe.LinearScaleFactor), factor, rel_tol=1e-10, abs_tol=1e-12):
                    raise RuntimeError("Dimension LinearScaleFactor readback mismatch")
                style.CopyFrom(probe)
        raise RuntimeError(f"DIMLFAC readback mismatch on {name}. Requested {factor:g}, got {actual:g}.")

    @document_write
    def copy_dim_style(self, source_name: Optional[str] = None, new_name: str = "",
                       linear_scale_factor: Optional[float] = None, *, source: str = "style") -> Dict[str, Any]:
        phase = "get_source_style"
        created = None
        try:
            if source == "document" and source_name is None:
                src = self.doc
                expected = {key: float(self._retry_com_call(lambda: src.GetVariable(key)))
                            for key in ("DIMTXT", "DIMASZ", "DIMLFAC")}
                if not all(math.isfinite(value) for value in expected.values()):
                    raise ValueError("Invalid document dimension overrides.")
            elif source == "style" and source_name and source_name.strip():
                src = self._get_dim_style(source_name)
            else:
                raise ValueError("Supply source_name for source='style' or omit it for source='document'.")
            phase = "validate_destination"
            if not new_name.strip() or new_name != new_name.strip():
                raise ValueError("A nonempty dimension style name without surrounding whitespace is required.")
            factor = self._validated_dim_scale(linear_scale_factor) if linear_scale_factor is not None else None
            styles = self.doc.DimStyles
            existing = {}
            for i in range(styles.Count):
                style = styles.Item(i)
                existing[str(style.Handle).upper()] = str(style.Name).casefold()
            if new_name.casefold() in existing.values():
                raise ValueError(f"Dimension style already exists: {new_name}")
            phase = "add_style"
            check_document(self._active_document())
            added = styles.Add(new_name)
            self._record_write()
            handle = str(added.Handle).upper()
            if not handle or handle in existing or str(added.Name).casefold() != new_name.casefold():
                raise RuntimeError("Unexpected identity returned by DimStyles.Add")
            created = added
            # Reacquire the named record because Add may return a limited proxy.
            destination = self._get_dim_style(new_name)
            if str(destination.Handle).upper() != handle:
                raise RuntimeError("Dimension style handle readback mismatch")
            phase = f"copy_from_{source}"
            check_document(self._active_document())
            destination.CopyFrom(src)
            info = self._dim_style_info(destination)
            message = f"已复制标注样式: {source_name or '当前文档'} → {new_name}"
            if factor is not None:
                phase = "set_and_verify_scale"
                actual = self._set_dim_style_scale(destination, factor)
                info.update(linear_scale_factor=actual, linear_scale_factor_source="dimension_readback")
                if source == "style":
                    message += f" DIMLFAC={actual:g}"
            if source == "document":
                phase = "verify_document_overrides"
                if factor is not None:
                    expected["DIMLFAC"] = factor
                with self._dim_style_probe(new_name) as probe:
                    values = {"DIMTXT": float(probe.TextHeight), "DIMASZ": float(probe.ArrowheadSize),
                              "DIMLFAC": float(probe.LinearScaleFactor)}
                for key, value in values.items():
                    if not math.isclose(value, expected[key], rel_tol=1e-9, abs_tol=1e-9):
                        raise RuntimeError(f"{key} readback mismatch on {new_name}.")
                info.update(text_height=values["DIMTXT"], arrow_size=values["DIMASZ"],
                            linear_scale_factor=values["DIMLFAC"], linear_scale_factor_source="dimension_readback")
                message += " " + " ".join(f"{key}={value:g}" for key, value in values.items())
            return {"success": True, "message": message, "style": info}
        except Exception as exc:
            message = f"复制标注样式失败({phase}): {exc}"
            if created is not None:
                try:
                    created.Delete()
                except Exception as cleanup:
                    message += f" Could not remove newly created style {new_name}. {cleanup}"
            return {"success": False, "message": message, "phase": phase}

    @document_write
    def set_current_dim_style(self, name: str,
                              linear_scale_factor: Optional[float] = None) -> Dict[str, Any]:
        try:
            style = self._get_dim_style(name)
            info = self._dim_style_info(style)
            if linear_scale_factor is not None:
                factor = self._validated_dim_scale(linear_scale_factor)
                actual = self._set_dim_style_scale(style, factor)
                info.update(linear_scale_factor=actual, linear_scale_factor_source="dimension_readback")
            self.doc.ActiveDimStyle = style
            self._record_write()
            if str(self.doc.ActiveDimStyle.Handle).upper() != info["handle"].upper():
                raise RuntimeError("Active dimension style handle readback mismatch")
            effective = float(self.doc.GetVariable("DIMLFAC"))
            info["document_values_including_overrides"] = {"DIMLFAC": effective}
            if linear_scale_factor is not None and not math.isclose(
                effective, factor, rel_tol=1e-10, abs_tol=1e-12,
            ):
                raise RuntimeError(f"Active document DIMLFAC readback mismatch. Got {effective:g}.")
            return {"success": True, "message": f"当前标注样式: {name} DIMLFAC={effective:g}", "style": info}
        except Exception as exc:
            return {"success": False, "message": f"设置标注样式失败: {exc}"}

    @require_document
    def get_dimension_properties(self, handle: str) -> Dict[str, Any]:
        try:
            ent = self._get_entity(handle)
            if ent is None:
                raise ValueError(f"Dimension not found: {handle}")
            if str(ent.Handle).upper() != handle.strip().upper():
                raise ValueError("AutoCAD returned a different entity handle.")
            entity_type = ent.ObjectName
            if entity_type not in _DIMENSION_TYPES:
                raise ValueError(f"{handle} is {entity_type}. Expected a native dimension.")
            properties = self._scan_dimension_properties(ent)
            if "measurement" not in properties:
                raise ValueError(f"Could not read native Measurement on {handle}.")
            # The two angular interfaces expose different origins. Both the
            # vertex and the plane can change without changing Measurement.
            points = {"normal": com_get(ent, "Normal")}
            if entity_type == "AcDb3PointAngularDimension":
                points["angle_vertex"] = com_get(ent, "AngleVertex")
            elif entity_type == "AcDb2LineAngularDimension":
                points["extension_line_1_start"] = com_get(ent, "ExtLine1StartPoint")
                points["extension_line_2_start"] = com_get(ent, "ExtLine2StartPoint")
            elif entity_type == "AcDbRadialDimensionLarge":
                points["override_center"] = com_get(ent, "OverrideCenter")
                points["jog_location"] = com_get(ent, "JogLocation")
            for name, raw in points.items():
                point = self._scan_point(raw)
                if point is not None and all(math.isfinite(v) for v in point):
                    properties[name] = point
            return {
                "success": True,
                "handle": str(ent.Handle),
                "entity_type": entity_type,
                **properties,
            }
        except Exception as exc:
            return {"success": False, "message": f"获取标注信息失败: {exc}", "handle": handle}

    # ── View Operations ────────────────────────────────────

    def _sysvar(self, name: str, default: Any = None) -> Any:
        try:
            doc = self.doc
            return self._retry_com_call(lambda: doc.GetVariable(name))
        except Exception:
            return default

    @staticmethod
    def _point_list(value: Any,
                    default: Optional[List[float]] = None,
                    dimensions: int = 3) -> List[float]:
        fallback = list(default or [0.0, 0.0, 0.0])[:dimensions]
        while len(fallback) < dimensions:
            fallback.append(0.0)
        try:
            items = list(value)
            result = [float(items[index]) for index in range(min(len(items), dimensions))]
            while len(result) < dimensions:
                result.append(0.0)
            return result
        except Exception:
            return fallback

    def _after_view_change(self) -> None:
        self._wait_quiescent(timeout=2.0)
        try:
            self.doc.Regen(0)
            self._wait_quiescent(timeout=2.0)
        except Exception:
            pass
        try:
            self.acad.Update()
            self._wait_quiescent(timeout=2.0)
        except Exception:
            pass

    @require_document
    def zoom_extents(self) -> Dict[str, Any]:
        self.doc.Application.ZoomExtents()
        self._after_view_change()
        return {"success": True, "message": "已缩放到全部范围"}

    @require_document
    def zoom_window(self, pt1: List[float], pt2: List[float]) -> Dict[str, Any]:
        self.doc.Application.ZoomWindow(
            to_variant_point(*pt1), to_variant_point(*pt2))
        self._after_view_change()
        return {"success": True, "message": "已缩放窗口"}

    @require_document
    def zoom_center(self, cx: float, cy: float, height: float) -> Dict[str, Any]:
        if not math.isfinite(height) or height <= 0:
            return {"success": False, "message": "View height must be positive and finite."}
        self.doc.Application.ZoomCenter(
            to_variant_point(cx, cy, 0), height)
        self._after_view_change()
        return {"success": True, "message": f"已居中缩放到 ({cx}, {cy})"}

    @require_document
    def zoom_scale(self, scale: float) -> Dict[str, Any]:
        if not math.isfinite(scale) or scale <= 0:
            return {"success": False, "message": "Zoom factor must be positive and finite."}
        # acZoomScaledRelative = 1. Absolute (0) uses the drawing limits.
        self.doc.Application.ZoomScaled(scale, 1)
        self._after_view_change()
        return {"success": True, "message": f"已缩放 {scale}x"}

    @require_document
    def zoom_previous(self) -> Dict[str, Any]:
        self.doc.Application.ZoomPrevious()
        self._after_view_change()
        return {"success": True, "message": "已恢复前一视图"}

    @require_document
    def zoom_all(self) -> Dict[str, Any]:
        self.doc.Application.ZoomAll()
        self._after_view_change()
        return {"success": True, "message": "已缩放到全部"}

    @require_document
    def pan(self, dx: float, dy: float) -> Dict[str, Any]:
        try:
            # VIEWCTR is in UCS. ZoomCenter expects WCS, including for a
            # translated or rotated UCS. Avoid stale COM viewport coordinates.
            center = self._sysvar("VIEWCTR")
            height = self._sysvar("VIEWSIZE")
            if center is None or height is None:
                current_view = self.doc.ActiveViewport
                if center is None:
                    # A viewport record stores the center in DCS. Apply the
                    # user's offsets in the same UCS as a normal VIEWCTR.
                    center = self.doc.Utility.TranslateCoordinates(
                        to_variant_point(*current_view.Center), 2, 1, False)
                if height is None:
                    height = current_view.Height
            if not math.isfinite(height) or height <= 0:
                raise ValueError("Invalid view height.")
            point = to_variant_point(center[0] + dx, center[1] + dy, center[2] if len(center) > 2 else 0)
            # Only skip the transform when AutoCAD confirms a world UCS.
            # A missing flag is not evidence that UCS and WCS coincide.
            if self._sysvar("WORLDUCS") != 1:
                point = to_variant_point(*self._world_view_coordinate(point, 1))
            self.doc.Application.ZoomCenter(point, height)
            self._after_view_change()
            return {"success": True, "message": f"已平移 ({dx}, {dy})"}
        except Exception as e:
            return {"success": False, "message": f"平移失败: {e}"}

    def _world_view_coordinate(self, point, source: int, displacement: bool = False) -> List[float]:
        value = self.doc.Utility.TranslateCoordinates(point, source, 0, displacement)
        if len(value) != 3 or not all(math.isfinite(n) for n in value):
            raise ValueError("Invalid WCS view coordinate.")
        return list(value)

    @require_document
    def get_current_view(self) -> Dict[str, Any]:
        try:
            view = com_get(self.doc, "ActiveViewport", None)

            raw_center = self._scan_point(self._sysvar("VIEWCTR"))
            raw_target = self._scan_point(self._sysvar("TARGET"))
            raw_direction = self._scan_point(self._sysvar("VIEWDIR"))
            raw_height = self._sysvar("VIEWSIZE", None)
            raw_screensize = self._sysvar("SCREENSIZE", None)
            fallback_used = any(v is None for v in (raw_center, raw_height, raw_screensize, raw_target, raw_direction))
            center = raw_center or self._scan_point(com_get(view, "Center"))
            target = raw_target or self._scan_point(com_get(view, "Target"))
            direction = raw_direction or self._scan_point(com_get(view, "Direction"))
            height = float(raw_height if raw_height is not None else view.Height)
            screensize = self._scan_point(raw_screensize)
            if screensize and min(screensize[:2]) > 0:
                width = height * screensize[0] / screensize[1]
            else:
                width = float(view.Width)
            if center is None or not all(math.isfinite(n) and n > 0 for n in (width, height)):
                raise ValueError("AutoCAD returned no valid view center or size.")
            twist = self._sysvar("VIEWTWIST")
            if twist is None or not math.isfinite(twist):
                raise ValueError("Cannot determine the current VIEWTWIST.")
            if any(not math.isfinite(n) for point in (center, target, direction) if point for n in point):
                raise ValueError("AutoCAD returned non-finite view coordinates.")

            result = {
                "center": center,
                "height": height,
                "width": width,
                "target": target,
                "direction": direction,
                "twist": float(twist),
                "source": "system_variables_with_viewport_fallback" if fallback_used else "system_variables",
            }
            # Preserve the public native values. Consumers comparing to WCS
            # entities need the camera in one consistent coordinate system.
            # TARGET is a UCS point, VIEWDIR is a displacement. The fallback
            # viewport already supplies those two fields in WCS.
            local = self._sysvar("WORLDUCS") != 1
            if local or (raw_center is None and self._offset_display(result)):
                def world(point, source, displacement=False):
                    if not source:
                        return point
                    return self._world_view_coordinate(to_variant_point(*point), source, displacement)

                result["wcs"] = {
                    "center": world(center, 2 if raw_center is None else 1),
                    "target": world(target, 1 if local and raw_target is not None else 0),
                    "direction": world(direction, 1 if local and raw_direction is not None else 0, True),
                }
            return result
        except Exception as e:
            return {"success": False, "error": str(e)}

    @staticmethod
    def _offset_display(view) -> bool:
        return bool(view.get("twist") or any(view.get("target") or ())
                    or view.get("direction") not in (None, [0.0, 0.0, 1.0]))

    # ── Layout / Viewport ──────────────────────────────────

    @require_document
    def get_layouts(self) -> List[Dict[str, Any]]:
        layouts = []
        for i in range(self.doc.Layouts.Count):
            lay = self.doc.Layouts.Item(i)
            layouts.append({
                "name": lay.Name,
                "tab_order": lay.TabOrder,
                "model_type": lay.ModelType,
            })
        return layouts

    @require_document
    def set_active_layout(self, name: str) -> Dict[str, Any]:
        try:
            document = self.doc
            layout = self._retry_com_call(
                lambda: document.Layouts.Item(name), mandatory_reads=(".Layouts", ".Item")
            )
            expected = self._retry_com_call(lambda: layout.Handle, mandatory_reads=(".Handle",))
            if not expected:
                raise RuntimeError("Cannot identify the target layout.")
            check_document(self._active_document())
            document.ActiveLayout = layout
            if not self._wait_quiescent(timeout=5.0):
                raise RuntimeError("Layout switch sent. AutoCAD is busy. Inspect the active layout before retrying.")
            actual = self._retry_com_call(
                lambda: document.ActiveLayout.Handle, mandatory_reads=(".ActiveLayout", ".Handle")
            )
            check_document(self._active_document())
            if actual != expected:
                raise RuntimeError("Active layout differs from the requested layout.")
            return {"success": True, "message": f"已切换到布局: {name}"}
        except Exception as e:
            return {"success": False, "message": f"切换布局失败: {e}"}

    @require_document
    def create_layout(self, name: str) -> Dict[str, Any]:
        try:
            self.doc.Layouts.Add(name)
            return {"success": True, "message": f"已创建布局: {name}"}
        except Exception as e:
            return {"success": False, "message": f"创建布局失败: {e}"}

    # ── Highlight ──────────────────────────────────────────

    @require_document
    def preview_targets(self, handles: List[str], *, show: bool) -> List[str]:
        """Display only a verified set of existing objects, without writing their colors."""
        from uuid import uuid4

        expected = list(dict.fromkeys(h.strip().upper() for h in handles))
        if not expected or "" in expected or type(show) is not bool:
            raise ValueError("Provide nonempty handles and an explicit display state.")
        document = self.doc
        items = [document.HandleToObject(h) for h in expected]
        if [str(item.Handle).upper() for item in items] != expected:
            raise ValueError("AutoCAD resolved a different entity for a preview target.")
        check_document(self.acad.ActiveDocument)
        ss = document.SelectionSets.Add("MCP_PREVIEW_" + uuid4().hex)
        try:
            ss.AddItems(win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, items))
            count = self._selection_count(ss)
            if count != len(expected) or {str(self._selection_handle(ss, i)).upper() for i in range(count)} != set(expected):
                raise RuntimeError("AutoCAD selection differs from the requested targets.")
            check_document(self.acad.ActiveDocument)
            self._highlight_selection(ss, show)
        finally:
            # Delete the temporary selection set, never its entities.
            _release_selection_set(ss, self._wait_quiescent)
        return expected

    @staticmethod
    def _highlight_selection(ss: Any, state: bool) -> None:
        ss.Highlight(state)

    @require_document
    def highlight_entity(self, handle: str, color: int = 1) -> Dict[str, Any]:
        try:
            color = checked_color_index(color)
        except ValueError as exc:
            return {"success": False, "message": str(exc)}
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            restore = {"handle": handle, **_original_entity_color(ent)}
        except ValueError as exc:
            return {"success": False, "message": str(exc)}
        result = self.set_entity_properties(handle, color=color)
        if not result["success"]:
            return {**result, **restore}
        return {"success": True, "message": f"已高亮实体 {handle}", "new_color": color, **restore}

    @require_document
    def highlight_entities(self, handles: List[str], color: int = 1) -> Dict[str, Any]:
        unique = list(dict.fromkeys(h.strip().upper() for h in handles))
        if not unique or "" in unique:
            return {"success": False, "message": "Provide at least one nonempty entity handle."}
        results = [self.highlight_entity(h, color) for h in unique]
        count = sum(1 for r in results if r.get("success"))
        message = f"已高亮 {count}/{len(unique)} 个实体"
        if count != len(unique):
            handle, failure = next((h, r) for h, r in zip(unique, results) if not r.get("success"))
            message += f"。{handle}: {failure['message']}"
        return {"success": count == len(unique), "message": message, "results": results,
                "original_colors": {r["handle"]: r["original_color"] for r in results if "original_color" in r},
                "original_rgb": {r["handle"]: r["original_rgb"] for r in results if "original_rgb" in r}}

    @require_document
    def reset_entity_color(self, handle: str, original_color: int) -> Dict[str, Any]:
        try:
            original_color = checked_color_index(original_color)
        except ValueError as exc:
            return {"success": False, "message": str(exc)}
        result = self.set_entity_properties(handle, color=original_color)
        if result["success"]:
            result["message"] = "已重置颜色"
        return result

    # ── Scanning ───────────────────────────────────────────

    @staticmethod
    def _scan_point(value: Any) -> Optional[List[float]]:
        try:
            return [
                round(float(value[0]), 9),
                round(float(value[1]), 9),
                round(float(value[2]) if len(value) > 2 else 0.0, 9),
            ]
        except Exception:
            return None

    @classmethod
    def _scan_points(cls, value: Any) -> List[List[float]]:
        if value is None:
            return []
        try:
            values = list(value)
        except Exception:
            return []
        if values and isinstance(values[0], (list, tuple)):
            return [point for point in (cls._scan_point(item) for item in values) if point]
        step = 3 if len(values) % 3 == 0 else 2
        return [
            point
            for point in (
                cls._scan_point(values[index:index + step])
                for index in range(0, len(values) - step + 1, step)
            )
            if point
        ]

    @classmethod
    def _scan_coordinate_points(cls, value: Any, step: int = 2) -> List[List[float]]:
        """Decode AutoCAD's flat Coordinates array with an explicit stride."""
        if value is None:
            return []
        try:
            values = list(value)
        except Exception:
            return []
        stride = 3 if int(step or 2) == 3 else 2
        if values and isinstance(values[0], (list, tuple)):
            return [
                point for point in (cls._scan_point(item) for item in values)
                if point
            ]
        return [
            point
            for point in (
                cls._scan_point(values[index:index + stride])
                for index in range(0, len(values) - stride + 1, stride)
            )
            if point
        ]

    @classmethod
    def _scan_ocs_points_to_wcs(cls, value: Any, *, step: int,
                                normal: Any = None,
                                elevation: Any = 0.0) -> List[List[float]]:
        """Decode OCS polyline coordinates and apply AutoCAD's arbitrary axis basis."""
        points = cls._scan_coordinate_points(value, step)
        if not points:
            return []
        direction = cls._scan_point(normal) or [0.0, 0.0, 1.0]
        length = math.sqrt(sum(component * component for component in direction))
        if not math.isfinite(length) or length <= 1e-15:
            direction = [0.0, 0.0, 1.0]
        else:
            direction = [component / length for component in direction]
        axis_x, axis_y = polyline_geometry.ocs_axes(direction)
        try:
            ocs_z = float(elevation or 0.0)
        except (TypeError, ValueError, OverflowError):
            ocs_z = 0.0
        if not math.isfinite(ocs_z):
            ocs_z = 0.0
        transformed: List[List[float]] = []
        for point in points:
            x, y = point[:2]
            world = [
                x * axis_x[index]
                + y * axis_y[index]
                + ocs_z * direction[index]
                for index in range(3)
            ]
            if all(math.isfinite(component) for component in world):
                transformed.append([round(component, 9) for component in world])
        return transformed

    @classmethod
    def _scan_bulged_polyline_visual_path(cls, ocs_vertices: Any,
                                           bulges: List[float],
                                           closed: bool,
                                           normal: Any = None,
                                           elevation: Any = 0.0) -> List[List[float]]:
        """Sample bulged OCS segments before transforming them into WCS."""
        vertices = cls._scan_coordinate_points(ocs_vertices, 2)
        if len(vertices) < 2 or not any(abs(value) > 1e-12 for value in bulges):
            return []
        pairs = list(zip(vertices, vertices[1:]))
        if closed and vertices[0][:2] != vertices[-1][:2]:
            pairs.append((vertices[-1], vertices[0]))
        sampled: List[List[float]] = [list(pairs[0][0])] if pairs else []
        for index, (start, end) in enumerate(pairs):
            bulge = bulges[index] if index < len(bulges) else 0.0
            dx = end[0] - start[0]
            dy = end[1] - start[1]
            chord = math.hypot(dx, dy)
            if not math.isfinite(bulge) or abs(bulge) <= 1e-12 or chord <= 1e-12:
                sampled.append(list(end))
                continue
            sweep = 4.0 * math.atan(bulge)
            center_offset = chord * (1.0 - bulge * bulge) / (4.0 * bulge)
            center_x = start[0] + dx / 2.0 - dy / chord * center_offset
            center_y = start[1] + dy / 2.0 + dx / chord * center_offset
            radius = math.hypot(start[0] - center_x, start[1] - center_y)
            start_angle = math.atan2(start[1] - center_y, start[0] - center_x)
            segment_count = max(
                8,
                min(128, int(math.ceil(abs(sweep) / (math.pi / 48.0)))),
            )
            sampled.extend([
                center_x + radius * math.cos(start_angle + sweep * step / segment_count),
                center_y + radius * math.sin(start_angle + sweep * step / segment_count),
                0.0,
            ] for step in range(1, segment_count + 1))
        transformed = cls._scan_ocs_points_to_wcs(
            sampled,
            step=2,
            normal=normal,
            elevation=elevation,
        )
        if len(transformed) <= 8192:
            return transformed
        last_index = len(transformed) - 1
        return [
            transformed[round(index * last_index / 8191)]
            for index in range(8192)
        ]

    @staticmethod
    def _scan_bbox(ent: Any, object_name: Optional[str] = None) -> Optional[List[float]]:
        try:
            min_pt, max_pt = ent.GetBoundingBox()
            if (object_name or getattr(ent, "ObjectName", None)) == "AcDbMInsertBlock":
                min_pt, max_pt = minsert.array_bounds(ent, min_pt, max_pt)
            return [
                round(float(min_pt[0]), 9),
                round(float(min_pt[1]), 9),
                round(float(max_pt[0]), 9),
                round(float(max_pt[1]), 9),
            ]
        except Exception:
            return None

    @require_document
    def get_effective_entities(self, expand_blocks: bool = False,
                               layers: Optional[List[str]] = None,
                               exclude_blocks: Optional[List[str]] = None,
                               handles: Optional[List[str]] = None,
                               max_depth: int = 8, max_entities: int = 5000,
                               chord_tolerance: float = 0.1) -> Dict[str, Any]:
        """Read top-level or virtually block-expanded entities without changing the DWG."""
        from src.cad_block_geometry import BlockExpansionEngine
        try:
            return BlockExpansionEngine(self.doc).expand(
                expand_blocks=expand_blocks,
                layers=layers,
                exclude_blocks=exclude_blocks,
                handles=handles,
                max_depth=max_depth,
                max_entities=max_entities,
                chord_tolerance=chord_tolerance,
            )
        except ValueError as exc:
            return {"success": False, "message": str(exc), "entities": []}

    def _scan_dimension_properties(self, ent) -> Dict[str, Any]:
        """Read native dimension values without inferring them from identity or bounds."""
        scalar_fields = {
            "measurement": "Measurement",
            "text_override": "TextOverride",
            "text_movement": "TextMovement",
            "style_name": "StyleName",
            "linear_scale_factor": "LinearScaleFactor",
            "rotation": "Rotation",
        }
        point_fields = {
            "text_position": ("TextPosition",),
            "extension_line_1_point": ("ExtLine1Point", "XLine1Point", "ExtLine1EndPoint"),
            "extension_line_2_point": ("ExtLine2Point", "XLine2Point", "ExtLine2EndPoint"),
            "dimension_line_point": ("DimLinePoint", "ArcPoint"),
            "definition_point": ("DefPoint",),
            "center": ("Center", "CenterPoint"),
            "chord_point": ("ChordPoint",),
            "chord_point_1": ("ChordPoint1",),
            "chord_point_2": ("ChordPoint2",),
        }
        result: Dict[str, Any] = {}
        for output_name, com_name in scalar_fields.items():
            value = com_get(ent, com_name, None)
            if value is not None:
                result[output_name] = value
        for output_name, names in point_fields.items():
            for name in names:
                point = self._scan_point(com_get(ent, name, None))
                if point is not None:
                    result[output_name] = point
                    break

        measurement = result.get("measurement")
        try:
            numeric_measurement = float(measurement)
            if math.isfinite(numeric_measurement):
                result["measurement"] = numeric_measurement
            else:
                result.pop("measurement", None)
        except (TypeError, ValueError, OverflowError):
            result.pop("measurement", None)

        # DIMLFAC is an override on the active document. It may refer to a
        # different style and cannot establish the scale of an existing entity.
        scale = result.get("linear_scale_factor")
        try:
            numeric_scale = float(scale)
            if math.isfinite(numeric_scale) and numeric_scale > 0:
                result["linear_scale_factor"] = numeric_scale
            else:
                result.pop("linear_scale_factor", None)
        except (TypeError, ValueError, OverflowError):
            result.pop("linear_scale_factor", None)

        associated: List[str] = []
        for name in ("AssociatedHandles", "AssociativeHandles", "TargetHandles"):
            raw_handles = com_get(ent, name, None)
            if raw_handles is None:
                continue
            if isinstance(raw_handles, (str, int)):
                raw_handles = [raw_handles]
            try:
                associated.extend(str(handle) for handle in raw_handles if str(handle))
            except TypeError:
                continue
        if associated:
            result["associated_handles"] = list(dict.fromkeys(associated))
        return result

    @require_document
    def scan_model_space(self, max_entities: int = 10000,
                         detail_level: str = DetailLevel.MINIMAL,
                         include_bounding_boxes: bool = True,
                         capture_visual_geometry: bool = False, *,
                         offset: int = 0, handles: Optional[List[str]] = None) -> Dict[str, Any]:
        """Scan model space with a large-drawing friendly default.

        minimal: handle/type/layer, optionally bbox. Set capture_visual_geometry
        to retain boundary paths without enabling every standard property.
        standard/full: also read common properties and simple geometry.
        """
        level = (detail_level or DetailLevel.MINIMAL).lower()
        if level not in {DetailLevel.MINIMAL, DetailLevel.STANDARD, DetailLevel.FULL}:
            level = DetailLevel.MINIMAL

        document = self.doc
        model_space = document.ModelSpace
        # An unreadable Count is a failed scan, never an empty drawing.
        total_available = int(self._retry_com_call(lambda: model_space.Count))
        limit = total_available if max_entities is None else max(0, int(max_entities))
        if offset < 0 or offset > total_available or (handles is not None and (offset or len(handles) > limit)):
            raise ValueError("Invalid page offset or handle count.")
        count = len(handles) if handles is not None else min(total_available - offset, limit)
        entities = []
        type_stats = {}
        page = PageDispatch(win32com.client, pythoncom)
        read_common_properties = level in {DetailLevel.STANDARD, DetailLevel.FULL}
        read_geometry = level in {DetailLevel.STANDARD, DetailLevel.FULL}
        warnings = []
        failed = 0

        def warn(index, problem):
            if len(warnings) < 5:
                warnings.append(f"Entity index {index}: {str(problem)[:240]}")

        def number(value, field):
            try:
                value = float(value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"Unreadable {field}.") from exc
            if not math.isfinite(value):
                raise ValueError(f"Non-finite {field}.")
            return value

        for i in range(offset, offset + count):
            try:
                if handles is None:
                    ent = model_space.Item(i)
                else:
                    ent = document.HandleToObject(handles[i])
                    if ent.OwnerID != model_space.ObjectID or str(ent.Handle).upper() != handles[i].upper():
                        raise ValueError("Handle is not an entity in the active model space.")
                obj_name = com_get(ent, "ObjectName")
                ent, dispatch_key = page.prepare(ent, obj_name)
                handle = com_get(ent, "Handle")
                layer = com_get(ent, "Layer")
                if not all(isinstance(v, str) and v.strip() for v in (obj_name, handle, layer)):
                    raise ValueError("Missing ObjectName, Handle or Layer.")
                type_stats[obj_name] = type_stats.get(obj_name, 0) + 1
                info = {
                    "index": i,
                    "handle": handle,
                    "type": obj_name,
                    "name": obj_name.replace("AcDb", ""),
                    "layer": layer,
                    "lineweight": com_get(ent, "Lineweight", None),
                }
                capture_entity_geometry = bool(
                    capture_visual_geometry
                    and obj_name in {
                        "AcDbLine", "AcDbCircle", "AcDbArc", "AcDbEllipse",
                        "AcDbSpline", "AcDbPolyline", "AcDb2dPolyline",
                        "AcDb3dPolyline",
                    }
                )
                if read_common_properties or capture_entity_geometry:
                    info["color"] = com_get(ent, "Color")
                    info["linetype"] = com_get(ent, "Linetype")
                    if info["color"] is None or not info["linetype"]:
                        warn(i, f"{handle} has unreadable display properties. Missing Color or Linetype assumed ByLayer.")
                        if info["color"] is None:
                            info["color"] = 256
                        if not info["linetype"]:
                            info["linetype"] = "ByLayer"
                if "dimension" in obj_name.lower():
                    dimension_properties = self._scan_dimension_properties(ent)
                    info.update(dimension_properties)
                    info["properties"] = dict(dimension_properties)
                    recent = getattr(self, "_aligned_dimensions", None)
                    if obj_name == "AcDbAlignedDimension" and recent and same_document(document, recent.document):
                        if refs := recent.features.get(handle.upper()):
                            info["feature_refs"] = [dict(ref) for ref in refs]
                        if "dimension_line_point" not in info:
                            anchor = recent.line_point(handle, dimension_properties)
                            if anchor is not None:
                                info["planned_dimension_line_point"] = anchor
                if include_bounding_boxes:
                    bbox = self._scan_bbox(ent, obj_name)
                    if bbox is not None:
                        info["bbox"] = bbox
                if obj_name == "AcDbMInsertBlock" and read_geometry:
                    info.update(minsert.properties(ent))
                    info["block_name"] = str(ent.Name)
                    info["insertion_point"] = self._scan_point(ent.InsertionPoint)
                    info["rotation"] = float(ent.Rotation)
                if read_geometry or capture_entity_geometry:
                    typed_ent = ent
                    if dispatch_key is None:
                        try:
                            typed_ent = win32com.client.Dispatch(ent)
                        except Exception:
                            pass
                    if obj_name == "AcDbLine":
                        start = self._scan_point(com_get(typed_ent, "StartPoint", None))
                        end = self._scan_point(com_get(typed_ent, "EndPoint", None))
                        if not start or not end or not all(map(math.isfinite, (*start, *end))):
                            raise ValueError("Unreadable StartPoint or EndPoint.")
                        info["start"], info["end"] = start, end
                        info["length"] = round(number(com_get(typed_ent, "Length"), "Length"), 9)
                    elif obj_name == "AcDbCircle":
                        normal = self._scan_point(com_get(typed_ent, "Normal", None))
                        if normal:
                            info["normal"] = normal
                        # The compiler uses the observed native centre as the scale pivot.
                        # Rounding here causes measurable drift on non-cardinal bolt circles.
                        center = com_get(typed_ent, "Center")
                        if center is None or len(center) not in (2, 3):
                            raise ValueError("Unreadable Center.")
                        info["center"] = [number(v, "Center") for v in center]
                        info["radius"] = number(com_get(typed_ent, "Radius"), "Radius")
                    elif obj_name == "AcDbArc":
                        center = self._scan_point(com_get(typed_ent, "Center", None))
                        start = self._scan_point(com_get(typed_ent, "StartPoint", None))
                        end = self._scan_point(com_get(typed_ent, "EndPoint", None))
                        if center:
                            info["center"] = center
                        normal = self._scan_point(com_get(typed_ent, "Normal", None))
                        if normal:
                            info["normal"] = normal
                        if start:
                            info["start"] = start
                        if end:
                            info["end"] = end
                        info["radius"] = round(number(com_get(typed_ent, "Radius"), "Radius"), 9)
                        start_parameter = number(com_get(typed_ent, "StartAngle"), "StartAngle")
                        end_parameter = number(com_get(typed_ent, "EndAngle"), "EndAngle")
                        info["start_angle"] = round(start_parameter, 9)
                        info["end_angle"] = round(end_parameter, 9)
                        info["angle_unit"] = "radian"
                        info["start_parameter"] = start_parameter
                        info["end_parameter"] = end_parameter
                        info["parameter_unit"] = "radian"
                    elif obj_name == "AcDbEllipse":
                        center = self._scan_point(com_get(typed_ent, "Center", None))
                        start = self._scan_point(com_get(typed_ent, "StartPoint", None))
                        end = self._scan_point(com_get(typed_ent, "EndPoint", None))
                        if center:
                            info["center"] = center
                        normal = self._scan_point(com_get(typed_ent, "Normal", None))
                        if normal:
                            info["normal"] = normal
                        if start:
                            info["start"] = start
                        if end:
                            info["end"] = end
                        major_axis = self._scan_point(com_get(typed_ent, "MajorAxis", None))
                        if major_axis:
                            info["major_axis"] = major_axis
                        minor_axis = self._scan_point(com_get(typed_ent, "MinorAxis", None))
                        if minor_axis:
                            info["minor_axis"] = minor_axis
                        info["radius_ratio"] = round(number(com_get(typed_ent, "RadiusRatio"), "RadiusRatio"), 9)
                        start_param = number(com_get(typed_ent, "StartParameter"), "StartParameter")
                        end_param = number(com_get(typed_ent, "EndParameter"), "EndParameter")
                        info["start_angle"] = round(start_param * 180.0 / math.pi, 9)
                        info["end_angle"] = round(end_param * 180.0 / math.pi, 9)
                        info["angle_unit"] = "degree"
                        info["start_parameter"] = start_param
                        info["end_parameter"] = end_param
                        info["parameter_unit"] = "radian"
                        info["is_arc"] = abs((end_param - start_param) - (2.0 * math.pi)) > 1e-6
                    elif obj_name == "AcDbSpline":
                        info["degree"] = int(number(com_get(typed_ent, "Degree"), "Degree"))
                        fit_points = self._scan_points(com_get(typed_ent, "FitPoints", None))
                        control_points = self._scan_points(com_get(typed_ent, "ControlPoints", None))
                        if fit_points:
                            info["fit_points"] = fit_points
                            info["start"] = fit_points[0]
                            info["end"] = fit_points[-1]
                        if control_points:
                            info["control_points"] = control_points
                        knots = list(com_get(typed_ent, "Knots", []) or [])
                        weights = list(com_get(typed_ent, "Weights", []) or [])
                        if knots:
                            info["knots"] = knots
                        if weights:
                            info["weights"] = weights
                        start_tangent = self._scan_point(com_get(typed_ent, "StartTangent", None))
                        end_tangent = self._scan_point(com_get(typed_ent, "EndTangent", None))
                        if start_tangent:
                            info["start_tangent"] = start_tangent
                        if end_tangent:
                            info["end_tangent"] = end_tangent
                        closed_value = com_get(typed_ent, "Closed")
                        if closed_value is None:
                            closed_value = com_get(typed_ent, "Closed2")
                        if closed_value is None:
                            raise ValueError("Unreadable spline Closed state.")
                        closed = bool(closed_value)
                        info["is_closed"] = closed
                        info["closed"] = closed
                    elif obj_name in ("AcDbText", "AcDbMText"):
                        info["text"] = com_get(typed_ent, "TextString")
                        if info["text"] is None:
                            raise ValueError("Unreadable TextString.")
                    elif obj_name == "AcDbHatch" and level == DetailLevel.FULL:
                        # Loop readback is only needed before proposing a duplicate deletion.
                        try:
                            associative = typed_ent.AssociativeHatch
                            if not isinstance(associative, bool):
                                raise ValueError("Unreadable AssociativeHatch.")
                            info["associative"] = associative
                            if associative:
                                loops = self._hatch_loop_keys(typed_ent, typed_ent.NumberOfLoops, True)
                                info["boundary_handles"] = sorted({h for loop in loops for _, h in loop})
                        except Exception as exc:
                            warn(i, f"{handle} hatch boundary references unavailable: {exc}")
                    elif "Polyline" in obj_name:
                        info["length"] = round(number(com_get(typed_ent, "Length"), "Length"), 9)
                        closed_value = com_get(typed_ent, "Closed")
                        if closed_value is None:
                            raise ValueError("Unreadable Closed state.")
                        closed = bool(closed_value)
                        info["closed"] = closed
                        coordinate_step = 2 if obj_name == "AcDbPolyline" else 3
                        planar = obj_name != "AcDb3dPolyline"
                        normal = self._scan_point(com_get(typed_ent, "Normal")) if planar else None
                        elevation = com_get(typed_ent, "Elevation") if planar else None
                        if planar:
                            if normal is None or elevation is None:
                                missing = []
                                if normal is None:
                                    missing.append("Normal assumed +Z")
                                if elevation is None:
                                    missing.append("Elevation assumed 0")
                                detail = f"Unverified OCS conversion for {handle}. {', '.join(missing)}."
                                warn(i, detail)
                                info["properties"] = {"scan_warning": detail}
                            if normal is not None and (not all(map(math.isfinite, normal)) or not any(normal)):
                                raise ValueError("Invalid polyline Normal.")
                            if elevation is not None:
                                elevation = number(elevation, "Elevation")
                                info["elevation"] = round(elevation, 9)
                        coordinates = com_get(typed_ent, "Coordinates", None)
                        if not coordinates:
                            raise ValueError("Unreadable polyline Coordinates.")
                        nested = isinstance(coordinates[0], (tuple, list))
                        if not nested and len(coordinates) % coordinate_step:
                            raise ValueError("Incomplete polyline Coordinates.")
                        point_count = len(coordinates) if nested else len(coordinates) // coordinate_step
                        ocs_vertices: List[List[float]] = []
                        if obj_name == "AcDb3dPolyline":
                            vertices = self._scan_coordinate_points(
                                coordinates, coordinate_step
                            )
                        else:
                            ocs_vertices = self._scan_coordinate_points(
                                coordinates, coordinate_step
                            )
                            vertices = self._scan_ocs_points_to_wcs(
                                ocs_vertices,
                                step=coordinate_step,
                                normal=normal,
                                elevation=elevation,
                            )
                        if len(vertices) != point_count or not all(math.isfinite(v) for point in vertices for v in point):
                            raise ValueError("Unreadable polyline Coordinates.")
                        info["vertices"] = vertices
                        info["vertices_coordinate_system"] = "WCS"
                        if normal:
                            info["normal"] = normal
                        if obj_name != "AcDb3dPolyline":
                            bulges: List[float] = []
                            segment_count = len(vertices) if closed else max(0, len(vertices) - 1)
                            for vertex_index in range(segment_count):
                                try:
                                    bulge = number(typed_ent.GetBulge(vertex_index), "bulge")
                                except Exception as exc:
                                    raise ValueError(f"{handle} GetBulge({vertex_index}) failed: {exc}") from exc
                                bulges.append(round(bulge, 12))
                            if bulges:
                                info["bulges"] = bulges
                                visual_path = self._scan_bulged_polyline_visual_path(
                                    ocs_vertices,
                                    bulges,
                                    closed,
                                    normal=normal,
                                    elevation=elevation,
                                )
                                if visual_path:
                                    info["visual_path"] = visual_path
                entities.append(info)
                page.remember(dispatch_key, ent)
            except Exception as e:
                failed += 1
                warn(i, e)
                entities.append({"index": i, "error": str(e)})
        if not same_document(document, self.acad.ActiveDocument) or int(model_space.Count) != total_available:
            return {"success": False, "message": "The active drawing or entity count changed during the scan."}
        result = {
            "entities": entities,
            "offset": offset,
            "total": count,
            "total_available": total_available,
            "scanned": count,
            "truncated": offset + count < total_available,
            "detail_level": level,
            "capture_visual_geometry": bool(capture_visual_geometry),
            "type_stats": type_stats,
        }
        if warnings:
            result["warning"] = " | ".join(warnings)
        if count and failed == count:
            result.update(success=False, message=f"No readable entities in this scan page. {result['warning']}")
        return result

    @require_document
    def scan_entities_in_area(self, xmin: float, ymin: float,
                               xmax: float, ymax: float) -> Dict[str, Any]:
        """Inspect a temporary selection, preserving all named client selections."""
        ss = self.doc.SelectionSets.Add("MCP_AREA_SCAN_" + secrets.token_hex(6))
        try:
            ss.Select(0, to_variant_point(xmin, ymin, 0), to_variant_point(xmax, ymax, 0))
            entities = []
            for index in range(self._selection_count(ss)):
                ent = self._retry_com_call(lambda index=index: ss.Item(index), mandatory_reads=(".Item",))
                color = com_get(ent, "Color")
                if color is None:
                    raise RuntimeError(f"Could not read the color of entity {ent.Handle}.")
                entities.append({"handle": ent.Handle, "type": ent.ObjectName, "layer": ent.Layer,
                                 "color": color})
            result = {"success": True, "entities": entities, "count": len(entities), "bbox": [xmin, ymin, xmax, ymax]}
        finally:
            _release_selection_set(ss, self._wait_quiescent)
        return self._view_checked_selection(result, [(xmin, ymin), (xmax, ymax)], window=True)

    # ── Groups ─────────────────────────────────────────────

    @require_document
    def create_group(self, name: str, handles: List[str]) -> Dict[str, Any]:
        """Resolve every requested member before creating the native group."""
        group = None
        created = False
        try:
            keys = [handle.strip().upper() for handle in handles]
            if not name.strip() or not keys or not all(keys) or len(set(keys)) != len(keys):
                raise ValueError("Specify a group name and a nonempty list of distinct handles.")
            entities = []
            for key in keys:
                entity = self._get_entity(key)
                if entity is None or str(entity.Handle).upper() != key:
                    raise ValueError(f"Missing group member {key}.")
                entities.append(entity)
            varray = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, entities)
            groups = self.doc.Groups
            before = int(groups.Count)
            if not same_document(self.doc, self.acad.ActiveDocument):
                raise RuntimeError("The active drawing changed before creating the group.")
            group = groups.Add(name)
            record_document_write()
            created = int(groups.Count) == before + 1
            if not created:
                raise RuntimeError(f"Cannot confirm a new group definition. Inspect {name} before retrying.")
            self._record_write()
            if group.Name.casefold() != name.casefold():
                raise RuntimeError(f"Unexpected group name {group.Name!r}.")
            check_document(self.acad.ActiveDocument)
            group.AppendItems(varray)
            count = int(group.Count)
            if count != len(keys):
                raise RuntimeError(f"Expected {len(keys)} group members, got {count}.")
            # AcDbGroup is ordered. A set comparison also accepts a permutation.
            for index, key in enumerate(keys):
                if group.Item(index).Handle.upper() != key:
                    raise RuntimeError(f"Group member {index} did not match handle {key}.")
            check_document(self.acad.ActiveDocument)
            return {"success": True, "message": f"已创建组 '{name}'，包含 {count} 个实体"}
        except Exception as exc:
            warning = ""
            if group is not None and created:
                try:
                    group.Delete()  # Deletes the group definition, never its member entities.
                    if int(groups.Count) != before:
                        raise RuntimeError("Group removal could not be confirmed.")
                except Exception as cleanup:
                    warning = f" Inspect incomplete group {name}: {cleanup}"
            return {"success": False, "message": f"创建组失败: {exc}.{warning}"}

    @require_document
    def get_all_groups(self) -> List[Dict[str, Any]]:
        groups = []
        for i in range(self.doc.Groups.Count):
            g = self.doc.Groups.Item(i)
            groups.append({"name": g.Name, "count": g.Count})
        return groups

    # ── Send Command ──────────────────────────────────────

    @document_write
    def send_command(self, command: str) -> Dict[str, Any]:
        """Send a raw AutoCAD command string. Use cautiously."""
        try:
            self.doc.SendCommand(command + "\n")
            return {"success": True, "message": f"已发送命令: {command}"}
        except Exception as e:
            return {"success": False, "message": f"发送命令失败: {e}"}

    def _wait_quiescent(self, timeout: float = 5.0) -> bool:
        """Block until AutoCAD is idle (no command in progress), or timeout."""
        import time
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if bool(self.acad.GetAcadState().IsQuiescent):
                    return True
            except AttributeError as exc:
                # pywin32 dynamic dispatch can swallow RPC_E_CALL_REJECTED in
                # GetIDsOfNames during a redraw, then report a missing member.
                # Only poll the two mandatory, read-only state lookups here.
                # Never generalize this to arbitrary properties or writes.
                if not str(exc).endswith((".GetAcadState", ".IsQuiescent")):
                    self.last_com_error = classify_com_error(exc)
                    return False
            except Exception as exc:
                self.last_com_error = classify_com_error(exc)
                if not self.last_com_error["retryable"]:
                    return False
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        return False

    @require_document
    def run_lisp(self, lisp: str, wait: bool = True) -> Dict[str, Any]:
        """Execute an AutoLISP expression via SendCommand and wait for idle.

        Unlike send_command, this is meant for (command ...) sequences that
        select entities by handle using (handent "..."). Waits for AutoCAD to
        return to a quiescent state so callers can safely query results after.
        """
        import time
        try:
            self._wait_quiescent(timeout=5.0)
            if not lisp.endswith("\n"):
                lisp += "\n"
            self.doc.SendCommand(lisp)
            if wait:
                # Give the command queue a beat, then wait for idle.
                time.sleep(0.1)
                if not self._wait_quiescent(timeout=10.0):
                    return {"success": False, "message": "AutoCAD command did not return to idle state"}
            return {"success": True, "message": "已执行 LISP 表达式"}
        except Exception as e:
            return {"success": False, "message": f"执行LISP失败: {e}"}

    @staticmethod
    def _edit_lisp(body: str, settings: Dict[str, Any]) -> str:
        """Run complete command-s calls in a local scope and restore command settings on errors."""
        names = " ".join(f'"{name}"' for name in settings)
        configure = "".join(f'(setvar "{name}" {lisp_number(value, name)})' for name, value in settings.items())
        return (
            "(progn (vl-load-com) ((lambda (/ names saved err ss) "
            f"(setq names (list {names}) saved (mapcar 'getvar names))"
            f"(setq err (vl-catch-all-apply '(lambda () {configure}{body}) nil))"
            "(mapcar '(lambda (key old) (setvar key old)) names saved)"
            "(if (vl-catch-all-error-p err) (princ (vl-catch-all-error-message err))) (princ))))"
        )

    def _edit_targets(self, handles: List[str]) -> Dict[str, Any]:
        """Resolve the entire selection before changing any object."""
        if not handles:
            raise ValueError("No edit targets.")
        if self.doc.GetVariable("CMDACTIVE") != 0:
            raise RuntimeError("AutoCAD is already executing a command.")
        targets = {}
        for handle in handles:
            lisp_handent(handle)
            key = handle.strip().upper()
            if key in targets:
                raise ValueError(f"Duplicate edit target: {key}")
            ent = self._get_entity(key)
            if ent is None:
                raise ValueError(f"Edit target not found: {key}")
            targets[key] = ent
        return targets

    @staticmethod
    def _edit_signature(ent: Any) -> tuple:
        """Snapshot the curve before editing. A successful SendCommand alone proves no change."""
        kind = ent.ObjectName
        if kind == "AcDbLine":
            return kind, tuple(ent.StartPoint), tuple(ent.EndPoint)
        if kind in ("AcDbPolyline", "AcDb2dPolyline", "AcDb3dPolyline"):
            return kind, tuple(ent.Coordinates), ent.Length
        if kind == "AcDbArc":
            return kind, tuple(ent.Center), ent.Radius, ent.StartAngle, ent.EndAngle
        lower, upper = ent.GetBoundingBox()
        return kind, tuple(lower), tuple(upper)

    @staticmethod
    def _edit_point(point: List[float]) -> str:
        """Command picks are UCS points. The public API takes WCS coordinates."""
        return f"(trans {lisp_point(point)} 0 1)"

    @staticmethod
    def _curve_pick(handle: str, fraction: float) -> str:
        """Supply both the entity and an on-curve pick, as returned by entsel."""
        ent = lisp_handent(handle)
        curve = f"(vlax-ename->vla-object {ent})"
        length = f"(vlax-curve-getDistAtParam {curve} (vlax-curve-getEndParam {curve}))"
        return f"(list {ent} (trans (vlax-curve-getPointAtDist {curve} (* {fraction} {length})) 0 1))"

    def _edit_command(self, targets: Dict[str, Any], body: str, *, settings: Optional[Dict[str, Any]] = None,
                      new_type: Optional[str] = None, expected_count: Optional[int] = None,
                      join: bool = False, markers: bool = False) -> Dict[str, Any]:
        """Dispatch once. Validate the changed objects, not just the idle state."""
        in_paper = self._sysvar("TILEMODE") == 0 and self._sysvar("CVPORT") == 1
        space = self.doc.PaperSpace if in_paper else self.doc.ModelSpace
        count = space.Count
        before = {key: self._edit_signature(ent) for key, ent in targets.items()} if not markers and not join else {}
        options = {"OSMODE": 0, **(settings or {})}
        result = self.run_lisp(self._edit_lisp(body, options))
        self._record_write()
        if not result["success"]:
            return result
        if not same_document(self.doc, self.acad.ActiveDocument) or self.doc.GetVariable("CMDACTIVE") != 0:
            raise RuntimeError("Cannot verify the edit in the original idle document.")
        delta = space.Count - count
        if join:
            if delta != 1 - len(targets):
                raise RuntimeError("AutoCAD did not join all requested objects.")
            survivors = [key for key in targets if self._get_entity(key) is not None]
            if len(survivors) != 1:
                raise RuntimeError("Could not identify a single joined object.")
            return {"success": True, "handle": survivors[0]}
        if new_type and (delta <= 0 or (expected_count is not None and delta != expected_count)):
            raise RuntimeError(f"Unexpected number of new {new_type} objects: {delta}.")
        created = []
        for index in range(count, count + delta):
            entity = space.Item(index)
            if new_type and entity.ObjectName != new_type:
                raise RuntimeError(f"Expected {new_type}, got {entity.ObjectName}.")
            created.append(created_handle(entity))
        if before:
            changed = False
            for key, snapshot in before.items():
                actual = self._get_entity(key)
                if actual is None and not created:
                    raise RuntimeError(f"Could not read edited entity {key}. Inspect the drawing before retrying.")
                if actual is not None and self._edit_signature(actual) != snapshot:
                    changed = True
            if not changed and not created:
                raise RuntimeError("AutoCAD returned to idle without changing the selected geometry.")
        return {"success": True, "new_handles": created, "new_handle": created[0] if len(created) == 1 else None}

    @document_write
    def fillet(self, handle1: str, handle2: str, radius: float) -> Dict[str, Any]:
        try:
            if float(lisp_number(radius, "radius")) <= 0:
                raise ValueError("Fillet radius must be positive.")
            targets = self._edit_targets([handle1, handle2])
            body = f'(command-s "_.FILLET" {self._curve_pick(handle1, 0.4)} {self._curve_pick(handle2, 0.6)})'
            return self._edit_command(targets, body, settings={"FILLETRAD": radius, "TRIMMODE": 1},
                                      new_type="AcDbArc", expected_count=1)
        except Exception as exc:
            return self._reject_lisp(exc)

    @document_write
    def chamfer(self, handle1: str, handle2: str, dist1: float, dist2: float) -> Dict[str, Any]:
        try:
            targets = self._edit_targets([handle1, handle2])
            body = f'(command-s "_.CHAMFER" {self._curve_pick(handle1, 0.4)} {self._curve_pick(handle2, 0.6)})'
            settings = {"CHAMMODE": 0, "CHAMFERA": dist1, "CHAMFERB": dist2, "TRIMMODE": 1}
            return self._edit_command(targets, body, settings=settings, new_type="AcDbLine" if dist1 or dist2 else None,
                                      expected_count=1)
        except Exception as exc:
            return self._reject_lisp(exc)

    @staticmethod
    def _line_boundary_hit(line: Any, edges: List[Any], extend: bool) -> Tuple[str, list]:
        """Choose the nearest extension or the shortest removable tail. Ties use the end."""
        start, end = line.StartPoint, line.EndPoint
        vector = [b - a for a, b in zip(start, end)]
        norm2 = sum(v * v for v in vector)
        if norm2 == 0:
            raise ValueError("Cannot edit a zero-length line.")
        hits = []
        for edge in edges:
            # AcExtendOption: acExtendNone=0, acExtendThisEntity=1. Never project the boundary.
            points = line.IntersectWith(edge, 1 if extend else 0)
            if not points:
                continue
            for i in range(0, len(points), 3):
                hit = list(points[i:i + 3])
                t = sum((x - a) * v for x, a, v in zip(hit, start, vector)) / norm2
                outside = t < -1e-9 or t > 1 + 1e-9
                inside = 1e-9 < t < 1 - 1e-9
                if (extend and outside) or (not extend and inside):
                    hits.append((min(abs(t), abs(1 - t)), "StartPoint" if t < 0.5 else "EndPoint", hit))
        if not hits:
            raise ValueError("No usable intersection with the finite boundary.")
        _, endpoint, point = min(hits)
        return endpoint, point

    def _write_line_endpoints(self, edits: List[Tuple[Any, str, list]]) -> None:
        """Compensate a partial edit only when the same drawing still holds our exact write."""
        originals = [tuple(getattr(line, key)) for line, key, _ in edits]
        attempted = []
        try:
            for (line, key, point), original in zip(edits, originals):
                if not same_document(self.doc, self.acad.ActiveDocument):
                    raise DocumentChangedError("The active drawing changed before the line edit.")
                attempted.append((line, key, point, original))
                setattr(line, key, to_variant_point(*point))
                self._record_write()
                if math.dist(getattr(line, key), point) > 1e-7:
                    raise RuntimeError("AutoCAD did not retain the requested endpoint.")
        except Exception as exc:
            unresolved = []
            for line, key, point, original in reversed(attempted):
                try:
                    if not same_document(self.doc, self.acad.ActiveDocument):
                        raise DocumentChangedError("Cannot restore endpoints in a different drawing.")
                    actual = tuple(getattr(line, key))
                    if actual == original:
                        continue
                    if actual != tuple(point):
                        raise RuntimeError("Endpoint changed independently.")
                    setattr(line, key, to_variant_point(*original))
                    self._record_write()
                    if tuple(getattr(line, key)) != original:
                        raise RuntimeError("Endpoint restoration failed.")
                except Exception:
                    unresolved.append(key)
            if unresolved:
                raise RuntimeError(f"Partial line edit. Inspect {unresolved} before retrying: {exc}") from exc
            raise

    def _boundary_edit(self, handles: List[str], boundaries: List[str], *, extend: bool) -> Dict[str, Any]:
        try:
            targets = self._edit_targets(handles)
            edges = self._edit_targets(boundaries)
            if targets.keys() & edges.keys():
                raise ValueError("A target cannot be its own boundary.")
            if all(ent.ObjectName == "AcDbLine" for ent in targets.values()):
                # Resolve all intersections first so an absent edge cannot cause a partial edit.
                edits = [(ent, *self._line_boundary_hit(ent, list(edges.values()), extend)) for ent in targets.values()]
                self._write_line_endpoints(edits)
                return {"success": True, "handles": list(targets)}

            selection = "".join(f"(ssadd {lisp_handent(key)} ss)" for key in edges)
            picks = " ".join(self._curve_pick(key, 0.99) for key in targets)
            command = "EXTEND" if extend else "TRIM"
            body = f'(setq ss (ssadd)){selection}(command-s "_.{command}" ss "" {picks} "")'
            settings = {"TRIMEXTENDMODE": 0} if self._sysvar("TRIMEXTENDMODE") is not None else {}
            return self._edit_command(targets, body, settings=settings)
        except Exception as exc:
            return self._reject_lisp(exc)

    @document_write
    def trim(self, trim_handles: List[str], cutting_handles: List[str]) -> Dict[str, Any]:
        return self._boundary_edit(trim_handles, cutting_handles, extend=False)

    @document_write
    def extend(self, extend_handles: List[str], boundary_handles: List[str]) -> Dict[str, Any]:
        return self._boundary_edit(extend_handles, boundary_handles, extend=True)

    @document_write
    def break_at(self, handle: str, p1: List[float], p2: Optional[List[float]] = None) -> Dict[str, Any]:
        try:
            first = self._edit_point(p1)
            second = self._edit_point(p2) if p2 is not None else first
            pick = f"(list {lisp_handent(handle)} {first})"
            return self._edit_command(self._edit_targets([handle]), f'(command-s "_.BREAK" {pick} "_F" {first} {second})')
        except Exception as exc:
            return self._reject_lisp(exc)

    @document_write
    def join(self, handles: List[str]) -> Dict[str, Any]:
        try:
            if len(handles) < 2:
                raise ValueError("JOIN requires at least two objects.")
            targets = self._edit_targets(handles)
            source, *others = targets.values()
            # JOIN can consume a compatible subset before reporting bad picks.
            # A line source only accepts collinear lines, including across gaps.
            if source.ObjectName == "AcDbLine":
                anchor, tip = source.StartPoint, source.EndPoint
                direction = [(b - a) / source.Length for a, b in zip(anchor, tip)]
                for line in others:
                    if line.ObjectName != "AcDbLine":
                        raise ValueError("A line can only be joined to other lines.")
                    for point in (line.StartPoint, line.EndPoint):
                        along = sum((x - a) * d for x, a, d in zip(point, anchor, direction))
                        projected = [a + along * d for a, d in zip(anchor, direction)]
                        if math.dist(point, projected) > 1e-7:
                            raise ValueError("JOIN requires collinear lines.")
            picks = " ".join(lisp_handent(key) for key in handles)
            return self._edit_command(targets, f'(command-s "_.JOIN" {picks} "")', join=True)
        except Exception as exc:
            return self._reject_lisp(exc)

    @document_write
    def stretch(self, p1: List[float], p2: List[float], base: List[float], dest: List[float]) -> Dict[str, Any]:
        """Collect crossing candidates for verification, then use STRETCH's native vertex selection."""
        from uuid import uuid4
        try:
            a, b, start, finish = (self._edit_point(p) for p in (p1, p2, base, dest))
            if p1[0] == p2[0] or p1[1] == p2[1]:
                raise ValueError("The crossing rectangle must have positive area.")
            ss = self.doc.SelectionSets.Add("MCP_STRETCH_" + uuid4().hex)
            try:
                ss.Select(1, to_variant_point(*p1), to_variant_point(*p2))
                handles = [self._selection_handle(ss, i) for i in range(self._selection_count(ss))]
            finally:
                _release_selection_set(ss, self._wait_quiescent)
            targets = self._edit_targets(handles)
            body = f'(command-s "_.STRETCH" "_C" {a} {b} "" {start} {finish})'
            return self._edit_command(targets, body)
        except Exception as exc:
            return self._reject_lisp(exc)

    @document_write
    def lengthen(self, handle: str, mode: str, value: float, end: str = "both") -> Dict[str, Any]:
        """Change total curve length, splitting the requested change equally for both ends."""
        try:
            value = float(lisp_number(value))
            if mode not in ("delta", "percent", "total") or end not in ("start", "end", "both"):
                raise ValueError("Invalid length mode or endpoint.")
            targets = self._edit_targets([handle])
            ent = next(iter(targets.values()))
            if ent.ObjectName in ("AcDbPolyline", "AcDb2dPolyline", "AcDb3dPolyline") and ent.Closed:
                raise ValueError("Cannot lengthen a closed curve.")
            field = "ArcLength" if ent.ObjectName == "AcDbArc" else "Length"
            original = float(getattr(ent, field))
            wanted = {"delta": original + value, "percent": original * value / 100, "total": value}[mode]
            if original <= 0 or not math.isfinite(wanted) or wanted <= 0:
                raise ValueError("Curve lengths must be positive and finite.")
            if wanted == original:
                return {"success": True, "existing": True, "length": original}
            delta = (wanted - original) / (2 if end == "both" else 1)
            if ent.ObjectName == "AcDbLine":
                start, finish = ent.StartPoint, ent.EndPoint
                shift = [(b - a) * delta / original for a, b in zip(start, finish)]
                edits = []
                if end in ("both", "start"):
                    edits.append((ent, "StartPoint", [a - d for a, d in zip(start, shift)]))
                if end in ("both", "end"):
                    edits.append((ent, "EndPoint", [b + d for b, d in zip(finish, shift)]))
                self._write_line_endpoints(edits)
            else:
                picks = [self._curve_pick(handle, pos) for key, pos in (("start", 0.001), ("end", 0.999))
                         if end == "both" or key == end]
                body = f'(command-s "_.LENGTHEN" "_DE" {lisp_number(delta)} {" ".join(picks)} "")'
                result = self._edit_command(targets, body)
                if not result["success"]:
                    return result
            if not math.isclose(float(getattr(ent, field)), wanted, rel_tol=1e-7, abs_tol=1e-7):
                raise RuntimeError("AutoCAD did not retain the requested curve length.")
            return {"success": True, "length": wanted}
        except Exception as exc:
            return self._reject_lisp(exc)

    def _mark_curve(self, handle: str, value: float, block_name: str, *, divide: bool) -> Dict[str, Any]:
        try:
            number = lisp_number(value)
            if divide and (not isinstance(value, int) or not 2 <= value <= 32767):
                raise ValueError("Expected 2 to 32767 divisions.")
            if not divide and float(number) <= 0:
                raise ValueError("Spacing must be positive.")
            block = f'"_B" "{lisp_quoted(block_name, "block_name")}" "_Y" ' if block_name else ""
            targets = self._edit_targets([handle])
            ent = next(iter(targets.values()))
            command = "DIVIDE" if divide else "MEASURE"
            pick = lisp_handent(handle) if divide else self._curve_pick(handle, 0.001)
            body = f'(command-s "_.{command}" {pick} {block}{number})'
            closed = ent.ObjectName == "AcDbCircle" or (
                ent.ObjectName in ("AcDbPolyline", "AcDb2dPolyline", "AcDb3dPolyline", "AcDbSpline") and ent.Closed
            )
            expected = int(value) - (0 if closed else 1) if divide and ent.ObjectName != "AcDbEllipse" else None
            return self._edit_command(targets, body, new_type="AcDbBlockReference" if block else "AcDbPoint",
                                      expected_count=expected, markers=True)
        except Exception as exc:
            return self._reject_lisp(exc)

    @document_write
    def divide(self, handle: str, segments: int, block_name: str = "") -> Dict[str, Any]:
        return self._mark_curve(handle, segments, block_name, divide=True)

    @document_write
    def measure(self, handle: str, length: float, block_name: str = "") -> Dict[str, Any]:
        return self._mark_curve(handle, length, block_name, divide=False)

    @staticmethod
    def _align_pairs(points: List) -> list:
        """Accept nested pairs, alternating point rows, or packed XY/XYZ pairs."""
        if not points or not all(isinstance(row, (tuple, list)) for row in points):
            raise ValueError("Expected source/destination point pairs.")
        if all(len(row) == 2 and isinstance(row[0], (tuple, list)) for row in points):
            pairs = points
        elif all(len(row) in (4, 6) for row in points):
            pairs = [(row[:len(row) // 2], row[len(row) // 2:]) for row in points]
        elif len(points) % 2 == 0 and all(len(row) in (2, 3) for row in points):
            pairs = list(zip(points[::2], points[1::2]))
        else:
            raise ValueError("Expected complete source/destination point pairs.")
        if not 1 <= len(pairs) <= 3 or any(len(p) not in (2, 3) for pair in pairs for p in pair):
            raise ValueError("ALIGN requires one to three XY or XYZ point pairs.")
        return pairs

    @document_write
    def align(self, handles: List[str], points: List) -> Dict[str, Any]:
        """One pair translates, two rotate and scale, and three align in 3D."""
        try:
            pairs = self._align_pairs(points)
            coords = " ".join(self._edit_point(p) for pair in pairs for p in pair)
            # Only the two-pair form asks whether to scale the selected objects.
            finish = {1: ' ""', 2: ' "" "_Y"', 3: ""}[len(pairs)]
            targets = self._edit_targets(handles)
            selection = "".join(f"(ssadd {lisp_handent(key)} ss)" for key in targets)
            body = f'(setq ss (ssadd)){selection}(command-s "_.ALIGN" ss "" {coords}{finish})'
            result = self._edit_command(targets, body)
            result["pairs"] = len(pairs)
            return result
        except Exception as exc:
            return self._reject_lisp(exc)

    def _poly_corner(self, handle: str, command: str, settings: Dict[str, Any]) -> Dict[str, Any]:
        try:
            targets = self._edit_targets([handle])
            if next(iter(targets.values())).ObjectName not in ("AcDbPolyline", "AcDb2dPolyline"):
                raise ValueError("A planar polyline is required.")
            body = f'(command-s "_.{command}" "_P" {lisp_handent(handle)})'
            return self._edit_command(targets, body, settings={**settings, "TRIMMODE": 1})
        except Exception as exc:
            return self._reject_lisp(exc)

    @document_write
    def chamfer_poly(self, handle: str, dist1: float, dist2: float) -> Dict[str, Any]:
        return self._poly_corner(handle, "CHAMFER", {"CHAMMODE": 0, "CHAMFERA": dist1, "CHAMFERB": dist2})

    @document_write
    def fillet_poly(self, handle: str, radius: float) -> Dict[str, Any]:
        return self._poly_corner(handle, "FILLET", {"FILLETRAD": radius})

    # ── Undo / Redo ───────────────────────────────────────

    @document_write
    def undo(self, count: int = 1) -> Dict[str, Any]:
        if type(count) is not int or count <= 0:
            return {"success": False, "message": "Undo count must be a positive integer."}
        try:
            for _ in range(count):
                self.doc.SendCommand("U\n")
                self._record_write()
            return {"success": True, "message": f"已撤销 {count} 步"}
        except Exception as e:
            return {"success": False, "message": f"撤销失败: {e}"}

    @require_document
    def begin_undo_group(self, name: str = "MCP") -> Dict[str, Any]:
        """Open a named group owned by this controller and the current document."""
        if self._undo_group is not None:
            return {"success": False, "message": "An MCP undo group is already open. End it first."}
        try:
            self.doc.StartUndoMark()
        except Exception as exc:
            return {"success": False, "message": f"Start undo mark failed: {exc}", "method": "StartUndoMark"}
        self._undo_group = UndoGroup(name, self.doc)
        return {"success": True, "message": "Started AutoCAD undo mark", "method": "StartUndoMark"}

    @require_document
    def end_undo_group(self, name: str = "MCP") -> Dict[str, Any]:
        group = self._undo_group
        if not group or group.name != name or not same_document(group.document, self.doc):
            return {"success": False, "message": "No matching MCP undo group for the active document."}
        try:
            group.document.EndUndoMark()
        except Exception as exc:
            return {"success": False, "message": f"End undo mark failed: {exc}", "method": "EndUndoMark"}
        self._undo_group = None
        return {"success": True, "message": "Ended AutoCAD undo mark", "method": "EndUndoMark",
                "wrote": group.wrote}

    @require_document
    def rollback_undo_group(self, name: str = "MCP") -> Dict[str, Any]:
        """Do not send U for an open, empty, foreign or unconfirmed group."""
        group = self._undo_group
        end = self.end_undo_group(name)
        status = {"success": False, "end_undo_group": end, "undo": None}
        if not end.get("success") or not group:
            return {**status, "message": end.get("message", "Could not confirm undo mark.")}
        if not group.wrote:
            return {**status, "message": "No confirmed write. Closed the group without sending undo."}
        try:
            if not same_document(group.document, self.acad.ActiveDocument):
                return {**status, "message": "Active document changed. Undo refused."}
            group.document.SendCommand("U\n")
            record_document_write()
            undo = {"success": True, "message": "Requested undo of the MCP group."}
        except Exception as exc:
            undo = {"success": False, "message": f"Undo failed: {exc}"}
        return {**status, "success": undo["success"], "message": undo["message"],
                "undo": undo, "method": "EndUndoMark+U"}

    @document_write
    def redo(self, count: int = 1) -> Dict[str, Any]:
        if type(count) is not int or count <= 0:
            return {"success": False, "message": "Redo count must be a positive integer."}
        try:
            for _ in range(count):
                self.doc.SendCommand("REDO\n")
                self._record_write()
            return {"success": True, "message": f"已重做 {count} 步"}
        except Exception as e:
            return {"success": False, "message": f"重做失败: {e}"}

    # ── Measurements ──────────────────────────────────────

    def get_distance(self, pt1: List[float], pt2: List[float]) -> float:
        dx = pt1[0] - pt2[0]
        dy = pt1[1] - pt2[1]
        dz = (pt1[2] if len(pt1) > 2 else 0) - (pt2[2] if len(pt2) > 2 else 0)
        return math.sqrt(dx*dx + dy*dy + dz*dz)

    def get_angle(self, pt1: List[float], pt2: List[float]) -> float:
        dx = pt2[0] - pt1[0]
        dy = pt2[1] - pt1[1]
        return math.atan2(dy, dx) * 180.0 / math.pi

    # ── Purge / Audit ─────────────────────────────────────

    @require_document
    def purge_all(self) -> Dict[str, Any]:
        try:
            self.doc.PurgeAll()
            return {"success": True, "message": "已清理未使用的对象"}
        except Exception as e:
            return {"success": False, "message": f"清理失败: {e}"}

    @require_document
    def audit(self) -> Dict[str, Any]:
        try:
            self.doc.AuditInfo(True)
            return {"success": True, "message": "已审计图纸"}
        except Exception as e:
            return {"success": False, "message": f"审计失败: {e}"}

    # ── Named Views ───────────────────────────────────────

    @staticmethod
    def _view_properties(view: Any) -> Dict[str, Any]:
        """A View and a tiled Viewport have a 2D center and 3D target/direction."""
        return {
            "name": com_get(view, "Name"), "handle": com_get(view, "Handle"),
            "center": list(view.Center)[:2], "height": float(view.Height), "width": float(view.Width),
            "target": list(view.Target), "direction": list(view.Direction),
        }

    def _visible_view_properties(self) -> Dict[str, Any]:
        """Build a named view from the live camera, not a stale template viewport."""
        live = self.get_current_view()
        if live.get("error") or live.get("success") is False:
            raise RuntimeError(live.get("error") or live.get("message"))
        if live["target"] is None or live["direction"] is None:
            raise RuntimeError("Missing current view target or direction.")
        # A named view takes a 2D display center and a WCS target and direction.
        live.update(live.pop("wcs", {}))
        if self._offset_display(live):
            live["center"] = list(self.doc.Utility.TranslateCoordinates(
                to_variant_point(*live["center"]), 0, 2, False))
        live["center"] = live["center"][:2]
        return live

    @staticmethod
    def _verify_view(expected: Dict[str, Any], actual: Dict[str, Any]) -> None:
        for key in ("center", "height", "width", "target", "direction"):
            a, b = expected[key], actual[key]
            if key in ("height", "width"):
                a, b = [a], [b]
            if len(a) != len(b) or not all(math.isclose(x, y, rel_tol=1e-7, abs_tol=1e-7) for x, y in zip(a, b)):
                raise RuntimeError(f"View {key} readback differs from the requested value. Expected {a}, got {b}.")

    def _save_twisted_view(self, name: str, current: Dict[str, Any]) -> str:
        """IAcadView has no VIEW group 50 (twist) setter. Let AutoCAD capture it."""
        from uuid import uuid4

        document = self.doc
        views = document.Views
        if not name.strip() or any(ord(ch) < 32 for ch in name):
            raise ValueError("A valid view name is required.")
        temporary = "MCPV" + uuid4().hex[:24]
        reserved = {name.casefold(), temporary.casefold()}
        if any(views.Item(i).Name.casefold() in reserved for i in range(views.Count)):
            raise ValueError("A view with that name already exists.")
        if (not self._wait_quiescent() or document.GetVariable("CMDACTIVE") != 0
                or not same_document(document, self.acad.ActiveDocument)):
            raise RuntimeError("The original drawing must be active and idle to save a twisted view.")
        # Never interpolate user input into an AutoCAD command. Rename the
        # newly captured record through ActiveX after checking its geometry.
        self._record_write()
        document.SendCommand(f"_.-VIEW\n_Save\n{temporary}\n")
        if (not self._wait_quiescent(timeout=10.0) or not same_document(document, self.acad.ActiveDocument)
                or document.GetVariable("CMDACTIVE") != 0):
            raise RuntimeError(f"Could not confirm view capture. Inspect {temporary} before retrying.")
        saved = self._retry_com_call(lambda: views.Item(temporary))
        if saved.Name.casefold() != temporary.casefold() or not saved.Handle:
            raise RuntimeError("Could not identify the newly captured view.")
        try:
            # Normalize AutoCAD's subpixel client aspect to the same
            # SCREENSIZE convention used by get_current_view and restore.
            saved.Width = current["width"]
            actual = self._view_properties(saved)
            self._verify_view(current, actual)
            saved.Name = name
        except Exception:
            if same_document(document, self.acad.ActiveDocument) and saved.Name.casefold() == temporary.casefold():
                saved.Delete()
            raise
        if views.Item(name).Handle != actual["handle"]:
            raise RuntimeError("The saved view handle changed during rename.")
        return actual["handle"]

    @document_write
    def save_named_view(self, name: str) -> Dict[str, Any]:
        """Save the current view as a named view."""
        try:
            # Views.Add creates a record. Copy the active viewport explicitly
            # using typed SAFEARRAYs instead of relying on the record defaults.
            current = self._visible_view_properties()
            if abs(math.remainder(current["twist"], math.tau)) > 1e-12:
                handle = self._save_twisted_view(name, current)
                return {"success": True, "message": f"已保存命名视图 '{name}'", "handle": handle}
            views = self.doc.Views
            saved = views.Add(name)
            self._record_write()
            saved.Direction = to_variant_point(*current["direction"])
            saved.Target = to_variant_point(*current["target"])
            saved.Center = to_variant_array(current["center"])
            saved.Width = current["width"]
            saved.Height = current["height"]
            actual = self._view_properties(views.Item(name))
            self._verify_view(current, actual)
            return {"success": True, "message": f"已保存命名视图 '{name}'", "handle": actual["handle"]}
        except Exception as e:
            return {"success": False, "message": f"保存视图失败: {e}"}

    @require_document
    def restore_named_view(self, name: str) -> Dict[str, Any]:
        """Restore a named view."""
        try:
            view = self.doc.Views.Item(name)
            expected = self._view_properties(view)
            viewport = self.doc.ActiveViewport
            viewport.SetView(view)
            self.doc.ActiveViewport = viewport
            self._after_view_change()
            actual = self._visible_view_properties()
            # AutoCAD can fit a named view to the template aspect ratio when
            # committing ActiveViewport. Recenter the visible window in WCS.
            if (not math.isclose(actual["height"], expected["height"], rel_tol=1e-7)
                    or math.dist(actual["center"], expected["center"]) > 1e-7):
                point = to_variant_point(*expected["center"])
                if any(expected["target"]) or expected["direction"] != [0.0, 0.0, 1.0] or actual["twist"]:
                    point = to_variant_point(*self.doc.Utility.TranslateCoordinates(point, 2, 0, False))
                self.doc.Application.ZoomCenter(point, expected["height"])
                self._after_view_change()
                actual = self._visible_view_properties()
            # A resized client changes the visible width at the same scale.
            expected["width"] = expected["height"] * actual["width"] / actual["height"]
            self._verify_view(expected, actual)
            return {"success": True, "message": f"已恢复视图 '{name}'"}
        except Exception as e:
            return {"success": False, "message": f"恢复视图失败: {e}"}

    @require_document
    def get_named_views(self) -> List[Dict[str, Any]] | Dict[str, Any]:
        """List all named views."""
        try:
            views = self.doc.Views
            return [self._view_properties(views.Item(i)) for i in range(views.Count)]
        except Exception as e:
            return {"success": False, "message": f"读取命名视图失败: {e}"}

    @document_write
    def delete_named_view(self, name: str) -> Dict[str, Any]:
        """Delete a named view."""
        try:
            self.doc.Views.Item(name).Delete()
            return {"success": True, "message": f"已删除视图 '{name}'"}
        except Exception as e:
            return {"success": False, "message": f"删除视图失败: {e}"}

    # ── Viewports (Paper Space) ──────────────────────────

    @document_write
    def add_pviewport(self, cx: float, cy: float, width: float,
                       height: float) -> Any:
        """Add a paper space viewport."""
        center = to_variant_point(cx, cy, 0)
        return self.doc.PaperSpace.AddPViewport(center, width, height)

    @require_document
    def get_pviewports(self) -> List[Dict[str, Any]] | Dict[str, Any]:
        """List paper space viewports, keeping an unrecognized entity from hiding its neighbors."""
        try:
            paper_space = self.doc.PaperSpace
            layout = com_get(paper_space, "Layout") or com_get(self.doc, "ActiveLayout")
            layout_name = com_get(layout, "Name")
            viewports = []
            for i in range(paper_space.Count):
                ent = paper_space.Item(i)
                if com_get(ent, "ObjectName") == "AcDbViewport":
                    viewports.append({
                        "handle": ent.Handle, "object_name": "AcDbViewport", "layout": layout_name,
                        "layer": com_get(ent, "Layer"), **self._pviewport_properties(ent),
                    })
            return viewports
        except Exception as e:
            return {"success": False, "message": f"读取图纸空间视口失败: {e}"}

    @classmethod
    def _pviewport_properties(cls, ent: Any) -> Dict[str, Any]:
        """Keep the paper rectangle separate from the model target in WCS."""
        center = cls._scan_point(com_get(ent, "Center"))
        target = cls._scan_point(com_get(ent, "Target"))
        width, height = com_get(ent, "Width"), com_get(ent, "Height")
        bounds = None
        if center is not None and width is not None and height is not None:
            x, y, z = center
            bounds = {
                "min": [x - width / 2, y - height / 2, z],
                "max": [x + width / 2, y + height / 2, z],
            }
        return {
            "center": center, "paper_center": center, "width": width, "height": height, "paper_bounds": bounds,
            # AcadPViewport has no ViewCenter. Keep the legacy alias explicit:
            # Target is not necessarily the projected center after a pan.
            "view_center": target, "view_center_source": "target" if target is not None else None,
            "target": target, "direction": cls._scan_point(com_get(ent, "Direction")),
            "twist_angle": com_get(ent, "TwistAngle"), "display_locked": com_get(ent, "DisplayLocked"),
            "standard_scale": com_get(ent, "StandardScale"), "standard_scale2": com_get(ent, "StandardScale2"),
            "custom_scale": com_get(ent, "CustomScale"), "on": com_get(ent, "ViewportOn"),
            "visible": com_get(ent, "Visible"), "clipped": com_get(ent, "Clipped"),
        }

    @staticmethod
    def display_pviewport(viewport: Any, state: bool) -> None:
        """Use Display where available. The caller reads back ViewportOn."""
        display = com_get(viewport, "Display")
        if callable(display):
            display(state)
        else:
            viewport.ViewportOn = state

    @document_write
    def set_pviewport_props(self, handle: str, **kwargs) -> Dict[str, Any]:
        """Apply scale before locking. Report every failed or unconfirmed setting."""
        ent = self._get_entity(handle)
        if ent is None or com_get(ent, "ObjectName", "") != "AcDbViewport":
            return {"success": False, "message": "Not a viewport"}
        props = {"display_locked": "DisplayLocked", "custom_scale": "CustomScale",
                 "standard_scale": "StandardScale", "on": "ViewportOn"}
        if not kwargs or not kwargs.keys() <= props.keys():
            return {"success": False, "message": "Specify at least one supported viewport property."}
        if "custom_scale" in kwargs:
            value = kwargs["custom_scale"]
            if not math.isfinite(value) or value <= 0 or kwargs.get("standard_scale", 1) != 1:
                return {"success": False, "message": "Custom scale requires a positive factor and acVpCustomScale."}

        changed, failed = {}, {}
        # Unlock first if requested. Otherwise set the final lock after scaling.
        keys = [key for key in kwargs if key != "display_locked"]
        if "display_locked" in kwargs:
            keys.insert(len(keys) if kwargs["display_locked"] else 0, "display_locked")
        for key in keys:
            value = kwargs[key]
            try:
                if key == "on":
                    self.display_pviewport(ent, bool(value))
                    self._record_write()
                    if bool(ent.ViewportOn) != value:
                        raise RuntimeError("ViewportOn readback differs from the requested display state.")
                else:
                    if key == "custom_scale":
                        ent.StandardScale = 1  # acVpCustomScale
                        self._record_write()
                    setattr(ent, props[key], value)
                    self._record_write()
                    actual = getattr(ent, props[key])
                    if actual != value and not (key == "custom_scale" and math.isclose(actual, value)):
                        raise RuntimeError(f"AutoCAD returned {actual!r} after setting {value!r}.")
                changed[key] = value
            except Exception as e:
                failed[key] = str(e)
        if failed:
            message = "Some viewport properties failed" if changed else "No viewport properties were updated"
            return {"success": False, "message": f"{message}: {failed}", "changed": changed, "failed": failed}
        return {"success": True, "changed": changed}

    # ── Plot ──────────────────────────────────────────────

    def plot_to_device(self, plot_config: str = "", use_current_device: bool = False) -> Dict[str, Any]:
        """Require one explicit destination or an explicit request for the current device."""
        if not isinstance(plot_config, str) or any(c in plot_config for c in "\0\r\n"):
            return {"success": False, "message": "Invalid plot device name."}
        config = plot_config.strip()
        if not isinstance(use_current_device, bool) or bool(config) == use_current_device:
            return {"success": False, "message": "Specify exactly one of plot_config or use_current_device=True."}
        return self._plot_to_device_once(config)

    def _installed_plot_device(self, layout, name: str) -> str:
        """Resolve an exact device without AutoCAD's missing-PC3 fallback."""
        if name.lower().endswith(".pc3") and os.path.dirname(name):
            if not os.path.isabs(name) or not os.path.isfile(name):
                raise ValueError("An absolute, existing PC3 path is required.")
            # ConfigName accepts only a basename. Ensure that the selectable
            # configuration really is the caller's file, not a namesake.
            search_path = self.acad.Preferences.Files.PrinterConfigPath
            matches = [
                os.path.join(folder, os.path.basename(name))
                for folder in str(search_path).split(";") if folder
            ]
            matches = [path for path in matches if os.path.isfile(path)]
            if len(matches) != 1 or not os.path.samefile(name, matches[0]):
                raise ValueError("The PC3 path does not uniquely match an installed plotter.")
            name = os.path.basename(name)
        if name.casefold() in {"", "none", "无", "default windows system printer.pc3"}:
            raise ValueError("Select a specific plotter or printer using get_plot_devices.")
        layout.RefreshPlotDeviceInfo()
        devices = [str(device) for device in layout.GetPlotDeviceNames() or ()]
        matching = [device for device in devices if device.casefold() == name.casefold()]
        if len(matching) != 1:
            raise ValueError("Requested plot device is absent or ambiguous. Use get_plot_devices.")
        return matching[0]

    def _select_plot_layouts(self, document, layout_names, *, active_layout=None, device=None):
        """Select layouts on the same Plot object used for the next dispatch."""
        if not isinstance(layout_names, (list, tuple)) or not layout_names or any(
            not isinstance(name, str) or not name.strip() or any(c in name for c in "\0\r\n")
            for name in layout_names
        ):
            raise ValueError("Supply non-empty layout names.")

        def verify():
            check_document(self.acad.ActiveDocument)
            if active_layout is None:
                return
            current = document.ActiveLayout
            if len(layout_names) != 1 or current.Name != layout_names[0] or not same_document(current, active_layout):
                raise RuntimeError("Active layout changed before the plot.")
            if device is not None and str(current.ConfigName).casefold() != device.casefold():
                raise RuntimeError("Active plot device changed before the plot.")
            check_document(self.acad.ActiveDocument)

        plot = document.Plot
        layouts = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_BSTR, list(layout_names))
        verify()
        if plot.SetLayoutsToPlot(layouts) is False:
            raise RuntimeError("SetLayoutsToPlot rejected the requested layout.")
        verify()
        return plot

    @require_document
    def _plot_to_device_once(self, config: str) -> Dict[str, Any]:
        attempted = False
        accepted = None
        try:
            document = self.doc
            layout = document.ActiveLayout
            requested = config or str(layout.ConfigName or "")
            device = self._installed_plot_device(layout, requested)
            layout_name = layout.Name
            if not isinstance(layout_name, str) or not layout_name:
                raise RuntimeError("Cannot verify the active layout.")
            change = bool(config and str(layout.ConfigName).casefold() != device.casefold())
            with self._temporary_plot(change_layout=change) as current:
                if document.ActiveLayout.Name != layout_name:
                    raise RuntimeError("Active layout changed before configuration.")
                if change:
                    self._select_plot_device(current, device)
                active = document.ActiveLayout
                if self._installed_plot_device(active, requested) != device:
                    raise RuntimeError("Requested device changed during configuration.")
                if active.Name != layout_name or str(active.ConfigName).casefold() != device.casefold():
                    raise RuntimeError("Active layout or device changed during configuration.")
                # Do not inherit a pending batch of layouts with other devices.
                plot = self._select_plot_layouts(document, [layout_name], active_layout=layout, device=device)
                # Passing an invalid filename here can silently select the
                # system default. Use only the configuration just read back.
                attempted = True
                receipt = plot.PlotToDevice()
                if not isinstance(receipt, int) or receipt not in (-1, 0, 1):
                    raise RuntimeError("No Boolean PlotToDevice receipt.")
                accepted = bool(receipt)
                if not accepted:
                    raise RuntimeError("PlotToDevice returned False. The job failed or was cancelled.")
            return {"success": True, "message": f"AutoCAD 已接受打印请求，目标为 {device}",
                    "device": device, "layout": layout_name, "accepted": True}
        except Exception as exc:
            warning = " Inspect the plot queue before retrying." if attempted and accepted is not False else ""
            return {"success": False, "message": f"打印失败: {exc}{warning}",
                    "dispatch_attempted": attempted, "accepted": accepted}

    @require_document
    def plot_to_file(self, filepath: str, plot_config: str = "",
                     layout_name: Optional[str] = None, *, strict_pdf_check: bool = False) -> Dict[str, Any]:
        """Plot to fresh files and verify the actual outputs before publication."""
        retained: List[str] = []
        try:
            document = self.doc
            if layout_name is not None:
                original = document.ActiveLayout
                if not isinstance(layout_name, str) or not layout_name.strip() or original.Name != layout_name:
                    raise ValueError("layout_name must match the active layout exactly.")
            target = cad_export.output_path(filepath)
            config = str(plot_config or "").strip()
            # PlotToFile accepts a full PC3 path. A bare name belongs on the
            # layout, with an explicit readback before using its current device.
            full_path = bool(config and os.path.isabs(config))
            if full_path and (not config.lower().endswith(".pc3") or not os.path.isfile(config)):
                raise ValueError("Provide an existing .pc3 file.")
            by_name = bool(config and not full_path)
            with cad_export.staging_path(target, retained=retained) as path:
                with self._temporary_plot(change_layout=by_name) as layout:
                    if layout_name is not None and by_name and not same_document(layout, original):
                        raise RuntimeError("Active layout changed before configuration.")
                    if by_name:
                        self._select_plot_device(layout, config)
                    check_document(self.acad.ActiveDocument)
                    if layout_name is not None:
                        plot = self._select_plot_layouts(
                            document, [layout_name], active_layout=original, device=config if by_name else None
                        )
                    else:
                        plot = document.Plot
                    if full_path:
                        ok = plot.PlotToFile(str(path), config)
                    else:
                        ok = plot.PlotToFile(str(path))
                    if not ok:
                        raise RuntimeError("PlotToFile returned False.")
                    self._wait_quiescent(timeout=5.0)
                drawing_name = document.Name
                if layout_name is not None:
                    # A driver can ignore the selection and create drawing-layout
                    # files. Reject a batch before publishing any of its members.
                    prefix = os.path.splitext(drawing_name)[0].casefold() + "-"
                    stems = [
                        item.stem.casefold() for item in path.parent.iterdir()
                        if item.is_file() and (item.stem == path.stem or item.stem.casefold().startswith(prefix))
                        and (not path.suffix or item.suffix.casefold() == path.suffix.casefold())
                    ]
                    if len(stems) > 1 or (stems and stems[0] not in {path.stem.casefold(), prefix + layout_name.casefold()}):
                        raise RuntimeError("PlotToFile produced output for an unexpected layout.")
                warnings = [] if strict_pdf_check else None
                outputs = cad_export.publish_plot(path, target, drawing_name, strict_pdf_warnings=warnings)
            result = {"success": True, "message": f"已打印到文件: {', '.join(outputs)}", "files": outputs}
            if strict_pdf_check:
                result["warnings"] = warnings
        except Exception as e:
            result = {"success": False, "message": f"打印到文件失败: {e}"}
        return cad_export.with_retained_files(result, retained)

    def plot_preview(self, preview_type: int = 1) -> Dict[str, Any]:
        """Reject invalid modes before entering AutoCAD's interactive preview."""
        if isinstance(preview_type, bool) or not isinstance(preview_type, int) or preview_type not in (0, 1):
            return {"success": False, "message": "preview_type must be 0 (partial) or 1 (full)."}
        return self._display_plot_preview(preview_type)

    @require_document
    def _display_plot_preview(self, preview_type: int) -> Dict[str, Any]:
        try:
            check_document(self.acad.ActiveDocument)
            self.doc.Plot.DisplayPlotPreview(preview_type)
            return {"success": True, "message": "已打开打印预览，需在 AutoCAD 中手动退出。"}
        except Exception as e:
            return {"success": False, "message": f"预览失败: {e}"}

    @require_document
    def set_plot_configs(self, layout_names: List[str]) -> Dict[str, Any]:
        """Set which layouts to plot."""
        try:
            self._select_plot_layouts(self.doc, layout_names)
            return {"success": True, "message": f"已设置打印布局: {layout_names}"}
        except Exception as e:
            return {"success": False, "message": f"设置打印布局失败: {e}"}

    @require_document
    def get_plot_devices(self) -> List[str]:
        """Get available plot device names."""
        layout = self.doc.ActiveLayout
        layout.RefreshPlotDeviceInfo()
        return list(layout.GetPlotDeviceNames() or ())

    @require_document
    def get_plot_style_table_names(self) -> List[str]:
        """Get available plot style table names."""
        layout = self.doc.ActiveLayout
        layout.RefreshPlotDeviceInfo()
        return list(layout.GetPlotStyleTableNames() or ())

    @require_document
    def get_plot_configurations(self) -> List[Dict[str, Any]] | Dict[str, Any]:
        """List all plot configurations (page setups)."""
        configs = []
        try:
            for i in range(self.doc.PlotConfigurations.Count):
                pc = self.doc.PlotConfigurations.Item(i)
                configs.append({
                    "name": pc.Name,
                    "device": pc.ConfigName,
                    "paper_size": pc.CanonicalMediaName,
                    "plot_type": pc.PlotType,
                    "style_sheet": pc.StyleSheet,
                    "center_plot": pc.CenterPlot,
                    "plot_rotation": pc.PlotRotation,
                })
        except Exception as exc:
            return {"success": False, "message": f"读取页面设置失败: {exc}"}
        return configs

    # ── Materials ─────────────────────────────────────────

    @require_document
    def create_material(self, name: str, description: str = "") -> Dict[str, Any]:
        """Create a new material."""
        try:
            mat = self.doc.Materials.Add(name)
            if description:
                mat.Description = description
            return {"success": True, "message": f"已创建材质 '{name}'"}
        except Exception as e:
            return {"success": False, "message": f"创建材质失败: {e}"}

    def _named_definitions(self, label: str, collection, describe) -> list | dict:
        """Only report an empty or complete list after reading the entire native collection."""
        try:
            items = self._retry_com_call(collection)
            count = int(self._retry_com_call(lambda: items.Count))
            rows = []
            for index in range(count):
                row = self._retry_com_call(lambda index=index: describe(items.Item(index)))
                name = row.get("name") if isinstance(row, dict) else row
                if not isinstance(name, str) or not name.strip():
                    raise RuntimeError(f"Missing name at index {index}.")
                rows.append(row)
            if len(rows) != int(self._retry_com_call(lambda: items.Count)):
                raise RuntimeError("Collection changed during enumeration.")
            if not same_document(self.doc, self.acad.ActiveDocument):
                raise RuntimeError("Active drawing changed during enumeration.")
            return rows
        except Exception as exc:
            return {"success": False, "message": f"Could not enumerate {label}: {exc}"}

    @require_document
    def get_materials(self) -> List[Dict[str, Any]] | Dict[str, Any]:
        """List all materials."""
        return self._named_definitions(
            "materials", lambda: self.doc.Materials, lambda m: {"name": m.Name, "description": m.Description},
        )

    @document_write
    def set_entity_material(self, handle: str, material_name: str) -> Dict[str, Any]:
        """Assign a material to an entity."""
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            ent.Material = material_name
            return {"success": True, "message": f"已设置材质 '{material_name}'"}
        except Exception as e:
            return {"success": False, "message": f"设置材质失败: {e}"}

    @require_document
    def set_active_material(self, name: str) -> Dict[str, Any]:
        """Set the default material for new objects."""
        try:
            self.doc.ActiveMaterial = self.doc.Materials.Item(name)
            return {"success": True, "message": f"当前材质: {name}"}
        except Exception as e:
            return {"success": False, "message": f"设置材质失败: {e}"}

    # ── Linetypes ─────────────────────────────────────────

    @require_document
    def load_linetype(self, name: str, filename: str) -> Dict[str, Any]:
        """Load a linetype from a .lin file."""
        try:
            try:
                self.doc.Linetypes.Item(name)
                return {"success": True, "message": f"线型已加载 '{name}'"}
            except Exception:
                pass
            self.doc.Linetypes.Load(name, filename)
            return {"success": True, "message": f"已加载线型 '{name}'"}
        except Exception as e:
            return {"success": False, "message": f"加载线型失败: {e}"}

    @require_document
    def create_linetype(self, name: str) -> Dict[str, Any]:
        """Create a new (empty) linetype."""
        try:
            self.doc.Linetypes.Add(name)
            return {"success": True, "message": f"已创建线型 '{name}'"}
        except Exception as e:
            return {"success": False, "message": f"创建线型失败: {e}"}

    @require_document
    def get_linetypes(self) -> List[Dict[str, Any]] | Dict[str, Any]:
        """List all loaded linetypes."""
        return self._named_definitions(
            "linetypes", lambda: self.doc.Linetypes,
            lambda lt: {"name": lt.Name, "description": lt.Description, "pattern_length": None},
        )

    # ── Dictionaries ──────────────────────────────────────

    @require_document
    def create_dictionary(self, name: str) -> Dict[str, Any]:
        """Create a named dictionary."""
        try:
            self.doc.Dictionaries.Add(name)
            return {"success": True, "message": f"已创建字典 '{name}'"}
        except Exception as e:
            return {"success": False, "message": f"创建字典失败: {e}"}

    @require_document
    def get_dictionaries(self) -> List[str] | Dict[str, Any]:
        """List verified named object keys, including native collection wrappers."""
        def dictionary_key(record):
            try:
                return record.Name
            except AttributeError:
                # AutoCAD returns IAcadGroups for ACAD_GROUP, for example.
                # These collection wrappers have no Name. Trust a candidate
                # only if the named lookup resolves to the same native object.
                handle = record.Handle
                if not isinstance(handle, str) or not handle.strip():
                    raise RuntimeError("Cannot identify unnamed dictionary.") from None
                dictionaries = self.doc.Dictionaries
                for key in (
                    "ACAD_GROUP", "ACAD_LAYOUT", "ACAD_MATERIAL", "ACAD_MLINESTYLE",
                    "ACAD_MLEADERSTYLE", "ACAD_PLOTSETTINGS", "ACAD_TABLESTYLE",
                    "ACAD_VISUALSTYLE", "ACAD_SCALELIST", "ACAD_COLOR",
                    "ACAD_PLOTSTYLENAME", "ACAD_IMAGE_DICT",
                ):
                    try:
                        candidate = dictionaries.Item(key)
                    except pythoncom.com_error as exc:
                        if classify_com_error(exc)["retryable"]:
                            raise
                        continue
                    if candidate.Handle == handle:
                        return key
                raise RuntimeError(f"Cannot resolve dictionary name for handle {handle}.") from None

        return self._named_definitions("dictionaries", lambda: self.doc.Dictionaries, dictionary_key)

    # ── Registered Applications ───────────────────────────

    @document_write
    def create_registered_application(self, name: str) -> Dict[str, Any]:
        """Reuse registered IDs, including the spelling stored in the active drawing."""
        try:
            xdata.validate_name(name)
            apps = self.doc.RegisteredApplications

            def lookup() -> Optional[str]:
                try:
                    entry = apps.Item(name)
                except Exception as exc:
                    if classify_com_error(exc)["retryable"]:
                        raise
                    # Some wrappers only accept numeric indexes. A failed lookup
                    # alone cannot establish that it is safe to create a new ID.
                    names = self.get_registered_applications()
                    if isinstance(names, dict):
                        raise RuntimeError(names["message"])
                    if name in names:
                        return name
                    matches = [n for n in names if n.casefold() == name.casefold()]
                    if not matches:
                        return None
                    if len(matches) > 1:
                        raise RuntimeError("Ambiguous registered application name.")
                    actual = matches[0]
                else:
                    actual = entry.Name
                if not xdata.same_name(actual, name):
                    raise RuntimeError(f"Unexpected registered application {actual!r}.")
                return actual

            actual = lookup()
            check_document(self.acad.ActiveDocument)
            if actual is not None:
                return {"success": True, "existing": True, "name": actual, "message": f"应用 '{actual}' 已注册"}
            # New symbol names follow the active drawing's rules. Never rename,
            # shorten, or change EXTNAMES to make a requested identifier fit.
            if len(name) > 255 or name != name.strip() or any(ch in '<>/\\":?*|,=`;' for ch in name):
                raise ValueError("Invalid AutoCAD application name.")
            extended = len(name) > 31 or not name.isascii() or any(not (ch.isalnum() or ch in "$-_") for ch in name)
            if extended and self.doc.GetVariable("EXTNAMES") != 1:
                raise ValueError("Extended symbol names are disabled in this drawing (EXTNAMES=0).")
            check_document(self.acad.ActiveDocument)
            created = apps.Add(name)
            self._record_write()
            if not xdata.same_name(created.Name, name):
                raise RuntimeError("RegisteredApplications.Add returned an unexpected name.")
            actual = lookup()
            check_document(self.acad.ActiveDocument)
            if actual is None:
                raise RuntimeError("Registered application readback mismatch.")
            return {"success": True, "name": actual, "message": f"已注册应用 '{actual}'"}
        except Exception as e:
            return {"success": False, "message": f"注册应用失败: {name}: {e}"}

    @require_document
    def get_registered_applications(self) -> List[str] | Dict[str, Any]:
        """List all registered application IDs."""
        return self._named_definitions(
            "registered applications", lambda: self.doc.RegisteredApplications, lambda app: app.Name,
        )

    # ── Preferences ───────────────────────────────────────

    def _get_pref_object(self, pref_path: str):
        """Navigate the Preferences object tree. e.g., 'Display.CursorSize'."""
        parts = pref_path.split(".")
        if len(parts) != 2 or any(not name.isidentifier() or name.startswith("_") for name in parts):
            raise ValueError("Specify a public preference as Category.Property.")
        categories = ("Display", "Drafting", "Files", "OpenSave", "Output", "Profiles", "Selection", "System", "User")
        category = next((name for name in categories if name.casefold() == parts[0].casefold()), None)
        if not category:
            raise ValueError("Unknown preference category.")
        return getattr(self.acad.Preferences, category), parts[1]

    def get_preference(self, pref_path: str) -> Any:
        """Read a single preference value. e.g., get_preference('Display.CursorSize')."""
        self._ensure_connected()
        try:
            obj, prop = self._get_pref_object(pref_path)
            value = getattr(obj, prop)
            if not isinstance(value, (str, int, float, bool)):
                raise ValueError(f"Unsupported preference {pref_path}.")
            return value
        except Exception as e:
            return {"success": False, "message": f"获取设置失败: {e}"}

    def set_preference(self, pref_path: str, value: Any) -> Dict[str, Any]:
        """Set a single preference value. e.g., set_preference('Display.CursorSize', 100)."""
        self._ensure_connected()
        try:
            obj, prop = self._get_pref_object(pref_path)
            if not isinstance(getattr(obj, prop), (str, int, float, bool)):
                raise ValueError(f"Unsupported preference {pref_path}.")
            if not com_set(obj, prop, value):
                raise RuntimeError(f"{prop} is not writable")
            actual = getattr(obj, prop)
            if actual != value and str(actual).casefold() != str(value).casefold():
                raise RuntimeError(f"{prop} readback mismatch: {actual}")
            return {"success": True, "message": f"已设置 {pref_path} = {value}"}
        except Exception as e:
            return {"success": False, "message": f"设置失败: {e}"}

    def get_preferences_display(self) -> Dict[str, Any]:
        """Get display preferences."""
        self._ensure_connected()
        d = self.acad.Preferences.Display
        return {
            "cursor_size": com_get(d, "CursorSize", None),
            "display_layout_tabs": com_get(d, "DisplayLayoutTabs", None),
            "display_screen_menu": com_get(d, "DisplayScreenMenu", None),
            "display_scroll_bars": com_get(d, "DisplayScrollBars", None),
            "max_autocad_window": com_get(d, "MaxAutoCADWindow", None),
        }

    def get_preferences_drafting(self) -> Dict[str, Any]:
        """Get drafting preferences."""
        self._ensure_connected()
        d = self.acad.Preferences.Drafting
        return {
            "auto_snap_marker": com_get(d, "AutoSnapMarker", None),
            "auto_snap_magnet": com_get(d, "AutoSnapMagnet", None),
            "auto_snap_tool_tip": com_get(d, "AutoSnapToolTip", None),
            "auto_snap_aperture_size": com_get(d, "AutoSnapApertureSize", None),
            "auto_snap_marker_size": com_get(d, "AutoSnapMarkerSize", None),
            "auto_track_tool_tip": com_get(d, "AutoTrackToolTip", None),
            "polar_tracking_vector": com_get(d, "PolarTrackingVector", None),
        }

    def get_preferences_files(self) -> Dict[str, Any]:
        """Get file path preferences."""
        self._ensure_connected()
        f = self.acad.Preferences.Files
        return {
            "support_path": com_get(f, "SupportPath", None),
            "auto_save_path": com_get(f, "AutoSavePath", None),
            "log_file_path": com_get(f, "LogFilePath", None),
            "temp_file_path": com_get(f, "TempFilePath", None),
            "menu_file": com_get(f, "MenuFile", None),
            "help_file_path": com_get(f, "HelpFilePath", None),
            "print_spool_dir": com_get(f, "PrintSpoolerPath", None),
        }

    def get_preferences_opensave(self) -> Dict[str, Any]:
        """Get open/save preferences."""
        self._ensure_connected()
        o = self.acad.Preferences.OpenSave
        return {
            "auto_save_interval": com_get(o, "AutoSaveInterval", None),
            "create_backup": com_get(o, "CreateBackup", None),
            "incremental_save_percent": com_get(o, "IncrementalSavePercent", None),
            "log_file_on": com_get(o, "LogFileOn", None),
            "save_preview_thumbnail": com_get(o, "SavePreviewThumbnail", None),
            # A profile option, not a system variable or PreferencesOpenSave member.
            "show_full_path_in_title": None,
        }

    def get_preferences_selection(self) -> Dict[str, Any]:
        """Get selection preferences."""
        self._ensure_connected()
        s = self.acad.Preferences.Selection
        return {
            "pick_first": com_get(s, "PickFirst", None),
            "pick_add": com_get(s, "PickAdd", None),
            "pick_auto": com_get(s, "PickAuto", None),
            "pick_drag": com_get(s, "PickDrag", None),
            "pick_box_size": com_get(s, "PickBoxSize", None),
            "display_grips": com_get(s, "DisplayGrips", None),
            "display_grips_within_blocks": com_get(s, "DisplayGripsWithinBlocks", None),
            "grip_size": com_get(s, "GripSize", None),
            "pick_group": com_get(s, "PickGroup", None),
        }

    def get_preferences_system(self) -> Dict[str, Any]:
        """Get system preferences."""
        self._ensure_connected()
        s = self.acad.Preferences.System
        return {
            "beep_on_error": s.BeepOnError,
            "single_document_mode": s.SingleDocumentMode,
            "enable_startup_dialog": s.EnableStartupDialog,
            "load_acad_lsp_in_all_docs": s.LoadAcadLspInAllDocuments,
        }

    def get_preferences_user(self) -> Dict[str, Any]:
        """Get user preferences."""
        self._ensure_connected()
        u = self.acad.Preferences.User
        return {
            "keyboard_priority": u.KeyboardPriority,
            "keyboard_accelerator": u.KeyboardAccelerator,
            "adc_insert_units_default_source": u.ADCInsertUnitsDefaultSource,
            "adc_insert_units_default_target": u.ADCInsertUnitsDefaultTarget,
        }

    # ── Utility / Geometry ────────────────────────────────

    @require_document
    def polar_point(self, x: float, y: float, z: float,
                     angle_deg: float, distance: float) -> List[float]:
        """Calculate point at angle and distance from origin (COM Utility method)."""
        pt = to_variant_point(x, y, z)
        angle_rad = angle_deg * math.pi / 180.0
        result = self.doc.Utility.PolarPoint(pt, angle_rad, distance)
        return [float(result[0]), float(result[1]), float(result[2])]

    @require_document
    def translate_coordinates(self, x: float, y: float, z: float,
                               from_cs: int = 0, to_cs: int = 1) -> List[float]:
        """Translate between coordinate systems. 0=WCS, 1=UCS, 2=DCS, 3=PSDCS, 4=OCS."""
        pt = to_variant_point(x, y, z)
        result = self.doc.Utility.TranslateCoordinates(pt, from_cs, to_cs, 0)
        return [float(result[0]), float(result[1]), float(result[2])]

    @require_document
    def angle_from_xaxis(self, p1: List[float], p2: List[float]) -> float:
        """Get angle between line p1-p2 and the X axis (in degrees)."""
        pt1 = to_variant_point(p1[0], p1[1], p1[2] if len(p1)>2 else 0)
        pt2 = to_variant_point(p2[0], p2[1], p2[2] if len(p2)>2 else 0)
        rads = self.doc.Utility.AngleFromXAxis(pt1, pt2)
        return rads * 180.0 / math.pi

    @require_document
    def angle_to_real(self, angle_str: str, unit: int = 0) -> float:
        """Parse angle string to radians. unit: 0=degrees, 1=deg/min/sec, 2=grads, 3=radians."""
        return self.doc.Utility.AngleToReal(angle_str, unit)

    @require_document
    def angle_to_string(self, angle_rad: float, unit: int = 0,
                         precision: int = 2) -> str:
        """Format angle in radians to string."""
        return self.doc.Utility.AngleToString(angle_rad, unit, precision)

    @staticmethod
    def _distance_unit(unit: int) -> int:
        # Public API uses 0..3. AcUnits starts at acScientific=1, acDecimal=2.
        if unit not in (0, 1, 2, 3):
            raise ValueError("Distance unit must be 0, 1, 2 or 3.")
        return unit + 2

    @require_document
    def distance_to_real(self, dist_str: str, unit: int = 0) -> float:
        """Parse distance string. unit: 0=decimal, 1=engineering, 2=architectural, 3=fractional."""
        return self.doc.Utility.DistanceToReal(dist_str, self._distance_unit(unit))

    @require_document
    def real_to_string(self, value: float, unit: int = 0,
                        precision: int = 2) -> str:
        """Format real number to string using current units."""
        return self.doc.Utility.RealToString(value, self._distance_unit(unit), precision)

    @require_document
    def create_typed_array(self, array_type: int,
                            values: List[Any]) -> Any:
        """Build the same typed SAFEARRAY without invoking a VBA variadic out parameter."""
        if array_type not in (pythoncom.VT_BOOL, pythoncom.VT_I2, pythoncom.VT_I4, pythoncom.VT_R4, pythoncom.VT_R8):
            raise ValueError("Expected vbBoolean, vbInteger, vbLong, vbSingle or vbDouble.")
        if array_type == pythoncom.VT_R8:
            return to_variant_array(values)
        return win32com.client.VARIANT(pythoncom.VT_ARRAY | array_type, values)

    # ── Selection Enhancements ────────────────────────────

    @require_document
    def select_on_screen(self, ss_name: str = "MCP_SCR_SS",
                         filter_type: Optional[List[int]] = None,
                         filter_data: Optional[List[Any]] = None) -> Dict[str, Any]:
        """Prompt once. Never retry a user interaction on a COM failure."""
        if len(filter_type or []) != len(filter_data or []):
            return {"success": False, "message": "Selection filter codes and values must have equal lengths."}
        if filter_type:
            ft = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_I2, filter_type)
            fd = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_VARIANT, filter_data)
            return self._select(ss_name, lambda ss: ss.SelectOnScreen(ft, fd))
        return self._select(ss_name, lambda ss: ss.SelectOnScreen())

    @require_document
    def select_by_polygon(self, mode: int, points: List[float],
                          ss_name: str = "MCP_POLY_SS", *, stride: int = 3) -> Dict[str, Any]:
        """ActiveX expects XYZ triples even when the tool accepts planar XY pairs."""
        if mode not in (2, 6, 7) or stride not in (2, 3):
            return {"success": False, "message": "Use a fence or polygon with stride 2 (XY) or 3 (XYZ)."}
        if len(points) % stride or not all(math.isfinite(value) for value in points):
            return {"success": False, "message": f"Expected finite groups of {stride} coordinates."}
        vertices = [tuple(points[i:i + stride]) for i in range(0, len(points), stride)]
        if mode != 2 and vertices and vertices[-1] == vertices[0]:
            vertices.pop()
        if len(set(vertices)) < (2 if mode == 2 else 3) or any(a == b for a, b in zip(vertices, vertices[1:])):
            return {"success": False, "message": "A fence needs two distinct points and a polygon needs three."}
        xyz = [value for pt in vertices for value in (pt if stride == 3 else (*pt, 0.0))]
        pts = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, xyz)
        result = self._select(ss_name, lambda ss: ss.SelectByPolygon(mode, pts))
        return self._view_checked_selection(result, vertices)

    @require_document
    def select_at_point(self, x: float, y: float, z: float = 0.0,
                        ss_name: str = "MCP_PT_SS") -> Dict[str, Any]:
        """Select entities at a specific point."""
        result = self._select(ss_name, lambda ss: ss.SelectAtPoint(to_variant_point(x, y, z)))
        return self._view_checked_selection(result, [(x, y, z)])

    @require_document
    def selection_erase(self, ss_name: str) -> Dict[str, Any]:
        """Erase the entities and retain the now-empty native selection set."""
        try:
            ss = self._named_selection(ss_name)
            if ss.Name.casefold() != ss_name.casefold():
                raise RuntimeError("AutoCAD returned another selection set. Erase refused.")
            count = int(ss.Count)
            if count:
                self._require_undo_owner()
                check_document(self.acad.ActiveDocument)
                ss.Erase()
                self._record_write()
                if int(ss.Count):
                    raise RuntimeError("Not all entities were erased. Inspect the drawing before retrying.")
            return {"success": True, "message": f"已删除选择集 {ss_name} 中的 {count} 个实体，保留空选择集",
                    "erased": count}
        except Exception as exc:
            return {"success": False, "message": f"删除失败: {exc}"}

    @require_document
    def selection_delete(self, ss_name: str) -> Dict[str, Any]:
        """Remove the named selection set itself while preserving its entities."""
        try:
            ss = self._named_selection(ss_name)
            _release_selection_set(ss, self._wait_quiescent)
            if self._named_selection(ss_name, optional=True) is not None:
                raise RuntimeError(f"Selection set {ss_name!r} still exists.")
            return {"success": True, "message": f"已删除选择集 {ss_name}，图中实体保留"}
        except Exception as exc:
            return {"success": False, "message": f"删除选择集失败: {exc}"}

    @require_document
    def selection_highlight(self, ss_name: str, state: bool) -> Dict[str, Any]:
        """Highlight or unhighlight all entities in a selection set."""
        try:
            ss = self._named_selection(ss_name)
            self._highlight_selection(ss, state)
            return {"success": True, "message": f"已{'高亮' if state else '取消高亮'}"}
        except Exception as exc:
            return {"success": False, "message": f"高亮失败: {exc}"}

    @require_document
    def selection_clear(self, ss_name: str) -> Dict[str, Any]:
        """Keep the set itself and all native entities."""
        try:
            ss = self._named_selection(ss_name)
            ss.Clear()
            if int(ss.Count):
                raise RuntimeError("AutoCAD did not clear the selection.")
            return {"success": True, "message": f"已清空选择集 {ss_name}，保留选择集和图中实体"}
        except Exception as exc:
            return {"success": False, "message": f"清空失败: {exc}"}

    # ── Application Methods ───────────────────────────────

    def get_acad_state(self) -> Dict[str, Any]:
        """Probe application readiness before touching a potentially busy document."""
        try:
            application = self.acad if self.acad is not None else self._get_active_autocad()
            state = application.GetAcadState()
            return {"is_quiescent": bool(state.IsQuiescent), "is_loaded": True}
        except Exception as exc:
            failure = classify_com_error(exc)
            if failure["category"] == "temporarily_busy":
                return {"is_quiescent": False, "is_loaded": True}
            return {"error": str(exc), "error_category": failure["category"]}

    def get_app_info(self, include_arx: bool = False) -> Dict[str, Any]:
        """Read application metadata without requiring a ready document."""
        try:
            application = self.acad if self.acad is not None else self._get_active_autocad()
            info = {
                "caption": application.Caption,
                "full_name": application.FullName,
                "path": application.Path,
                "version": application.Version,
                "locale_id": application.LocaleId,
            }
            if include_arx:
                modules = self.list_arx(application=application)
                info.update(arx_modules=modules, arx_count=len(modules))
            return info
        except Exception as e:
            return {"error": str(e)}

    def load_arx(self, module_name: str) -> Dict[str, Any]:
        """Load an ObjectARX application."""
        self._ensure_connected()
        try:
            self.acad.LoadArx(module_name)
            return {"success": True, "message": f"已加载ARX: {module_name}"}
        except Exception as e:
            return {"success": False, "message": f"加载ARX失败: {e}"}

    def unload_arx(self, module_name: str) -> Dict[str, Any]:
        """Unload an ObjectARX application."""
        self._ensure_connected()
        try:
            self.acad.UnloadArx(module_name)
            return {"success": True, "message": f"已卸载ARX: {module_name}"}
        except Exception as e:
            return {"success": False, "message": f"卸载ARX失败: {e}"}

    def list_arx(self, *, application=None) -> List[str]:
        """Read loaded ObjectARX filenames, without starting AutoCAD or disclosing module paths."""
        from ntpath import basename

        acad = application if application is not None else self.acad
        try:
            if acad is None:
                acad = self._get_active_autocad()
            result = self._retry_com_call(lambda: acad.ListArx())
        except Exception:
            raise RuntimeError("ListArx failed. Loaded ObjectARX modules could not be confirmed.") from None
        if not isinstance(result, (tuple, list)):
            raise RuntimeError("ListArx did not return an array of module names.")
        modules = []
        for entry in result:
            name = basename(entry) if isinstance(entry, str) else ""
            if not name.strip() or name in (".", "..") or any(c in name for c in ":\0\r\n"):
                raise RuntimeError("ListArx returned an invalid module name.")
            modules.append(name)
        return modules

    # ── Security ──────────────────────────────────────────

    @require_document
    def set_drawing_password(self, password: str) -> Dict[str, Any]:
        """Compatibility endpoint. AutoCAD removed drawing passwords in 2016."""
        return {
            "success": False,
            "message": "AutoCAD 2016 and later cannot set DWG passwords. No change was made.",
            "error_code": "unsupported_capability",
        }

    # ── File Dependencies ─────────────────────────────────

    @require_document
    def get_file_dependencies(self) -> List[Dict[str, Any]]:
        """Enumerate references available in modern ActiveX without resolving external files.

        Autodesk discontinued FileDependencies after AutoCAD 2017. Inspect native
        block definitions, raster references, underlays and style records instead.
        """
        result = {}
        def add(kind, path, source):
            if not path:
                return
            path = str(path)
            key = kind, os.path.normcase(path)
            if key not in result:
                result[key] = {
                    "name": os.path.basename(path), "type": kind, "full_path": path,
                    "found_path": None, "sources": [],
                }
            if source not in result[key]["sources"]:
                result[key]["sources"].append(source)

        for style in self.doc.TextStyles:
            add("font", style.FontFile, style.Name)
            add("bigfont", style.BigFontFile, style.Name)
        for block in self.doc.Blocks:
            if block.IsXRef:
                add("xref", block.Path, block.Name)
                continue
            for entity in block:
                kind = entity.ObjectName
                if kind == "AcDbRasterImage":
                    add("image", entity.ImageFile, entity.Handle)
                elif kind in {"AcDbPdfReference", "AcDbDgnReference", "AcDbDwfReference"}:
                    add("underlay", entity.File, entity.Handle)
        return list(result.values())

    # ── SummaryInfo Write ─────────────────────────────────

    @require_document
    def set_summary_info(self, **kwargs) -> Dict[str, Any]:
        """Set summary info fields (title, subject, author, keywords, comments)."""
        try:
            si = self.doc.SummaryInfo
            if not kwargs or kwargs.keys() - {"Title", "Subject", "Author", "Keywords", "Comments"}:
                raise ValueError("Expected one or more supported drawing summary fields.")
            # Preflight the whole request. An older host may lack a requested field.
            previous = {key: getattr(si, key) for key in kwargs}
            pending = {key: str(v) for key, v in kwargs.items() if previous[key] != str(v)}
            written = []
            try:
                for key, value in pending.items():
                    written.append(key)
                    setattr(si, key, value)
                    if getattr(si, key) != value:
                        raise RuntimeError(f"SummaryInfo.{key} readback mismatch.")
            except Exception as error:
                uncertain = []
                for key in reversed(written):
                    try:
                        current = getattr(si, key)
                        if current == pending[key]:
                            setattr(si, key, previous[key])
                        if getattr(si, key) != previous[key]:
                            uncertain.append(key)
                    except Exception:
                        uncertain.append(key)
                if uncertain:
                    raise RuntimeError(f"{error} Inspect these fields: {uncertain}") from error
                raise
            return {"success": True, "message": "已更新图纸属性"}
        except Exception as e:
            return {"success": False, "message": f"更新属性失败: {e}"}

    # ── Active Space ──────────────────────────────────────

    @require_document
    def get_active_space(self) -> Dict[str, Any]:
        """Get active space (0=Paper, 1=Model)."""
        try:
            space = self.doc.ActiveSpace
            return {"active_space": space,
                    "name": "模型空间" if space == 1 else "图纸空间"}
        except Exception as e:
            return {"error": str(e)}

    @require_document
    def set_active_space(self, space: int) -> Dict[str, Any]:
        """Set active space. 0=Paper, 1=Model."""
        try:
            self.doc.ActiveSpace = space
            return {"success": True,
                    "message": f"已切换到{'模型空间' if space==1 else '图纸空间'}"}
        except Exception as e:
            return {"success": False, "message": f"切换空间失败: {e}"}

    @require_document
    def get_mspace(self) -> bool:
        """Check if editing model space through floating viewport."""
        # The model tab has no floating paper-space viewports. Reading
        # MSpace there raises eNotApplicable on AutoCAD 2020.
        return bool(self.doc.MSpace) if self.doc.ActiveSpace == 0 else False

    # ── Transform ─────────────────────────────────────────

    @document_write
    def transform_entity(self, handle: str,
                           matrix: List[List[float]]) -> Dict[str, Any]:
        """Apply a 4x4 transformation matrix to an entity."""
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            mat = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8,
                                          [[float(v) for v in row] for row in matrix])
            ent.TransformBy(mat)
            return {"success": True, "message": f"已变换实体 {handle}"}
        except Exception as e:
            return {"success": False, "message": f"变换失败: {e}"}

    @require_document
    def regen(self, which: str = "all") -> Dict[str, Any]:
        """Regenerate the drawing. which: 'all' or 'active'."""
        try:
            if which == "active":
                self.doc.Regen(0)
            else:
                self.doc.Regen(1)
            return {"success": True, "message": "已重生成"}
        except Exception as e:
            return {"success": False, "message": f"重生成失败: {e}"}


# ── Module-level singleton ──────────────────────────────────────

_controller = None

def get_controller() -> CADController:
    global _controller
    if _controller is None:
        _controller = CADController()
    return _controller
