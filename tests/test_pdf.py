"""T-021 tests: PDF output and --pdf-merge (FR-12 / AC-13 / AC-16 / AC-17).

Pillow's PDF plugin is write-only, so outputs are verified structurally
instead of ``Image.open``: the live page tree's ``/Count`` gives the page
count (the LAST one in the file -- ``--pdf-merge`` appends rewrite the
document, leaving orphaned older page objects behind), and the last *N*
embedded DCT streams (Pillow encodes RGB pages as JPEG) decode back into
Pillow images for pixel-level assertions.  DCT is lossy; solid colours
stay within a few code values at Pillow's internal DCT quality (probed:
solid regions drift <= 6 on mixed-colour canvases), so assertions use a +-12 tolerance.

ADR-17 sizing: one PDF point equals one pixel at 72 dpi, so the decoded
page image size equals the source image size.  AC-17's page order is
asserted through distinct per-file page sizes (order visible in sizes and
colours).  All samples are generated at runtime, no binaries committed.
"""

from __future__ import annotations

import io
import json
import re
from pathlib import Path

import pytest
from PIL import Image

from imgconv.cli.main import main
from imgconv.core.batch import run_batch
from imgconv.core.converter import ConvertOptions, convert_one
from imgconv.core.errors import EncodeError, FileSystemError, ParamError
from imgconv.core.pdfops import merge_pdf, save_pdf

SIX_FORMATS = ("BMP", "GIF", "JPEG", "PNG", "TIFF", "WEBP")

_TOLERANCE = 12


def _pdf_bytes(path: Path) -> bytes:
    return Path(path).read_bytes()


def _page_count(data: bytes) -> int:
    """Live page-tree count: the last ``/Count`` written in the document."""
    counts = re.findall(rb"/Count\s+(\d+)", data)
    assert counts
    return int(counts[-1])


def _page_images(data: bytes, count: int) -> list[Image.Image]:
    """Decode the *count* live page images (the last embedded DCT streams)."""
    streams = re.findall(rb"\xff\xd8.*?\xff\xd9", data, re.DOTALL)
    assert len(streams) >= count, "not enough embedded page images"
    return [Image.open(io.BytesIO(stream)) for stream in streams[-count:]]


def _assert_pixel(pixel: tuple[int, ...], expected: tuple[int, int, int]) -> None:
    assert len(pixel) >= 3
    assert all(abs(a - b) <= _TOLERANCE for a, b in zip(pixel[:3], expected)), (pixel, expected)


def _make_colored(
    tmp_path: Path, name: str, size: tuple[int, int], color: tuple[int, int, int], fmt: str
) -> Path:
    path = tmp_path / name
    Image.new("RGB", size, color).save(path, format=fmt)
    return path


# --- save_pdf unit behaviour (ADR-17 / AC-16) -------------------------------------


def test_save_pdf_writes_single_page_document(tmp_path):
    dst = save_pdf(Image.new("RGB", (40, 20), (12, 34, 56)), tmp_path / "out.pdf")
    assert dst == tmp_path / "out.pdf"
    data = _pdf_bytes(dst)
    assert data.startswith(b"%PDF-")  # AC-16: valid PDF document
    assert _page_count(data) == 1
    page = _page_images(data, 1)[0]
    assert page.size == (40, 20)  # ADR-17: page = image pixels at 72 dpi
    _assert_pixel(page.getpixel((10, 10)), (12, 34, 56))


def test_save_pdf_flattens_transparency_onto_white(make_transparent_png, tmp_path):
    # AC-16: alpha PNG -> PDF has no transparency, background is default white.
    from imgconv.core.loader import load_image

    img = load_image(make_transparent_png(opaque_color=(255, 0, 0)))
    dst = save_pdf(img, tmp_path / "out.pdf")
    data = _pdf_bytes(dst)
    assert b"/SMask" not in data  # no alpha soft mask in the document
    page = _page_images(data, 1)[0]
    _assert_pixel(page.getpixel((4, 8)), (255, 0, 0))  # opaque half survives
    _assert_pixel(page.getpixel((12, 8)), (255, 255, 255))  # transparent -> white


def test_save_pdf_p_mode_transparency_is_an_alpha_source(make_transparent_gif, tmp_path):
    # P + transparency index must flatten (FR-03), not lose alpha to P->RGB.
    from imgconv.core.loader import load_image

    img = load_image(make_transparent_gif())
    data = _pdf_bytes(save_pdf(img, tmp_path / "out.pdf"))
    page = _page_images(data, 1)[0]
    _assert_pixel(page.getpixel((4, 8)), (255, 0, 0))  # opaque left half
    _assert_pixel(page.getpixel((12, 8)), (255, 255, 255))  # transparent -> white


