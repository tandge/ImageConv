"""Single-file conversion pipeline (ARCHITECTURE.md section 3).

``convert_one`` chains the core building blocks::

    loader.load_image -> preprocess -> saver.save_image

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

from imgconv.core.errors import ImageConvError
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
#: PNG/WEBP/TIFF keep alpha; GIF is handled by the GIF pipeline (T-006).
FLATTEN_TARGETS: frozenset[str] = frozenset({"JPEG", "BMP"})


@dataclass
class ConvertOptions:
    """Conversion options (ARCHITECTURE.md section 4).

    ``recursive``/``force``/``overwrite``/``frames`` are batch/CLI concerns
    kept here so the CLI layer (T-007) fills a single options object:
    same-format skipping (``force``) is enforced by the CLI, not by core.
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


def convert_one(src: Path, dst: Path, fmt: str, opts: ConvertOptions) -> FileRecord:
    """Convert the single image at *src* to *fmt* and write it to *dst*.

    Pipeline (ARCHITECTURE.md section 3): safe decode -> EXIF orientation ->
    colour normalisation -> alpha handling -> parameter-table save.

    - Transparency is flattened onto ``opts.bg`` for alpha-less targets
      (JPEG/BMP); PNG/WEBP/TIFF keep their alpha channel.
    - A GIF target is recorded as ``failed`` until T-006 wires up the GIF
      pipeline (the saver raises ``UnsupportedFormatError`` for it).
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
        img = apply_exif_orientation(img)
        img = normalize_color_mode(img)
        if fmt in FLATTEN_TARGETS and img.mode in ALPHA_MODES:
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
