"""T-025 tests: DPI output control (FR-14 / AC-20..23, ADR-18).

``resolve_src_dpi`` decides the source DPI (--src-dpi > metadata >
platform fallback, fallback reported through ``src_dpi_default``) and
``resample_to_dpi`` is the final LANCZOS interpolation (target pixels =
source x target/source, width/height rounded independently).  DPI
metadata rides the save params of PNG/JPEG/WEBP/TIFF, the PDF page
``resolution`` (physical size = pixels / DPI) and the SVG container's
embedded PNG; BMP/GIF only resample pixels (AC-22).  ``--dpi`` also lifts
the same-format default skip (ADR-11 v1.5 exception, AC-23).

Platform fallback (AC-21): the test branches on ``sys.platform`` exactly
the way :data:`imgconv.core.dpiops.PLATFORM_DEFAULT_DPI` does, so the
suite runs green on the whole CI matrix (Windows/Linux 96, macOS 72) --
the platform difference is the intentional ADR-18 design, not a bug.
All samples are generated at runtime; no binaries are committed.
"""

from __future__ import annotations

import base64
import io
import json
import re
import sys
from pathlib import Path

from PIL import Image

from imgconv.cli.main import main
from imgconv.core.batch import run_batch
from imgconv.core.converter import ConvertOptions
from imgconv.core.dpiops import (
    MAX_METADATA_DPI,
    PLATFORM_DEFAULT_DPI,
    resample_to_dpi,
    resolve_src_dpi,
)

_SVG_NS = "http://www.w3.org/2000/svg"
_DATA_URI_PREFIX = "data:image/png;base64,"


def _platform_default() -> int:
    """The expected platform fallback DPI, branching like ADR-18 does."""
    return 72 if sys.platform == "darwin" else 96


def _read_dpi(path: Path) -> float | None:
    """First DPI component of the file at *path* (None without metadata)."""
    with Image.open(path) as img:
        raw = img.info.get("dpi")
    if raw is None:
        return None
    value = raw[0] if isinstance(raw, (tuple, list)) else raw
    return float(value)


def _mediaboxes(data: bytes) -> list[tuple[float, float]]:
    """All ``/MediaBox`` widths/heights in the PDF, in file order."""
    found = re.findall(rb"/MediaBox\s*\[\s*[\d.]+\s+[\d.]+\s+([\d.]+)\s+([\d.]+)\s*\]", data)
    return [(float(width), float(height)) for width, height in found]


def _embedded_png(path: Path) -> Image.Image:
    """Extract and open the base64 PNG embedded in an SVG container."""
    from lxml import etree

    image_el = etree.parse(str(path)).getroot().find(f"{{{_SVG_NS}}}image")
    assert image_el is not None
    href = image_el.get("href")
    assert href is not None and href.startswith(_DATA_URI_PREFIX)
    out = Image.open(io.BytesIO(base64.b64decode(href[len(_DATA_URI_PREFIX) :])))
    out.load()
    return out


# --- resolve_src_dpi: the three-level judgement (ADR-18, AC-21) --------------------


def test_resolve_src_dpi_override_beats_metadata():
    img = Image.new("RGB", (10, 10))
    img.info["dpi"] = (300.0, 300.0)
    assert resolve_src_dpi(img, 600) == (600, False)


def test_resolve_src_dpi_metadata_beats_platform_default():
    img = Image.new("RGB", (10, 10))
    img.info["dpi"] = (300.0, 300.0)
    assert resolve_src_dpi(img, None) == (300, False)  # not is_default


def test_resolve_src_dpi_platform_fallback_branches_on_sys_platform():
    img = Image.new("RGB", (10, 10))  # metadata-less
    expected = _platform_default()
    assert resolve_src_dpi(img, None) == (expected, True)
    assert PLATFORM_DEFAULT_DPI == expected


def test_resolve_src_dpi_metadata_range_guard():
    img = Image.new("RGB", (10, 10))
    for value, accepted in ((0, False), (-1, False), (2401, False), (65535, False)):
        img.info["dpi"] = (value, value)
        assert resolve_src_dpi(img, None) == (_platform_default(), True), value
    img.info["dpi"] = (MAX_METADATA_DPI, MAX_METADATA_DPI)  # boundary inclusive
    assert resolve_src_dpi(img, None) == (2400, False)
    img.info["dpi"] = 144  # bare scalar, some formats report it that way
    assert resolve_src_dpi(img, None) == (144, False)
    img.info["dpi"] = ("junk", None)  # unusable metadata == absent metadata
    assert resolve_src_dpi(img, None) == (_platform_default(), True)


