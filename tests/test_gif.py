"""T-006 tests: GIF frame handling and quantisation (AC-08 / AC-09 / AC-10).

Covers the gifops unit API and the converter's GIF wiring (first-frame
extraction, quantisation + transparency, GIF->GIF frame preservation).
All samples come from the conftest.py factories generated at runtime.
"""

from __future__ import annotations

import pytest
from PIL import Image

from imgconv.core.converter import ConvertOptions, convert_one
from imgconv.core.errors import EncodeError
from imgconv.core.gifops import (
    apply_gif_transparency,
    extract_first_frame,
    extract_frames,
    quantize_to_palette,
    save_gif,
)
from imgconv.core.loader import load_image

FRAME_COLORS = ((0, 80, 120), (60, 80, 120), (120, 80, 120), (180, 80, 120))


def _palette_color_count(img: Image.Image) -> int:
    palette = img.getpalette() or []
    return len({tuple(palette[i : i + 3]) for i in range(0, len(palette), 3)})


# --- AC-08: animated GIF -> static format takes the first frame --------------


def test_gif_to_png_outputs_single_frame_with_first_frame_size(make_animated_gif, tmp_path):
    src = make_animated_gif(frames=4, size=(20, 10))
    dst = tmp_path / "out.png"
    record = convert_one(src, dst, "PNG", ConvertOptions())
    assert record.status == "success"
    with Image.open(dst) as out:
        assert getattr(out, "n_frames", 1) == 1  # single frame, not animated
        assert out.size == (20, 10)  # first frame's size
        assert out.convert("RGB").getpixel((0, 0)) == FRAME_COLORS[0]  # really frame 0


def test_extract_first_frame_returns_frame_zero(make_animated_gif):
    img = load_image(make_animated_gif(frames=4, size=(20, 10)))
    frame = extract_first_frame(img)
    assert frame.size == (20, 10)
    assert frame.convert("RGB").getpixel((0, 0)) == FRAME_COLORS[0]


def test_extract_first_frame_copies_static_image(make_image):
    img = load_image(make_image("PNG"))
    frame = extract_first_frame(img)
    assert frame.size == img.size
    assert frame.convert("RGB").tobytes() == img.convert("RGB").tobytes()


def test_extract_frames_returns_all_frames_in_order(make_animated_gif):
    img = load_image(make_animated_gif(frames=4))
    frames = extract_frames(img)
    assert len(frames) == 4
    for index, frame in enumerate(frames):
        assert frame.convert("RGB").getpixel((0, 0)) == FRAME_COLORS[index]
        assert frame.info.get("duration") == 40  # per-frame timing carried over


# --- AC-09: quantisation and transparency for GIF targets --------------------


def test_jpg_to_gif_format_frames_and_palette(make_noise_image, tmp_path):
    src = make_noise_image("JPEG")  # noise keeps the palette fully occupied
    dst = tmp_path / "out.gif"
    record = convert_one(src, dst, "GIF", ConvertOptions())
    assert record.status == "success"
    with Image.open(dst) as out:
        assert out.format == "GIF"
        assert out.n_frames == 1
        assert out.mode == "P"
        assert _palette_color_count(out) <= 256


def test_quantize_to_palette_adaptive_and_capped(make_noise_image):
    img = load_image(make_noise_image())
    quantized = quantize_to_palette(img)
    assert quantized.mode == "P"
    assert _palette_color_count(quantized) <= 256


def test_quantize_to_palette_passes_p_mode_through(make_transparent_gif):
    img = load_image(make_transparent_gif())
    assert quantize_to_palette(img) is img  # already a <=256 palette


def test_transparent_png_to_gif_has_transparency_info(make_transparent_png, tmp_path):
    src = make_transparent_png()  # left half opaque red, right half transparent
    dst = tmp_path / "out.gif"
    record = convert_one(src, dst, "GIF", ConvertOptions())
    assert record.status == "success"
    with Image.open(dst) as out:
        assert out.format == "GIF"
        assert "transparency" in out.info
        transparency = out.info["transparency"]
        assert out.getpixel((15, 0)) == transparency  # transparent -> index
        assert out.getpixel((0, 0)) != transparency  # opaque -> normal colour


def test_apply_gif_transparency_respects_default_threshold(make_transparent_png):
    img = load_image(make_transparent_png(opaque_alpha=200, transparent_alpha=50))
    result = apply_gif_transparency(img)
    assert result.mode == "P"
    transparency = result.info["transparency"]
    assert result.getpixel((0, 0)) != transparency  # alpha=200 >= 128 -> opaque
    assert result.getpixel((15, 0)) == transparency  # alpha=50 < 128 -> transparent


def test_apply_gif_transparency_threshold_is_configurable(make_transparent_png):
    img = load_image(make_transparent_png(opaque_alpha=200, transparent_alpha=50))
    strict = apply_gif_transparency(img, threshold=210)
    assert strict.getpixel((0, 0)) == strict.info["transparency"]  # 200 < 210
    lenient = apply_gif_transparency(img, threshold=50)
    assert lenient.getpixel((15, 0)) != lenient.info["transparency"]  # 50 >= 50


# --- AC-10: GIF -> GIF keeps every frame (ADR-04 / NFR-07) --------------------


def test_gif_to_gif_preserves_all_frames(make_animated_gif, tmp_path):
    src = make_animated_gif(frames=4)
    dst = tmp_path / "out.gif"
    record = convert_one(src, dst, "GIF", ConvertOptions())
    assert record.status == "success"
    with Image.open(dst) as out:
        assert out.n_frames == 4  # no silent frame loss
        assert out.info.get("loop") == 0
        for index in range(4):
            out.seek(index)
            assert out.convert("RGB").getpixel((0, 0)) == FRAME_COLORS[index]


def test_save_gif_writes_every_frame_when_save_all(make_animated_gif, tmp_path):
    frames = extract_frames(load_image(make_animated_gif(frames=3)))
    dst = tmp_path / "seq.gif"
    save_gif(frames, dst, save_all=True)
    with Image.open(dst) as out:
        assert out.format == "GIF"
        assert out.n_frames == 3


def test_save_gif_single_image_writes_one_frame(make_image, tmp_path):
    dst = tmp_path / "single.gif"
    save_gif(load_image(make_image("PNG")), dst)
    with Image.open(dst) as out:
        assert out.format == "GIF"
        assert out.n_frames == 1


def test_save_gif_without_save_all_writes_first_frame_only(make_animated_gif, tmp_path):
    frames = extract_frames(load_image(make_animated_gif(frames=3)))
    dst = tmp_path / "first_only.gif"
    save_gif(frames, dst, save_all=False)
    with Image.open(dst) as out:
        assert out.n_frames == 1
        assert out.convert("RGB").getpixel((0, 0)) == FRAME_COLORS[0]


def test_save_gif_creates_missing_parent_directories(make_image, tmp_path):
    dst = tmp_path / "deep" / "nested" / "out.gif"
    save_gif(load_image(make_image("PNG")), dst)
    assert dst.exists()


def test_save_gif_unwritable_target_raises_encode_error(make_image, tmp_path):
    dst = tmp_path / "blocker"  # an existing directory cannot be written to
    dst.mkdir()
    with pytest.raises(EncodeError) as excinfo:
        save_gif(load_image(make_image("PNG")), dst)
    assert str(dst) in str(excinfo.value)
