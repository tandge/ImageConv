"""PDF page probing and rasterization (T-GUI-14, FR-29/AC-45).

``pypdfium2`` is imported lazily inside the helpers so CLI/core code paths
that never touch a PDF never load the native ``pypdfium2_raw`` module.
Each page operation opens and closes its own document/page handles so a
malformed page can never poison later pages, and the source PDF is only
ever read.
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image

from imgconv.core.errors import DecodeError, ParamError

PDF_RENDER_DPI: int = 300
PDF_MAX_PIXELS: int = 89_486_720

# pdfium is not thread-safe; serialize access across GUI background tasks.
_PDFIUM_LOCK = threading.Lock()


def _import_pdfium() -> Any:
    """Import pypdfium2 lazily (never at module import time)."""

    import pypdfium2 as pdfium

    return pdfium


def _safe_close(obj: Any) -> None:
    """Close a pdfium handle, ignoring shutdown errors."""

    close = getattr(obj, "close", None)
    if close is None:
        return
    try:
        close()
    except Exception:
        pass


def _validate_source(src: Path | str) -> Path:
    path = Path(src)
    if not path.is_file():
        raise DecodeError(path, "file not found")
    return path


def _open_document(path: Path) -> Any:
    try:
        pdfium = _import_pdfium()
    except Exception as exc:
        raise DecodeError(path, f"PDF support is not available: {exc}") from exc
    try:
        return pdfium.PdfDocument(str(path))
    except Exception as exc:
        raise DecodeError(path, f"cannot open PDF: {exc}") from exc


def _open_and_count(path: Path) -> tuple[Any, int]:
    doc = _open_document(path)
    try:
        count = int(len(doc))
    except Exception as exc:
        _safe_close(doc)
        raise DecodeError(path, f"cannot open PDF: {exc}") from exc
    if count <= 0:
        _safe_close(doc)
        raise DecodeError(path, "PDF has no pages")
    return doc, count


def _validate_page_index(path: Path, page_index: Any, count: int) -> int:
    if isinstance(page_index, bool) or not isinstance(page_index, int):
        raise ParamError(path, f"invalid PDF page index: {page_index!r}")
    if page_index < 0 or page_index >= count:
        raise ParamError(path, f"PDF page index out of range: {page_index} (pages: {count})")
    return page_index


def _validate_dpi(path: Path, dpi: Any) -> int:
    if isinstance(dpi, bool) or not isinstance(dpi, int) or dpi <= 0:
        raise ParamError(path, f"invalid PDF render dpi: {dpi!r}")
    return dpi


def _open_page(path: Path, doc: Any, page_index: int) -> Any:
    try:
        return doc[page_index]
    except Exception as exc:
        raise DecodeError(path, f"cannot open PDF page: {exc}") from exc


def _get_page_size(path: Path, page: Any) -> tuple[float, float]:
    try:
        width, height = page.get_size()
        width = float(width)
        height = float(height)
    except Exception as exc:
        raise DecodeError(path, f"cannot read PDF page size: {exc}") from exc
    if not (math.isfinite(width) and math.isfinite(height)) or width <= 0 or height <= 0:
        raise DecodeError(path, "invalid PDF page size")
    return width, height


@dataclass(frozen=True)
class _RenderPlan:
    width_px: int
    height_px: int
    effective_dpi: float


def _scaled_dimension(points: float, dpi: float) -> int:
    value = points * dpi / 72.0
    if not math.isfinite(value) or value <= 0:
        return 1
    return max(1, int(round(value)))


def _render_plan(path: Path, width_pt: float, height_pt: float, dpi: int) -> _RenderPlan:
    _validate_dpi(path, dpi)
    try:
        width_px = _scaled_dimension(width_pt, dpi)
        height_px = _scaled_dimension(height_pt, dpi)
    except (OverflowError, ValueError) as exc:
        raise ParamError(path, f"invalid PDF render dpi: {dpi!r}") from exc

    effective_dpi = float(dpi)
    if width_px * height_px > PDF_MAX_PIXELS:
        try:
            scale = math.sqrt(PDF_MAX_PIXELS / float(width_px * height_px))
        except (OverflowError, ValueError) as exc:
            raise ParamError(path, f"invalid PDF render dpi: {dpi!r}") from exc
        effective_dpi = float(dpi) * scale
        while True:
            width_px = _scaled_dimension(width_pt, effective_dpi)
            height_px = _scaled_dimension(height_pt, effective_dpi)
            if width_px * height_px <= PDF_MAX_PIXELS:
                break
            effective_dpi *= 0.999
            if effective_dpi <= 0:
                width_px = height_px = 1
                effective_dpi = max(effective_dpi, 0.0)
                break
    return _RenderPlan(width_px=width_px, height_px=height_px, effective_dpi=effective_dpi)


def _fit_to_plan(raster: Image.Image, plan: _RenderPlan) -> Image.Image:
    """Return an RGB image of the exact planned size, cropping/padding white.

    Takes ownership of ``raster`` (closing it when a new canvas is created).
    """

    if raster.mode != "RGB":
        converted = raster.convert("RGB")
        if converted is not raster:
            raster.close()
            raster = converted
    target = (plan.width_px, plan.height_px)
    if raster.size == target:
        return raster
    canvas = Image.new("RGB", target, (255, 255, 255))
    crop_w = min(target[0], raster.size[0])
    crop_h = min(target[1], raster.size[1])
    if crop_w > 0 and crop_h > 0:
        patch = raster.crop((0, 0, crop_w, crop_h))
        try:
            canvas.paste(patch, (0, 0))
        finally:
            patch.close()
    raster.close()
    return canvas


def probe_pdf(src: Path) -> int:
    """Return the page count of ``src`` without rendering any page."""

    path = _validate_source(src)
    with _PDFIUM_LOCK:
        doc, count = _open_and_count(path)
        try:
            return count
        finally:
            _safe_close(doc)


def page_size_pt(src: Path, page_index: int) -> tuple[float, float]:
    """Return the displayed page size in points for ``page_index``."""

    path = _validate_source(src)
    with _PDFIUM_LOCK:
        doc, count = _open_and_count(path)
        page = None
        try:
            _validate_page_index(path, page_index, count)
            page = _open_page(path, doc, page_index)
            return _get_page_size(path, page)
        finally:
            if page is not None:
                _safe_close(page)
            _safe_close(doc)


def render_pdf_page(src: Path, page_index: int, dpi: int = PDF_RENDER_DPI) -> Image.Image:
    """Rasterize one PDF page to an RGB image on a white background."""

    path = _validate_source(src)
    _validate_dpi(path, dpi)
    if isinstance(page_index, bool) or not isinstance(page_index, int):
        raise ParamError(path, f"invalid PDF page index: {page_index!r}")

    plan: _RenderPlan
    image: Image.Image | None = None
    with _PDFIUM_LOCK:
        doc, count = _open_and_count(path)
        page = None
        bitmap = None
        raster = None
        try:
            _validate_page_index(path, page_index, count)
            page = _open_page(path, doc, page_index)
            width_pt, height_pt = _get_page_size(path, page)
            plan = _render_plan(path, width_pt, height_pt, dpi)
            try:
                bitmap = page.render(scale=plan.effective_dpi / 72.0)
            except Exception as exc:
                raise DecodeError(path, f"cannot render PDF page: {exc}") from exc
            if bitmap is None:
                raise DecodeError(path, "cannot render PDF page")
            try:
                pil_image = bitmap.to_pil()
                raster = pil_image.convert("RGB")
            except Exception as exc:
                raise DecodeError(path, f"cannot render PDF page: {exc}") from exc
            _safe_close(bitmap)
            bitmap = None
            image = _fit_to_plan(raster, plan)
            raster = None
        finally:
            if raster is not None:
                raster.close()
            if bitmap is not None:
                _safe_close(bitmap)
            if page is not None:
                _safe_close(page)
            _safe_close(doc)

    image.info["dpi"] = (plan.effective_dpi, plan.effective_dpi)
    return image
