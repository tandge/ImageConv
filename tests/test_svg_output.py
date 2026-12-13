"""T-022 tests: SVG output container and byte-level passthrough (FR-13 / AC-18 / AC-19).

ADR-16: an SVG target wraps the bitmap in a legal SVG container whose single
``<image>`` element references a base64 data URI of a losslessly encoded PNG
(``compress_level=6``); the container declares ``width``/``height`` and a
``viewBox`` equal to the pixel size, so the project's own ``rasterize_svg``
renders it back at exactly that size, and 8-bit alpha survives inside the
embedded PNG.  SVG -> SVG with ``--force`` is a byte-level passthrough
(NFR-09): the source bytes are copied verbatim, never rasterised and
repacked; the same-format guards (CLI exit 2, batch skip) keep un-forced
attempts away from that branch.

``--quality``/``--lossless`` have no effect on SVG targets (PRD 4.2:
accepted and ignored) -- the embedded PNG is always lossless.  All samples
are generated at runtime; no binaries are committed.
"""

from __future__ import annotations

import base64
import hashlib
import io
import random
from pathlib import Path

import pytest
from lxml import etree
from PIL import Image

from imgconv.cli.main import main
from imgconv.core.batch import run_batch
from imgconv.core.converter import ConvertOptions, convert_one
from imgconv.core.errors import EncodeError, FileSystemError
from imgconv.core.loader import load_image
from imgconv.core.saver import save_image
from imgconv.core.svgops import passthrough_svg, rasterize_svg, save_svg_container

_SVG_NS = "http://www.w3.org/2000/svg"
_DATA_URI_PREFIX = "data:image/png;base64,"


def _sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _container_root(path: Path) -> etree._Element:
    """Parse the SVG container at *path* and return its root element (AC-18)."""
    return etree.parse(str(path)).getroot()


def _embedded_png(path: Path) -> Image.Image:
    """Extract and open the base64 PNG embedded in the container (AC-18)."""
    image_el = _container_root(path).find(f"{{{_SVG_NS}}}image")
    assert image_el is not None
    href = image_el.get("href")
    assert href is not None and href.startswith(_DATA_URI_PREFIX)
    payload = base64.b64decode(href[len(_DATA_URI_PREFIX) :])
    out = Image.open(io.BytesIO(payload))
    out.load()
    return out


# --- save_svg_container unit behaviour (AC-18) -----------------------------------


def test_save_svg_container_output_is_valid_xml(make_image, tmp_path):
    dst = save_svg_container(load_image(make_image("PNG")), tmp_path / "out.svg")
    root = _container_root(dst)  # AC-18: any XML parser accepts the output
    assert root.tag == f"{{{_SVG_NS}}}svg"


def test_save_svg_container_declares_pixel_geometry(make_image, tmp_path):
    img = load_image(make_image("PNG", size=(16, 16)))
    root = _container_root(save_svg_container(img, tmp_path / "geom.svg"))
    assert root.get("width") == "16"
    assert root.get("height") == "16"
    assert root.get("viewBox") == "0 0 16 16"
    image_el = root.find(f"{{{_SVG_NS}}}image")
    assert image_el.get("width") == "16"
    assert image_el.get("height") == "16"


def test_save_svg_container_embedded_png_reopens_with_same_size(make_image, tmp_path):
    img = load_image(make_image("PNG", size=(32, 20)))
    out = _embedded_png(save_svg_container(img, tmp_path / "embed.svg"))
    assert out.format == "PNG"  # AC-18: Pillow can re-open the embedded bitmap
    assert out.size == (32, 20)


def test_save_svg_container_is_pixel_lossless(make_noise_image, tmp_path):
    img = load_image(make_noise_image())
    out = _embedded_png(save_svg_container(img, tmp_path / "lossless.svg"))
    assert out.convert("RGB").tobytes() == img.convert("RGB").tobytes()


