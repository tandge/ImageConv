"""T-019 tests: HEIC/HEIF input via pillow-heif (FR-10 / AC-13 / AC-14).

ADR-14: the pillow-heif plugin is registered exactly once
(:func:`imgconv.core.loader.register_heif_opener_once`); HEIC sources decode
to their primary image only, so ``--frames all`` has no effect on HEIC
containers (Pillow reports a multi-image HEIF as animated, but
``gifops.is_animated`` pins HEIF to single-frame).

Sample note: every HEIC sample is runtime-encoded with pillow-heif (no
binary fixtures committed).  The pillow-heif 0.22 encoder bakes EXIF
orientation into the stored pixels and rewrites the tag to ``1``, so AC-14
is asserted outcome-level: an Orientation-6-intent sample must come out of
HEIC -> JPG upright (portrait, blue top / red bottom), never re-rotated.
Real-device HEICs whose file carries a non-1 Orientation tag run through the
same ``preprocess.apply_exif_orientation`` chain already proven for JPG
(TC-AC05-01); synthesising such a file is impossible with this encoder.
"""

from __future__ import annotations

import sys

import pytest
from PIL import Image, ImageCms

from imgconv.cli.main import main
from imgconv.core import loader as loader_module
from imgconv.core.batch import SUPPORTED_EXTENSIONS, run_batch
from imgconv.core.converter import ConvertOptions, convert_one
from imgconv.core.gifops import is_animated
from imgconv.core.loader import detect_format, load_image, register_heif_opener_once

#: HEIF encoding is lossy; solid regions land within a few code values.
PIXEL_TOLERANCE = 6

#: First frame colour of ``make_heic_image(frames=N)`` (same convention as
#: ``make_animated_gif``: ``(idx * 60) % 256, 80, 120``).
FRAME0_COLOR = (0, 80, 120)

#: T-019 covers the runnable bitmap targets; HEIC -> SVG/PDF completes the
#: 8-target matrix in T-023 (TASKS.md).
HEIC_TARGET_EXTENSIONS = {
    "BMP": ".bmp",
    "GIF": ".gif",
    "JPEG": ".jpg",
    "PNG": ".png",
    "TIFF": ".tif",
    "WEBP": ".webp",
}


def _assert_pixel_close(actual: tuple[int, ...], expected: tuple[int, ...]) -> None:
    for a, b in zip(actual, expected):
        assert abs(a - b) <= PIXEL_TOLERANCE


# --- AC-13: plugin registration (ADR-14) --------------------------------------


def test_register_heif_opener_once_is_idempotent(make_heic_image):
    src = make_heic_image()
    register_heif_opener_once()
    register_heif_opener_once()  # second call must be a silent no-op
    assert detect_format(src) == "HEIF"


def test_register_softly_skips_without_pillow_heif(monkeypatch):
    # FR-08 soft degradation: without the dependency the registration is a
    # no-op (no import-time crash); HEIC files fail later as DecodeError.
    monkeypatch.setattr(loader_module, "_heif_registered", False)
    monkeypatch.setitem(sys.modules, "pillow_heif", None)  # import -> ImportError
    register_heif_opener_once()  # must not raise
    assert loader_module._heif_registered is False


# --- AC-13: format detection (content wins over extension) --------------------


def test_detect_format_reports_heif(make_heic_image):
    assert detect_format(make_heic_image()) == "HEIF"


def test_detect_format_content_wins_over_extension(make_heic_image, tmp_path):
    src = make_heic_image()
    disguised = tmp_path / "looks_like_jpg.jpg"
    disguised.write_bytes(src.read_bytes())
    assert detect_format(disguised) == "HEIF"  # content wins over the .jpg name


def test_supported_extensions_include_heic_heif():
    assert SUPPORTED_EXTENSIONS[".heic"] == "HEIF"
    assert SUPPORTED_EXTENSIONS[".heif"] == "HEIF"


def test_load_image_returns_primary_image(make_heic_image):
    src = make_heic_image(size=(16, 12), color=(10, 200, 30))
    img = load_image(src)
    assert img.format == "HEIF"
    assert img.size == (16, 12)
    assert str(img.filename) == str(src)  # ADR-08 filename contract preserved
    _assert_pixel_close(img.convert("RGB").getpixel((0, 0)), (10, 200, 30))


# --- AC-14: HEIC with EXIF Orientation-6 intent -> upright JPG -----------------


def test_heic_orientation6_to_jpg_output_is_upright_ac14(make_heic_image, tmp_path):
    # 40x20 landscape raw pixels (left blue / right red) carrying an
    # Orientation-6 intent: display expects a 20x40 portrait with the left
    # edge (blue) on top.  pillow-heif bakes that intent at encode time
    # (stored pixels 20x40, top blue / bottom red, tag rewritten to 1), so
    # the assertion is outcome-level: the JPG must stay upright -- never
    # re-rotated or corrupted by the pipeline.
    raw = Image.new("RGB", (40, 20), (0, 0, 255))
    raw.paste(Image.new("RGB", (20, 20), (255, 0, 0)), (20, 0))
    src = make_heic_image(image=raw, orientation=6)
    dst = tmp_path / "out.jpg"
    assert convert_one(src, dst, "JPEG", ConvertOptions()).status == "success"
    with Image.open(dst) as out:
        assert out.format == "JPEG"
        assert out.size == (20, 40)  # portrait: orientation applied once
        rgb = out.convert("RGB")
        _assert_pixel_close(rgb.getpixel((10, 2)), (0, 0, 255))  # blue on top
        _assert_pixel_close(rgb.getpixel((10, 37)), (255, 0, 0))  # red at bottom


