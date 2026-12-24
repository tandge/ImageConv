"""SVG input rasterisation and SVG output (T-020/T-022, ARCHITECTURE.md section 4).

``rasterize_svg`` (T-020, ADR-15) turns an SVG file into a PIL RGBA image
via svglib + reportlab (``renderPM`` with the rlPyCairo backend on an
``ARGB32`` surface and a fully transparent background), so alpha survives
into PNG/WEBP/TIFF targets while the existing flatten/quantise chains handle
JPG/BMP/GIF.

Sizing (ADR-15): the render size is the intrinsic size (the root
``width``/``height`` attributes) times *scale*; without declared intrinsic
size the render width is 1024 (times *scale*), with the height following the
``viewBox`` aspect ratio (square when there is no usable one).

SVG output (T-022, ADR-16): ``save_svg_container`` wraps a bitmap in a
minimal legal SVG container whose single ``<image>`` element references a
base64 ``data:`` URI of a losslessly encoded PNG (``compress_level=6``, the
value documented by the ``FORMAT_SAVE_PARAMS["SVG"]`` row in
:mod:`imgconv.core.saver`).  The root carries ``width``/``height`` and a
``viewBox`` equal to the pixel size, so the project's own reader
(:func:`rasterize_svg`) resolves exactly that size, and the 8-bit alpha of
alpha-bearing sources survives inside the PNG.  ``passthrough_svg``
implements the SVG -> SVG ``--force`` contract (NFR-09): the source bytes
are copied verbatim -- no rasterise-and-repack, no byte rewriting.  The
NFR-04 scan below guards *rendering* only; a byte copy never interprets the
document, so passthrough does not re-scan.

Security red line (NFR-04): SVGs containing scripts or external resource
references -- anything that is not an internal fragment (``#id``) or an
inline ``data:`` URI -- are rejected before rendering.  svglib itself is
inert (it never executes scripts or fetches URLs); the explicit scan makes
the red line deterministic and testable.  Parse/render failures raise
:class:`DecodeError`; container/passthrough write failures raise
:class:`FileSystemError` / :class:`EncodeError` (FR-08: callers record the
file as ``failed``).
"""

from __future__ import annotations

import base64
import io
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image

from imgconv.core.errors import DecodeError, EncodeError, FileSystemError
from imgconv.core.preprocess import normalize_color_mode

__all__ = [
    "DEFAULT_WIDTH",
    "looks_like_svg",
    "passthrough_svg",
    "rasterize_svg",
    "save_svg_container",
]