def test_save_svg_container_preserves_transparent_png_alpha(make_transparent_png, tmp_path):
    src = make_transparent_png(size=(16, 8))  # left opaque red, right transparent
    out = _embedded_png(save_svg_container(load_image(src), tmp_path / "alpha.svg"))
    assert out.mode == "RGBA"  # AC-18/ADR-16: the 8-bit alpha survives
    assert out.getpixel((0, 4)) == (255, 0, 0, 255)
    assert out.getpixel((12, 4)) == (0, 255, 0, 0)


def test_save_svg_container_p_mode_transparency_becomes_rgba(make_transparent_gif, tmp_path):
    src = make_transparent_gif(size=(16, 8))
    out = _embedded_png(save_svg_container(load_image(src), tmp_path / "pmode.svg"))
    assert out.mode == "RGBA"  # transparency index -> real 8-bit alpha (ADR-16)
    assert out.getpixel((0, 4)) == (255, 0, 0, 255)
    assert out.getpixel((12, 4))[3] == 0


def test_save_svg_container_roundtrips_through_own_rasterizer(make_transparent_png, tmp_path):
    # ADR-16: root width/height + viewBox make rasterize_svg resolve exactly
    # the pixel size and the painted pixels survive.  (svglib/rlPyCairo draw
    # embedded <image> bitmaps as opaque -- the *renderer* drops their alpha;
    # the container itself keeps it, which the _embedded_png tests prove.)
    src = make_transparent_png(size=(20, 10))
    dst = save_svg_container(load_image(src), tmp_path / "roundtrip.svg")
    img = rasterize_svg(dst)
    assert img.size == (20, 10)
    assert img.mode == "RGBA"
    assert img.getpixel((2, 5)) == (255, 0, 0, 255)


def test_save_svg_container_drops_icc_profile(make_icc_image, tmp_path):
    img = load_image(make_icc_image("PNG"))
    assert img.info.get("icc_profile")  # fixture sanity: the source carries ICC
    out = _embedded_png(save_svg_container(img, tmp_path / "icc.svg"))
    assert "icc_profile" not in out.info  # SVG is not an ICC passthrough target


def test_save_svg_container_creates_missing_parent_directories(make_image, tmp_path):
    dst = tmp_path / "deep" / "nested" / "out.svg"
    save_svg_container(load_image(make_image("PNG")), dst)
    assert dst.exists()


def test_save_svg_container_blocked_parent_raises_filesystem_error(make_image, tmp_path):
    blocker = tmp_path / "blocker.svg"
    blocker.write_bytes(b"not a directory")
    with pytest.raises(FileSystemError):
        save_svg_container(load_image(make_image("PNG")), blocker / "out.svg")


def test_save_svg_container_unwritable_target_raises_encode_error(make_image, tmp_path):
    blocker = tmp_path / "blocker"  # an existing directory cannot be written to
    blocker.mkdir()
    with pytest.raises(EncodeError) as excinfo:
        save_svg_container(load_image(make_image("PNG")), blocker)
    assert str(blocker) in str(excinfo.value)


# --- passthrough_svg unit behaviour (AC-19 / NFR-09) ------------------------------


def test_passthrough_svg_copies_bytes_verbatim(make_svg, tmp_path):
    src = make_svg(size=(100, 100), name="verbatim")
    dst = passthrough_svg(src, tmp_path / "deep" / "copy.svg")
    assert _sha256(dst) == _sha256(src)  # AC-19: byte-for-byte identical
    assert dst.parent.exists()  # parent directories are created


def test_passthrough_svg_preserves_exact_byte_layout(tmp_path):
    # NFR-09: no re-serialisation, no BOM/newline surgery -- even for a
    # source carrying CRLF line endings and trailing blank lines.
    src = tmp_path / "crlf.svg"
    payload = (
        b'<?xml version="1.0" encoding="UTF-8"?>\r\n'
        b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
        b'<rect width="5" height="5" fill="red"/></svg>\r\n\r\n'
    )
    src.write_bytes(payload)
    dst = passthrough_svg(src, tmp_path / "copy.svg")
    assert dst.read_bytes() == payload


