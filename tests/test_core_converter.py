"""T-005 tests: single-file conversion pipeline.

Covers the full 6x6 core-level format matrix (AC-01 closed loop, incl. GIF
since T-006), plus pipeline-level regressions for AC-02 (transparency
flattening) and AC-05 (EXIF orientation).  All samples come from the
conftest.py factories generated at runtime; no binary fixtures are committed.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from imgconv.core.converter import ConvertOptions, convert_one
from imgconv.core.loader import load_image

CANONICAL_FORMATS = ("BMP", "GIF", "JPEG", "PNG", "TIFF", "WEBP")


def _assert_pixel_close(actual: tuple[int, ...], expected: tuple[int, ...], tol: int = 10) -> None:
    """JPEG sources/targets are lossy: compare channel-wise with tolerance."""
    assert len(actual) == len(expected)
    for channel, (a, e) in enumerate(zip(actual, expected)):
        assert abs(a - e) <= tol, f"channel {channel}: {a} vs {e}"


# --- ConvertOptions contract -------------------------------------------------


def test_convert_options_defaults():
    opts = ConvertOptions()
    assert opts.quality == 85
    assert opts.lossless is False
    assert opts.bg == (255, 255, 255)
    assert opts.recursive is True
    assert opts.force is False
    assert opts.overwrite is False
    assert opts.frames == "first"


# --- 6 x 6 format matrix (AC-01, core-level closed loop incl. GIF) -----------


@pytest.mark.parametrize("src_fmt", CANONICAL_FORMATS)
@pytest.mark.parametrize("dst_fmt", CANONICAL_FORMATS)
def test_convert_one_36_combinations_succeed(make_image, src_fmt, dst_fmt, tmp_path):
    src = make_image(src_fmt)
    dst = tmp_path / f"out_{src_fmt}_{dst_fmt}.{dst_fmt.lower()}"
    record = convert_one(src, dst, dst_fmt, ConvertOptions())
    assert record.status == "success"
    assert record.reason == ""
    assert record.out_size == dst.stat().st_size  # matches the real file size
    assert record.duration_ms >= 0
    with Image.open(dst) as out:
        assert out.format == dst_fmt


def test_convert_one_accepts_cli_jpg_spelling(make_image, tmp_path):
    dst = tmp_path / "out.jpg"
    record = convert_one(make_image("PNG"), dst, "jpg", ConvertOptions())
    assert record.status == "success"
    with Image.open(dst) as out:
        assert out.format == "JPEG"


# --- error handling ----------------------------------------------------------


def test_corrupt_file_fails_without_raising(make_corrupt_image, tmp_path):
    src = make_corrupt_image()
    dst = tmp_path / "out.png"
    record = convert_one(src, dst, "PNG", ConvertOptions())  # must not raise
    assert record.status == "failed"
    assert record.reason  # non-empty
    assert str(src) in record.reason
    assert record.duration_ms >= 0
    assert record.out_size == 0
    assert not dst.exists()


def test_gif_target_succeeds_since_t006(make_image, tmp_path):
    # since T-006 the GIF target quantises and saves instead of failing
    src = make_image("PNG")
    dst = tmp_path / "out.gif"
    record = convert_one(src, dst, "GIF", ConvertOptions())  # must not raise
    assert record.status == "success"
    assert record.out_size == dst.stat().st_size
    with Image.open(dst) as out:
        assert out.format == "GIF"
        assert out.n_frames == 1


def test_record_copies_paths_as_given(make_image, tmp_path):
    src = make_image("PNG")
    dst = tmp_path / "deep" / "nested" / "out.tiff"
    record = convert_one(src, dst, "TIFF", ConvertOptions())
    assert record.status == "success"
    assert record.src == Path(src)
    assert record.dst == Path(dst)
    assert record.out_size == dst.stat().st_size  # parent dirs were created
    assert record.out_size > 0


# --- pipeline-level AC-02 regression (transparency flattening) ---------------


def test_transparent_png_to_jpg_flattens_onto_default_white(make_transparent_png, tmp_path):
    dst = tmp_path / "out.jpg"
    record = convert_one(make_transparent_png(), dst, "JPG", ConvertOptions())
    assert record.status == "success"
    with Image.open(dst) as out:
        assert out.format == "JPEG"
        assert out.mode == "RGB"  # no alpha channel in the output
        _assert_pixel_close(out.getpixel((0, 0)), (255, 0, 0))  # opaque area kept
        _assert_pixel_close(out.getpixel((15, 0)), (255, 255, 255))  # was transparent


def test_transparent_png_to_jpg_uses_options_bg(make_transparent_png, tmp_path):
    dst = tmp_path / "out.jpg"
    record = convert_one(
        make_transparent_png(opaque_color=(10, 20, 30)),
        dst,
        "JPG",
        ConvertOptions(bg=(255, 0, 0)),  # FF0000
    )
    assert record.status == "success"
    with Image.open(dst) as out:
        _assert_pixel_close(out.getpixel((15, 0)), (255, 0, 0))


def test_alpha_is_kept_for_png_target(make_transparent_png, tmp_path):
    dst = tmp_path / "out.png"
    record = convert_one(make_transparent_png(), dst, "PNG", ConvertOptions())
    assert record.status == "success"
    with Image.open(dst) as out:
        assert out.mode == "RGBA"  # alpha survives PNG->PNG
        assert out.getpixel((15, 0))[3] == 0


# --- pipeline-level AC-05 regression (EXIF orientation) ----------------------


def test_exif_orientation_6_jpg_to_png_is_corrected(make_exif_jpg, tmp_path):
    dst = tmp_path / "out.png"
    record = convert_one(make_exif_jpg(size=(16, 8), orientation=6), dst, "PNG", ConvertOptions())
    assert record.status == "success"
    with Image.open(dst) as out:
        assert out.format == "PNG"
        assert out.size == (8, 16)  # width/height swapped (AC-05)
        # stored top row (red) becomes the rightmost column once upright:
        _assert_pixel_close(out.getpixel((7, 0)), (255, 0, 0))
        _assert_pixel_close(out.getpixel((0, 0)), (0, 0, 255))


# --- ConvertOptions wiring ---------------------------------------------------


def test_quality_option_reaches_jpeg_encoder(make_noise_image, tmp_path):
    src = make_noise_image()
    dst30 = tmp_path / "q30.jpg"
    dst90 = tmp_path / "q90.jpg"
    r30 = convert_one(src, dst30, "JPG", ConvertOptions(quality=30))
    r90 = convert_one(src, dst90, "JPG", ConvertOptions(quality=90))
    assert r30.status == r90.status == "success"
    assert dst30.stat().st_size < dst90.stat().st_size


def test_lossless_option_reaches_webp_encoder(make_noise_image, tmp_path):
    src = make_noise_image()
    dst = tmp_path / "out.webp"
    record = convert_one(src, dst, "WEBP", ConvertOptions(lossless=True))
    assert record.status == "success"
    with Image.open(dst) as out:
        assert out.format == "WEBP"
        assert out.convert("RGB").tobytes() == load_image(src).convert("RGB").tobytes()