def test_save_pdf_creates_missing_parent_directories(tmp_path):
    dst = tmp_path / "deep" / "nested" / "out.pdf"
    save_pdf(Image.new("RGB", (4, 4)), dst)
    assert dst.exists()


def test_save_pdf_drops_icc_profile(make_icc_image, tmp_path):
    from imgconv.core.loader import load_image

    img = load_image(make_icc_image())
    data = _pdf_bytes(save_pdf(img, tmp_path / "out.pdf"))
    assert b"ICC" not in data  # ADR-17: PDF is not an ICC passthrough target


def test_save_pdf_grayscale_page_round_trips(tmp_path):
    data = _pdf_bytes(save_pdf(Image.new("L", (6, 6), 77), tmp_path / "gray.pdf"))
    assert _page_count(data) == 1
    page = _page_images(data, 1)[0]
    assert page.size == (6, 6)


# --- merge_pdf unit behaviour (AC-17 core, NFR-02) --------------------------------


def _three_pages() -> list[Image.Image]:
    return [
        Image.new("RGB", (11, 5), (255, 0, 0)),
        Image.new("RGB", (7, 9), (0, 255, 0)),
        Image.new("RGB", (13, 3), (0, 0, 255)),
    ]


def test_merge_pdf_pages_follow_iteration_order(tmp_path):
    dst = merge_pdf(_three_pages(), tmp_path / "merged.pdf")
    data = _pdf_bytes(dst)
    assert _page_count(data) == 3
    pages = _page_images(data, 3)
    assert [page.size for page in pages] == [(11, 5), (7, 9), (13, 3)]  # AC-17: order
    for page, color in zip(pages, [(255, 0, 0), (0, 255, 0), (0, 0, 255)]):
        _assert_pixel(page.getpixel((1, 1)), color)


def test_merge_pdf_accepts_a_lazy_generator(tmp_path):
    # NFR-02: the iterable may be a generator, consumed page by page.
    consumed: list[int] = []

    def generate():
        for index, page in enumerate(_three_pages()):
            consumed.append(index)
            yield page

    merge_pdf(generate(), tmp_path / "merged.pdf")
    assert consumed == [0, 1, 2]  # every page consumed exactly once, in order
    assert _page_count(_pdf_bytes(tmp_path / "merged.pdf")) == 3


def test_merge_pdf_empty_iterable_raises_param_error(tmp_path):
    with pytest.raises(ParamError) as excinfo:
        merge_pdf([], tmp_path / "merged.pdf")
    assert "at least one image" in str(excinfo.value)


def test_merge_pdf_flattens_alpha_pages(tmp_path):
    pages = [Image.new("RGBA", (8, 8), (255, 0, 0, 255)), Image.new("RGBA", (6, 6), (0, 255, 0, 0))]
    data = _pdf_bytes(merge_pdf(pages, tmp_path / "merged.pdf"))
    assert b"/SMask" not in data  # AC-16: no transparency in the document
    decoded = _page_images(data, 2)
    _assert_pixel(decoded[0].getpixel((1, 1)), (255, 0, 0))
    _assert_pixel(decoded[1].getpixel((1, 1)), (255, 255, 255))  # alpha 0 -> white


# --- convert_one / pipeline (AC-13 subset, AC-16) ---------------------------------


@pytest.mark.parametrize("fmt", SIX_FORMATS)
def test_convert_one_each_format_to_pdf(make_image, fmt, tmp_path):
    src = make_image(fmt)
    dst = tmp_path / "out.pdf"
    record = convert_one(src, dst, "PDF", ConvertOptions())
    assert record.status == "success", record.reason
    data = _pdf_bytes(dst)
    assert data.startswith(b"%PDF-")
    assert _page_count(data) == 1
    assert _page_images(data, 1)[0].size == (16, 16)  # page = pixel size


def test_convert_one_heic_to_pdf(make_heic_image, tmp_path):
    record = convert_one(make_heic_image(), tmp_path / "out.pdf", "PDF", ConvertOptions())
    assert record.status == "success", record.reason
    data = _pdf_bytes(tmp_path / "out.pdf")
    assert _page_count(data) == 1
    _assert_pixel(_page_images(data, 1)[0].getpixel((8, 8)), (12, 34, 56))