def test_passthrough_svg_missing_source_raises_filesystem_error(tmp_path):
    with pytest.raises(FileSystemError):
        passthrough_svg(tmp_path / "ghost.svg", tmp_path / "out.svg")


def test_passthrough_svg_unwritable_target_raises_filesystem_error(make_svg, tmp_path):
    blocker = tmp_path / "blocker"  # an existing directory cannot be written to
    blocker.mkdir()
    with pytest.raises(FileSystemError):
        passthrough_svg(make_svg(size=(10, 10)), blocker)


# --- convert_one wiring (pipeline level) ------------------------------------------


def test_convert_one_svg_to_svg_is_byte_passthrough(make_svg, tmp_path):
    src = make_svg(size=(100, 100), name="src")
    dst = tmp_path / "out" / "src.svg"
    record = convert_one(src, dst, "SVG", ConvertOptions())
    assert record.status == "success"
    assert _sha256(dst) == _sha256(src)  # NFR-09: no rasterise-and-repack
    assert record.out_size == src.stat().st_size


def test_convert_one_png_to_svg_writes_container(make_image, tmp_path):
    src = make_image("PNG", size=(24, 18))
    dst = tmp_path / "out.svg"
    record = convert_one(src, dst, "SVG", ConvertOptions())
    assert record.status == "success"
    out = _embedded_png(dst)
    assert out.size == (24, 18)
    assert out.convert("RGB").getpixel((8, 9)) == (12, 34, 56)


@pytest.mark.parametrize("fmt", ["BMP", "GIF", "JPEG", "PNG", "TIFF", "WEBP"])
def test_convert_each_bitmap_format_to_svg(fmt, make_image, tmp_path):
    src = make_image(fmt, size=(16, 16))
    dst = tmp_path / "out.svg"
    assert convert_one(src, dst, "SVG", ConvertOptions()).status == "success"
    assert _embedded_png(dst).size == (16, 16)


def test_convert_heic_to_svg(make_heic_image, tmp_path):
    src = make_heic_image()
    dst = tmp_path / "heic.svg"
    assert convert_one(src, dst, "SVG", ConvertOptions()).status == "success"
    assert _embedded_png(dst).size == (16, 16)


def test_convert_transparent_gif_to_svg_keeps_alpha(make_transparent_gif, tmp_path):
    src = make_transparent_gif(size=(16, 8))
    dst = tmp_path / "out.svg"
    assert convert_one(src, dst, "SVG", ConvertOptions()).status == "success"
    out = _embedded_png(dst)
    assert out.mode == "RGBA"
    assert out.getpixel((0, 4)) == (255, 0, 0, 255)
    assert out.getpixel((12, 4))[3] == 0


def test_convert_animated_gif_to_svg_takes_first_frame(make_animated_gif, tmp_path):
    src = make_animated_gif(frames=4)
    dst = tmp_path / "out.svg"
    assert convert_one(src, dst, "SVG", ConvertOptions()).status == "success"
    out = _embedded_png(dst)
    assert out.size == (16, 16)
    assert out.convert("RGB").getpixel((8, 8)) == (0, 80, 120)  # frame 0 colour


def test_convert_frames_all_gif_to_svg_exports_every_frame(make_animated_gif, tmp_path):
    src = make_animated_gif(frames=3)
    dst = tmp_path / "out.svg"
    record = convert_one(src, dst, "SVG", ConvertOptions(frames="all"))
    assert record.status == "success"
    for index in range(1, 4):
        frame_path = tmp_path / f"out_frame{index:03d}.svg"
        assert _embedded_png(frame_path).size == (16, 16)
    total = sum((tmp_path / f"out_frame{index:03d}.svg").stat().st_size for index in range(1, 4))
    assert record.out_size == total
    assert record.dst == tmp_path / "out_frame001.svg"


