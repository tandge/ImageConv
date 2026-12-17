"""T-031 tests: M6 orthogonality regression (AC-30..34, ARCHITECTURE section 8).

Two families:

1. OCR x preprocessing x DPI x format orthogonality -- a deterministic
   recording OCR engine proves that OCR always runs on the exact final
   raster (after scan steps, alpha flattening and the DPI resample) and
   that the dual-layer PDF works for all 8 source formats and for the
   ``--ocr --pdf-merge`` two-pass flow.
2. OCR-off zero regression -- ``--ocr-lang`` / ``--ocr-model-dir`` are
   inert without ``--ocr``: the output bytes equal the plain conversion
   and the OCR engine is never constructed.  The full 64-combination
   byte-level zero regression lives in ``test_orthogonality.py`` (T-026)
   and stays untouched by M6.

All samples are generated at runtime; no binaries are committed.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from PIL import Image

from imgconv.core import converter
from imgconv.core.batch import run_batch
from imgconv.core.converter import ConvertOptions, convert_one
from imgconv.core.ocrops import TextBox

_TEXT = "Sample 123"
_PDF_DATES = re.compile(rb"/(?:CreationDate|ModDate)\s*\(D:[^)]*\)\s*")
_SOURCE_FORMATS = ("BMP", "GIF", "JPEG", "PNG", "TIFF", "WEBP", "HEIC", "SVG")
_STEP_ORDER = ["perspective", "orientation", "deskew", "trim", "tone", "color"]


class _RecordingEngine:
    """Fake OCR engine recording the final raster (size, mode) it receives."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple[int, int], str]] = []

    def recognize(self, img: Image.Image) -> list[TextBox]:
        self.calls.append((img.size, img.mode))
        width, height = img.size
        box_w = min(40.0, max(1.0, width / 2))
        box_h = min(20.0, max(1.0, height / 2))
        return [
            TextBox(
                points=((0.0, 0.0), (box_w, 0.0), (box_w, box_h), (0.0, box_h)),
                text=_TEXT,
                score=0.99,
            )
        ]


@pytest.fixture
def recording_engine(monkeypatch) -> _RecordingEngine:
    engine = _RecordingEngine()
    monkeypatch.setattr(converter, "get_ocr_engine", lambda lang, model_dir=None: engine)
    monkeypatch.setattr("imgconv.core.batch.get_ocr_engine", lambda lang, model_dir=None: engine)
    return engine


def _make_source(fmt, make_image, make_heic_image, make_svg) -> tuple[Path, tuple[int, int]]:
    if fmt == "HEIC":
        return make_heic_image(size=(24, 20), color=(120, 130, 140)), (24, 20)
    if fmt == "SVG":
        return make_svg(size=(24, 18), color="#336699", name="m6_src"), (24, 18)
    return make_image(fmt, size=(24, 20)), (24, 20)


def _assert_dual_layer(data: bytes) -> None:
    assert data.startswith(b"%PDF-")
    assert b"3 Tr" in data
    assert f"({_TEXT}) Tj".encode("ascii") in data


# --- OCR x scan x DPI x format orthogonality ----------------------------------


@pytest.mark.parametrize(
    ("name", "overrides", "expected_size", "expected_mode"),
    [
        ("plain", {}, (32, 24), "RGB"),
        ("dpi", {"dpi": 150, "src_dpi": 300}, (16, 12), "RGB"),
        ("tone-auto", {"brightness": "auto", "contrast": "auto"}, (32, 24), "RGB"),
        ("grayscale", {"grayscale": True}, (32, 24), "L"),
        ("bw", {"bw": True}, (32, 24), "1"),
    ],
)
def test_ocr_runs_on_final_raster_with_scan_and_dpi(
    recording_engine,
    make_image,
    tmp_path,
    name,
    overrides,
    expected_size,
    expected_mode,
):
    src = make_image("PNG", size=(32, 24))
    dst = tmp_path / f"{name}.pdf"
    record = convert_one(src, dst, "pdf", ConvertOptions(ocr=True, **overrides))
    assert record.status == "success", record.reason
    assert record.ocr_status == "applied"
    assert record.ocr_chars == len(_TEXT)
    assert recording_engine.calls == [(expected_size, expected_mode)]
    _assert_dual_layer(dst.read_bytes())


