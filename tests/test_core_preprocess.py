"""T-003 tests: preprocessing steps (AC-02 / AC-05 prerequisites).

Covers EXIF orientation correction, colour-mode normalisation, alpha
flattening and alpha binarization.  All samples come from the conftest.py
factories and are generated at runtime; no binary fixtures are committed.
"""

from __future__ import annotations

import pytest

from imgconv.core.loader import load_image
from imgconv.core.preprocess import (
    apply_exif_orientation,
    binarize_alpha,
    flatten_alpha,
    normalize_color_mode,
)


def _assert_pixel_close(actual: tuple[int, ...], expected: tuple[int, ...], tol: int = 10) -> None:
    """JPEG is lossy: compare channel-wise with a small tolerance."""
    assert len(actual) == len(expected)
    for channel, (a, e) in enumerate(zip(actual, expected)):
        assert abs(a - e) <= tol, f"channel {channel}: {a} vs {e}"


# --- flatten_alpha -----------------------------------------------------------


def test_flatten_alpha_transparent_png_default_bg_is_white(make_transparent_png):
    img = load_image(make_transparent_png())
    assert img.mode == "RGBA"  # fixture sanity: the source really has alpha
    flattened = flatten_alpha(img)
    assert flattened.mode == "RGB"  # no alpha channel left
    assert flattened.size == img.size
    assert flattened.getpixel((0, 0)) == (255, 0, 0)  # opaque area survives
    assert flattened.getpixel((15, 0)) == (255, 255, 255)  # transparent -> white


def test_flatten_alpha_custom_background(make_transparent_png):
    img = load_image(make_transparent_png(opaque_color=(10, 20, 30)))
    flattened = flatten_alpha(img, bg=(255, 0, 0))  # FF0000
    assert flattened.mode == "RGB"
    assert flattened.getpixel((0, 0)) == (10, 20, 30)  # opaque area untouched
    assert flattened.getpixel((15, 0)) == (255, 0, 0)  # transparent -> FF0000


def test_flatten_alpha_p_mode_gif_with_transparency(make_transparent_gif):
    img = load_image(make_transparent_gif())
    assert img.mode == "P"  # fixture sanity
    flattened = flatten_alpha(img)
    assert flattened.mode == "RGB"
    assert flattened.getpixel((0, 0)) == (255, 0, 0)
    assert flattened.getpixel((15, 0)) == (255, 255, 255)


@pytest.mark.parametrize(
    ("alpha", "expected"),
    [(255, (100, 100, 100)), (0, (255, 255, 255))],
)
def test_flatten_alpha_la_mode(make_image, alpha, expected):
    img = load_image(make_image("PNG", mode="LA", color=(100, alpha)))
    flattened = flatten_alpha(img)
    assert flattened.mode == "RGB"
    assert flattened.getpixel((0, 0)) == expected


def test_flatten_alpha_rgb_input_passthrough(make_image):
    img = load_image(make_image("PNG"))
    flattened = flatten_alpha(img)
    assert flattened.mode == "RGB"
    assert flattened.getpixel((0, 0)) == (12, 34, 56)


# --- normalize_color_mode ----------------------------------------------------


def test_normalize_color_mode_cmyk_jpg_becomes_rgb(make_image):
    img = load_image(make_image("JPEG", mode="CMYK", color=(12, 34, 56, 0)))
    assert img.mode == "CMYK"  # fixture sanity
    normalized = normalize_color_mode(img)
    assert normalized.mode == "RGB"
    assert normalized.size == img.size


def test_normalize_color_mode_l_becomes_rgb(make_image):
    img = load_image(make_image("PNG", mode="L", color=80))
    normalized = normalize_color_mode(img)
    assert normalized.mode == "RGB"
    assert normalized.getpixel((0, 0)) == (80, 80, 80)


