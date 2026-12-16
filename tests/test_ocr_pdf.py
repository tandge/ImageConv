"""T-028 tests: PDF invisible text layer & single/merge wiring (FR-16, AC-30/31).

No PDF parsing dependency is added: a small stdlib xref/object reader below
walks the live page tree, validates incremental xref offsets, and decodes
the uncompressed ``3 Tr`` overlay streams (UTF-16BE for ``/UniGB-UCS2-H``
Chinese, WinAnsi for ``/WinAnsiEncoding`` Latin).

Most tests inject a deterministic fake OCR engine so they run offline on
every CI matrix job; the final end-to-end cases run the real locked PP-OCRv4
mobile ONNX models when a local model directory is available
(``IMGCONV_OCR_MODEL_DIR`` / ``build/ocr_models/ch`` / user cache) and skip
cleanly otherwise.  Every sample image is drawn at runtime by conftest.
"""

from __future__ import annotations

import io
import json
import os
import re
from pathlib import Path

import pytest
from PIL import Image

from imgconv.cli.main import main
from imgconv.core import converter
from imgconv.core.batch import run_batch
from imgconv.core.converter import ConvertOptions, convert_one
from imgconv.core.errors import OcrError, ParamError
from imgconv.core.ocrops import (
    TextBox,
    default_ocr_cache_dir,
    resolve_ocr_model_dir,
)
from imgconv.core.pdflayer import add_invisible_text_layer
from imgconv.core.pdfops import save_pdf

__all__: list[str] = []

_TOLERANCE = 12
_PDF_DATE_ENTRIES = re.compile(rb"/(?:CreationDate|ModDate)\s*\(D:[^)]*\)\s*")
_OBJ_RE = re.compile(rb"(?m)^(\d+)\s+(\d+)\s+obj\b(.*?)endobj\b", re.DOTALL)
_TRAILER_RE = re.compile(rb"startxref\s+(\d+)\s*%%EOF")


# --- Independent stdlib PDF structure / text-layer reader -------------------------


def _unescape_literal(raw: bytes) -> bytes:
    """Decode one PDF literal-string body ``( ... )`` without regex shortcuts."""
    out = bytearray()
    idx = 0
    escapes = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}
    while idx < len(raw):
        byte = raw[idx]
        idx += 1
        if byte == 0x5C and idx < len(raw):  # '\'
            esc = raw[idx]
            idx += 1
            if esc in escapes:
                out.append(escapes[esc])
            elif esc in (10, 13):
                if esc == 13 and idx < len(raw) and raw[idx] == 10:
                    idx += 1
            elif 0x30 <= esc <= 0x37:
                digits = bytearray([esc])
                for _ in range(2):
                    if idx < len(raw) and 0x30 <= raw[idx] <= 0x37:
                        digits.append(raw[idx])
                        idx += 1
                out.append(int(digits, 8) & 0xFF)
            else:
                out.append(esc)
        else:
            out.append(byte)
    return bytes(out)


def _parse_literal_at(data: bytes, start: int) -> tuple[bytes, int]:
    depth = 1
    idx = start + 1
    while idx < len(data):
        if data[idx] == 0x5C:
            idx += 2
            continue
        if data[idx] == 0x28:
            depth += 1
        elif data[idx] == 0x29:
            depth -= 1
            if depth == 0:
                return _unescape_literal(data[start + 1 : idx]), idx + 1
        idx += 1
    raise AssertionError("unterminated literal string in content stream")