def test_convert_svg_to_svg_ignores_svg_scale(make_svg, tmp_path):
    src = make_svg(size=(100, 100), name="scaled")
    base = convert_one(src, tmp_path / "a.svg", "SVG", ConvertOptions()).dst
    scaled = convert_one(src, tmp_path / "b.svg", "SVG", ConvertOptions(svg_scale=3.0)).dst
    assert _sha256(base) == _sha256(scaled)  # a byte copy has no scale


def test_convert_quality_and_lossless_do_not_change_svg_output(make_noise_image, tmp_path):
    src = make_noise_image()
    first = convert_one(src, tmp_path / "q30.svg", "SVG", ConvertOptions(quality=30)).dst
    second = convert_one(
        src, tmp_path / "q95lossless.svg", "SVG", ConvertOptions(quality=95, lossless=True)
    ).dst
    assert _sha256(first) == _sha256(second)  # the embedded PNG is always lossless


def test_convert_png_disguised_as_svg_rasterizes_into_container(make_image, tmp_path):
    # Content wins (ADR-15): bitmap bytes inside a .svg file are not an SVG
    # source -> rasterise-and-embed, not passthrough.
    src = tmp_path / "bitmap.svg"
    src.write_bytes(make_image("PNG").read_bytes())
    dst = tmp_path / "out.svg"
    assert convert_one(src, dst, "SVG", ConvertOptions()).status == "success"
    assert _embedded_png(dst).size == (16, 16)


def test_convert_svg_disguised_as_png_takes_passthrough(make_svg, tmp_path):
    src = make_svg(size=(50, 50), name="hidden")
    renamed = src.with_suffix(".png")
    src.rename(renamed)
    dst = tmp_path / "out.svg"
    record = convert_one(renamed, dst, "SVG", ConvertOptions())
    assert record.status == "success"
    assert _sha256(dst) == _sha256(renamed)  # content beats the extension


def test_convert_random_bytes_svg_extension_fails_not_copied(tmp_path):
    # Garbage that does not sniff as SVG is not routed to the passthrough;
    # it fails to decode instead of being blindly copied (FR-08).
    rng = random.Random(20261207)
    src = tmp_path / "garbage.svg"
    src.write_bytes(rng.randbytes(256))
    record = convert_one(src, tmp_path / "out.svg", "SVG", ConvertOptions())
    assert record.status == "failed"
    assert not (tmp_path / "out.svg").exists()


# --- batch integration -------------------------------------------------------------


def test_batch_svg_to_svg_default_skipped(make_svg, tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    (in_dir / "a.svg").write_text(
        make_svg(size=(50, 50), name="a").read_text(encoding="utf-8"), encoding="utf-8"
    )
    report = run_batch(in_dir, tmp_path / "out", "svg", ConvertOptions())
    assert report.skipped_count == 1  # ADR-11 same-format guard: skip per file
    assert not (tmp_path / "out" / "a.svg").exists()


def test_batch_svg_to_svg_force_passthrough_bytes(make_svg, tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    src_bytes = make_svg(size=(50, 50), name="a").read_bytes()
    (in_dir / "a.svg").write_bytes(src_bytes)
    report = run_batch(in_dir, tmp_path / "out", "svg", ConvertOptions(force=True))
    assert report.success_count == 1
    assert _sha256(tmp_path / "out" / "a.svg") == hashlib.sha256(src_bytes).hexdigest()


def test_batch_mixed_tree_to_svg_containers(make_mixed_tree, tmp_path):
    tree = make_mixed_tree()
    report = run_batch(tree, tmp_path / "out", "svg", ConvertOptions())
    assert (report.success_count, report.failed_count, report.skipped_count) == (3, 1, 3)
    for rel in ("alpha.svg", "sub/beta.svg", "sub/deep/gamma.svg"):
        assert _embedded_png(tmp_path / "out" / rel).size == (16, 16)


# --- saver delegation ---------------------------------------------------------------


def test_save_image_svg_target_writes_container(make_image, tmp_path):
    dst = tmp_path / "out.svg"
    save_image(load_image(make_image("PNG", size=(10, 6))), dst, "SVG")
    assert _embedded_png(dst).size == (10, 6)


@pytest.mark.parametrize("spelling", ["svg", "SVG"])
def test_save_image_svg_alias_accepted(make_image, spelling, tmp_path):
    dst = tmp_path / "alias.svg"
    save_image(load_image(make_image("PNG")), dst, spelling)
    assert _container_root(dst).tag == f"{{{_SVG_NS}}}svg"


# --- CLI integration (AC-18 / AC-19 end to end) ------------------------------------


def test_cli_png_to_svg_success(make_image, tmp_path):
    src = make_image("PNG", size=(32, 20))
    out_dir = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out_dir), "-f", "svg"]) == 0
    assert _embedded_png(out_dir / "sample_png.svg").size == (32, 20)


