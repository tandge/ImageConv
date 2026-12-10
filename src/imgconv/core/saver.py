"""Format-specific save parameter mapping and the single save entry point.

:data:`FORMAT_SAVE_PARAMS` is the single source of truth for encoder defaults
(ARCHITECTURE.md section 4); format-specific kwargs must not be scattered
across callers.  Per-save overrides travel through ``save_image(..., params=)``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PIL import Image

from imgconv.core.errors import EncodeError, FileSystemError, UnsupportedFormatError

__all__ = [
    "FORMAT_SAVE_PARAMS",
    "ICC_PASSTHROUGH_FORMATS",
    "normalize_format",
    "save_image",
]

#: Supported target formats mapped to their default encoder kwargs
#: (ARCHITECTURE.md section 4).  TIFF/BMP rely on Pillow's defaults
#: (uncompressed TIFF, plain BMP).  GIF is absent on purpose: the GIF branch
#: (P mode + transparency) is wired up by T-006.
FORMAT_SAVE_PARAMS: dict[str, dict[str, Any]] = {
    "JPEG": {"quality": 85},
    "WEBP": {"quality": 85},
    "PNG": {"compress_level": 6},
    "BMP": {},
    "TIFF": {},
}

#: Formats whose encoder accepts an embedded ICC profile.  For these, a
#: profile found in ``img.info["icc_profile"]`` is forwarded to the encoder
#: unless ``params`` provides ``icc_profile`` explicitly.  BMP (and GIF, once
#: T-006 lands) silently drop the profile.
ICC_PASSTHROUGH_FORMATS: frozenset[str] = frozenset({"JPEG", "PNG", "TIFF"})

#: Convenience spellings accepted on top of the canonical Pillow names used as
#: keys above.
_FORMAT_ALIASES: dict[str, str] = {"JPG": "JPEG"}


def normalize_format(fmt: str) -> str:
    """Normalise a user-facing format spelling to the canonical Pillow name.

    Case-insensitive; ``"JPG"``/``"jpg"`` (the CLI spelling, PRD 4.2) maps to
    ``"JPEG"``.  Unknown spellings are returned upper-cased unchanged.
    """
    fmt = fmt.upper()
    return _FORMAT_ALIASES.get(fmt, fmt)


def save_image(
    img: Image.Image,
    dst: Path,
    fmt: str,
    params: dict[str, Any] | None = None,
) -> None:
    """Save *img* to *dst* as *fmt*, merging format defaults with *params*.

    Behaviour:

    - Parent directories of *dst* are created automatically.
    - ``params`` entries override the defaults from :data:`FORMAT_SAVE_PARAMS`;
      neither the table nor *params* is mutated.
    - For formats in :data:`ICC_PASSTHROUGH_FORMATS` an ICC profile embedded
      in ``img.info["icc_profile"]`` is passed to the encoder, unless *params*
      supplies ``icc_profile`` explicitly.
    - WEBP: lossless output is requested via ``params={"lossless": True}``;
      the default is lossy encoding driven by ``quality``.
    - GIF is intentionally not implemented in this task.

    Raises:
        UnsupportedFormatError: *fmt* is GIF (pending T-006) or not a known
            target format.
        FileSystemError: The parent directory of *dst* cannot be created.
        EncodeError: Pillow fails to encode or write the image.
    """
    fmt = normalize_format(fmt)
    if fmt == "GIF":
        raise UnsupportedFormatError(dst, "GIF target not wired up yet (由 T-006 接入)")
    if fmt not in FORMAT_SAVE_PARAMS:
        raise UnsupportedFormatError(dst, f"unsupported target format: {fmt}")

    dst = Path(dst)
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise FileSystemError(dst, f"cannot create output directory: {exc}") from exc

    kwargs: dict[str, Any] = {**FORMAT_SAVE_PARAMS[fmt], **(params or {})}
    if fmt in ICC_PASSTHROUGH_FORMATS:
        icc = kwargs.get("icc_profile", img.info.get("icc_profile"))
        if icc is not None:
            kwargs["icc_profile"] = icc

    try:
        img.save(dst, format=fmt, **kwargs)
    except (OSError, ValueError) as exc:
        raise EncodeError(dst, f"failed to save image: {exc}") from exc