# --- resample_to_dpi: pixel math (AC-20/21) ----------------------------------------


def test_resample_to_dpi_pixel_math_doubles():
    img = Image.new("RGB", (1200, 900))
    out = resample_to_dpi(img, 300, 600)
    assert out.size == (2400, 1800)


def test_resample_to_dpi_rounds_width_and_height_independently():
    out = resample_to_dpi(Image.new("RGB", (100, 61)), 96, 72)
    assert out.size == (75, 46)  # 61*72/96 = 45.75 -> 46, independently


def test_resample_to_dpi_ratio_one_returns_same_object():
    img = Image.new("RGB", (50, 50))
    assert resample_to_dpi(img, 300, 300) is img


def test_resample_to_dpi_degenerate_dimension_clamps_to_one():
    assert resample_to_dpi(Image.new("RGB", (2, 2)), 2400, 150).size == (1, 1)


def test_resample_to_dpi_keeps_mode_and_metadata():
    img = Image.new("RGBA", (100, 100), (10, 20, 30, 128))
    img.info["custom"] = "marker"
    img.filename = "somewhere.png"
    out = resample_to_dpi(img, 96, 192)
    assert out.mode == "RGBA"
    assert out.info["custom"] == "marker"
    assert out.filename == "somewhere.png"


# --- CLI integration: AC-20 / AC-21 ------------------------------------------------


def test_cli_dpi_downscale_print_size_constant_ac20(make_dpi_image, tmp_path):
    # AC-20: 3000x2400 @300 --dpi 150 -> 1500x1200, DPI=150, 10x8 in unchanged.
    src = make_dpi_image("PNG", size=(3000, 2400), dpi=(300.0, 300.0))
    out = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out), "-f", "png", "--dpi", "150"]) == 0
    dst = out / (src.stem + ".png")
    with Image.open(dst) as result:
        assert result.size == (1500, 1200)  # pixels halve
        dpi = result.info["dpi"][0]
    assert round(dpi) == 150  # PNG pHYs round-trips as ~150.01
    print_w, print_h = 1500 / dpi, 1200 / dpi  # inches
    assert abs(print_w - 10.0) < 0.05 and abs(print_h - 8.0) < 0.05


def test_cli_src_dpi_override_ac21(make_image, tmp_path):
    # AC-21: no metadata 1200x900 --src-dpi 300 --dpi 600 -> 2400x1800 DPI=600.
    src = make_image("PNG", size=(1200, 900))
    out = tmp_path / "out"
    assert (
        main(["-i", str(src), "-o", str(out), "-f", "png", "--src-dpi", "300", "--dpi", "600"]) == 0
    )
    with Image.open(out / (src.stem + ".png")) as result:
        assert result.size == (2400, 1800)
        assert round(result.info["dpi"][0]) == 600


def test_cli_platform_fallback_reported_ac21(make_image, tmp_path):
    # AC-21: no metadata 2880x2160, only --dpi 144 -> fallback 96 (Win/Linux)
    # gives 4320x3240, macOS fallback 72 gives 5760x4320; the assumed value
    # is reported as src_dpi_default, never silently baked in.
    src = make_image("PNG", size=(2880, 2160))
    out = tmp_path / "out"
    report_path = tmp_path / "report.json"
    assert (
        main(
            [
                "-i",
                str(src),
                "-o",
                str(out),
                "-f",
                "png",
                "--dpi",
                "144",
                "--report",
                str(report_path),
            ]
        )
        == 0
    )
    fallback = _platform_default()
    with Image.open(out / (src.stem + ".png")) as result:
        scale = 144 / fallback
        assert result.size == (round(2880 * scale), round(2160 * scale))
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["records"][0]["src_dpi_default"] == fallback


def test_cli_metadata_dpi_beats_platform_fallback_ac21(make_dpi_image, tmp_path):
    # AC-21: metadata 72 wins over the fallback; 720x540 --dpi 300 -> x25/6.
    src = make_dpi_image("PNG", size=(720, 540), dpi=(72.0, 72.0))
    out = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out), "-f", "png", "--dpi", "300"]) == 0
    with Image.open(out / (src.stem + ".png")) as result:
        assert result.size == (3000, 2250)
        assert round(result.info["dpi"][0]) == 300


