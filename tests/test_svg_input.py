"""T-020 tests: SVG input via svglib + reportlab (FR-11 / AC-13 / AC-15).

ADR-15: ``rasterize_svg`` renders RGBA with alpha preserved (transparent
canvas background via the rlPyCairo ARGB32 surface); the render size is the
intrinsic size (root width/height) x ``--svg-scale``, and SVGs without
declared intrinsic size render at width 1024 (height from the viewBox
aspect).  Scripts and external resource references are rejected (NFR-04);
every parse/render failure surfaces as DecodeError (FR-08).

Routing: Pillow cannot identify SVG, so ``loader.detect_format`` sniffs the
content ("SVG") and ``convert_one`` falls back to ``rasterize_svg`` when
``load_image`` raises DecodeError -- ``opts.svg_scale`` therefore only ever
reaches SVG input (PRD 4.2: accepted and ignored for everything else).

All samples are inline text written at runtime -- no binaries committed.
"""

from __future__ import annotations

import pytest
from PIL import Image

from imgconv.cli.main import main
from imgconv.core.batch import SUPPORTED_EXTENSIONS, run_batch
from imgconv.core.converter import ConvertOptions, convert_one
from imgconv.core.loader import detect_format
from imgconv.core.svgops import DEFAULT_WIDTH, looks_like_svg, rasterize_svg

#: The two AC-15 undeclared-size shapes render at width 1024 (ADR-15):
#: bare (no size, no viewBox) is square, viewBox-only keeps its aspect.
BARE_SIZE = (DEFAULT_WIDTH, DEFAULT_WIDTH)
VIEWBOX_SIZE = (DEFAULT_WIDTH, DEFAULT_WIDTH // 2)  # viewBox "0 0 200 100"


def _transparent(pixel: tuple[int, ...]) -> bool:
    return len(pixel) == 4 and pixel[3] == 0


# --- detection (ADR-15 content sniff) ------------------------------------------


def test_detect_format_reports_svg(make_svg):
    assert detect_format(make_svg(size=(100, 100))) == "SVG"


def test_detect_format_content_wins_over_extension(make_svg, make_image, tmp_path):
    svg_disguised = tmp_path / "looks_bitmap.svg"
    svg_disguised.write_text(make_svg(size=(50, 50)).read_text(encoding="utf-8"), encoding="utf-8")
    assert detect_format(svg_disguised) == "SVG"
    png_disguised = tmp_path / "looks_svg.png"
    png_disguised.write_bytes(make_image("PNG").read_bytes())
    assert detect_format(png_disguised) == "PNG"  # bitmap markup inside .svg


def test_looks_like_svg_requires_svg_markup(tmp_path):
    plain = tmp_path / "notes.txt"
    plain.write_text("just some notes", encoding="utf-8")
    assert looks_like_svg(plain) is False
    assert detect_format(plain) is None


def test_supported_extensions_include_svg():
    assert SUPPORTED_EXTENSIONS[".svg"] == "SVG"


# --- rasterize_svg unit behaviour (ADR-15 sizing + RGBA) ------------------------


def test_rasterize_svg_declared_size_is_rgba_with_alpha(make_svg):
    img = rasterize_svg(make_svg(size=(100, 50)))
    assert img.mode == "RGBA"
    assert img.size == (100, 50)
    assert img.getpixel((25, 25)) == (0, 0, 255, 255)  # painted half
    assert _transparent(img.getpixel((75, 25)))  # unpainted half stays transparent


def test_rasterize_svg_scales_declared_size(make_svg):
    img = rasterize_svg(make_svg(size=(100, 50)), scale=2.0)
    assert img.size == (200, 100)  # intrinsic size x scale (AC-15 first half)
    assert img.getpixel((50, 50)) == (0, 0, 255, 255)
    assert _transparent(img.getpixel((150, 50)))


def test_undeclared_svg_renders_at_width_1024(make_svg):
    # AC-15 second half: no declared size -> width 1024 (default, no scale).
    bare = rasterize_svg(make_svg(size=None))
    assert bare.size == BARE_SIZE  # square: no viewBox, no aspect info
    viewbox_only = rasterize_svg(make_svg(size=None, viewbox="0 0 200 100"))
    assert viewbox_only.size == VIEWBOX_SIZE  # viewBox aspect preserved


def test_undeclared_svg_width_scales_with_svg_scale(make_svg):
    img = rasterize_svg(make_svg(size=None, viewbox="0 0 200 100"), scale=2.0)
    assert img.size == (VIEWBOX_SIZE[0] * 2, VIEWBOX_SIZE[1] * 2)


def test_percent_size_counts_as_undeclared(make_svg):
    # Root percentage sizes are not intrinsic px (SVG spec) -> 1024 route.
    path = make_svg(
        size=None,
        viewbox="0 0 200 100",
        inner='<rect width="100" height="50" fill="#123456"/>',
    )
    text = path.read_text(encoding="utf-8").replace("<svg ", '<svg width="100%" height="100%" ', 1)
    path.write_text(text, encoding="utf-8")
    assert rasterize_svg(path).size == VIEWBOX_SIZE


# --- AC-15 through the pipeline / CLI -------------------------------------------


def test_cli_svg_scale_2_doubles_output(make_svg, tmp_path):
    src = make_svg(size=(100, 100), name="ac15")
    out = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out), "-f", "png", "--svg-scale", "2"]) == 0
    with Image.open(out / "ac15.png") as result:
        assert result.format == "PNG"
        assert result.size == (200, 200)  # AC-15: 100x100 intrinsic x 2