def test_convert_one_svg_to_pdf(make_svg, tmp_path):
    record = convert_one(make_svg(size=(30, 20)), tmp_path / "out.pdf", "PDF", ConvertOptions())
    assert record.status == "success", record.reason
    assert _page_images(_pdf_bytes(tmp_path / "out.pdf"), 1)[0].size == (30, 20)


def test_convert_one_pdf_honours_custom_background(make_transparent_png, tmp_path):
    opts = ConvertOptions(bg=(0, 0, 255))
    record = convert_one(make_transparent_png(), tmp_path / "out.pdf", "PDF", opts)
    assert record.status == "success", record.reason
    page = _page_images(_pdf_bytes(tmp_path / "out.pdf"), 1)[0]
    _assert_pixel(page.getpixel((12, 8)), (0, 0, 255))  # --bg reaches the page


def test_convert_one_animated_gif_pdf_takes_first_frame(make_animated_gif, tmp_path):
    record = convert_one(make_animated_gif(frames=4), tmp_path / "out.pdf", "PDF", ConvertOptions())
    assert record.status == "success", record.reason
    data = _pdf_bytes(tmp_path / "out.pdf")
    assert _page_count(data) == 1  # default --frames first: one page


def test_convert_one_frames_all_exports_pdf_frames(make_animated_gif, tmp_path):
    opts = ConvertOptions(frames="all")
    record = convert_one(make_animated_gif(frames=3), tmp_path / "out.pdf", "PDF", opts)
    assert record.status == "success", record.reason
    for index in (1, 2, 3):
        frame_pdf = tmp_path / f"out_frame{index:03d}.pdf"
        assert frame_pdf.exists()
        assert _page_count(_pdf_bytes(frame_pdf)) == 1


def test_convert_one_pdf_drops_icc_profile(make_icc_image, tmp_path):
    record = convert_one(make_icc_image(), tmp_path / "out.pdf", "PDF", ConvertOptions())
    assert record.status == "success", record.reason
    assert b"ICC" not in _pdf_bytes(tmp_path / "out.pdf")


# --- run_batch --pdf-merge flow (AC-17, FR-08 isolation) --------------------------


def _merge_dir(tmp_path: Path) -> Path:
    in_dir = tmp_path / "photos"
    in_dir.mkdir()
    _make_colored(in_dir, "01.png", (10, 6), (255, 0, 0), "PNG")
    _make_colored(in_dir, "02.jpg", (7, 7), (0, 255, 0), "JPEG")
    _make_colored(in_dir, "03.bmp", (5, 9), (0, 0, 255), "BMP")
    return in_dir


def test_run_batch_pdf_merge_single_document(tmp_path):
    in_dir = _merge_dir(tmp_path)
    out_dir = tmp_path / "out"
    report = run_batch(in_dir, out_dir, "pdf", ConvertOptions(pdf_merge=True))
    merged = out_dir / "photos.pdf"
    assert report.pdf_merge == (merged, 3)
    assert (report.success_count, report.failed_count, report.skipped_count) == (3, 0, 0)
    assert list(out_dir.iterdir()) == [merged]  # single output, no per-file PDFs
    data = _pdf_bytes(merged)
    assert _page_count(data) == 3  # AC-17: three pages
    pages = _page_images(data, 3)
    assert [page.size for page in pages] == [(10, 6), (7, 7), (5, 9)]  # filename order
    for page, color in zip(pages, [(255, 0, 0), (0, 255, 0), (0, 0, 255)]):
        _assert_pixel(page.getpixel((1, 1)), color)
    for record in report.records:  # records point at the merged document
        assert record.status == "success"
        assert record.dst == merged
        assert record.out_size == merged.stat().st_size