def _live_pdf(data: bytes) -> tuple[list[dict], list[int]]:
    """Resolve the live page dictionaries and validate every xref subsection."""
    trailers = list(_TRAILER_RE.finditer(data))
    assert trailers, "PDF has no startxref/%%EOF"
    offsets: dict[int, int] = {}
    trailer_body = b""
    xref_pos = int(trailers[-1].group(1))
    seen_xrefs: set[int] = set()
    while xref_pos != -1 and xref_pos not in seen_xrefs:
        seen_xrefs.add(xref_pos)
        assert data.startswith(b"xref", xref_pos)
        pos = xref_pos + 4
        while True:
            pos = re.compile(rb"\s*").match(data, pos).end()
            if data.startswith(b"trailer", pos):
                break
            match = re.compile(rb"\s*(\d+)\s+(\d+)\s*").match(data, pos)
            assert match, f"bad xref header at {pos}"
            first, count = int(match.group(1)), int(match.group(2))
            pos = match.end()
            for obj_num in range(first, first + count):
                entry = re.compile(rb"\s*(\d{10})\s+(\d{5})\s+([nf])").match(data, pos)
                assert entry, f"bad xref entry for object {obj_num}"
                if entry.group(3) == b"n":
                    obj_offset = int(entry.group(1))
                    header = re.compile(rb"(\d+)\s+(\d+)\s+obj\b").match(data, obj_offset)
                    assert (
                        header and int(header.group(1)) == obj_num
                    ), f"xref offset {obj_offset} does not point at object {obj_num}"
                    if obj_num not in offsets:  # newest revision wins
                        offsets[obj_num] = obj_offset
                pos = entry.end()
        trailer_start = pos + 7
        trailer_end = data.index(b">>", trailer_start) + 2
        current_trailer = data[trailer_start:trailer_end]
        if not trailer_body:  # keep the newest trailer, not the /Prev ancestors
            trailer_body = current_trailer
        prev = re.search(rb"/Prev\s+(\d+)", current_trailer)
        xref_pos = int(prev.group(1)) if prev else -1
    objects: dict[int, tuple[bytes, bytes | None]] = {}
    for num, offset in offsets.items():
        match = _OBJ_RE.match(data, offset)
        assert match, f"object {num} not parseable at {offset}"
        body = match.group(3)
        stream_match = re.search(rb"stream\r?\n(.*?)\r?\nendstream", body, re.DOTALL)
        stream = stream_match.group(1) if stream_match else None
        objects[num] = (body[: stream_match.start()] if stream_match else body, stream)
    root_num = int(re.search(rb"/Root\s+(\d+)\s+\d+\s+R", trailer_body).group(1))
    pages_root = int(re.search(rb"/Pages\s+(\d+)\s+\d+\s+R", objects[root_num][0]).group(1))
    pages: list[dict] = []
    stack = [pages_root]
    while stack:
        node_num = stack.pop(0)
        body = objects[node_num][0]
        kids = re.search(rb"/Kids\s*\[(.*?)\]", body, re.DOTALL)
        if kids:
            child_refs = [int(m.group(1)) for m in re.finditer(rb"(\d+)\s+\d+\s+R", kids.group(1))]
            stack = child_refs + stack
        else:
            pages.append({"num": node_num, "body": body, "objects": objects})
    return pages, sorted(offsets)


def _page_content_and_fonts(page: dict) -> tuple[list[bytes], dict[bytes, bytes]]:
    objects = page["objects"]
    body = page["body"]
    contents = re.search(rb"/Contents\s*(\[(.*?)\]|(\d+)\s+\d+\s+R)", body, re.DOTALL)
    assert contents, "page has no /Contents"
    refs = [int(m.group(1)) for m in re.finditer(rb"(\d+)\s+\d+\s+R", contents.group(0))]
    streams = []
    for ref in refs:
        stream = objects[ref][1]
        assert stream is not None and not stream.startswith(b"\xff\xd8"), "not a text stream"
        streams.append(stream)
    font_dict = re.search(rb"/Font\s*(\[(.*?)\]|(\d+)\s+\d+\s+R|<<.*?>>)", body, re.DOTALL)
    fonts: dict[bytes, bytes] = {}
    if font_dict:
        for name, ref in re.findall(rb"/([^\s/]+)\s+(\d+)\s+\d+\s+R", font_dict.group(0)):
            font_body = objects[int(ref)][0]
            base = re.search(rb"/BaseFont\s*/([^\s/]+)", font_body).group(1)
            enc = re.search(rb"/Encoding\s*/([^\s/]+)", font_body)
            fonts[name] = enc.group(1) if enc else base
    return streams, fonts


