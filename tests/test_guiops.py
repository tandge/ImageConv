"""T-GUI-00 tests: core GUI adapter APIs (FR-19~23, AC-36~39/42 support).

Covers ``converter.prepare_page``, ``pdfops.merge_pdf_pages`` and
``imgconv.core.guiops`` (import pre-check, merged PDF export in plain and
OCR modes).  Every sample image is generated at runtime by ``conftest.py``;
OCR is exercised with a deterministic fake engine so tests stay offline and
never touch the network.  No test imports a GUI toolkit.
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import io
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from PIL import Image

from imgconv.core import converter, guiops, pdfops
from imgconv.core.batch import scan_files
from imgconv.core.converter import ConvertOptions, convert_one, prepare_page
from imgconv.core.dpiops import PLATFORM_DEFAULT_DPI
from imgconv.core.errors import EncodeError, FileSystemError, OcrError, ParamError
from imgconv.core.ocrops import TextBox
from imgconv.core.pdfops import merge_pdf, merge_pdf_pages

__all__: list[str] = []

_TOLERANCE = 12
_OBJ_RE = re.compile(rb"(?m)^(\d+)\s+(\d+)\s+obj\b(.*?)endobj\b", re.DOTALL)
_TRAILER_RE = re.compile(rb"startxref\s+(\d+)\s+%%EOF")


# --- Independent stdlib PDF structure / text-layer reader -------------------------


def _unescape_literal(raw: bytes) -> bytes:
    out = bytearray()
    idx = 0
    escapes = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}
    while idx < len(raw):
        byte = raw[idx]
        idx += 1
        if byte == 0x5C and idx < len(raw):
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
                continue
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


def _page_images(data: bytes, count: int) -> list[Image.Image]:
    streams = re.findall(rb"\xff\xd8.*?\xff\xd9", data, re.DOTALL)
    assert len(streams) >= count, "not enough embedded page images"
    return [Image.open(io.BytesIO(stream)) for stream in streams[-count:]]


def _media_box(page: dict) -> tuple[float, float]:
    match = re.search(rb"/MediaBox\s*\[\s*[\d.]+\s+[\d.]+\s+([\d.]+)\s+([\d.]+)\s*\]", page["body"])
    assert match
    return float(match.group(1)), float(match.group(2))


def _media_boxes(data: bytes) -> list[tuple[float, float]]:
    pages, _offsets = _live_pdf(data)
    return [_media_box(page) for page in pages]


def _assert_pixel(pixel: tuple[int, ...], expected: tuple[int, int, int]) -> None:
    assert all(abs(a - b) <= _TOLERANCE for a, b in zip(pixel[:3], expected)), (pixel, expected)


def _snapshot_files(paths: list[Path]) -> dict[Path, tuple[int, str]]:
    return {
        path: (path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
        for path in paths
    }


class _FakeOcrEngine:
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
                    text="Chinese",
                    score=0.98,
                ),
            ]
        )

    def recognize(self, img: Image.Image) -> list[TextBox]:
        self.calls.append((img.width, img.height))
        return self._fn(img)


def _box(text: str, y: float = 10.0) -> TextBox:
    return TextBox(
        points=((10.0, y), (60.0, y), (60.0, y + 12.0), (10.0, y + 12.0)),
        text=text,
        score=0.99,
    )


def _make_colored(
    tmp_path: Path, name: str, size: tuple[int, int], color: tuple[int, int, int]
) -> Path:
    path = tmp_path / name
    Image.new("RGB", size, color).save(path, format="PNG")
    return path


# --- prepare_page ------------------------------------------------------------------


def test_prepare_page_matches_cli_pdf_pixels_and_steps(tmp_path, make_dpi_image):
    src = make_dpi_image(fmt="PNG", size=(40, 20), dpi=(150.0, 150.0), color=(200, 30, 40))
    opts = ConvertOptions(orient="90", grayscale=True, dpi=300)
    page, steps = prepare_page(src, opts)
    assert page.mode == "L"
    assert page.size == (40, 80)
    assert isinstance(steps, list) and len(steps) == 6
    assert any(step.status == "applied" for step in steps)

    core_pages = list(converter._iter_prepared_pages(src, opts))
    assert len(core_pages) == 1
    core_page, core_steps = core_pages[0]
    assert page.tobytes() == core_page.tobytes()
    assert steps == core_steps
    iter_page = next(converter.iter_pdf_pages(src, opts))
    assert page.tobytes() == iter_page.tobytes()

    dst = tmp_path / "cli.pdf"
    record = convert_one(src, dst, "pdf", opts)
    assert record.status == "success", record.reason
    assert record.steps == steps
    data = dst.read_bytes()
    assert _media_boxes(data) == [pytest.approx((40 * 72 / 300, 80 * 72 / 300), abs=0.02)]
    decoded = _page_images(data, 1)[0]
    assert decoded.size == (40, 80)
    for xy in ((0, 0), (20, 40), (39, 79)):
        _assert_pixel(decoded.getpixel(xy), page.convert("RGB").getpixel(xy))


def test_prepare_page_alpha_no_ocr_and_no_writes(monkeypatch, make_transparent_png, tmp_path):
    src = make_transparent_png(opaque_color=(200, 30, 40), transparent_color=(10, 20, 30))

    def _unexpected_engine(*_args, **_kwargs):
        raise AssertionError("prepare_page must not trigger OCR")

    monkeypatch.setattr(converter, "get_ocr_engine", _unexpected_engine)
    before = sorted(path.name for path in tmp_path.iterdir())

    page, steps = prepare_page(
        src,
        ConvertOptions(
            bg=(0, 0, 255),
            ocr=True,
            ocr_lang="en",
            ocr_model_dir=tmp_path / "missing",
        ),
    )
    assert steps == []
    assert page.mode == "RGB"
    assert page.getpixel((4, 8))[:3] == (200, 30, 40)
    assert page.getpixel((12, 8))[:3] == (0, 0, 255)
    white_page, _ = prepare_page(src, ConvertOptions())
    assert white_page.getpixel((12, 8))[:3] == (255, 255, 255)
    assert sorted(path.name for path in tmp_path.iterdir()) == before


def test_prepare_page_gif_first_frame_even_for_frames_all(make_animated_gif):
    src = make_animated_gif(frames=3)
    first_page, first_steps = prepare_page(src, ConvertOptions())
    all_page, all_steps = prepare_page(src, ConvertOptions(frames="all"))
    assert first_page.size == all_page.size == (16, 16)
    assert first_page.tobytes() == all_page.tobytes()
    assert first_steps == all_steps == []
    _assert_pixel(all_page.getpixel((8, 8)), (0, 80, 120))


# --- merge_pdf_pages ---------------------------------------------------------------


def test_merge_pdf_pages_order_and_independent_resolution(tmp_path):
    dst = tmp_path / "deep" / "nested" / "out.pdf"
    pages = [
        (Image.new("RGB", (60, 30), (255, 0, 0)), 72.0),
        (Image.new("RGB", (40, 20), (0, 255, 0)), 144.0),
        (Image.new("RGB", (30, 60), (0, 0, 255)), 36.0),
    ]
    assert merge_pdf_pages(pages, dst) == dst
    assert dst.exists()
    data = dst.read_bytes()
    assert len(_live_pdf(data)[0]) == 3
    boxes = _media_boxes(data)
    assert boxes[0] == pytest.approx((60.0, 30.0), abs=0.02)
    assert boxes[1] == pytest.approx((20.0, 10.0), abs=0.02)
    assert boxes[2] == pytest.approx((60.0, 120.0), abs=0.02)
    decoded = _page_images(data, 3)
    assert [page.size for page in decoded] == [(60, 30), (40, 20), (30, 60)]
    for page, color in zip(decoded, [(255, 0, 0), (0, 255, 0), (0, 0, 255)]):
        _assert_pixel(page.getpixel((1, 1)), color)


def test_merge_pdf_pages_consumes_lazy_generator_page_by_page(tmp_path):
    dst = tmp_path / "lazy.pdf"
    consumed: list[int] = []

    def generate():
        consumed.append(0)
        yield Image.new("RGB", (10, 10), (255, 0, 0)), 72.0
        # The first page must already be written before the second is asked for.
        assert dst.exists() and consumed == [0]
        consumed.append(1)
        yield Image.new("RGB", (20, 10), (0, 255, 0)), 72.0

    merge_pdf_pages(generate(), dst)
    assert consumed == [0, 1]
    data = dst.read_bytes()
    boxes = _media_boxes(data)
    assert boxes[0] == pytest.approx((10.0, 10.0), abs=0.02)
    assert boxes[1] == pytest.approx((20.0, 10.0), abs=0.02)


def test_merge_pdf_pages_empty_alpha_errors_and_merge_pdf_unchanged(tmp_path):
    missing = tmp_path / "no_such_dir" / "x.pdf"
    with pytest.raises(ParamError, match="at least one"):
        merge_pdf_pages(iter([]), missing)
    assert not missing.parent.exists()

    alpha_dst = merge_pdf_pages(
        [
            (Image.new("RGBA", (8, 8), (255, 0, 0, 255)), 72.0),
            (Image.new("RGBA", (6, 6), (0, 255, 0, 0)), 72.0),
        ],
        tmp_path / "alpha.pdf",
    )
    data = alpha_dst.read_bytes()
    assert b"/SMask" not in data
    decoded = _page_images(data, 2)
    _assert_pixel(decoded[0].getpixel((1, 1)), (255, 0, 0))
    _assert_pixel(decoded[1].getpixel((1, 1)), (255, 255, 255))

    legacy = merge_pdf(
        [Image.new("RGB", (80, 40), (1, 2, 3)), Image.new("RGB", (40, 20), (4, 5, 6))],
        tmp_path / "legacy.pdf",
        dpi=144,
    )
    legacy_boxes = _media_boxes(legacy.read_bytes())
    assert legacy_boxes[0] == pytest.approx((40.0, 20.0), abs=0.02)
    assert legacy_boxes[1] == pytest.approx((20.0, 10.0), abs=0.02)

    blocker = tmp_path / "blocker"
    blocker.write_bytes(b"file, not a directory")
    with pytest.raises(FileSystemError):
        merge_pdf_pages([(Image.new("RGB", (4, 4)), 72.0)], blocker / "sub" / "x.pdf")
    directory_target = tmp_path / "adir"
    directory_target.mkdir()
    with pytest.raises(EncodeError):
        merge_pdf_pages([(Image.new("RGB", (4, 4)), 72.0)], directory_target)


# --- normalize_source_key ----------------------------------------------------------


def test_normalize_source_key_matches_normcase_realpath(tmp_path, monkeypatch):
    target_dir = tmp_path / "Sub"
    target_dir.mkdir()
    target = target_dir / "IMG.png"
    Image.new("RGB", (4, 4)).save(target)
    expected = os.path.normcase(os.path.realpath(target))
    assert guiops.normalize_source_key(target) == expected
    redundant = Path(os.path.join(str(tmp_path), ".", "Sub", "..", "Sub", "IMG.png"))
    assert guiops.normalize_source_key(redundant) == expected

    monkeypatch.chdir(tmp_path)
    relative = Path("Sub") / "IMG.png"
    assert guiops.normalize_source_key(relative) == expected
    assert guiops.normalize_source_key(relative) == guiops.normalize_source_key(target)
    if os.name == "nt":
        assert guiops.normalize_source_key(target) == guiops.normalize_source_key(target).lower()

    link = tmp_path / "link.png"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pass  # Windows without symlink privilege: relative/redundant checks above stand
    else:
        assert guiops.normalize_source_key(link) == expected


# --- inspect_import_paths ----------------------------------------------------------


def test_inspect_import_paths_preserves_order_and_classifies(
    tmp_path, make_heic_image, make_svg, make_corrupt_image
):
    png = _make_colored(tmp_path, "z_valid.png", (8, 8), (1, 2, 3))
    heic = make_heic_image()
    svg = make_svg(size=(20, 10))
    corrupt = make_corrupt_image(name="bad.jpg")
    unsupported = tmp_path / "note.txt"
    unsupported.write_text("not an image", encoding="utf-8")
    no_ext = tmp_path / "README"
    no_ext.write_text("no extension", encoding="utf-8")
    upper = tmp_path / "UPPER.PNG"
    Image.new("RGB", (6, 6), (9, 8, 7)).save(upper, format="PNG")
    jpg = tmp_path / "a_valid.jpg"
    Image.new("RGB", (5, 5), (4, 5, 6)).save(jpg, format="JPEG")

    paths = [png, corrupt, unsupported, heic, svg, upper, no_ext, jpg]
    before = _snapshot_files([path for path in paths if path.is_file()])
    candidates = guiops.inspect_import_paths(paths)
    assert [candidate.src for candidate in candidates] == paths
    assert [candidate.status for candidate in candidates] == [
        "ok",
        "failed",
        "skipped",
        "ok",
        "ok",
        "ok",
        "skipped",
        "ok",
    ]
    assert candidates[2].reason == "unsupported format: .txt"
    assert candidates[6].reason == "unsupported format: (no extension)"
    assert candidates[1].reason
    assert "bad.jpg" in candidates[1].reason
    assert _snapshot_files([path for path in paths if path.is_file()]) == before


def test_inspect_import_paths_handles_directories_recursion_and_missing(tmp_path):
    tree = tmp_path / "tree"
    (tree / "sub" / "deep").mkdir(parents=True)
    _make_colored(tree, "a.png", (8, 8), (1, 2, 3))
    (tree / "b.txt").write_text("skip", encoding="utf-8")
    _make_colored(tree / "sub", "c.png", (8, 8), (4, 5, 6))
    _make_colored(tree / "sub" / "deep", "d.jpg", (8, 8), (7, 8, 9))
    empty = tmp_path / "empty"
    empty.mkdir()
    single = tmp_path / "single.png"
    Image.new("RGB", (4, 4), (2, 3, 4)).save(single)
    missing = tmp_path / "missing.png"

    assert guiops.inspect_import_paths([empty]) == []

    expanded = guiops.inspect_import_paths([tree])
    assert [candidate.src for candidate in expanded] == scan_files(tree, recursive=True)
    assert [candidate.status for candidate in expanded] == ["ok", "skipped", "ok", "ok"]

    flat = guiops.inspect_import_paths([tree], recursive=False)
    assert [candidate.src for candidate in flat] == scan_files(tree, recursive=False)
    assert [candidate.status for candidate in flat] == ["ok", "skipped"]

    mixed = guiops.inspect_import_paths([single, missing, tree])
    assert mixed[0].src == single and mixed[0].status == "ok"
    assert mixed[1].src == missing and mixed[1].status == "failed"
    assert "does not exist" in mixed[1].reason
    assert [candidate.src for candidate in mixed[2:]] == scan_files(tree, recursive=True)


def test_inspect_import_paths_releases_decoded_images(monkeypatch, tmp_path):
    class _Probe:
        def __init__(self, fail: bool) -> None:
            self.fail = fail
            self.loads = 0
            self.closed = 0

        def load(self) -> None:
            self.loads += 1
            if self.fail:
                raise OSError("simulated load failure")

        def close(self) -> None:
            self.closed += 1

    ok = tmp_path / "ok.png"
    ok.write_bytes(b"not decoded directly")
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"not decoded directly")
    probes: dict[Path, _Probe] = {}

    def fake_decode(src, opts):
        probe = _Probe(fail=src.name == "bad.png")
        probes[src] = probe
        return probe

    monkeypatch.setattr(guiops, "decode_image", fake_decode)
    candidates = guiops.inspect_import_paths([ok, bad])
    assert [candidate.status for candidate in candidates] == ["ok", "failed"]
    assert "simulated load failure" in candidates[1].reason
    assert probes[ok].loads == 1 and probes[ok].closed == 1
    assert probes[bad].loads == 1 and probes[bad].closed == 1


# --- export_merged_pdf: plain mode -------------------------------------------------


def test_export_merged_pdf_plain_order_records_and_fields(tmp_path, make_dpi_image):
    b_src = make_dpi_image(fmt="PNG", size=(60, 30), dpi=(144.0, 144.0), color=(255, 0, 0))
    a_src = _make_colored(tmp_path, "a_green.png", (40, 20), (0, 255, 0))
    c_src = _make_colored(tmp_path, "c_blue.png", (80, 40), (0, 0, 255))
    # List order (b, a, c) is deliberately different from filename order.
    items = [
        (b_src, ConvertOptions(dpi=144)),
        (a_src, ConvertOptions(orient="90")),
        (c_src, ConvertOptions(grayscale=True)),
    ]
    before = _snapshot_files([b_src, a_src, c_src])
    dst = tmp_path / "merged.pdf"
    result = guiops.export_merged_pdf(items, dst)

    assert result.dst == dst and result.pages == 3
    assert [record.src for record in result.records] == [b_src, a_src, c_src]
    assert [record.status for record in result.records] == ["success"] * 3
    merged_size = dst.stat().st_size
    assert all(record.dst == dst for record in result.records)
    assert all(record.out_size == merged_size and merged_size > 0 for record in result.records)
    assert all(record.ocr_status is None and record.ocr_chars == 0 for record in result.records)

    dpi_record, orient_record, gray_record = result.records
    assert dpi_record.src_dpi_default is None
    assert dpi_record.steps is None
    assert orient_record.src_dpi_default is None
    assert orient_record.steps and any(step.status == "applied" for step in orient_record.steps)
    assert gray_record.src_dpi_default is None
    assert gray_record.steps and any(step.status == "applied" for step in gray_record.steps)

    data = dst.read_bytes()
    assert len(_live_pdf(data)[0]) == 3
    boxes = _media_boxes(data)
    assert boxes[0] == pytest.approx((60 * 72 / 144, 30 * 72 / 144), abs=0.02)
    assert boxes[0] == pytest.approx((30.0, 15.0), abs=0.02)
    assert boxes[1] == pytest.approx((20.0, 40.0), abs=0.02)
    assert boxes[2] == pytest.approx((80.0, 40.0), abs=0.02)

    decoded = _page_images(data, 3)
    assert [page.size for page in decoded] == [(60, 30), (20, 40), (80, 40)]
    _assert_pixel(decoded[0].getpixel((1, 1)), (255, 0, 0))
    _assert_pixel(decoded[1].getpixel((1, 1)), (0, 255, 0))
    gray_pixel = decoded[2].getpixel((1, 1))
    assert abs(gray_pixel[0] - gray_pixel[1]) <= 2 and abs(gray_pixel[1] - gray_pixel[2]) <= 2
    assert _snapshot_files([b_src, a_src, c_src]) == before


def test_export_merged_pdf_plain_per_item_dpi_and_fallback(tmp_path, make_dpi_image):
    meta_src = make_dpi_image(fmt="PNG", size=(40, 20), dpi=(150.0, 150.0), color=(200, 30, 40))
    plain_a = _make_colored(tmp_path, "plain_a.png", (40, 20), (10, 200, 20))
    plain_b = _make_colored(tmp_path, "plain_b.png", (40, 20), (10, 20, 200))
    items = [
        (meta_src, ConvertOptions(dpi=300)),
        (plain_a, ConvertOptions(dpi=150)),
        (plain_b, ConvertOptions()),
        (meta_src, ConvertOptions(dpi=150, src_dpi=150)),
    ]
    expected_pages = []
    for src, opts in items:
        page, steps = prepare_page(src, opts)
        try:
            assert steps == []
            expected_pages.append(page.size)
        finally:
            page.close()

    result = guiops.export_merged_pdf(items, tmp_path / "out.pdf")
    assert result.pages == 4
    assert [record.status for record in result.records] == ["success"] * 4
    assert [record.src_dpi_default for record in result.records] == [
        None,
        PLATFORM_DEFAULT_DPI,
        None,
        None,
    ]
    assert all(record.steps is None for record in result.records)

    data = result.dst.read_bytes()
    decoded = _page_images(data, 4)
    assert [page.size for page in decoded] == expected_pages
    assert expected_pages[0] == (80, 40)
    resolutions = [300, 150, 72, 150]
    boxes = _media_boxes(data)
    for box, (width, height), resolution in zip(boxes, expected_pages, resolutions):
        expected = (width * 72 / resolution, height * 72 / resolution)
        assert box == pytest.approx(expected, abs=0.02)


def test_export_merged_pdf_plain_isolates_corrupt_and_missing_items(tmp_path, make_corrupt_image):
    first = _make_colored(tmp_path, "first.png", (20, 10), (250, 10, 20))
    corrupt = make_corrupt_image(name="broken.jpg")
    missing = tmp_path / "missing.png"
    second = _make_colored(tmp_path, "second.png", (10, 30), (20, 10, 250))
    dst = tmp_path / "merged.pdf"
    result = guiops.export_merged_pdf(
        [
            (first, ConvertOptions()),
            (corrupt, ConvertOptions()),
            (missing, ConvertOptions()),
            (second, ConvertOptions()),
        ],
        dst,
    )
    assert result.dst == dst and result.pages == 2
    assert [record.src for record in result.records] == [first, corrupt, missing, second]
    assert [record.status for record in result.records] == [
        "success",
        "failed",
        "failed",
        "success",
    ]
    merged_size = dst.stat().st_size
    for index in (0, 3):
        record = result.records[index]
        assert record.dst == dst and record.out_size == merged_size
        assert record.reason == "" and record.steps is None
    for index, src in ((1, corrupt), (2, missing)):
        record = result.records[index]
        assert record.dst == dst and record.out_size == 0
        assert record.reason and record.steps is None
        assert record.ocr_status is None and record.ocr_chars == 0
        assert record.src == src

    data = dst.read_bytes()
    decoded = _page_images(data, 2)
    assert [page.size for page in decoded] == [(20, 10), (10, 30)]
    _assert_pixel(decoded[0].getpixel((1, 1)), (250, 10, 20))
    _assert_pixel(decoded[1].getpixel((1, 1)), (20, 10, 250))


def test_export_merged_pdf_plain_empty_and_all_failed_produce_no_file(tmp_path, make_corrupt_image):
    empty_dst = tmp_path / "empty_dir" / "out.pdf"
    empty = guiops.export_merged_pdf([], empty_dst)
    assert empty.dst is None and empty.pages == 0 and empty.records == []
    assert not empty_dst.exists() and not empty_dst.parent.exists()

    bad_a = make_corrupt_image(name="bad_a.jpg")
    bad_b = make_corrupt_image(name="bad_b.jpg")
    failed_dst = tmp_path / "failed_dir" / "out.pdf"
    failed = guiops.export_merged_pdf(
        [(bad_a, ConvertOptions()), (bad_b, ConvertOptions(dpi=300))], failed_dst
    )
    assert failed.dst is None and failed.pages == 0
    assert [record.src for record in failed.records] == [bad_a, bad_b]
    assert [record.status for record in failed.records] == ["failed", "failed"]
    assert all(record.dst == failed_dst for record in failed.records)
    assert all(record.reason for record in failed.records)
    assert all(record.out_size == 0 for record in failed.records)
    assert not failed_dst.exists() and not failed_dst.parent.exists()


def test_export_merged_pdf_plain_conflict_suffixes_never_overwrite(tmp_path):
    src = _make_colored(tmp_path, "src.png", (16, 12), (120, 40, 200))
    dst = tmp_path / "out.pdf"
    first_existing = tmp_path / "out_1.pdf"
    dst.write_bytes(b"original")
    first_existing.write_bytes(b"first")

    first = guiops.export_merged_pdf([(src, ConvertOptions())], dst)
    assert first.dst == tmp_path / "out_2.pdf" and first.pages == 1
    assert dst.read_bytes() == b"original"
    assert first_existing.read_bytes() == b"first"
    assert first.records[0].dst == first.dst

    second = guiops.export_merged_pdf([(src, ConvertOptions())], dst)
    assert second.dst == tmp_path / "out_3.pdf" and second.pages == 1
    assert dst.read_bytes() == b"original"
    assert first_existing.read_bytes() == b"first"
    assert second.records[0].dst == second.dst


def test_export_merged_pdf_plain_ignores_frames_and_ocr_options(
    monkeypatch, tmp_path, make_animated_gif
):
    def _unexpected_engine(*_args, **_kwargs):
        raise AssertionError("plain export must not initialise the OCR engine")

    monkeypatch.setattr(guiops, "get_ocr_engine", _unexpected_engine)
    gif = make_animated_gif(frames=4)
    before = _snapshot_files([gif])
    opts = ConvertOptions(
        frames="all",
        ocr=True,
        ocr_lang="en",
        ocr_model_dir=tmp_path / "missing_models",
    )
    result = guiops.export_merged_pdf([(gif, opts)], tmp_path / "gif.pdf", ocr=False)
    assert result.dst is not None and result.pages == 1
    assert [record.status for record in result.records] == ["success"]
    record = result.records[0]
    assert record.steps is None and record.src_dpi_default is None
    assert record.ocr_status is None and record.ocr_chars == 0
    data = result.dst.read_bytes()
    assert len(_live_pdf(data)[0]) == 1
    assert b"3 Tr" not in data
    decoded = _page_images(data, 1)[0]
    assert decoded.size == (16, 16)
    _assert_pixel(decoded.getpixel((8, 8)), (0, 80, 120))
    assert _snapshot_files([gif]) == before


def test_export_merged_pdf_plain_fatal_failures_propagate(monkeypatch, tmp_path):
    src = _make_colored(tmp_path, "src.png", (10, 10), (1, 2, 3))

    def _boom(_pages, dst):
        raise EncodeError(Path(dst), "simulated merge failure")

    monkeypatch.setattr(guiops, "merge_pdf_pages", _boom)
    with pytest.raises(EncodeError, match="simulated merge failure"):
        guiops.export_merged_pdf([(src, ConvertOptions())], tmp_path / "a.pdf")
    monkeypatch.undo()

    blocker = tmp_path / "blocker"
    blocker.write_bytes(b"not a directory")
    with pytest.raises(FileSystemError):
        guiops.export_merged_pdf([(src, ConvertOptions())], blocker / "sub" / "b.pdf")


# --- export_merged_pdf: OCR mode ---------------------------------------------------


def test_export_merged_pdf_ocr_order_text_layer_and_records(monkeypatch, tmp_path):
    z_src = _make_colored(tmp_path, "z_red.png", (40, 20), (255, 0, 0))
    a_src = _make_colored(tmp_path, "a_green.png", (60, 30), (0, 255, 0))
    m_src = _make_colored(tmp_path, "m_blue.png", (30, 40), (0, 0, 255))
    texts = {
        (40, 20): [_box("Hello World", 2.0), _box("中文测试", 4.0)],
        (60, 30): [_box("Beta", 2.0)],
        (30, 40): [],
    }
    engine = _FakeOcrEngine(lambda img: texts[(img.width, img.height)])
    engine_args: list[tuple[str, Path | None]] = []

    def factory(lang, model_dir=None):
        engine_args.append((lang, model_dir))
        return engine

    monkeypatch.setattr(guiops, "get_ocr_engine", factory)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    items = [
        (z_src, ConvertOptions()),
        (a_src, ConvertOptions(grayscale=True)),
        (m_src, ConvertOptions()),
    ]
    before = _snapshot_files([z_src, a_src, m_src])
    dst = tmp_path / "ocr.pdf"
    result = guiops.export_merged_pdf(items, dst, ocr=True)

    assert engine_args == [("ch", None)]
    assert engine.calls == [(40, 20), (60, 30), (30, 40)]
    assert list(scratch.iterdir()) == []
    assert result.dst == dst and result.pages == 3
    assert [record.src for record in result.records] == [z_src, a_src, m_src]
    assert [record.status for record in result.records] == ["success"] * 3
    merged_size = dst.stat().st_size
    assert all(record.dst == dst and record.out_size == merged_size for record in result.records)
    assert [record.ocr_status for record in result.records] == [
        "applied",
        "applied",
        "ocr-empty",
    ]
    assert [record.ocr_chars for record in result.records] == [
        len("Hello World") + len("中文测试"),
        len("Beta"),
        0,
    ]
    assert result.records[0].steps is None
    assert result.records[1].steps and any(
        step.status == "applied" for step in result.records[1].steps
    )
    assert result.records[2].steps is None
    assert all(record.src_dpi_default is None for record in result.records)

    data = dst.read_bytes()
    pages, _offsets = _live_pdf(data)
    assert len(pages) == 3
    boxes = _media_boxes(data)
    assert boxes[0] == pytest.approx((40.0, 20.0), abs=0.02)
    assert boxes[1] == pytest.approx((60.0, 30.0), abs=0.02)
    assert boxes[2] == pytest.approx((30.0, 40.0), abs=0.02)
    decoded = _page_images(data, 3)
    assert [page.size for page in decoded] == [(40, 20), (60, 30), (30, 40)]
    for decoded_page, (src, opts) in zip(decoded, items):
        expected, _steps = prepare_page(src, opts)
        try:
            rgb = expected.convert("RGB")
            for xy in ((0, 0), (5, 5)):
                _assert_pixel(decoded_page.getpixel(xy), rgb.getpixel(xy))
        finally:
            expected.close()

    runs_page0 = _extract_text_runs(pages[0])
    assert [run["text"] for run in runs_page0] == ["Hello World", "中文测试"]
    assert runs_page0[0]["encoding"] == b"WinAnsiEncoding"
    assert runs_page0[1]["encoding"] == b"UniGB-UCS2-H"
    assert runs_page0[0]["matrix"] == pytest.approx((1.0, 0.0, 0.0, 1.0, 10.0, 6.0))
    assert runs_page0[1]["matrix"] == pytest.approx((1.0, 0.0, 0.0, 1.0, 10.0, 4.0))
    assert runs_page0[0]["size"] == pytest.approx(12.0)
    assert runs_page0[1]["size"] == pytest.approx(12.0)

    runs_page1 = _extract_text_runs(pages[1])
    assert [run["text"] for run in runs_page1] == ["Beta"]
    assert runs_page1[0]["matrix"] == pytest.approx((1.0, 0.0, 0.0, 1.0, 10.0, 16.0))
    assert runs_page1[0]["size"] == pytest.approx(12.0)
    assert _extract_text_runs(pages[2]) == []
    assert _snapshot_files([z_src, a_src, m_src]) == before


def test_export_merged_pdf_ocr_per_page_resolution_and_fallback(
    monkeypatch, tmp_path, make_dpi_image
):
    meta_src = make_dpi_image(fmt="PNG", size=(40, 20), dpi=(150.0, 150.0), color=(200, 30, 40))
    plain_a = _make_colored(tmp_path, "plain_a.png", (40, 20), (10, 200, 20))
    plain_b = _make_colored(tmp_path, "plain_b.png", (40, 20), (10, 20, 200))
    items = [
        (meta_src, ConvertOptions(dpi=300)),
        (plain_a, ConvertOptions(dpi=150)),
        (plain_b, ConvertOptions()),
    ]
    expected: list[tuple[tuple[int, int], float]] = []
    for src, opts in items:
        page, _steps = prepare_page(src, opts)
        try:
            resolution = float(opts.dpi) if opts.dpi is not None else 72.0
            expected.append((page.size, resolution))
        finally:
            page.close()
    assert expected[0] == ((80, 40), 300.0)
    assert expected[2] == ((40, 20), 72.0)

    texts_by_size = {size: f"Page {idx}" for idx, (size, _res) in enumerate(expected)}
    engine = _FakeOcrEngine(lambda img: [_box(texts_by_size[img.size], 2.0)])
    engine_args: list[tuple[str, Path | None]] = []

    def factory(lang, model_dir=None):
        engine_args.append((lang, model_dir))
        return engine

    monkeypatch.setattr(guiops, "get_ocr_engine", factory)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    dst = tmp_path / "ocr_dpi.pdf"
    result = guiops.export_merged_pdf(items, dst, ocr=True)
    assert engine_args == [("ch", None)]
    assert engine.calls == [size for size, _res in expected]
    assert list(scratch.iterdir()) == []
    assert result.dst == dst and result.pages == 3
    assert [record.src_dpi_default for record in result.records] == [
        None,
        PLATFORM_DEFAULT_DPI,
        None,
    ]
    assert [record.ocr_status for record in result.records] == ["applied"] * 3
    assert [record.ocr_chars for record in result.records] == [
        len("Page 0"),
        len("Page 1"),
        len("Page 2"),
    ]

    data = dst.read_bytes()
    pages, _offsets = _live_pdf(data)
    assert len(pages) == 3
    boxes = _media_boxes(data)
    for idx, (box, (size, resolution)) in enumerate(zip(boxes, expected)):
        width_pt = size[0] * 72.0 / resolution
        height_pt = size[1] * 72.0 / resolution
        assert box == pytest.approx((width_pt, height_pt), abs=0.02)
        runs = _extract_text_runs(pages[idx])
        assert [run["text"] for run in runs] == [f"Page {idx}"]
        scale_x = width_pt / size[0]
        scale_y = height_pt / size[1]
        assert runs[0]["matrix"] == pytest.approx(
            (1.0, 0.0, 0.0, 1.0, 10.0 * scale_x, height_pt - 14.0 * scale_y),
            abs=0.01,
        )
        assert runs[0]["size"] == pytest.approx(12.0 * scale_y, abs=0.01)


def test_export_merged_pdf_ocr_isolates_corrupt_and_recognition_failures(
    monkeypatch, tmp_path, make_corrupt_image
):
    good_a = _make_colored(tmp_path, "good_a.png", (40, 20), (255, 0, 0))
    corrupt = make_corrupt_image(name="broken.jpg")
    failing = _make_colored(tmp_path, "failing.png", (50, 25), (0, 255, 0))
    good_b = _make_colored(tmp_path, "good_b.png", (60, 30), (0, 0, 255))

    def recognize_fn(img: Image.Image) -> list[TextBox]:
        if img.size == (50, 25):
            raise OcrError(Path("ocr"), "simulated recognition failure")
        return [_box(f"W{img.width}", 2.0)]

    engine = _FakeOcrEngine(recognize_fn)
    monkeypatch.setattr(guiops, "get_ocr_engine", lambda lang, model_dir=None: engine)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    items = [
        (good_a, ConvertOptions()),
        (corrupt, ConvertOptions()),
        (failing, ConvertOptions()),
        (good_b, ConvertOptions()),
    ]
    dst = tmp_path / "ocr_isolated.pdf"
    result = guiops.export_merged_pdf(items, dst, ocr=True)

    assert engine.calls == [(40, 20), (50, 25), (60, 30)]
    assert list(scratch.iterdir()) == []
    assert result.dst == dst and result.pages == 2
    assert [record.src for record in result.records] == [good_a, corrupt, failing, good_b]
    assert [record.status for record in result.records] == [
        "success",
        "failed",
        "failed",
        "success",
    ]
    merged_size = dst.stat().st_size
    for index in (0, 3):
        record = result.records[index]
        assert record.dst == dst and record.out_size == merged_size
        assert record.ocr_status == "applied" and record.reason == ""
    assert result.records[0].ocr_chars == len("W40")
    assert result.records[3].ocr_chars == len("W60")
    for index in (1, 2):
        record = result.records[index]
        assert record.dst == dst and record.out_size == 0
        assert record.reason and record.ocr_status == "failed"
        assert record.ocr_chars == 0 and record.steps is None
    assert "simulated recognition failure" in result.records[2].reason

    data = dst.read_bytes()
    pages, _offsets = _live_pdf(data)
    assert len(pages) == 2
    decoded = _page_images(data, 2)
    assert [page.size for page in decoded] == [(40, 20), (60, 30)]
    _assert_pixel(decoded[0].getpixel((1, 1)), (255, 0, 0))
    _assert_pixel(decoded[1].getpixel((1, 1)), (0, 0, 255))
    assert [_extract_text_runs(page)[0]["text"] for page in pages] == ["W40", "W60"]


def test_export_merged_pdf_ocr_engine_init_failure_marks_all_failed(monkeypatch, tmp_path):
    src_a = _make_colored(tmp_path, "a.png", (20, 10), (1, 2, 3))
    src_b = _make_colored(tmp_path, "b.png", (30, 15), (4, 5, 6))
    calls: list[tuple[str, Path | None]] = []

    def factory(lang, model_dir=None):
        calls.append((lang, model_dir))
        raise OcrError(Path("model"), "engine unavailable")

    monkeypatch.setattr(guiops, "get_ocr_engine", factory)
    dst = tmp_path / "out_dir" / "merged.pdf"
    result = guiops.export_merged_pdf(
        [(src_a, ConvertOptions()), (src_b, ConvertOptions())],
        dst,
        ocr=True,
        ocr_lang="en",
        ocr_model_dir=tmp_path / "models",
    )
    assert calls == [("en", tmp_path / "models")]
    assert result.dst is None and result.pages == 0
    assert [record.src for record in result.records] == [src_a, src_b]
    assert [record.status for record in result.records] == ["failed", "failed"]
    assert all(record.dst == dst for record in result.records)
    assert all("engine unavailable" in record.reason for record in result.records)
    assert all(record.ocr_status == "failed" for record in result.records)
    assert all(record.ocr_chars == 0 for record in result.records)
    assert all(record.out_size == 0 for record in result.records)
    assert all(record.steps is None for record in result.records)
    assert not dst.exists() and not dst.parent.exists()


def test_export_merged_pdf_ocr_passes_engine_params_and_ignores_item_opts(
    monkeypatch, tmp_path, make_animated_gif
):
    plain = _make_colored(tmp_path, "plain.png", (40, 20), (100, 150, 200))
    gif = make_animated_gif(frames=3)
    engine = _FakeOcrEngine(lambda img: [_box("Four", 2.0)])
    factory_calls: list[tuple[str, Path | None]] = []

    def factory(lang, model_dir=None):
        factory_calls.append((lang, model_dir))
        return engine

    monkeypatch.setattr(guiops, "get_ocr_engine", factory)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    model_dir = tmp_path / "models"
    items = [
        (
            plain,
            ConvertOptions(ocr=False, ocr_lang="fr", ocr_model_dir=tmp_path / "ignored1"),
        ),
        (
            gif,
            ConvertOptions(
                frames="all", ocr=True, ocr_lang="ja", ocr_model_dir=tmp_path / "ignored2"
            ),
        ),
    ]
    dst = tmp_path / "ocr_params.pdf"
    result = guiops.export_merged_pdf(items, dst, ocr=True, ocr_lang="en", ocr_model_dir=model_dir)
    assert factory_calls == [("en", model_dir)]
    assert engine.calls == [(40, 20), (16, 16)]
    assert list(scratch.iterdir()) == []
    assert result.dst == dst and result.pages == 2
    assert [record.ocr_status for record in result.records] == ["applied", "applied"]
    assert [record.ocr_chars for record in result.records] == [4, 4]
    data = dst.read_bytes()
    pages, _offsets = _live_pdf(data)
    assert len(pages) == 2
    decoded = _page_images(data, 2)
    assert [page.size for page in decoded] == [(40, 20), (16, 16)]


def test_export_merged_pdf_ocr_conflict_suffixes_never_overwrite(monkeypatch, tmp_path):
    src = _make_colored(tmp_path, "src.png", (30, 20), (250, 250, 250))
    engine = _FakeOcrEngine(lambda img: [_box("Keep", 2.0)])
    monkeypatch.setattr(guiops, "get_ocr_engine", lambda lang, model_dir=None: engine)
    dst = tmp_path / "out.pdf"
    existing_first = tmp_path / "out_1.pdf"
    dst.write_bytes(b"existing")
    existing_first.write_bytes(b"first")

    result = guiops.export_merged_pdf([(src, ConvertOptions())], dst, ocr=True)
    actual = tmp_path / "out_2.pdf"
    assert result.dst == actual and result.pages == 1
    assert result.records[0].dst == actual
    assert dst.read_bytes() == b"existing"
    assert existing_first.read_bytes() == b"first"
    pages, _offsets = _live_pdf(actual.read_bytes())
    assert len(pages) == 1
    assert [_extract_text_runs(pages[0])[0]["text"]] == ["Keep"]


def test_export_merged_pdf_ocr_text_layer_failure_propagates_and_cleans_temp(monkeypatch, tmp_path):
    src = _make_colored(tmp_path, "src.png", (30, 20), (10, 20, 30))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    engine = _FakeOcrEngine(lambda img: [_box("Text", 2.0)])
    monkeypatch.setattr(guiops, "get_ocr_engine", lambda lang, model_dir=None: engine)

    def fail_layer(*_args, **_kwargs):
        raise EncodeError(Path("x"), "simulated text layer failure")

    monkeypatch.setattr(guiops, "add_invisible_text_layer", fail_layer)
    with pytest.raises(EncodeError, match="simulated text layer failure"):
        guiops.export_merged_pdf([(src, ConvertOptions())], tmp_path / "a.pdf", ocr=True)
    assert list(scratch.iterdir()) == []


def test_export_merged_pdf_ocr_merge_failure_propagates_and_cleans_temp(monkeypatch, tmp_path):
    src = _make_colored(tmp_path, "src.png", (30, 20), (10, 20, 30))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    engine = _FakeOcrEngine(lambda img: [_box("Text", 2.0)])
    monkeypatch.setattr(guiops, "get_ocr_engine", lambda lang, model_dir=None: engine)

    def fail_merge(*_args, **_kwargs):
        raise EncodeError(Path("y"), "simulated merge failure")

    monkeypatch.setattr(guiops, "merge_pdf_pages", fail_merge)
    with pytest.raises(EncodeError, match="simulated merge failure"):
        guiops.export_merged_pdf([(src, ConvertOptions())], tmp_path / "b.pdf", ocr=True)
    assert list(scratch.iterdir()) == []


# --- public API / no-Qt contracts --------------------------------------------------


def test_public_exports_and_existing_signatures():
    assert "prepare_page" in converter.__all__
    assert "merge_pdf_pages" in pdfops.__all__
    assert set(guiops.__all__) == {
        "ImportCandidate",
        "MergedPdfResult",
        "export_merged_pdf",
        "inspect_import_paths",
        "normalize_source_key",
        "scan_gui_files",
    }
    for name in guiops.__all__:
        assert hasattr(guiops, name)
    signature = inspect.signature(merge_pdf)
    assert list(signature.parameters) == ["images", "dst", "dpi"]
    assert signature.parameters["dpi"].default == 72.0
    save_signature = inspect.signature(pdfops.save_pdf)
    assert list(save_signature.parameters) == ["img", "dst", "dpi"]
    assert save_signature.parameters["dpi"].default == 72.0
    assert inspect.signature(prepare_page).parameters.keys() == {"src", "opts"}


def _assert_no_qt_imports(source: str) -> None:
    forbidden = {"PySide6", "PySide2", "PyQt5", "PyQt6"}
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] not in forbidden


def test_core_and_test_files_do_not_import_qt():
    core_dir = Path(guiops.__file__).resolve().parent
    for name in ("converter.py", "pdfops.py", "guiops.py"):
        _assert_no_qt_imports((core_dir / name).read_text(encoding="utf-8"))
    _assert_no_qt_imports(Path(__file__).read_text(encoding="utf-8"))
    forbidden = {"PySide6", "PySide2", "PyQt5", "PyQt6"}
    assert not any(name.split(".")[0] in forbidden for name in sys.modules)


def test_importing_and_running_core_modules_does_not_load_qt():
    src_root = str(Path(converter.__file__).resolve().parents[2])
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = src_root if not existing else src_root + os.pathsep + existing
    code = (
        "import sys, tempfile, pathlib; "
        "from PIL import Image; "
        "from imgconv.core import converter, guiops, pdfops; "
        "td = tempfile.TemporaryDirectory(); "
        "d = pathlib.Path(td.name); "
        "img = Image.new('RGB', (4, 4), (1, 2, 3)); "
        "guiops.inspect_import_paths([]); "
        "guiops.normalize_source_key(d); "
        "guiops.export_merged_pdf([], d / 'empty.pdf'); "
        "pdfops.merge_pdf_pages([(img, 72.0)], d / 'a.pdf'); "
        "td.cleanup(); "
        "bad = sorted(name for name in sys.modules "
        "if name.split('.')[0] in {'PySide6', 'PySide2', 'PyQt5', 'PyQt6'}); "
        "assert not bad, bad"
    )
    completed = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


def test_export_merged_pdf_ocr_all_failed_produces_no_file(
    monkeypatch, tmp_path, make_corrupt_image
):
    corrupt = make_corrupt_image(name="broken.jpg")
    failing = _make_colored(tmp_path, "failing.png", (20, 10), (10, 20, 30))

    def recognize_fn(img: Image.Image) -> list[TextBox]:
        raise OcrError(Path("ocr"), "simulated recognition failure")

    engine = _FakeOcrEngine(recognize_fn)
    monkeypatch.setattr(guiops, "get_ocr_engine", lambda lang, model_dir=None: engine)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    dst = tmp_path / "failed_dir" / "merged.pdf"
    result = guiops.export_merged_pdf(
        [(corrupt, ConvertOptions()), (failing, ConvertOptions())], dst, ocr=True
    )
    assert engine.calls == [(20, 10)]
    assert list(scratch.iterdir()) == []
    assert result.dst is None and result.pages == 0
    assert [record.src for record in result.records] == [corrupt, failing]
    assert [record.status for record in result.records] == ["failed", "failed"]
    assert [record.ocr_status for record in result.records] == ["failed", "failed"]
    assert all(record.dst == dst for record in result.records)
    assert all(record.reason for record in result.records)
    assert all(record.out_size == 0 for record in result.records)
    assert not dst.exists() and not dst.parent.exists()


def test_export_merged_pdf_ocr_snapshot_save_failure_isolated_and_cleaned(monkeypatch, tmp_path):
    broken = _make_colored(tmp_path, "broken_save.png", (20, 10), (1, 2, 3))
    good = _make_colored(tmp_path, "good.png", (30, 20), (200, 100, 50))

    class _FailingSaveRaster:
        width = 20
        height = 10

        def __init__(self) -> None:
            self.closed = 0

        def save(self, path, **_kwargs) -> None:
            Path(path).write_bytes(b"partial snapshot")
            raise OcrError(Path(path), "simulated snapshot save failure")

        def close(self) -> None:
            self.closed += 1

    raster = _FailingSaveRaster()
    real_prepare = converter.prepare_page

    def fake_prepare(src, opts):
        if Path(src).name == "broken_save.png":
            return raster, []
        return real_prepare(src, opts)

    monkeypatch.setattr(guiops, "prepare_page", fake_prepare)
    engine = _FakeOcrEngine(lambda img: [_box("Good", 2.0)])
    monkeypatch.setattr(guiops, "get_ocr_engine", lambda lang, model_dir=None: engine)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    dst = tmp_path / "partial.pdf"
    result = guiops.export_merged_pdf(
        [(broken, ConvertOptions()), (good, ConvertOptions())], dst, ocr=True
    )
    assert raster.closed == 1
    assert engine.calls == [(20, 10), (30, 20)]
    assert list(scratch.iterdir()) == []
    assert result.dst == dst and result.pages == 1
    assert [record.status for record in result.records] == ["failed", "success"]
    failed_record, success_record = result.records
    assert failed_record.dst == dst and failed_record.ocr_status == "failed"
    assert failed_record.out_size == 0
    assert "simulated snapshot save failure" in failed_record.reason
    assert success_record.dst == dst and success_record.ocr_status == "applied"
    assert success_record.out_size == dst.stat().st_size
    pages, _offsets = _live_pdf(dst.read_bytes())
    assert len(pages) == 1
    assert [_extract_text_runs(pages[0])[0]["text"]] == ["Good"]