def test_cli_undeclared_svg_defaults_to_width_1024(make_svg, tmp_path):
    src = make_svg(size=None, name="nosize")
    out = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out), "-f", "png"]) == 0
    with Image.open(out / "nosize.png") as result:
        assert result.size == BARE_SIZE


def test_svg_scale_ignored_for_bitmap_input(make_image, tmp_path):
    src = make_image("PNG")  # 16x16
    out = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out), "-f", "webp", "--svg-scale", "3"]) == 0
    with Image.open(out / f"{src.stem}.webp") as result:
        assert result.size == (16, 16)  # PRD 4.2: accepted but no effect


@pytest.mark.parametrize("bad", ("0", "-2", "abc"))
def test_cli_svg_scale_invalid_values_exit_2(make_svg, tmp_path, bad):
    src = make_svg(size=(10, 10))
    assert main(["-i", str(src), "-o", str(tmp_path / "out"), "-f", "png", "--svg-scale", bad]) == 2


def test_cli_single_svg_conversion_exits_0(make_svg, tmp_path):
    src = make_svg(size=(40, 20), name="single")
    out = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out), "-f", "jpg"]) == 0
    assert (out / "single.jpg").exists()


# --- SVG -> every runnable bitmap target (full 8-combo matrix in T-023) ---------


SVG_TARGET_EXTENSIONS = {
    "BMP": ".bmp",
    "GIF": ".gif",
    "JPEG": ".jpg",
    "PNG": ".png",
    "TIFF": ".tif",
    "WEBP": ".webp",
}


@pytest.mark.parametrize("dst_fmt", sorted(SVG_TARGET_EXTENSIONS))
def test_svg_to_each_bitmap_target(make_svg, dst_fmt, tmp_path):
    src = make_svg(size=(24, 18))
    dst = tmp_path / f"out{SVG_TARGET_EXTENSIONS[dst_fmt]}"
    record = convert_one(src, dst, dst_fmt, ConvertOptions())
    assert record.status == "success"
    with Image.open(dst) as out:
        assert out.format == dst_fmt
        assert out.size == (24, 18)


# --- alpha handling through the shared chains ------------------------------------


def test_svg_alpha_preserved_to_png(make_svg, tmp_path):
    src = make_svg(
        size=(40, 40),
        inner='<rect width="40" height="40" fill="#00FF00" fill-opacity="0.5"/>',
    )
    dst = tmp_path / "out.png"
    assert convert_one(src, dst, "PNG", ConvertOptions()).status == "success"
    with Image.open(dst) as out:
        assert out.mode == "RGBA"
        assert out.getpixel((20, 20)) == (0, 128, 0, 128)  # alpha survives intact