def test_no_metadata_fallback_marks_record(make_image, tmp_path):
    # run_batch view of the fallback marker: the core record carries it too.
    src = make_image("PNG", size=(96, 96))
    report = run_batch(src, tmp_path / "out", "png", ConvertOptions(dpi=144))
    record = report.records[0]
    assert record.status == "success"
    assert record.src_dpi_default == _platform_default()


def test_metadata_source_leaves_marker_none(make_dpi_image, tmp_path):
    report = run_batch(
        make_dpi_image("PNG", size=(96, 96), dpi=(96.0, 96.0)),
        tmp_path / "out",
        "png",
        ConvertOptions(dpi=144),
    )
    assert report.records[0].src_dpi_default is None


# --- AC-22: BMP / GIF carry no DPI field, pixel resample is not a failure ----------


def test_cli_dpi_bmp_resamples_pixels_ac22(make_image, tmp_path):
    src = make_image("PNG", size=(300, 200))
    out = tmp_path / "out"
    assert (
        main(["-i", str(src), "-o", str(out), "-f", "bmp", "--src-dpi", "96", "--dpi", "300"]) == 0
    )
    with Image.open(out / (src.stem + ".bmp")) as result:
        assert result.size == (938, 625)  # 300*300/96=937.5 -> 938; 200*3.125=625


def test_cli_dpi_gif_resamples_pixels_ac22(make_image, tmp_path):
    src = make_image("PNG", size=(300, 200))
    out = tmp_path / "out"
    assert (
        main(["-i", str(src), "-o", str(out), "-f", "gif", "--src-dpi", "96", "--dpi", "300"]) == 0
    )
    with Image.open(out / (src.stem + ".gif")) as result:
        assert result.size == (938, 625)  # success, no DPI field, not a failure
        assert result.info.get("dpi") is None


# --- AC-23: --dpi lifts the same-format default skip -------------------------------


def test_cli_same_format_with_dpi_is_not_rejected_ac23(make_dpi_image, tmp_path):
    # Single-file flow: PNG->PNG without --force would exit 2; --dpi opens
    # the gate (ADR-11 v1.5 exception).
    src = make_dpi_image("PNG", size=(200, 200), dpi=(300.0, 300.0))
    out = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out), "-f", "png", "--dpi", "200"]) == 0
    with Image.open(out / (src.stem + ".png")) as result:
        assert result.size == (133, 133)  # 200*200/300
        assert round(result.info["dpi"][0]) == 200


def test_batch_same_format_with_dpi_is_not_skipped_ac23(make_dpi_image, tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    src = make_dpi_image("PNG", size=(120, 90), dpi=(300.0, 300.0))
    (in_dir / "photo.png").write_bytes(src.read_bytes())
    report = run_batch(in_dir, tmp_path / "out", "png", ConvertOptions(dpi=200))
    assert report.records[0].status == "success"  # not "skipped"
    assert report.skipped_count == 0
    with Image.open(tmp_path / "out" / "photo.png") as result:
        assert round(result.info["dpi"][0]) == 200


def test_batch_same_format_without_dpi_still_skipped(make_image, tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    (in_dir / "photo.png").write_bytes(make_image("PNG", size=(64, 64)).read_bytes())
    report = run_batch(in_dir, tmp_path / "out", "png", ConvertOptions())
    assert report.records[0].status == "skipped"  # exception is --dpi-scoped


# --- parameter validation: exit 2 (PRD 4.2 domain 1..2400) -------------------------


def test_cli_dpi_out_of_range_is_param_error(make_image, tmp_path):
    src = make_image("PNG", size=(64, 64))
    for bad in ("0", "-5", "2401", "3000", "abc", "2.5"):
        assert (
            main(["-i", str(src), "-o", str(tmp_path / "out"), "-f", "png", "--dpi", bad]) == 2
        ), bad
        assert (
            main(["-i", str(src), "-o", str(tmp_path / "out"), "-f", "png", "--src-dpi", bad]) == 2
        ), bad


def test_cli_dpi_domain_boundaries_accepted(make_image, tmp_path):
    src = make_image("PNG", size=(64, 64))
    for ok in ("1", "2400"):
        assert (
            main(
                [
                    "-i",
                    str(src),
                    "-o",
                    str(tmp_path / f"out_{ok}"),
                    "-f",
                    "png",
                    "--dpi",
                    ok,
                    "--force",
                ]
            )
            == 0
        ), ok


# --- metadata write matrix: JPEG/TIFF exact, WEBP pixel-only (AC-20) ---------------


def test_cli_dpi_jpeg_metadata_ac20(make_dpi_image, tmp_path):
    src = make_dpi_image("PNG", size=(192, 144), dpi=(96.0, 96.0))
    out = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out), "-f", "jpg", "--dpi", "150"]) == 0
    with Image.open(out / (src.stem + ".jpg")) as result:
        assert result.size == (300, 225)
        assert tuple(result.info["dpi"]) == (150, 150)  # JPEG stores exact ints


