"""Server-side filesystem policy for CAD images.

An output name is never read permission. Callers either select an explicit
input or keep a receipt for a file produced in a private staging directory.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path, PureWindowsPath
import re
import stat
from typing import BinaryIO


INPUT_ROOTS = "CAD_MCP_IMAGE_INPUT_ROOTS"
OUTPUT_ROOTS = "CAD_MCP_IMAGE_OUTPUT_ROOTS"
RASTERS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff"}
IMAGE_TYPES = RASTERS | {".wmf"}
_DEVICE = re.compile(r"^(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9¹²³])$", re.I)


class ImageAccessError(ValueError):
    """A denial that can be reported without disclosing local file details."""


def pillow_format(suffix: str) -> str:
    return {".jpg": "JPEG", ".tif": "TIFF"}.get(suffix, suffix.lstrip(".").upper())


def is_image_name(value: str | Path) -> bool:
    """Route Windows aliases of image filenames through the same strict checks."""
    leaf = PureWindowsPath(value).name
    base = leaf.partition(":")[0].rstrip(". ")
    return any(PureWindowsPath(name).suffix.lower() in IMAGE_TYPES for name in (leaf, base))


def _local_path(value: str | Path) -> Path:
    """Purely lexical checks. In particular never probe UNC or device paths."""
    if not isinstance(value, (str, Path)):
        raise ImageAccessError("Expected a local image path.")
    raw = os.fspath(value)
    windows = PureWindowsPath(raw)
    if (
        not raw.strip()
        or raw.startswith(("\\", "//"))
        or (windows.drive and (os.name != "nt" or not windows.is_absolute()))
        or (os.name == "nt" and windows.root and not windows.drive)
        or (os.name != "nt" and "\\" in raw)
    ):
        raise ImageAccessError("Expected a local image path.")
    path = Path(raw)
    for part in path.parts[bool(path.anchor):]:
        if (
            part == ".." or part.endswith((".", " "))
            or _DEVICE.fullmatch(part.partition(".")[0].rstrip())
            or any(ch in '<>:"|?*' or ord(ch) < 32 for ch in part)
        ):
            raise ImageAccessError("Invalid image path component.")
    return path


def _roots(inputs: bool) -> tuple[Path, ...]:
    # Only server configuration may grant access. The drawing, SQLite rows
    # and tool arguments cannot change the workspace or any of these roots.
    setting = INPUT_ROOTS if inputs else OUTPUT_ROOTS
    configured = os.environ.get(setting)
    if configured is None:
        workspace = Path(os.environ.get("CAD_MCP_WORKSPACE_ROOT") or os.getcwd()).absolute()
        # A delimiter in a workspace name must not create additional roots.
        roots = (_local_path(workspace / ("cad_image_inputs" if inputs else "cad_visual_exports")),)
    else:
        roots = tuple(_local_path(item) for item in configured.split(os.pathsep) if item)
    if not roots or any(not root.is_absolute() or not root.name for root in roots):
        raise ImageAccessError(f"{setting} requires absolute local directories.")
    return roots


def _check_components(path: Path, *, directory: bool = False) -> os.stat_result | None:
    """Walk *from the anchor*, including the configured root and final name.

    Do not resolve through a link first, even one pointing back inside. Windows
    lstat can follow non-name-surrogate reparse points, so check attributes too.
    """
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        try:
            if os.name == "nt":
                import win32api

                try:
                    attributes = win32api.GetFileAttributes(str(current))
                except win32api.error as exc:
                    if exc.winerror in (2, 3):
                        return None
                    raise ImageAccessError("Cannot verify image path.") from exc
                if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ImageAccessError("Image paths cannot contain reparse points.")
            info = current.lstat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ImageAccessError("Cannot verify image path.") from exc
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ImageAccessError("Image paths cannot contain links or reparse points.")
        if directory or current != path:
            if not stat.S_ISDIR(info.st_mode):
                raise ImageAccessError("Expected an image directory.")
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ImageAccessError("Expected a regular, unlinked image file.")
    return info


def _checked(value: str | Path, *, inputs: bool, directory: bool = False) -> tuple[Path, os.stat_result | None]:
    path = _local_path(value)
    roots = _roots(inputs)
    if not path.is_absolute():
        path = roots[0] / path
    for root in roots:
        if path.is_relative_to(root) and (directory or path != root):
            # Always use the server's spelling of the root, including on
            # case-sensitive directories on Windows.
            path = root / path.relative_to(root)
            return path, _check_components(path, directory=directory)
    raise ImageAccessError("Path is outside the server's allowed image directories.")


def output_path(value: str | Path) -> Path:
    """Validate an output destination, including a metadata sidecar."""
    return _checked(value, inputs=False)[0]


def output_size(value: str | Path) -> int | None:
    """Probe private producer paths without following links, even during polling."""
    _, info = _checked(value, inputs=False)
    return info.st_size if info is not None else None


def output_directory(value: str | Path | None = None) -> Path:
    return _checked(value if value is not None else _roots(False)[0], inputs=False, directory=True)[0]


def input_path(value: str | Path) -> Path:
    if _local_path(value).suffix.lower() not in IMAGE_TYPES:
        raise ImageAccessError("Unsupported image type.")
    path, info = _checked(value, inputs=True)
    if info is None:
        raise ImageAccessError("Image file not found.")
    return path


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _open_checked(path: Path, inputs: bool, expected: tuple[int, ...]) -> BinaryIO:
    """Check the actual open handle before reading even a header."""
    path, info = _checked(path, inputs=inputs)
    if info is None or _identity(info) != expected:
        raise ImageAccessError("Image changed before opening.")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or _identity(opened) != expected:
            raise ImageAccessError("Unexpected image handle.")
        _, info = _checked(path, inputs=inputs)
        if info is None or _identity(info) != expected:
            raise ImageAccessError("Image changed while opening.")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def open_staged_image(path: Path) -> BinaryIO:
    """For validating a producer's private output before issuing a receipt."""
    path, info = _checked(path, inputs=False)
    if info is None or not info.st_size:
        raise ImageAccessError("No image data was produced.")
    return _open_checked(path, False, _identity(info))


@dataclass(frozen=True)
class ImageFile:
    """A specific input or generated file, never reconstructed from tool JSON."""

    path: Path
    inputs: bool
    identity: tuple[int, ...]
    digest: bytes

    @property
    def size(self) -> int:
        return self.identity[2]

    @classmethod
    def capture(cls, path: Path, *, inputs: bool = False) -> ImageFile:
        path, info = _checked(path, inputs=inputs)
        if info is None or not info.st_size:
            raise ImageAccessError("No image data was produced.")
        entry = cls(path, inputs, _identity(info), b"")
        with entry._open() as stream:
            digest = hashlib.file_digest(stream, "sha256").digest()
        entry.check()
        return cls(path, inputs, entry.identity, digest)

    def check(self) -> None:
        path, info = _checked(self.path, inputs=self.inputs)
        if path != self.path or info is None or _identity(info) != self.identity:
            raise ImageAccessError("Image changed or disappeared. Generate it again.")

    def _open(self) -> BinaryIO:
        return _open_checked(self.path, self.inputs, self.identity)

    def read(self) -> bytes:
        with self._open() as stream:
            content = stream.read()
        self.check()
        if hashlib.sha256(content).digest() != self.digest:
            raise ImageAccessError("Image content changed. Generate it again.")
        return content
