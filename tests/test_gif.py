"""T-006 tests: GIF frame handling and quantisation (AC-08 / AC-09 / AC-10).

Covers the gifops unit API and the converter's GIF wiring (first-frame
extraction, quantisation + transparency, GIF->GIF frame preservation).
T-013 adds the ``--frames all`` per-frame export tests (multi-frame GIF,
multi-page TIFF, static-image parity, ADR-09 transparency read-back).
All samples come from the conftest.py factories generated at runtime.
"""

from __future__ import annotations

import pytest
from PIL import Image

from imgconv.cli.main import main
from imgconv.core.batch import run_batch
from imgconv.core.converter import ConvertOptions, convert_one
from imgconv.core.errors import DecodeError, EncodeError, FileSystemError
from imgconv.core.gifops import (
    apply_gif_transparency,
    extract_first_frame,
    extract_frames,
    is_animated,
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


# --- T-013: --frames all per-frame export (AC-08) ------------------------------


def test_frames_all_exports_numbered_files_for_animated_gif(make_animated_gif, tmp_path):
    src = make_animated_gif(frames=4)
    dst = tmp_path / "out.png"
    record = convert_one(src, dst, "PNG", ConvertOptions(frames="all"))
    assert record.status == "success"
    expected = [tmp_path / f"out_frame{index:03d}.png" for index in range(1, 5)]
    assert [path.name for path in sorted(tmp_path.glob("out_frame*.png"))] == [
        path.name for path in expected
    ]  # 4 files == source frame count, 3-digit counter from 001
    assert not dst.exists()  # multi-frame sources never write the plain target
    for index, path in enumerate(expected):
        with Image.open(path) as frame_file:
            assert frame_file.format == "PNG"
            assert getattr(frame_file, "n_frames", 1) == 1
            assert frame_file.convert("RGB").getpixel((0, 0)) == FRAME_COLORS[index]
    assert record.dst == expected[0]  # record points at frame 001
    assert record.out_size == sum(path.stat().st_size for path in expected)


def test_frames_all_exports_every_tiff_page(make_multipage_tiff, tmp_path):
    src = make_multipage_tiff(pages=3)
    record = convert_one(src, tmp_path / "out.png", "PNG", ConvertOptions(frames="all"))
    assert record.status == "success"
    written = sorted(tmp_path.glob("out_frame*.png"))
    assert [path.name for path in written] == [
        "out_frame001.png",
        "out_frame002.png",
        "out_frame003.png",
    ]  # one file per page
    for index, path in enumerate(written):
        with Image.open(path) as page:
            assert page.format == "PNG"
            assert page.convert("RGB").getpixel((0, 0)) == ((index * 70) % 256, 10, 200)


def test_frames_all_and_first_produce_identical_output_for_static_image(make_image, tmp_path):
    src = make_image("PNG")
    first_dst = tmp_path / "first" / "sample_png.gif"
    all_dst = tmp_path / "all" / "sample_png.gif"
    assert convert_one(src, first_dst, "GIF", ConvertOptions(frames="first")).status == "success"
    assert convert_one(src, all_dst, "GIF", ConvertOptions(frames="all")).status == "success"
    assert first_dst.exists() and all_dst.exists()  # plain name, no _frame001 suffix
    assert not (tmp_path / "all" / "sample_png_frame001.gif").exists()
    assert first_dst.read_bytes() == all_dst.read_bytes()


def test_frames_all_gif_target_exports_each_frame_as_single_frame_gif(make_animated_gif, tmp_path):
    src = make_animated_gif(frames=4)
    record = convert_one(src, tmp_path / "out.gif", "GIF", ConvertOptions(frames="all"))
    assert record.status == "success"
    written = sorted(tmp_path.glob("out_frame*.gif"))
    assert len(written) == 4  # per-frame files, contrasting AC-10's one 4-frame file
    assert not (tmp_path / "out.gif").exists()
    for index, path in enumerate(written):
        with Image.open(path) as frame_file:
            assert frame_file.format == "GIF"
            assert frame_file.n_frames == 1
            assert frame_file.mode == "P"
            assert frame_file.convert("RGB").getpixel((0, 0)) == FRAME_COLORS[index]


def test_frames_all_keeps_frame_transparency_adr09(tmp_path):
    frames = []
    for color in ((255, 0, 0), (0, 0, 255)):
        rgba = Image.new("RGBA", (8, 8), (*color, 0))  # fully transparent
        rgba.paste(Image.new("RGBA", (4, 8), (*color, 255)), (0, 0))  # left half opaque
        frames.append(apply_gif_transparency(rgba))
    src = tmp_path / "transparent_anim.gif"
    frames[0].save(src, format="GIF", save_all=True, append_images=frames[1:], loop=0)
    record = convert_one(src, tmp_path / "out.gif", "GIF", ConvertOptions(frames="all"))
    assert record.status == "success"
    written = sorted(tmp_path.glob("out_frame*.gif"))
    assert len(written) == 2
    for index, path in enumerate(written):
        with Image.open(path) as frame_file:
            # ADR-09: the transparency index is read back from info, never assumed
            assert "transparency" in frame_file.info
            transparency = frame_file.info["transparency"]
            assert frame_file.getpixel((7, 0)) == transparency  # right half transparent
            assert frame_file.getpixel((0, 0)) != transparency  # left half opaque
            assert frame_file.convert("RGB").getpixel((0, 0)) == ((255, 0, 0), (0, 0, 255))[index]


def test_cli_frames_all_exports_numbered_files(make_animated_gif, tmp_path):
    src = make_animated_gif(frames=4)
    out = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out), "-f", "png", "--frames", "all"]) == 0
    assert [path.name for path in sorted(out.glob("animated_4_frame*.png"))] == [
        "animated_4_frame001.png",
        "animated_4_frame002.png",
        "animated_4_frame003.png",
        "animated_4_frame004.png",
    ]