def _extract_text_runs(page: dict) -> list[dict]:
    """Return ``{text, matrix, size, font, encoding}`` for each invisible run."""
    streams, fonts = _page_content_and_fonts(page)
    runs: list[dict] = []
    for stream in streams:
        for block in re.findall(rb"BT\b(.*?)\bET", stream, re.DOTALL):
            tj_pos = block.find(b") Tj")
            if tj_pos == -1:
                continue  # ReportLab's leading BT /F1 12 Tf 14.4 TL ET prologue
            assert b"3 Tr" in block, "text layer run must use invisible render mode 3"
            font_match = re.search(rb"/([^\s/]+)\s+([\d.]+)\s+Tf", block)
            tm_matches = re.findall(
                rb"([\d.-]+)\s+([\d.-]+)\s+([\d.-]+)\s+([\d.-]+)\s+" rb"([\d.-]+)\s+([\d.-]+)\s+Tm",
                block,
            )
            assert font_match and tm_matches, block
            raw, _end = _parse_literal_at(block, block.index(b"(", 0, tj_pos))
            font_name = font_match.group(1)
            encoding = fonts[font_name]
            text = raw.decode("utf-16-be") if encoding == b"UniGB-UCS2-H" else raw.decode("cp1252")
            runs.append(
                {
                    "text": text,
                    "size": float(font_match.group(2)),
                    "matrix": tuple(float(v) for v in tm_matches[-1]),
                    "font": font_name,
                    "encoding": encoding,
                }
            )
    return runs


def _strip_pdf_dates(data: bytes) -> bytes:
    return _PDF_DATE_ENTRIES.sub(b"", data)


# --- Fake OCR engine + fixtures ----------------------------------------------------


class _FakeOcrEngine:
    """Deterministic offline stand-in for OcrEngine.recognize."""

    def __init__(self, fn=None) -> None:
        self.calls: list[tuple[int, int]] = []
        self._fn = fn or (
            lambda img: [
                TextBox(
                    points=((10.0, 10.0), (60.0, 10.0), (60.0, 22.0), (10.0, 22.0)),
                    text="Hello World",
                    score=0.99,
                ),
                TextBox(
                    points=((10.0, 30.0), (70.0, 30.0), (70.0, 44.0), (10.0, 44.0)),
                    text="中文测试",
                    score=0.98,
                ),
            ]
        )

    def recognize(self, img: Image.Image) -> list[TextBox]:
        self.calls.append((img.width, img.height))
        return self._fn(img)


@pytest.fixture
def fake_ocr(monkeypatch) -> _FakeOcrEngine:
    engine = _FakeOcrEngine()
    monkeypatch.setattr(converter, "get_ocr_engine", lambda lang, model_dir=None: engine)
    monkeypatch.setattr("imgconv.core.batch.get_ocr_engine", lambda lang, model_dir=None: engine)
    return engine


# --- convert_one: single-page OCR PDF (AC-30) --------------------------------------


def test_single_pdf_ocr_pixels_text_and_coordinates(fake_ocr, tmp_path):
    src = tmp_path / "doc.png"
    Image.new("RGB", (100, 50), (250, 252, 254)).save(src)
    dst = tmp_path / "out.pdf"
    record = convert_one(src, dst, "pdf", ConvertOptions(ocr=True))
    assert record.status == "success", record.reason
    assert record.ocr_status == "applied"
    assert record.ocr_chars == len("Hello World") + len("中文测试")

    data = dst.read_bytes()
    pages, _offsets = _live_pdf(data)
    assert len(pages) == 1
    # 1) Image layer untouched: last embedded DCT stream decodes to source pixels.
    jpeg = re.findall(rb"\xff\xd8.*?\xff\xd9", data, re.DOTALL)[-1]
    decoded = Image.open(io.BytesIO(jpeg))
    assert decoded.size == (100, 50)
    pixel = decoded.getpixel((5, 5))
    assert all(abs(a - b) <= _TOLERANCE for a, b in zip(pixel, (250, 252, 254)))

    # 2) + 3) + 4) Invisible 3 Tr layer, searchable Chinese + Latin, mapped coords.
    runs = _extract_text_runs(pages[0])
    assert [run["text"] for run in runs] == ["Hello World", "中文测试"]
    latin, cjk = runs
    assert latin["encoding"] == b"WinAnsiEncoding"
    assert cjk["encoding"] == b"UniGB-UCS2-H"
    # 100x50 px at 72 dpi -> 100x50 pt page (scale 1.0); bottom-left baseline
    # at (10, 50 - 22) = (10, 28) with identity horizontal orientation.
    assert latin["matrix"] == pytest.approx((1.0, 0.0, 0.0, 1.0, 10.0, 28.0))
    assert latin["size"] == pytest.approx(12.0)
    assert cjk["matrix"] == pytest.approx((1.0, 0.0, 0.0, 1.0, 10.0, 6.0))
    assert cjk["size"] == pytest.approx(14.0)


