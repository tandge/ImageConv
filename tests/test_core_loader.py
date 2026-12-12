"""T-002 tests: exception hierarchy and image loader (AC-06 prerequisites)."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

import pytest
from PIL import Image

from imgconv.core.errors import (
    DecodeError,
    EncodeError,
    FileSystemError,
    ImageConvError,
    ParamError,
    UnsupportedFormatError,
)
from imgconv.core.loader import SUPPORTED_FORMATS, detect_format, load_image

SIX_FORMATS = ("BMP", "GIF", "JPEG", "PNG", "TIFF", "WEBP")

# T-019 (ADR-14): HEIF is the Pillow format name for .heic/.heif input.
# T-020 (ADR-15): SVG is content-sniffed, never a Pillow format.  The six
# legacy decode formats stay untouched.
SUPPORTED_INPUT_FORMATS = (*SIX_FORMATS, "HEIF", "SVG")


@pytest.mark.parametrize("fmt", SIX_FORMATS)
def test_detect_format_six_formats(make_image, fmt):
    path = make_image(fmt)
    assert detect_format(path) == fmt


def test_detect_format_uses_content_not_extension(make_image, tmp_path):
    png_path = make_image("PNG")
    fake_jpg = tmp_path / "fake_extension.jpg"
    fake_jpg.write_bytes(png_path.read_bytes())
    assert detect_format(fake_jpg) == "PNG"


def test_detect_format_unidentifiable_content(make_corrupt_image):
    assert detect_format(make_corrupt_image()) is None


@pytest.mark.parametrize("fmt", SIX_FORMATS)
def test_load_image_six_formats(make_image, fmt):
    img = load_image(make_image(fmt))
    assert isinstance(img, Image.Image)
    assert img.format == fmt


def test_load_image_opens_animated_gif(make_animated_gif):
    path = make_animated_gif(frames=4)
    with Image.open(path) as probe:
        assert probe.n_frames == 4  # fixture sanity: the source is truly multi-frame
    img = load_image(path)
    assert img.format == "GIF"
    assert img.tell() == 0
    assert img.getpixel((0, 0)) is not None


def test_load_image_opens_multipage_tiff(make_multipage_tiff):
    path = make_multipage_tiff(pages=3)
    with Image.open(path) as probe:
        assert probe.n_frames == 3  # fixture sanity: the source is truly multi-page
    img = load_image(path)
    assert img.format == "TIFF"
    assert img.tell() == 0
    assert img.getpixel((0, 0)) is not None


def test_corrupt_image_raises_decode_error_with_path_and_reason(make_corrupt_image):
    path = make_corrupt_image()
    with pytest.raises(DecodeError) as excinfo:
        load_image(path)
    message = str(excinfo.value)
    assert str(path) in message
    assert excinfo.value.reason
    assert excinfo.value.reason in message


def test_unsupported_format_raises_unsupported_format_error(tmp_path):
    path = tmp_path / "unsupported.ppm"
    Image.new("RGB", (8, 8), (1, 2, 3)).save(path, format="PPM")
    assert detect_format(path) is None
    with pytest.raises(UnsupportedFormatError) as excinfo:
        load_image(path)
    assert str(path) in str(excinfo.value)


def test_missing_file_raises_filesystem_error(tmp_path):
    missing = tmp_path / "missing.png"
    with pytest.raises(FileSystemError) as excinfo:
        load_image(missing)
    assert str(missing) in str(excinfo.value)
    assert detect_format(missing) is None


@pytest.mark.parametrize(
    "exc_cls",
    [ParamError, UnsupportedFormatError, DecodeError, EncodeError, FileSystemError],
)
def test_exception_subclasses_are_caught_as_base(exc_cls):
    assert issubclass(exc_cls, ImageConvError)
    with pytest.raises(ImageConvError):
        raise exc_cls(Path("sample.jpg"), "boom")


def test_exception_carries_path_and_reason(tmp_path):
    path = tmp_path / "sample.jpg"
    exc = DecodeError(path, "broken header")
    assert exc.path == path
    assert exc.reason == "broken header"
    assert str(path) in str(exc)
    assert "broken header" in str(exc)


def _bomb_png_bytes(width: int = 20000, height: int = 20000) -> bytes:
    """Build a tiny PNG whose IHDR declares a huge image (decompression bomb)."""

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    idat = chunk(b"IDAT", zlib.compress(b"\x00" * 3))
    iend = chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + ihdr + idat + iend


def test_decompression_bomb_raises_decode_error(tmp_path):
    path = tmp_path / "bomb.png"
    path.write_bytes(_bomb_png_bytes())
    with pytest.raises(DecodeError) as excinfo:
        load_image(path)
    assert "decompression bomb" in str(excinfo.value).lower()


def test_truncated_supported_file_raises_decode_error(tmp_path):
    # T-015 branch: load_image maps the OSError of a truncated decode to DecodeError.
    src = tmp_path / "truncated.png"
    Image.new("RGB", (32, 32), (1, 2, 3)).save(src, format="PNG")
    raw = src.read_bytes()
    src.write_bytes(raw[: len(raw) // 2])  # header ok, data cut mid-IDAT
    with pytest.raises(DecodeError) as excinfo:
        load_image(src)
    assert "failed to decode image" in str(excinfo.value)


def test_supported_formats_constant():
    assert set(SUPPORTED_FORMATS) == set(SUPPORTED_INPUT_FORMATS)
