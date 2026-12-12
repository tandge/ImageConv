"""SVG rasterisation input (T-020, ARCHITECTURE.md section 4 / ADR-15).

``rasterize_svg`` turns an SVG file into a PIL RGBA image via svglib +
reportlab (``renderPM`` with the rlPyCairo backend on an ``ARGB32`` surface
and a fully transparent background), so alpha survives into PNG/WEBP/TIFF
targets while the existing flatten/quantise chains handle JPG/BMP/GIF.

Sizing (ADR-15): the render size is the intrinsic size (the root
``width``/``height`` attributes) times *scale*; without declared intrinsic
size the render width is 1024 (times *scale*), with the height following the
``viewBox`` aspect ratio (square when there is no usable one).

Security red line (NFR-04): SVGs containing scripts or external resource
references -- anything that is not an internal fragment (``#id``) or an
inline ``data:`` URI -- are rejected before rendering.  svglib itself is
inert (it never executes scripts or fetches URLs); the explicit scan makes
the red line deterministic and testable.  Parse/render failures raise
:class:`DecodeError` (FR-08: callers record the file as ``failed``).
"""

from __future__ import annotations

import re
from pathlib import Path

from lxml import etree
from PIL import Image
from reportlab.graphics import renderPM
from reportlab.lib.colors import Color
from svglib.svglib import svg2rlg

from imgconv.core.errors import DecodeError, FileSystemError

__all__ = ["DEFAULT_WIDTH", "looks_like_svg", "rasterize_svg"]

#: Render width for SVGs without declared intrinsic size (ADR-15).
DEFAULT_WIDTH = 1024

#: Fully transparent canvas background so alpha survives rasterisation.
_TRANSPARENT_BG = Color(0, 0, 0, alpha=0)

#: NFR-04 red line: embedded scripts are forbidden.
_SCRIPT_TAG = re.compile(r"<script[\s>/]", re.IGNORECASE)

#: External resource references: ``href`` / ``xlink:href`` whose target is
#: neither an internal fragment (``#id``) nor an inline ``data:`` URI.
_HREF = re.compile(r"""(?:xlink:href|href)\s*=\s*["']([^"']*)["']""", re.IGNORECASE)

#: External references inside styles/presentation attributes: ``url(...)``
#: pointing anywhere but a fragment or inline data URI.
_URL_REF = re.compile(r"""url\(\s*["']?\s*(?!#|data:)[^)]*\)""", re.IGNORECASE)

#: Content sniff window (ADR-15: Pillow cannot see SVG; the sniff decides).
_SNIFF_BYTES = 4096
_SVG_TAG = re.compile(r"<svg[\s>/]", re.IGNORECASE)


def looks_like_svg(path: Path) -> bool:
    """Return True when the leading bytes of *path* look like an SVG document.

    Content-based sniff for :func:`imgconv.core.loader.detect_format` (ADR-15:
    Pillow cannot identify SVG).  Only a leading window is read so huge files
    stay cheap; undecodable bytes are ignored, ASCII markup survives.
    """
    try:
        with open(path, "rb") as handle:
            head = handle.read(_SNIFF_BYTES)
    except OSError:
        return False
    return bool(_SVG_TAG.search(head.decode("utf-8", errors="ignore")))


def _reject_forbidden_resources(path: Path, text: str) -> None:
    """Reject SVGs with scripts or external resource references (NFR-04).

    Allowed targets are internal fragments (``#id``) and inline ``data:``
    URIs; every network (``http(s)://``, protocol-relative) and local
    (file paths) reference is rejected, as is any ``<script>`` element.
    """
    if _SCRIPT_TAG.search(text):
        raise DecodeError(path, "SVG contains <script>; scripts are forbidden (NFR-04)")
    for match in _HREF.finditer(text):
        target = match.group(1).strip()
        if target and not target.startswith(("#", "data:")):
            raise DecodeError(path, f"SVG references an external resource: {target!r} (NFR-04)")
    if _URL_REF.search(text):
        raise DecodeError(path, "SVG references an external resource: url(...) (NFR-04)")


