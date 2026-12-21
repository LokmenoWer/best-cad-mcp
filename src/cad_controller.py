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
import shutil
import time
from functools import wraps
from typing import Optional, List, Tuple, Dict, Any
from src.cad_tools.pdf_validation import validate_pdf_export
from src.com_errors import classify_com_error
from src.document_scope import (
    DocumentChangedError, UndoGroup, check_document, document_scope, record_document_write, same_document,
)
from src.cad_utils import (
    DetailLevel,
    com_get,
    com_set,
    created_handle,
    lisp_handent,
    lisp_number,
    lisp_point,
    lisp_quoted,
    lisp_string,
)

try:
    import winreg
except ImportError:  # pragma: no cover - Windows-only runtime dependency
    winreg = None

logger = logging.getLogger(__name__)


class PDFExportValidationError(RuntimeError):
    def __init__(self, report: Dict[str, Any]):
        self.report = report
        super().__init__(
            "PDF post-export validation failed: "
            + ", ".join(report.get("errors", ["unknown_error"]))
        )


# ── Coordinate helpers ──────────────────────────────────────────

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
                "message": "Unable to connect to AutoCAD. Make sure AutoCAD is running.",
                "error_category": classification.get("category"),
                "com_error": classification,
            }
        if self._retry_com_call(lambda: self.acad.Documents.Count) == 0:
            return {"success": False,
                    "message": "No drawing is open. Create or open a drawing first."}
        self.doc = self._retry_com_call(lambda: self.acad.ActiveDocument)
        check_document(self.doc)
        return func(self, *args, **kwargs)
    return wrapper


