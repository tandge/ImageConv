"""Issue #71 tests: phone/WeChat MPO JPEG input (MPO aliased to JPEG).

Phones and WeChat save "multi-picture JPEG" photos as ``.jpg`` files that
Pillow opens with format ``MPO``: frame 0 is the real JPEG photo and the
extra frames are auxiliary preview/depth images.  The loader canonicalises
MPO to JPEG (content still wins over extension) and the GIF frame helpers
pin MPO to its primary frame, mirroring the HEIC single-image rule.
"""

from __future__ import annotations

from PIL import Image

from imgconv.core import guiops
from imgconv.core.converter import ConvertOptions, convert_one
from imgconv.core.gifops import is_animated
from imgconv.core.loader import detect_format, load_image

PIXEL_TOLERANCE = 8


def _assert_pixel_close(actual: tuple[int, ...], expected: tuple[int, ...]) -> None:
    for a, b in zip(actual, expected):
        assert abs(a - b) <= PIXEL_TOLERANCE


def test_detect_format_maps_mpo_to_jpeg(make_mpo_image):
    src = make_mpo_image()
    with Image.open(src) as probe:
        assert probe.format == "MPO"  # fixture sanity: Pillow reports MPO
        assert probe.n_frames == 2
    assert detect_format(src) == "JPEG"


def test_load_image_returns_primary_frame_as_jpeg(make_mpo_image):
    src = make_mpo_image(size=(32, 24), color=(200, 30, 40))
    img = load_image(src)
    assert img.format == "JPEG"
    assert img.size == (32, 24)
    assert str(img.filename) == str(src)
    _assert_pixel_close(img.convert("RGB").getpixel((0, 0)), (200, 30, 40))


def test_is_animated_pins_mpo_to_primary_frame(make_mpo_image):
    src = make_mpo_image(frames=2)
    with Image.open(src) as probe:
        assert probe.is_animated is True
        assert is_animated(probe) is False  # fp-open branch
    img = load_image(src)
    assert is_animated(img) is False  # closed-file re-open branch


def test_convert_mpo_photo_to_png_uses_primary_frame(make_mpo_image, tmp_path):
    src = make_mpo_image(size=(40, 30), color=(20, 180, 60))
    dst = tmp_path / "out.png"
    record = convert_one(src, dst, "PNG", ConvertOptions())
    assert record.status == "success"
    with Image.open(dst) as out:
        assert out.format == "PNG"
        assert out.size == (40, 30)
        _assert_pixel_close(out.convert("RGB").getpixel((0, 0)), (20, 180, 60))


def test_frames_all_on_mpo_takes_primary_only(make_mpo_image, tmp_path):
    src = make_mpo_image(frames=3)
    dst = tmp_path / "out.png"
    record = convert_one(src, dst, "PNG", ConvertOptions(frames="all"))
    assert record.status == "success"
    assert dst.exists()
    assert not list(tmp_path.glob("out_frame*.png"))
    with Image.open(dst) as out:
        assert getattr(out, "n_frames", 1) == 1


def test_inspect_import_paths_accepts_mpo_file_and_directory(make_mpo_image, tmp_path):
    folder = tmp_path / "resources"
    folder.mkdir()
    photo = folder / "book1.jpg"
    photo.write_bytes(make_mpo_image().read_bytes())
    assert guiops.inspect_import_paths([photo])[0].status == "ok"
    assert guiops.inspect_import_paths([folder])[0].status == "ok"
