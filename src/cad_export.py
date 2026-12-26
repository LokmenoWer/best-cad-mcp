"""Publish only new CAD output, leaving the previous file in place on failure."""

from __future__ import annotations

import base64
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import struct
import subprocess
from tempfile import TemporaryDirectory
import time
from typing import Iterator


def output_path(filepath: str, *formats: str) -> Path:
    """Resolve a typed destination before dispatch, including extensionless names."""
    if not str(filepath).strip() or not Path(filepath).name:
        raise ValueError("An output filename is required.")
    path = Path(filepath).absolute()
    if formats:
        allowed = tuple("." + fmt.lower() for fmt in formats)
        if not path.suffix:
            path = path.with_suffix(allowed[0])
        elif path.suffix.lower() not in allowed:
            raise ValueError(f"Expected a {' or '.join(allowed)} filename.")
    if path.suffix.lower() in {".dwg", ".dwt", ".dws", ".bak", ".sv$", ".pc3", ".stb", ".ctb"}:
        raise ValueError("A drawing, backup or plot configuration cannot be a plot destination.")
    if path.exists() and not path.is_file():
        raise ValueError("Output must be a regular file.")
    return path


@contextmanager
def staging_path(target: Path, *, retained: list[str] | None = None) -> Iterator[Path]:
    """AutoCAD expects a nonexistent filename and can generate sibling files."""
    target.parent.mkdir(parents=True, exist_ok=True)
    stage = TemporaryDirectory(prefix=".cad-", dir=target.parent, ignore_cleanup_errors=retained is not None)
    try:
        with stage as folder:
            yield Path(folder, target.name)
    finally:
        # A configured PDF reader may keep a Windows delete lock after plotting.
        # Never close it or change its settings. Surface any file it kept open.
        if retained is not None and Path(stage.name).is_dir():
            retained.extend(str(item) for item in Path(stage.name).iterdir() if item.is_file())


def with_retained_files(receipt: dict, retained: list[str]) -> dict:
    if retained:
        receipt["retained_files"] = retained
        receipt["message"] += "\n临时输出仍被占用，关闭查看器后可删除 " + ", ".join(retained)
    return receipt


def _retry_shared(operation, delays=(0.05, 0.1, 0.2, 0.4, 0.8, 1.2, 1.6, 2.0)):
    """Windows plot drivers can still hold a file briefly after returning True."""
    for delay in delays:
        try:
            return operation()
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (32, 33):
                raise
            time.sleep(delay)
    return operation()


def publish(source: Path, target: Path) -> None:
    """Retry only a sharing violation, never dispatch a second plot."""
    try:
        _retry_shared(lambda: source.replace(target), delays=(0.05, 0.1, 0.2))
        return
    except OSError as exc:
        if source.suffix.lower() != ".pdf" or getattr(exc, "winerror", None) not in (32, 33):
            raise
    # The PDF may be complete and readable while the viewer prevents rename.
    # Copy it read-only into a second private file, never directly to target.
    before = source.stat()
    with staging_path(target) as copy:
        with source.open("rb") as reader, copy.open("xb") as writer:
            shutil.copyfileobj(reader, writer)
        after = source.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or (
            copy.stat().st_size != before.st_size
        ):
            raise RuntimeError("Output changed while reading the completed PDF.")
        check_output(copy)
        _retry_shared(lambda: copy.replace(target), delays=(0.05, 0.1, 0.2))


def check_output(path: Path) -> None:
    _retry_shared(lambda: _check_output(path))


