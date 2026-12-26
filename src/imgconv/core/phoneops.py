"""Phone-photo document optimisation sub-pipeline (T-GUI-19, FR-31, ADR-41).

Fixed seven sub-steps, never reordered (ARCHITECTURE.md section 3 step 4 /
section 4 / ADR-41)::

    (1) denoise -> (2) page_locate -> (3) background -> (4) illumination
    -> (5) bleed_through -> (6) sharpen -> (7) line_height

The whole pipeline runs in the grayscale domain and returns an ``L`` mode
image: alpha-carrying inputs are first composited onto a paper-white
background, then converted to luminance.  ``apply_phone_pipeline`` is the
only orchestration entry point; the FR-15 scan pipeline (``scanops``)
delegates to it between border trimming and brightness/contrast.

Design rules locked by ADR-41:

* **Denoise, "better too light than too heavy"**: salt & pepper noise
  (``|gray - medianBlur(gray, 3)| > 40`` on at least 1% of pixels) uses a
  3x3 median filter; otherwise high-resolution large text (estimated
  character height >= 40px, within the NLM pixel budget) uses
  ``fastNlMeansDenoising``; everything else (small text / unknown) uses a
  gentle ``bilateralFilter``.  Parameters are module constants so strokes
  are never broken or glued together.
* **Illumination flattening**: background estimation (morphological closing
  + Gaussian low-pass) followed by per-pixel division
  ``clip(gray * 255 / max(bg, eps), 0, 255)``.  A global brightness /
  contrast stretch is explicitly forbidden because it cannot cancel a
  multiplicative shadow gradient.
* **Bleed-through removal**: global min-max normalisation -> global
  threshold (Otsu / fixed global cut) -> ``connectedComponentsWithStats``
  ink-depth filtering (shallow components are discarded as a whole).  Local
  adaptive thresholds (Sauvola / ``cv2.adaptiveThreshold``) are explicitly
  forbidden because they amplify faint bleed-through into foreground.
* **Sharpen**: ``blur_score`` (Laplacian variance on an analysis copy whose
  longest side is <= 1024) selects the Unsharp Mask amount: >= 200 is sharp
  (no sharpening), < 30 is severe defocus (``detect-failed``, skip and
  count as degraded), the middle maps linearly to ``[0, 1.2]``.  OpenCV has
  no ``unsharpMask``; it is implemented as ``GaussianBlur + addWeighted``.
* **Line-height normalisation**: estimated character height below 24px is
  scaled up to 32px, above 40px scaled down to 32px, inside 24..40 is a
  no-op; the scale factor is clamped to ``[1/3, 3]``; shrinking uses
  ``INTER_AREA`` and enlarging ``INTER_CUBIC``.  Pixel dimensions change,
  ``info["dpi"]`` does not (FR-14 resampling remains the last
  interpolation).

Degradation never raises: page-locate misses, background / illumination /
bleed-through estimation failures and severe defocus become
``detect-failed`` for that sub-step and the rest of the pipeline continues
with the previous raster.  The caller (``scanops``) merges any
``detect-failed`` sub-step into one ``ScanStep(name="phone",
status="detect-failed")`` so the GUI shows a "degraded" badge instead of a
failure.  Pure no-ops (already sharp, line height already in range, no
text) are never degraded.

``cv2`` / ``numpy`` are imported lazily inside the functions: importing
this module costs nothing while ``phone_optimize`` is disabled (zero
overhead, ARCHITECTURE.md section 3) and the CLI never loads the native
stacks through this module.  There is no randomness; identical inputs and
OpenCV versions produce pixel-identical outputs.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from PIL import Image

from imgconv.core.preprocess import ALPHA_MODES, flatten_alpha

if TYPE_CHECKING:
    import numpy as np

__all__ = [
    "PHONE_BLUR_ANALYSIS_MAX_SIDE",
    "PHONE_BLUR_DEFOCUS_THRESHOLD",
    "PHONE_BLUR_SHARP_THRESHOLD",
    "PHONE_CHAR_HEIGHT_MAX_PX",
    "PHONE_CHAR_HEIGHT_MIN_PX",
    "PHONE_CHAR_HEIGHT_SCALE_MAX",
    "PHONE_CHAR_HEIGHT_TARGET_PX",
    "PHONE_ESTIMATE_MAX_SIDE",
    "PHONE_NLM_MIN_CHAR_HEIGHT_PX",
    "PHONE_SALT_PEPPER_RATIO",
    "PHONE_SHARPEN_MAX_AMOUNT",
    "PHONE_SHARPEN_SIGMA",
    "PHONE_STEP_LABELS",
    "PhoneStep",
    "apply_phone_pipeline",
    "blur_score",
    "estimate_char_height",
    "phone_step_detail",
    "sharpen_amount",
    "unsharp_mask",
]

# --- module-level tuning constants (ADR-41, parameterised for unit tests) -------

PHONE_CHAR_HEIGHT_MIN_PX: float = 24.0
"""Line-height normalisation: character heights below this are enlarged."""

PHONE_CHAR_HEIGHT_MAX_PX: float = 40.0
"""Line-height normalisation: character heights above this are shrunk."""

PHONE_CHAR_HEIGHT_TARGET_PX: float = 32.0
"""Target character height used when outside the 24..40px band."""

PHONE_CHAR_HEIGHT_SCALE_MAX: float = 3.0
"""Line-height normalisation scale limit; the applied scale is clamped to 1/3..3."""

PHONE_ESTIMATE_MAX_SIDE: int = 1600
"""Longest side of the analysis copy used by ``estimate_char_height``."""

PHONE_BLUR_ANALYSIS_MAX_SIDE: int = 1024
"""Longest side of the analysis copy used by ``blur_score``."""

PHONE_BLUR_SHARP_THRESHOLD: float = 200.0
"""Laplacian variance at or above this means "already sharp" (no sharpening)."""

PHONE_BLUR_DEFOCUS_THRESHOLD: float = 30.0
"""Laplacian variance below this means "severely defocused" (skip + degrade)."""

PHONE_SHARPEN_MAX_AMOUNT: float = 1.2
"""Largest Unsharp Mask amount."""

PHONE_SHARPEN_SIGMA: float = 1.5
"""Gaussian blur sigma (pixels) used by the Unsharp Mask."""

PHONE_NLM_MIN_CHAR_HEIGHT_PX: float = 40.0
"""Character height at/above which high-resolution text selects NLM denoising."""

PHONE_SALT_PEPPER_RATIO: float = 0.01
"""Ratio of ``|gray - medianBlur(gray, 3)| > 40`` pixels taken as salt & pepper."""

#: Human-readable sub-step labels used in merged ``ScanStep(name="phone")``
#: details (GUI degraded detail lines read "页面定位:未检出文档边界" etc.).
PHONE_STEP_LABELS: dict[str, str] = {
    "denoise": "去噪",
    "page_locate": "页面定位",
    "background": "背景剔除",
    "illumination": "光照平坦化",
    "bleed_through": "透字清除",
    "sharpen": "锐化",
    "line_height": "行高归一化",
}

# --- internal tuning -----------------------------------------------------------

#: NLM is O(pixels * search window); keep it off large (e.g. 12MP) rasters so a
#: phone photo stays in the "a few seconds" budget -- such inputs fall back to
#: the gentle bilateral filter.
_NLM_MAX_PIXELS = 2_000_000
#: Salt & pepper candidate: luminance difference from the 3x3 median.
_SALT_PEPPER_DIFF = 40.0
#: Page locate: detection copy longest side, minimum page area fraction, minimum
#: page/surround contrast and minimum cropped side in pixels.
_PAGE_MAX_DETECT_SIDE = 640
_PAGE_MIN_AREA = 0.15
_PAGE_MIN_CONTRAST = 40.0
_PAGE_MIN_SIDE = 32
#: Page locate: a crop covering at least this fraction of both dimensions is
#: treated as "the page already fills the frame" (no-op).
_PAGE_FULL_FRAME = 0.98
#: Background: high percentile estimating the paper white point.
_BACKGROUND_PAPER_PERCENTILE = 90.0
#: Illumination: analysis copy longest side, closing kernel bounds and floor.
_ILLUMINATION_MAX_SIDE = 512
_ILLUMINATION_MIN_KERNEL = 15
_ILLUMINATION_MAX_KERNEL = 61
_ILLUMINATION_EPS = 1.0
#: Bleed-through: candidate cut floor / ceiling and minimum component ink depth
#: (255 - mean normalised luminance) that keeps a component as body text.
_BLEED_CUT_FLOOR = 235.0
_BLEED_CUT_CEIL = 250.0
_BLEED_MIN_DEPTH = 100.0
#: A genuine bleed-through component must be uniformly shallow (no pixel at
#: body-ink depth) and large enough to be a ghost glyph/region, not paper noise.
_BLEED_MIN_COMPONENT_AREA = 100
#: Character-height estimates: valid connected components.
_CHAR_MIN_ASPECT = 0.05
_CHAR_MAX_ASPECT = 10.0
_CHAR_MIN_SIDE = 3
_CHAR_MIN_AREA = 4
_CHAR_MAX_HEIGHT_FRACTION = 0.4
_CHAR_MAX_AREA_FRACTION = 0.1

PhoneStepName = Literal[
    "denoise",
    "page_locate",
    "background",
    "illumination",
    "bleed_through",
    "sharpen",
    "line_height",
]
PhoneStepStatus = Literal["applied", "skipped", "detect-failed", "no-op"]


@dataclass
class PhoneStep:
    """Outcome of one phone-optimisation sub-step (ARCHITECTURE.md section 4).

    ``detail`` carries the key detection values in human-readable form:
    denoise strategy, crop box, paper level, character height, blur score,
    sharpening amount or scale ratio.
    """

    name: PhoneStepName
    status: PhoneStepStatus
    detail: str = ""


class _StepFailure(Exception):
    """Internal signal for a graceful ``detect-failed`` sub-step outcome."""


# --- shared helpers -------------------------------------------------------------


def _to_gray_array(img: Image.Image) -> np.ndarray:
    """Grayscale uint8 HxW array; alpha is composited onto paper white first.

    Always returns an independent copy so no pipeline sub-step can mutate the
    caller's image through a shared buffer.
    """
    import numpy as np

    source = img
    if img.mode in ALPHA_MODES or (img.mode == "P" and img.info.get("transparency") is not None):
        source = flatten_alpha(img, (255, 255, 255)).convert("L")
    elif img.mode != "L":
        source = img.convert("L")
    return np.array(source, dtype=np.uint8, copy=True)


def _carry_metadata(new_img: Image.Image, old_img: Image.Image) -> Image.Image:
    """Copy ``info`` (including ``dpi``) and ``filename`` onto a derived image."""
    new_img.info = dict(old_img.info)
    filename = getattr(old_img, "filename", None)
    if filename:
        new_img.filename = filename
    return new_img


def _downscale_max_side(gray: np.ndarray, max_side: int) -> np.ndarray:
    """Shrink *gray* so its longest side is at most *max_side* (INTER_AREA)."""
    import cv2

    height, width = gray.shape[:2]
    if max(height, width) <= max_side:
        return gray
    factor = max_side / float(max(height, width))
    new_size = (max(1, round(width * factor)), max(1, round(height * factor)))
    return cv2.resize(gray, new_size, interpolation=cv2.INTER_AREA)


def _otsu(gray: np.ndarray) -> float:
    import cv2

    threshold, _ = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    return float(threshold)


# --- character height estimation -------------------------------------------------


def _estimate_char_height_from_gray(gray: np.ndarray) -> float | None:
    """Median valid connected-component height in full-resolution pixels."""
    import cv2
    import numpy as np

    height, width = gray.shape[:2]
    if height < _CHAR_MIN_SIDE or width < _CHAR_MIN_SIDE:
        return None
    analysis = _downscale_max_side(gray, PHONE_ESTIMATE_MAX_SIDE)
    threshold = _otsu(analysis)
    h_an, w_an = analysis.shape[:2]
    if threshold <= 0.0:
        return None
    ink = (analysis <= threshold).astype(np.uint8)
    count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(ink, connectivity=8)
    if count <= 1:
        return None
    frame_area = float(h_an * w_an)
    heights: list[float] = []
    for label in range(1, count):
        x, y, comp_w, comp_h, area = (int(v) for v in stats[label])
        if area < _CHAR_MIN_AREA or comp_h < _CHAR_MIN_SIDE:
            continue
        if comp_h > _CHAR_MAX_HEIGHT_FRACTION * h_an:
            continue
        if area > _CHAR_MAX_AREA_FRACTION * frame_area:
            continue
        aspect = comp_w / float(comp_h)
        if aspect < _CHAR_MIN_ASPECT or aspect > _CHAR_MAX_ASPECT:
            continue
        if x <= 0 or y <= 0 or x + comp_w >= w_an or y + comp_h >= h_an:
            continue
        heights.append(float(comp_h))
    if not heights:
        return None
    median_height = float(np.median(np.asarray(heights, dtype=np.float64)))
    return median_height * (height / float(h_an))


def estimate_char_height(img: Image.Image) -> float | None:
    """Estimate the median character height in pixels (FR-31, ADR-41).

    Grayscale -> an analysis copy whose longest side is <= 1600 (INTER_AREA)
    -> Otsu ink mask -> ``connectedComponentsWithStats`` -> drop tiny / huge /
    odd-aspect / border-touching components -> median component height mapped
    back to full resolution.  Returns ``None`` when no valid component exists
    (blank page, no text); callers treat ``None`` conservatively.
    """
    return _estimate_char_height_from_gray(_to_gray_array(img))


# --- blur score / sharpening ------------------------------------------------------


def _blur_score_from_gray(gray: np.ndarray) -> float:
    import cv2

    analysis = _downscale_max_side(gray, PHONE_BLUR_ANALYSIS_MAX_SIDE)
    return float(cv2.Laplacian(analysis, cv2.CV_64F).var())


def blur_score(img: Image.Image) -> float:
    """Sharpness metric: Laplacian variance on a <=1024-side analysis copy.

    Grayscale -> INTER_AREA copy when the longest side exceeds 1024 ->
    ``cv2.Laplacian(gray, cv2.CV_64F).var()``.  Larger means sharper.
    """
    return _blur_score_from_gray(_to_gray_array(img))


def sharpen_amount(score: float) -> float | None:
    """Map a blur score to an Unsharp Mask amount (FR-31, ADR-41).

    ``score >= 200`` -> ``0.0`` (already sharp, no sharpening);
    ``score < 30`` -> ``None`` (severe defocus, skip sharpening and count as
    degraded); in between the amount is linear from 1.2 down to 0, clamped to
    ``[0, 1.2]``.
    """
    if score >= PHONE_BLUR_SHARP_THRESHOLD:
        return 0.0
    if score < PHONE_BLUR_DEFOCUS_THRESHOLD:
        return None
    span = PHONE_BLUR_SHARP_THRESHOLD - PHONE_BLUR_DEFOCUS_THRESHOLD
    amount = PHONE_SHARPEN_MAX_AMOUNT * (PHONE_BLUR_SHARP_THRESHOLD - score) / span
    return float(min(PHONE_SHARPEN_MAX_AMOUNT, max(0.0, amount)))


def unsharp_mask(gray: np.ndarray, amount: float, sigma: float = PHONE_SHARPEN_SIGMA) -> np.ndarray:
    """Unsharp Mask implemented with ``GaussianBlur + addWeighted``.

    OpenCV has no ``cv2.unsharpMask`` (ADR-41); ``addWeighted`` saturates to
    uint8 0..255 so overshoot is clipped.  ``amount <= 0`` returns *gray*
    unchanged.
    """
    import cv2

    if amount <= 0.0:
        return gray
    blurred = cv2.GaussianBlur(gray, (0, 0), sigma)
    return cv2.addWeighted(gray, 1.0 + amount, blurred, -amount, 0.0)


# --- sub-steps -------------------------------------------------------------------


def _denoise(gray: np.ndarray) -> tuple[np.ndarray, PhoneStep]:
    """(1) Adaptive, gentle denoising: median / NLM / bilateral."""
    import cv2
    import numpy as np

    median = cv2.medianBlur(gray, 3)
    diff = np.abs(gray.astype(np.int16) - median.astype(np.int16))
    ratio = float((diff > _SALT_PEPPER_DIFF).mean())
    if ratio >= PHONE_SALT_PEPPER_RATIO:
        detail = f"检测到椒盐噪声(候选像素 {ratio:.1%}),采用 3x3 中值滤波"
        return median, PhoneStep("denoise", "applied", detail)
    char_height = _estimate_char_height_from_gray(gray)
    pixels = int(gray.shape[0]) * int(gray.shape[1])
    if (
        char_height is not None
        and char_height >= PHONE_NLM_MIN_CHAR_HEIGHT_PX
        and pixels <= _NLM_MAX_PIXELS
    ):
        out = cv2.fastNlMeansDenoising(gray, None, h=5, templateWindowSize=7, searchWindowSize=21)
        detail = (
            f"高分辨率大字(字符高度 {char_height:.1f}px ≥ "
            f"{PHONE_NLM_MIN_CHAR_HEIGHT_PX:.0f}px),采用非局部均值去噪(NLM)"
        )
        return out, PhoneStep("denoise", "applied", detail)
    out = cv2.bilateralFilter(gray, 5, 25, 25)
    if char_height is None:
        detail = "采用双边滤波(未检测到文字)"
    else:
        detail = (
            f"采用双边滤波(字符高度 {char_height:.1f}px < " f"{PHONE_NLM_MIN_CHAR_HEIGHT_PX:.0f}px)"
        )
    return out, PhoneStep("denoise", "applied", detail)


def _page_locate(gray: np.ndarray) -> tuple[np.ndarray, PhoneStep]:
    """(2) Locate the document page and crop away the surround."""
    import cv2
    import numpy as np

    height, width = gray.shape[:2]
    if min(height, width) < _PAGE_MIN_SIDE:
        return gray, PhoneStep("page_locate", "detect-failed", "未检出文档边界(图像过小)")
    if int(gray.max()) - int(gray.min()) < 10:
        return gray, PhoneStep("page_locate", "detect-failed", "未检出文档边界(图像无明暗对比)")
    detect = _downscale_max_side(gray, _PAGE_MAX_DETECT_SIDE)
    detect_h, detect_w = detect.shape[:2]
    blurred = cv2.GaussianBlur(detect, (5, 5), 0)
    _, page_mask = cv2.threshold(blurred, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    bright_fraction = float(page_mask.mean() / 255.0)
    if not 0.02 <= bright_fraction <= 0.995:
        return gray, PhoneStep(
            "page_locate", "detect-failed", f"未检出文档边界(亮区占比 {bright_fraction:.0%})"
        )
    closed = cv2.morphologyEx(page_mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8), iterations=2)
    contours, _hierarchy = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return gray, PhoneStep("page_locate", "detect-failed", "未检出文档边界(无轮廓)")
    page = max(contours, key=cv2.contourArea)
    frame_area = float(detect_h * detect_w)
    if cv2.contourArea(page) < _PAGE_MIN_AREA * frame_area:
        return gray, PhoneStep("page_locate", "detect-failed", "未检出文档边界(页面区域过小)")
    inside = np.zeros(detect.shape, dtype=np.uint8)
    cv2.drawContours(inside, [page], -1, 1, thickness=cv2.FILLED)
    inside_mask = inside.astype(bool)
    inside_fraction = float(inside_mask.mean())
    if inside_fraction > 0.95:
        return gray, PhoneStep("page_locate", "no-op", "页面占满画面,无需裁剪")
    outside_mask = ~inside_mask
    contrast = float(blurred[inside_mask].mean()) - float(blurred[outside_mask].mean())
    if contrast < _PAGE_MIN_CONTRAST:
        return gray, PhoneStep(
            "page_locate",
            "detect-failed",
            f"未检出文档边界(页面与背景对比度 {contrast:.0f} 不足)",
        )
    perimeter = cv2.arcLength(page, True)
    approx = cv2.approxPolyDP(page, 0.02 * perimeter, True)
    if len(approx) == 4:
        points = approx.reshape(-1, 2)
        x0, x1 = int(points[:, 0].min()), int(points[:, 0].max()) + 1
        y0, y1 = int(points[:, 1].min()), int(points[:, 1].max()) + 1
        method = "四边形"
    else:
        bx, by, bw, bh = cv2.boundingRect(page)
        x0, y0, x1, y1 = bx, by, bx + bw, by + bh
        method = "外接框"
    scale_x = width / float(detect_w)
    scale_y = height / float(detect_h)
    left = max(0, min(width - 1, int(round(x0 * scale_x))))
    top = max(0, min(height - 1, int(round(y0 * scale_y))))
    right = max(left + 1, min(width, int(round(x1 * scale_x))))
    bottom = max(top + 1, min(height, int(round(y1 * scale_y))))
    crop_w = right - left
    crop_h = bottom - top
    if crop_w < _PAGE_MIN_SIDE or crop_h < _PAGE_MIN_SIDE:
        return gray, PhoneStep("page_locate", "detect-failed", "未检出文档边界(裁剪区域过小)")
    if crop_w >= _PAGE_FULL_FRAME * width and crop_h >= _PAGE_FULL_FRAME * height:
        return gray, PhoneStep("page_locate", "no-op", "页面占满画面,无需裁剪")
    cropped = np.ascontiguousarray(gray[top:bottom, left:right])
    detail = (
        f"定位页面({method})并裁剪,裁剪框 ({left},{top})-({right},{bottom}),"
        f"输出 {crop_w}x{crop_h}"
    )
    return cropped, PhoneStep("page_locate", "applied", detail)


def _remove_background(gray: np.ndarray) -> tuple[np.ndarray, PhoneStep]:
    """(3) Estimate the paper brightness and normalise it to white."""
    import numpy as np

    low = int(gray.min())
    high = int(gray.max())
    if low == high:
        if low >= 250:
            return gray, PhoneStep("background", "no-op", "纸面底色已为白底")
        raise _StepFailure("背景估计异常(图像亮度一致,方差为零)")
    paper = float(np.percentile(gray, _BACKGROUND_PAPER_PERCENTILE))
    if paper < 10.0:
        raise _StepFailure(f"背景估计异常(纸面过暗:{paper:.0f})")
    factor = 255.0 / paper
    if abs(factor - 1.0) <= 0.02:
        return gray, PhoneStep("background", "no-op", f"纸面底色已接近白底(估计 {paper:.0f})")
    scaled = np.clip(gray.astype(np.float32) * factor, 0.0, 255.0).astype(np.uint8)
    detail = f"纸面背景估计 {paper:.0f},归一至白底(x{factor:.2f})"
    return scaled, PhoneStep("background", "applied", detail)


def _flatten_illumination(gray: np.ndarray) -> tuple[np.ndarray, PhoneStep]:
    """(4) Background estimation + per-pixel division (never global stretching)."""
    import cv2
    import numpy as np

    if int(gray.min()) == int(gray.max()):
        return gray, PhoneStep("illumination", "no-op", "图像亮度一致,无需光照平坦化")
    height, width = gray.shape[:2]
    analysis = _downscale_max_side(gray, _ILLUMINATION_MAX_SIDE)
    short_side = min(analysis.shape[:2])
    kernel_size = max(_ILLUMINATION_MIN_KERNEL, min(_ILLUMINATION_MAX_KERNEL, short_side // 10))
    if kernel_size % 2 == 0:
        kernel_size += 1
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (kernel_size, kernel_size))
    closed = cv2.morphologyEx(analysis, cv2.MORPH_CLOSE, kernel)
    sigma = max(3.0, short_side / 40.0)
    background = cv2.GaussianBlur(closed, (0, 0), sigma)
    if int(background.max()) < 1:
        raise _StepFailure("背景估计失败(背景估计值全为零)")
    if (analysis.shape[1], analysis.shape[0]) != (width, height):
        background = cv2.resize(background, (width, height), interpolation=cv2.INTER_LINEAR)
    background_f = np.maximum(background.astype(np.float32), np.float32(_ILLUMINATION_EPS))
    divided = np.clip(
        gray.astype(np.float32) * np.float32(255.0) / background_f, 0.0, 255.0
    ).astype(np.uint8)
    if np.array_equal(divided, gray):
        return gray, PhoneStep("illumination", "no-op", "光照已均匀,无需平坦化")
    detail = (
        f"背景估计+逐像素除法(闭运算核 {kernel_size}x{kernel_size},"
        f"背景 {int(background.min())}~{int(background.max())})"
    )
    return divided, PhoneStep("illumination", "applied", detail)


def _remove_bleed_through(gray: np.ndarray) -> tuple[np.ndarray, PhoneStep]:
    """(5) Global normalise -> global threshold -> connected-component depth filter."""
    import cv2
    import numpy as np

    low = float(gray.min())
    high = float(gray.max())
    span = high - low
    if span <= 0.0:
        return gray, PhoneStep("bleed_through", "no-op", "未检出浅色透字(图像无墨迹)")
    # 1) global min-max normalisation to 0..255
    normalised = np.clip(
        (gray.astype(np.float32) - np.float32(low)) * np.float32(255.0 / span),
        0.0,
        255.0,
    ).astype(np.uint8)
    # 2) global threshold only (Otsu + fixed global cut); no local adaptive threshold
    otsu = _otsu(normalised)
    cut = min(_BLEED_CUT_CEIL, max(otsu, _BLEED_CUT_FLOOR))
    candidate = (normalised < cut).astype(np.uint8)
    # 3) connected-component ink-depth filtering: only components that are
    #    uniformly shallow (reverse-side bleed-through) are whitened as a
    #    whole.  A component mixing faint pixels with body ink (halos connect
    #    them at the 235 candidate cut) is real text -- erasing it would delete
    #    strokes and fragment lines, so it is left untouched.
    count, labels, stats, _centroids = cv2.connectedComponentsWithStats(candidate, connectivity=8)
    if count <= 1:
        return gray, PhoneStep("bleed_through", "no-op", "未检出浅色透字")
    flat_labels = labels.ravel()
    flat_normalised = normalised.ravel()
    sums = np.bincount(flat_labels, weights=flat_normalised, minlength=count)
    counts = np.bincount(flat_labels, minlength=count)
    means = sums / np.maximum(counts, 1)
    depths = 255.0 - means
    ink_ceiling = 255.0 - _BLEED_MIN_DEPTH
    strong_ink = (flat_normalised <= ink_ceiling).astype(np.float32)
    strong_counts = np.bincount(flat_labels, weights=strong_ink, minlength=count)
    areas = stats[:, cv2.CC_STAT_AREA]
    remove = (
        (depths < _BLEED_MIN_DEPTH) & (strong_counts == 0) & (areas >= _BLEED_MIN_COMPONENT_AREA)
    )
    remove[0] = False
    removed = int(remove.sum())
    if removed == 0:
        return gray, PhoneStep("bleed_through", "no-op", "未检出浅色透字")
    out = gray.copy()
    out[remove[labels]] = 255
    detail = (
        f"全局归一化+Otsu 全局阈值({otsu:.0f})→候选阈值 {cut:.0f}+"
        f"连通域墨色深度过滤(深度 < {_BLEED_MIN_DEPTH:.0f}),清除 {removed} 个浅色连通域"
    )
    return out, PhoneStep("bleed_through", "applied", detail)


def _sharpen(gray: np.ndarray) -> tuple[np.ndarray, PhoneStep]:
    """(6) Blur-score adaptive Unsharp Mask (sharp -> skipped, defocus -> degraded)."""
    import numpy as np

    score = _blur_score_from_gray(gray)
    amount = sharpen_amount(score)
    if amount is None:
        detail = f"严重失焦已跳过(blur_score {score:.1f} < " f"{PHONE_BLUR_DEFOCUS_THRESHOLD:.0f})"
        return gray, PhoneStep("sharpen", "detect-failed", detail)
    if amount <= 0.0:
        detail = f"图像清晰,无需锐化(blur_score {score:.1f} ≥ " f"{PHONE_BLUR_SHARP_THRESHOLD:.0f})"
        return gray, PhoneStep("sharpen", "skipped", detail)
    sharpened = np.ascontiguousarray(unsharp_mask(gray, amount, PHONE_SHARPEN_SIGMA))
    detail = (
        f"blur_score {score:.1f},Unsharp Mask amount {amount:.2f}," f"sigma {PHONE_SHARPEN_SIGMA}"
    )
    return sharpened, PhoneStep("sharpen", "applied", detail)


def _normalize_line_height(gray: np.ndarray) -> tuple[np.ndarray, PhoneStep]:
    """(7) Scale the raster so character height lands in 24..40px (target 32)."""
    import cv2

    char_height = _estimate_char_height_from_gray(gray)
    if char_height is None:
        return gray, PhoneStep("line_height", "no-op", "未检测到文字,跳过行高归一化")
    if PHONE_CHAR_HEIGHT_MIN_PX <= char_height <= PHONE_CHAR_HEIGHT_MAX_PX:
        return gray, PhoneStep(
            "line_height",
            "no-op",
            f"字符高度 {char_height:.1f}px 已在 "
            f"{PHONE_CHAR_HEIGHT_MIN_PX:.0f}~{PHONE_CHAR_HEIGHT_MAX_PX:.0f}px 范围内,无需缩放",
        )
    scale = PHONE_CHAR_HEIGHT_TARGET_PX / char_height
    scale = min(
        PHONE_CHAR_HEIGHT_SCALE_MAX,
        max(1.0 / PHONE_CHAR_HEIGHT_SCALE_MAX, scale),
    )
    height, width = gray.shape[:2]
    new_width = max(1, round(width * scale))
    new_height = max(1, round(height * scale))
    if new_width == width and new_height == height:
        return gray, PhoneStep(
            "line_height",
            "no-op",
            f"字符高度 {char_height:.1f}px,缩放后尺寸不变({new_width}x{new_height})",
        )
    interpolation = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_CUBIC
    name = "INTER_AREA" if scale < 1.0 else "INTER_CUBIC"
    resized = cv2.resize(gray, (new_width, new_height), interpolation=interpolation)
    detail = (
        f"字符高度 {char_height:.1f}px,缩放 x{scale:.3f}({name})," f"输出 {new_width}x{new_height}"
    )
    return resized, PhoneStep("line_height", "applied", detail)


# --- orchestration ---------------------------------------------------------------


def _run_substep(
    steps: list[PhoneStep],
    name: PhoneStepName,
    func,
    gray: np.ndarray,
) -> np.ndarray:
    """Run one sub-step, degrading exceptions into ``detect-failed`` records."""
    try:
        new_gray, step = func(gray)
    except _StepFailure as exc:
        steps.append(PhoneStep(name, "detect-failed", str(exc)))
        return gray
    except Exception as exc:  # noqa: BLE001 - degradation guarantee (ADR-41)
        steps.append(PhoneStep(name, "detect-failed", f"处理异常: {exc}"))
        return gray
    steps.append(step)
    return new_gray


def apply_phone_pipeline(img: Image.Image) -> tuple[Image.Image, list[PhoneStep]]:
    """Run the fixed seven phone-photo sub-steps in order (FR-31, ADR-41).

    Returns ``(image, steps)``: an ``L`` mode grayscale image carrying the
    source metadata (``info`` / ``filename``, including ``dpi``) and the seven
    ``PhoneStep`` records in execution order.  Alpha sources are composited
    onto paper white before grayscale conversion.  Sub-step failures degrade
    to ``detect-failed`` and never raise; the input image is never modified.
    """
    import numpy as np

    gray = _to_gray_array(img)
    steps: list[PhoneStep] = []
    gray = _run_substep(steps, "denoise", _denoise, gray)
    gray = _run_substep(steps, "page_locate", _page_locate, gray)
    gray = _run_substep(steps, "background", _remove_background, gray)
    gray = _run_substep(steps, "illumination", _flatten_illumination, gray)
    gray = _run_substep(steps, "bleed_through", _remove_bleed_through, gray)
    gray = _run_substep(steps, "sharpen", _sharpen, gray)
    gray = _run_substep(steps, "line_height", _normalize_line_height, gray)
    out = Image.fromarray(np.ascontiguousarray(gray))
    return _carry_metadata(out, img), steps


def phone_step_detail(steps: Sequence[PhoneStep]) -> str:
    """Merge sub-step records into one ``ScanStep(name="phone")`` detail.

    ``detect-failed`` / ``no-op`` sub-steps contribute their human-readable
    reason (``页面定位:未检出文档边界``); applied / skipped sub-steps
    contribute their label + status.  Used by ``scanops`` so the GUI degraded
    detail line names the affected sub-steps and reasons.
    """
    parts: list[str] = []
    for step in steps:
        label = PHONE_STEP_LABELS.get(step.name, step.name)
        if step.status in ("detect-failed", "no-op") and step.detail:
            parts.append(f"{label}:{step.detail}")
        else:
            parts.append(f"{label}:{step.status}")
    return "; ".join(parts)