def test_ocr_coordinate_scaling_with_target_dpi(fake_ocr, tmp_path):
    # 150 dpi source, --dpi 300 -> 2x resample (200x100 px), page 48x24 pt.
    src = tmp_path / "dpi.png"
    Image.new("RGB", (100, 50), (255, 255, 255)).save(src, dpi=(150, 150))
    dst = tmp_path / "out.pdf"
    record = convert_one(src, dst, "pdf", ConvertOptions(ocr=True, dpi=300))
    assert record.status == "success" and record.src_dpi_default is None
    assert fake_ocr.calls == [(200, 100)]  # OCR ran on the final resampled raster
    page = _live_pdf(dst.read_bytes())[0][0]
    assert re.search(rb"/MediaBox\s*\[\s*0\s+0\s+48(?:\.0)?\s+24(?:\.0)?\s*\]", page["body"])
    latin = _extract_text_runs(page)[0]
    # Fake box (10,10)-(60,22) in the 200x100 final raster -> scale 48/200, 24/100.
    assert latin["matrix"] == pytest.approx((1.0, 0.0, 0.0, 1.0, 2.4, 18.72))
    assert latin["size"] == pytest.approx(2.88)


def test_ocr_receives_flattened_raster_after_alpha_compositing(
    monkeypatch, make_transparent_png, tmp_path
):
    engine = _FakeOcrEngine(
        lambda img: [
            TextBox(
                points=((0.0, 0.0), (8.0, 0.0), (8.0, 8.0), (0.0, 8.0)),
                text="flattened",
                score=0.9,
            )
        ]
    )
    monkeypatch.setattr(converter, "get_ocr_engine", lambda lang, model_dir=None: engine)
    src = make_transparent_png(opaque_color=(200, 30, 40), transparent_color=(10, 20, 30))
    record = convert_one(
        src, tmp_path / "flat.pdf", "pdf", ConvertOptions(ocr=True, bg=(0, 0, 255))
    )
    assert record.status == "success"
    assert b"(flattened) Tj" in tmp_path.joinpath("flat.pdf").read_bytes()


def test_ocr_empty_and_error_mapping(monkeypatch, make_solid_image, tmp_path):
    solid = make_solid_image()
    monkeypatch.setattr(
        converter, "get_ocr_engine", lambda lang, model_dir=None: _FakeOcrEngine(lambda img: [])
    )
    empty_dst = tmp_path / "empty.pdf"
    record = convert_one(solid, empty_dst, "pdf", ConvertOptions(ocr=True))
    assert record.status == "success"
    assert record.ocr_status == "ocr-empty" and record.ocr_chars == 0
    pages, _ = _live_pdf(empty_dst.read_bytes())
    assert len(pages) == 1 and _extract_text_runs(pages[0]) == []

    def _boom(img):
        raise OcrError(reason="corrupt ONNX model")

    monkeypatch.setattr(
        converter, "get_ocr_engine", lambda lang, model_dir=None: _FakeOcrEngine(_boom)
    )
    failed = convert_one(solid, tmp_path / "bad.pdf", "pdf", ConvertOptions(ocr=True))
    assert failed.status == "failed"
    assert failed.ocr_status == "failed" and failed.ocr_chars == 0
    assert "corrupt ONNX model" in failed.reason