# --- HEIC -> every runnable bitmap target (full 8-combo matrix in T-023) -------


@pytest.mark.parametrize("dst_fmt", sorted(HEIC_TARGET_EXTENSIONS))
def test_heic_to_each_bitmap_target(make_heic_image, dst_fmt, tmp_path):
    src = make_heic_image(size=(12, 9), color=(120, 40, 200))
    dst = tmp_path / f"out{HEIC_TARGET_EXTENSIONS[dst_fmt]}"
    record = convert_one(src, dst, dst_fmt, ConvertOptions())
    assert record.status == "success"
    with Image.open(dst) as out:
        assert out.format == dst_fmt
        assert out.size == (12, 9)


# --- EXIF/ICC/alpha reuse the shared chains (no special-case branches) ---------


def test_heic_icc_profile_passthrough_to_png(make_heic_image, tmp_path):
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    src = make_heic_image(icc_profile=profile)
    dst = tmp_path / "out.png"
    assert convert_one(src, dst, "PNG", ConvertOptions()).status == "success"
    with Image.open(dst) as out:
        assert out.info.get("icc_profile") == profile  # byte-equal passthrough


def test_heic_rgba_to_jpg_flattens_transparent_onto_white(make_heic_image, tmp_path):
    raw = Image.new("RGBA", (16, 16), (200, 30, 30, 0))  # fully transparent red
    raw.paste(Image.new("RGBA", (8, 16), (200, 30, 30, 255)), (0, 0))  # left half opaque
    src = make_heic_image(image=raw)
    dst = tmp_path / "out.jpg"
    assert convert_one(src, dst, "JPEG", ConvertOptions()).status == "success"
    with Image.open(dst) as out:
        assert out.mode == "RGB"  # alpha dropped by flattening
        rgb = out.convert("RGB")
        _assert_pixel_close(rgb.getpixel((4, 8)), (200, 30, 30))  # opaque half kept
        _assert_pixel_close(rgb.getpixel((12, 8)), (255, 255, 255))  # default white bg


# --- ADR-14: HEIC is single-image -- --frames has no effect ---------------------


def test_load_image_multi_image_heic_reports_animated_to_pillow(make_heic_image):
    # The raw Pillow view of a multi-image HEIF container IS animated
    # (probed); the ADR-14 single-image behaviour is gifops.is_animated
    # pinning HEIF to single-frame, not something Pillow does for us.
    src = make_heic_image(frames=3)
    with Image.open(src) as probe:
        assert getattr(probe, "is_animated", False) is True
        assert is_animated(probe) is False  # fp-open branch: still pinned
    img = load_image(src)
    assert is_animated(img) is False  # closed-file branch (re-open path)


def test_frames_all_on_heic_container_takes_primary_only(make_heic_image, tmp_path):
    src = make_heic_image(size=(10, 10), frames=3)  # multi-image container
    dst = tmp_path / "out.png"
    record = convert_one(src, dst, "PNG", ConvertOptions(frames="all"))
    assert record.status == "success"
    assert dst.exists()  # plain target: the primary image
    assert not list(tmp_path.glob("out_frame*.png"))  # no per-frame export
    with Image.open(dst) as out:
        assert getattr(out, "n_frames", 1) == 1
        assert out.size == (10, 10)
        _assert_pixel_close(out.convert("RGB").getpixel((0, 0)), FRAME0_COLOR)


def test_frames_first_on_heic_container_takes_primary_only(make_heic_image, tmp_path):
    src = make_heic_image(size=(10, 10), frames=3)
    dst = tmp_path / "out.gif"
    record = convert_one(src, dst, "GIF", ConvertOptions(frames="first"))
    assert record.status == "success"
    assert dst.exists()
    assert not list(tmp_path.glob("out_frame*.gif"))
    with Image.open(dst) as out:
        assert out.format == "GIF"
        assert out.n_frames == 1
        _assert_pixel_close(out.convert("RGB").getpixel((0, 0)), FRAME0_COLOR)


# --- batch eligibility (.heic / .heif) and FR-08 failure isolation --------------


def test_batch_eligible_heic_heif_extensions(make_heic_image, tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    (in_dir / "a.heic").write_bytes(make_heic_image(size=(8, 8)).read_bytes())
    (in_dir / "b.heif").write_bytes(make_heic_image(size=(8, 8), extension="heif").read_bytes())
    (in_dir / "notes.txt").write_text("skip me", encoding="utf-8")
    report = run_batch(in_dir, tmp_path / "out", "png", ConvertOptions())
    assert (report.success_count, report.failed_count, report.skipped_count) == (2, 0, 1)
    assert (tmp_path / "out" / "a.png").exists()
    assert (tmp_path / "out" / "b.png").exists()


def test_batch_corrupt_heic_fails_with_reason_fr08(tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    (in_dir / "broken.heic").write_bytes(b"definitely not a heif container")
    report = run_batch(in_dir, tmp_path / "out", "png", ConvertOptions())
    assert report.failed_count == 1  # failed, never silently skipped (FR-08)
    record = report.records[0]
    assert record.status == "failed"
    assert record.reason


def test_cli_single_heic_conversion_exits_0(make_heic_image, tmp_path):
    src = make_heic_image(size=(16, 16))
    out = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out), "-f", "jpg"]) == 0
    assert (out / f"{src.stem}.jpg").exists()
