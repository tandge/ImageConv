"""OCR layout restoration and editable Word export (T-GUI-15, FR-30/AC-46).

``python-docx`` is imported lazily inside the rendering helpers so CLI and
core code paths that never export Word never load ``docx``/``lxml``
(ADR-39/ADR-40).  OCR reuses exactly the FR-22 pipeline:
``converter.prepare_page`` (including the FR-15 scan switches and FR-14 DPI
resampling) followed by ``ocrops.get_ocr_engine`` / ``OcrEngine.recognize``
on the final raster.  The output contains native editable paragraphs and
tables plus cropped illustration/photo/chart regions restored as Word
pictures at approximate original positions; the page itself is never
embedded as a background image or screenshot.
"""

from __future__ import annotations

import io
import math
import os
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from imgconv.core import batch, converter, ocrops, pdfimport
from imgconv.core.converter import ConvertOptions, FileRecord
from imgconv.core.dpiops import resolve_src_dpi
from imgconv.core.errors import OcrError

__all__ = [
    "DocxExportResult",
    "TABLE_FALLBACK_WARNING",
    "export_docx_item",
    "export_merged_docx",
]

#: Non-fatal degradation detail when a table cannot be restored natively.
TABLE_FALLBACK_WARNING = "表格识别失败,已降级为普通文本段落"

#: Word's usable page range (0.25in .. 22in) in PostScript points.
_MIN_PAGE_PT = 18.0
_MAX_PAGE_PT = 1584.0
_A4_SHORT_PT = 210.0 * 72.0 / 25.4
_A4_LONG_PT = 297.0 * 72.0 / 25.4
_FONT_MIN_PT = 6.0
_FONT_MAX_PT = 72.0
_TABLE_MIN_SCORE = 0.5
_GRID_HORIZONTAL_COVERAGE = 0.5
_GRID_VERTICAL_COVERAGE = 0.5
_TEXT_COLUMN_MIN_BOXES = 3
_TEXT_COLUMN_MIN_ASPECT = 2.5

#: Image/figure region detection (issue #94).  Non-text content is anything
#: dark or colourful outside OCR text boxes and detected table grids; a
#: large, densely closed connected region is treated as an illustration.
_IMAGE_DARK_LEVEL = 190
_IMAGE_CHROMA_LEVEL = 35
_IMAGE_SATURATION_LEVEL = 45
_IMAGE_MIN_FILL_RATIO = 0.5
_IMAGE_MIN_ACTIVITY_RATIO = 0.55
_IMAGE_MAX_AREA_RATIO = 0.6
_TABLE_WHITE_LEVEL = 225
_TABLE_MIN_WHITE_RATIO = 0.45

_ORIGINAL_GET_OCR_ENGINE = ocrops.get_ocr_engine


def prepare_page(src: Path, opts: ConvertOptions):
    """Indirection for core ``prepare_page`` (test spies may patch either)."""
    return converter.prepare_page(src, opts)


def get_ocr_engine(ocr_lang: str, model_dir: Path | None = None):
    """Indirection for the FR-22 engine factory (all test spies honoured).

    Existing equivalence helpers patch the imported aliases on converter,
    guiops and batch; a fresh spy may patch ``ocrops.get_ocr_engine`` or
    this module's own wrapper.  Whichever alias was patched wins.
    """

    from imgconv.core import guiops as guiops_module

    for module in (converter, guiops_module, batch, ocrops):
        candidate = getattr(module, "get_ocr_engine", None)
        if candidate is not None and candidate is not _ORIGINAL_GET_OCR_ENGINE:
            return candidate(ocr_lang, model_dir)
    return _ORIGINAL_GET_OCR_ENGINE(ocr_lang, model_dir)


def resolve_conflict(dst: Path, overwrite: bool = False) -> Path:
    """Indirection for core ``batch.resolve_conflict``."""
    return batch.resolve_conflict(dst, overwrite=overwrite)


def page_size_pt(src: Path, page_index: int) -> tuple[float, float]:
    """Indirection for ``pdfimport.page_size_pt`` (test spies may patch either)."""
    return pdfimport.page_size_pt(src, page_index)


@dataclass
class DocxExportResult:
    """Outcome of a Word export (ARCHITECTURE.md section 4, FR-30).

    ``dst`` is the Word file that actually landed on disk (``None`` when no
    page succeeded); ``pages`` is the number of successful pages written
    (one per item, ``0`` without a deliverable); ``records`` matches the
    input items in order and length; ``warnings`` aggregates non-fatal
    degradation details (table restoration fallback, ...).
    """

    dst: Path | None
    pages: int
    records: list[FileRecord]
    warnings: list[str]


@dataclass(frozen=True)
class _BoxLayout:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    score: float

    @property
    def center_x(self) -> float:
        return (self.x0 + self.x1) / 2.0

    @property
    def center_y(self) -> float:
        return (self.y0 + self.y1) / 2.0

    @property
    def height(self) -> float:
        return max(0.0, self.y1 - self.y0)


@dataclass
class _Row:
    boxes: list[_BoxLayout]

    @property
    def min_x(self) -> float:
        return min(box.x0 for box in self.boxes)

    @property
    def min_y(self) -> float:
        return min(box.y0 for box in self.boxes)

    @property
    def max_x(self) -> float:
        return max(box.x1 for box in self.boxes)

    @property
    def max_y(self) -> float:
        return max(box.y1 for box in self.boxes)

    @property
    def center_y(self) -> float:
        return sum(box.center_y for box in self.boxes) / len(self.boxes)

    @property
    def height(self) -> float:
        return max((box.height for box in self.boxes), default=0.0)


@dataclass(frozen=True)
class _DetectedTable:
    """A table grid reconstructed from drawn horizontal/vertical lines."""

    x_lines: tuple[float, ...]
    row_bounds: tuple[tuple[float, float], ...]
    row_spans: tuple[tuple[tuple[int, int], ...], ...]
    left: float
    right: float
    top: float
    bottom: float


@dataclass(frozen=True)
class _ImageRegion:
    """A cropped illustration/photo/chart region restored as a Word picture."""

    x0: int
    y0: int
    x1: int
    y1: int
    data: bytes

    @property
    def width(self) -> int:
        return max(0, self.x1 - self.x0)

    @property
    def height(self) -> int:
        return max(0, self.y1 - self.y0)


@dataclass(frozen=True)
class _PagePlan:
    width_px: int
    height_px: int
    width_pt: float
    height_pt: float
    boxes: tuple[_BoxLayout, ...]
    table: _DetectedTable | None = None
    images: tuple[_ImageRegion, ...] = ()


def _elapsed_ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


def _safe_float(value: object, default: float) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default


def _raster_size(raster: object) -> tuple[int, int]:
    size = getattr(raster, "size", None)
    try:
        if size is not None and len(size) == 2:
            return int(size[0]), int(size[1])
    except (TypeError, ValueError, IndexError):
        pass
    width = int(getattr(raster, "width", 0) or 0)
    height = int(getattr(raster, "height", 0) or 0)
    return width, height


def _safe_close_raster(raster: object) -> None:
    close = getattr(raster, "close", None)
    if close is None:
        return
    try:
        close()
    except Exception:
        pass