def test_ocr_non_pdf_rejected_and_plain_pdf_unchanged(fake_ocr, make_image, tmp_path):
    src = make_image("PNG")
    with pytest.raises(ParamError, match="--ocr requires -f pdf"):
        convert_one(src, tmp_path / "x.png", "png", ConvertOptions(ocr=True))
    with pytest.raises(ParamError, match="--ocr requires -f pdf"):
        run_batch(src, tmp_path / "o", "png", ConvertOptions(ocr=True))

    # Same target stem in two dirs: Pillow writes the stem into /Title.
    plain_a = convert_one(src, tmp_path / "run1" / "same.pdf", "pdf", ConvertOptions())
    plain_b = convert_one(
        src,
        tmp_path / "run2" / "same.pdf",
        "pdf",
        ConvertOptions(ocr_lang="en", ocr_model_dir=tmp_path / "missing_models"),
    )
    assert plain_a.status == plain_b.status == "success"
    assert plain_a.ocr_status is None and plain_b.ocr_status is None
    assert _strip_pdf_dates((tmp_path / "run1" / "same.pdf").read_bytes()) == _strip_pdf_dates(
        (tmp_path / "run2" / "same.pdf").read_bytes()
    )
    assert fake_ocr.calls == []


# --- pdflayer edge cases (ADR-22) --------------------------------------------------


def _box(text: str, y: float = 10.0) -> TextBox:
    return TextBox(
        points=((10.0, y), (60.0, y), (60.0, y + 12.0), (10.0, y + 12.0)),
        text=text,
        score=0.99,
    )


def test_pdflayer_empty_boxes_and_bad_page_index(tmp_path):
    pdf = save_pdf(Image.new("RGB", (100, 50), (1, 2, 3)), tmp_path / "empty.pdf")
    before = re.findall(rb"\xff\xd8.*?\xff\xd9", pdf.read_bytes(), re.DOTALL)
    assert add_invisible_text_layer(pdf, (100.0, 50.0), [], (100, 50)) == pdf
    after = pdf.read_bytes()
    assert re.findall(rb"\xff\xd8.*?\xff\xd9", after, re.DOTALL) == before
    pages, _ = _live_pdf(after)
    assert len(pages) == 1 and _extract_text_runs(pages[0]) == []

    for bad_index in (-1, 1):
        with pytest.raises(ParamError, match="page_index"):
            add_invisible_text_layer(pdf, (100.0, 50.0), [], (100, 50), page_index=bad_index)
    with pytest.raises(ParamError):
        add_invisible_text_layer(pdf, (0.0, 50.0), [], (100, 50))
    from imgconv.core.errors import FileSystemError

    with pytest.raises(FileSystemError):
        add_invisible_text_layer(tmp_path / "missing.pdf", (10.0, 10.0), [], (10, 10))


def test_pdflayer_multi_page_incremental_chain_and_font_collision(tmp_path):
    from imgconv.core.pdfops import merge_pdf

    pdf = merge_pdf(
        [Image.new("RGB", (80, 40), (10, 20, 30)), Image.new("RGB", (100, 50), (40, 50, 60))],
        tmp_path / "two.pdf",
    )
    jpegs_before = re.findall(rb"\xff\xd8.*?\xff\xd9", pdf.read_bytes(), re.DOTALL)
    add_invisible_text_layer(pdf, (80.0, 40.0), [_box("First")], (80, 40), page_index=0)
    add_invisible_text_layer(pdf, (100.0, 50.0), [_box("Second")], (100, 50), page_index=1)
    # Re-annotating page 0 reuses the F1 font resource name -> collision rename.
    add_invisible_text_layer(pdf, (80.0, 40.0), [_box("First v2")], (80, 40), page_index=0)
    data = pdf.read_bytes()
    assert re.findall(rb"\xff\xd8.*?\xff\xd9", data, re.DOTALL) == jpegs_before
    pages, _ = _live_pdf(data)
    assert [_extract_text_runs(page)[-1]["text"] for page in pages] == [
        "First v2",
        "Second",
    ]
    fonts_page1 = _page_content_and_fonts(pages[0])[1]
    assert fonts_page1[b"F1_ocr"] == b"WinAnsiEncoding"


# --- Batch --ocr --pdf-merge two-pass flow (AC-31, ADR-22) -------------------------