def test_batch_frames_all_exports_numbered_files_in_structure(make_animated_gif, tmp_path):
    src = make_animated_gif(frames=3)
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    src.rename(in_dir / "anim.gif")
    report = run_batch(in_dir, tmp_path / "out", "png", ConvertOptions(frames="all"))
    assert (report.success_count, report.failed_count, report.skipped_count) == (1, 0, 0)
    written = sorted((tmp_path / "out").glob("anim_frame*.png"))
    assert [path.name for path in written] == [
        "anim_frame001.png",
        "anim_frame002.png",
        "anim_frame003.png",
    ]


# --- T-015: gifops branch coverage (ADR-08 handle acquisition / save_gif guards) ---


def test_frame_helpers_accept_open_file_handles(make_animated_gif):
    # T-015 branch: _acquire/is_animated use an image whose backing file is open.
    with Image.open(make_animated_gif(frames=3)) as img:
        assert is_animated(img) is True
        frames = extract_frames(img)
    assert len(frames) == 3
    assert frames[0].size == (16, 16)


def test_in_memory_image_is_static_single_frame():
    # T-015 branch: an image without filename reports static / one frame (no re-open).
    img = Image.new("RGB", (8, 8), (10, 20, 30))
    assert is_animated(img) is False
    assert len(extract_frames(img)) == 1
    assert extract_first_frame(img).convert("RGB").tobytes() == img.tobytes()


def test_extract_frames_raises_when_source_file_disappears(make_animated_gif):
    # ADR-08: multi-frame navigation re-opens img.filename; gone file -> DecodeError.
    src = make_animated_gif(frames=3)
    img = load_image(src)
    src.unlink()  # load_image closed the handle, so unlink succeeds on Windows
    with pytest.raises(DecodeError) as excinfo:
        extract_frames(img)
    assert "cannot re-open multi-frame source" in str(excinfo.value)


def test_is_animated_raises_when_source_file_disappears(make_animated_gif):
    # T-015 branch: is_animated's re-open failure maps to DecodeError as well.
    src = make_animated_gif(frames=3)
    img = load_image(src)
    src.unlink()
    with pytest.raises(DecodeError):
        is_animated(img)


def test_save_gif_blocked_parent_directory_raises_filesystem_error(make_image, tmp_path):
    # T-015 branch: save_gif propagates a mkdir failure as FileSystemError.
    blocker = tmp_path / "blocker.gif"
    blocker.write_bytes(b"not a directory")
    with pytest.raises(FileSystemError):
        save_gif(load_image(make_image("PNG")), blocker / "out.gif")


def test_save_gif_empty_frame_sequence_raises_encode_error(tmp_path):
    # T-015 branch: save_gif on an empty frame list raises EncodeError, no crash.
    with pytest.raises(EncodeError) as excinfo:
        save_gif([], tmp_path / "empty.gif", save_all=True)
    assert "no frames" in str(excinfo.value)