def document_write(func):
    """Record successful writes, including creation before a later readback fails."""
    @require_document
    @wraps(func)
    def write(self, *args, **kwargs):
        group = getattr(self, "_undo_group", None)
        if group and not same_document(group.document, self.doc):
            raise DocumentChangedError("Active drawing changed during an undo group. Write refused.")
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
        self.last_com_error: Optional[Dict[str, Any]] = None
        self._undo_group: Optional[UndoGroup] = None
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
                for minor in range(9, 0, -1):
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
        last_error: Optional[Exception] = None
        for prog_id in self._autocad_prog_id_candidates():
            try:
                application = win32com.client.GetActiveObject(prog_id)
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
            self.doc = None
            if self._retry_com_call(lambda: self.acad.Documents.Count) > 0:
                self.doc = self._retry_com_call(lambda: self.acad.ActiveDocument)
            self.last_com_error = None
            logger.info("已连接到 AutoCAD")
            return True
        except Exception as exc:
            self.last_com_error = classify_com_error(exc)
            self.acad = None
            self.doc = None
            logger.error(
                "连接AutoCAD失败 category=%s hresult=%s error=%s",
                self.last_com_error["category"], self.last_com_error["hresult"], exc,
            )
            return False

    def _ensure_connected(self):
        """Lazy-connect if not already connected."""
        if self.acad is None:
            self.connect()
        if self.acad is not None:
            try:
                self.doc = (self._retry_com_call(lambda: self.acad.ActiveDocument)
                            if self._retry_com_call(lambda: self.acad.Documents.Count) > 0 else None)
            except Exception as exc:
                if classify_com_error(exc)["retryable"]:
                    raise
                self.acad = None
                self.doc = None
                self.connect()

    def _refresh_active_document(self) -> None:
        """Prefer the connected session. Rebinding through the ROT while closing can be rejected."""
        self.doc = None
        if self.acad is not None:
            try:
                count = self._retry_com_call(lambda: self.acad.Documents.Count)
                if count:
                    self.doc = self._retry_com_call(lambda: self.acad.ActiveDocument)
                return
            except Exception as exc:
                if classify_com_error(exc)["retryable"]:
                    raise
        self.acad = self._get_active_autocad()
        if self.acad.Documents.Count > 0:
            self.doc = self.acad.ActiveDocument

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
            for attr in ("QNewTemplateFile", "DefaultTemplateFile", "TemplateDwgPath"):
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

    def _created_document_result(self,
                                 doc: Any,
                                 template_used: Optional[str],
                                 attempts: List[Dict[str, str]]) -> Dict[str, Any]:
        self.doc = doc
        self._wait_quiescent(timeout=4.0)
        try:
            self._refresh_active_document()
            name = self.doc.Name
        except Exception:
            try:
                self.doc = self.acad.ActiveDocument
                name = self.doc.Name
            except Exception:
                name = ""
        result: Dict[str, Any] = {
            "success": True,
            "message": "Created new drawing",
            "name": name,
        }
        if template_used:
            result["template"] = template_used
        if attempts:
            result["fallback_attempts"] = attempts
        return result

    def _set_file_dialog_vars(self, value: int = 0) -> Dict[str, Any]:
        old_vars = {}
        if self.doc is None:
            try:
                self.doc = self.acad.ActiveDocument
            except Exception:
                return old_vars
        for name in ("FILEDIA", "CMDDIA"):
            try:
                old_vars[name] = self.doc.GetVariable(name)
                self.doc.SetVariable(name, value)
            except Exception:
                pass
        return old_vars

    def _restore_vars(self, values: Dict[str, Any]) -> None:
        if self.doc is None:
            return
        for name, value in values.items():
            try:
                self.doc.SetVariable(name, value)
            except Exception:
                pass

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
        shutil.copyfile(template_path, dwg_path)
        old_vars = self._set_file_dialog_vars(0)
        try:
            self._prepare_application_for_file_operation()
            self._wait_quiescent(timeout=2.0)
            doc = self.acad.Documents.Open(dwg_path)
            result = self._created_document_result(doc, template_path, [])
            result["message"] = "Created new drawing from copied template"
            result["fallback_method"] = "open_copied_template"
            result["path"] = dwg_path
            return result
        finally:
            self._restore_vars(old_vars)

    def _create_drawing_with_qnew(self) -> Dict[str, Any]:
        """Last-resort new drawing path for AutoCAD profiles where Documents.Add fails."""
        if self.doc is None:
            try:
                self.doc = self.acad.ActiveDocument
            except Exception as exc:
                raise RuntimeError(f"No active document for QNEW fallback: {exc}") from exc
        before_count = int(com_get(self.acad.Documents, "Count", 0) or 0)
        before_name = str(com_get(self.doc, "Name", "") or "")
        before_full_name = str(com_get(self.doc, "FullName", "") or "")
        old_vars = {}
        for name, value in {"FILEDIA": 0, "CMDDIA": 0}.items():
            try:
                old_vars[name] = self.doc.GetVariable(name)
                self.doc.SetVariable(name, value)
            except Exception:
                pass
        try:
            self.doc.SendCommand("_.QNEW\n")
            self._wait_quiescent(timeout=8.0)
            self.doc = self.acad.ActiveDocument
            after_count = int(com_get(self.acad.Documents, "Count", 0) or 0)
            after_name = str(com_get(self.doc, "Name", "") or "")
            after_full_name = str(com_get(self.doc, "FullName", "") or "")
            if (
                after_count > before_count
                or after_name != before_name
                or after_full_name != before_full_name
            ):
                result = self._created_document_result(self.doc, None, [])
                result["message"] = "Created new drawing with QNEW fallback"
                result["fallback_method"] = "qnew_command"
                return result
            raise RuntimeError("QNEW command completed without activating a new document")
        finally:
            for name, value in old_vars.items():
                try:
                    self.doc.SetVariable(name, value)
                except Exception:
                    pass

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

        old_vars = self._set_file_dialog_vars(0)
        try:
            for candidate in candidates:
                label = "<default>" if candidate is None else (candidate or "<empty-template>")
                try:
                    self._prepare_application_for_file_operation()
                    self._wait_quiescent(timeout=2.0)
                    if candidate is not None:
                        doc = self.acad.Documents.Add(candidate)
                    else:
                        doc = self.acad.Documents.Add()
                    return self._created_document_result(
                        doc,
                        candidate,
                        [attempt for attempt in attempts if attempt.get("error")],
                    )
                except Exception as e:
                    attempts.append({"template": label, "error": str(e)})
        finally:
            self._restore_vars(old_vars)

        for candidate in [path for path in candidates if path]:
            try:
                self._wait_quiescent(timeout=2.0)
                result = self._open_copied_template_drawing(candidate)
                if attempts:
                    result["fallback_attempts"] = [attempt for attempt in attempts if attempt.get("error")]
                return result
            except Exception as e:
                attempts.append({
                    "template": str(candidate),
                    "method": "open_copied_template",
                    "error": str(e),
                })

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
                    active.ModelSpace.Count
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
        try:
            old_vars = self._set_file_dialog_vars(0)
            self._prepare_application_for_file_operation()
            if password:
                self.acad.Documents.Open(filepath, False, password)
            else:
                self.acad.Documents.Open(filepath)
            name = self._confirm_open_document(filepath)
            return {"success": True, "message": f"已打开: {filepath}", "name": name}
        except Exception as e:
            return {"success": False, "message": f"打开失败: {e}"}
        finally:
            try:
                self._restore_vars(old_vars)
            except Exception:
                pass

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
        old_vars: Dict[str, Any] = {}
        phase = "prepare_new_document"
        try:
            # AutoCAD can return a transient dispatch proxy from Documents.Add.
            # Reacquire the active document on this same COM apartment thread.
            self._refresh_active_document()
            document = self.doc
            if created.get("name") and document.Name != created["name"]:
                return {"success": False, "message": "Active drawing changed before DXF import; no import attempted."}
            if int(document.ModelSpace.Count) != 0:
                return {"success": False, "message": "The new template contains model-space entities; DXF import was not attempted."}
            old_vars = self._set_file_dialog_vars(0)
            self._prepare_application_for_file_operation()
            phase = "native_import"
            document.Import(source, to_variant_point(0.0, 0.0, 0.0), 1.0)
            phase = "read_import_result"
            self.doc = document
            return {"success": True, "message": "Imported DXF into a separate unsaved drawing; rescan before editing.",
                    "source_path": source, "name": document.Name,
                    "entity_count": int(document.ModelSpace.Count)}
        except Exception as exc:
            return {"success": False, "message": f"DXF import failed: {exc}",
                    "source_path": source, "phase": phase,
                    "warning": "The new document may contain partial import data. Inspect it before reuse; no drawing was saved or closed."}
        finally:
            try:
                self._restore_vars(old_vars)
            except Exception:
                logger.debug("Could not restore DXF import dialog variables", exc_info=True)

    def _save_drawing_with_retries(self, filepath: Optional[str] = None) -> Dict[str, Any]:
        # A retry must never follow a newly activated DWG.
        document = self.doc
        old_vars: Dict[str, Any] = {}
        attempts: List[str] = []
        target = os.path.abspath(os.fspath(filepath)) if filepath else None
        try:
            if target:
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
                    break
                except Exception as e:
                    attempts.append(str(e))
                    self.last_com_error = classify_com_error(e)
                    if attempt >= 1 or not self.last_com_error["retryable"]:
                        raise
                    time.sleep(0.5)
            # No exception after Save/SaveAs returns can trigger another write.
            self._wait_quiescent(timeout=5.0)
            name = com_get(document, "Name", os.path.basename(target) if target else "")
            result = {"success": True, "message": f"Saved: {name}", "name": name}
            if target:
                result["path"] = target
            if attempts:
                result["retry_attempts"] = attempts
            return result
        except Exception as e:
            return {
                "success": False,
                "message": f"Save failed: {e}",
                "attempts": attempts,
                "com_error": classify_com_error(e),
            }
        finally:
            try:
                self._restore_vars(old_vars)
            except Exception:
                pass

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
                       required_text: Optional[List[str]] = None) -> Dict[str, Any]:
        format_type = format_type.upper()
        valid = {"DWG", "DXF", "PDF", "DWF", "DGN", "FBX", "IGS", "SAT", "STL", "WMF", "BMP"}
        if format_type not in valid:
            return {"success": False, "message": f"不支持格式: {format_type}。支持: {valid}"}
        validation: Optional[Dict[str, Any]] = None
        try:
            if format_type == "BMP":
                raise RuntimeError("BMP export through AutoCAD COM can block in this environment; use WMF instead.")
            if format_type == "DWG":
                self.doc.SaveAs(filepath)
            elif format_type == "DXF":
                self._export_with_selection_set(filepath, "DXF")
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
                )
            elif format_type == "DWF":
                self._export_dwf(filepath)
            else:
                self._export_with_selection_set(filepath, format_type)
            result = {"success": True, "message": f"已导出为 {format_type}: {filepath}"}
            if validation is not None:
                result["validation"] = validation
            return result
        except PDFExportValidationError as exc:
            return {
                "success": False,
                "message": f"导出失败: {exc}",
                "validation": exc.report,
            }
        except Exception as e:
            return {"success": False, "message": f"导出失败: {e}"}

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
        try:
            ratio = layout.GetCustomScale()
            if ratio is not None and len(ratio) >= 2:
                previous["CustomScaleRatio"] = (float(ratio[0]), float(ratio[1]))
        except Exception:
            pass
        try:
            window = layout.GetWindowToPlot()
            previous["PlotWindow"] = [
                float(window[0][0]), float(window[0][1]),
                float(window[1][0]), float(window[1][1]),
            ]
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
    def _restore_pdf_layout(layout, previous: Dict[str, Any]) -> None:
        for name, value in previous.items():
            try:
                if name == "CustomScaleRatio":
                    layout.SetCustomScale(float(value[0]), float(value[1]))
                elif name == "PlotWindow":
                    layout.SetWindowToPlot(
                        to_variant_array(value[:2]), to_variant_array(value[2:]),
                    )
                else:
                    setattr(layout, name, value)
            except Exception:
                pass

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

    def _export_pdf(self, filepath: str, *, paper_size: str = "",
                    fit_to_extents: bool = False,
                    center_plot: bool = False,
                    landscape: Optional[bool] = None,
                    plot_window: Optional[List[float]] = None,
                    custom_scale: Optional[float] = None,
                    required_text: Optional[List[str]] = None) -> Dict[str, Any]:
        self._ensure_export_parent(filepath)
        plotters = [
            "DWG To PDF.pc3",
            "AutoCAD PDF (General Documentation).pc3",
            "AutoCAD PDF (High Quality Print).pc3",
        ]
        layout = getattr(self.doc, "ActiveLayout", None)
        previous_config = None
        has_previous_config = False
        previous_layout: Dict[str, Any] = {}
        if layout is not None:
            try:
                previous_config = layout.ConfigName
                has_previous_config = True
            except Exception:
                pass
            previous_layout = self._capture_pdf_layout(layout)

        old_vars = {}
        for name, value in {"BACKGROUNDPLOT": 0, "FILEDIA": 0, "CMDDIA": 0}.items():
            try:
                old_vars[name] = self.doc.GetVariable(name)
                self.doc.SetVariable(name, value)
            except Exception:
                pass

        last_error = None
        try:
            for plotter in plotters:
                for mode in ("plotter_arg", "active_layout"):
                    try:
                        if layout is not None:
                            layout.ConfigName = plotter
                            layout.RefreshPlotDeviceInfo()
                            self._configure_pdf_layout(
                                layout,
                                paper_size=paper_size,
                                fit_to_extents=fit_to_extents,
                                center_plot=center_plot,
                                landscape=landscape,
                                plot_window=plot_window,
                                custom_scale=custom_scale,
                            )
                        try:
                            if os.path.exists(filepath):
                                os.remove(filepath)
                        except Exception:
                            pass
                        if mode == "plotter_arg":
                            ok = self.doc.Plot.PlotToFile(filepath, plotter)
                        else:
                            ok = self.doc.Plot.PlotToFile(filepath)
                        if ok is False:
                            raise RuntimeError(f"PlotToFile returned False for {plotter} ({mode})")
                        self._wait_for_export_file(filepath, "PDF")
                        self._wait_quiescent(timeout=5.0)
                        exported_path = next(
                            candidate
                            for candidate in self._export_file_candidates(filepath, "PDF")
                            if os.path.exists(candidate) and os.path.getsize(candidate) > 0
                        )
                        validation = validate_pdf_export(
                            exported_path,
                            paper_size=paper_size,
                            landscape=landscape,
                            required_text=required_text,
                        )
                        validation["plot_configuration"] = self._pdf_layout_readback(layout)
                        if not validation.get("ok"):
                            raise PDFExportValidationError(validation)
                        return validation
                    except PDFExportValidationError:
                        raise
                    except Exception as e:
                        last_error = e
            raise RuntimeError(last_error or "no PDF plotter available")
        finally:
            for name, value in old_vars.items():
                try:
                    self.doc.SetVariable(name, value)
                except Exception:
                    pass
            if layout is not None and has_previous_config:
                try:
                    layout.ConfigName = previous_config
                    layout.RefreshPlotDeviceInfo()
                except Exception:
                    pass
            if layout is not None and previous_layout:
                self._restore_pdf_layout(layout, previous_layout)

    def _export_dwf(self, filepath: str) -> None:
        plotters = [
            "DWF6 ePlot.pc3",
            "DWFx ePlot (XPS Compatible).pc3",
        ]
        root, ext = os.path.splitext(filepath)
        if ext.lower() in {".dwf", ".dwfx"}:
            candidates = [filepath]
        else:
            candidates = [filepath + ".dwf", filepath]

        layout = getattr(self.doc, "ActiveLayout", None)
        previous_config = None
        has_previous_config = False
        if layout is not None:
            try:
                previous_config = layout.ConfigName
                has_previous_config = True
            except Exception:
                pass

        old_vars = {}
        for name, value in {"BACKGROUNDPLOT": 0, "FILEDIA": 0, "CMDDIA": 0}.items():
            try:
                old_vars[name] = self.doc.GetVariable(name)
                self.doc.SetVariable(name, value)
            except Exception:
                pass

        last_error = None
        try:
            for path in dict.fromkeys(candidates):
                for plotter in plotters:
                    try:
                        if layout is not None:
                            try:
                                layout.ConfigName = plotter
                                layout.RefreshPlotDeviceInfo()
                            except Exception:
                                pass
                        try:
                            if os.path.exists(path):
                                os.remove(path)
                        except Exception:
                            pass
                        for attempt in range(5):
                            try:
                                ok = self.doc.Plot.PlotToFile(path)
                                break
                            except Exception as e:
                                if attempt == 4:
                                    raise e
                                time.sleep(1.0 * (attempt + 1))
                        else:
                            ok = self.doc.Plot.PlotToFile(path, plotter)
                        if ok is False:
                            raise RuntimeError(f"PlotToFile returned False for {plotter}")
                        for _ in range(3):
                            if os.path.exists(path) and os.path.getsize(path) > 0:
                                return
                            time.sleep(0.2)
                        return
                    except Exception as e:
                        last_error = e
            raise RuntimeError(last_error or "no DWF plotter available")
        finally:
            for name, value in old_vars.items():
                try:
                    self.doc.SetVariable(name, value)
                except Exception:
                    pass
            if layout is not None and has_previous_config:
                try:
                    layout.ConfigName = previous_config
                except Exception:
                    pass

    def _export_with_selection_set(self, filepath: str, format_type: str) -> None:
        export_path = self._strip_export_extension(filepath, format_type)
        self._ensure_export_parent(filepath)
        ss_name = "MCP_EXPORT_EMPTY_SS"
        selection_set = None
        try:
            try:
                self.doc.SelectionSets.Item(ss_name).Delete()
            except Exception:
                pass
            selection_set = self.doc.SelectionSets.Add(ss_name)
            if format_type in {"WMF", "BMP"} and self.doc.ModelSpace.Count > 0:
                # Newly imported entities may not yet have display graphics.
                # Export can otherwise succeed with an empty metafile.
                self.doc.Regen(1)
                items = [
                    self.doc.ModelSpace.Item(index)
                    for index in range(self.doc.ModelSpace.Count)
                ]
                selection_set.AddItems(win32com.client.VARIANT(
                    pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, items
                ))
            self.doc.Export(export_path, format_type, selection_set)
            self._wait_for_export_file(filepath, format_type)
        finally:
            if selection_set is not None:
                try:
                    selection_set.Delete()
                except Exception:
                    pass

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
                if os.path.exists(candidate) and os.path.getsize(candidate) > 0:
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
        documents: List[Dict[str, Any]] = []
        try:
            active = self.acad.ActiveDocument if self.acad.Documents.Count else None
            for index in range(int(self.acad.Documents.Count)):
                doc = self.acad.Documents.Item(index)
                full_name = str(com_get(doc, "FullName", "") or "")
                documents.append({
                    "document_index": index,
                    "name": str(com_get(doc, "Name", "") or ""),
                    "full_name": self._normalized_document_path(full_name),
                    "read_only": bool(com_get(doc, "ReadOnly", False)),
                    "saved": bool(com_get(doc, "Saved", False)),
                    "active": doc == active,
                })
            return {"success": True, "documents": documents, "count": len(documents)}
        except Exception as exc:
            self.last_com_error = classify_com_error(exc)
            return {
                "success": False,
                "message": f"Document enumeration failed: {exc}",
                "com_error": self.last_com_error,
                "documents": documents,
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
            and not result["dwl_files"] and listed.get("success")
        )
        return result

    def close_drawing(self, save: bool = False,
                      filepath: Optional[str] = None) -> Dict[str, Any]:
        """Close the active document or exactly one document selected by full path."""
        self._ensure_connected()
        if self.acad is None or int(com_get(self.acad.Documents, "Count", 0) or 0) == 0:
            return {"success": False, "message": "No drawing is open.", "error_code": "no_open_document"}
        target = self.acad.ActiveDocument
        if filepath:
            normalized = self._normalized_document_path(filepath)
            target = None
            for index in range(int(self.acad.Documents.Count)):
                candidate = self.acad.Documents.Item(index)
                if self._normalized_document_path(com_get(candidate, "FullName", "")) == normalized:
                    target = candidate
                    break
            if target is None:
                return {
                    "success": False,
                    "message": f"No open document matches full path: {normalized}",
                    "error_code": "document_path_not_open",
                    "documents": self.list_open_documents().get("documents", []),
                }
        closed_info = {
            "name": str(com_get(target, "Name", "") or ""),
            "full_name": self._normalized_document_path(com_get(target, "FullName", "")),
            "read_only": bool(com_get(target, "ReadOnly", False)),
        }
        if save and closed_info["read_only"]:
            return {
                "success": False,
                "message": "Read-only document was not saved or closed; close it with save=False.",
                "error_code": "read_only_document",
                "document": closed_info,
            }
        try:
            target.Close(bool(save))
        except Exception as exc:
            self.last_com_error = classify_com_error(exc)
            return {
                "success": False,
                "message": f"关闭失败: {exc}",
                "com_error": self.last_com_error,
                "document": closed_info,
            }

        # Close has already succeeded. A transient COM failure while selecting
        # the next active document must not reverse that fact in the result.
        post_close_error: Optional[Dict[str, Any]] = None
        remaining: List[Dict[str, Any]] = []
        try:
            self._refresh_active_document()
            if self.acad is not None and self.acad.Documents.Count:
                self.doc = self.acad.ActiveDocument
            else:
                self.doc = None
            listed = self.list_open_documents()
            if not listed.get("success"):
                raise RuntimeError(listed.get("message", "document enumeration failed"))
            remaining = listed.get("documents", [])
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
            result["warnings"] = [
                "Close completed, but post-close document refresh/enumeration failed."
            ]
            result["post_close_com_error"] = post_close_error
        return result

    # ── Document Information ─────────────────────────────────

    @require_document
    def get_document_info(self) -> Dict[str, Any]:
        try:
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
                "units": self.doc.GetVariable("INSUNITS") if hasattr(self.doc, 'GetVariable') else -1,
                "limits": self._get_limits(),
                "active_layer": self.doc.ActiveLayer.Name,
                "active_text_style": self.doc.ActiveTextStyle.Name,
                "active_dim_style": self.doc.ActiveDimStyle.Name,
            }
        except Exception as e:
            return {"error": str(e)}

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
        try:
            self.doc.SetVariable(name, value)
            return {"success": True, "message": f"已设置 {name} = {value}"}
        except Exception as e:
            return {"success": False, "message": f"设置变量失败: {e}"}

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
        if pline is not None:
            self._record_write()
        pline.Closed = closed
        return pline

    @document_write
    def add_polyline_3d(self, points: List[float], closed: bool = False) -> Any:
        """points: [x1,y1,z1, x2,y2,z2, ...] (flat list of triplets)"""
        pt_array = to_variant_array(points)
        pline = self.doc.ModelSpace.Add3DPoly(pt_array)
        if pline is not None:
            self._record_write()
        pline.Closed = closed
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
        try:
            pline.SetBulge(index, float(bulge))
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
        try:
            pline.SetWidth(seg_index, float(start_width), float(end_width))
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
        try:
            pt = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8,
                                         [float(x), float(y)])
            pline.AddVertex(index, pt)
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
        try:
            if width is None:
                return {"success": True, "handle": handle,
                        "constant_width": pline.ConstantWidth}
            pline.ConstantWidth = float(width)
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
            coords = list(com_get(pline, "Coordinates", []))
            step = 3 if com_get(pline, "ObjectName", "") == "AcDb3dPolyline" else 2
            nv = len(coords) // step
            return {"success": True, "handle": handle, "vertices": nv}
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
            try:
                pt = pline.GetPointAtParam(float(param))
                return {"success": True, "point": [pt[0], pt[1], pt[2]]}
            except Exception:
                coords = list(com_get(pline, "Coordinates", []))
                step = 3 if com_get(pline, "ObjectName", "") == "AcDb3dPolyline" else 2
                index = max(0, min(int(float(param)), (len(coords) // step) - 1))
                start = index * step
                z = coords[start + 2] if step == 3 else 0.0
                return {"success": True, "point": [coords[start], coords[start + 1], z]}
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
            try:
                seg_type = pline.GetSegmentType(int(index))
                types = {0: "line", 1: "arc"}
                seg_name = types.get(seg_type, f"unknown({seg_type})")
            except Exception:
                bulge = 0.0
                try:
                    bulge = float(pline.GetBulge(int(index)))
                except Exception:
                    pass
                seg_name = "arc" if abs(bulge) > 1e-12 else "line"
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

    @document_write
    def add_spline(self, points: List[Tuple[float, float, float]],
                   start_tangent: Optional[Tuple[float,float,float]] = None,
                   end_tangent: Optional[Tuple[float,float,float]] = None) -> Any:
        # Flatten points into [x1,y1,z1, x2,y2,z2, ...]
        flat = []
        for p in points:
            flat.extend([float(p[0]), float(p[1]), float(p[2]) if len(p)>2 else 0.0])
        pts_array = to_variant_array(flat)
        st = to_variant_point(*start_tangent) if start_tangent else None
        et = to_variant_point(*end_tangent) if end_tangent else None
        if st and et:
            return self.doc.ModelSpace.AddSpline(pts_array, st, et)
        else:
            return self.doc.ModelSpace.AddSpline(pts_array,
                to_variant_point(0,0,0), to_variant_point(0,0,0))

    @document_write
    def add_point(self, x: float, y: float, z: float = 0.0) -> Any:
        pt = to_variant_point(x, y, z)
        return self.doc.ModelSpace.AddPoint(pt)

    @document_write
    def add_ray(self, origin: Tuple[float,float,float],
                direction: Tuple[float,float,float]) -> Any:
        o = to_variant_point(*origin)
        d = to_variant_point(*direction)
        return self.doc.ModelSpace.AddRay(o, d)

    @document_write
    def add_xline(self, pt1: Tuple[float,float,float],
                  pt2: Tuple[float,float,float]) -> Any:
        p1 = to_variant_point(*pt1)
        p2 = to_variant_point(*pt2)
        return self.doc.ModelSpace.AddXline(p1, p2)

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

    @document_write
    def add_text(self, text: str, x: float, y: float, height: float = 2.5,
                 rotation_deg: float = 0.0, z: float = 0.0) -> Any:
        pt = to_variant_point(x, y, z)
        txt = self.doc.ModelSpace.AddText(text, pt, height)
        if txt is not None:
            self._record_write()
        if rotation_deg != 0:
            txt.Rotation = rotation_deg * math.pi / 180.0
        return txt

    @document_write
    def add_mtext(self, text: str, x: float, y: float, width: float = 0.0,
                  height: float = 2.5, rotation_deg: float = 0.0) -> Any:
        pt = to_variant_point(x, y, 0)
        mtext = self.doc.ModelSpace.AddMText(pt, width, text)
        if mtext is not None:
            self._record_write()
        if height != 2.5:
            mtext.Height = height
        if rotation_deg != 0:
            mtext.Rotation = rotation_deg * math.pi / 180.0
        return mtext

    @document_write
    def add_leader(self, points: List[Tuple[float,float,float]],
                   annotation: Optional[str] = None,
                   arrowhead_type: int = 0) -> Any:
        """Add a leader line. points: list of (x,y,z) tuples."""
        flat = []
        for p in points:
            flat.extend([float(p[0]), float(p[1]), float(p[2]) if len(p)>2 else 0.0])
        pts_array = to_variant_array(flat)
        leader = self.doc.ModelSpace.AddLeader(pts_array, None, arrowhead_type)
        if annotation:
            leader.Annotation = annotation
        return leader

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
                direction_map = {"left_to_right": 0, "right_to_left": 1, "ltr": 0, "rtl": 1}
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
                  col_width: float = 5.0) -> Any:
        pt = to_variant_point(*insert_point)
        table = self.doc.ModelSpace.AddTable(pt, rows, cols, row_height, col_width)
        return table

    @staticmethod
    def _boxes_overlap(first: Optional[List[float]], second: Optional[List[float]]) -> bool:
        if not first or not second:
            return False
        return not (
            first[2] <= second[0] or second[2] <= first[0]
            or first[3] <= second[1] or second[3] <= first[1]
        )

    def _table_layout(self, table, handle: str,
                      check_collisions: bool = True) -> Dict[str, Any]:
        warnings: List[str] = []
        row_heights: List[Optional[float]] = []
        column_widths: List[Optional[float]] = []
        try:
            for row in range(int(com_get(table, "Rows", 0) or 0)):
                try:
                    row_heights.append(float(table.GetRowHeight(row)))
                except Exception:
                    row_heights.append(None)
            for column in range(int(com_get(table, "Columns", 0) or 0)):
                try:
                    column_widths.append(float(table.GetColumnWidth(column)))
                except Exception:
                    column_widths.append(None)
        except Exception as exc:
            warnings.append(f"Table dimensions could not be fully read: {exc}")
        bbox = self._scan_bbox(table)
        collisions: List[Dict[str, Any]] = []
        if check_collisions and bbox:
            try:
                model_space = self.doc.ModelSpace
                for index in range(int(com_get(model_space, "Count", 0) or 0)):
                    try:
                        entity = model_space.Item(index)
                        entity_handle = str(com_get(entity, "Handle", "") or "")
                        object_name = str(com_get(entity, "ObjectName", "") or "")
                        if entity_handle == str(handle) or object_name not in {
                            "AcDbText", "AcDbMText", "AcDbTable", "AcDbBlockReference"
                        }:
                            continue
                        other_bbox = self._scan_bbox(entity)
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
            "layout_warnings": warnings,
        }

    def _set_auto_row_height(self, table, enabled: bool) -> bool:
        for property_name in ("AutoRowHeight", "AutomaticRowHeight"):
            if com_set(table, property_name, bool(enabled)):
                return True
        return False

    @staticmethod
    def _set_table_cell_margins(table, horizontal: Optional[float],
                                vertical: Optional[float]) -> None:
        for row in range(int(com_get(table, "Rows", 0) or 0)):
            for col in range(int(com_get(table, "Columns", 0) or 0)):
                if horizontal is not None:
                    for margin in (0, 1):
                        table.SetMargin(row, col, margin, float(horizontal))
                if vertical is not None:
                    for margin in (2, 3):
                        table.SetMargin(row, col, margin, float(vertical))

    @require_document
    def get_table_layout(self, handle: str,
                         check_collisions: bool = True) -> Dict[str, Any]:
        try:
            table = self.doc.HandleToObject(handle)
            return {
                "success": True,
                "handle": str(handle),
                **self._table_layout(table, handle, check_collisions=check_collisions),
            }
        except Exception as exc:
            return {"success": False, "message": f"Failed to read table {handle}: {exc}"}

    @document_write
    def edit_table_cell(self, handle: str, row: int, col: int, text: str,
                        auto_row_height: Optional[bool] = None,
                        minimum_row_height: Optional[float] = None,
                        check_collisions: bool = True) -> Dict[str, Any]:
        try:
            table = self.doc.HandleToObject(handle)
            previous_height = float(table.GetRowHeight(row))
            table.SetCellValue(int(row), int(col), str(text))
            try:
                table.Update()
            except Exception:
                pass
            auto_supported = True
            if auto_row_height is not None:
                auto_supported = self._set_auto_row_height(table, auto_row_height)
                if not auto_row_height:
                    target_height = max(previous_height, float(minimum_row_height or previous_height))
                    table.SetRowHeight(int(row), target_height)
                    try:
                        table.Update()
                    except Exception:
                        pass
            layout = self._table_layout(table, handle, check_collisions=check_collisions)
            return {
                "success": True,
                "message": f"Edited table cell [{row},{col}]",
                "handle": str(handle),
                "auto_row_height_supported": auto_supported,
                **layout,
            }
        except Exception as exc:
            return {"success": False, "message": f"Failed to edit table {handle}: {exc}"}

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
        """Format content first, enforce heights last, then return real layout."""
        try:
            table = self.doc.HandleToObject(handle)
            widths = list(column_widths or [])
            heights = list(row_heights or [])
            if any(float(value) <= 0 for value in widths + heights):
                raise ValueError("Table column widths and row heights must be positive.")
            if minimum_row_height is not None and float(minimum_row_height) <= 0:
                raise ValueError("minimum_row_height must be positive.")
            auto_supported = True
            if auto_row_height is not None:
                auto_supported = self._set_auto_row_height(table, auto_row_height)
            for index, value in enumerate(widths):
                table.SetColumnWidth(index, float(value))
            # AutoCAD AcRowType: title=1, header=2, data=4.
            for row_type, value in (
                (1, title_text_height),
                (2, header_text_height),
                (4, data_text_height),
            ):
                if value is not None:
                    if float(value) <= 0:
                        raise ValueError("Table text heights must be positive.")
                    table.SetTextHeight(row_type, float(value))
            if cell_margin_horizontal is not None or cell_margin_vertical is not None:
                self._set_table_cell_margins(
                    table, cell_margin_horizontal, cell_margin_vertical
                )
            try:
                table.Update()
            except Exception:
                pass
            if minimum_row_height is not None:
                for row in range(int(com_get(table, "Rows", 0) or 0)):
                    actual = float(table.GetRowHeight(row))
                    if actual < float(minimum_row_height):
                        table.SetRowHeight(row, float(minimum_row_height))
            effective_heights = [
                max(float(value), float(minimum_row_height))
                if minimum_row_height is not None else float(value)
                for value in heights
            ]
            for index, value in enumerate(effective_heights):
                table.SetRowHeight(index, value)
            try:
                table.Update()
            except Exception:
                pass
            layout = self._table_layout(table, handle, check_collisions=check_collisions)
            actual_heights = layout["actual_row_heights"]
            matches: Optional[bool] = None
            if heights:
                matches = all(
                    index < len(actual_heights) and actual_heights[index] is not None
                    and math.isclose(float(actual_heights[index]), float(requested), rel_tol=0.0, abs_tol=1e-6)
                    for index, requested in enumerate(heights)
                )
            success = matches is not False or auto_row_height is not False
            message = f"Formatted table {handle}"
            if not success:
                message += ": requested row heights were not preserved"
            return {
                "success": success,
                "message": message,
                "handle": str(handle),
                "column_widths": widths,
                "row_heights": heights,
                "effective_row_heights": effective_heights,
                "row_height_matches": matches,
                "auto_row_height_supported": auto_supported,
                **layout,
            }
        except Exception as exc:
            return {
                "success": False,
                "message": f"Failed to format table {handle}: {exc}",
            }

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

    @document_write
    def add_hatch(self, pattern_type: int = 0, pattern_name: str = "ANSI31",
                  associativity: bool = True) -> Any:
        hatch = self.doc.ModelSpace.AddHatch(pattern_type, pattern_name, associativity)
        return hatch

    @document_write
    def hatch_boundary(self, hatch_obj, outer_loop: List[Any]) -> Any:
        """Append outer loop and evaluate hatch."""
        # Convert COM entity references
        outer = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH,
                                        [ent for ent in outer_loop])
        hatch_obj.AppendOuterLoop(outer)
        self._record_write()
        hatch_obj.Evaluate()
        return hatch_obj

    @document_write
    def hatch_append_inner_loop(self, handle: str,
                                  inner_handles: List[str]) -> Dict[str, Any]:
        """Append inner (island) loop to an existing hatch."""
        hatch = self._get_entity(handle)
        if hatch is None or hatch.ObjectName != "AcDbHatch":
            return {"success": False, "message": f"未找到填充对象: {handle}"}
        try:
            entities = [self._get_entity(h) for h in inner_handles]
            if not entities or any(entity is None for entity in entities):
                return {"success": False, "message": "无法找到所有边界实体"}
            inner = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, entities)
            hatch.AppendInnerLoop(inner)
            self._record_write()
            hatch.Evaluate()
            return {"success": True,
                    "message": f"已添加 {len(entities)} 个内部环（孤岛）",
                    "handle": handle}
        except Exception as e:
            return {"success": False, "message": f"添加内部环失败: {e}"}

    @document_write
    def hatch_set_properties(self, handle: str,
                               pattern_scale: Optional[float] = None,
                               pattern_angle: Optional[float] = None,
                               pattern_double: Optional[bool] = None,
                               hatch_style: Optional[int] = None) -> Dict[str, Any]:
        """Set common hatch properties.
        hatch_style: 0=Normal, 1=Outer, 2=Ignore."""
        hatch = self._get_entity(handle)
        if hatch is None or hatch.ObjectName != "AcDbHatch":
            return {"success": False, "message": f"未找到填充对象: {handle}"}
        changed = {}
        try:
            if pattern_scale is not None:
                hatch.PatternScale = float(pattern_scale)
                changed["pattern_scale"] = float(pattern_scale)
            if pattern_angle is not None:
                rad = float(pattern_angle) * math.pi / 180.0
                hatch.PatternAngle = rad
                changed["pattern_angle"] = pattern_angle
            if pattern_double is not None:
                hatch.PatternDouble = bool(pattern_double)
                changed["pattern_double"] = bool(pattern_double)
            if hatch_style is not None:
                hatch.HatchStyle = int(hatch_style)
                changed["hatch_style"] = int(hatch_style)
            hatch.Evaluate()
            return {"success": True, "message": "已更新填充属性", "changed": changed}
        except Exception as e:
            return {"success": False, "message": f"设置填充属性失败: {e}"}

    @require_document
    def hatch_get_properties(self, handle: str) -> Dict[str, Any]:
        """Get all readable hatch properties."""
        hatch = self._get_entity(handle)
        if hatch is None or hatch.ObjectName != "AcDbHatch":
            return {"success": False, "message": f"未找到填充对象: {handle}"}
        try:
            return {"success": True, "handle": handle,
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
            # Set to gradient pattern
            hatch.SetPattern(1, "SOLID")
            hatch.SetGradient(gradient_type, color1, color2)
            hatch.Evaluate()
            return {"success": True,
                    "message": f"已设置渐变填充 ({gradient_type})",
                    "handle": handle}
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
            if ent:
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

    def _get_3dsolid(self, handle: str) -> Optional[Any]:
        """Get an entity and verify it's a 3D solid or region."""
        ent = self._get_entity(handle)
        if ent is None:
            return None
        obj_name = ent.ObjectName
        if obj_name not in ("AcDb3dSolid", "AcDbRegion"):
            logger.warning(f"Entity {handle} is {obj_name}, not a 3D solid/region")
        return ent

    @document_write
    def solid_boolean(self, target_handle: str, tool_handle: str,
                       operation: int) -> Dict[str, Any]:
        """Boolean operation: 0=Union, 1=Intersect, 2=Subtract.
        Modifies target in-place."""
        target = self._get_3dsolid(target_handle)
        tool = self._get_3dsolid(tool_handle)
        if target is None or tool is None:
            return {"success": False, "message": "Solid not found"}
        try:
            target.Boolean(operation, tool)
            op_names = {0: "并集", 1: "交集", 2: "差集"}
            return {"success": True,
                    "message": f"已执行{op_names.get(operation, '布尔')}运算",
                    "target": target_handle, "tool": tool_handle}
        except Exception as e:
            return {"success": False, "message": f"布尔运算失败: {e}"}

    @require_document
    def solid_check_interference(self, handle1: str, handle2: str,
                                  create_solid: bool = True) -> Dict[str, Any]:
        """Check interference between two solids. Optionally create interference solid."""
        s1 = self._get_3dsolid(handle1)
        s2 = self._get_3dsolid(handle2)
        if s1 is None or s2 is None:
            return {"success": False, "message": "Solid not found"}
        try:
            result = s1.CheckInterference(s2, create_solid)
            interferes = bool(result)
            response = {"success": True, "interferes": interferes}
            if interferes and create_solid and hasattr(result, 'Handle'):
                response["interference_solid_handle"] = result.Handle
            return response
        except Exception as e:
            return {"success": False, "message": f"干涉检查失败: {e}"}

    @require_document
    def solid_slice(self, handle: str, p1: List[float], p2: List[float],
                     p3: List[float], negative_side_only: bool = False) -> Dict[str, Any]:
        """Slice a 3D solid with a plane defined by 3 points."""
        solid = self._get_3dsolid(handle)
        if solid is None:
            return {"success": False, "message": "Solid not found"}
        try:
            result = solid.SliceSolid(
                to_variant_point(*p1), to_variant_point(*p2),
                to_variant_point(*p3), negative_side_only)
            return {"success": True,
                    "message": f"已剖切实体 {handle}",
                    "result_handle": result.Handle if hasattr(result, 'Handle') else None}
        except Exception as e:
            return {"success": False, "message": f"剖切失败: {e}"}

    @require_document
    def solid_section(self, handle: str, p1: List[float], p2: List[float],
                       p3: List[float]) -> Dict[str, Any]:
        """Create a cross-section region from a 3D solid."""
        solid = self._get_3dsolid(handle)
        if solid is None:
            return {"success": False, "message": "Solid not found"}
        try:
            region = solid.SectionSolid(
                to_variant_point(*p1), to_variant_point(*p2), to_variant_point(*p3))
            return {"success": True,
                    "message": "已创建截面区域",
                    "region_handle": region.Handle if hasattr(region, 'Handle') else None}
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
        pt = to_variant_point(x, y, z)
        rotation_rad = rotation_deg * math.pi / 180.0
        return self.doc.ModelSpace.AddRaster(filepath, pt, scale, rotation_rad)

    @document_write
    def add_trace(self, points: List[float]) -> Any:
        """Add a trace (2D solid line with width). points: [x1,y1, x2,y2, x3,y3, x4,y4]."""
        flat = [float(v) for v in points]
        return self.doc.ModelSpace.AddTrace(to_variant_array(flat))

    @document_write
    def add_minert_block(self, block_name: str, x: float, y: float,
                           z: float = 0.0, x_scale: float = 1.0,
                           y_scale: float = 1.0, z_scale: float = 1.0,
                           rotation_deg: float = 0.0, rows: int = 1,
                           cols: int = 1, row_spacing: float = 0.0,
                           col_spacing: float = 0.0) -> Any:
        """Insert a rectangular array of block references (MInsert)."""
        pt = to_variant_point(x, y, z)
        rotation_rad = rotation_deg * math.pi / 180.0
        return self.doc.ModelSpace.AddMInsertBlock(
            pt, block_name, x_scale, y_scale, z_scale,
            rotation_rad, rows, cols, row_spacing, col_spacing)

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
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            tc = self._create_ac_cm_color()
            tc.SetRGB(red, green, blue)
            com_set(ent, "TrueColor", tc)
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
            return {"success": True,
                    "message": f"已设置打印样式 '{plot_style}'",
                    "handle": handle}
        except Exception as e:
            return {"success": False, "message": f"设置打印样式失败: {e}"}

    # ── Block Operations ───────────────────────────────────

    @document_write
    def create_block(self, name: str, base_pt: Tuple[float,float,float],
                     entities: List[Any] = None) -> Any:
        pt = to_variant_point(*base_pt)
        block = self.doc.Blocks.Add(pt, name)
        # Copy entities into block
        if entities:
            entity_handles = [e.Handle for e in entities]
            for h in entity_handles:
                ent = self.doc.HandleToObject(h)
                ent.Copy()
                # Move into block definition... this is complex in COM
                # Use CopyObjects for proper block creation
            try:
                objs = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, entities)
                self.doc.CopyObjects(objs, block, None)
            except Exception as e:
                logger.warning(f"Block entity copy: {e}")
        return block

    @document_write
    def insert_block(self, name: str, x: float, y: float, z: float = 0.0,
                     xscale: float = 1.0, yscale: float = 1.0, zscale: float = 1.0,
                     rotation_deg: float = 0.0) -> Any:
        pt = to_variant_point(x, y, z)
        return self.doc.ModelSpace.InsertBlock(pt, name, xscale, yscale, zscale,
                                               rotation_deg * math.pi / 180.0)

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

    @require_document
    def get_xrefs(self) -> List[Dict[str, Any]]:
        """List external reference block definitions without full block expansion."""
        xrefs = []
        block_collection = self.doc.Blocks
        count = int(com_get(block_collection, "Count", 0) or 0)
        for i in range(count):
            try:
                blk = block_collection.Item(i)
            except Exception as e:
                logger.warning(f"读取外部参照定义 {i} 失败: {e}")
                continue
            if not bool(com_get(blk, "IsXRef", False)):
                continue
            xrefs.append({
                "name": com_get(blk, "Name", ""),
                "path": com_get(blk, "Path", ""),
            })
        return xrefs

    @document_write
    def add_attribute(self, block_ref, tag: str, value: str = "",
                      height: float = 2.5, x: float = 0, y: float = 0,
                      mode: int = 0) -> Any:
        pt = to_variant_point(x, y, 0)
        return self.doc.ModelSpace.AddAttribute(height, mode, tag, pt, tag, value)

    @document_write
    def insert_block_with_attributes(self, name: str, x: float, y: float,
                                       z: float = 0.0, xscale: float = 1.0,
                                       yscale: float = 1.0, zscale: float = 1.0,
                                       rotation_deg: float = 0.0,
                                       attributes: Optional[List[Dict[str, str]]] = None) -> Any:
        """Insert a block reference with attribute values.
        attributes: list of {tag: value} dicts. Must match attribute definitions in block."""
        pt = to_variant_point(x, y, z)
        rotation_rad = rotation_deg * math.pi / 180.0
        # Insert the block reference
        block_ref = self.doc.ModelSpace.InsertBlock(
            pt, name, xscale, yscale, zscale, rotation_rad)
        # Set attribute values if provided
        if attributes and hasattr(block_ref, 'GetAttributes'):
            try:
                attrs = block_ref.GetAttributes()
                for attr_def in attrs:
                    for av in attributes:
                        if av.get("tag") == attr_def.TagString:
                            attr_def.TextString = str(av.get("value", ""))
                            break
            except Exception as e:
                logger.warning(f"设置属性值失败: {e}")
        return block_ref

    @require_document
    def get_block_attributes(self, handle: str) -> Dict[str, Any]:
        """Get attribute values from a block reference."""
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        if ent.ObjectName != "AcDbBlockReference":
            return {"success": False, "message": f"实体 {handle} 不是图块参照"}
        try:
            attrs = []
            if hasattr(ent, 'GetAttributes'):
                for attr in ent.GetAttributes():
                    attrs.append({
                        "tag": com_get(attr, "TagString", ""),
                        "value": com_get(attr, "TextString", ""),
                        "prompt": com_get(attr, "PromptString", ""),
                        "height": com_get(attr, "Height", 0),
                        "rotation": com_get(attr, "Rotation", 0) * 180.0 / math.pi,
                        "invisible": com_get(attr, "Invisible", False),
                        "constant": com_get(attr, "Constant", False),
                        "style": com_get(attr, "StyleName", ""),
                    })
            return {"success": True, "handle": handle, "attributes": attrs,
                    "count": len(attrs)}
        except Exception as e:
            return {"success": False, "message": f"获取属性失败: {e}"}

    @document_write
    def set_block_attribute(self, handle: str, tag: str,
                              value: str) -> Dict[str, Any]:
        """Set a single attribute value on a block reference by tag name."""
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            if hasattr(ent, 'GetAttributes'):
                for attr in ent.GetAttributes():
                    if attr.TagString == tag:
                        attr.TextString = str(value)
                        return {"success": True,
                                "message": f"已设置属性 '{tag}' = '{value}'",
                                "handle": handle, "tag": tag, "value": value}
            return {"success": False, "message": f"未找到属性标签 '{tag}'"}
        except Exception as e:
            return {"success": False, "message": f"设置属性失败: {e}"}

    # ── Entity Manipulation ────────────────────────────────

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

    @document_write
    def move_entity(self, handle: str, from_pt: List[float],
                    to_pt: List[float]) -> Dict[str, Any]:
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        p1 = to_variant_point(*from_pt)
        p2 = to_variant_point(*to_pt)
        ent.Move(p1, p2)
        return {"success": True, "message": f"已移动实体 {handle}", "handle": handle}

    @document_write
    def rotate_entity(self, handle: str, base_pt: List[float],
                      angle_deg: float) -> Dict[str, Any]:
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        p = to_variant_point(*base_pt)
        ent.Rotate(p, angle_deg * math.pi / 180.0)
        return {"success": True, "message": f"已旋转实体 {handle} {angle_deg}°"}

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

    @document_write
    def delete_entity(self, handle: str) -> Dict[str, Any]:
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        ent.Delete()
        return {"success": True, "message": f"已删除实体 {handle}"}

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
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        p = to_variant_point(*base_pt)
        ent.ScaleEntity(p, scale)
        return {"success": True, "message": f"已缩放实体 {handle} ({scale}x)"}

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
            if rows < 1 or cols < 1:
                return {"success": False, "message": "行数和列数必须大于等于 1"}
            result = ent.ArrayRectangular(rows, cols, 1,
                                          row_spacing, col_spacing, 0.0)
            new_handles = self._collect_object_handles(result, handle)
            return {"success": True, "source_handle": handle,
                    "message": f"已矩形阵列实体 {handle}: {rows}x{cols}",
                    "new_handles": new_handles}
        except Exception as e:
            return {"success": False, "message": f"阵列失败: {e}"}

    def _collect_object_handles(self, result: Any, source: str) -> List[str]:
        """Read an ActiveX SAFEARRAY, collection or single object without repeating a write."""
        if result is None:
            record_document_write()
            raise RuntimeError("AutoCAD returned no new objects. Rescan before retrying.")
        if isinstance(result, (list, tuple)):
            objects = result
            if objects:
                self._record_write()
        else:
            count = self._retry_com_call(lambda: getattr(result, "Count", None))
            if isinstance(count, int):
                if count > 0:
                    self._record_write()
                objects = (self._retry_com_call(lambda index=i: result.Item(index)) for i in range(count))
            else:
                self._record_write()
                objects = (result,)

        handles = []
        seen = {source.strip().upper()}
        for obj in objects:
            handle = created_handle(obj)
            key = handle.upper()
            if key not in seen:
                handles.append(handle)
                seen.add(key)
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
            pt = to_variant_point(*center)
            result = ent.ArrayPolar(count, angle_deg * math.pi / 180.0, pt)
            new_handles = self._collect_object_handles(result, handle)
            return {"success": True, "source_handle": handle,
                    "message": f"已环形阵列 {count} 个，角度: {angle_deg}°",
                    "new_handles": new_handles}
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
            pt1 = to_variant_point(*p1)
            pt2 = to_variant_point(*p2)
            pt3 = to_variant_point(*p3)
            mirrored = ent.Mirror3D(pt1, pt2, pt3)
            return {"success": True,
                    "message": f"已3D镜像实体 {handle}",
                    "new_handle": mirrored.Handle if mirrored else None}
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
        option: 0=extendBoth, 1=extendThis, 2=extendOther, 3=extendNone"""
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
    def explode_entity(self, handle: str) -> Dict[str, Any]:
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            exploded = ent.Explode()
            new_handles = []
            if hasattr(exploded, 'Count'):
                for i in range(exploded.Count):
                    new_handles.append(exploded.Item(i).Handle)
            return {"success": True,
                    "message": f"已分解实体 {handle}，生成 {len(new_handles)} 个实体",
                    "new_handles": new_handles}
        except Exception as e:
            return {"success": False, "message": f"分解失败: {e}"}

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

    @document_write
    def set_entity_properties(self, handle: str, **kwargs) -> Dict[str, Any]:
        """Set native properties and verify each requested value by readback."""
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        property_names = {
            "color": "Color", "layer": "Layer", "linetype": "Linetype",
            "linetypescale": "LinetypeScale", "lineweight": "Lineweight",
            "visible": "Visible", "transparency": "Transparency",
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
                elif key in {"linetypescale", "transparency", "thickness", "elevation"}:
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
                if key in {"color", "linetypescale", "lineweight", "transparency", "thickness", "elevation"}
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
                              max_detail_items: Optional[int] = None) -> Dict[str, Any]:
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
                normal = self._scan_point(com_get(ent, "Normal", None))
                elevation = com_get(ent, "Elevation", 0.0)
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
                    "area": ent.Area,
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
            elif obj_name in ("AcDbText", "AcDbMText"):
                props.update({
                    "text_string": ent.TextString,
                    "height": ent.Height,
                    "rotation": ent.Rotation,
                    "insertion_point": list(ent.InsertionPoint) if hasattr(ent, 'InsertionPoint') else None,
                })
            elif obj_name == "AcDb3dSolid":
                props.update({
                    "volume": ent.Volume,
                    "centroid": list(ent.Centroid) if hasattr(ent, 'Centroid') else None,
                    "moment_of_inertia": list(ent.MomentOfInertia) if hasattr(ent, 'MomentOfInertia') else None,
                    "principal_directions": list(ent.PrincipalDirections) if hasattr(ent, 'PrincipalDirections') else None,
                    "principal_moments": list(ent.PrincipalMoments) if hasattr(ent, 'PrincipalMoments') else None,
                    "product_of_inertia": list(ent.ProductOfInertia) if hasattr(ent, 'ProductOfInertia') else None,
                    "radius_of_gyration": list(ent.RadiusOfGyration) if hasattr(ent, 'RadiusOfGyration') else None,
                })
            elif obj_name == "AcDbRegion":
                props.update({
                    "area": ent.Area,
                    "perimeter": ent.Perimeter,
                    "centroid": list(ent.Centroid) if hasattr(ent, 'Centroid') else None,
                })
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
                props.update({
                    "rows": ent.Rows,
                    "columns": ent.Columns,
                })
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
                    "description": hl.Description,
                    "named_location": hl.NamedLocation,
                })
            return {"success": True, "hyperlinks": links, "count": len(links)}
        except Exception as e:
            return {"success": False, "message": f"获取超链接失败: {e}"}

    @require_document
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

    @require_document
    def get_xdata(self, handle: str, app_name: str = "") -> Dict[str, Any]:
        """Get extended data (XData) from an entity."""
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            result = ent.GetXData(app_name or None)
            if result is None:
                xdata_type, xdata_value = [], []
            else:
                xdata_type, xdata_value = result
            xdata_type = list(xdata_type or [])
            xdata_value = list(xdata_value or [])
            if not xdata_type:
                return {"success": True, "xdata": [], "count": 0,
                        "message": "无扩展数据"}
            pairs = []
            for i in range(len(xdata_type)):
                pairs.append({
                    "code": int(xdata_type[i]),
                    "value": str(xdata_value[i]),
                })
            return {"success": True, "xdata": pairs, "count": len(pairs)}
        except Exception as e:
            return {"success": False, "message": f"获取XData失败: {e}"}

    @document_write
    def set_xdata(self, handle: str, data_pairs: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Set extended data on an entity.
        data_pairs: list of {code: int, value: any} where code is DXF group code (1000-1071)."""
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        try:
            codes = [p["code"] for p in data_pairs]
            values = [p["value"] for p in data_pairs]
            xdata_type = win32com.client.VARIANT(
                pythoncom.VT_ARRAY | pythoncom.VT_I2, codes)
            xdata_value = win32com.client.VARIANT(
                pythoncom.VT_ARRAY | pythoncom.VT_VARIANT, values)
            ent.SetXData(xdata_type, xdata_value)
            return {"success": True, "message": f"已设置 {len(data_pairs)} 条扩展数据"}
        except Exception as e:
            return {"success": False, "message": f"设置XData失败: {e}"}

    # ── Extension Dictionary ──────────────────────────────

    @require_document
    def get_extension_dictionary(self, handle: str) -> Any:
        """Get or create the extension dictionary for an entity."""
        ent = self._get_entity(handle)
        if ent is None:
            return None
        try:
            return ent.GetExtensionDictionary()
        except BaseException:
            try:
                ent.CreateExtensionDictionary()
                return ent.GetExtensionDictionary()
            except BaseException:
                return None

    # ── UCS Management ─────────────────────────────────━━

    @require_document
    def create_ucs(self, origin: List[float], x_axis_pt: List[float],
                    y_axis_pt: List[float], name: str) -> Dict[str, Any]:
        """Create a named UCS."""
        try:
            o = to_variant_point(*origin)
            x = to_variant_point(*x_axis_pt)
            y = to_variant_point(*y_axis_pt)
            self.doc.UserCoordinateSystems.Add(o, x, y, name)
            return {"success": True, "message": f"已创建UCS '{name}'", "name": name}
        except Exception as e:
            return {"success": False, "message": f"创建UCS失败: {e}"}

    @require_document
    def get_all_ucs(self) -> List[Dict[str, Any]]:
        """List all named UCS definitions."""
        ucss = []
        try:
            for i in range(self.doc.UserCoordinateSystems.Count):
                ucs = self.doc.UserCoordinateSystems.Item(i)
                ucss.append({
                    "name": ucs.Name,
                    "origin": list(ucs.Origin),
                    "x_vector": list(ucs.XVector),
                    "y_vector": list(ucs.YVector),
                })
        except Exception:
            pass
        return ucss

    @require_document
    def set_active_ucs(self, name: str) -> Dict[str, Any]:
        """Set the active UCS by name."""
        try:
            self.doc.ActiveUCS = self.doc.UserCoordinateSystems.Item(name)
            return {"success": True, "message": f"已激活UCS '{name}'"}
        except Exception as e:
            return {"success": False, "message": f"设置UCS失败: {e}"}

    @require_document
    def get_active_ucs(self) -> Dict[str, Any]:
        """Get the current active UCS."""
        try:
            ucs = self.doc.ActiveUCS
            return {
                "name": ucs.Name,
                "origin": list(ucs.Origin),
                "x_vector": list(ucs.XVector),
                "y_vector": list(ucs.YVector),
            }
        except Exception as e:
            return {"error": str(e)}

    # ── Selection ──────────────────────────────────────────

    def _retry_com_call(self, func, attempts: int = 2, delay: float = 0.5):
        # attempts is retained for call compatibility; policy permits exactly
        # one delayed retry and only for a temporarily-busy COM server.
        del attempts
        for attempt in range(2):
            try:
                return func()
            except Exception as exc:
                self.last_com_error = classify_com_error(exc)
                if attempt == 1 or not self.last_com_error["retryable"]:
                    raise
                time.sleep(delay)
        raise RuntimeError("unreachable COM retry state")

    @require_document
    def create_selection_set(self, name: str) -> Any:
        try:
            self._retry_com_call(lambda: self.doc.SelectionSets.Item(name).Delete())
        except Exception:
            pass
        return self._retry_com_call(lambda: self.doc.SelectionSets.Add(name))

    @require_document
    def select_by_window(self, pt1: List[float], pt2: List[float],
                         ss_name: str = "MCP_TEMP_SS") -> Dict[str, Any]:
        ss = self.create_selection_set(ss_name)
        self._retry_com_call(lambda: ss.Select(0, to_variant_point(*pt1), to_variant_point(*pt2)))
        handles = [ent.Handle for ent in ss]
        return {"success": True, "count": ss.Count, "handles": handles, "name": ss_name}

    @require_document
    def select_by_crossing(self, pt1: List[float], pt2: List[float],
                           ss_name: str = "MCP_TEMP_SS") -> Dict[str, Any]:
        ss = self.create_selection_set(ss_name)
        self._retry_com_call(lambda: ss.Select(1, to_variant_point(*pt1), to_variant_point(*pt2)))
        handles = [ent.Handle for ent in ss]
        return {"success": True, "count": ss.Count, "handles": handles, "name": ss_name}

    @require_document
    def select_all(self, ss_name: str = "MCP_TEMP_SS",
                   max_handles: int = 200,
                   max_com_selection: int = 1000) -> Dict[str, Any]:
        model_space = self.doc.ModelSpace
        entity_count = int(com_get(model_space, "Count", 0) or 0)
        if entity_count > max_com_selection:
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

        ss = self.create_selection_set(ss_name)
        self._retry_com_call(lambda: ss.Select(5))
        handles = []
        for i, ent in enumerate(ss):
            if i >= max_handles:
                break
            handles.append(com_get(ent, "Handle", ""))
        return {
            "success": True,
            "count": ss.Count,
            "handles": handles,
            "name": ss_name,
            "selected": True,
            "truncated": ss.Count > len(handles),
        }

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
                    bbox = self._scan_bbox(ent)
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
                    elif object_name == "AcDbBlockReference":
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
                true_color.SetRGB(*rgb)
            if com_set(layer, "TrueColor", true_color):
                return True, None
            raise RuntimeError("Layer.TrueColor property was not writable")
        except Exception as e:
            if last_error:
                return False, f"{last_error}; TrueColor fallback failed: {e}"
            return False, str(e)

    @document_write
    def create_layer(self, name: str, color_idx: int = 7,
                     linetype: str = "Continuous",
                     lineweight: Optional[int] = None) -> Dict[str, Any]:
        try:
            if lineweight is not None:
                lineweight = self._validated_lineweight(lineweight)
            try:
                layer = self.doc.Layers.Item(name)
                existing = True
            except Exception as exc:
                if classify_com_error(exc)["retryable"]:
                    raise
                layer = self.doc.Layers.Add(name)
                self._record_write()
                existing = False
            color_set, color_warning = True, None
            if not existing or color_idx != 7:
                color_set, color_warning = self._set_layer_color(layer, color_idx)
                if color_set:
                    self._record_write()
            if not existing:
                try:
                    layer.Linetype = linetype
                except Exception:
                    if linetype != "Continuous":
                        raise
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

    @document_write
    def rename_layer(self, old_name: str, new_name: str) -> Dict[str, Any]:
        try:
            layer = self.doc.Layers.Item(old_name)
            layer.Name = new_name
            return {"success": True, "message": f"图层已重命名: {old_name} → {new_name}"}
        except Exception as e:
            return {"success": False, "message": f"重命名失败: {e}"}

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

    @document_write
    def set_layer_state(self, name: str, frozen: Optional[bool] = None,
                        locked: Optional[bool] = None, on: Optional[bool] = None) -> Dict[str, Any]:
        try:
            layer = self.doc.Layers.Item(name)
            if frozen is not None:
                layer.Freeze = frozen
            if locked is not None:
                layer.Lock = locked
            if on is not None:
                layer.LayerOn = on
            return {"success": True,
                    "message": f"图层 '{name}' 状态已更新",
                    "state": {"frozen": layer.Freeze, "locked": layer.Lock, "on": layer.LayerOn}}
        except Exception as e:
            return {"success": False, "message": f"设置图层状态失败: {e}"}

    def _lisp_string(self, value: str) -> str:
        return lisp_string(value)

    @staticmethod
    def _reject_lisp(exc: Exception) -> Dict[str, Any]:
        return {"success": False, "message": str(exc)}

    @require_document
    def isolate_layer(self, name: str) -> Dict[str, Any]:
        try:
            self.doc.Layers.Item(name)
        except Exception as e:
            return {"success": False, "message": f"图层不存在或不可访问: {e}"}

        current = self.set_current_layer(name)
        if not current.get("success", False):
            return current

        target = self._lisp_string(name)
        lisp = (
            '(vl-load-com)'
            '(setq doc (vla-get-ActiveDocument (vlax-get-acad-object)))'
            f'(setq target (strcase "{target}"))'
            '(vlax-for lay (vla-get-Layers doc)'
            '  (if (/= (strcase (vla-get-Name lay)) target)'
            '    (vl-catch-all-apply \'vla-put-LayerOn (list lay :vlax-false))'
            '    (vl-catch-all-apply \'vla-put-LayerOn (list lay :vlax-true))'
            '  )'
            ')'
            '(princ)'
        )
        result = self.run_lisp(lisp)
        if not result.get("success", False):
            return {"success": False, "message": result.get("message", "隔离图层失败")}
        return {"success": True, "message": f"已隔离图层 '{name}'", "name": name}

    @require_document
    def unisolate_layers(self) -> Dict[str, Any]:
        lisp = (
            '(vl-load-com)'
            '(setq doc (vla-get-ActiveDocument (vlax-get-acad-object)))'
            '(vlax-for lay (vla-get-Layers doc)'
            '  (if (= (vla-get-Freeze lay) :vlax-false)'
            '    (vl-catch-all-apply \'vla-put-LayerOn (list lay :vlax-true))'
            '  )'
            ')'
            '(princ)'
        )
        result = self.run_lisp(lisp)
        if not result.get("success", False):
            return {"success": False, "message": result.get("message", "取消隔离失败")}
        return {"success": True, "message": "已打开所有未冻结图层"}

    @document_write
    def set_current_layer(self, name: str) -> Dict[str, Any]:
        try:
            current = com_get(com_get(self.doc, "ActiveLayer"), "Name")
            if isinstance(current, str) and current.casefold() == name.casefold():
                return {"success": True, "existing": True, "message": f"当前图层: {name}"}
            self.doc.ActiveLayer = self.doc.Layers.Item(name)
            self._record_write()
            if str(self.doc.ActiveLayer.Name).casefold() != name.casefold():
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
            styles.append({
                "name": com_get(s, "Name", ""),
                "font_file": com_get(s, "FontFile", ""),
                "big_font_file": com_get(s, "BigFontFile", ""),
                "height": com_get(s, "Height", 0),
                "width": com_get(s, "Width", 1),
                "oblique_angle": com_get(s, "ObliqueAngle", 0),
                "is_vertical": com_get(s, "IsVertical", False),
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

    @require_document
    def create_text_style(self, name: str, font: str = "Arial",
                          height: float = 0.0, width: float = 1.0) -> Dict[str, Any]:
        try:
            name = str(name or "").strip()
            if not name:
                return {"success": False, "message": "创建文字样式失败: 样式名称不能为空"}
            height = float(height)
            width = float(width)
            if height < 0:
                return {"success": False, "message": "创建文字样式失败: height 不能为负数"}
            if width <= 0:
                return {"success": False, "message": "创建文字样式失败: width 必须大于 0"}
            style = self.doc.TextStyles.Add(name)
            font_method, font_value = self._apply_text_style_font(style, font)
            style.Height = height
            style.Width = width
            message = f"已创建文字样式 '{name}'"
            if font_method != "unchanged":
                message += f" ({font_method}: {font_value})"
            return {"success": True, "message": message}
        except Exception as e:
            return {"success": False, "message": f"创建文字样式失败: {e}"}

    @require_document
    def set_current_text_style(self, name: str) -> Dict[str, Any]:
        try:
            self.doc.ActiveTextStyle = self.doc.TextStyles.Item(name)
            return {"success": True, "message": f"当前文字样式: {name}"}
        except Exception as e:
            return {"success": False, "message": f"设置文字样式失败: {e}"}

    @staticmethod
    def _dim_style_info(style) -> Dict[str, Any]:
        return {
            "name": com_get(style, "Name", ""),
            "handle": com_get(style, "Handle", ""),
            "linear_scale_factor": com_get(style, "LinearScaleFactor", None),
            "measurement_scale": com_get(style, "MeasurementScale", None),
            "text_height": com_get(style, "TextHeight", None),
            "arrow_size": com_get(style, "ArrowSize", None),
            "units_format": com_get(style, "UnitsFormat", None),
            "decimal_separator": com_get(style, "DecimalSeparator", None),
        }

    def _get_dim_style(self, name: str):
        try:
            return self.doc.DimStyles.Item(name)
        except Exception:
            for index in range(int(com_get(self.doc.DimStyles, "Count", 0) or 0)):
                style = self.doc.DimStyles.Item(index)
                if str(com_get(style, "Name", "")).casefold() == str(name).casefold():
                    return style
            raise KeyError(f"Dimension style not found: {name}")

    @require_document
    def get_dim_styles(self) -> List[Dict[str, Any]]:
        styles = []
        for i in range(self.doc.DimStyles.Count):
            styles.append(self._dim_style_info(self.doc.DimStyles.Item(i)))
        return styles

    @require_document
    def copy_dim_style(self, source_name: str, new_name: str,
                       linear_scale_factor: Optional[float] = None) -> Dict[str, Any]:
        phase = "get_source_style"
        try:
            src = self._get_dim_style(source_name)
            source_scale = com_get(src, "LinearScaleFactor", None)
            requested_scale = source_scale if linear_scale_factor is None else float(linear_scale_factor)
            requested_scale = float(requested_scale)
            if not math.isfinite(requested_scale) or requested_scale <= 0:
                raise ValueError("LinearScaleFactor must be finite and positive")
            previous_style = com_get(self.doc, "ActiveDimStyle", None)
            # DimStyles.Add inherits the active source style and current DIMLFAC.
            # This avoids AutoCAD 2020 rejecting writes on its temporary Add proxy.
            phase = "activate_source_style"
            self.doc.ActiveDimStyle = src
            phase = "set_dimlfac"
            self.doc.SetVariable("DIMLFAC", requested_scale)
            phase = "add_style"
            new_style = self.doc.DimStyles.Add(new_name)
            phase = "readback"
            info = self._dim_style_info(new_style)
            if info.get("linear_scale_factor") is None:
                info["linear_scale_factor"] = float(self.doc.GetVariable("DIMLFAC"))
                info["linear_scale_factor_source"] = "document_DIMLFAC"
            else:
                info["linear_scale_factor_source"] = "style_property"
            if not math.isclose(float(info["linear_scale_factor"]), requested_scale, rel_tol=0.0, abs_tol=1e-9):
                new_style.LinearScaleFactor = requested_scale
                info = self._dim_style_info(new_style)
            if previous_style is not None:
                self.doc.ActiveDimStyle = previous_style
            actual_scale = float(info["linear_scale_factor"])
            if not math.isclose(actual_scale, requested_scale, rel_tol=0.0, abs_tol=1e-9):
                raise RuntimeError(
                    f"LinearScaleFactor readback mismatch: requested={requested_scale}, actual={actual_scale}"
                )
            return {
                "success": True,
                "message": f"已复制标注样式: {source_name} → {new_name}; DIMLFAC={actual_scale:g}",
                "style": info,
            }
        except Exception as e:
            if "previous_style" in locals() and previous_style is not None:
                try:
                    self.doc.ActiveDimStyle = previous_style
                except Exception:
                    pass
            return {"success": False, "message": f"复制标注样式失败({phase}): {e}", "phase": phase}

    @require_document
    def set_current_dim_style(self, name: str,
                              linear_scale_factor: Optional[float] = None) -> Dict[str, Any]:
        try:
            style = self._get_dim_style(name)
            if linear_scale_factor is not None:
                requested_scale = float(linear_scale_factor)
                if not math.isfinite(requested_scale) or requested_scale <= 0:
                    raise ValueError("LinearScaleFactor must be finite and positive")
                try:
                    style.LinearScaleFactor = requested_scale
                except Exception:
                    self.doc.SetVariable("DIMLFAC", requested_scale)
                    style.CopyFrom(self.doc)
            self.doc.ActiveDimStyle = style
            info = self._dim_style_info(style)
            scale = info.get("linear_scale_factor")
            if scale is not None:
                self.doc.SetVariable("DIMLFAC", float(scale))
            active_info = self._dim_style_info(self.doc.ActiveDimStyle)
            if active_info.get("linear_scale_factor") is None:
                active_info["linear_scale_factor"] = float(self.doc.GetVariable("DIMLFAC"))
                active_info["linear_scale_factor_source"] = "document_DIMLFAC"
            else:
                active_info["linear_scale_factor_source"] = "style_property"
            if linear_scale_factor is not None and not math.isclose(
                float(active_info["linear_scale_factor"]), float(linear_scale_factor),
                rel_tol=0.0, abs_tol=1e-9,
            ):
                raise RuntimeError("Active dimension style LinearScaleFactor readback mismatch")
            return {"success": True, "message": f"当前标注样式: {name}", "style": active_info}
        except Exception as e:
            return {"success": False, "message": f"设置标注样式失败: {e}"}

    @require_document
    def get_dimension_properties(self, handle: str) -> Dict[str, Any]:
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到标注实体: {handle}", "handle": handle}
        try:
            return {
                "success": True,
                "handle": handle,
                **self._scan_dimension_properties(ent),
            }
        except Exception as exc:
            return {"success": False, "message": f"获取标注信息失败: {exc}", "handle": handle}

    # ── View Operations ────────────────────────────────────

    def _sysvar(self, name: str, default: Any = None) -> Any:
        try:
            return self.doc.GetVariable(name)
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
        except Exception:
            pass
        try:
            self.acad.Update()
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
        self.doc.Application.ZoomCenter(
            to_variant_point(cx, cy, 0), height)
        self._after_view_change()
        return {"success": True, "message": f"已居中缩放到 ({cx}, {cy})"}

    @require_document
    def zoom_scale(self, scale: float) -> Dict[str, Any]:
        self.doc.Application.ZoomScaled(scale, 0)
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
            # Get current view center, offset by (dx, dy), then ZoomCenter.
            current_view = com_get(self.doc, "ActiveView", None)
            if current_view is None:
                current_view = com_get(self.doc, "ActiveViewport", None)
            if current_view is None:
                return {"success": False, "message": "No active view or viewport is available"}
            current_center = com_get(current_view, "Center", [0, 0])
            new_x = float(current_center[0]) + float(dx)
            new_y = float(current_center[1]) + float(dy)
            height = com_get(current_view, "Height", 100)
            self.doc.Application.ZoomCenter(
                to_variant_point(new_x, new_y, 0), height)
            self._after_view_change()
            return {"success": True, "message": f"已平移 ({dx}, {dy})"}
        except Exception as e:
            return {"success": False, "message": f"平移失败: {e}"}

    @require_document
    def get_current_view(self) -> Dict[str, Any]:
        try:
            view = com_get(self.doc, "ActiveViewport", None)
            if view is None:
                view = com_get(self.doc, "ActiveView", None)

            raw_center = self._sysvar("VIEWCTR", None)
            raw_target = self._sysvar("TARGET", None)
            raw_direction = self._sysvar("VIEWDIR", None)
            raw_height = self._sysvar("VIEWSIZE", None)
            raw_screensize = self._sysvar("SCREENSIZE", None)
            center = self._point_list(raw_center, dimensions=2)
            target = self._point_list(raw_target, [0.0, 0.0, 0.0])
            direction = self._point_list(raw_direction, [0.0, 0.0, 1.0])
            height = raw_height
            twist = self._sysvar("VIEWTWIST", 0.0)
            screensize = self._point_list(raw_screensize, [16.0, 10.0], dimensions=2)

            fallback_used = False
            if raw_center is None:
                raw_center = com_get(view, "Center", None) if view is not None else None
                center = self._point_list(raw_center, center, dimensions=2)
                fallback_used = True
            try:
                height = float(height)
            except Exception:
                height = float(com_get(view, "Height", 100.0) if view is not None else 100.0)
                fallback_used = True
            aspect = max(float(screensize[0]), 1.0) / max(float(screensize[1]), 1.0)
            width = height * aspect
            if view is not None:
                if raw_screensize is None:
                    width = float(com_get(view, "Width", width) or width)
                if raw_target is None:
                    target = self._point_list(com_get(view, "Target", None), target)
                if raw_direction is None:
                    direction = self._point_list(com_get(view, "Direction", None), direction)

            return {
                "center": [center[0], center[1], 0.0],
                "height": height,
                "width": width,
                "target": target,
                "direction": direction,
                "twist": float(twist or 0.0),
                "source": "system_variables_with_viewport_fallback" if fallback_used else "system_variables",
            }
        except Exception as e:
            return {"error": str(e)}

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
            self.doc.ActiveLayout = self.doc.Layouts.Item(name)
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
    def highlight_entity(self, handle: str, color: int = 1) -> Dict[str, Any]:
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        original = com_get(ent, "Color", 256)
        com_set(ent, "Color", int(color))
        # Update needs to be pushed to the display
        ent.Update()
        return {"success": True, "message": f"已高亮实体 {handle}",
                "original_color": original, "new_color": color}

    @require_document
    def highlight_entities(self, handles: List[str], color: int = 1) -> Dict[str, Any]:
        results = []
        for h in handles:
            r = self.highlight_entity(h, color)
            results.append(r)
        count = sum(1 for r in results if r.get("success"))
        return {"success": True, "message": f"已高亮 {count}/{len(handles)} 个实体",
                "results": results}

    @require_document
    def reset_entity_color(self, handle: str, original_color: int) -> Dict[str, Any]:
        ent = self._get_entity(handle)
        if ent is None:
            return {"success": False, "message": f"未找到实体: {handle}"}
        com_set(ent, "Color", int(original_color))
        ent.Update()
        return {"success": True, "message": "已重置颜色"}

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
        nx, ny, nz = direction
        # Autodesk's arbitrary-axis algorithm defines an orthonormal OCS basis.
        if abs(nx) < (1.0 / 64.0) and abs(ny) < (1.0 / 64.0):
            axis_x = [nz, 0.0, -nx]  # WCS Y axis cross normal.
        else:
            axis_x = [-ny, nx, 0.0]  # WCS Z axis cross normal.
        axis_length = math.sqrt(sum(component * component for component in axis_x))
        if not math.isfinite(axis_length) or axis_length <= 1e-15:
            return []
        axis_x = [component / axis_length for component in axis_x]
        axis_y = [
            ny * axis_x[2] - nz * axis_x[1],
            nz * axis_x[0] - nx * axis_x[2],
            nx * axis_x[1] - ny * axis_x[0],
        ]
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
    def _scan_bbox(ent: Any) -> Optional[List[float]]:
        try:
            min_pt, max_pt = ent.GetBoundingBox()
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
            "style_name": "StyleName",
            "linear_scale_factor": "LinearScaleFactor",
            "rotation": "Rotation",
        }
        point_fields = {
            "text_position": "TextPosition",
            "extension_line_1_point": "XLine1Point",
            "extension_line_2_point": "XLine2Point",
            "dimension_line_point": "DimLinePoint",
            "definition_point": "DefPoint",
            "center": "Center",
            "chord_point": "ChordPoint",
            "chord_point_1": "ChordPoint1",
            "chord_point_2": "ChordPoint2",
        }
        result: Dict[str, Any] = {}
        for output_name, com_name in scalar_fields.items():
            value = com_get(ent, com_name, None)
            if value is not None:
                result[output_name] = value
        for output_name, com_name in point_fields.items():
            point = self._scan_point(com_get(ent, com_name, None))
            if point is not None:
                result[output_name] = point

        measurement = result.get("measurement")
        try:
            numeric_measurement = float(measurement)
            if math.isfinite(numeric_measurement):
                result["measurement"] = numeric_measurement
            else:
                result.pop("measurement", None)
        except (TypeError, ValueError, OverflowError):
            result.pop("measurement", None)

        scale = result.get("linear_scale_factor")
        if scale is None and result.get("style_name"):
            try:
                style = self.doc.DimStyles.Item(result["style_name"])
                scale = com_get(style, "LinearScaleFactor", None)
            except Exception:
                scale = None
        if scale is None:
            try:
                scale = self.doc.GetVariable("DIMLFAC")
            except Exception:
                scale = None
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
        read_common_properties = level in {DetailLevel.STANDARD, DetailLevel.FULL}
        read_geometry = level in {DetailLevel.STANDARD, DetailLevel.FULL}

        for i in range(offset, offset + count):
            try:
                if handles is None:
                    ent = model_space.Item(i)
                else:
                    ent = document.HandleToObject(handles[i])
                    if ent.OwnerID != model_space.ObjectID or str(ent.Handle).upper() != handles[i].upper():
                        raise ValueError("Handle is not an entity in the active model space.")
                obj_name = com_get(ent, "ObjectName", "Unknown")
                type_stats[obj_name] = type_stats.get(obj_name, 0) + 1
                info = {
                    "index": i,
                    "handle": com_get(ent, "Handle", ""),
                    "type": obj_name,
                    "name": obj_name.replace("AcDb", ""),
                    "layer": com_get(ent, "Layer", "0"),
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
                    info["color"] = com_get(ent, "Color", 256)
                    info["linetype"] = com_get(ent, "Linetype", "ByLayer")
                if "dimension" in obj_name.lower():
                    dimension_properties = self._scan_dimension_properties(ent)
                    info.update(dimension_properties)
                    info["properties"] = dict(dimension_properties)
                if include_bounding_boxes:
                    bbox = self._scan_bbox(ent)
                    if bbox is not None:
                        info["bbox"] = bbox
                if read_geometry or capture_entity_geometry:
                    typed_ent = ent
                    try:
                        typed_ent = win32com.client.Dispatch(ent)
                    except Exception:
                        pass
                    if obj_name == "AcDbLine":
                        start = self._scan_point(com_get(typed_ent, "StartPoint", None))
                        end = self._scan_point(com_get(typed_ent, "EndPoint", None))
                        if start:
                            info["start"] = start
                        if end:
                            info["end"] = end
                        info["length"] = round(float(com_get(typed_ent, "Length", 0) or 0), 9)
                    elif obj_name == "AcDbCircle":
                        normal = self._scan_point(com_get(typed_ent, "Normal", None))
                        if normal:
                            info["normal"] = normal
                        center = self._scan_point(com_get(typed_ent, "Center", None))
                        if center:
                            info["center"] = center
                        info["radius"] = round(float(com_get(typed_ent, "Radius", 0) or 0), 9)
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
                        info["radius"] = round(float(com_get(typed_ent, "Radius", 0) or 0), 9)
                        start_parameter = float(com_get(typed_ent, "StartAngle", 0) or 0)
                        end_parameter = float(com_get(typed_ent, "EndAngle", 0) or 0)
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
                        info["radius_ratio"] = round(float(com_get(typed_ent, "RadiusRatio", 0) or 0), 9)
                        start_param = float(com_get(typed_ent, "StartParameter", 0) or 0)
                        end_param = float(com_get(typed_ent, "EndParameter", 0) or 0)
                        info["start_angle"] = round(start_param * 180.0 / math.pi, 9)
                        info["end_angle"] = round(end_param * 180.0 / math.pi, 9)
                        info["angle_unit"] = "degree"
                        info["start_parameter"] = start_param
                        info["end_parameter"] = end_param
                        info["parameter_unit"] = "radian"
                        info["is_arc"] = abs((end_param - start_param) - (2.0 * math.pi)) > 1e-6
                    elif obj_name == "AcDbSpline":
                        info["degree"] = int(com_get(typed_ent, "Degree", 0) or 0)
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
                        closed = bool(com_get(
                            typed_ent, "Closed", com_get(typed_ent, "Closed2", False)
                        ))
                        info["is_closed"] = closed
                        info["closed"] = closed
                    elif obj_name in ("AcDbText", "AcDbMText"):
                        info["text"] = com_get(typed_ent, "TextString", "")
                    elif "Polyline" in obj_name:
                        info["length"] = round(float(com_get(typed_ent, "Length", 0) or 0), 9)
                        closed = bool(com_get(typed_ent, "Closed", False))
                        info["closed"] = closed
                        coordinate_step = 2 if obj_name == "AcDbPolyline" else 3
                        normal = self._scan_point(com_get(typed_ent, "Normal", None))
                        elevation = com_get(typed_ent, "Elevation", 0.0)
                        coordinates = com_get(typed_ent, "Coordinates", None)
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
                        if vertices:
                            info["vertices"] = vertices
                            info["vertices_coordinate_system"] = "WCS"
                        if normal:
                            info["normal"] = normal
                        try:
                            numeric_elevation = float(elevation or 0.0)
                        except (TypeError, ValueError, OverflowError):
                            numeric_elevation = 0.0
                        if math.isfinite(numeric_elevation):
                            info["elevation"] = round(numeric_elevation, 9)
                        if obj_name != "AcDb3dPolyline" and vertices:
                            bulges: List[float] = []
                            segment_count = len(vertices) if closed else max(0, len(vertices) - 1)
                            for vertex_index in range(segment_count):
                                try:
                                    bulge = float(typed_ent.GetBulge(vertex_index))
                                except Exception:
                                    bulge = 0.0
                                bulges.append(round(bulge, 12) if math.isfinite(bulge) else 0.0)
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
            except Exception as e:
                entities.append({"index": i, "error": str(e)})
        if not same_document(document, self.acad.ActiveDocument) or int(model_space.Count) != total_available:
            return {"success": False, "message": "The active drawing or entity count changed during the scan."}
        return {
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

    @require_document
    def scan_entities_in_area(self, xmin: float, ymin: float,
                               xmax: float, ymax: float) -> List[Dict[str, Any]]:
        """Scan entities whose handle we can find within a bounding box.
        Uses selection window for efficiency."""
        ss = self.create_selection_set("MCP_AREA_SCAN")
        self._retry_com_call(
            lambda: ss.Select(0, to_variant_point(xmin, ymin, 0), to_variant_point(xmax, ymax, 0))
        )
        entities = []
        for ent in ss:
            try:
                entities.append({
                    "handle": ent.Handle,
                    "type": ent.ObjectName,
                    "layer": ent.Layer,
                    "color": ent.Color,
                })
            except Exception:
                pass
        return {"entities": entities, "count": ss.Count, "bbox": [xmin, ymin, xmax, ymax]}

    # ── Groups ─────────────────────────────────────────────

    @require_document
    def create_group(self, name: str, handles: List[str]) -> Dict[str, Any]:
        try:
            group = self.doc.Groups.Add(name)
            entities = []
            for h in handles:
                ent = self._get_entity(h)
                if ent:
                    entities.append(ent)
            if entities:
                varray = win32com.client.VARIANT(
                    pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, entities)
                group.AppendItems(varray)
            return {"success": True, "message": f"已创建组 '{name}'，包含 {len(entities)} 个实体"}
        except Exception as e:
            return {"success": False, "message": f"创建组失败: {e}"}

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

    @document_write
    def fillet(self, handle1: str, handle2: str, radius: float) -> Dict[str, Any]:
        """Fillet two entities by handle. Returns handle of the new arc if created."""
        try:
            target1 = lisp_handent(handle1)
            target2 = lisp_handent(handle2)
            radius_text = lisp_number(radius, "radius")
        except ValueError as exc:
            return self._reject_lisp(exc)
        ms = self.doc.ModelSpace
        try:
            before = ms.Count
        except Exception:
            before = -1
        lisp = (f'(setvar "FILLETRAD" {radius_text})'
                f'(command "._FILLET" {target1} {target2})')
        r = self.run_lisp(lisp)
        if not r["success"]:
            return r
        # Detect a newly created arc (the fillet arc), if any.
        new_handle = None
        try:
            if before >= 0 and ms.Count > before:
                ent = ms.Item(ms.Count - 1)
                new_handle = ent.Handle
        except Exception:
            pass
        return {"success": True, "message": f"已圆角 (R={radius})",
                "new_handle": new_handle}

    @document_write
    def chamfer(self, handle1: str, handle2: str,
                dist1: float, dist2: float) -> Dict[str, Any]:
        """Chamfer two entities by handle using distance/distance method."""
        try:
            lisp = (f'(setvar "CHAMMODE" 0)'
                    f'(setvar "CHAMFERA" {lisp_number(dist1, "distance1")})'
                    f'(setvar "CHAMFERB" {lisp_number(dist2, "distance2")})'
                    f'(command "._CHAMFER" {lisp_handent(handle1)} {lisp_handent(handle2)})')
        except ValueError as exc:
            return self._reject_lisp(exc)
        return self.run_lisp(lisp)

    @document_write
    def trim(self, trim_handles: List[str],
             cutting_handles: List[str]) -> Dict[str, Any]:
        """Trim entities using cutting edges, all selected by handle."""
        try:
            cut = "".join(f"(ssadd {lisp_handent(handle)} ss)" for handle in cutting_handles)
            # Build a selection set of cutting edges, run TRIM, pick each target.
            picks = "".join(f"{lisp_handent(handle)} " for handle in trim_handles)
        except ValueError as exc:
            return self._reject_lisp(exc)
        lisp = (f'(setq ss (ssadd))'
                f'{cut}'
                f'(command "._TRIM" ss "" {picks}"")')
        return self.run_lisp(lisp)

    @document_write
    def extend(self, extend_handles: List[str],
               boundary_handles: List[str]) -> Dict[str, Any]:
        """Extend entities to boundary edges, all selected by handle."""
        try:
            bnd = "".join(f"(ssadd {lisp_handent(handle)} ss)" for handle in boundary_handles)
            picks = "".join(f"{lisp_handent(handle)} " for handle in extend_handles)
        except ValueError as exc:
            return self._reject_lisp(exc)
        lisp = (f'(setq ss (ssadd))'
                f'{bnd}'
                f'(command "._EXTEND" ss "" {picks}"")')
        return self.run_lisp(lisp)

    @document_write
    def break_at(self, handle: str, p1: List[float],
                 p2: Optional[List[float]] = None) -> Dict[str, Any]:
        """Break an entity at one point (split) or between two points (gap)."""
        try:
            target = lisp_handent(handle)
            first = lisp_point(p1, "point1")
            second = lisp_point(p2, "point2") if p2 is not None else None
        except ValueError as exc:
            return self._reject_lisp(exc)
        if second is None:
            # Split in place: pick first point, then "@" for same point.
            lisp = f'(command "._BREAK" {target} "_F" {first} "@")'
        else:
            lisp = f'(command "._BREAK" {target} "_F" {first} {second})'
        return self.run_lisp(lisp)

    @document_write
    def join(self, handles: List[str]) -> Dict[str, Any]:
        """Join multiple collinear/contiguous entities into one."""
        if not handles:
            return {"success": False, "message": "至少需要一个实体句柄"}
        try:
            parts = [lisp_handent(handle) for handle in handles]
        except ValueError as exc:
            return self._reject_lisp(exc)
        rest = "".join(f"{part} " for part in parts[1:])
        lisp = f'(command "._JOIN" {parts[0]} {rest}"")'
        return self.run_lisp(lisp)

    @document_write
    def lengthen(self, handle: str, mode: str, value: float,
                 end: str = "both") -> Dict[str, Any]:
        """Lengthen/shorten an entity. mode: delta|percent|total."""
        mode_code = {"delta": "_DE", "percent": "_P", "total": "_T"}.get(mode)
        if mode_code is None:
            return {"success": False, "message": f"不支持的修改模式: {mode}"}
        try:
            value_text = lisp_number(value, "value")
            target = lisp_handent(handle)
        except ValueError as exc:
            return self._reject_lisp(exc)
        # LENGTHEN picks the object near an end to choose which side grows.
        lisp = f'(command "._LENGTHEN" {mode_code} {value_text} {target} "")'
        return self.run_lisp(lisp)

    @require_document
    def divide(self, handle: str, segments: int, block_name: str = "") -> Dict[str, Any]:
        """Divide an entity into a number of equal segments, placing points or blocks."""
        try:
            target = lisp_handent(handle)
            count = lisp_number(segments, "segments")
            block = lisp_quoted(block_name, "block_name") if block_name else ""
        except ValueError as exc:
            return self._reject_lisp(exc)
        if block:
            lisp = f'(command "._DIVIDE" {target} "_B" "{block}" "_Y" {count})'
        else:
            lisp = f'(command "._DIVIDE" {target} {count})'
        return self.run_lisp(lisp)

    @require_document
    def measure(self, handle: str, length: float, block_name: str = "") -> Dict[str, Any]:
        """Measure an entity: place points or blocks at specified intervals."""
        try:
            target = lisp_handent(handle)
            spacing = lisp_number(length, "length")
            block = lisp_quoted(block_name, "block_name") if block_name else ""
        except ValueError as exc:
            return self._reject_lisp(exc)
        if block:
            lisp = f'(command "._MEASURE" {target} "_B" "{block}" "_Y" {spacing})'
        else:
            lisp = f'(command "._MEASURE" {target} {spacing})'
        return self.run_lisp(lisp)

    @document_write
    def align(self, handles: List[str], points: List[List[float]]) -> Dict[str, Any]:
        """Align entities using pairs of source and destination points.
        points should be structured as: [[src1, dest1], [src2, dest2], [src3, dest3] (optional)]
        """
        try:
            sel = "".join(f"(ssadd {lisp_handent(handle)} ss)" for handle in handles)
            point_expr = ""
            for pair in points:
                if len(pair) == 2:
                    point_expr += f"{lisp_point(pair[0], 'source')} {lisp_point(pair[1], 'destination')} "
        except ValueError as exc:
            return self._reject_lisp(exc)
        lisp = f'(setq ss (ssadd)){sel}(command "._ALIGN" ss "" {point_expr}"" "_Y")'
        return self.run_lisp(lisp)

    @document_write
    def chamfer_poly(self, handle: str, dist1: float, dist2: float) -> Dict[str, Any]:
        """Chamfer all vertices of a polyline."""
        try:
            lisp = (f'(setvar "CHAMMODE" 0)'
                    f'(setvar "CHAMFERA" {lisp_number(dist1, "distance1")})'
                    f'(setvar "CHAMFERB" {lisp_number(dist2, "distance2")})'
                    f'(command "._CHAMFER" "_P" {lisp_handent(handle)})')
        except ValueError as exc:
            return self._reject_lisp(exc)
        return self.run_lisp(lisp)

    @document_write
    def fillet_poly(self, handle: str, radius: float) -> Dict[str, Any]:
        """Fillet all vertices of a polyline."""
        try:
            lisp = (f'(setvar "FILLETRAD" {lisp_number(radius, "radius")})'
                    f'(command "._FILLET" "_P" {lisp_handent(handle)})')
        except ValueError as exc:
            return self._reject_lisp(exc)
        return self.run_lisp(lisp)

    # ── Undo / Redo ───────────────────────────────────────

    @document_write
    def undo(self, count: int = 1) -> Dict[str, Any]:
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

    @require_document
    def save_named_view(self, name: str) -> Dict[str, Any]:
        """Save the current view as a named view."""
        try:
            self.doc.Views.Add(name)
            return {"success": True, "message": f"已保存命名视图 '{name}'"}
        except Exception as e:
            return {"success": False, "message": f"保存视图失败: {e}"}

    @require_document
    def restore_named_view(self, name: str) -> Dict[str, Any]:
        """Restore a named view."""
        try:
            view = self.doc.Views.Item(name)
            viewport = com_get(self.doc, "ActiveViewport", None)
            if viewport is not None:
                for prop in ("Center", "Height", "Width", "Target", "Direction"):
                    value = com_get(view, prop, None)
                    if value is not None:
                        try:
                            com_set(viewport, prop, value)
                        except Exception:
                            pass
                self.doc.ActiveViewport = viewport
            else:
                self.doc.Application.ZoomCenter(
                    to_variant_point(*list(com_get(view, "Center", [0, 0, 0]))[:2], 0),
                    com_get(view, "Height", 100))
            return {"success": True, "message": f"已恢复视图 '{name}'"}
        except Exception as e:
            return {"success": False, "message": f"恢复视图失败: {e}"}

    @require_document
    def get_named_views(self) -> List[Dict[str, Any]]:
        """List all named views."""
        views = []
        try:
            for i in range(self.doc.Views.Count):
                v = self.doc.Views.Item(i)
                views.append({
                    "name": v.Name,
                    "center": list(v.Center),
                    "width": v.Width,
                    "height": v.Height,
                    "target": list(v.Target),
                    "direction": list(v.Direction),
                })
        except Exception:
            pass
        return views

    @require_document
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
    def get_pviewports(self) -> List[Dict[str, Any]]:
        """List all paper space viewports."""
        def _point(value):
            if value is None:
                return None
            try:
                values = list(value)
            except Exception:
                return None
            result = []
            for item in values:
                try:
                    result.append(float(item))
                except Exception:
                    result.append(item)
            return result

        def _float(value, default=None):
            if value is None:
                return default
            try:
                return float(value)
            except Exception:
                return default

        def _int(value, default=None):
            if value is None:
                return default
            try:
                return int(value)
            except Exception:
                return default

        def _bool(value, default=False):
            if value is None:
                return default
            try:
                return bool(value)
            except Exception:
                return default

        def _bounds(center, width, height):
            if center is None or len(center) < 2 or width is None or height is None:
                return None
            try:
                cx, cy = float(center[0]), float(center[1])
                z = float(center[2]) if len(center) > 2 else 0.0
                half_w = float(width) / 2.0
                half_h = float(height) / 2.0
                return {
                    "min": [cx - half_w, cy - half_h, z],
                    "max": [cx + half_w, cy + half_h, z],
                }
            except Exception:
                return None

        vps = []
        active_layout = com_get(self.doc, "ActiveLayout", None)
        layout_name = com_get(active_layout, "Name", None) if active_layout is not None else None
        try:
            paper_space = self.doc.PaperSpace
            count = int(com_get(paper_space, "Count", 0) or 0)
            for i in range(count):
                try:
                    ent = paper_space.Item(i)
                except Exception as e:
                    logger.warning(f"读取图纸空间实体 {i} 失败: {e}")
                    continue

                object_name = com_get(ent, "ObjectName", "")
                if object_name == "AcDbViewport":
                    center = _point(com_get(ent, "Center", None))
                    target = _point(com_get(ent, "Target", None))
                    view_center = _point(com_get(ent, "ViewCenter", None)) or target
                    width = _float(com_get(ent, "Width", None))
                    height = _float(com_get(ent, "Height", None))
                    custom_scale = _float(com_get(ent, "CustomScale", None), 1.0)
                    vps.append({
                        "handle": com_get(ent, "Handle", ""),
                        "object_name": object_name,
                        "layout": layout_name,
                        "layer": com_get(ent, "Layer", "0"),
                        "center": center,
                        "paper_center": center,
                        "width": width,
                        "height": height,
                        "paper_bounds": _bounds(center, width, height),
                        "view_center": view_center,
                        "target": target,
                        "direction": _point(com_get(ent, "Direction", None)),
                        "twist_angle": _float(com_get(ent, "TwistAngle", None), 0.0),
                        "display_locked": _bool(com_get(ent, "DisplayLocked", None), False),
                        "standard_scale": _int(com_get(ent, "StandardScale", None), 0),
                        "standard_scale2": _int(com_get(ent, "StandardScale2", None), None),
                        "custom_scale": custom_scale,
                        "on": _bool(com_get(ent, "ViewportOn", None), True),
                        "visible": _bool(com_get(ent, "Visible", None), True),
                        "clipped": _bool(com_get(ent, "Clipped", None), False),
                    })
        except Exception as e:
            logger.warning(f"读取图纸空间视口失败: {e}")
        return vps

    @require_document
    def set_pviewport_props(self, handle: str, **kwargs) -> Dict[str, Any]:
        """Set properties on a paper space viewport."""
        ent = self._get_entity(handle)
        if ent is None or com_get(ent, "ObjectName", "") != "AcDbViewport":
            return {"success": False, "message": "Not a viewport"}
        changed = {}
        for k, v in kwargs.items():
            try:
                if k == "display_locked":
                    if not com_set(ent, "DisplayLocked", bool(v)):
                        raise RuntimeError("DisplayLocked property is not writable")
                elif k == "custom_scale":
                    if not com_set(ent, "CustomScale", float(v)):
                        raise RuntimeError("CustomScale property is not writable")
                elif k == "standard_scale":
                    if not com_set(ent, "StandardScale", int(v)):
                        raise RuntimeError("StandardScale property is not writable")
                elif k == "on":
                    state = bool(v)
                    displayed = False
                    try:
                        ent.Display(state)
                        displayed = True
                    except Exception:
                        pass
                    if not displayed and not com_set(ent, "ViewportOn", state):
                        raise RuntimeError("ViewportOn property is not writable")
                changed[k] = v
            except Exception as e:
                logger.warning(f"设置视口属性 {k} 失败: {e}")
        if kwargs and not changed:
            return {"success": False,
                    "message": "No viewport properties were updated",
                    "changed": changed}
        return {"success": True, "changed": changed}

    # ── Plot ──────────────────────────────────────────────

    @require_document
    def plot_to_device(self, plot_config: str = "") -> Dict[str, Any]:
        """Plot to a configured device."""
        try:
            self.doc.Plot.PlotToDevice(plot_config)
            return {"success": True, "message": "已发送到打印设备"}
        except Exception as e:
            return {"success": False, "message": f"打印失败: {e}"}

    @require_document
    def plot_to_file(self, filepath: str, plot_config: str = "") -> Dict[str, Any]:
        """Plot to a file (PLT)."""
        try:
            self.doc.Plot.PlotToFile(filepath, plot_config)
            return {"success": True, "message": f"已打印到文件: {filepath}"}
        except Exception as e:
            return {"success": False, "message": f"打印到文件失败: {e}"}

    @require_document
    def plot_preview(self, preview_type: int = 1) -> Dict[str, Any]:
        """Display plot preview. 0=Partial, 1=Full."""
        try:
            self.doc.Plot.DisplayPlotPreview(preview_type)
            return {"success": True, "message": "已显示打印预览"}
        except Exception as e:
            return {"success": False, "message": f"预览失败: {e}"}

    @require_document
    def set_plot_configs(self, layout_names: List[str]) -> Dict[str, Any]:
        """Set which layouts to plot."""
        try:
            layouts = win32com.client.VARIANT(
                pythoncom.VT_ARRAY | pythoncom.VT_VARIANT, layout_names)
            self.doc.Plot.SetLayoutsToPlot(layouts)
            return {"success": True, "message": f"已设置打印布局: {layout_names}"}
        except Exception as e:
            return {"success": False, "message": f"设置打印布局失败: {e}"}

    @require_document
    def get_plot_devices(self) -> List[str]:
        """Get available plot device names."""
        try:
            return list(self.doc.PlotConfigurations.GetPlotDeviceNames())
        except Exception:
            return []

    @require_document
    def get_plot_style_table_names(self) -> List[str]:
        """Get available plot style table names."""
        try:
            return list(self.doc.Plot.GetPlotStyleTableNames())
        except Exception:
            return []

    @require_document
    def get_plot_configurations(self) -> List[Dict[str, Any]]:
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
        except Exception:
            pass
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

    @require_document
    def get_materials(self) -> List[Dict[str, Any]]:
        """List all materials."""
        mats = []
        try:
            for i in range(self.doc.Materials.Count):
                m = self.doc.Materials.Item(i)
                mats.append({"name": m.Name, "description": m.Description})
        except Exception:
            pass
        return mats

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
    def get_linetypes(self) -> List[Dict[str, Any]]:
        """List all loaded linetypes."""
        lts = []
        try:
            for i in range(self.doc.Linetypes.Count):
                lt = self.doc.Linetypes.Item(i)
                lts.append({
                    "name": lt.Name,
                    "description": lt.Description,
                    "pattern_length": lt.PatternLength,
                })
        except Exception:
            pass
        return lts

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
    def get_dictionaries(self) -> List[str]:
        """List all named dictionaries."""
        names = []
        try:
            for i in range(self.doc.Dictionaries.Count):
                names.append(self.doc.Dictionaries.Item(i).Name)
        except Exception:
            pass
        return names

    # ── Registered Applications ───────────────────────────

    @require_document
    def create_registered_application(self, name: str) -> Dict[str, Any]:
        """Create a registered application ID (required for XData)."""
        try:
            self.doc.RegisteredApplications.Add(name)
            return {"success": True, "message": f"已注册应用 '{name}'"}
        except Exception as e:
            return {"success": False, "message": f"注册应用失败: {e}"}

    @require_document
    def get_registered_applications(self) -> List[str]:
        """List all registered application IDs."""
        names = []
        try:
            for i in range(self.doc.RegisteredApplications.Count):
                names.append(self.doc.RegisteredApplications.Item(i).Name)
        except Exception:
            pass
        return names

    # ── Preferences ───────────────────────────────────────

    def _get_pref_object(self, pref_path: str):
        """Navigate the Preferences object tree. e.g., 'Display.CursorSize'."""
        obj = self.acad.Preferences
        parts = pref_path.split('.')
        for part in parts[:-1]:
            obj = getattr(obj, part)
        return obj, parts[-1]

    def get_preference(self, pref_path: str) -> Any:
        """Read a single preference value. e.g., get_preference('Display.CursorSize')."""
        self._ensure_connected()
        try:
            obj, prop = self._get_pref_object(pref_path)
            return com_get(obj, prop, None)
        except Exception as e:
            return f"获取设置失败: {e}"

    def set_preference(self, pref_path: str, value: Any) -> Dict[str, Any]:
        """Set a single preference value. e.g., set_preference('Display.CursorSize', 100)."""
        self._ensure_connected()
        try:
            obj, prop = self._get_pref_object(pref_path)
            com_set(obj, prop, value)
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
            "print_spool_dir": com_get(f, "PrintSpoolDir", None),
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
            "show_full_path_in_title": com_get(o, "ShowFullPathInTitle", None),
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

    @require_document
    def distance_to_real(self, dist_str: str, unit: int = 0) -> float:
        """Parse distance string. unit: 0=decimal, 1=engineering, 2=architectural, 3=fractional."""
        return self.doc.Utility.DistanceToReal(dist_str, unit)

    @require_document
    def real_to_string(self, value: float, unit: int = 0,
                        precision: int = 2) -> str:
        """Format real number to string using current units."""
        return self.doc.Utility.RealToString(value, unit, precision)

    @require_document
    def create_typed_array(self, array_type: int,
                            values: List[Any]) -> Any:
        """Create a typed COM array."""
        return self.doc.Utility.CreateTypedArray(array_type, values)

    # ── Selection Enhancements ────────────────────────────

    @require_document
    def select_on_screen(self, ss_name: str = "MCP_SCR_SS",
                           filter_type: Optional[List[int]] = None,
                           filter_data: Optional[List[Any]] = None) -> Dict[str, Any]:
        """Select entities by prompting user on screen."""
        ss = self.create_selection_set(ss_name)
        try:
            if filter_type:
                ft = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_I2, filter_type)
                fd = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_VARIANT, filter_data)
                ss.SelectOnScreen(ft, fd)
            else:
                ss.SelectOnScreen()
            handles = [ent.Handle for ent in ss]
            return {"success": True, "count": ss.Count, "handles": handles}
        except Exception as e:
            return {"success": False, "message": f"屏幕选择失败: {e}"}

    @require_document
    def select_by_polygon(self, mode: int, points: List[float],
                            ss_name: str = "MCP_POLY_SS") -> Dict[str, Any]:
        """Select by polygon. Mode: 2=Fence, 6=WindowPolygon, 7=CrossingPolygon."""
        ss = self.create_selection_set(ss_name)
        try:
            pts = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, points)
            self._retry_com_call(lambda: ss.SelectByPolygon(mode, pts))
            handles = [ent.Handle for ent in ss]
            return {"success": True, "count": ss.Count, "handles": handles}
        except Exception as e:
            return {"success": False, "message": f"多边形选择失败: {e}"}

    @require_document
    def select_at_point(self, x: float, y: float, z: float = 0.0,
                          ss_name: str = "MCP_PT_SS") -> Dict[str, Any]:
        """Select entities at a specific point."""
        ss = self.create_selection_set(ss_name)
        try:
            self._retry_com_call(lambda: ss.SelectAtPoint(to_variant_point(x, y, z)))
            handles = [ent.Handle for ent in ss]
            return {"success": True, "count": ss.Count, "handles": handles}
        except Exception as e:
            return {"success": False, "message": f"点选择失败: {e}"}

    @require_document
    def selection_erase(self, ss_name: str) -> Dict[str, Any]:
        """Erase all entities in a selection set."""
        try:
            ss = self.doc.SelectionSets.Item(ss_name)
            ss.Erase()
            return {"success": True, "message": f"已删除选择集 {ss_name} 中的实体"}
        except Exception as e:
            return {"success": False, "message": f"删除失败: {e}"}

    @require_document
    def selection_highlight(self, ss_name: str, state: bool) -> Dict[str, Any]:
        """Highlight or unhighlight all entities in a selection set."""
        try:
            ss = self.doc.SelectionSets.Item(ss_name)
            ss.Highlight(state)
            return {"success": True, "message": f"已{'高亮' if state else '取消高亮'}"}
        except Exception as e:
            return {"success": False, "message": f"高亮失败: {e}"}

    @require_document
    def selection_clear(self, ss_name: str) -> Dict[str, Any]:
        """Clear all items from a selection set."""
        try:
            ss = self.doc.SelectionSets.Item(ss_name)
            ss.Clear()
            return {"success": True, "message": "已清空选择集"}
        except Exception as e:
            if "未找到主键" in str(e) or "key not found" in str(e).lower():
                return {"success": True, "message": f"选择集 {ss_name} 不存在或已为空"}
            return {"success": False, "message": f"清空失败: {e}"}

    # ── Application Methods ───────────────────────────────

    def get_acad_state(self) -> Dict[str, Any]:
        """Check if AutoCAD is idle."""
        self._ensure_connected()
        try:
            state = self.acad.GetAcadState()
            return {
                "is_quiescent": bool(com_get(state, "IsQuiescent", True)),
                "is_loaded": bool(com_get(state, "IsApplicationLoaded", True)),
            }
        except Exception as e:
            return {"error": str(e)}

    def get_app_info(self) -> Dict[str, Any]:
        """Get AutoCAD application information."""
        self._ensure_connected()
        try:
            return {
                "caption": self.acad.Caption,
                "full_name": self.acad.FullName,
                "path": self.acad.Path,
                "version": self.acad.Version,
                "locale_id": self.acad.LocaleId,
            }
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

    def list_arx(self) -> List[str]:
        """List loaded ObjectARX applications."""
        self._ensure_connected()
        try:
            return list(self.acad.ListArx())
        except Exception:
            return []

    # ── Security ──────────────────────────────────────────

    @require_document
    def set_drawing_password(self, password: str) -> Dict[str, Any]:
        """Set a password on the current drawing."""
        try:
            self.doc.SecurityOptions.Password = password
            return {"success": True, "message": "已设置图纸密码"}
        except Exception as e:
            return {"success": False, "message": f"设置密码失败: {e}"}

    # ── File Dependencies ─────────────────────────────────

    @require_document
    def get_file_dependencies(self) -> List[Dict[str, Any]]:
        """List file dependencies of the drawing."""
        deps = []
        try:
            for i in range(self.doc.FileDependencies.Count):
                dep = self.doc.FileDependencies.Item(i)
                deps.append({
                    "name": dep.Name,
                    "full_path": dep.FullPathName,
                    "found_path": dep.FoundPath,
                    "type": dep.Type,
                })
        except Exception:
            pass
        return deps

    # ── SummaryInfo Write ─────────────────────────────────

    @require_document
    def set_summary_info(self, **kwargs) -> Dict[str, Any]:
        """Set summary info fields (title, subject, author, keywords, comments)."""
        try:
            si = self.doc.SummaryInfo
            for key, value in kwargs.items():
                if hasattr(si, key):
                    setattr(si, key, str(value))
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
        return self.doc.MSpace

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