def test_cli_dpi_tiff_metadata_ac20(make_dpi_image, tmp_path):
    src = make_dpi_image("PNG", size=(192, 144), dpi=(96.0, 96.0))
    out = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out), "-f", "tiff", "--dpi", "150"]) == 0
    with Image.open(out / (src.stem + ".tiff")) as result:
        assert result.size == (300, 225)
        assert tuple(result.info["dpi"]) == (150.0, 150.0)


def test_cli_dpi_webp_resamples_pixels_ac20(make_dpi_image, tmp_path):
    # WEBP container carries no DPI field in Pillow: pixel resample only,
    # same contract as BMP/GIF (reported as a delivery note, not a failure).
    src = make_dpi_image("PNG", size=(192, 144), dpi=(96.0, 96.0))
    out = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out), "-f", "webp", "--dpi", "150"]) == 0
    with Image.open(out / (src.stem + ".webp")) as result:
        assert result.size == (300, 225)


# --- PDF page physical size = pixels / DPI (AC-20) ---------------------------------


def test_cli_dpi_pdf_page_physical_size_ac20(make_dpi_image, tmp_path):
    src = make_dpi_image("PNG", size=(2400, 1800), dpi=(300.0, 300.0))
    out = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out), "-f", "pdf", "--dpi", "150"]) == 0
    data = (out / (src.stem + ".pdf")).read_bytes()
    # pixels resample to 1200x900 first, then MediaBox in points:
    # 1200/150*72 = 576, 900/150*72 = 432 -> the 8x6 inch print size held.
    assert _mediaboxes(data) == [(576.0, 432.0)]


def test_cli_pdf_without_dpi_keeps_default_resolution(make_image, tmp_path):
    src = make_image("PNG", size=(2400, 1800))
    out = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out), "-f", "pdf"]) == 0
    data = (out / (src.stem + ".pdf")).read_bytes()
    assert _mediaboxes(data) == [(2400.0, 1800.0)]  # 72 dpi default: px == pt


def test_pdf_merge_pages_sized_by_own_pixels_ac20(tmp_path):
    # --pdf-merge: each page's physical size = own pixels / target DPI.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    Image.new("RGB", (960, 720), (1, 2, 3)).save(in_dir / "a.png", format="PNG", dpi=(96.0, 96.0))
    Image.new("RGB", (480, 240), (4, 5, 6)).save(in_dir / "b.png", format="PNG", dpi=(96.0, 96.0))
    out = tmp_path / "out"
    report_path = tmp_path / "report.json"
    assert (
        main(
            [
                "-i",
                str(in_dir),
                "-o",
                str(out),
                "-f",
                "pdf",
                "--pdf-merge",
                "--dpi",
                "144",
                "--report",
                str(report_path),
            ]
        )
        == 0
    )
    # a: 960*1.5=1440x1080 px -> 1440/144*72=720, 1080/144*72=540 points
    # b: 480*1.5=720x360 px -> 360, 180 points.  Appends leave orphaned
    # objects, so assert on the LAST two MediaBoxes.
    assert _mediaboxes((out / "in.pdf").read_bytes())[-2:] == [
        (720.0, 540.0),
        (360.0, 180.0),
    ]
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["records"][0]["src_dpi_default"] is None  # metadata won