#: Render width for SVGs without declared intrinsic size (ADR-15).
DEFAULT_WIDTH = 1024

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

    The standard-library parser resolves the XML encoding from the prolog
    without importing ``lxml`` (which is only loaded lazily by svglib when
    actually rasterising).  Raises DecodeError for malformed XML (FR-08).
    """
    try:
        root = ET.parse(str(path)).getroot()
    except ET.ParseError as exc:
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
    # svglib pulls in lxml and reportlab; keep them off CLI/startup imports.
    from reportlab.graphics import renderPM
    from reportlab.lib.colors import Color
    from svglib.svglib import svg2rlg

    try:
        drawing = svg2rlg(str(path))
    except Exception as exc:  # svglib/lxml internal failures must stay FR-08
        raise DecodeError(path, f"cannot parse SVG: {exc}") from exc
    _size_drawing(drawing, width_attr, height_attr, viewbox_attr, scale)
    try:
        return renderPM.drawToPIL(
            drawing,
            bg=Color(0, 0, 0, alpha=0),
            backend="rlPyCairo",
            backendFmt="RGBA",
        )
    except Exception as exc:  # render failures (incl. huge canvases) stay FR-08
        raise DecodeError(path, f"cannot rasterise SVG: {exc}") from exc


#: Compression level of the PNG embedded in an SVG container (ADR-16).  The
#: value mirrors the ``FORMAT_SAVE_PARAMS["SVG"]`` row in
#: :mod:`imgconv.core.saver` (the table cannot be imported here without a
#: cycle, so the twin values are cross-referenced in both docstrings/tests).
_EMBEDDED_PNG_COMPRESS_LEVEL = 6

#: Namespace every emitted container declares; plain ``href`` (SVG 2
#: spelling, accepted by svglib) keeps the document dependency-free.
_SVG_NS_URI = "http://www.w3.org/2000/svg"


def save_svg_container(img: Image.Image, dst: Path, dpi: int | None = None) -> Path:
    """Write *img* as an SVG container embedding a lossless PNG (T-022, ADR-16).

    The container is a minimal, well-formed SVG document::

        <svg xmlns="http://www.w3.org/2000/svg" width="W" height="H"
             viewBox="0 0 W H">
            <image x="0" y="0" width="W" height="H" href="data:image/png;base64,..."/>
        </svg>

    ``W``/``H`` are the pixel dimensions of *img*, emitted both as the root
    ``width``/``height`` and as the ``viewBox``, so every renderer --
    including the project's own :func:`rasterize_svg` -- resolves the
    intrinsic size to exactly those pixels.  The bitmap is PNG-encoded
    losslessly with :data:`_EMBEDDED_PNG_COMPRESS_LEVEL` and referenced
    through a plain ``href`` data URI.  Alpha-bearing inputs keep their
    8-bit alpha inside the PNG (ADR-16); mode handling follows the shared
    pipeline (:func:`normalize_color_mode`), so palette images with a
    transparency index become RGBA instead of losing their alpha.  ICC
    profiles are not carried into the container (SVG is not an ICC
    passthrough target).

    *dpi* (T-025, FR-14/ADR-18): with ``--dpi`` the embedded PNG carries
    the target DPI in its ``pHYs`` metadata ("SVG 输出经内嵌 PNG 携带",
    ARCHITECTURE.md v1.9) -- the pixel resample itself has already happened
    in the conversion pipeline before the container is written.  ``None``
    (no ``--dpi``) embeds a PNG without DPI metadata, exactly as before.

    Args:
        img: Fully loaded PIL image (any mode).
        dst: Destination ``.svg`` path; missing parent directories are
            created.
        dpi: Target DPI for the embedded PNG's metadata (default ``None``).

    Returns:
        The path written (``dst``).

    Raises:
        FileSystemError: The parent directory of *dst* cannot be created.
        EncodeError: The embedded PNG cannot be serialised or *dst* cannot
            be written.
    """
    dst = Path(dst)
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise FileSystemError(dst, f"cannot create output directory: {exc}") from exc
    img = normalize_color_mode(img)
    width, height = img.size
    buffer = io.BytesIO()
    try:
        # icc_profile=None is explicit: Pillow auto-forwards img.info's
        # profile on PNG save, but SVG is not an ICC passthrough target
        # (ICC_PASSTHROUGH_FORMATS), so the container drops it on purpose.
        save_params: dict[str, object] = {
            "compress_level": _EMBEDDED_PNG_COMPRESS_LEVEL,
            "icc_profile": None,
        }
        if dpi is not None:
            save_params["dpi"] = (int(dpi), int(dpi))
        img.save(buffer, format="PNG", **save_params)
        uri = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
        document = (
            f'<svg xmlns="{_SVG_NS_URI}" width="{width}" height="{height}" '
            f'viewBox="0 0 {width} {height}">'
            f'<image x="0" y="0" width="{width}" height="{height}" href="{uri}"/>'
            "</svg>\n"
        )
        # newline="\n" keeps the bytes identical across platforms.
        dst.write_text(document, encoding="utf-8", newline="\n")
    except (OSError, ValueError) as exc:
        raise EncodeError(dst, f"failed to write SVG container: {exc}") from exc
    return dst


def passthrough_svg(src: Path, dst: Path) -> Path:
    """Copy the SVG file at *src* to *dst* byte for byte (T-022, NFR-09).

    The SVG -> SVG ``--force`` contract (ADR-16/NFR-09): only the bytes are
    copied -- no rasterise-and-repack into a container, no byte rewriting
    (no re-serialisation, no BOM/newline surgery).  Whether the XML is
    well-formed is irrelevant to a byte copy, so no parse happens; the NFR-04
    resource scan guards *rendering* and does not apply here.  The caller
    (``convert_one``) routes only content-detected SVG here, so bitmaps and
    unidentifiable garbage never take this path.

    Args:
        src: Source SVG file.
        dst: Destination path; missing parent directories are created.

    Returns:
        The path written (``dst``).

    Raises:
        FileSystemError: *src* cannot be read or *dst* cannot be written.
    """
    src = Path(src)
    dst = Path(dst)
    try:
        payload = src.read_bytes()
    except OSError as exc:
        raise FileSystemError(src, f"cannot read file: {exc}") from exc
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(payload)
    except OSError as exc:
        raise FileSystemError(dst, f"cannot write file: {exc}") from exc
    return dst