def test_run_batch_pdf_merge_excludes_failed_files(tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    _make_colored(in_dir, "a.png", (6, 6), (255, 0, 0), "PNG")
    _make_colored(in_dir, "b.png", (5, 5), (0, 0, 255), "PNG")
    (in_dir / "broken.jpg").write_bytes(b"\x00" * 64)
    report = run_batch(in_dir, tmp_path / "out", "pdf", ConvertOptions(pdf_merge=True))
    assert (report.success_count, report.failed_count) == (2, 1)  # FR-08: isolated
    failed = [r for r in report.records if r.status == "failed"]
    assert len(failed) == 1 and "broken" in str(failed[0].src)
    assert report.pdf_merge == (tmp_path / "out" / "in.pdf", 2)  # only successes merge
    assert _page_count(_pdf_bytes(tmp_path / "out" / "in.pdf")) == 2


def test_run_batch_pdf_merge_skips_non_images(tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    _make_colored(in_dir, "a.png", (6, 6), (255, 0, 0), "PNG")
    (in_dir / "notes.txt").write_text("skip me", encoding="utf-8")
    report = run_batch(in_dir, tmp_path / "out", "pdf", ConvertOptions(pdf_merge=True))
    assert (report.success_count, report.skipped_count) == (1, 1)
    assert report.pdf_merge[1] == 1


def test_run_batch_pdf_merge_all_failed_writes_nothing(tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    (in_dir / "broken.jpg").write_bytes(b"\x00" * 64)
    report = run_batch(in_dir, tmp_path / "out", "pdf", ConvertOptions(pdf_merge=True))
    assert report.failed_count == 1
    assert report.pdf_merge is None  # nothing to merge -> no deliverable
    assert not (tmp_path / "out").exists() or not any((tmp_path / "out").iterdir())


def test_run_batch_pdf_merge_requires_pdf_target(tmp_path):
    in_dir = _merge_dir(tmp_path)
    with pytest.raises(ParamError) as excinfo:  # core-level guard (CLI exits 2)
        run_batch(in_dir, tmp_path / "out", "png", ConvertOptions(pdf_merge=True))
    assert "pdf" in str(excinfo.value)


def test_run_batch_pdf_merge_frames_all_expands_frames(tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    images = [Image.new("RGB", (16, 16), ((idx * 60) % 256, 80, 120)) for idx in range(3)]
    images[0].save(in_dir / "a.gif", format="GIF", save_all=True, append_images=images[1:])
    _make_colored(in_dir, "b.png", (9, 4), (255, 255, 0), "PNG")
    report = run_batch(
        in_dir, tmp_path / "out", "pdf", ConvertOptions(pdf_merge=True, frames="all")
    )
    assert report.pdf_merge[1] == 4  # 3 gif frames + 1 png, in filename order
    pages = _page_images(_pdf_bytes(tmp_path / "out" / "in.pdf"), 4)
    assert [page.size for page in pages] == [(16, 16), (16, 16), (16, 16), (9, 4)]


def test_run_batch_pdf_merge_conflict_suffix(tmp_path):
    in_dir = _merge_dir(tmp_path)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    (out_dir / "photos.pdf").write_bytes(b"existing")
    report = run_batch(in_dir, out_dir, "pdf", ConvertOptions(pdf_merge=True))
    assert report.pdf_merge[0] == out_dir / "photos_1.pdf"  # T-010 disambiguation
    assert _page_count(_pdf_bytes(out_dir / "photos_1.pdf")) == 3


def test_batch_report_merge_views(tmp_path):
    from imgconv.core.report import BatchReport

    report = BatchReport(pdf_merge=(tmp_path / "out" / "photos.pdf", 3))
    summary = report.summary()
    assert "合并输出" in summary and "3 页" in summary
    payload = json.loads(report.to_json())
    assert payload["pdf_merge"] == {"path": str(tmp_path / "out" / "photos.pdf"), "pages": 3}
    plain = BatchReport()
    assert "合并输出" not in plain.summary()
    assert json.loads(plain.to_json())["pdf_merge"] is None


# --- CLI end-to-end (AC-16 / AC-17, PRD 4.2 parameter constraints) ----------------


def test_cli_single_file_pdf_conversion(make_image, tmp_path, capsys):
    src = make_image("PNG")
    out = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out), "-f", "pdf"]) == 0
    dst = out / "sample_png.pdf"
    data = _pdf_bytes(dst)
    assert data.startswith(b"%PDF-")  # AC-16: single-page valid PDF
    assert _page_count(data) == 1
    assert _page_images(data, 1)[0].size == (16, 16)
    assert "已转换" in capsys.readouterr().out


def test_cli_transparent_png_to_pdf_gets_white_background(make_transparent_png, tmp_path):
    src = make_transparent_png(opaque_color=(255, 0, 0))
    out = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out), "-f", "pdf"]) == 0
    page = _page_images(_pdf_bytes(out / "transparent.pdf"), 1)[0]
    _assert_pixel(page.getpixel((4, 8)), (255, 0, 0))
    _assert_pixel(page.getpixel((12, 8)), (255, 255, 255))  # AC-16: default white


