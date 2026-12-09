"""Preprocessing steps shared by the conversion pipeline (ARCHITECTURE.md section 3).

Intended order inside ``convert_one`` (T-005):

1. :func:`apply_exif_orientation` -- bake the EXIF Orientation tag into pixels.
2. :func:`normalize_color_mode` -- bring every input to RGB while keeping alpha.
3. Alpha handling, target dependent:
   ``flatten_alpha`` for JPG/BMP, ``binarize_alpha`` for GIF.

All functions are pure: they never mutate the input image, and none of them
raise on "uninteresting" inputs (e.g. an image without EXIF or without alpha).
"""

from __future__ import annotations

from PIL import Image, ImageOps

__all__ = [
    "apply_exif_orientation",
    "normalize_color_mode",
    "flatten_alpha",
    "binarize_alpha",
]

#: Modes that carry an explicit alpha channel; ``normalize_color_mode`` keeps
#: them untouched so the alpha decision is made by the target-specific step.
ALPHA_MODES: frozenset[str] = frozenset({"RGBA", "LA", "PA", "RGBa", "La"})


def apply_exif_orientation(img: Image.Image) -> Image.Image:
    """Return *img* with its EXIF Orientation applied to the pixel data.

    Uses :func:`PIL.ImageOps.exif_transpose` (ADR-05).  Images without an
    EXIF payload, without an Orientation tag, or with Orientation ``1`` come
    back unchanged; such inputs never raise.

    Returns:
        A new image (the input is never mutated) whose pixels reflect the
        orientation, with the Orientation tag cleared from the EXIF payload.
    """
    transposed = ImageOps.exif_transpose(img)
    return img if transposed is None else transposed


def normalize_color_mode(img: Image.Image) -> Image.Image:
    """Normalise *img* to RGB while keeping any transparency for later steps.

    - CMYK / YCbCr / L / 1 / I / P (without transparency) and every other
      non-alpha mode are converted to RGB.
    - Modes with an alpha channel (RGBA/LA/PA/RGBa/La) are returned untouched:
      dropping or flattening alpha is a target-specific decision made later.
    - P images carrying an ``info["transparency"]`` entry (GIF, palettised
      PNG) are converted to RGBA, so their transparency becomes a real alpha
      channel instead of being silently lost by a ``P -> RGB`` conversion.
    """
    if img.mode in ALPHA_MODES:
        return img
    if img.mode == "P" and img.info.get("transparency") is not None:
        return img.convert("RGBA")
    if img.mode == "RGB":
        return img
    return img.convert("RGB")


def flatten_alpha(img: Image.Image, bg: tuple[int, int, int] = (255, 255, 255)) -> Image.Image:
    """Composite *img* over an opaque *bg* colour and return an RGB image.

    Handles every alpha-carrying representation Pillow produces for the
    supported formats: RGBA, LA, PA, premultiplied RGBa/La, and P images
    whose transparency comes from ``info["transparency"]``.  Fully opaque
    images take the same code path and come back as plain RGB.

    Args:
        img: Input image (any mode).
        bg: Opaque RGB background colour, e.g. ``(255, 0, 0)`` for red.

    Returns:
        An RGB image without an alpha channel; formerly transparent pixels
        show *bg*.
    """
    rgba = img.convert("RGBA")
    background = Image.new("RGBA", rgba.size, (*bg, 255))
    flattened = Image.alpha_composite(background, rgba)
    return flattened.convert("RGB")


def binarize_alpha(img: Image.Image, threshold: int = 128) -> Image.Image:
    """Turn *img*'s transparency into a 1-bit (fully on/off) alpha mask.

    Every alpha value is snapped to fully opaque or fully transparent:
    ``alpha >= threshold`` keeps the pixel, ``alpha < threshold`` makes it
    transparent.  This is the shape the GIF pipeline (T-006, quantize +
    transparency) consumes.  Images without an alpha channel are promoted to
    RGBA and become fully opaque.

    Args:
        img: Input image (any mode).
        threshold: Cut-off in ``[0, 255]``; 128 per TASKS.md T-003.

    Returns:
        An RGBA image whose alpha channel contains only 0 and 255.
    """
    rgba = img.convert("RGBA")
    binary = rgba.getchannel("A").point(lambda value: 255 if value >= threshold else 0)
    rgba.putalpha(binary)
    return rgba
