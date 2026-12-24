"""T-GUI-14 PDF probing/rasterization and core GUI-ops contracts (FR-29/AC-45)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest
from PIL import Image

from imgconv.core import batch, converter, guiops, pdfimport
from imgconv.core.converter import (
    ConvertOptions,
    convert_one,
    decode_image,
    prepare_page,
)
from imgconv.core.errors import DecodeError, ParamError


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _close(image: Image.Image) -> None:
    close = getattr(image, "close", None)
    if callable(close):
        close()


def test_pdf_constants_and_option_defaults():
    assert pdfimport.PDF_RENDER_DPI == 300
    assert pdfimport.PDF_MAX_PIXELS == 89_486_720
    assert ConvertOptions().pdf_page is None
    candidate = guiops.ImportCandidate(src=Path("a.png"), status="ok")
    assert candidate.pdf_page is None
    assert candidate.pdf_page_count is None


def test_probe_pdf_counts_pages_without_rendering_or_modifying(make_pdf, monkeypatch):
    pdf = make_pdf("multi.pdf", pages=[(200, 30, 30), (30, 200, 30), (30, 30, 200)])
    before_hash = _sha256(pdf)
    before_mtime = pdf.stat().st_mtime_ns

    def fail_render(*_args, **_kwargs):
        raise AssertionError("probe_pdf must not render pages")

    monkeypatch.setattr(pdfimport, "render_pdf_page", fail_render)
    assert pdfimport.probe_pdf(pdf) == 3
    assert _sha256(pdf) == before_hash
    assert pdf.stat().st_mtime_ns == before_mtime


@pytest.mark.parametrize("kind", ["corrupt", "truncated", "encrypted", "zero_page"])
def test_probe_pdf_maps_bad_pdfs_to_decode_error(make_bad_pdf, kind):
    bad = make_bad_pdf(kind)
    with pytest.raises(DecodeError):
        pdfimport.probe_pdf(bad)


def test_probe_pdf_missing_file_is_decode_error(tmp_path):
    with pytest.raises(DecodeError):
        pdfimport.probe_pdf(tmp_path / "missing.pdf")


def test_page_size_pt_handles_crop_rotation_and_invalid_pages(make_pdf, tmp_path):
    plain = make_pdf("plain.pdf", pages=[(255, 255, 255)], page_size=(200, 300))
    assert pdfimport.page_size_pt(plain, 0) == (200.0, 300.0)

    cropped = make_pdf(
        "cropped.pdf",
        pages=[(255, 255, 255)],
        page_size=(200, 300),
        crop_box=(10, 20, 110, 220),
    )
    assert pdfimport.page_size_pt(cropped, 0) == (100.0, 200.0)

    rotated = make_pdf("rotated.pdf", pages=[(255, 255, 255)], page_size=(200, 300), rotation=90)
    width, height = pdfimport.page_size_pt(rotated, 0)
    assert width > 0 and height > 0
    image = pdfimport.render_pdf_page(rotated, 0)
    try:
        assert image.size == (
            max(1, int(round(width * 300 / 72))),
            max(1, int(round(height * 300 / 72))),
        )
    finally:
        _close(image)

    for bad_index in (-1, 1, True, "0"):
        with pytest.raises(ParamError):
            pdfimport.page_size_pt(plain, bad_index)  # type: ignore[arg-type]

    corrupt = make_pdf("bad.pdf", pages=[(255, 255, 255)])
    corrupt.write_bytes(b"not a pdf")
    with pytest.raises(DecodeError):
        pdfimport.page_size_pt(corrupt, 0)
    with pytest.raises(DecodeError):
        pdfimport.page_size_pt(tmp_path / "missing.pdf", 0)


def test_render_pdf_page_default_300_dpi_rgb_white_background(make_pdf):
    pdf = make_pdf("pages.pdf", pages=[(255, 255, 255), (200, 30, 30)])
    white = pdfimport.render_pdf_page(pdf, 0)
    red = pdfimport.render_pdf_page(pdf, 1)
    try:
        assert white.mode == "RGB"
        assert white.size == (833, 1250)
        assert white.getpixel((10, 10)) == (255, 255, 255)
        assert white.info["dpi"] == (300.0, 300.0)
        assert red.size == (833, 1250)
        r, g, b = red.getpixel((10, 10))
        assert r > 150 and g < 80 and b < 80
        assert red.info["dpi"] == (300.0, 300.0)
    finally:
        white.close()
        red.close()


def test_render_pdf_page_rounds_width_and_height_independently(make_pdf):
    pdf = make_pdf("rounding.pdf", pages=[(255, 255, 255)], page_size=(100.5, 50.25))
    image = pdfimport.render_pdf_page(pdf, 0)
    try:
        assert image.size == (419, 209)
        assert image.width == max(1, int(round(100.5 * 300 / 72)))
        assert image.height == max(1, int(round(50.25 * 300 / 72)))
    finally:
        image.close()

    tiny = make_pdf("tiny.pdf", pages=[(255, 255, 255)], page_size=(0.01, 0.01))
    tiny_img = pdfimport.render_pdf_page(tiny, 0, dpi=72)
    try:
        assert tiny_img.size == (1, 1)
        assert tiny_img.mode == "RGB"
    finally:
        tiny_img.close()


def test_render_pdf_page_custom_dpi_and_invalid_dpi(make_pdf):
    pdf = make_pdf("dpi.pdf", pages=[(255, 255, 255)], page_size=(200, 300))
    image = pdfimport.render_pdf_page(pdf, 0, dpi=72)
    try:
        assert image.size == (200, 300)
        assert image.info["dpi"] == (72.0, 72.0)
    finally:
        image.close()
    for bad_dpi in (0, -10, True, "300"):
        with pytest.raises(ParamError):
            pdfimport.render_pdf_page(pdf, 0, dpi=bad_dpi)  # type: ignore[arg-type]


def test_render_pdf_page_oversize_reduces_effective_dpi_proportionally(make_pdf, monkeypatch):
    pdf = make_pdf("big.pdf", pages=[(200, 30, 30)], page_size=(200, 300))
    monkeypatch.setattr(pdfimport, "PDF_MAX_PIXELS", 20_000)
    image = pdfimport.render_pdf_page(pdf, 0)
    try:
        assert image.width * image.height <= 20_000
        assert image.width >= 1 and image.height >= 1
        ratio = image.width / image.height
        assert abs(ratio - (200 / 300)) < 0.05
        dpi_x, dpi_y = image.info["dpi"]
        assert dpi_x == dpi_y
        assert 0 < dpi_x < 300
        r, g, b = image.getpixel((image.width // 2, image.height // 2))
        assert r > 150 and g < 80 and b < 80
    finally:
        image.close()


def test_render_pdf_page_does_not_extract_text_layer(make_pdf):
    pdf = make_pdf(
        "text.pdf",
        pages=[(255, 255, 255)],
        page_size=(200, 300),
        text="HELLO IMAGECONV",
    )
    image = pdfimport.render_pdf_page(pdf, 0)
    try:
        assert image.mode == "RGB"
        assert not hasattr(image, "extract_text")
        grey = image.convert("L")
        try:
            dark_pixels = sum(grey.histogram()[:200])
        finally:
            grey.close()
        assert dark_pixels > 0
    finally:
        image.close()
    source = Path(pdfimport.__file__).read_text(encoding="utf-8")
    for forbidden in ("extract_text", "get_textpage", "get_text"):
        assert forbidden not in source


def test_render_pdf_page_is_read_only_and_closes_handles(make_pdf):
    pdf = make_pdf("readonly.pdf", pages=[(200, 30, 30), (30, 30, 200)])
    before_hash = _sha256(pdf)
    before_mtime = pdf.stat().st_mtime_ns
    for index in range(2):
        for _ in range(2):
            image = pdfimport.render_pdf_page(pdf, index)
            image.close()
    assert _sha256(pdf) == before_hash
    assert pdf.stat().st_mtime_ns == before_mtime
    # Handles are closed after each call, so the source can be removed.
    pdf.unlink()
    assert not pdf.exists()


def test_page_level_failure_does_not_affect_other_pages(make_pdf):
    pdf = make_pdf("isolation.pdf", pages=[(200, 30, 30), (30, 30, 200)])
    with pytest.raises(ParamError):
        pdfimport.render_pdf_page(pdf, 9)
    first = pdfimport.render_pdf_page(pdf, 0)
    second = pdfimport.render_pdf_page(pdf, 1)
    try:
        r0, _g0, b0 = first.getpixel((5, 5))
        r1, _g1, b1 = second.getpixel((5, 5))
        assert r0 > 150 and b0 < 80
        assert b1 > 150 and r1 < 80
    finally:
        first.close()
        second.close()


def test_converter_pdf_page_routes_decode_prepare_and_convert(make_pdf, tmp_path):
    pdf = make_pdf("convert.pdf", pages=[(200, 30, 30), (30, 30, 200)])
    before_hash = _sha256(pdf)

    # Default (CLI) path still treats PDF as an unidentifiable image.
    with pytest.raises(DecodeError):
        decode_image(pdf, ConvertOptions())

    decoded = decode_image(pdf, ConvertOptions(pdf_page=1))
    rendered = pdfimport.render_pdf_page(pdf, 1)
    try:
        assert decoded.size == rendered.size
        r, _g, b = decoded.getpixel((10, 10))
        assert b > 150 and r < 80
    finally:
        decoded.close()
        rendered.close()

    processed, _steps = prepare_page(pdf, ConvertOptions(pdf_page=0, grayscale=True))
    try:
        rgb = processed.convert("RGB")
        try:
            r, g, b = rgb.getpixel((10, 10))
        finally:
            rgb.close()
        assert r == g == b
    finally:
        processed.close()

    base = pdfimport.render_pdf_page(pdf, 0)
    try:
        base_size = base.size
    finally:
        base.close()
    resampled, _steps = prepare_page(pdf, ConvertOptions(pdf_page=0, dpi=150))
    try:
        assert resampled.size == (
            max(1, round(base_size[0] * 0.5)),
            max(1, round(base_size[1] * 0.5)),
        )
    finally:
        resampled.close()

    pages = list(converter.iter_pdf_pages(pdf, ConvertOptions(pdf_page=1)))
    try:
        assert len(pages) == 1
        assert pages[0].mode == "RGB"
    finally:
        for page in pages:
            page.close()

    dst = tmp_path / "page2.png"
    record = convert_one(pdf, dst, "png", ConvertOptions(pdf_page=1))
    assert record.status == "success"
    assert dst.is_file()
    with Image.open(dst) as saved:
        r, _g, b = saved.convert("RGB").getpixel((10, 10))
        assert b > 150 and r < 80
    assert _sha256(pdf) == before_hash


def test_export_merged_pdf_supports_pdf_page_items(make_pdf, tmp_path):
    pdf = make_pdf("merge.pdf", pages=[(200, 30, 30), (30, 30, 200)])
    before_hash = _sha256(pdf)
    result = guiops.export_merged_pdf(
        [
            (pdf, ConvertOptions(pdf_page=1, dpi=72)),
            (pdf, ConvertOptions(pdf_page=0, dpi=72)),
        ],
        tmp_path / "merged.pdf",
    )
    assert result.dst is not None
    assert result.pages == 2
    assert [record.status for record in result.records] == ["success", "success"]
    assert pdfimport.probe_pdf(result.dst) == 2
    first = pdfimport.render_pdf_page(result.dst, 0)
    second = pdfimport.render_pdf_page(result.dst, 1)
    try:
        r0, _g0, b0 = first.getpixel((first.width // 2, first.height // 2))
        r1, _g1, b1 = second.getpixel((second.width // 2, second.height // 2))
        assert b0 > r0
        assert r1 > b1
    finally:
        first.close()
        second.close()
    assert _sha256(pdf) == before_hash


def test_normalize_source_key_path_and_pdf_page_dedup(tmp_path):
    pdf_a = tmp_path / "doc.pdf"
    pdf_a.write_bytes(b"%PDF-1.4")
    pdf_b = tmp_path / "other" / "doc.pdf"
    pdf_b.parent.mkdir()
    pdf_b.write_bytes(b"%PDF-1.4")
    image = tmp_path / "pic.png"
    Image.new("RGB", (4, 4)).save(image, format="PNG")

    base_a = os.path.normcase(os.path.realpath(pdf_a))
    base_b = os.path.normcase(os.path.realpath(pdf_b))
    assert guiops.normalize_source_key(pdf_a) == base_a
    assert guiops.normalize_source_key(pdf_a, 0) == f"{base_a}#page=0"
    assert guiops.normalize_source_key(pdf_a, 1) == f"{base_a}#page=1"
    assert guiops.normalize_source_key(pdf_a, 0) != guiops.normalize_source_key(pdf_a, 1)
    assert guiops.normalize_source_key(pdf_b, 0) == f"{base_b}#page=0"
    assert guiops.normalize_source_key(pdf_a, 0) != guiops.normalize_source_key(pdf_b, 0)
    assert guiops.normalize_source_key(image) == os.path.normcase(os.path.realpath(image))


def test_scan_gui_files_includes_pdf_and_images_sorted_and_keeps_cli_scan(tmp_path, make_pdf):
    tree = tmp_path / "tree"
    sub = tree / "sub"
    sub.mkdir(parents=True)
    Image.new("RGB", (4, 4), (1, 2, 3)).save(tree / "a.png", format="PNG")
    Image.new("RGB", (4, 4), (1, 2, 3)).save(sub / "c.jpg", format="JPEG")
    pdf_root = make_pdf("b.PDF", pages=[(255, 255, 255)], directory=tree)
    pdf_sub = make_pdf("d.pdf", pages=[(255, 255, 255)], directory=sub)
    Image.new("RGB", (4, 4), (1, 2, 3)).save(tree / "x.ppm", format="PPM")
    (tree / "z.txt").write_text("notes", encoding="utf-8")

    expected_recursive = sorted([tree / "a.png", pdf_root, sub / "c.jpg", pdf_sub], key=str)
    assert guiops.scan_gui_files(tree) == expected_recursive
    assert guiops.scan_gui_files(tree, recursive=False) == sorted(
        [tree / "a.png", pdf_root], key=str
    )
    assert guiops.scan_gui_files(tree / "a.png") == [tree / "a.png"]
    assert guiops.scan_gui_files(tmp_path / "missing") == []

    assert ".pdf" not in batch.SUPPORTED_EXTENSIONS
    assert set(batch.scan_files(tree)) == {
        tree / "a.png",
        pdf_root,
        tree / "x.ppm",
        tree / "z.txt",
        sub / "c.jpg",
        pdf_sub,
    }


def test_inspect_import_paths_default_preserves_v112_behaviour(tmp_path, make_pdf):
    pdf = make_pdf("doc.pdf", pages=[(255, 255, 255), (255, 255, 255)])
    notes = tmp_path / "notes.txt"
    notes.write_text("not an image", encoding="utf-8")
    candidates = guiops.inspect_import_paths([pdf, notes])
    assert [candidate.status for candidate in candidates] == ["skipped", "skipped"]
    assert all(candidate.pdf_page is None for candidate in candidates)
    assert all(candidate.pdf_page_count is None for candidate in candidates)
    assert candidates[0].reason.startswith("unsupported format:")
    assert candidates[1].reason.startswith("unsupported format:")

    directory = tmp_path / "dir_inspect"
    directory.mkdir()
    make_pdf("inner.pdf", pages=[(255, 255, 255)], directory=directory)
    (directory / "inner.txt").write_text("x", encoding="utf-8")
    dir_candidates = guiops.inspect_import_paths([directory])
    assert [(c.src.name, c.status, c.pdf_page) for c in dir_candidates] == [
        ("inner.pdf", "skipped", None),
        ("inner.txt", "skipped", None),
    ]


def test_inspect_import_paths_include_pdf_expands_pages_without_rendering(
    tmp_path, make_pdf, make_bad_pdf, monkeypatch
):
    pdf = make_pdf("multi.pdf", pages=[(1, 2, 3), (4, 5, 6), (7, 8, 9)])
    image = tmp_path / "pic.png"
    Image.new("RGB", (8, 8), (1, 2, 3)).save(image, format="PNG")
    bad = make_bad_pdf("corrupt", "bad.pdf")
    before_hash = _sha256(pdf)
    probe_calls: list[Path] = []
    original_probe = pdfimport.probe_pdf

    def spy_probe(src):
        probe_calls.append(Path(src))
        return original_probe(src)

    def fail_render(*_args, **_kwargs):
        raise AssertionError("preflight must not render PDF pages")

    monkeypatch.setattr(pdfimport, "probe_pdf", spy_probe)
    monkeypatch.setattr(pdfimport, "render_pdf_page", fail_render)
    candidates = guiops.inspect_import_paths([pdf, image, bad], include_pdf=True)
    assert [c.status for c in candidates] == ["ok", "ok", "ok", "ok", "failed"]
    pdf_pages = [c for c in candidates if c.pdf_page is not None]
    assert [(c.src, c.pdf_page, c.pdf_page_count) for c in pdf_pages] == [
        (pdf, 0, 3),
        (pdf, 1, 3),
        (pdf, 2, 3),
    ]
    image_candidate = candidates[3]
    assert image_candidate.src == image
    assert image_candidate.pdf_page is None
    assert image_candidate.pdf_page_count is None
    failed = candidates[4]
    assert failed.src == bad
    assert failed.status == "failed"
    assert failed.reason
    assert probe_calls == [pdf, bad]
    assert _sha256(pdf) == before_hash


def test_inspect_import_paths_include_pdf_directory_order_and_selection_order(tmp_path, make_pdf):
    tree = tmp_path / "tree"
    sub = tree / "sub"
    sub.mkdir(parents=True)
    pdf_a = make_pdf("a.pdf", pages=[(1, 1, 1), (2, 2, 2)], directory=tree)
    pdf_b = make_pdf("b.PDF", pages=[(3, 3, 3)], directory=sub)
    image = tree / "m.png"
    Image.new("RGB", (4, 4)).save(image, format="PNG")
    (tree / "z.txt").write_text("ignored", encoding="utf-8")

    candidates = guiops.inspect_import_paths([tree], include_pdf=True)
    expanded = [(c.src.relative_to(tree).as_posix(), c.pdf_page, c.status) for c in candidates]
    assert expanded == [
        ("a.pdf", 0, "ok"),
        ("a.pdf", 1, "ok"),
        ("m.png", None, "ok"),
        ("sub/b.PDF", 0, "ok"),
    ]

    selection_order = guiops.inspect_import_paths([image, pdf_a], include_pdf=True)
    assert [(c.src, c.pdf_page) for c in selection_order] == [
        (image, None),
        (pdf_a, 0),
        (pdf_a, 1),
    ]
    assert all(c.status == "ok" for c in selection_order)
    assert pdf_b.is_file()