def test_cli_pdf_merge_directory_single_document(tmp_path, capsys):
    in_dir = _merge_dir(tmp_path)  # 01.png / 02.jpg / 03.bmp, distinct sizes
    (in_dir / "sub").mkdir()
    _make_colored(in_dir / "sub", "04.bmp", (3, 8), (255, 255, 0), "BMP")
    out = tmp_path / "out"
    assert main(["-i", str(in_dir), "-o", str(out), "-f", "pdf", "--pdf-merge"]) == 0
    merged = out / "photos.pdf"
    assert merged.exists()
    assert list(out.iterdir()) == [merged]  # single deliverable, no per-file PDFs
    data = _pdf_bytes(merged)
    assert _page_count(data) == 4
    pages = _page_images(data, 4)
    # AC-17: page order = filename string sort (sub/04.bmp sorts after root files)
    assert [page.size for page in pages] == [(10, 6), (7, 7), (5, 9), (3, 8)]
    stdout = capsys.readouterr().out
    assert "合并输出" in stdout and str(merged) in stdout and "4 页" in stdout


def test_cli_pdf_merge_partial_failure_exits_1(tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    _make_colored(in_dir, "a.png", (6, 6), (255, 0, 0), "PNG")
    (in_dir / "z_corrupt.jpg").write_bytes(b"\x00" * 64)
    out = tmp_path / "out"
    assert main(["-i", str(in_dir), "-o", str(out), "-f", "pdf", "--pdf-merge"]) == 1
    assert _page_count(_pdf_bytes(out / "in.pdf")) == 1  # failures never abort (FR-08)


def test_cli_pdf_merge_all_failed_exits_3(tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    (in_dir / "broken.jpg").write_bytes(b"\x00" * 64)
    out = tmp_path / "out"
    assert main(["-i", str(in_dir), "-o", str(out), "-f", "pdf", "--pdf-merge"]) == 3


def test_cli_pdf_merge_requires_pdf_format_exits_2(make_image, tmp_path, capsys):
    src = make_image("PNG")
    exit_code = main(["-i", str(src), "-o", str(tmp_path / "out"), "-f", "png", "--pdf-merge"])
    assert exit_code == 2  # PRD 4.2: parameter error
    assert "--pdf-merge requires -f pdf" in capsys.readouterr().err


def test_cli_pdf_merge_accepts_ignored_quality_and_lossless(make_image, tmp_path):
    # PRD 4.2: -q/--lossless are accepted for PDF output and simply ignored.
    src = make_image("PNG")
    out = tmp_path / "out"
    argv = ["-i", str(src), "-o", str(out), "-f", "pdf", "--pdf-merge", "-q", "30", "--lossless"]
    assert main(argv) == 0  # single file: merge of one -> plain conversion
    assert _page_count(_pdf_bytes(out / "sample_png.pdf")) == 1


def test_cli_pdf_merge_single_file_is_plain_conversion(make_image, tmp_path):
    src = make_image("PNG")
    out = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out), "-f", "pdf", "--pdf-merge"]) == 0
    assert _page_count(_pdf_bytes(out / "sample_png.pdf")) == 1


def test_cli_pdf_merge_report_json_states_merge(tmp_path):
    in_dir = _merge_dir(tmp_path)
    report_path = tmp_path / "report.json"
    argv = [
        "-i",
        str(in_dir),
        "-o",
        str(tmp_path / "out"),
        "-f",
        "pdf",
        "--pdf-merge",
        "--report",
        str(report_path),
    ]
    assert main(argv) == 0
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    merged = tmp_path / "out" / "photos.pdf"
    assert payload["pdf_merge"] == {"path": str(merged), "pages": 3}  # FR-12: report states it
    assert payload["success_count"] == 3
    assert all(record["dst"] == str(merged) for record in payload["records"])


def test_cli_invalid_format_with_pdf_merge_exits_2(tmp_path):
    exit_code = main(
        ["-i", str(tmp_path / "x.png"), "-o", str(tmp_path / "out"), "-f", "xyz", "--pdf-merge"]
    )
    assert exit_code == 2  # argparse choices reject xyz before pdf-merge check


# --- failure mapping (FR-08: failures surface as typed errors) --------------------


def test_save_pdf_directory_target_raises_encode_error(tmp_path):
    blocker = tmp_path / "adir"
    blocker.mkdir()
    with pytest.raises(EncodeError):
        save_pdf(Image.new("RGB", (4, 4)), blocker)


def test_save_pdf_unwritable_parent_raises_filesystem_error(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_bytes(b"file, not a directory")
    with pytest.raises(FileSystemError):
        save_pdf(Image.new("RGB", (4, 4)), blocker / "sub" / "out.pdf")


def test_merge_pdf_directory_target_raises_encode_error(tmp_path):
    blocker = tmp_path / "adir"
    blocker.mkdir()
    with pytest.raises(EncodeError):
        merge_pdf([Image.new("RGB", (4, 4))], blocker)