def _extract_boxes(raw_boxes: Sequence[object]) -> list[_BoxLayout]:
    layouts: list[_BoxLayout] = []
    for raw in raw_boxes:
        text = str(getattr(raw, "text", "") or "").strip()
        if not text:
            continue
        raw_score = getattr(raw, "score", 1.0)
        score = _safe_float(raw_score, 0.0)
        points = getattr(raw, "points", ()) or ()
        xs: list[float] = []
        ys: list[float] = []
        for point in points:
            try:
                px = float(point[0])  # type: ignore[index]
                py = float(point[1])  # type: ignore[index]
            except (TypeError, ValueError, IndexError):
                continue
            if math.isfinite(px) and math.isfinite(py):
                xs.append(px)
                ys.append(py)
        if xs and ys:
            x0, x1 = min(xs), max(xs)
            y0, y1 = min(ys), max(ys)
        else:
            x0 = y0 = 0.0
            x1 = y1 = 0.0
        layouts.append(_BoxLayout(text=text, x0=x0, y0=y0, x1=x1, y1=y1, score=score))
    return layouts


def _line_centers(projection: Sequence[float], threshold: float, gap: int = 2) -> list[float]:
    """Centres of projection runs whose coverage reaches *threshold*."""
    runs: list[list[tuple[int, float]]] = []
    current: list[tuple[int, float]] = []
    last_index: int | None = None
    for index, raw in enumerate(projection):
        value = float(raw)
        if value < threshold:
            continue
        if last_index is not None and index - last_index > gap:
            runs.append(current)
            current = []
        current.append((index, value))
        last_index = index
    if current:
        runs.append(current)
    centers: list[float] = []
    for run in runs:
        total = sum(weight for _position, weight in run)
        if total > 0:
            centers.append(sum(position * weight for position, weight in run) / total)
    return centers


def _cluster_positions(positions: Sequence[float], tolerance: float) -> list[float]:
    ordered = sorted(positions)
    clusters: list[list[float]] = []
    for position in ordered:
        if clusters and position - clusters[-1][-1] <= tolerance:
            clusters[-1].append(position)
        else:
            clusters.append([position])
    return [sum(cluster) / len(cluster) for cluster in clusters]


def _grid_from_region(
    horizontal: object, vertical: object, left: int, top: int, width: int, height: int
) -> _DetectedTable | None:
    """Recover row/column boundaries from a connected table-line region."""
    hor_region = horizontal[top : top + height, left : left + width]  # type: ignore[index]
    hor_projection = (hor_region > 0).sum(axis=1)  # type: ignore[operator]
    hor_threshold = max(1, int(round(_GRID_HORIZONTAL_COVERAGE * width)))
    y_centers = [float(top + center) for center in _line_centers(hor_projection, hor_threshold)]
    if len(y_centers) < 2:
        return None

    row_bounds: list[tuple[float, float]] = []
    row_x_positions: list[list[float]] = []
    for y0, y1 in zip(y_centers, y_centers[1:]):
        top_i = int(round(y0))
        bottom_i = int(round(y1))
        if bottom_i - top_i < 3:
            return None
        segment = vertical[top_i + 1 : bottom_i, left : left + width]  # type: ignore[index]
        if segment.shape[0] < 2:
            return None
        col_projection = (segment > 0).sum(axis=0)  # type: ignore[operator]
        ver_threshold = max(1, int(math.ceil(_GRID_VERTICAL_COVERAGE * segment.shape[0])))
        xs = [float(left + center) for center in _line_centers(col_projection, ver_threshold)]
        if len(xs) < 2:
            return None
        row_bounds.append((y0, y1))
        row_x_positions.append(xs)

    x_tolerance = max(3.0, 0.008 * float(width))
    all_x = [x for row in row_x_positions for x in row]
    base_x = _cluster_positions(all_x, x_tolerance)
    if len(base_x) < 3:
        return None
    if any(base_x[index + 1] - base_x[index] < 2.0 for index in range(len(base_x) - 1)):
        return None
    last_index = len(base_x) - 1
    row_spans: list[tuple[tuple[int, int], ...]] = []
    for xs in row_x_positions:
        indices = sorted(
            {min(range(len(base_x)), key=lambda index, px=x: abs(px - base_x[index])) for x in xs}
        )
        if not indices:
            return None
        if indices[0] != 0:
            indices.insert(0, 0)
        if indices[-1] != last_index:
            indices.append(last_index)
        if len(indices) < 2:
            return None
        spans = tuple((indices[index], indices[index + 1]) for index in range(len(indices) - 1))
        if any(start >= end for start, end in spans):
            return None
        row_spans.append(spans)

    return _DetectedTable(
        x_lines=tuple(base_x),
        row_bounds=tuple(row_bounds),
        row_spans=tuple(row_spans),
        left=base_x[0],
        right=base_x[-1],
        top=y_centers[0],
        bottom=y_centers[-1],
    )