def test_merge_ocr_reuses_snapshots_without_second_inference(fake_ocr, tmp_path, monkeypatch):
    in_dir = tmp_path / "docs"
    in_dir.mkdir()
    for idx in range(3):
        Image.new("RGB", (100 + idx * 10, 50), (240, 240, 240)).save(in_dir / f"0{idx}.png")
    (in_dir / "broken.jpg").write_bytes(b"\x00" * 64)
    (in_dir / "notes.txt").write_text("skip", encoding="utf-8")
    tmp_root = tmp_path / "scratch"
    tmp_root.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(tmp_root))

    per_page_text = iter(["Page 0 中文", "Page 1 中文", "Page 2 中文"])
    fake_ocr._fn = lambda img: [_box(next(per_page_text))]
    out_dir = tmp_path / "out"
    report = run_batch(in_dir, out_dir, "pdf", ConvertOptions(ocr=True, pdf_merge=True))

    merged = out_dir / "docs.pdf"
    assert report.pdf_merge == (merged, 3)
    assert (report.success_count, report.failed_count, report.skipped_count) == (3, 1, 1)
    assert list(out_dir.iterdir()) == [merged]
    assert list(tmp_root.iterdir()) == []  # TemporaryDirectory snapshots cleaned up
    assert fake_ocr.calls == [(100, 50), (110, 50), (120, 50)]  # no 2nd-pass inference

    pages, _ = _live_pdf(merged.read_bytes())
    assert len(pages) == 3
    for idx, page in enumerate(pages):
        runs = _extract_text_runs(page)
        assert [run["text"] for run in runs] == [f"Page {idx} 中文"]
        assert b"UniGB-UCS2-H" in _page_content_and_fonts(page)[1].values()
    for record in report.records:
        if record.status == "success":
            assert record.dst == merged and record.out_size == merged.stat().st_size
            assert record.ocr_status == "applied" and record.ocr_chars == len("Page X 中文")
        elif record.status == "failed":
            assert record.ocr_status == "failed"
    assert "OCR 文字层:applied 3 / ocr-empty 0 / failed 1" in report.summary()