def test_pdf_merge_platform_fallback_reported_ac21(make_image, tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    (in_dir / "a.png").write_bytes(make_image("PNG", size=(96, 96)).read_bytes())
    (in_dir / "b.png").write_bytes(make_image("PNG", size=(96, 96)).read_bytes())
    report_path = tmp_path / "report.json"
    assert (
        main(
            [
                "-i",
                str(in_dir),
                "-o",
                str(tmp_path / "out"),
                "-f",
                "pdf",
                "--pdf-merge",
                "--dpi",
                "144",
                "--report",
                str(report_path),
            ]
        )
        == 0
    )
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert all(rec["src_dpi_default"] == _platform_default() for rec in payload["records"])


# --- SVG output: DPI rides the embedded PNG (AC-20) --------------------------------


def test_cli_dpi_svg_output_embeds_dpi_png_ac20(make_image, tmp_path):
    src = make_image("PNG", size=(100, 80))
    out = tmp_path / "out"
    assert (
        main(["-i", str(src), "-o", str(out), "-f", "svg", "--src-dpi", "96", "--dpi", "300"]) == 0
    )
    with _embedded_png(out / (src.stem + ".svg")) as embedded:
        assert embedded.size == (312, 250)  # round(312.5) bankers to 312; 80*3.125=250
        dpi = embedded.info.get("dpi")
        assert dpi is not None and round(dpi[0]) == 300


def test_cli_svg_output_without_dpi_has_no_metadata(make_image, tmp_path):
    src = make_image("PNG", size=(64, 48))
    out = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out), "-f", "svg"]) == 0
    with _embedded_png(out / (src.stem + ".svg")) as embedded:
        assert embedded.info.get("dpi") is None


# --- SVG input: metadata-less -> platform fallback (AC-21) -------------------------


def test_cli_dpi_svg_input_uses_platform_fallback_ac21(make_svg, tmp_path):
    # SVG rasterization yields no DPI metadata: the fallback applies and is
    # reported (never silently baked in).
    src = make_svg(size=(384, 288))
    out = tmp_path / "out"
    report_path = tmp_path / "report.json"
    assert (
        main(
            [
                "-i",
                str(src),
                "-o",
                str(out),
                "-f",
                "png",
                "--dpi",
                "144",
                "--report",
                str(report_path),
            ]
        )
        == 0
    )
    fallback = _platform_default()
    scale = 144 / fallback
    with Image.open(out / (src.stem + ".png")) as result:
        assert result.size == (round(384 * scale), round(288 * scale))
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["records"][0]["src_dpi_default"] == fallback


def test_svg_to_svg_passthrough_ignores_dpi(make_svg, tmp_path):
    # SVG byte passthrough (T-020): --dpi accepted and ignored, like every
    # other pixel parameter.
    src = make_svg(size=(64, 64))
    out_a = tmp_path / "a"
    out_b = tmp_path / "b"
    assert main(["-i", str(src), "-o", str(out_a), "-f", "svg", "--force"]) == 0
    assert main(["-i", str(src), "-o", str(out_b), "-f", "svg", "--force", "--dpi", "300"]) == 0
    assert (out_a / (src.stem + ".svg")).read_bytes() == (out_b / (src.stem + ".svg")).read_bytes()


# --- --frames all: resample applies per frame (AC-20) ------------------------------


def test_cli_dpi_frames_all_resamples_each_frame(make_animated_gif, tmp_path):
    src = make_animated_gif(frames=3, size=(200, 160))
    out = tmp_path / "out"
    assert (
        main(
            [
                "-i",
                str(src),
                "-o",
                str(out),
                "-f",
                "png",
                "--frames",
                "all",
                "--src-dpi",
                "100",
                "--dpi",
                "200",
            ]
        )
        == 0
    )
    for index in (1, 2, 3):
        with Image.open(out / f"{src.stem}_frame{index:03d}.png") as frame:
            assert frame.size == (400, 320)


def test_cli_dpi_gif_to_gif_resamples_frames(make_animated_gif, tmp_path):
    # GIF has no DPI field (AC-22) but keeps every frame, resampled.
    src = make_animated_gif(frames=4, size=(192, 144))
    out = tmp_path / "out"
    assert (
        main(["-i", str(src), "-o", str(out), "-f", "gif", "--src-dpi", "96", "--dpi", "200"]) == 0
    )
    with Image.open(out / (src.stem + ".gif")) as result:
        assert result.n_frames == 4
        assert result.size == (400, 300)
        assert result.info.get("dpi") is None


def test_cli_dpi_alpha_survives_resample(make_transparent_png, tmp_path):
    # Alpha channel rides the LANCZOS resample; background flattening only
    # happens for flatten targets (JPEG/BMP/PDF), not PNG.
    src = make_transparent_png(size=(100, 100))
    out = tmp_path / "out"
    assert (
        main(["-i", str(src), "-o", str(out), "-f", "png", "--src-dpi", "96", "--dpi", "192"]) == 0
    )
    with Image.open(out / (src.stem + ".png")) as result:
        assert result.mode == "RGBA"
        assert result.size == (200, 200)
        assert result.getchannel("A").getextrema()[0] == 0  # transparent pixel kept