def test_ocr_geometry_pipeline_runs_before_ocr(recording_engine, make_document_page, tmp_path):
    src = make_document_page(width=240, height=320)
    dst = tmp_path / "geom.pdf"
    record = convert_one(
        src,
        dst,
        "pdf",
        ConvertOptions(
            ocr=True,
            deskew=True,
            trim=True,
            grayscale=True,
            dpi=300,
            src_dpi=300,
        ),
    )
    assert record.status == "success", record.reason
    assert record.steps is not None
    assert [step.name for step in record.steps] == _STEP_ORDER
    assert record.ocr_status == "applied"
    assert len(recording_engine.calls) == 1
    assert recording_engine.calls[0] == ((240, 320), "L")
    _assert_dual_layer(dst.read_bytes())


@pytest.mark.parametrize("src_fmt", _SOURCE_FORMATS)
def test_ocr_covers_all_8_source_formats_to_pdf(
    recording_engine, make_image, make_heic_image, make_svg, src_fmt, tmp_path
):
    src, expected_size = _make_source(src_fmt, make_image, make_heic_image, make_svg)
    dst = tmp_path / f"{src_fmt.lower()}.pdf"
    record = convert_one(src, dst, "pdf", ConvertOptions(ocr=True))
    assert record.status == "success", record.reason
    assert record.ocr_status == "applied" and record.ocr_chars == len(_TEXT)
    assert recording_engine.calls == [(expected_size, "RGB")]
    _assert_dual_layer(dst.read_bytes())


def test_ocr_merge_orthogonal_with_dpi_and_scan(recording_engine, tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    for index in range(3):
        Image.new("RGB", (60, 40), (255, 255, 255)).save(in_dir / f"page_{index}.png")
    out_dir = tmp_path / "out"
    report = run_batch(
        in_dir,
        out_dir,
        "pdf",
        ConvertOptions(
            ocr=True,
            pdf_merge=True,
            dpi=150,
            src_dpi=300,
            deskew=True,
            trim=True,
            grayscale=True,
        ),
    )
    merged = out_dir / "in.pdf"
    assert (report.success_count, report.failed_count) == (3, 0)
    assert report.pdf_merge == (merged, 3)
    assert recording_engine.calls == [((30, 20), "L")] * 3
    data = merged.read_bytes()
    _assert_dual_layer(data)
    assert data.count(b"3 Tr") == 3
    assert data.count(f"({_TEXT}) Tj".encode("ascii")) == 3
    for record in report.records:
        assert record.status == "success"
        assert record.ocr_status == "applied" and record.ocr_chars == len(_TEXT)
        assert record.steps is not None
        assert [step.name for step in record.steps] == _STEP_ORDER


# --- OCR-off zero regression ----------------------------------------------------


def test_ocr_flags_inert_without_ocr_single_pdf(make_image, monkeypatch, tmp_path):
    def _forbid(*_args, **_kwargs):
        raise AssertionError("OCR engine must not be constructed without --ocr")

    monkeypatch.setattr(converter, "get_ocr_engine", _forbid)
    src = make_image("PNG")
    plain = convert_one(src, tmp_path / "run1" / "same.pdf", "pdf", ConvertOptions())
    inert = convert_one(
        src,
        tmp_path / "run2" / "same.pdf",
        "pdf",
        ConvertOptions(ocr=False, ocr_lang="en", ocr_model_dir=tmp_path / "missing_models"),
    )
    assert plain.status == inert.status == "success"
    assert plain.ocr_status is None and inert.ocr_status is None
    assert plain.ocr_chars == 0 and inert.ocr_chars == 0
    a = _PDF_DATES.sub(b"", (tmp_path / "run1" / "same.pdf").read_bytes())
    b = _PDF_DATES.sub(b"", (tmp_path / "run2" / "same.pdf").read_bytes())
    assert a == b
    assert b"3 Tr" not in a


@pytest.mark.parametrize("src_fmt", _SOURCE_FORMATS)
def test_ocr_flags_inert_without_ocr_across_sources(
    make_image, make_heic_image, make_svg, monkeypatch, src_fmt, tmp_path
):
    def _forbid(*_args, **_kwargs):
        raise AssertionError("OCR engine must not be constructed without --ocr")

    monkeypatch.setattr(converter, "get_ocr_engine", _forbid)
    monkeypatch.setattr("imgconv.core.batch.get_ocr_engine", _forbid)
    src, _size = _make_source(src_fmt, make_image, make_heic_image, make_svg)
    dst = tmp_path / f"{src_fmt.lower()}.pdf"
    record = convert_one(
        src,
        dst,
        "pdf",
        ConvertOptions(ocr=False, ocr_lang="en", ocr_model_dir=tmp_path / "missing_models"),
    )
    assert record.status == "success", record.reason
    assert record.ocr_status is None and record.ocr_chars == 0
    data = dst.read_bytes()
    assert data.startswith(b"%PDF-") and b"3 Tr" not in data