def test_merge_ocr_isolates_per_file_ocr_failure(monkeypatch, tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    for name in ("a.png", "b.png", "c.png"):
        Image.new("RGB", (80, 40), (255, 255, 255)).save(in_dir / name)

    def _selective(img):
        _selective.count += 1
        if _selective.count == 2:
            raise OcrError(reason="simulated OCR inference failure")
        return [_box("ok")]

    _selective.count = 0
    engine = _FakeOcrEngine(_selective)
    monkeypatch.setattr(converter, "get_ocr_engine", lambda lang, model_dir=None: engine)
    monkeypatch.setattr("imgconv.core.batch.get_ocr_engine", lambda lang, model_dir=None: engine)
    report_path = tmp_path / "report.json"
    exit_code = main(
        [
            "-i",
            str(in_dir),
            "-o",
            str(tmp_path / "out"),
            "-f",
            "pdf",
            "--ocr",
            "--pdf-merge",
            "--report",
            str(report_path),
        ]
    )
    assert exit_code == 1  # 2 succeeded, 1 OCR failure isolated (FR-08)
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["pdf_merge"] == {"path": str(tmp_path / "out" / "in.pdf"), "pages": 2}
    assert [r["ocr_status"] for r in payload["records"]] == ["applied", "failed", "applied"]
    pages, _ = _live_pdf((tmp_path / "out" / "in.pdf").read_bytes())
    assert len(pages) == 2 and all(_extract_text_runs(p) for p in pages)


# --- CLI parameter constraints (AC-31) ---------------------------------------------


def test_cli_ocr_parameter_validation(make_image, tmp_path, capsys):
    src = make_image("PNG")
    out = tmp_path / "out"
    assert main(["-i", str(src), "-o", str(out), "-f", "png", "--ocr"]) == 2
    assert "--ocr requires -f pdf" in capsys.readouterr().err
    assert main(["-i", str(src), "-o", str(out), "-f", "pdf", "--ocr-lang", "fr"]) == 2
    # Without --ocr, --ocr-lang / --ocr-model-dir are accepted and ignored.
    assert (
        main(
            [
                "-i",
                str(src),
                "-o",
                str(out),
                "-f",
                "jpg",
                "--ocr-lang",
                "en",
                "--ocr-model-dir",
                str(tmp_path / "does_not_exist"),
            ]
        )
        == 0
    )
    assert not (out / "sample_png.pdf").exists()


def test_cli_corrupt_offline_model_dir_fails_per_file_without_aborting(tmp_path, capsys):
    bad_models = tmp_path / "bad_models"
    bad_models.mkdir()
    (bad_models / "det.onnx").write_bytes(b"not an onnx model")
    (bad_models / "cls.onnx").write_bytes(b"not an onnx model")
    (bad_models / "rec.onnx").write_bytes(b"not an onnx model")
    (bad_models / "dict.txt").write_text("a\nb\n", encoding="utf-8")
    in_dir = tmp_path / "batch"
    in_dir.mkdir()
    Image.new("RGB", (32, 32), "white").save(in_dir / "one.png")
    Image.new("RGB", (32, 32), "white").save(in_dir / "two.png")
    report_path = tmp_path / "report.json"
    exit_code = main(
        [
            "-i",
            str(in_dir),
            "-o",
            str(tmp_path / "out"),
            "-f",
            "pdf",
            "--ocr",
            "--ocr-model-dir",
            str(bad_models),
            "--report",
            str(report_path),
        ]
    )
    assert exit_code == 3  # every file failed -> exit 3, batch not aborted
    assert "OCR" in capsys.readouterr().out
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["failed_count"] == 2
    assert all(r["ocr_status"] == "failed" and r["ocr_chars"] == 0 for r in payload["records"])


# --- Real PP-OCRv4 mobile ONNX end-to-end (AC-30 / AC-31) --------------------------


def _local_model_dir() -> Path:
    candidates = []
    if os.environ.get("IMGCONV_OCR_MODEL_DIR"):
        candidates.append(Path(os.environ["IMGCONV_OCR_MODEL_DIR"]))
    candidates.append(Path(__file__).resolve().parents[1] / "build" / "ocr_models" / "ch")
    candidates.append(default_ocr_cache_dir() / "ppocrv4_mobile_ch")
    for candidate in candidates:
        try:
            return resolve_ocr_model_dir("ch", candidate).det.parent
        except OcrError:
            continue
    pytest.skip("local PP-OCRv4 mobile ONNX models not available (offline test skip)")


def test_ac30_real_ocr_document_searchable_invisible_and_aligned(make_ocr_document, tmp_path):
    model_dir = _local_model_dir()
    src, snippets = make_ocr_document()
    out_dir = tmp_path / "out"
    report_path = tmp_path / "report.json"
    argv = [
        "-i",
        str(src),
        "-o",
        str(out_dir),
        "-f",
        "pdf",
        "--ocr",
        "--ocr-model-dir",
        str(model_dir),
        "--report",
        str(report_path),
    ]
    assert main(argv) == 0
    dst = out_dir / "ocr_doc_0.pdf"
    data = dst.read_bytes()
    pages, _ = _live_pdf(data)
    assert len(pages) == 1
    # Image pixels match the final source raster (within JPEG tolerance).
    src_img = Image.open(src).convert("RGB")
    jpeg = re.findall(rb"\xff\xd8.*?\xff\xd9", data, re.DOTALL)[-1]
    pdf_img = Image.open(io.BytesIO(jpeg))
    assert pdf_img.size == src_img.size
    for xy in ((0, 0), (45, 48), (45, 118), (45, 188)):
        assert all(
            abs(a - b) <= _TOLERANCE for a, b in zip(pdf_img.getpixel(xy), src_img.getpixel(xy))
        )
    # Key Chinese + English snippets are searchable/copyable from the 3 Tr layer.
    runs = _extract_text_runs(pages[0])
    full_text = "\n".join(run["text"] for run in runs)
    for snippet in snippets:
        assert snippet in full_text, (snippet, full_text)
    # Reading order + coordinates match the three top-to-bottom text lines.
    ys = [run["matrix"][5] for run in runs]
    assert ys == sorted(ys, reverse=True)
    record = json.loads(report_path.read_text(encoding="utf-8"))["records"][0]
    assert record["ocr_status"] == "applied" and record["ocr_chars"] > 0


def test_ac31_real_ocr_solid_empty_and_three_page_merge(
    make_ocr_document, make_solid_image, tmp_path
):
    model_dir = _local_model_dir()
    solid = make_solid_image()
    out_dir = tmp_path / "out"
    report_path = tmp_path / "solid.json"
    assert (
        main(
            [
                "-i",
                str(solid),
                "-o",
                str(out_dir),
                "-f",
                "pdf",
                "--ocr",
                "--ocr-model-dir",
                str(model_dir),
                "--report",
                str(report_path),
            ]
        )
        == 0
    )
    record = json.loads(report_path.read_text(encoding="utf-8"))["records"][0]
    assert record["status"] == "success"
    assert record["ocr_status"] == "ocr-empty" and record["ocr_chars"] == 0
    solid_pages, _ = _live_pdf((out_dir / "solid_0.pdf").read_bytes())
    assert len(solid_pages) == 1 and _extract_text_runs(solid_pages[0]) == []

    merge_in = tmp_path / "merge_in"
    merge_in.mkdir()
    for idx in range(3):
        src, _snippets = make_ocr_document(size=(700, 220), with_cjk=(idx % 2 == 0))
        (merge_in / f"page_{idx}.png").write_bytes(src.read_bytes())
    assert (
        main(
            [
                "-i",
                str(merge_in),
                "-o",
                str(out_dir),
                "-f",
                "pdf",
                "--ocr",
                "--pdf-merge",
                "--ocr-model-dir",
                str(model_dir),
            ]
        )
        == 0
    )
    merged_pages, _ = _live_pdf((out_dir / "merge_in.pdf").read_bytes())
    assert len(merged_pages) == 3
    for idx, page in enumerate(merged_pages):
        runs = _extract_text_runs(page)
        assert any("ImageConv" in run["text"] for run in runs), f"page {idx} missing its text layer"


# --- Additional coverage: --dpi in OCR merge, all-failed cleanup, --frames all ----


def test_merge_ocr_dpi_fallback_and_all_failed_cleanup(fake_ocr, tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    (in_dir / "broken.jpg").write_bytes(b"\x00" * 64)
    report = run_batch(in_dir, tmp_path / "o1", "pdf", ConvertOptions(ocr=True, pdf_merge=True))
    assert report.pdf_merge is None and report.failed_count == 1
    assert report.records[0].ocr_status == "failed"

    Image.new("RGB", (30, 20), (255, 255, 255)).save(in_dir / "meta_less.png")  # no DPI metadata
    ok_report = run_batch(
        in_dir, tmp_path / "o2", "pdf", ConvertOptions(ocr=True, pdf_merge=True, dpi=300)
    )
    assert ok_report.success_count == 1 and ok_report.failed_count == 1
    success = [r for r in ok_report.records if r.status == "success"][0]
    assert success.src_dpi_default is not None and success.src_dpi_default > 0
    assert ok_report.pdf_merge[1] == 1
    merged_pages, _ = _live_pdf((tmp_path / "o2" / "in.pdf").read_bytes())
    assert len(merged_pages) == 1
    mediabox = re.search(
        rb"/MediaBox\s*\[\s*0(?:\.0)?\s+0(?:\.0)?\s+([\d.]+)\s+([\d.]+)\s*\]",
        merged_pages[0]["body"],
    )
    resampled_w, resampled_h = fake_ocr.calls[-1]
    assert float(mediabox.group(1)) == pytest.approx(resampled_w * 72 / 300, abs=0.02)
    assert float(mediabox.group(2)) == pytest.approx(resampled_h * 72 / 300, abs=0.02)
    runs = _extract_text_runs(merged_pages[0])
    assert runs[0]["matrix"][4] == pytest.approx(10 * 72 / 300)  # 10 px at 300 dpi = 2.4 pt


def test_convert_one_frames_all_pdf_ocr_per_frame(fake_ocr, make_animated_gif, tmp_path):
    src = make_animated_gif(frames=2)
    record = convert_one(src, tmp_path / "anim.pdf", "pdf", ConvertOptions(frames="all", ocr=True))
    assert record.status == "success" and record.ocr_status == "applied"
    for idx in (1, 2):
        frame_pdf = tmp_path / f"anim_frame{idx:03d}.pdf"
        pages, _ = _live_pdf(frame_pdf.read_bytes())
        assert len(pages) == 1 and _extract_text_runs(pages[0])[0]["text"] == "Hello World"
    assert fake_ocr.calls == [(16, 16), (16, 16)]