def test_svg_alpha_flattens_onto_white_to_jpg(make_svg, tmp_path):
    src = make_svg(size=(40, 40))  # right half fully transparent
    dst = tmp_path / "out.jpg"
    assert convert_one(src, dst, "JPEG", ConvertOptions()).status == "success"
    with Image.open(dst) as out:
        assert out.mode == "RGB"
        # default white bg (JPEG is lossy -> tolerance)
        assert all(abs(a - b) <= 3 for a, b in zip(out.getpixel((30, 20)), (255, 255, 255)))


def test_svg_inline_data_uri_allowed(make_svg, tmp_path):
    import base64
    import io

    buffer = io.BytesIO()
    Image.new("RGB", (2, 2), (255, 0, 0)).save(buffer, format="PNG")
    uri = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
    src = make_svg(
        size=(20, 20),
        root_attrs=' xmlns:xlink="http://www.w3.org/1999/xlink"',
        inner=(
            f'<image xlink:href="{uri}" width="20" height="20"/>'
            '<rect width="20" height="20" fill="none"/>'
        ),
    )
    dst = tmp_path / "out.png"
    assert convert_one(src, dst, "PNG", ConvertOptions()).status == "success"
    with Image.open(dst) as out:
        assert out.convert("RGB").getpixel((10, 10)) == (255, 0, 0)


# --- NFR-04 red line: scripts and external resources are rejected ----------------


@pytest.mark.parametrize(
    ("inner", "marker"),
    (
        (
            '<script>alert(1)</script><rect width="50" height="50" fill="#000"/>',
            "script",
        ),
        (
            '<image href="http://example.com/x.png" width="10" height="10"/>',
            "external resource",
        ),
        (
            '<image xlink:href="//cdn.example.com/x.png" width="10" height="10"/>',
            "external resource",
        ),
        (
            '<image href="pic.png" width="10" height="10"/>',
            "external resource",
        ),
        (
            '<rect width="10" height="10" fill="url(http://example.com/pat.png)"/>',
            "external resource",
        ),
    ),
)
def test_forbidden_svg_fails_with_reason_fr08(make_svg, inner, marker, tmp_path):
    src = make_svg(size=(100, 100), inner=inner)
    record = convert_one(src, tmp_path / "out.png", "PNG", ConvertOptions())
    assert record.status == "failed"  # FR-08: failed, never a crash
    assert marker in record.reason
    assert "NFR-04" in record.reason


def test_forbidden_svg_fails_in_batch_not_skipped(make_svg, tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    bad = make_svg(size=(50, 50), inner="<script>alert(1)</script>")
    (in_dir / "bad.svg").write_text(bad.read_text(encoding="utf-8"), encoding="utf-8")
    report = run_batch(in_dir, tmp_path / "out", "png", ConvertOptions())
    assert report.failed_count == 1  # failed, never silently skipped (FR-08)
    assert "script" in report.records[0].reason


# --- batch eligibility and error isolation ----------------------------------------


def test_batch_svg_eligible_extension(make_svg, tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    (in_dir / "a.svg").write_text(
        make_svg(size=(16, 16), name="x").read_text(encoding="utf-8"), encoding="utf-8"
    )
    sub = in_dir / "sub"
    sub.mkdir()
    (sub / "b.svg").write_text(
        make_svg(size=(16, 16), name="y").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (in_dir / "notes.txt").write_text("skip me", encoding="utf-8")
    report = run_batch(in_dir, tmp_path / "out", "png", ConvertOptions())
    assert (report.success_count, report.failed_count, report.skipped_count) == (2, 0, 1)
    assert (tmp_path / "out" / "a.png").exists()
    assert (tmp_path / "out" / "sub" / "b.png").exists()  # structure preserved


def test_batch_corrupt_svg_fails_not_skipped(tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    (in_dir / "broken.svg").write_text("<svg><unclosed>garbage", encoding="utf-8")
    report = run_batch(in_dir, tmp_path / "out", "png", ConvertOptions())
    assert report.failed_count == 1
    record = report.records[0]
    assert record.status == "failed"
    assert record.reason
