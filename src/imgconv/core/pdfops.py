"""PDF output (T-021, ARCHITECTURE.md section 4 / ADR-17).

``save_pdf`` writes one single-page PDF and ``merge_pdf`` streams an
iterable of images into a single multi-page PDF (``--pdf-merge``).  Every
page is written by Pillow's built-in PDF encoder; the page resolution
defaults to ``72.0`` (one PDF point equals one pixel, page size = pixel
size, ADR-17), and the *dpi* parameter (T-025, FR-14/ADR-18) carries the
``--dpi`` target: the page physical size becomes pixels / dpi inches.
RGB only: alpha-carrying sources are composited onto the default
background first (PRD FR-03; the converter already flattens with the
configured ``--bg`` before reaching here, so the in-module fallback covers
direct callers).  ICC profiles are dropped (``PDF`` is not an
ICC-passthrough target, ADR-17) and ``-q`` / ``--lossless`` never reach
the encoder (PRD 4.2: accepted, ignored).

``merge_pdf`` keeps at most one page image in memory at a time (NFR-02):
the first image creates the document and every following image is appended
incrementally (``append=True`` re-writes the live page tree), so a lazy
generator feeding the iterable is consumed strictly page by page.  Page
order equals iteration order -- the caller collects pages in filename
order (ARCHITECTURE.md section 3; ``--frames all`` expansions arrive in
frame order from :func:`imgconv.core.converter.iter_pdf_pages`).  With
*dpi* every page's physical size is computed from **its own** pixel size
(ARCHITECTURE.md v1.9: ``--pdf-merge`` 各页按各自像素 ÷ 目标 DPI 独立计算).
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from PIL import Image

from imgconv.core.errors import EncodeError, FileSystemError, ParamError
from imgconv.core.preprocess import ALPHA_MODES, flatten_alpha, normalize_color_mode

__all__ = ["merge_pdf", "merge_pdf_pages", "save_pdf"]

#: Default page resolution: 72 dpi makes one PDF point equal one pixel, so
#: the page is the image's pixel size (ADR-17).  This mirrors the ``PDF``
#: row of ``FORMAT_SAVE_PARAMS`` (saver.py); pdfops is the implementing
#: entry point for that row, exactly as gifops implements the ``GIF`` row.
#: T-025 (FR-14/ADR-18): callers pass the ``--dpi`` target here, and the
#: page physical size becomes pixels / dpi.
_RESOLUTION = 72.0


def _prepare_page(img: Image.Image) -> Image.Image:
    """Return *img* as an RGB PDF page, compositing alpha onto white.

    Colour normalisation runs first so P-mode images with a transparency
    index become real RGBA (an alpha source, PRD FR-03) instead of losing
    their transparency to a silent ``P -> RGB`` conversion.  Opaque inputs
    come back as plain RGB.
    """
    img = normalize_color_mode(img)
    if img.mode in ALPHA_MODES:
        return flatten_alpha(img)  # default background (FR-03)
    return img


def _ensure_parent_dir(dst: Path) -> None:
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise FileSystemError(dst, f"cannot create output directory: {exc}") from exc


def save_pdf(img: Image.Image, dst: Path, dpi: float = _RESOLUTION) -> Path:
    """Save *img* as a single-page PDF (page = pixels / *dpi*, ADR-17/ADR-18).

    The page is written in RGB: alpha-carrying inputs are composited onto
    the default background (white) here, while the conversion pipeline
    flattens onto the configured ``--bg`` before calling.  ICC profiles
    are dropped; encoder quality options do not apply.  *dpi* defaults to
    72 (one point per pixel); with ``--dpi`` the caller passes the target
    DPI so the page physical size becomes pixels / dpi inches (T-025,
    FR-14: print size stays constant across the resample).

    Args:
        img: Image to embed as the only page.
        dst: Destination PDF path (parent directories are created).
        dpi: Page resolution in DPI (default 72; ``--dpi`` target).

    Returns:
        *dst* (the written path).

    Raises:
        FileSystemError: The parent directory of *dst* cannot be created.
        EncodeError: Pillow fails to encode or write the document.
    """
    dst = Path(dst)
    _ensure_parent_dir(dst)
    page = _prepare_page(img)
    try:
        page.save(dst, format="PDF", resolution=float(dpi))
    except (OSError, ValueError) as exc:
        raise EncodeError(dst, f"failed to save PDF: {exc}") from exc
    return dst


def merge_pdf(images: Iterable[Image.Image], dst: Path, dpi: float = _RESOLUTION) -> Path:
    """Merge *images* into one multi-page PDF at *dst* (``--pdf-merge``).

    Every image becomes exactly one page, in iteration order; page
    preparation matches :func:`save_pdf`.  The iterable may be a lazy
    generator: pages are consumed one at a time and appended incrementally,
    so no more than one source image is resident in memory at any moment
    (NFR-02).  The caller is responsible for the page order (filename
    sort, including ``--frames all`` expansions in frame order).  *dpi*
    defaults to 72; with ``--dpi`` the caller passes the target DPI and
    each page's physical size is computed independently from **its own**
    pixel size (ARCHITECTURE.md v1.9: 各页按各自像素 ÷ 目标 DPI 独立计算).

    Args:
        images: Images to embed, one page each, in target page order.
        dst: Destination PDF path (parent directories are created).
        dpi: Page resolution in DPI (default 72; ``--dpi`` target).

    Returns:
        *dst* (the written path).

    Raises:
        ParamError: *images* is empty (a zero-page PDF is not a document).
        FileSystemError: The parent directory of *dst* cannot be created.
        EncodeError: Pillow fails to encode or write the document.
    """
    dst = Path(dst)
    resolution = float(dpi)
    iterator = iter(images)
    first = next(iterator, None)
    if first is None:
        raise ParamError(dst, "merge_pdf requires at least one image")
    _ensure_parent_dir(dst)
    try:
        _prepare_page(first).save(dst, format="PDF", resolution=resolution)
        for img in iterator:
            _prepare_page(img).save(dst, format="PDF", append=True, resolution=resolution)
    except (OSError, ValueError) as exc:
        raise EncodeError(dst, f"failed to save PDF: {exc}") from exc
    return dst


def merge_pdf_pages(pages: Iterable[tuple[Image.Image, float]], dst: Path) -> Path:
    """Merge ``(image, resolution_dpi)`` pages into one PDF at *dst* (T-GUI-00).

    Section 4 GUI contract (v1.12): each pair contributes exactly one page in
    iteration order and carries its own resolution, so a page's physical size
    is its pixel size divided by that page's ``resolution_dpi`` (the per-page
    equivalent of ``--dpi``).  The first page creates the document and every
    following page is appended incrementally (``append=True``); the iterable
    is consumed lazily one page at a time, so at most one page image is
    resident in memory (NFR-02).  Page preparation matches :func:`save_pdf`
    (RGB, alpha composited onto white).  Invisible text layers are appended by
    the caller afterwards via :func:`imgconv.core.pdflayer.add_invisible_text_layer`.

    Args:
        pages: Iterable of ``(image, resolution_dpi)`` pairs in page order.
        dst: Destination PDF path (parent directories are created).

    Returns:
        *dst* (the written path).

    Raises:
        ParamError: *pages* is empty (a zero-page PDF is not a document).
        FileSystemError: The parent directory of *dst* cannot be created.
        EncodeError: Pillow fails to encode or write the document.
    """
    dst = Path(dst)
    iterator = iter(pages)
    first = next(iterator, None)
    if first is None:
        raise ParamError(dst, "merge_pdf_pages requires at least one page")
    _ensure_parent_dir(dst)
    try:
        first_img, first_resolution = first
        _prepare_page(first_img).save(dst, format="PDF", resolution=float(first_resolution))
        for img, resolution in iterator:
            _prepare_page(img).save(dst, format="PDF", append=True, resolution=float(resolution))
    except (OSError, ValueError) as exc:
        raise EncodeError(dst, f"failed to save PDF: {exc}") from exc
    return dst
