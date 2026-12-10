"""T-014 tests: ICC passthrough regression and batch EXIF correction (AC-05).

End-to-end ICC behaviour per the PRD parameter table (profiles survive
conversion to JPG/PNG/WEBP/TIFF, are dropped for BMP/GIF) and the batch-level
EXIF orientation verification.  Multi-page TIFF EXIF is exercised for
crash-freedom only: in real files only the first page may carry EXIF, and the
pipeline must tolerate that either way.  All samples are generated at runtime
by conftest factories / inline Pillow code; no binary fixtures are committed.
"""

from __future__ import annotations

import pytest
from PIL import Image

from imgconv.core.batch import run_batch
from imgconv.core.converter import ConvertOptions, convert_one


def _assert_pixel_close(actual: tuple[int, ...], expected: tuple[int, ...], tol: int = 10) -> None:
    """JPEG is lossy: compare channel-wise with a small tolerance."""
    for channel, (a, e) in enumerate(zip(actual, expected)):
        assert abs(a - e) <= tol, f"channel {channel}: {a} vs {e}"


def _write_exif_jpg(path, body: tuple[int, int, int], orientation: int = 6) -> None:
    """Recipe of conftest's make_exif_jpg with a configurable body colour."""
    img = Image.new("RGB", (16, 8), body)
    img.paste(Image.new("RGB", (16, 1), (255, 0, 0)), (0, 0))  # stored top row is red
    exif = img.getexif()
    exif[0x0112] = orientation
    img.save(path, format="JPEG", exif=exif.tobytes(), quality=95, subsampling=0)


# --- ICC passthrough (JPG/PNG/WEBP/TIFF keep, BMP/GIF drop) ---------------------


@pytest.mark.parametrize("fmt", ["jpg", "png", "webp", "tiff"])
def test_icc_profile_survives_conversion_to_supported_targets(make_icc_image, fmt, tmp_path):
    src = make_icc_image("PNG")
    with Image.open(src) as img:
        original = img.info["icc_profile"]  # fixture sanity: source carries ICC
    dst = tmp_path / f"out.{fmt}"
    record = convert_one(src, dst, fmt, ConvertOptions())
    assert record.status == "success"
    with Image.open(dst) as out:
        assert out.info["icc_profile"] == original  # byte-identical round trip


@pytest.mark.parametrize("fmt", ["bmp", "gif"])
def test_icc_profile_dropped_for_bmp_and_gif(make_icc_image, fmt, tmp_path):
    src = make_icc_image("PNG")
    dst = tmp_path / f"out.{fmt}"
    record = convert_one(src, dst, fmt, ConvertOptions())
    assert record.status == "success"
    with Image.open(dst) as out:
        assert "icc_profile" not in out.info


def test_webp_source_icc_survives_to_jpeg(make_icc_image, tmp_path):
    # WEBP is the passthrough member corrected by T-014; check it as a source too
    src = make_icc_image("WEBP")
    with Image.open(src) as img:
        original = img.info["icc_profile"]
    dst = tmp_path / "out.jpg"
    record = convert_one(src, dst, "jpg", ConvertOptions())
    assert record.status == "success"
    with Image.open(dst) as out:
        assert out.format == "JPEG"
        assert out.info["icc_profile"] == original


# --- AC-05: batch EXIF orientation correction -----------------------------------


def test_batch_exif_orientation6_files_all_corrected(tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    bodies = ((0, 0, 255), (0, 200, 0), (40, 40, 40))
    for index, body in enumerate(bodies):
        _write_exif_jpg(in_dir / f"photo_{index}.jpg", body)
    out = tmp_path / "out"
    report = run_batch(in_dir, out, "png", ConvertOptions())
    assert (report.success_count, report.failed_count, report.skipped_count) == (3, 0, 0)
    for index, body in enumerate(bodies):
        dst = out / f"photo_{index}.png"
        assert dst.exists()
        with Image.open(dst) as img:
            assert img.size == (8, 16)  # width/height swapped: orientation applied
            # stored top row (red) becomes the rightmost column once upright:
            _assert_pixel_close(img.getpixel((7, 0)), (255, 0, 0))
            _assert_pixel_close(img.getpixel((7, 15)), (255, 0, 0))
            # stored bottom rows (body colour) become the leftmost column:
            _assert_pixel_close(img.getpixel((0, 0)), body)
            _assert_pixel_close(img.getpixel((0, 15)), body)


# --- multi-page TIFF with EXIF: must not crash (T-014 scope 3) ------------------


def test_multipage_tiff_with_exif_does_not_crash(tmp_path):
    src = tmp_path / "multipage_exif.tiff"
    pages = [
        Image.new("RGB", (16, 8), color) for color in ((10, 10, 10), (200, 200, 200), (5, 100, 200))
    ]
    exif = pages[0].getexif()
    exif[0x0112] = 6  # reality: only the first page carries an EXIF payload
    pages[0].save(src, format="TIFF", save_all=True, append_images=pages[1:], exif=exif.tobytes())
    # default --frames first path
    record = convert_one(src, tmp_path / "first.png", "PNG", ConvertOptions())
    assert record.status == "success"
    with Image.open(tmp_path / "first.png") as out:
        assert out.format == "PNG"
    # --frames all path: one file per page, the EXIF-bearing first page included
    record = convert_one(src, tmp_path / "all.png", "PNG", ConvertOptions(frames="all"))
    assert record.status == "success"
    written = sorted(tmp_path.glob("all_frame*.png"))
    assert len(written) == 3
    for path in written:
        with Image.open(path) as page:
            assert page.format == "PNG"
