"""Scan-image preprocessing pipeline (T-024, ARCHITECTURE.md section 3 step 4 / section 4).

Six fixed steps in ADR-19 order, never reordered::

    (1) correct_perspective -> (2) rotate_orientation -> (3) deskew_image
    -> (4) trim_borders -> (5) adjust_tone -> (6) to_grayscale / to_bw

Every step is opt-in through :class:`ConvertOptions`; disabled steps are
never invoked (zero overhead, ARCHITECTURE.md section 3).  Detection
failures degrade gracefully: the step is recorded as ``detect-failed``
(detection failed outright) or ``no-op`` (low confidence / nothing to do)
and the pipeline continues -- a scan step never raises and never fails the
file (ADR-19).

Zero-change guarantee (ADR-20, AC-28): any step that decides nothing needs
doing returns the *same* image object, so a fully no-op pipeline leaves the
conversion bit-identical to the plain no-scan path.

Geometry keeps alpha (PRD FR-15: compositing / GIF binarisation moved to
section 3 step 5, after this pipeline); after any geometric correction the
EXIF Orientation tag is reset to 1 (no double rotation in viewers); the
``info`` / ``filename`` metadata travel with every replaced image
(ARCHITECTURE.md section 9, ADR-08).

``cv2`` / ``numpy`` are imported inside the analysis functions on first
use, not at module scope: importing this module (every ``convert_one`` /
``run_batch`` call does, via converter.py) must stay free of the native
stacks' load cost while no FR-15 switch is enabled (zero overhead), and
opencv's bundled codec libraries must not be resident alongside libheif
while the HEIC tests encode their runtime samples -- on macOS CI that
coexistence segfaults inside libheif (T-024 delivery note).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from PIL import Image

from imgconv.core.preprocess import ALPHA_MODES, flatten_alpha

if TYPE_CHECKING:
    # ConvertOptions lives in converter.py; numpy is only needed for the
    # ``np.ndarray`` annotations -- both are annotation-only imports, the
    # runtime numpy import stays deferred inside the functions (see the
    # module docstring).
    import numpy as np

    from imgconv.core.converter import ConvertOptions

__all__ = [
    "ScanStep",
    "adjust_tone",
    "apply_scan_pipeline",
    "correct_perspective",
    "deskew_image",
    "rotate_orientation",
    "scan_enabled",
    "to_bw",
    "to_grayscale",
    "trim_borders",
]

#: Step status vocabulary (ARCHITECTURE.md section 4): ``applied`` (ran and
#: changed the image), ``skipped`` (option not enabled), ``detect-failed``
#: (enabled, detection failed -- graceful passthrough), ``no-op`` (enabled,
#: detection says nothing to do).
StepStatus = Literal["applied", "skipped", "detect-failed", "no-op"]

#: Deskew detection window in degrees (FR-15: +/-20; beyond -> detect-failed).
DESKEW_MAX_ANGLE = 20.0

# --- detection tuning (thresholds; see the T-024 delivery notes) ---------------
#: Orientation: minimum row/column ink-variance ratio to trust the text axis.
_ORIENTATION_AXIS_RATIO = 1.6
#: Orientation: ink centroid must sit this far from the axis centre (fraction).
_ORIENTATION_MARGIN = 0.04
#: Orientation fallback (Issue #73): when the ink centroid sits near the axis
#: centre (e.g. a centered poem/screenshot whose long lower lines balance the
#: short title line), the leading-vs-trailing blank margin difference decides
#: 0 vs 180 / 90 vs 270.  The difference must reach this fraction of the axis.
_ORIENTATION_MARGIN_DELTA = 0.04
#: Orientation fallback: a profile row/column counts as ink-bearing when its
#: ink reaches this fraction of the peak profile value (ignores edge noise).
_ORIENTATION_PROFILE_INK_FRACTION = 0.02
#: Deskew: best variance must beat the 0-degree variance by this factor.
_DESKEW_MIN_IMPROVE = 1.15
#: Deskew: tilts below this many degrees are not worth a resampling rotation.
_DESKEW_MIN_ANGLE = 0.5
#: Tone auto: mean luminance below / above -> dark / overexposed.  The bright
#: bar sits near saturation: paper-white document pages legitimately average
#: ~230 and must stay untouched; only washed-out (near-255) input is flagged.
_TONE_DARK_BELOW = 96.0
_TONE_BRIGHT_ABOVE = 240.0
#: Tone auto: luminance std below -> low contrast.
_TONE_LOW_CONTRAST_STD = 30.0
#: Trim: pixels darker than this count as black/dark border; a row/column is
#: border when at least this fraction of it is dark.
_TRIM_DARK_LEVEL = 85
_TRIM_BORDER_FRACTION = 0.9
#: Trim: guard -- the crop must keep at least this fraction of the pixels.
_TRIM_MIN_AREA_FRACTION = 0.1
#: Perspective: the page quad must cover this fraction of the frame.
_PERSPECTIVE_MIN_AREA = 0.15
#: Perspective: mean luminance inside the page minus outside -- separates a
#: photographed page (bright on dark) from noise/texture quads.
_PERSPECTIVE_MIN_CONTRAST = 40.0
#: Perspective: minimum side (pixels) of the rectified page / of the input.
_PERSPECTIVE_MIN_SIDE = 32
#: Detection runs on a copy downscaled to this side; results map back.
_MAX_DETECT_SIDE = 640


@dataclass
class ScanStep:
    """Outcome of one pipeline step (ARCHITECTURE.md section 4, FR-15).

    ``detail`` carries the key detection values in human-readable form:
    detected rotation / skew angle, cropped pixel counts, tone mode and
    adjustment amount.
    """

    name: str
    status: StepStatus
    detail: str = ""


def scan_enabled(opts: ConvertOptions) -> bool:
    """True when any FR-15 switch is enabled (steps are then recorded)."""
    return bool(
        opts.perspective
        or opts.orient is not None
        or opts.deskew
        or opts.trim
        or opts.brightness is not None
        or opts.contrast is not None
        or opts.grayscale
        or opts.bw
    )


# --- shared helpers -------------------------------------------------------------


def _grayscale(img: Image.Image) -> np.ndarray:
    """Luminance array (uint8, HxW) for analysis; never modifies the image."""
    import numpy as np  # deferred: see the module docstring

    return np.asarray(img.convert("L"), dtype=np.uint8)


def _downscale(arr: np.ndarray, max_side: int) -> np.ndarray:
    """Shrink *arr* so its largest side is at most *max_side* (identity if small)."""
    import cv2  # deferred: see the module docstring

    height, width = arr.shape[:2]
    factor = min(1.0, max_side / max(height, width))
    if factor >= 1.0:
        return arr
    new_size = (max(1, round(width * factor)), max(1, round(height * factor)))
    return cv2.resize(arr, new_size, interpolation=cv2.INTER_AREA)


def _otsu(arr: np.ndarray) -> int:
    """Otsu threshold of a uint8 single-channel array."""
    import cv2  # deferred: see the module docstring

    threshold, _ = cv2.threshold(arr, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    return int(threshold)


def _ink_mask(img: Image.Image, max_side: int = 256) -> np.ndarray:
    """Boolean dark-pixel ("ink") mask on a downscaled luminance copy."""
    gray = _downscale(_grayscale(img), max_side)
    return gray < _otsu(gray)


def _expand_for_processing(img: Image.Image) -> Image.Image:
    """Canonical processing mode L / LA / RGB / RGBA (palette unpacked)."""
    if img.mode in ("L", "LA", "RGB", "RGBA"):
        return img
    if img.mode == "La":
        return img.convert("LA")
    if img.mode in ALPHA_MODES:
        return img.convert("RGBA")
    if img.mode == "P":
        if img.info.get("transparency") is not None:
            return img.convert("RGBA")
        return img.convert("RGB")
    return img.convert("RGB")


def _carry_metadata(new_img: Image.Image, old_img: Image.Image) -> Image.Image:
    """Copy ``info`` and ``filename`` onto a derived image (section 9 / ADR-08)."""
    new_img.info = dict(old_img.info)
    filename = getattr(old_img, "filename", None)
    if filename:
        new_img.filename = filename
    return new_img


def _reset_exif_orientation(img: Image.Image) -> Image.Image:
    """Set the EXIF Orientation tag to 1 (FR-15: after any geometric fix).

    ``apply_exif_orientation`` already bakes the tag into pixels before the
    pipeline runs, and current Pillow drops the tag while transposing; this
    reset is the belt-and-braces contract for callers that bypass it.
    """
    try:
        exif = img.getexif()
    except Exception:  # pragma: no cover - malformed payloads never get here
        return img
    if not exif or exif.get(0x0112) in (None, 1):
        return img
    exif[0x0112] = 1
    img.info["exif"] = exif.tobytes()
    return img


def _border_fill(img: Image.Image) -> tuple[int, ...]:
    """Median of the border pixels -- the likely background / scanner colour."""
    import numpy as np  # deferred: see the module docstring

    arr = np.asarray(_expand_for_processing(img))
    border = np.concatenate([arr[0, :], arr[-1, :], arr[:, 0], arr[:, -1]])
    median = np.atleast_1d(np.median(border, axis=0))
    return tuple(int(value) for value in median)


def _rotate_image(img: Image.Image, angle: float) -> Image.Image:
    """Rotate *img* by *angle* degrees CCW, expanding the canvas (BICUBIC).

    Alpha-carrying images rotate onto a transparent fill; opaque images use
    the border median so a white page stays white and a black surround
    stays black at the grown corners.
    """
    base = _expand_for_processing(img)
    if base.mode in ("LA", "RGBA"):
        fill: tuple[int, ...] = (0,) * len(base.getbands())
    else:
        fill = _border_fill(base)
    rotated = base.rotate(
        angle,
        resample=Image.Resampling.BICUBIC,
        expand=True,
        fillcolor=fill,
    )
    return _carry_metadata(rotated, img)


# --- (1) perspective -------------------------------------------------------------


def _order_corners(points: np.ndarray) -> np.ndarray:
    """Order quad points as top-left, top-right, bottom-right, bottom-left."""
    import numpy as np  # deferred: see the module docstring

    sums = points.sum(axis=1)
    diffs = points[:, 0] - points[:, 1]
    ordered = np.empty((4, 2), dtype=np.float32)
    ordered[0] = points[int(np.argmin(sums))]  # top-left: smallest x+y
    ordered[2] = points[int(np.argmax(sums))]  # bottom-right: largest x+y
    ordered[1] = points[int(np.argmax(diffs))]  # top-right: largest x-y
    ordered[3] = points[int(np.argmin(diffs))]  # bottom-left: smallest x-y
    return ordered


def correct_perspective(img: Image.Image) -> tuple[Image.Image, ScanStep]:
    """(1) Detect the page quad and warp it into an upright rectangle (FR-15).

    The page is assumed to be the bright region on a darker surround (the
    usual photographed-document layout, AC-24).  No quad, a non-quadrilateral
    boundary or a page too small to trust -> ``detect-failed`` and the input
    is passed through unchanged.
    """
    import cv2  # deferred: see the module docstring
    import numpy as np  # deferred: see the module docstring

    fail = lambda why: (  # noqa: E731 - local tuple constructor
        img,
        ScanStep("perspective", "detect-failed", why),
    )
    gray = _grayscale(img)
    if min(gray.shape) < _PERSPECTIVE_MIN_SIDE:
        return fail("图像过小,未做页面检测")
    detect = _downscale(gray, _MAX_DETECT_SIDE)
    scale = gray.shape[1] / detect.shape[1]
    blurred = cv2.GaussianBlur(detect, (5, 5), 0)
    _, page_mask = cv2.threshold(blurred, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    bright_fraction = float(page_mask.mean() / 255.0)
    if not 0.05 <= bright_fraction <= 0.95:
        return fail(f"未检出页面(亮区占比 {bright_fraction:.0%})")
    closed = cv2.morphologyEx(page_mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8), iterations=2)
    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return fail("未检出页面轮廓")
    page = max(contours, key=cv2.contourArea)
    frame_area = detect.shape[0] * detect.shape[1]
    if cv2.contourArea(page) < _PERSPECTIVE_MIN_AREA * frame_area:
        return fail("页面区域过小,未检出")
    # A photographed page is a *bright* region on a darker surround; noise or
    # texture yields a large quad too, but with no inside/outside contrast.
    inside = np.zeros(detect.shape, dtype=np.uint8)
    cv2.drawContours(inside, [page], -1, 1, thickness=cv2.FILLED)
    inside_mask = inside.astype(bool)
    if float(inside_mask.mean()) > 0.95:
        return fail("亮区覆盖整幅画面,无背景参照,未检出页面")
    contrast = float(blurred[inside_mask].mean()) - float(blurred[~inside_mask].mean())
    if contrast < _PERSPECTIVE_MIN_CONTRAST:
        return fail(f"页面与背景对比度不足(差值 {contrast:.0f}),未检出")
    approx = cv2.approxPolyDP(page, 0.02 * cv2.arcLength(page, True), True)
    if len(approx) != 4:
        return fail(f"页面边界非四边形(顶点 {len(approx)} 个)")
    quad = _order_corners(approx.reshape(4, 2).astype(np.float32) * scale)
    width = max(
        float(np.linalg.norm(quad[1] - quad[0])),
        float(np.linalg.norm(quad[2] - quad[3])),
    )
    height = max(
        float(np.linalg.norm(quad[3] - quad[0])),
        float(np.linalg.norm(quad[2] - quad[1])),
    )
    if min(width, height) < _PERSPECTIVE_MIN_SIDE:
        return fail("矫正后页面过小")
    target = np.array(
        [[0, 0], [width - 1, 0], [width - 1, height - 1], [0, height - 1]], dtype=np.float32
    )
    matrix = cv2.getPerspectiveTransform(quad, target)
    base = _expand_for_processing(img)
    arr = np.ascontiguousarray(np.asarray(base))
    fill = tuple(0 for _ in range(arr.shape[2])) if arr.ndim == 3 else (0,)
    warped = cv2.warpPerspective(
        arr,
        matrix,
        (round(width), round(height)),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=fill,
    )
    out = Image.fromarray(warped)
    _carry_metadata(out, img)
    detail = (
        f"检出页面四边形并矫正,输出 {out.width}x{out.height}" f"(亮区占比 {bright_fraction:.0%})"
    )
    return out, ScanStep("perspective", "applied", detail)


# --- (2) coarse orientation -------------------------------------------------------

_PIL_ROTATE = {
    90: Image.Transpose.ROTATE_90,
    180: Image.Transpose.ROTATE_180,
    270: Image.Transpose.ROTATE_270,
}


def _margin_direction(profile: np.ndarray) -> bool | None:
    """Return True when ink starts nearer the leading edge, False for trailing.

    ``None`` when the leading and trailing blank margins are too close to
    call (symmetric layout) or the profile carries no ink.  Only rows/columns
    reaching a small fraction of the peak count as ink-bearing so isolated
    scanner/compression specks at the page edge do not skew the margins.
    """
    import numpy as np  # deferred: see the module docstring

    peak = float(profile.max()) if profile.size else 0.0
    if peak <= 0:
        return None
    threshold = max(1.0, peak * _ORIENTATION_PROFILE_INK_FRACTION)
    active = np.flatnonzero(profile >= threshold)
    length = len(profile)
    start_margin = float(active[0]) / length
    end_margin = float(length - 1 - active[-1]) / length
    if end_margin - start_margin >= _ORIENTATION_MARGIN_DELTA:
        return True
    if start_margin - end_margin >= _ORIENTATION_MARGIN_DELTA:
        return False
    return None


def _detect_orientation(img: Image.Image) -> tuple[int, str] | None:
    """Classify the document orientation; returns the CCW correction angle.

    Returns ``(degrees, why)`` with degrees in {0, 90, 180, 270}, or ``None``
    when neither signal is confident enough (the caller records ``no-op``).

    Signal 1 (axis): horizontal text rows make the row-ink profile much
    spikier than the column profile; a 90/270 page shows the opposite.
    Signal 2 (flip): the title/header block sits above the text body, so the
    ink centroid leans towards the side the original top edge was rotated
    to -- top-left lean means upright, bottom means 180, left means the
    page was rotated 90 CCW (fix with 270), right means 270 CCW (fix 90).
    When the centroid sits near the axis centre (Issue #73: centered poem
    or screenshot layout), the blank-margin asymmetry supplies the same
    leading-vs-trailing signal instead of giving up.
    """
    import numpy as np  # deferred: see the module docstring

    mask = _ink_mask(img)
    height, width = mask.shape
    row = mask.sum(axis=1).astype(np.float64)
    col = mask.sum(axis=0).astype(np.float64)
    var_row, var_col = row.var(), col.var()
    ratio = (var_row + 1.0) / (var_col + 1.0)
    if ratio < _ORIENTATION_AXIS_RATIO and 1.0 / ratio < _ORIENTATION_AXIS_RATIO:
        return None
    if var_row >= var_col:  # horizontal text lines -> 0 or 180
        profile = row
        leading_degrees, trailing_degrees = 0, 180
        start_label, end_label = "上", "下"
        axis_detail = f"行/列方差比 {ratio:.1f}"
    else:  # vertical text lines -> 90 or 270
        profile = col
        leading_degrees, trailing_degrees = 270, 90
        start_label, end_label = "左", "右"
        axis_detail = f"行/列方差比 {1.0 / ratio:.1f}"
    total = profile.sum()
    if total <= 0:
        return None
    length = len(profile)
    centre = float((profile * np.arange(length)).sum() / total)
    if abs(centre - length / 2.0) >= _ORIENTATION_MARGIN * length:
        if centre < length / 2.0:
            return leading_degrees, f"{axis_detail},墨水质心偏{start_label}"
        return trailing_degrees, f"{axis_detail},墨水质心偏{end_label}"
    leading = _margin_direction(profile)
    if leading is None:
        return None
    if leading:
        return leading_degrees, f"{axis_detail},墨水质心居中,留白{start_label}小{end_label}大"
    return trailing_degrees, f"{axis_detail},墨水质心居中,留白{end_label}小{start_label}大"


def rotate_orientation(img: Image.Image, mode: str) -> tuple[Image.Image, ScanStep]:
    """(2) Coarse orientation: auto-detect 0/90/180/270 or manual (FR-15).

    ``mode="auto"`` runs the detection above; low confidence and "already
    upright" both come back as ``no-op`` with the input unchanged.
    ``"90"/"180"/"270"`` rotate counter-clockwise without any detection.
    Rotation is an exact transpose (no resampling), alpha included.
    """
    if mode == "auto":
        detected = _detect_orientation(img)
        if detected is None:
            return img, ScanStep("orientation", "no-op", "方向检测低置信度,未旋转")
        degrees, why = detected
        if degrees == 0:
            return img, ScanStep("orientation", "no-op", f"检测为正向 0°({why})")
        rotated = _carry_metadata(img.transpose(_PIL_ROTATE[degrees]), img)
        return rotated, ScanStep("orientation", "applied", f"检测 {degrees}° 并校正({why})")
    degrees = int(mode)
    rotated = _carry_metadata(img.transpose(_PIL_ROTATE[degrees]), img)
    return rotated, ScanStep("orientation", "applied", f"手动旋转 {degrees}°(逆时针)")


# --- (3) deskew -------------------------------------------------------------------


def _skew_score(mask: np.ndarray, angle: float) -> float:
    """Row-ink variance of the (padded) ink mask rotated CCW by *angle*."""
    import cv2  # deferred: see the module docstring
    import numpy as np  # deferred: see the module docstring

    matrix = cv2.getRotationMatrix2D((mask.shape[1] / 2.0, mask.shape[0] / 2.0), angle, 1.0)
    rotated = cv2.warpAffine(
        mask,
        matrix,
        (mask.shape[1], mask.shape[0]),
        flags=cv2.INTER_NEAREST,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0,
    )
    rows = rotated.sum(axis=1).astype(np.float64)
    return float(rows.var())


def _detect_skew_angle(img: Image.Image) -> tuple[float, float]:
    """Estimate the CCW correction angle that best aligns the text rows.

    Projection-profile search (the classic deskew approach): rotating the
    ink mask so that text lines become horizontal concentrates ink into
    sharp rows, which maximises the variance of the row-ink profile.  The
    mask is padded by half its size so rotations up to the +/-30 degree
    search window cannot clip content.  Returns ``(angle, improvement)``
    where *improvement* is the best variance over the 0-degree variance
    (1.0 = nothing detectable).
    """
    import cv2  # deferred: see the module docstring
    import numpy as np  # deferred: see the module docstring

    mask = (_ink_mask(img, 400).astype(np.uint8)) * 255
    pad = int(0.5 * max(mask.shape))
    padded = cv2.copyMakeBorder(mask, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=0)
    base = _skew_score(padded, 0.0)
    best_angle, best_score = 0.0, base
    for degrees in range(-30, 31, 2):
        score = _skew_score(padded, float(degrees))
        if score > best_score:
            best_angle, best_score = float(degrees), score
    for quarter in range(-4, 5):  # refine +/- 1.0 degrees in 0.25 steps
        if quarter == 0:
            continue
        candidate = best_angle + quarter * 0.25
        score = _skew_score(padded, candidate)
        if score > best_score:
            best_angle, best_score = candidate, score
    improvement = best_score / base if base > 0 else 1.0
    return best_angle, improvement


def deskew_image(img: Image.Image) -> tuple[Image.Image, ScanStep]:
    """(3) Detect a tilt within +/-20 degrees and rotate it out (FR-15, AC-26).

    No significant tilt -> ``no-op`` (the same object is returned); a tilt
    beyond the detection window -> ``detect-failed`` with the measured
    angle recorded in ``detail``.  The rotation expands the canvas so no
    content is lost; alpha rotates onto a transparent fill.
    """
    angle, improvement = _detect_skew_angle(img)
    if improvement < _DESKEW_MIN_IMPROVE:
        return img, ScanStep("deskew", "no-op", "未检测到显著倾斜")
    if abs(angle) >= DESKEW_MAX_ANGLE:
        return img, ScanStep(
            "deskew",
            "detect-failed",
            f"检测倾角 {angle:+.1f}°,超出 ±20° 检测范围",
        )
    if abs(angle) < _DESKEW_MIN_ANGLE:
        return img, ScanStep("deskew", "no-op", f"检测倾角 {angle:+.1f}°,无需校正")
    rotated = _rotate_image(img, angle)
    detail = (
        f"检测倾角 {angle:+.2f}° 并校正(方差增益 {improvement:.2f}),"
        f"输出 {rotated.width}x{rotated.height}"
    )
    return rotated, ScanStep("deskew", "applied", detail)


# --- (4) border trimming -----------------------------------------------------------


def trim_borders(img: Image.Image) -> tuple[Image.Image, ScanStep]:
    """(4) Crop black / very dark borders by detecting dark rows & columns.

    A row (or column) counts as border when at least 90% of its pixels are
    at or below the dark level; rows and columns are trimmed from the
    outside in until stable.  Nothing dark at the edges -> ``no-op``; a
    crop that would remove almost the whole image (an entirely dark page)
    -> ``detect-failed`` passthrough.  ``detail`` records the per-side
    cropped pixel counts (FR-15).
    """
    gray = _grayscale(img)
    dark = gray <= _TRIM_DARK_LEVEL
    height, width = dark.shape
    cropped = {"top": 0, "bottom": 0, "left": 0, "right": 0}
    sub = dark
    for _ in range(3):  # rows then columns; repeat until stable
        rows = sub.mean(axis=1)
        cols = sub.mean(axis=0)
        sub_height, sub_width = sub.shape
        top = bottom = left = right = 0
        while top + bottom < sub_height - 1 and rows[top] >= _TRIM_BORDER_FRACTION:
            top += 1
        while (
            bottom + top < sub_height - 1 and rows[sub_height - 1 - bottom] >= _TRIM_BORDER_FRACTION
        ):
            bottom += 1
        while left + right < sub_width - 1 and cols[left] >= _TRIM_BORDER_FRACTION:
            left += 1
        while right + left < sub_width - 1 and cols[sub_width - 1 - right] >= _TRIM_BORDER_FRACTION:
            right += 1
        if top == bottom == left == right == 0:
            break
        cropped["top"] += top
        cropped["bottom"] += bottom
        cropped["left"] += left
        cropped["right"] += right
        sub = sub[top : sub_height - bottom, left : sub_width - right]
    if not any(cropped.values()):
        return img, ScanStep("trim", "no-op", "未检测到黑边/暗边")
    new_height = height - cropped["top"] - cropped["bottom"]
    new_width = width - cropped["left"] - cropped["right"]
    if new_height * new_width < _TRIM_MIN_AREA_FRACTION * height * width:
        return img, ScanStep(
            "trim",
            "detect-failed",
            f"裁剪后仅剩 {new_width}x{new_height},疑似整页暗色,放弃裁剪",
        )
    out = img.crop(
        (
            cropped["left"],
            cropped["top"],
            cropped["left"] + new_width,
            cropped["top"] + new_height,
        )
    )
    _carry_metadata(out, img)
    detail = (
        f"裁剪 上{cropped['top']}/下{cropped['bottom']}"
        f"/左{cropped['left']}/右{cropped['right']} 像素,输出 {new_width}x{new_height}"
    )
    return out, ScanStep("trim", "applied", detail)


# --- (5) tone (brightness / contrast) ------------------------------------------------


def _clip_u8(arr: np.ndarray) -> np.ndarray:
    import numpy as np  # deferred: see the module docstring

    return np.clip(arr, 0, 255).astype(np.uint8)


def _apply_tone_matrix(img: Image.Image, shift: int, factor: float, pivot: float) -> Image.Image:
    """``(x - pivot) * factor + pivot + shift`` on the colour bands, alpha kept."""
    import numpy as np  # deferred: see the module docstring

    base = _expand_for_processing(img)
    arr = np.asarray(base).astype(np.float32)
    has_alpha = base.mode in ("LA", "RGBA")
    if arr.ndim == 2:
        adjusted = (arr - pivot) * factor + pivot + shift
    elif has_alpha:
        colour = arr[..., :-1]
        adjusted = (colour - pivot) * factor + pivot + shift
        adjusted = np.concatenate([adjusted, arr[..., -1:]], axis=-1)
    else:
        adjusted = (arr - pivot) * factor + pivot + shift
    out = Image.fromarray(_clip_u8(adjusted))
    return _carry_metadata(out, img)


def _tone_part(
    img: Image.Image, value: int | str, kind: str
) -> tuple[int, float, float, bool, str]:
    """Resolve one tone knob; ``(shift, factor, pivot, needs_change, detail)``.

    *pivot* is the luminance value the contrast expansion centres on: 128
    for a manual value (the conventional editor behaviour), the detected
    mean for ``auto`` -- stretching around the actual mean is mean-preserving,
    so an auto contrast never drags a dark page darker while the auto
    brightness knob is busy lifting it (they correct independent anomalies,
    never fight each other).
    """
    import numpy as np  # deferred: see the module docstring

    luminance = np.asarray(img.convert("L"), dtype=np.float64)
    if value != "auto":
        manual = int(value)
        if kind == "brightness":
            shift = int(round(manual * 127 / 100)) if manual else 0
            return shift, 1.0, 128.0, shift != 0, f"亮度 manual:{manual:+d}"
        factor = 1.0 + manual / 100.0 if manual else 1.0
        return 0, factor, 128.0, manual != 0, f"对比度 manual:{manual:+d}"
    if kind == "brightness":
        mean = float(luminance.mean())
        if mean < _TONE_DARK_BELOW:
            shift = int(round(min(40.0, (128.0 - mean) * 0.5)))
            return shift, 1.0, 128.0, True, f"亮度 auto:均值 {mean:.0f} 偏暗,校正 {shift:+d}"
        if mean > _TONE_BRIGHT_ABOVE:
            shift = int(round(max(-40.0, (128.0 - mean) * 0.5)))
            return shift, 1.0, 128.0, True, f"亮度 auto:均值 {mean:.0f} 偏亮,校正 {shift:+d}"
        return 0, 1.0, 128.0, False, f"亮度 auto:均值 {mean:.0f} 正常,未调整"
    mean = float(luminance.mean())
    std = float(luminance.std())
    if std < _TONE_LOW_CONTRAST_STD:
        factor = min(1.8, 1.0 + (55.0 / max(std, 1e-6) - 1.0) * 0.5)
        return (
            0,
            factor,
            mean,
            True,
            f"对比度 auto:σ {std:.0f} 偏低,围绕均值 {mean:.0f} 增益 x{factor:.2f}",
        )
    return 0, 1.0, 128.0, False, f"对比度 auto:σ {std:.0f} 正常,未调整"


def adjust_tone(
    img: Image.Image, brightness: int | str, contrast: int | str
) -> tuple[Image.Image, ScanStep]:
    """(5) Brightness / contrast, per knob auto or manual (FR-15, AC-28).

    ``"auto"`` fixes only what the histogram flags as abnormal (dark /
    overexposed / low-contrast), conservatively, and is a strict no-op --
    the very same image object -- on normal input (ADR-20).  A manual
    ``-100..100`` value overrides the automatic decision; ``0`` explicitly
    means "leave it alone".  The two knobs are independent: brightness only
    ever shifts, contrast only ever expands (auto: around the detected
    mean, manual: around 128), and their effects compose without fighting.
    """
    shift_b, _factor_b, _pivot_b, needs_b, detail_b = _tone_part(img, brightness, "brightness")
    shift_c, factor_c, pivot_c, needs_c, detail_c = _tone_part(img, contrast, "contrast")
    if not (needs_b or needs_c):
        return img, ScanStep("tone", "no-op", f"{detail_b};{detail_c}")
    out = _apply_tone_matrix(img, shift_b, factor_c, pivot_c)
    return out, ScanStep("tone", "applied", f"{detail_b};{detail_c}")


# --- (6) grayscale / black & white ---------------------------------------------------


def to_grayscale(img: Image.Image) -> Image.Image:
    """(6a) 8-bit grayscale; alpha-carrying input becomes LA (alpha kept)."""
    if img.mode in ("L", "La"):
        return img
    if img.mode in ALPHA_MODES:
        return _carry_metadata(img.convert("LA"), img)
    return _carry_metadata(img.convert("L"), img)


def to_bw(img: Image.Image) -> Image.Image:
    """(6b) 1-bit black & white through an automatic (Otsu) threshold.

    1-bit images cannot carry alpha, so alpha sources are composited onto
    white first (transparent areas read as paper, not ink).
    """
    import numpy as np  # deferred: see the module docstring

    base = img
    if img.mode in ALPHA_MODES or (img.mode == "P" and img.info.get("transparency") is not None):
        base = flatten_alpha(img)
    gray = np.asarray(base.convert("L"), dtype=np.uint8)
    if int(gray.min()) == int(gray.max()):
        # Constant image: Otsu degenerates; fall back to the fixed 128 cut.
        lut = [255 if value >= 128 else 0 for value in range(256)]
    else:
        threshold = _otsu(gray)
        lut = [255 if value > threshold else 0 for value in range(256)]
    binary = base.convert("L").point(lut, mode="1")
    return _carry_metadata(binary, img)


# --- pipeline orchestration (ADR-19) -------------------------------------------------


def apply_scan_pipeline(
    img: Image.Image, opts: ConvertOptions
) -> tuple[Image.Image, list[ScanStep]]:
    """Run the six fixed steps in ADR-19 order (section 3 step 4, FR-15).

    Disabled steps are recorded as ``skipped`` without being invoked (zero
    overhead); detection failures degrade to ``detect-failed`` / ``no-op``
    and never raise (ADR-19).  After any *geometric* correction
    (perspective / orientation / deskew) the EXIF Orientation tag is reset
    to 1 so no viewer re-rotates the pixels.  The sixth step honours the
    ``--bw`` over ``--grayscale`` precedence (PRD 4.2).

    Returns ``(image, steps)`` with the six steps in execution order; an
    empty list means no switch was enabled at all -- the caller then
    records nothing (``FileRecord.steps is None``).
    """
    if not scan_enabled(opts):
        return img, []
    steps: list[ScanStep] = []
    geometry_applied = False

    if opts.perspective:
        img, step = correct_perspective(img)
    else:
        step = ScanStep("perspective", "skipped")
    geometry_applied = geometry_applied or step.status == "applied"
    steps.append(step)

    if opts.orient is not None:
        img, step = rotate_orientation(img, opts.orient)
    else:
        step = ScanStep("orientation", "skipped")
    geometry_applied = geometry_applied or step.status == "applied"
    steps.append(step)

    if opts.deskew:
        img, step = deskew_image(img)
    else:
        step = ScanStep("deskew", "skipped")
    geometry_applied = geometry_applied or step.status == "applied"
    steps.append(step)

    if geometry_applied:
        img = _reset_exif_orientation(img)

    if opts.trim:
        img, step = trim_borders(img)
    else:
        step = ScanStep("trim", "skipped")
    steps.append(step)

    if opts.brightness is not None or opts.contrast is not None:
        img, step = adjust_tone(
            img,
            0 if opts.brightness is None else opts.brightness,
            0 if opts.contrast is None else opts.contrast,
        )
    else:
        step = ScanStep("tone", "skipped")
    steps.append(step)

    if opts.bw:
        img = to_bw(img)
        step = ScanStep("color", "applied", "输出 1-bit 黑白(--bw 优先于 --grayscale)")
    elif opts.grayscale:
        img = to_grayscale(img)
        step = ScanStep("color", "applied", "输出 8-bit 灰度")
    else:
        step = ScanStep("color", "skipped")
    steps.append(step)

    return img, steps