def test_normalize_color_mode_preserves_rgba_alpha(make_transparent_png):
    img = load_image(make_transparent_png())
    normalized = normalize_color_mode(img)
    assert normalized.mode == "RGBA"  # alpha kept here, NOT flattened
    assert normalized.getpixel((0, 0)) == (255, 0, 0, 255)
    assert normalized.getpixel((15, 0))[3] == 0


def test_normalize_color_mode_gif_transparency_becomes_rgba(make_transparent_gif):
    img = load_image(make_transparent_gif())
    normalized = normalize_color_mode(img)
    assert normalized.mode == "RGBA"
    assert normalized.getpixel((15, 0))[3] == 0  # transparency survives as alpha


@pytest.mark.parametrize("fmt", ["PNG", "JPEG"])
def test_normalize_color_mode_rgb_unchanged(make_image, fmt):
    img = load_image(make_image(fmt))
    assert normalize_color_mode(img).mode == "RGB"


# --- apply_exif_orientation --------------------------------------------------


def test_exif_orientation_6_swaps_dimensions_and_direction(make_exif_jpg):
    img = load_image(make_exif_jpg(size=(16, 8), orientation=6))
    assert img.size == (16, 8)  # fixture sanity: stored sideways
    assert img.getexif().get(0x0112) == 6  # fixture sanity: tag really present
    corrected = apply_exif_orientation(img)
    assert corrected.size == (8, 16)  # width/height swapped
    # Stored top row (red) becomes the rightmost column once upright:
    _assert_pixel_close(corrected.getpixel((7, 0)), (255, 0, 0))
    _assert_pixel_close(corrected.getpixel((7, 15)), (255, 0, 0))
    # Stored bottom rows (blue) become the leftmost column:
    _assert_pixel_close(corrected.getpixel((0, 0)), (0, 0, 255))
    _assert_pixel_close(corrected.getpixel((0, 15)), (0, 0, 255))


@pytest.mark.parametrize("fmt", ["PNG", "JPEG"])
def test_apply_exif_orientation_without_exif_is_noop(make_image, fmt):
    img = load_image(make_image(fmt))
    corrected = apply_exif_orientation(img)
    assert corrected.size == img.size
    assert corrected.mode == img.mode
    assert list(corrected.getdata()) == list(img.getdata())


def test_apply_exif_orientation_orientation_1_is_noop(make_exif_jpg):
    img = load_image(make_exif_jpg(orientation=1))
    corrected = apply_exif_orientation(img)
    assert corrected.size == img.size
    assert list(corrected.getdata()) == list(img.getdata())


# --- binarize_alpha ----------------------------------------------------------


def test_binarize_alpha_default_threshold_128(make_transparent_png):
    img = load_image(make_transparent_png(opaque_alpha=200, transparent_alpha=50))
    binary = binarize_alpha(img)
    assert binary.mode == "RGBA"
    assert binary.getpixel((0, 0))[3] == 255  # alpha=200 >= 128 -> kept
    assert binary.getpixel((15, 0))[3] == 0  # alpha=50 < 128 -> transparent
    assert binary.getpixel((0, 0))[:3] == (255, 0, 0)  # colours untouched


def test_binarize_alpha_threshold_is_configurable(make_transparent_png):
    img = load_image(make_transparent_png(opaque_alpha=200, transparent_alpha=50))
    strict = binarize_alpha(img, threshold=210)
    assert strict.getpixel((0, 0))[3] == 0  # 200 < 210 -> now transparent
    assert strict.getpixel((15, 0))[3] == 0
    lenient = binarize_alpha(img, threshold=50)
    assert lenient.getpixel((0, 0))[3] == 255
    assert lenient.getpixel((15, 0))[3] == 255  # 50 >= 50 -> now kept


def test_binarize_alpha_rgb_input_becomes_opaque_rgba(make_image):
    img = load_image(make_image("PNG"))
    binary = binarize_alpha(img)
    assert binary.mode == "RGBA"
    assert binary.getpixel((0, 0))[3] == 255
    assert binary.getpixel((0, 0))[:3] == (12, 34, 56)