def _detect_table_grid(raster: object) -> _DetectedTable | None:
    """Detect a drawn table grid in *raster* via adaptive line morphology.

    Returns ``None`` (never raises) when OpenCV is unavailable, the raster is
    blank, or no plausible multi-row/multi-column grid exists.  The caller
    keeps the legacy OCR-geometry table heuristic as its fallback.
    """
    try:
        import cv2
        import numpy as np

        convert = getattr(raster, "convert", None)
        if convert is None:
            return None
        gray = np.asarray(convert("L"), dtype=np.uint8)
        if gray.ndim != 2 or gray.size == 0:
            return None
        if int(gray.max()) - int(gray.min()) < 16:
            return None
        height, width = gray.shape
        _, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
        if float(binary.mean()) > 0.6 * 255.0:
            return None

        hor_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (max(15, width // 30), 1))
        ver_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(15, height // 30)))
        horizontal = cv2.morphologyEx(binary, cv2.MORPH_OPEN, hor_kernel)
        vertical = cv2.morphologyEx(binary, cv2.MORPH_OPEN, ver_kernel)
        grid = cv2.bitwise_or(horizontal, vertical)
        grid = cv2.dilate(grid, np.ones((3, 3), dtype=np.uint8), iterations=1)
        count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(grid, connectivity=8)
        candidates: list[tuple[int, int, int, int, int]] = []
        for label in range(1, count):
            left, top, w, h = (int(value) for value in stats[label][:4])
            if w < 20 or h < 20:
                continue
            candidates.append((w * h, left, top, w, h))
        candidates.sort(reverse=True)
        for _area, left, top, w, h in candidates:
            table = _grid_from_region(horizontal, vertical, left, top, w, h)
            if table is None:
                continue
            if _table_region_is_paper_like(gray, table):
                return table
    except Exception:
        return None
    return None


def _table_region_is_paper_like(gray: object, table: _DetectedTable) -> bool:
    """Reject photo/textured blocks whose edges mimic a table grid.

    A real ruled table is dark lines over a mostly white paper background;
    high-coverage photographic content produces grid-like edges but is not
    mostly white.
    """

    try:
        height, width = gray.shape[:2]  # type: ignore[attr-defined]
        x0 = max(0, int(math.floor(table.left)))
        y0 = max(0, int(math.floor(table.top)))
        x1 = min(width, int(math.ceil(table.right)))
        y1 = min(height, int(math.ceil(table.bottom)))
        if x1 <= x0 or y1 <= y0:
            return False
        region = gray[y0:y1, x0:x1]  # type: ignore[index]
        return float((region >= _TABLE_WHITE_LEVEL).mean()) >= _TABLE_MIN_WHITE_RATIO
    except Exception:
        return False


def _image_activity_mask(rgb: object, boxes: Sequence[_BoxLayout], table: _DetectedTable | None):
    """Return a boolean array of non-text image activity and the gray image."""
    import cv2
    import numpy as np

    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)  # type: ignore[arg-type]
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)  # type: ignore[arg-type]
    height, width = gray.shape[:2]
    chroma = rgb.max(axis=2).astype(np.int16) - rgb.min(axis=2)  # type: ignore[attr-defined]
    activity = (
        (gray < _IMAGE_DARK_LEVEL)
        | (chroma > _IMAGE_CHROMA_LEVEL)
        | (hsv[:, :, 1] > _IMAGE_SATURATION_LEVEL)
    )
    excluded = np.zeros((height, width), dtype=bool)
    for box in boxes:
        x0 = max(0, min(width, int(math.floor(box.x0)) - 2))
        y0 = max(0, min(height, int(math.floor(box.y0)) - 2))
        x1 = max(0, min(width, int(math.ceil(box.x1)) + 3))
        y1 = max(0, min(height, int(math.ceil(box.y1)) + 3))
        if x1 > x0 and y1 > y0:
            excluded[y0:y1, x0:x1] = True
    if table is not None:
        x0 = max(0, min(width, int(math.floor(table.left)) - 2))
        y0 = max(0, min(height, int(math.floor(table.top)) - 2))
        x1 = max(0, min(width, int(math.ceil(table.right)) + 3))
        y1 = max(0, min(height, int(math.ceil(table.bottom)) + 3))
        if x1 > x0 and y1 > y0:
            excluded[y0:y1, x0:x1] = True
    return activity & ~excluded, gray


def _absorb_boxes_into_region(
    bounds: tuple[int, int, int, int],
    boxes: Sequence[_BoxLayout],
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    """Grow a region to include OCR boxes centred inside it (chart labels)."""
    x0, y0, x1, y1 = bounds
    changed = True
    while changed:
        changed = False
        for box in boxes:
            if not (x0 <= box.center_x <= x1 and y0 <= box.center_y <= y1):
                continue
            nx0 = max(0, min(x0, int(math.floor(box.x0)) - 1))
            ny0 = max(0, min(y0, int(math.floor(box.y0)) - 1))
            nx1 = min(width, max(x1, int(math.ceil(box.x1)) + 2))
            ny1 = min(height, max(y1, int(math.ceil(box.y1)) + 2))
            if (nx0, ny0, nx1, ny1) != (x0, y0, x1, y1):
                x0, y0, x1, y1 = nx0, ny0, nx1, ny1
                changed = True
    return x0, y0, x1, y1


def _detect_image_bounds(
    raster: object, boxes: Sequence[_BoxLayout], table: _DetectedTable | None
) -> list[tuple[int, int, int, int]]:
    """Detect illustration/photo/chart rectangles in *raster*.

    OCR text boxes and detected table grids are masked out; remaining dark
    or colourful pixels are morphologically closed and large, densely filled
    connected components become image regions.  Never raises.
    """
    try:
        import cv2
        import numpy as np

        convert = getattr(raster, "convert", None)
        if convert is None:
            return []
        rgb = np.asarray(convert("RGB"), dtype=np.uint8)
        if rgb.ndim != 3 or rgb.size == 0:
            return []
        height, width = rgb.shape[:2]
        activity, _gray = _image_activity_mask(rgb, boxes, table)
        if not bool(activity.any()):
            return []
        kernel_size = max(9, int(round(min(height, width) * 0.02)) // 2 * 2 + 1)
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (kernel_size, kernel_size))
        closed = cv2.morphologyEx(activity.astype(np.uint8) * 255, cv2.MORPH_CLOSE, kernel)
        count, labels, stats, _centroids = cv2.connectedComponentsWithStats(closed, connectivity=8)
        page_area = float(width * height)
        min_side = max(20, int(round(min(height, width) * 0.04)))
        min_area = max(1600.0, 0.01 * page_area)
        bounds: list[tuple[int, int, int, int]] = []
        for label in range(1, count):
            left, top, w, h, area = (int(value) for value in stats[label][:5])
            if w < min_side or h < min_side:
                continue
            bbox_area = float(w * h)
            if bbox_area < min_area or bbox_area > _IMAGE_MAX_AREA_RATIO * page_area:
                continue
            if area / bbox_area < _IMAGE_MIN_FILL_RATIO:
                continue
            component = labels[top : top + h, left : left + w] == label
            active = activity[top : top + h, left : left + w] & component
            ys, xs = np.where(active)
            if len(xs) == 0:
                continue
            candidate = (
                left + int(xs.min()),
                top + int(ys.min()),
                left + int(xs.max()) + 1,
                top + int(ys.max()) + 1,
            )
            cx0, cy0, cx1, cy1 = candidate
            candidate_activity = float(activity[cy0:cy1, cx0:cx1].mean())
            if candidate_activity < _IMAGE_MIN_ACTIVITY_RATIO:
                continue
            candidate = _absorb_boxes_into_region(candidate, boxes, width, height)
            x0, y0, x1, y1 = candidate
            expanded_area = float((x1 - x0) * (y1 - y0))
            if expanded_area > _IMAGE_MAX_AREA_RATIO * page_area:
                continue
            bounds.append(candidate)
        bounds.sort(key=lambda value: (value[1], value[0]))
        return bounds
    except Exception:
        return []


def _extract_page_images(
    raster: object, boxes: Sequence[_BoxLayout], table: _DetectedTable | None
) -> tuple[_ImageRegion, ...]:
    """Crop detected image regions from *raster* into PNG bytes."""
    bounds = _detect_image_bounds(raster, boxes, table)
    if not bounds:
        return ()
    regions: list[_ImageRegion] = []
    for x0, y0, x1, y1 in bounds:
        try:
            crop = raster.crop((x0, y0, x1, y1))  # type: ignore[attr-defined]
            buffer = io.BytesIO()
            crop.save(buffer, format="PNG")
            data = buffer.getvalue()
        except Exception:
            continue
        if not data:
            continue
        regions.append(_ImageRegion(x0=x0, y0=y0, x1=x1, y1=y1, data=data))
    return tuple(regions)


def _drop_boxes_inside_images(
    boxes: Sequence[_BoxLayout], images: Sequence[_ImageRegion]
) -> list[_BoxLayout]:
    if not images:
        return list(boxes)
    kept: list[_BoxLayout] = []
    for box in boxes:
        if any(
            image.x0 <= box.center_x <= image.x1 and image.y0 <= box.center_y <= image.y1
            for image in images
        ):
            continue
        kept.append(box)
    return kept


def _horizontal_overlap_ratio(box: _BoxLayout, other: _BoxLayout) -> float:
    """Return the horizontal overlap relative to the narrower box width."""
    overlap = min(box.x1, other.x1) - max(box.x0, other.x0)
    if overlap <= 0.0:
        return 0.0
    min_width = min(box.x1 - box.x0, other.x1 - other.x0)
    if min_width <= 0.0:
        return 1.0
    return overlap / min_width


def _cluster_rows(boxes: Sequence[_BoxLayout]) -> list[_Row]:
    """Group boxes into visual rows, keeping wrapped lines separate.

    Boxes sharing a row are side-by-side fragments (table cells, column
    pieces) and therefore horizontally disjoint.  On skewed phone photos the
    padded boxes of two wrapped lines can overlap vertically by half a box
    height or more while covering the same x range; merging them by x0 puts
    the continuation line before its first line.  Horizontally overlapping
    boxes are therefore kept in separate rows.
    """
    ordered = sorted(boxes, key=lambda box: (box.center_y, box.x0))
    row_boxes: list[list[_BoxLayout]] = []
    row_centers: list[float] = []
    row_heights: list[float] = []
    for box in ordered:
        center = box.center_y
        height = box.height
        target: int | None = None
        for index in range(len(row_boxes) - 1, -1, -1):
            candidate = row_boxes[index]
            if any(_horizontal_overlap_ratio(box, other) > 0.25 for other in candidate):
                continue
            cand_min = min(item.y0 for item in candidate)
            cand_max = max(item.y1 for item in candidate)
            overlap = min(cand_max, box.y1) - max(cand_min, box.y0)
            min_height = min(height, row_heights[index])
            same_band = (min_height > 0 and overlap >= 0.5 * min_height) or abs(
                center - row_centers[index]
            ) <= 0.35 * max(height, row_heights[index], 1.0)
            if same_band:
                target = index
                break
        if target is None:
            row_boxes.append([box])
            row_centers.append(center)
            row_heights.append(height)
        else:
            row_boxes[target].append(box)
            count = len(row_boxes[target])
            row_centers[target] += (center - row_centers[target]) / count
            row_heights[target] = max(row_heights[target], height)
    rows = [_Row(sorted(row, key=lambda box: (box.x0, box.y0))) for row in row_boxes]
    rows.sort(key=lambda row: (row.min_y, row.center_y, row.min_x))
    return rows


def _is_wide_char(char: str) -> bool:
    code = ord(char)
    return (
        0x3000 <= code <= 0x303F
        or 0x3040 <= code <= 0x30FF
        or 0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xAC00 <= code <= 0xD7AF
        or 0xF900 <= code <= 0xFAFF
        or 0xFF00 <= code <= 0xFFEF
    )


def _concat_texts(texts: Sequence[str]) -> str:
    joined = ""
    for raw in texts:
        text = raw.strip()
        if not text:
            continue
        if not joined:
            joined = text
            continue
        before = joined[-1]
        after = text[0]
        if before.isspace() or after.isspace() or _is_wide_char(before) or _is_wide_char(after):
            joined += text
        else:
            joined += " " + text
    return joined


def _join_row_text(row: _Row) -> str:
    return _concat_texts([box.text for box in row.boxes])


def _row_height_px(row: _Row) -> float:
    heights = [box.height for box in row.boxes]
    if not heights:
        return 0.0
    return sum(heights) / len(heights)


def _row_box_height_pt(row: _Row, page: _PagePlan) -> float:
    scale = page.height_pt / max(float(page.height_px), 1.0)
    return _row_height_px(row) * scale


def _font_size_for_row(row: _Row, page: _PagePlan) -> float:
    """Estimate a point size from the row box, constrained by text density.

    OCR boxes often include line padding, so box height overstates the glyph
    em size (a single-line CJK row is commonly ~1.3x its font size).  The
    row's horizontal extent divided by its rendered width units gives the em
    size that keeps the text within its original span; take the smaller
    estimate so lines neither grow taller nor re-wrap outside the layout.
    """
    height_size = _row_box_height_pt(row, page)
    units = _text_width_units(_join_row_text(row))
    width_size = _x_to_pt(page, row.max_x - row.min_x) / units if units > 0 else height_size
    size = min(height_size, width_size)
    return min(_FONT_MAX_PT, max(_FONT_MIN_PT, size))


def _apply_run_font(run: object, size_pt: float) -> None:
    """Approximate Latin/East-Asian fonts and clamped point size."""

    try:
        from docx.oxml.ns import qn
        from docx.shared import Pt

        run.font.name = "Calibri"  # type: ignore[attr-defined]
        run.font.size = Pt(size_pt)  # type: ignore[attr-defined]
        rpr = run._element.get_or_add_rPr()  # type: ignore[attr-defined]
        rfonts = rpr.get_or_add_rFonts()
        rfonts.set(qn("w:eastAsia"), "宋体")
    except Exception:
        # Styling is approximate; never fail an export over it.
        pass


def _y_to_pt(page: _PagePlan, y_px: float) -> float:
    scale = page.height_pt / max(float(page.height_px), 1.0)
    return y_px * scale


def _x_to_pt(page: _PagePlan, x_px: float) -> float:
    scale = page.width_pt / max(float(page.width_px), 1.0)
    return x_px * scale


def _emit_row(doc: object, row: _Row, page: _PagePlan, prev_bottom_pt: float) -> float:
    from docx.shared import Pt

    paragraph = doc.add_paragraph()  # type: ignore[attr-defined]
    fmt = paragraph.paragraph_format
    left_pt = max(0.0, _x_to_pt(page, row.min_x))
    top_pt = max(0.0, _y_to_pt(page, row.min_y))
    fmt.left_indent = Pt(left_pt)
    fmt.space_before = Pt(max(0.0, top_pt - prev_bottom_pt))
    fmt.space_after = Pt(0)
    text = _join_row_text(row)
    font_size = _font_size_for_row(row, page)
    if text:
        run = paragraph.add_run(text)
        _apply_run_font(run, font_size)
    fmt.line_spacing = Pt(max(font_size, _row_box_height_pt(row, page)))
    return max(prev_bottom_pt, _y_to_pt(page, row.max_y))


def _emit_rows_as_paragraphs(
    doc: object, rows: Sequence[_Row], page: _PagePlan, prev_bottom_pt: float
) -> float:
    bottom = prev_bottom_pt
    for row in rows:
        bottom = _emit_row(doc, row, page, bottom)
    return bottom


def _alignment_tolerance(page: _PagePlan) -> float:
    return max(8.0, 0.04 * float(page.width_px))


def _row_is_tabular(row: _Row) -> bool:
    """True when *row*'s boxes look like separate cells, not word spans."""
    if len(row.boxes) < 2:
        return False
    heights = [box.height for box in row.boxes if box.height > 0]
    average_height = sum(heights) / len(heights) if heights else 1.0
    threshold = max(4.0, 0.5 * average_height)
    ordered = sorted(row.boxes, key=lambda box: box.x0)
    for left, right in zip(ordered, ordered[1:]):
        if right.x0 - left.x1 < threshold:
            return False
    return True


def _rows_are_tabular(rows: Sequence[_Row]) -> bool:
    return all(_row_is_tabular(row) for row in rows)


def _median(values: Sequence[float]) -> float:
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


def _x_interval_columns(boxes: Sequence[_BoxLayout], slack: float) -> list[list[_BoxLayout]]:
    ordered = sorted(boxes, key=lambda box: (box.x0, box.x1))
    columns: list[list[_BoxLayout]] = []
    bounds: list[list[float]] = []
    for box in ordered:
        if bounds and box.x0 <= bounds[-1][1] + slack:
            bounds[-1][1] = max(bounds[-1][1], box.x1)
            columns[-1].append(box)
        else:
            bounds.append([box.x0, box.x1])
            columns.append([box])
    return columns


def _detect_text_columns(boxes: Sequence[_BoxLayout]) -> list[list[_BoxLayout]] | None:
    """Detect side-by-side prose columns without a drawn table grid.

    Two-column articles alternate OCR boxes across two x ranges, which the
    legacy cell-alignment heuristic mistakes for a table.  Real table rows
    are separated by vertical whitespace, whereas prose columns stack lines
    densely from top to bottom; require dense vertical flow and a clear
    gutter before treating x-clusters as running-text columns.
    """

    if len(boxes) < 2 * _TEXT_COLUMN_MIN_BOXES:
        return None
    heights = [box.height for box in boxes if box.height > 0]
    widths = [box.x1 - box.x0 for box in boxes if box.x1 > box.x0]
    if not heights or not widths:
        return None
    median_height = _median(heights)
    median_width = _median(widths)
    if median_width < _TEXT_COLUMN_MIN_ASPECT * median_height:
        return None
    slack = max(2.0, 0.5 * median_height)
    columns = _x_interval_columns(boxes, slack)
    if len(columns) < 2:
        return None
    if any(len(column) < _TEXT_COLUMN_MIN_BOXES for column in columns):
        return None
    columns.sort(key=lambda column: min(box.x0 for box in column))
    column_rows = [_cluster_rows(column) for column in columns]
    if any(len(rows) < _TEXT_COLUMN_MIN_BOXES for rows in column_rows):
        return None
    column_heights = [
        _median([box.height for box in column if box.height > 0]) for column in columns
    ]
    if any(height <= 0 for height in column_heights):
        return None
    min_height = min(column_heights)
    for left, right in zip(columns, columns[1:]):
        left_right = max(box.x1 for box in left)
        right_left = min(box.x0 for box in right)
        if right_left - left_right < max(2.0, 0.5 * min_height):
            return None
    for rows, height in zip(column_rows, column_heights):
        gaps = [next_row.min_y - row.max_y for row, next_row in zip(rows, rows[1:])]
        threshold = max(2.0, 0.8 * height)
        dense = sum(1 for gap in gaps if gap <= threshold)
        if dense < math.ceil(0.8 * len(gaps)):
            return None
        if _median(gaps) > max(2.0, 0.6 * height):
            return None
    return columns


def _shift_boxes_x(boxes: Sequence[_BoxLayout], delta: float) -> list[_BoxLayout]:
    return [
        _BoxLayout(
            text=box.text,
            x0=box.x0 - delta,
            y0=box.y0,
            x1=box.x1 - delta,
            y1=box.y1,
            score=box.score,
        )
        for box in boxes
    ]


def _text_width_units(text: str) -> float:
    units = 0.0
    for char in text:
        if char.isspace():
            units += 0.3
        elif _is_wide_char(char):
            units += 1.0
        else:
            units += 0.55
    return units


def _column_font_size(row: _Row, page: _PagePlan, column_width_pt: float) -> float:
    size = _font_size_for_row(row, page)
    units = _text_width_units(_join_row_text(row))
    if units > 0 and column_width_pt > 0:
        fit = column_width_pt * 0.98 / units
        size = min(size, max(_FONT_MIN_PT, fit))
    return min(_FONT_MAX_PT, max(_FONT_MIN_PT, size))


def _configure_section_columns(
    doc: object, columns: Sequence[Sequence[_BoxLayout]], page: _PagePlan
) -> float:
    """Configure the current section with matching Word columns.

    Returns the usable width of one column in points so row fonts can be
    capped to avoid re-wrapping OCR lines inside the narrower Word column.
    """

    from docx.oxml.ns import qn
    from docx.shared import Pt

    count = len(columns)
    left_px = min(box.x0 for column in columns for box in column)
    right_px = max(box.x1 for column in columns for box in column)
    left_margin = max(0.0, _x_to_pt(page, left_px))
    right_margin = max(0.0, page.width_pt - _x_to_pt(page, right_px))
    gaps = [
        min(box.x0 for box in right) - max(box.x1 for box in left)
        for left, right in zip(columns, columns[1:])
    ]
    gutter = max(0.0, _x_to_pt(page, _median(gaps))) if gaps else 0.0
    available = page.width_pt - left_margin - right_margin - gutter * (count - 1)
    if available < max(18.0 * count, 0.25 * page.width_pt):
        left_margin = 0.0
        right_margin = 0.0
        gutter = 0.0
        available = page.width_pt
    section = doc.sections[-1]  # type: ignore[attr-defined]
    section.left_margin = Pt(left_margin)
    section.right_margin = Pt(right_margin)
    sect_pr = section._sectPr  # type: ignore[attr-defined]
    cols = sect_pr.find(qn("w:cols"))
    if cols is None:
        cols = sect_pr.makeelement(qn("w:cols"), {})
        sect_pr.append(cols)
    for child in list(cols):
        cols.remove(child)
    cols.set(qn("w:num"), str(count))
    cols.set(qn("w:space"), str(int(round(gutter * 20.0))))
    cols.set(qn("w:equalWidth"), "1")
    return available / count


def _emit_column_row(
    doc: object,
    row: _Row,
    page: _PagePlan,
    prev_bottom_pt: float,
    column_width_pt: float,
) -> float:
    from docx.shared import Pt

    paragraph = doc.add_paragraph()  # type: ignore[attr-defined]
    fmt = paragraph.paragraph_format
    left_pt = max(0.0, _x_to_pt(page, row.min_x))
    top_pt = max(0.0, _y_to_pt(page, row.min_y))
    fmt.left_indent = Pt(left_pt)
    fmt.space_before = Pt(max(0.0, top_pt - prev_bottom_pt))
    fmt.space_after = Pt(0)
    text = _join_row_text(row)
    font_size = _column_font_size(row, page, column_width_pt)
    if text:
        run = paragraph.add_run(text)
        _apply_run_font(run, font_size)
    row_height_pt = _row_box_height_pt(row, page)
    fmt.line_spacing = Pt(max(font_size, row_height_pt))
    return max(prev_bottom_pt, _y_to_pt(page, row.max_y))


def _emit_columns_as_paragraphs(
    doc: object, columns: Sequence[Sequence[_BoxLayout]], page: _PagePlan
) -> None:
    """Emit columns top-to-bottom as side-by-side Word text columns."""

    from docx.enum.text import WD_BREAK

    column_width_pt = _configure_section_columns(doc, columns, page)
    for index, column in enumerate(columns):
        left = min(box.x0 for box in column)
        rows = _cluster_rows(_shift_boxes_x(column, left))
        prev_bottom = 0.0
        for row in rows:
            prev_bottom = _emit_column_row(doc, row, page, prev_bottom, column_width_pt)
        if index + 1 < len(columns):
            paragraphs = doc.paragraphs  # type: ignore[attr-defined]
            if paragraphs:
                paragraphs[-1].add_run().add_break(WD_BREAK.COLUMN)


def _rows_form_table(rows: Sequence[_Row], tol: float) -> bool:
    if len(rows) < 2:
        return False
    columns = len(rows[0].boxes)
    if columns < 2:
        return False
    if any(len(row.boxes) != columns for row in rows):
        return False
    centers: list[float] = []
    lefts: list[float] = []
    rights: list[float] = []
    for col in range(columns):
        centers.append(_median([row.boxes[col].center_x for row in rows]))
        lefts.append(_median([row.boxes[col].x0 for row in rows]))
        rights.append(_median([row.boxes[col].x1 for row in rows]))
    for col in range(columns - 1):
        if centers[col + 1] <= centers[col] + 1.0:
            return False
    for row in rows:
        for col, box in enumerate(row.boxes):
            aligned = (
                abs(box.center_x - centers[col]) <= tol
                or abs(box.x0 - lefts[col]) <= tol
                or abs(box.x1 - rights[col]) <= tol
            )
            if not aligned:
                return False
    return True


def _table_mean_score(rows: Sequence[_Row]) -> float:
    scores = [box.score for row in rows for box in row.boxes]
    if not scores:
        return 0.0
    return sum(scores) / len(scores)


def _is_valid_table(rows: Sequence[_Row], tol: float) -> bool:
    return _rows_form_table(rows, tol) and _table_mean_score(rows) >= _TABLE_MIN_SCORE


def _single_row_aligns(single: _Row, multi: _Row, page: _PagePlan, tol: float) -> bool:
    if len(single.boxes) != 1:
        return False
    box = single.boxes[0]
    gap = max(
        0.0,
        max(single.min_y, multi.min_y) - min(single.max_y, multi.max_y),
    )
    max_height = max(single.height, multi.height, 1.0)
    if gap > 3.0 * max_height:
        return False
    for other in multi.boxes:
        if (
            abs(box.center_x - other.center_x) <= tol
            or abs(box.x0 - other.x0) <= tol
            or abs(box.x1 - other.x1) <= tol
        ):
            return True
    return False


def _emit_table(doc: object, rows: Sequence[_Row]) -> object | None:
    """Append a native Word table, or return ``None`` on restoration failure."""

    columns = len(rows[0].boxes)
    body = getattr(getattr(doc, "element"), "body")
    before = len(getattr(doc, "tables"))
    try:
        table = doc.add_table(rows=len(rows), cols=columns)  # type: ignore[attr-defined]
        try:
            table.style = "Table Grid"
        except Exception:
            pass
        for row_index, row in enumerate(rows):
            for col_index, box in enumerate(row.boxes):
                cell = table.cell(row_index, col_index)
                cell.text = box.text
        return table
    except Exception:
        try:
            from docx.oxml.ns import qn

            for extra in body.findall(qn("w:tbl"))[before:]:
                body.remove(extra)
        except Exception:
            pass
        return None


def _boxes_mean_score(boxes: Sequence[_BoxLayout]) -> float:
    if not boxes:
        return 0.0
    return sum(box.score for box in boxes) / len(boxes)


def _assign_boxes_to_table(
    boxes: Sequence[_BoxLayout], table: _DetectedTable
) -> tuple[list[_BoxLayout], list[_BoxLayout], list[list[list[_BoxLayout]]]] | None:
    """Map OCR boxes onto the detected grid; *None* means ambiguous layout."""
    above: list[_BoxLayout] = []
    below: list[_BoxLayout] = []
    cell_boxes: list[list[list[_BoxLayout]]] = [[[] for _spans in row] for row in table.row_spans]
    for box in boxes:
        center_x = box.center_x
        center_y = box.center_y
        inside = table.left <= center_x <= table.right and table.top <= center_y <= table.bottom
        if not inside:
            if center_y < table.top:
                above.append(box)
            elif center_y > table.bottom:
                below.append(box)
            else:
                return None
            continue

        row_index: int | None = None
        for index, (top, bottom) in enumerate(table.row_bounds):
            if top <= center_y <= bottom:
                row_index = index
                break
        if row_index is None:
            row_index = min(
                range(len(table.row_bounds)),
                key=lambda index: abs(center_y - sum(table.row_bounds[index]) / 2.0),
            )
        spans = table.row_spans[row_index]
        cell_index: int | None = None
        best_overlap = 0.0
        best_cell = 0
        for index, (start, end) in enumerate(spans):
            x0 = table.x_lines[start]
            x1 = table.x_lines[end]
            if x0 <= center_x <= x1:
                cell_index = index
                break
            overlap = min(box.x1, x1) - max(box.x0, x0)
            if overlap > best_overlap:
                best_overlap = overlap
                best_cell = index
        if cell_index is None:
            cell_index = (
                best_cell
                if best_overlap > 0
                else min(
                    range(len(spans)),
                    key=lambda index: abs(
                        center_x
                        - sum(
                            (
                                table.x_lines[spans[index][0]],
                                table.x_lines[spans[index][1]],
                            )
                        )
                        / 2.0
                    ),
                )
            )
        cell_boxes[row_index][cell_index].append(box)
    return above, below, cell_boxes


def _join_cell_texts(
    cell_boxes: Sequence[Sequence[Sequence[_BoxLayout]]],
) -> list[list[str]]:
    texts: list[list[str]] = []
    for row_boxes in cell_boxes:
        row_texts: list[str] = []
        for boxes in row_boxes:
            ordered = sorted(boxes, key=lambda box: (box.y0, box.x0))
            lines = _cluster_rows(ordered) if ordered else []
            row_texts.append(_concat_texts([_join_row_text(line) for line in lines]))
        texts.append(row_texts)
    return texts


def _emit_detected_table(
    doc: object, table: _DetectedTable, cell_texts: Sequence[Sequence[str]]
) -> object | None:
    """Append a native Word table matching the detected grid and merges."""
    columns = len(table.x_lines) - 1
    body = getattr(getattr(doc, "element"), "body")
    before = len(getattr(doc, "tables"))
    try:
        word_table = doc.add_table(rows=len(table.row_bounds), cols=columns)  # type: ignore[attr-defined]
        try:
            word_table.style = "Table Grid"  # type: ignore[attr-defined]
        except Exception:
            pass
        for row_index, spans in enumerate(table.row_spans):
            texts = cell_texts[row_index]
            for cell_index, (start, end) in enumerate(spans):
                cell = word_table.cell(row_index, start)  # type: ignore[attr-defined]
                if end - start > 1:
                    cell = cell.merge(word_table.cell(row_index, end - 1))  # type: ignore[attr-defined]
                cell.text = texts[cell_index]
        return word_table
    except Exception:
        try:
            from docx.oxml.ns import qn

            for extra in body.findall(qn("w:tbl"))[before:]:
                body.remove(extra)
        except Exception:
            pass
        return None


def _rows_bottom_pt(rows: Sequence[_Row], page: _PagePlan, prev_bottom_pt: float) -> float:
    bottom = max(row.max_y for row in rows)
    return max(prev_bottom_pt, _y_to_pt(page, bottom))


def _emu_from_pt(value: float) -> int:
    return int(round(value * 12700.0))


def _floating_position(tag: str, offset_emu: int) -> object:
    from docx.oxml import OxmlElement

    position = OxmlElement(tag)
    position.set("relativeFrom", "page")
    offset = OxmlElement("wp:posOffset")
    offset.text = str(offset_emu)
    position.append(offset)
    return position


def _anchor_picture(run: object, page: _PagePlan, image: _ImageRegion, z_index: int) -> bool:
    """Convert an inline picture run into a page-anchored Word drawing."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    drawing = run._r.find(qn("w:drawing"))  # type: ignore[attr-defined]
    if drawing is None:
        return False
    inline = drawing.find(qn("wp:inline"))
    if inline is None:
        return False
    x_pt = max(0.0, min(_x_to_pt(page, image.x0), page.width_pt))
    y_pt = max(0.0, min(_y_to_pt(page, image.y0), page.height_pt))
    anchor = OxmlElement("wp:anchor")
    for key, value in (
        ("distT", "0"),
        ("distB", "0"),
        ("distL", "0"),
        ("distR", "0"),
        ("simplePos", "0"),
        ("relativeHeight", str(251658240 + z_index)),
        ("behindDoc", "0"),
        ("locked", "0"),
        ("layoutInCell", "1"),
        ("allowOverlap", "1"),
    ):
        anchor.set(key, value)
    simple_pos = OxmlElement("wp:simplePos")
    simple_pos.set("x", "0")
    simple_pos.set("y", "0")
    anchor.append(simple_pos)
    anchor.append(_floating_position("wp:positionH", _emu_from_pt(x_pt)))
    anchor.append(_floating_position("wp:positionV", _emu_from_pt(y_pt)))
    for child_tag in ("wp:extent", "wp:effectExtent"):
        child = inline.find(qn(child_tag))
        if child is not None:
            anchor.append(child)
    wrap = OxmlElement("wp:wrapSquare")
    wrap.set("wrapText", "bothSides")
    anchor.append(wrap)
    for child_tag in ("wp:docPr", "wp:cNvGraphicFramePr", "a:graphic"):
        child = inline.find(qn(child_tag))
        if child is not None:
            anchor.append(child)
    drawing.replace(inline, anchor)
    return True


def _emit_page_images(paragraph: object, page: _PagePlan) -> None:
    """Insert cropped image regions as floating pictures on the page."""
    if not page.images:
        return
    from docx.shared import Pt

    for index, image in enumerate(page.images):
        width_pt = _x_to_pt(page, image.width)
        height_pt = _y_to_pt(page, image.height)
        if width_pt <= 0 or height_pt <= 0:
            continue
        x_pt = max(0.0, _x_to_pt(page, image.x0))
        y_pt = max(0.0, _y_to_pt(page, image.y0))
        width_pt = min(width_pt, max(1.0, page.width_pt - min(x_pt, page.width_pt)))
        height_pt = min(height_pt, max(1.0, page.height_pt - min(y_pt, page.height_pt)))
        try:
            run = paragraph.add_run()  # type: ignore[attr-defined]
            run.add_picture(  # type: ignore[attr-defined]
                io.BytesIO(image.data), width=Pt(width_pt), height=Pt(height_pt)
            )
            _anchor_picture(run, page, image, index)
        except Exception:
            continue


def _emit_page_flow(doc: object, page: _PagePlan, warnings: list[str]) -> None:
    if page.table is not None:
        assigned = _assign_boxes_to_table(page.boxes, page.table)
        if assigned is not None:
            above, below, cell_boxes = assigned
            inside = [box for row in cell_boxes for cell in row for box in cell]
            if inside and _boxes_mean_score(inside) >= _TABLE_MIN_SCORE:
                body = getattr(getattr(doc, "element"), "body")
                original_children = set(body.iterchildren())
                prev_bottom = _emit_rows_as_paragraphs(doc, _cluster_rows(above), page, 0.0)
                cell_texts = _join_cell_texts(cell_boxes)
                word_table = _emit_detected_table(doc, page.table, cell_texts)
                if word_table is not None:
                    prev_bottom = max(prev_bottom, _y_to_pt(page, page.table.bottom))
                    _emit_rows_as_paragraphs(doc, _cluster_rows(below), page, prev_bottom)
                    return
                for child in list(body.iterchildren()):
                    if child not in original_children:
                        body.remove(child)
                warnings.append(TABLE_FALLBACK_WARNING)
                _emit_rows_as_paragraphs(doc, _cluster_rows(page.boxes), page, 0.0)
                return
    columns = _detect_text_columns(page.boxes)
    if columns is not None:
        _emit_columns_as_paragraphs(doc, columns, page)
        return
    rows = _cluster_rows(page.boxes)
    tol = _alignment_tolerance(page)
    prev_bottom = 0.0
    index = 0
    while index < len(rows):
        row = rows[index]
        if len(row.boxes) < 2:
            # A lone multi-box row followed by an aligned single-cell row is
            # treated as a malformed table and degraded with a warning.
            if index + 1 < len(rows) and len(rows[index + 1].boxes) >= 2:
                end = index + 1
                while end < len(rows) and len(rows[end].boxes) >= 2:
                    end += 1
                if (
                    end - (index + 1) == 1
                    and _rows_are_tabular(rows[index + 1 : end])
                    and _single_row_aligns(row, rows[index + 1], page, tol)
                ):
                    warnings.append(TABLE_FALLBACK_WARNING)
                    prev_bottom = _emit_rows_as_paragraphs(
                        doc, rows[index : index + 2], page, prev_bottom
                    )
                    index += 2
                    continue
            prev_bottom = _emit_row(doc, row, page, prev_bottom)
            index += 1
            continue

        end = index + 1
        while end < len(rows) and len(rows[end].boxes) >= 2:
            end += 1
        if end - index == 1:
            if (
                end < len(rows)
                and len(rows[end].boxes) == 1
                and _row_is_tabular(row)
                and _single_row_aligns(rows[end], row, page, tol)
            ):
                warnings.append(TABLE_FALLBACK_WARNING)
                prev_bottom = _emit_rows_as_paragraphs(
                    doc, rows[index : end + 1], page, prev_bottom
                )
                index = end + 1
                continue
            prev_bottom = _emit_row(doc, row, page, prev_bottom)
            index += 1
            continue

        region = rows[index:end]
        if not _rows_are_tabular(region):
            prev_bottom = _emit_rows_as_paragraphs(doc, region, page, prev_bottom)
            index = end
            continue
        if _is_valid_table(region, tol):
            table = _emit_table(doc, region)
            if table is not None:
                prev_bottom = _rows_bottom_pt(region, page, prev_bottom)
                index = end
                continue
        warnings.append(TABLE_FALLBACK_WARNING)
        prev_bottom = _emit_rows_as_paragraphs(doc, region, page, prev_bottom)
        index = end


def _emit_page(doc: object, page: _PagePlan, warnings: list[str]) -> None:
    before = len(doc.paragraphs)  # type: ignore[attr-defined]
    if not page.boxes:
        paragraph = doc.add_paragraph()  # type: ignore[attr-defined]
    else:
        _emit_page_flow(doc, page, warnings)
        paragraphs = doc.paragraphs  # type: ignore[attr-defined]
        if len(paragraphs) > before:
            paragraph = paragraphs[before]
        else:
            paragraph = doc.add_paragraph()  # type: ignore[attr-defined]
    _emit_page_images(paragraph, page)


def _a4_size(width_px: int, height_px: int) -> tuple[float, float]:
    if width_px > height_px:
        return _A4_LONG_PT, _A4_SHORT_PT
    return _A4_SHORT_PT, _A4_LONG_PT


def _page_size_valid(width_pt: float, height_pt: float) -> bool:
    return (
        math.isfinite(width_pt)
        and math.isfinite(height_pt)
        and _MIN_PAGE_PT <= width_pt <= _MAX_PAGE_PT
        and _MIN_PAGE_PT <= height_pt <= _MAX_PAGE_PT
    )


def _resolve_page_size(src: Path, opts: ConvertOptions, raster: object) -> tuple[float, float]:
    width_px, height_px = _raster_size(raster)
    if opts.pdf_page is not None:
        try:
            width_pt, height_pt = page_size_pt(Path(src), opts.pdf_page)
            width_pt = float(width_pt)
            height_pt = float(height_pt)
        except Exception:
            width_pt = height_pt = 0.0
        if _page_size_valid(width_pt, height_pt):
            return width_pt, height_pt
        return _a4_size(width_px, height_px)

    try:
        src_dpi, is_default = resolve_src_dpi(raster, opts.src_dpi)  # type: ignore[arg-type]
    except Exception:
        src_dpi, is_default = None, True
    effective_dpi: float | None = None
    if opts.dpi is not None:
        effective_dpi = float(opts.dpi)
    elif not is_default and src_dpi:
        effective_dpi = float(src_dpi)
    if effective_dpi is not None and math.isfinite(effective_dpi) and effective_dpi > 0:
        try:
            width_pt = width_px * 72.0 / effective_dpi
            height_pt = height_px * 72.0 / effective_dpi
        except (OverflowError, ZeroDivisionError):
            width_pt = height_pt = 0.0
        if _page_size_valid(width_pt, height_pt):
            return width_pt, height_pt
    return _a4_size(width_px, height_px)


def _src_dpi_default(raster: object, opts: ConvertOptions) -> int | None:
    if opts.dpi is None:
        return None
    try:
        src_dpi, is_default = resolve_src_dpi(raster, opts.src_dpi)  # type: ignore[arg-type]
    except Exception:
        return None
    return src_dpi if is_default else None


def _configure_section(section: object, width_pt: float, height_pt: float) -> None:
    from docx.enum.section import WD_ORIENT
    from docx.oxml.ns import qn
    from docx.shared import Pt

    section.orientation = (  # type: ignore[attr-defined]
        WD_ORIENT.LANDSCAPE if width_pt > height_pt else WD_ORIENT.PORTRAIT
    )
    section.page_width = Pt(width_pt)  # type: ignore[attr-defined]
    section.page_height = Pt(height_pt)  # type: ignore[attr-defined]
    section.left_margin = Pt(0)  # type: ignore[attr-defined]
    section.right_margin = Pt(0)  # type: ignore[attr-defined]
    section.top_margin = Pt(0)  # type: ignore[attr-defined]
    section.bottom_margin = Pt(0)  # type: ignore[attr-defined]
    sect_pr = section._sectPr  # type: ignore[attr-defined]
    cols = sect_pr.find(qn("w:cols"))
    if cols is not None:
        for child in list(cols):
            cols.remove(child)
        cols.set(qn("w:num"), "1")
        cols.set(qn("w:space"), "720")
        cols.attrib.pop(qn("w:equalWidth"), None)


def _render_document(pages: Sequence[_PagePlan]) -> tuple[object, list[str]]:
    from docx import Document
    from docx.enum.section import WD_SECTION

    doc = Document()
    warnings: list[str] = []
    for index, page in enumerate(pages):
        if index == 0:
            section = doc.sections[0]
        else:
            section = doc.add_section(WD_SECTION.NEW_PAGE)
        _configure_section(section, page.width_pt, page.height_pt)
        _emit_page(doc, page, warnings)
    return doc, warnings


def _save_document_atomic(doc: object, target: Path) -> None:
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.stem}.",
        suffix=".docx.tmp",
        dir=str(target.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        doc.save(str(tmp_path))  # type: ignore[attr-defined]
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _ocr_char_count(raw_boxes: Sequence[object]) -> int:
    total = 0
    for box in raw_boxes:
        total += len(str(getattr(box, "text", "") or ""))
    return total


def _failed_record(src: Path, target: Path, exc: BaseException, started: float) -> FileRecord:
    reason = str(exc) or exc.__class__.__name__
    return FileRecord(
        src=src,
        dst=target,
        status="failed",
        reason=reason,
        duration_ms=_elapsed_ms(started),
        ocr_status="failed",
        ocr_chars=0,
    )


def export_docx_item(src: Path, dst: Path, opts: ConvertOptions) -> DocxExportResult:
    """Export one image/PDF page to an editable ``.docx`` (FR-30/AC-46).

    *dst* goes through :func:`resolve_conflict` with ``overwrite=False`` so
    an existing file is never overwritten.  The OCR pipeline is the shared
    FR-22 chain (``converter.prepare_page`` -> ``get_ocr_engine`` ->
    ``engine.recognize``).  Per-item preprocessing/OCR failures are isolated
    into a failed record without raising; document/atomic-write failures are
    fatal and propagate.
    """

    source = Path(src)
    target = resolve_conflict(Path(dst), overwrite=False)
    started = time.perf_counter()
    try:
        raster, steps = prepare_page(source, opts)
        try:
            width_px, height_px = _raster_size(raster)
            src_dpi_default = _src_dpi_default(raster, opts)
            width_pt, height_pt = _resolve_page_size(source, opts, raster)
            engine = get_ocr_engine(opts.ocr_lang, opts.ocr_model_dir)
            raw_boxes = list(engine.recognize(raster) or [])
            boxes = _extract_boxes(raw_boxes)
            table_grid = _detect_table_grid(raster)
            images = _extract_page_images(raster, boxes, table_grid)
        finally:
            _safe_close_raster(raster)
    except Exception as exc:
        record = _failed_record(source, target, exc, started)
        return DocxExportResult(dst=None, pages=0, records=[record], warnings=[])

    boxes = _drop_boxes_inside_images(boxes, images)
    ocr_chars = _ocr_char_count(raw_boxes)
    plan = _PagePlan(
        width_px=width_px,
        height_px=height_px,
        width_pt=width_pt,
        height_pt=height_pt,
        boxes=tuple(boxes),
        table=table_grid,
        images=images,
    )
    document, warnings = _render_document([plan])
    _save_document_atomic(document, target)
    record = FileRecord(
        src=source,
        dst=target,
        status="success",
        duration_ms=_elapsed_ms(started),
        out_size=target.stat().st_size,
        steps=steps or None,
        src_dpi_default=src_dpi_default,
        ocr_status="applied" if ocr_chars else "ocr-empty",
        ocr_chars=ocr_chars,
    )
    return DocxExportResult(
        dst=target,
        pages=1,
        records=[record],
        warnings=warnings,
    )


def export_merged_docx(items: Sequence[tuple[Path, ConvertOptions]], dst: Path) -> DocxExportResult:
    """Merge *items* into one editable multi-page Word document (FR-30/AC-46).

    Pages follow *items* order; each successful item contributes one section
    (new page) with its own paper size/orientation.  A single item failure
    is recorded and skipped (records match items in order and length).  One
    OCR engine is acquired for the whole batch; an engine-initialisation
    :class:`OcrError` fails every item without raising.  No successful page
    means no file is written; docx save/atomic-replace failures propagate.
    """

    item_list = [(Path(raw_src), opts) for raw_src, opts in items]
    if not item_list:
        return DocxExportResult(dst=None, pages=0, records=[], warnings=[])
    target = resolve_conflict(Path(dst), overwrite=False)
    records: list[FileRecord] = []
    plans: list[_PagePlan] = []
    warnings: list[str] = []

    first_opts = item_list[0][1]
    try:
        engine = get_ocr_engine(first_opts.ocr_lang, first_opts.ocr_model_dir)
    except OcrError as exc:
        reason = str(exc) or exc.__class__.__name__
        for source, _opts in item_list:
            records.append(
                FileRecord(
                    src=source,
                    dst=target,
                    status="failed",
                    reason=reason,
                    ocr_status="failed",
                    ocr_chars=0,
                )
            )
        return DocxExportResult(dst=None, pages=0, records=records, warnings=[])

    for source, opts in item_list:
        started = time.perf_counter()
        try:
            raster, steps = prepare_page(source, opts)
            try:
                width_px, height_px = _raster_size(raster)
                src_dpi_default = _src_dpi_default(raster, opts)
                width_pt, height_pt = _resolve_page_size(source, opts, raster)
                raw_boxes = list(engine.recognize(raster) or [])
                boxes = _extract_boxes(raw_boxes)
                table_grid = _detect_table_grid(raster)
                images = _extract_page_images(raster, boxes, table_grid)
            finally:
                _safe_close_raster(raster)
            boxes = _drop_boxes_inside_images(boxes, images)
            ocr_chars = _ocr_char_count(raw_boxes)
            plans.append(
                _PagePlan(
                    width_px=width_px,
                    height_px=height_px,
                    width_pt=width_pt,
                    height_pt=height_pt,
                    boxes=tuple(boxes),
                    table=table_grid,
                    images=images,
                )
            )
            records.append(
                FileRecord(
                    src=source,
                    dst=target,
                    status="success",
                    duration_ms=_elapsed_ms(started),
                    out_size=0,
                    steps=steps or None,
                    src_dpi_default=src_dpi_default,
                    ocr_status="applied" if ocr_chars else "ocr-empty",
                    ocr_chars=ocr_chars,
                )
            )
        except Exception as exc:
            records.append(_failed_record(source, target, exc, started))

    if not plans:
        return DocxExportResult(dst=None, pages=0, records=records, warnings=warnings)

    document, render_warnings = _render_document(plans)
    warnings.extend(render_warnings)
    _save_document_atomic(document, target)
    merged_size = target.stat().st_size
    for record in records:
        if record.status == "success":
            record.out_size = merged_size
    return DocxExportResult(
        dst=target,
        pages=len(plans),
        records=records,
        warnings=warnings,
    )