def _check_output(path: Path) -> None:
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError(f"AutoCAD produced no data for {path.name}.")
    suffix = path.suffix.lower()
    if suffix == ".dxf":
        with path.open("rb") as stream:
            header = stream.read(4096)
            stream.seek(max(0, path.stat().st_size - 1024))
            if b"SECTION" not in header or b"EOF" not in stream.read():
                raise RuntimeError("AutoCAD produced an incomplete DXF.")
        return
    signatures = {
        ".bmp": (b"BM",),
        ".wmf": (b"\xd7\xcd\xc6\x9a", b"\x01\x00\x09\x00", b"\x02\x00\x09\x00"),
        ".dwf": (b"(DWF ",),
        ".dwfx": (b"PK\x03\x04",),
        ".pdf": (b"%PDF-",),
    }
    signature = signatures.get(suffix)
    if signature:
        with path.open("rb") as stream:
            header = stream.read(54)
            if not header.startswith(signature):
                raise RuntimeError(f"Unexpected file header for {path.suffix} output.")
            if suffix == ".bmp":
                if len(header) < 54:
                    raise RuntimeError("Truncated BMP header.")
                offset = struct.unpack_from("<I", header, 10)[0]
                width, height, planes, depth = struct.unpack_from("<iiHH", header, 18)
                if width <= 0 or height == 0 or planes != 1 or depth not in (1, 4, 8, 16, 24, 32):
                    raise RuntimeError("Invalid BMP dimensions or pixel format.")
                if offset < 54 or offset >= path.stat().st_size:
                    raise RuntimeError("Missing BMP pixel data.")
                if not struct.unpack_from("<I", header, 30)[0]:
                    stride = ((width * depth + 31) // 32) * 4
                    if path.stat().st_size < offset + stride * abs(height):
                        raise RuntimeError("Truncated BMP pixel data.")
            if suffix == ".pdf":
                stream.seek(max(0, path.stat().st_size - 2048))
                if b"%%EOF" not in stream.read():
                    raise RuntimeError("PlotToFile produced an incomplete PDF.")


@contextmanager
def staged_output(target: Path) -> Iterator[Path]:
    """Publish on the same filesystem only after the export and checks succeeded."""
    with staging_path(target) as path:
        yield path
        check_output(path)
        publish(path, target)


def publish_plot(path: Path, target: Path, drawing_name: str, *,
                 strict_pdf_warnings: list[dict] | None = None) -> list[str]:
    """Handle PlotToFile's driver extensions and SetLayoutsToPlot-generated names."""
    if path.is_file():
        files = [path]
    else:
        stem = Path(drawing_name).stem.casefold()
        files = [
            output
            for output in sorted(path.parent.iterdir())
            if output.is_file()
            and (
                (output.stem == path.stem and (not path.suffix or output.suffix.lower() == ".gif"))
                or (
                    output.stem.casefold().startswith(stem + "-")
                    and (not path.suffix or output.suffix.lower() == path.suffix.lower())
                )
            )
        ]
    if not files:
        raise RuntimeError("PlotToFile produced no matching files.")
    destinations = [target.parent / item.name for item in files]
    for item, destination in zip(files, destinations):
        check_output(item)
        if item.suffix.lower() == ".pdf":
            from pypdf import PdfReader
            from src.cad_tools.pdf_validation import strict_pdf_warning

            with item.open("rb") as stream:
                if not PdfReader(stream, strict=False).pages:
                    raise RuntimeError("PlotToFile produced a PDF without pages.")
            if strict_pdf_warnings is not None and (warning := strict_pdf_warning(item)):
                strict_pdf_warnings.append(warning)
        if destination != target and destination.exists():
            raise FileExistsError(f"Refused to overwrite a generated plot name: {destination.name}")
    for item, destination in zip(files, destinations):
        publish(item, destination)
    return [str(destination) for destination in destinations]


# Use Windows' built-in GDI+ to avoid the interactive native BMP export path.
# Input paths are environment data and never interpolated into a PowerShell script.
_GDI_RENDER = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
$metafile = [System.Drawing.Imaging.Metafile]::FromFile($env:CAD_MCP_METAFILE)
try {
    $sourceWidth = [Math]::Max(1, [int]$metafile.Width)
    $sourceHeight = [Math]::Max(1, [int]$metafile.Height)
    # Placeable WMFs report logical-unit dimensions that can be tens of
    # thousands of units wide.  Scale both up and down to a bounded raster.
    $scale = [Math]::Min(4.0, 2400.0 / [Math]::Max($sourceWidth, $sourceHeight))
    $width = [Math]::Max(1, [int][Math]::Round($sourceWidth * $scale))
    $height = [Math]::Max(1, [int][Math]::Round($sourceHeight * $scale))
    $bitmap = New-Object System.Drawing.Bitmap($width, $height, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
    try {
        $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
        try {
            $graphics.Clear([System.Drawing.Color]::White)
            $graphics.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::HighQuality
            $graphics.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
            $destination = [System.Drawing.Rectangle]::FromLTRB(0, 0, $width, $height)
            $graphics.DrawImage($metafile, $destination)
        }
        finally {
            $graphics.Dispose()
        }
        $format = if ($env:CAD_MCP_RASTER.EndsWith('.bmp', [StringComparison]::OrdinalIgnoreCase)) {
            [System.Drawing.Imaging.ImageFormat]::Bmp
        } else {
            [System.Drawing.Imaging.ImageFormat]::Png
        }
        $bitmap.Save($env:CAD_MCP_RASTER, $format)
    }
    finally {
        $bitmap.Dispose()
    }
}
finally {
    $metafile.Dispose()
}
"""


def render_metafile(source: Path, target: Path) -> None:
    """Rasterize a local WMF as PNG or BMP without extra Python dependencies."""
    if source.suffix.lower() != ".wmf" or target.suffix.lower() not in {".png", ".bmp"}:
        raise ValueError("Expected a WMF source and a PNG or BMP destination.")
    powershell = shutil.which("powershell.exe") or shutil.which("powershell")
    if not powershell:
        raise RuntimeError("Windows PowerShell and System.Drawing are required to render WMF.")
    command = base64.b64encode(_GDI_RENDER.encode("utf-16-le")).decode("ascii")
    result = subprocess.run(
        [powershell, "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", command],
        env={**os.environ, "CAD_MCP_METAFILE": str(source.resolve()), "CAD_MCP_RASTER": str(target.absolute())},
        capture_output=True,
        timeout=45,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode or not target.is_file() or target.stat().st_size == 0:
        raise RuntimeError("Windows GDI+ did not produce a raster image from the AutoCAD WMF.")
