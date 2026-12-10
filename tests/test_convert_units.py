"""T-015 tests: converter unit cases marked missing by TEST_PLAN (AC-02/AC-03).

TC-AC02-01/02 (AC-02): a transparent PNG flattened to JPG shows the
configured background (default white / red) under the transparent half.
TC-AC03-01 (AC-03): quality 30 output is strictly smaller than quality 90.
RB-01/RB-02 are the TEST_PLAN regression branches: a CMYK source keeps its
colour appearance and a 16-bit grayscale source converts without failure.
All samples come from the conftest.py factories generated at runtime.
"""

from __future__ import annotations

from PIL import Image

from imgconv.core.converter import ConvertOptions, convert_one
from imgconv.core.loader import load_image


def _assert_pixel_close(actual: tuple[int, ...], expected: tuple[int, ...], tol: int = 10) -> None:
    """JPEG targets are lossy: compare channel-wise with tolerance."""
    for channel, (a, e) in enumerate(zip(actual, expected)):
        assert abs(a - e) <= tol, f"channel {channel}: {a} vs {e}"


def test_transparent_png_to_jpg_flattens_onto_default_white(make_transparent_png, tmp_path):
    # TC-AC02-01 (AC-02): default background FFFFFF fills the transparent half.
    src = make_transparent_png()  # left half opaque red, right half transparent
    dst = tmp_path / "out.jpg"
    assert convert_one(src, dst, "JPEG", ConvertOptions()).status == "success"
    with Image.open(dst) as out:
        assert out.mode == "RGB"
        _assert_pixel_close(out.getpixel((15, 0)), (255, 255, 255))
        _assert_pixel_close(out.getpixel((0, 0)), (255, 0, 0))


def test_transparent_png_to_jpg_flattens_onto_custom_red_bg(make_transparent_png, tmp_path):
    # TC-AC02-02 (AC-02): --bg FF0000 -> ConvertOptions(bg=(255, 0, 0)).
    src = make_transparent_png()
    dst = tmp_path / "out.jpg"
    assert convert_one(src, dst, "JPEG", ConvertOptions(bg=(255, 0, 0))).status == "success"
    with Image.open(dst) as out:
        _assert_pixel_close(out.getpixel((15, 0)), (255, 0, 0))
        _assert_pixel_close(out.getpixel((0, 0)), (255, 0, 0))


def test_quality_30_output_strictly_smaller_than_quality_90(make_noise_image, tmp_path):
    # TC-AC03-01 (AC-03): noise keeps the sizes apart at any quality level.
    src = make_noise_image()
    dst30 = tmp_path / "q30.jpg"
    dst90 = tmp_path / "q90.jpg"
    assert convert_one(src, dst30, "JPEG", ConvertOptions(quality=30)).status == "success"
    assert convert_one(src, dst90, "JPEG", ConvertOptions(quality=90)).status == "success"
    assert dst30.stat().st_size < dst90.stat().st_size


def test_cmyk_jpg_to_png_keeps_colour_appearance(make_cmyk_jpg, tmp_path):
    # RB-01 (TEST_PLAN): CMYK source converts to an RGB target, appearance kept.
    src = make_cmyk_jpg(cmyk=(0, 200, 200, 0))  # reloads as CMYK, ~red appearance
    dst = tmp_path / "out.png"
    assert convert_one(src, dst, "PNG", ConvertOptions()).status == "success"
    expected = load_image(src).convert("RGB").getpixel((0, 0))
    with Image.open(dst) as out:
        assert out.mode == "RGB"
        _assert_pixel_close(out.getpixel((0, 0)), expected, tol=2)


def test_sixteen_bit_gray_png_to_jpg_converts(tmp_path):
    # RB-02 (TEST_PLAN): a 16-bit grayscale (I;16) source converts without failure.
    src = tmp_path / "gray16.png"
    Image.new("I;16", (8, 8), 40000).save(src, format="PNG")
    dst = tmp_path / "out.jpg"
    assert convert_one(src, dst, "JPEG", ConvertOptions()).status == "success"
    with Image.open(dst) as out:
        assert out.format == "JPEG"
        assert out.mode == "RGB"