def test_cli_transparent_png_to_svg_preserves_alpha(make_transparent_png, tmp_path):
    src = make_transparent_png()
    out_dir = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out_dir), "-f", "svg"]) == 0
    out = _embedded_png(out_dir / "transparent.svg")
    assert out.mode == "RGBA"  # AC-18: transparent PNG keeps its alpha
    assert out.getpixel((0, 8)) == (255, 0, 0, 255)
    assert out.getpixel((15, 8)) == (0, 255, 0, 0)


def test_cli_svg_to_svg_without_force_exits_2(make_svg, tmp_path, capsys):
    src = make_svg(size=(100, 100), name="guard")
    out_dir = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out_dir), "-f", "svg"]) == 2
    assert "--force" in capsys.readouterr().err  # same-format guard (ADR-11)
    assert not (out_dir / "guard.svg").exists()


def test_cli_svg_to_svg_force_output_hash_matches_source(make_svg, tmp_path):
    # AC-19: the --force output is byte-identical to the source file.
    src = make_svg(size=(100, 100), name="ac19")
    out_dir = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out_dir), "-f", "svg", "--force"]) == 0
    assert _sha256(out_dir / "ac19.svg") == _sha256(src)


def test_cli_quality_and_lossless_accepted_for_svg(make_noise_image, tmp_path):
    src = make_noise_image()
    out_dir = tmp_path / "out"
    argv = ["-i", str(src), "-o", str(out_dir), "-f", "svg", "-q", "30", "--lossless"]
    assert main(argv) == 0  # accepted and ignored; the PNG is always lossless
    assert _embedded_png(out_dir / "noise_png.svg").size == (64, 64)


def test_cli_svg_scale_ignored_for_svg_to_svg(make_svg, tmp_path):
    src = make_svg(size=(100, 100), name="scale")
    out_a = tmp_path / "a"
    out_b = tmp_path / "b"
    assert main(["-i", str(src), "-o", str(out_a), "-f", "svg", "--force"]) == 0
    assert main(["-i", str(src), "-o", str(out_b), "-f", "svg", "--force", "--svg-scale", "4"]) == 0
    assert _sha256(out_a / "scale.svg") == _sha256(out_b / "scale.svg")


def test_cli_batch_directory_to_svg(tmp_path, capsys):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    Image.new("RGB", (8, 8), (1, 2, 3)).save(in_dir / "top.png")
    out_dir = tmp_path / "out"
    assert main(["-i", str(in_dir), "-o", str(out_dir), "-f", "svg"]) == 0
    assert _embedded_png(out_dir / "top.svg").size == (8, 8)
    assert "批量完成" in capsys.readouterr().out


def test_cli_help_documents_svg_format(capsys):
    main(["--help"])
    assert "svg" in capsys.readouterr().out
