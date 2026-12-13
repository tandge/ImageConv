"""T-004 tests: format-specific saver and parameter mapping (AC-03).

Covers the default parameter table, per-save overrides, ICC profile
passthrough/drop, parent-directory creation and the error mapping.  All
samples come from the conftest.py factories generated at runtime.
"""

from __future__ import annotations

import pytest
from PIL import Image

from imgconv.core.errors import EncodeError, FileSystemError, UnsupportedFormatError
from imgconv.core.loader import load_image
from imgconv.core.saver import FORMAT_SAVE_PARAMS, ICC_PASSTHROUGH_FORMATS, save_image

TARGET_FORMATS = ("JPEG", "WEBP", "PNG", "BMP", "TIFF")


# --- parameter table ---------------------------------------------------------


def test_format_save_params_table_matches_architecture():
    assert FORMAT_SAVE_PARAMS == {
        "JPEG": {"quality": 85},
        "WEBP": {"quality": 85},
        "PNG": {"compress_level": 6},
        "BMP": {},
        "TIFF": {},
        "GIF": {},  # saved via gifops.save_gif since T-006
        "PDF": {"resolution": 72.0},  # written via pdfops.save_pdf since T-021
        "SVG": {"compress_level": 6},  # PNG embedded in the ADR-16 container (T-022)
    }
    assert ICC_PASSTHROUGH_FORMATS == frozenset({"JPEG", "PNG", "TIFF", "WEBP"})


# --- five format branches ----------------------------------------------------


@pytest.mark.parametrize("fmt", TARGET_FORMATS)
def test_save_image_reopen_format_matches_target(make_image, fmt, tmp_path):
    img = load_image(make_image("PNG"))
    dst = tmp_path / f"out.{fmt.lower()}"
    save_image(img, dst, fmt)
    with Image.open(dst) as out:
        assert out.format == fmt


def test_jpeg_quality_30_strictly_smaller_than_90(make_noise_image, tmp_path):
    # AC-03 / TC-AC03-01; noise guarantees the sizes actually differ.
    img = load_image(make_noise_image())
    dst30 = tmp_path / "q30.jpg"
    dst90 = tmp_path / "q90.jpg"
    save_image(img, dst30, "JPEG", params={"quality": 30})
    save_image(img, dst90, "JPEG", params={"quality": 90})
    assert dst30.stat().st_size < dst90.stat().st_size


def test_jpeg_params_override_defaults(make_noise_image, tmp_path):
    img = load_image(make_noise_image())
    dst_default = tmp_path / "default.jpg"
    dst50 = tmp_path / "q50.jpg"
    dst95 = tmp_path / "q95.jpg"
    save_image(img, dst_default, "JPEG")
    save_image(img, dst50, "JPEG", params={"quality": 50})
    save_image(img, dst95, "JPEG", params={"quality": 95})
    assert dst50.stat().st_size < dst_default.stat().st_size < dst95.stat().st_size
    # the constant table itself must never be mutated by a call
    assert FORMAT_SAVE_PARAMS["JPEG"] == {"quality": 85}


def test_webp_lossless_output_opens_and_is_pixel_exact(make_noise_image, tmp_path):
    img = load_image(make_noise_image())
    dst = tmp_path / "lossless.webp"
    save_image(img, dst, "WEBP", params={"lossless": True})
    with Image.open(dst) as out:
        assert out.format == "WEBP"
        assert out.convert("RGB").tobytes() == img.convert("RGB").tobytes()


@pytest.mark.parametrize("spelling", ["JPG", "jpg"])
def test_jpg_alias_maps_to_jpeg(make_image, spelling, tmp_path):
    img = load_image(make_image("PNG"))
    dst = tmp_path / "alias.jpg"
    save_image(img, dst, spelling)
    with Image.open(dst) as out:
        assert out.format == "JPEG"


# --- ICC profile handling ----------------------------------------------------


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "TIFF", "WEBP"])
def test_icc_profile_passthrough_matches_original(make_icc_image, fmt, tmp_path):
    img = load_image(make_icc_image("PNG"))
    original = img.info["icc_profile"]  # fixture sanity: source carries ICC
    dst = tmp_path / f"icc_out.{fmt.lower()}"
    save_image(img, dst, fmt)
    with Image.open(dst) as out:
        assert out.format == fmt
        assert out.info["icc_profile"] == original


def test_bmp_drops_icc_profile(make_icc_image, tmp_path):
    img = load_image(make_icc_image("PNG"))
    dst = tmp_path / "out.bmp"
    save_image(img, dst, "BMP")
    with Image.open(dst) as out:
        assert out.format == "BMP"
        assert "icc_profile" not in out.info


def test_explicit_icc_param_wins_over_passthrough(make_icc_image, tmp_path):
    img = load_image(make_icc_image("PNG"))
    dst = tmp_path / "explicit.png"
    save_image(img, dst, "PNG", params={"icc_profile": b"caller-supplied"})
    with Image.open(dst) as out:
        assert out.info["icc_profile"] == b"caller-supplied"


# --- error mapping -----------------------------------------------------------


def test_gif_target_saves_through_gifops(make_image, tmp_path):
    # since T-006 the GIF branch delegates to gifops.save_gif instead of raising
    img = load_image(make_image("PNG"))
    dst = tmp_path / "out.gif"
    save_image(img, dst, "GIF")
    with Image.open(dst) as out:
        assert out.format == "GIF"
        assert out.n_frames == 1


def test_unknown_target_format_raises_unsupported_format_error(make_image, tmp_path):
    img = load_image(make_image("PNG"))
    with pytest.raises(UnsupportedFormatError):
        save_image(img, tmp_path / "out.ppm", "PPM")


def test_unwritable_target_raises_encode_error(make_image, tmp_path):
    img = load_image(make_image("PNG"))
    dst = tmp_path / "blocker"  # an existing directory cannot be written to
    dst.mkdir()
    with pytest.raises(EncodeError) as excinfo:
        save_image(img, dst, "PNG")
    assert str(dst) in str(excinfo.value)


def test_blocked_parent_directory_raises_filesystem_error(make_image, tmp_path):
    img = load_image(make_image("PNG"))
    blocker = tmp_path / "blocker.png"
    blocker.write_bytes(b"not a directory")
    dst = blocker / "out.png"
    with pytest.raises(FileSystemError):
        save_image(img, dst, "PNG")


# --- output directory handling -----------------------------------------------


def test_save_creates_missing_parent_directories(make_image, tmp_path):
    img = load_image(make_image("PNG"))
    dst = tmp_path / "deep" / "nested" / "out.png"
    assert not dst.parent.exists()
    save_image(img, dst, "PNG")
    assert dst.exists()
    with Image.open(dst) as out:
        assert out.format == "PNG"
