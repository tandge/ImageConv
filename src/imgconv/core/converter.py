"""Single-file conversion pipeline (ARCHITECTURE.md section 3).

``convert_one`` chains the core building blocks::

    loader.load_image -> preprocess (EXIF / colour / alpha) -> saver.save_image

GIF targets additionally go through ``gifops`` (quantisation, transparency,
frame extraction); GIF-to-GIF re-encodes every frame via ``save_all``.

Any ``ImageConvError`` raised along the way is converted into a ``FileRecord``
with ``status="failed"``; conversion errors never propagate to the caller
(NFR-05 batch error isolation is built on top of this guarantee).

Note: ARCHITECTURE.md section 4 lists the data structures under report.py,
while TASKS.md T-005 requires them defined here; converter.py wins until
Primary Dev reconciles the docs (see T-005 delivery notes).
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from PIL import Image

from imgconv.core.errors import ImageConvError
from imgconv.core.gifops import (
    apply_gif_transparency,
    extract_first_frame,
    extract_frames,
    is_animated,
    quantize_to_palette,
    save_gif,
)
from imgconv.core.loader import load_image
from imgconv.core.preprocess import (
    ALPHA_MODES,
    apply_exif_orientation,
    flatten_alpha,
    normalize_color_mode,
)
from imgconv.core.saver import normalize_format, save_image

__all__ = ["ConvertOptions", "FileRecord", "FLATTEN_TARGETS", "convert_one"]

#: Target formats that cannot carry an alpha channel; transparency is
#: flattened onto ``opts.bg`` before saving (ARCHITECTURE.md section 3).
#: PNG/WEBP/TIFF keep alpha; GIF maps alpha to a transparency index instead
#: (see :func:`_to_single_gif_frame`).
FLATTEN_TARGETS: frozenset[str] = frozenset({"JPEG", "BMP"})


@dataclass
class ConvertOptions:
    """Conversion options (ARCHITECTURE.md section 4).

    ``recursive``/``force``/``overwrite``/``frames`` are batch/CLI concerns
    kept here so the CLI layer fills a single options object: same-format
    conversion without ``force`` is rejected by the single-file CLI path
    (T-007) and skipped per file inside ``run_batch`` (T-009).
    """

    quality: int = 85
    lossless: bool = False
    bg: tuple[int, int, int] = (255, 255, 255)
    recursive: bool = True
    force: bool = False
    overwrite: bool = False
    frames: Literal["first", "all"] = "first"


@dataclass
class FileRecord:
    """Outcome of converting a single file (ARCHITECTURE.md section 4).

    ``out_size`` is the byte size of the written file (0 when nothing was
    written); ``duration_ms`` covers the whole pipeline including failures.
    """

    src: Path
    dst: Path
    status: Literal["success", "failed", "skipped"]
    reason: str = ""
    duration_ms: int = 0
    out_size: int = 0


def _elapsed_ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


def _save_params(fmt: str, opts: ConvertOptions) -> dict[str, Any]:
    """Translate ConvertOptions into encoder params for *fmt*.

    ``quality`` applies to the lossy encoders (JPEG/WEBP); ``lossless``
    switches WEBP to lossless output (PRD 4.2: the two are mutually
    exclusive).  PNG/TIFF/BMP are lossless formats and take no quality.
    """
    params: dict[str, Any] = {}
    if fmt == "JPEG":
        params["quality"] = opts.quality
    elif fmt == "WEBP":
        if opts.lossless:
            params["lossless"] = True
        else:
            params["quality"] = opts.quality
    return params


def _to_single_gif_frame(img: Image.Image) -> Image.Image:
    """Prepare one frame for a GIF target: quantise + transparency mapping.

    Alpha-bearing images are quantised to 255 colours plus a transparency
    index (alpha below 128 becomes transparent, TASKS.md T-003); opaque
    images get the full 256-colour adaptive palette (ADR-03).
    """
    if img.mode in ALPHA_MODES:
        return apply_gif_transparency(img)
    return quantize_to_palette(img)


def convert_one(src: Path, dst: Path, fmt: str, opts: ConvertOptions) -> FileRecord:
    """Convert the single image at *src* to *fmt* and write it to *dst*.

    Pipeline (ARCHITECTURE.md section 3): safe decode -> EXIF orientation ->
    colour normalisation -> alpha handling -> parameter-table save.

    - Transparency is flattened onto ``opts.bg`` for alpha-less targets
      (JPEG/BMP); PNG/WEBP/TIFF keep their alpha channel.
    - GIF targets: an animated source contributes its first frame unless the
      source is a GIF too; colour data is adaptively quantised and alpha is
      mapped to a transparency index (threshold 128).  GIF -> GIF re-encodes
      every frame via ``save_all`` (ADR-04/NFR-07, no silent frame loss).
    - Same-format conversions run directly here; ``--force`` enforcement
      belongs to the CLI layer (T-007).
    - *fmt* accepts CLI spellings (``"jpg"``) via the saver's alias map.

    Never raises for conversion errors: any ``ImageConvError`` becomes
    ``FileRecord(status="failed")`` with ``str(exc)`` as the reason.
    """
    started = time.perf_counter()
    src = Path(src)
    dst = Path(dst)
    fmt = normalize_format(fmt)
    try:
        img = load_image(src)
        animated = is_animated(img)  # closed-file safe (re-opens when needed)
        if fmt == "GIF" and (img.format or "").upper() == "GIF":
            # GIF -> GIF: faithful re-encode, every frame preserved.
            save_gif(extract_frames(img), dst, save_all=True)
        else:
            if animated:
                img = extract_first_frame(img)
            img = apply_exif_orientation(img)
            img = normalize_color_mode(img)
            if fmt == "GIF":
                img = _to_single_gif_frame(img)
            elif fmt in FLATTEN_TARGETS and img.mode in ALPHA_MODES:
                img = flatten_alpha(img, opts.bg)
            save_image(img, dst, fmt, _save_params(fmt, opts))
    except ImageConvError as exc:
        return FileRecord(
            src=src,
            dst=dst,
            status="failed",
            reason=str(exc),
            duration_ms=_elapsed_ms(started),
        )
    return FileRecord(
        src=src,
        dst=dst,
        status="success",
        duration_ms=_elapsed_ms(started),
        out_size=dst.stat().st_size,
    )