def _inspect_root(path: Path) -> tuple[str | None, str | None, str | None]:
    """Return the SVG root's ``(width, height, viewBox)`` attribute strings.

    lxml (svglib's own parser) resolves the XML encoding from the prolog,
    so encoding handling matches what svglib will do.  Raises DecodeError
    for malformed XML (FR-08).
    """
    try:
        root = etree.parse(str(path)).getroot()
    except etree.XMLSyntaxError as exc:
        raise DecodeError(path, f"cannot parse SVG: {exc}") from exc
    return root.get("width"), root.get("height"), root.get("viewBox")


def _viewbox_aspect(viewbox_attr: str | None) -> float:
    """Return the height/width aspect of a ``viewBox`` string (1.0 if unusable)."""
    if not viewbox_attr:
        return 1.0
    parts = viewbox_attr.replace(",", " ").split()
    if len(parts) != 4:
        return 1.0
    try:
        view_w, view_h = float(parts[2]), float(parts[3])
    except ValueError:
        return 1.0
    return view_h / view_w if view_w > 0 else 1.0


def _size_drawing(
    drawing: object,
    width_attr: str | None,
    height_attr: str | None,
    viewbox_attr: str | None,
    scale: float,
) -> None:
    """Scale *drawing* in place to the render size mandated by ADR-15.

    Declared intrinsic size (root ``width``/``height``, percentages excluded)
    renders at the svglib-resolved size times *scale*; otherwise the canvas
    is ``DEFAULT_WIDTH * scale`` wide with the viewBox aspect ratio (square
    when unusable) and the content is scaled proportionally.  A drawing with
    no usable coordinates (no size, no viewBox) gets the default canvas with
    its content at natural size.
    """
    declared = (
        width_attr is not None
        and height_attr is not None
        and "%" not in width_attr
        and "%" not in height_attr
    )
    if declared:
        base_w, base_h = float(drawing.width), float(drawing.height)
        factor = scale
        base_w *= scale
        base_h *= scale
    else:
        raw_w = float(drawing.width or 0)
        base_w = DEFAULT_WIDTH * scale
        base_h = base_w * _viewbox_aspect(viewbox_attr)
        factor = base_w / raw_w if raw_w > 0 else 1.0
    if factor != 1.0:
        drawing.scale(factor, factor)
    drawing.width = base_w
    drawing.height = base_h


def rasterize_svg(path: Path, scale: float = 1.0) -> Image.Image:
    """Rasterise the SVG file at *path* into a PIL RGBA image (ADR-15).

    Render size = intrinsic size (root ``width``/``height``) * *scale*;
    without declared intrinsic size the render is width 1024 (x *scale*),
    height from the viewBox aspect ratio, else square (ADR-15).  Scripts and
    external resource references are rejected up front (NFR-04); alpha is
    preserved (transparent canvas background, ARGB32 surface).

    Args:
        path: SVG file to rasterise.
        scale: Positive zoom factor applied to the render size.

    Returns:
        A fully loaded PIL image in ``RGBA`` mode.

    Raises:
        FileSystemError: The file cannot be read.
        DecodeError: The SVG is malformed, forbidden by the NFR-04 scan, or
            the renderer fails (FR-08: the file becomes ``failed``).
    """
    path = Path(path)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise FileSystemError(path, f"cannot read file: {exc}") from exc
    _reject_forbidden_resources(path, raw.decode("latin-1"))
    width_attr, height_attr, viewbox_attr = _inspect_root(path)
    try:
        drawing = svg2rlg(str(path))
    except Exception as exc:  # svglib/lxml internal failures must stay FR-08
        raise DecodeError(path, f"cannot parse SVG: {exc}") from exc
    _size_drawing(drawing, width_attr, height_attr, viewbox_attr, scale)
    try:
        return renderPM.drawToPIL(
            drawing, bg=_TRANSPARENT_BG, backend="rlPyCairo", backendFmt="RGBA"
        )
    except Exception as exc:  # render failures (incl. huge canvases) stay FR-08
        raise DecodeError(path, f"cannot rasterise SVG: {exc}") from exc
