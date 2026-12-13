"""Single-file conversion pipeline (ARCHITECTURE.md section 3).

``convert_one`` chains the core building blocks::

    loader.load_image -> preprocess (EXIF / colour / alpha) -> saver.save_image

GIF targets additionally go through ``gifops`` (quantisation, transparency,
frame extraction); GIF-to-GIF re-encodes every frame via ``save_all``.

With ``opts.frames == "all"`` (T-013) an animated source -- multi-frame GIF,
multi-page TIFF -- is instead exported frame by frame as
``<dst stem>_frame001.<ext>`` (3-digit counter from 001); frames come from
``gifops.extract_frames`` (ADR-08 filename re-open contract), never from a
second frame-walking implementation.  Static sources convert normally,
identical to ``frames="first"``.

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

from imgconv.core.errors import DecodeError, ImageConvError
from imgconv.core.gifops import (
    apply_gif_transparency,
    extract_first_frame,
    extract_frames,
    is_animated,
    quantize_to_palette,
    save_gif,
)
from imgconv.core.loader import detect_format, load_image
from imgconv.core.preprocess import (
    ALPHA_MODES,
    apply_exif_orientation,
    flatten_alpha,
    normalize_color_mode,
)
from imgconv.core.saver import normalize_format, save_image
from imgconv.core.svgops import rasterize_svg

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
    svg_scale: float = 1.0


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


def _save_single_frame(img: Image.Image, dst: Path, fmt: str, opts: ConvertOptions) -> None:
    """Run the shared single-frame pipeline for one image (T-013 refactor).

    EXIF orientation -> colour normalisation -> GIF quantisation/transparency
    or alpha flattening -> parameter-table save.  Used by the classic
    first-frame path and by every exported frame of ``--frames all``, so both
    modes share exactly one preprocessing chain.
    """
    img = apply_exif_orientation(img)
    img = normalize_color_mode(img)
    if fmt == "GIF":
        img = _to_single_gif_frame(img)
    elif fmt in FLATTEN_TARGETS and img.mode in ALPHA_MODES:
        img = flatten_alpha(img, opts.bg)
    save_image(img, dst, fmt, _save_params(fmt, opts))


def _export_all_frames(
    img: Image.Image,
    src: Path,
    dst: Path,
    fmt: str,
    opts: ConvertOptions,
    started: float,
) -> FileRecord:
    """Export every frame of an animated source as ``<stem>_frameNNN.<ext>`` (T-013).

    Frames come from :func:`imgconv.core.gifops.extract_frames` (ARCHITECTURE
    v1.1 contract: independent loaded copies; the closed-file image is
    re-opened once via ``img.filename``, within the ADR-08 budget) -- no
    second frame-walking implementation exists.  ``<stem>`` follows the
    (conflict-resolved) target stem, so a ``_1`` disambiguation suffix from
    T-010 carries over to the whole frame group.  The record's ``dst`` points
    at frame 001 and ``out_size`` sums every written frame.
    """
    frames = extract_frames(img)
    first_dst = dst.with_name(f"{dst.stem}_frame001{dst.suffix}")
    total_size = 0
    for index, frame in enumerate(frames, start=1):
        frame_dst = dst.with_name(f"{dst.stem}_frame{index:03d}{dst.suffix}")
        _save_single_frame(frame, frame_dst, fmt, opts)
        total_size += frame_dst.stat().st_size
    return FileRecord(
        src=src,
        dst=first_dst,
        status="success",
        duration_ms=_elapsed_ms(started),
        out_size=total_size,
    )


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
    - SVG input (T-020, ADR-15): when Pillow cannot decode the source and the
      content sniffs as SVG, :func:`imgconv.core.svgops.rasterize_svg` takes
      over (RGBA, intrinsic size * ``opts.svg_scale``, width 1024 default).
      Non-SVG decode failures keep raising.
    - ``opts.frames == "all"`` (T-013): an animated source (multi-frame GIF,
      multi-page TIFF) is exported frame by frame as ``<stem>_frameNNN.<ext>``
      via :func:`_export_all_frames`; a static source converts normally,
      identical to ``frames="first"``.

    Never raises for conversion errors: any ``ImageConvError`` becomes
    ``FileRecord(status="failed")`` with ``str(exc)`` as the reason.
    """
    started = time.perf_counter()
    src = Path(src)
    dst = Path(dst)
    fmt = normalize_format(fmt)
    try:
        try:
            img = load_image(src)
        except DecodeError:
            # Pillow cannot identify SVG (ADR-15): sniff before giving up so
            # SVG markup converts regardless of its extension.  opts.svg_scale
            # only reaches rasterize_svg -- for every other input it is
            # accepted and ignored (PRD 4.2).
            if detect_format(src) == "SVG":
                img = rasterize_svg(src, scale=opts.svg_scale)
            else:
                raise
        animated = is_animated(img)  # closed-file safe (re-opens when needed)
        if opts.frames == "all" and animated:
            return _export_all_frames(img, src, dst, fmt, opts, started)
        if fmt == "GIF" and (img.format or "").upper() == "GIF":
            # GIF -> GIF: faithful re-encode, every frame preserved.
            save_gif(extract_frames(img), dst, save_all=True)
        else:
            if animated:
                img = extract_first_frame(img)
            _save_single_frame(img, dst, fmt, opts)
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
