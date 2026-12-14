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
from imgconv.core.gifops import save_gif
from imgconv.core.pdfops import save_pdf
from imgconv.core.svgops import save_svg_container

__all__ = [
    "FORMAT_SAVE_PARAMS",
    "ICC_PASSTHROUGH_FORMATS",
    "normalize_format",
    "save_image",
]

#: Supported target formats mapped to their default encoder kwargs
#: (ARCHITECTURE.md section 4).  TIFF/BMP rely on Pillow's defaults
#: (uncompressed TIFF, plain BMP).  GIF saving is delegated to
#: :func:`imgconv.core.gifops.save_gif`, PDF writing to
#: :func:`imgconv.core.pdfops.save_pdf` (the ``resolution`` row documents
#: ADR-17's 72 dpi page size; the value itself lives in pdfops next to the
#: implementing code, exactly as GIF's kwargs live in gifops), and SVG
#: wrapping to :func:`imgconv.core.svgops.save_svg_container` (the row
#: documents the compress level of the ADR-16 container's embedded lossless
#: PNG, T-022).  ICC passthrough targets are listed in
#: :data:`ICC_PASSTHROUGH_FORMATS`.
FORMAT_SAVE_PARAMS: dict[str, dict[str, Any]] = {
    "JPEG": {"quality": 85},
    "WEBP": {"quality": 85},
    "PNG": {"compress_level": 6},
    "BMP": {},
    "TIFF": {},
    "GIF": {},
    "PDF": {"resolution": 72.0},
    "SVG": {"compress_level": 6},
}

#: Formats whose encoder accepts an embedded ICC profile.  For these, a
#: profile found in ``img.info["icc_profile"]`` is forwarded to the encoder
#: unless ``params`` provides ``icc_profile`` explicitly.  BMP and GIF
#: silently drop the profile (PRD: ICC passthrough to PNG/JPG/WEBP/TIFF).
ICC_PASSTHROUGH_FORMATS: frozenset[str] = frozenset({"JPEG", "PNG", "TIFF", "WEBP"})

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
      neither the table nor *params* is mutated.  A ``dpi`` pair is honoured
      by PNG/JPEG/WEBP/TIFF (written into the file's DPI metadata, T-025 /
      ARCHITECTURE v1.9 "保存参数表补 DPI 元数据写入注记"); BMP/GIF have no
      DPI field -- the pair is ignored there and the conversion is *not* a
      failure (AC-22: 仅像素重采样,不视为失败).
    - For formats in :data:`ICC_PASSTHROUGH_FORMATS` an ICC profile embedded
      in ``img.info["icc_profile"]`` is passed to the encoder, unless *params*
      supplies ``icc_profile`` explicitly.
    - WEBP: lossless output is requested via ``params={"lossless": True}``;
      the default is lossy encoding driven by ``quality``.
    - GIF: the (single) image is written through
      :func:`imgconv.core.gifops.save_gif`; quantisation and transparency
      mapping are the converter's job (T-006).  The ICC profile is dropped.
      GIF has no DPI field: a ``dpi`` entry in *params* is ignored (the
      pixel resample already happened upstream, T-025 / AC-22).
    - PDF: the image is written as a single page through
      :func:`imgconv.core.pdfops.save_pdf`; the page resolution comes from
      the ``resolution`` entry of *params* (72 dpi default, RGB, ADR-17;
      with ``--dpi`` the converter passes the target DPI, T-025/ADR-18 --
      page physical size = pixels / dpi).  The ICC profile is dropped and
      ``quality``/``lossless`` do not apply.
    - SVG: the image is written through
      :func:`imgconv.core.svgops.save_svg_container` as an ADR-16 container
      (base64-embedded lossless PNG, ``compress_level=6``).  Apart from the
      ``dpi`` entry (T-025: the target DPI of the embedded PNG's ``pHYs``
      metadata, FR-14 "经内嵌 PNG 携带") *params* is not forwarded -- the
      embedded PNG is always lossless, so ``quality`` / ``lossless`` have
      no effect (PRD 4.2: accepted and ignored) -- and the ICC profile is
      dropped.

    Raises:
        UnsupportedFormatError: *fmt* is not a known target format.
        FileSystemError: The parent directory of *dst* cannot be created.
        EncodeError: Pillow fails to encode or write the image.
    """
    fmt = normalize_format(fmt)
    if fmt not in FORMAT_SAVE_PARAMS:
        raise UnsupportedFormatError(dst, f"unsupported target format: {fmt}")

    dst = Path(dst)
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise FileSystemError(dst, f"cannot create output directory: {exc}") from exc

    if fmt == "GIF":
        save_gif(img, dst)  # no DPI field: pixel resample only (AC-22)
        return
    if fmt == "PDF":
        save_pdf(img, dst, dpi=(params or {}).get("resolution", 72.0))
        return
    if fmt == "SVG":
        save_svg_container(img, dst, dpi=(params or {}).get("dpi"))
        return

    kwargs: dict[str, Any] = {**FORMAT_SAVE_PARAMS[fmt], **(params or {})}
    if fmt in ICC_PASSTHROUGH_FORMATS:
        icc = kwargs.get("icc_profile", img.info.get("icc_profile"))
        if icc is not None:
            kwargs["icc_profile"] = icc

    try:
        img.save(dst, format=fmt, **kwargs)
    except (OSError, ValueError) as exc:
        raise EncodeError(dst, f"failed to save image: {exc}") from exc
