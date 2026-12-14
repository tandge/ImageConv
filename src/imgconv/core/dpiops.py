"""DPI output control (T-025, ARCHITECTURE.md section 3 step 6 / section 4, FR-14, ADR-18).

Two building blocks:

- :func:`resolve_src_dpi` -- the three-level source-DPI decision (ADR-18):
  ``--src-dpi`` (overrides metadata) > source metadata (``0 < dpi <= 2400``)
  > platform fallback (macOS 72, everything else 96).  A file that fell back
  is reported, never silently: the caller records the fallback value in
  ``FileRecord.src_dpi_default`` (``--report`` JSON).
- :func:`resample_to_dpi` -- the *last* interpolation of the pipeline
  (section 3 step 6, after the scan pipeline and the transparency strategy,
  before GIF quantisation -- quantisation derives its palette from the final
  pixels and never interpolates itself): target pixels = source pixels x
  (target DPI / source DPI), width and height rounded independently,
  LANCZOS.

The platform fallback follows each platform's historical screen default and
is an intentional design difference (ADR-18: not an NFR-08 violation).  SVG
input counts as metadata-less (rasterised images never carry ``info["dpi"]``)
and therefore walks the fallback unless ``--src-dpi`` says otherwise.
"""

from __future__ import annotations

import sys

from PIL import Image

__all__ = [
    "MAX_METADATA_DPI",
    "PLATFORM_DEFAULT_DPI",
    "resolve_src_dpi",
    "resample_to_dpi",
]

#: Plausible upper bound for metadata DPI (ARCHITECTURE.md section 4).
#: Pillow reports fabricated scanner values (e.g. 65535) just as happily as
#: real ones; anything outside ``(0, 2400]`` counts as absent and the
#: resolution falls through to the platform default.
MAX_METADATA_DPI = 2400.0

#: Platform fallback DPI (ADR-18): 72 on macOS, 96 on Windows/Linux -- each
#: platform's historical screen default, the value most tools assume for
#: images without resolution metadata.
PLATFORM_DEFAULT_DPI: int = 72 if sys.platform == "darwin" else 96


def _metadata_dpi(img: Image.Image) -> float | None:
    """First plausible DPI from ``img.info["dpi"]`` (``None`` when unusable).

    Pillow exposes the pair as a tuple for PNG/TIFF/JPEG and as a bare
    number for some formats; either shape is accepted.  Every element is
    checked against ``(0, MAX_METADATA_DPI]`` -- the first plausible one
    wins, unusable metadata is indistinguishable from absent metadata.
    """
    raw = img.info.get("dpi")
    if raw is None:
        return None
    values = raw if isinstance(raw, (tuple, list)) else (raw,)
    for value in values:
        try:
            dpi = float(value)
        except (TypeError, ValueError):
            continue
        if 0 < dpi <= MAX_METADATA_DPI:
            return dpi
    return None


def resolve_src_dpi(img: Image.Image, override: int | None) -> tuple[int, bool]:
    """Decide the source DPI of *img* (ADR-18 three-level judgement).

    Level 1, *override* (``--src-dpi``): wins over any metadata.
    Level 2, metadata: the first plausible ``img.info["dpi"]`` value
    (``0 < dpi <= 2400``) -- beats the fallback.
    Level 3, platform fallback: :data:`PLATFORM_DEFAULT_DPI` (72 on macOS,
    96 elsewhere).

    Returns ``(dpi, is_default)``; the caller turns ``is_default=True`` into
    ``FileRecord.src_dpi_default`` so a fallback is traceable instead of
    silent (PRD FR-14 / AC-21).  SVG input is metadata-less by construction
    and lands on level 3 unless overridden.
    """
    if override is not None:
        return int(override), False
    metadata = _metadata_dpi(img)
    if metadata is not None:
        return int(round(metadata)), False
    return PLATFORM_DEFAULT_DPI, True


def _carry_metadata(new_img: Image.Image, old_img: Image.Image) -> Image.Image:
    """Copy ``info`` and ``filename`` onto a derived image (section 9 / ADR-08)."""
    new_img.info = dict(old_img.info)
    filename = getattr(old_img, "filename", None)
    if filename:
        new_img.filename = filename
    return new_img


def resample_to_dpi(img: Image.Image, src_dpi: int, target_dpi: int) -> Image.Image:
    """Resample *img* from *src_dpi* to *target_dpi* (LANCZOS, ADR-18).

    Target pixels = source pixels x (target / source), width and height
    computed and rounded independently.  A ratio that leaves the pixel size
    unchanged returns the *same* image object (a scale of exactly 1 must not
    pay a resampling round-trip); the metadata (``info`` / ``filename``,
    section 9 / ADR-08) travels with every replaced image.

    Degenerate dimensions clamp to 1 px -- a 2 px strip at 2400 DPI stepping
    down to 150 DPI mathematically lands at 0 px, and a zero-sized image
    cannot be encoded.
    """
    scale = float(target_dpi) / float(src_dpi)
    new_size = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
    if new_size == img.size:
        return img
    return _carry_metadata(img.resize(new_size, Image.Resampling.LANCZOS), img)
