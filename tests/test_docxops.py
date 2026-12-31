"""T-GUI-15 core tests: OCR layout restoration and editable Word export.

Covers PRD FR-30/AC-46 and ARCHITECTURE.md §11.12 at the core layer without
importing PySide6.  OCR runs through deterministic fake engines while output
files are verified with ``python-docx`` readback plus raw zip/ElementTree
package inspection (clean pages contain no ``word/media/*`` or drawing/pict
elements; mixed-layout illustration regions are restored as cropped pictures).
"""

from __future__ import annotations

import hashlib
import io
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from imgconv.core import docxops
from imgconv.core.converter import ConvertOptions
from imgconv.core.dpiops import PLATFORM_DEFAULT_DPI
from imgconv.core.errors import OcrError
from imgconv.core.ocrops import TextBox

TABLE_WARNING = docxops.TABLE_FALLBACK_WARNING


class FakeEngine:
    """Deterministic replacement for ``OcrEngine.recognize``."""

    def __init__(self, boxes=None, *, responder=None) -> None:
        self.boxes = [] if boxes is None else list(boxes)
        self.responder = responder
        self.calls: list[tuple[int, int]] = []

    def recognize(self, img: Image.Image) -> list[TextBox]:
        self.calls.append((img.width, img.height))
        if self.responder is not None:
            return list(self.responder(img))
        return list(self.boxes)


def _box(
    text: str,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    score: float = 0.99,
) -> TextBox:
    return TextBox(
        points=((x0, y0), (x1, y0), (x1, y1), (x0, y1)),
        text=text,
        score=score,
    )


def _patch_engine(monkeypatch, engine: FakeEngine) -> list[tuple[str, object]]:
    calls: list[tuple[str, object]] = []

    def factory(ocr_lang, model_dir=None):
        calls.append((ocr_lang, model_dir))
        return engine

    monkeypatch.setattr(docxops, "get_ocr_engine", factory)
    return calls


def _png(
    tmp_path: Path,
    name: str,
    size: tuple[int, int] = (400, 300),
    *,
    dpi: tuple[float, float] | None = None,
) -> Path:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    kwargs: dict[str, object] = {"format": "PNG"}
    if dpi is not None:
        kwargs["dpi"] = dpi
    Image.new("RGB", size, (250, 250, 250)).save(path, **kwargs)
    return path


def _snapshot(path: Path) -> tuple[int, int, str]:
    stat = path.stat()
    return (stat.st_size, stat.st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())


def _assert_clean_package(path: Path) -> bytes:
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        names = set(archive.namelist())
        assert "[Content_Types].xml" in names
        assert "word/document.xml" in names
        assert not any(name.startswith("word/media/") for name in names)
        xml = archive.read("word/document.xml")
        rels = b""
        if "word/_rels/document.xml.rels" in names:
            rels = archive.read("word/_rels/document.xml.rels")
    assert b"relationships/image" not in rels
    root = ET.fromstring(xml)
    local_names = [node.tag.rsplit("}", 1)[-1] for node in root.iter()]
    assert "drawing" not in local_names
    assert "pict" not in local_names
    return xml


def _open_doc(path: Path):
    from docx import Document

    return Document(str(path))


_WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"


def _mixed_photo_page(
    tmp_path: Path,
    name: str,
    photo: tuple[int, int, int, int] = (60, 200, 300, 360),
    *,
    size: tuple[int, int] = (500, 792),
    grayscale: bool = False,
) -> Path:
    """Create a deterministic page with text room and a photographic block."""
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", size, (250, 250, 250))
    draw = ImageDraw.Draw(image)
    x0, y0, x1, y1 = photo
    if grayscale:
        draw.rectangle([x0, y0, x1, y1], fill=(80, 80, 80))
        draw.rectangle([x0 + 20, y0 + 20, x0 + 110, y0 + 95], fill=(150, 150, 150))
    else:
        draw.rectangle([x0, y0, x1, y1], fill=(25, 145, 205))
        draw.rectangle([x0 + 18, y0 + 20, x0 + 110, y0 + 100], fill=(235, 70, 45))
        draw.rectangle([x0 + 130, y0 + 50, x1 - 18, y1 - 30], fill=(245, 220, 45))
    image.save(path, format="PNG")
    return path


def _package_pictures(path: Path) -> tuple[list[dict[str, object]], list[bytes]]:
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        media = [archive.read(name) for name in sorted(names) if name.startswith("word/media/")]
        xml = archive.read("word/document.xml")
    root = ET.fromstring(xml)
    anchors: list[dict[str, object]] = []
    for anchor in root.iter(f"{{{_WP_NS}}}anchor"):
        position_h = anchor.find(f"{{{_WP_NS}}}positionH")
        position_v = anchor.find(f"{{{_WP_NS}}}positionV")
        extent = anchor.find(f"{{{_WP_NS}}}extent")
        assert position_h is not None and position_v is not None and extent is not None
        offset_h = position_h.find(f"{{{_WP_NS}}}posOffset")
        offset_v = position_v.find(f"{{{_WP_NS}}}posOffset")
        assert offset_h is not None and offset_v is not None
        anchors.append(
            {
                "x": int(offset_h.text or "0"),
                "y": int(offset_v.text or "0"),
                "cx": int(extent.get("cx", "0")),
                "cy": int(extent.get("cy", "0")),
                "relative_h": position_h.get("relativeFrom"),
                "relative_v": position_v.get("relativeFrom"),
                "wrap": anchor.find(f"{{{_WP_NS}}}wrapSquare") is not None,
            }
        )
    return anchors, media


def _nonempty_texts(document) -> list[str]:
    return [paragraph.text for paragraph in document.paragraphs if paragraph.text]


def _make_output(tmp_path: Path, *parts: str) -> Path:
    target = tmp_path.joinpath("out", *parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


# --- text restoration / editable output -------------------------------------


def test_export_single_restores_editable_text_in_reading_order_and_clean_package(
    tmp_path, monkeypatch
):
    src = _png(tmp_path, "src/page.png", (400, 300))
    source_before = _snapshot(src)
    boxes = [
        _box("Bottom line", 20, 220, 160, 240),
        _box("World", 150, 40, 250, 64),
        _box("中文", 20, 100, 100, 124),
        _box("Hello", 20, 40, 120, 64),
        _box("发票", 110, 100, 190, 124),
    ]
    engine = FakeEngine(boxes)
    factory_calls = _patch_engine(monkeypatch, engine)
    prepare_calls: list[tuple[Path, ConvertOptions]] = []
    original_prepare = docxops.prepare_page

    def spy_prepare(path, opts):
        prepare_calls.append((Path(path), opts))
        return original_prepare(path, opts)

    monkeypatch.setattr(docxops, "prepare_page", spy_prepare)
    opts = ConvertOptions()
    dst = _make_output(tmp_path, "page.docx")

    result = docxops.export_docx_item(src, dst, opts)

    assert result.dst == dst
    assert result.pages == 1
    assert result.warnings == []
    assert len(result.records) == 1
    record = result.records[0]
    assert record.src == src
    assert record.dst == dst
    assert record.status == "success"
    assert record.reason == ""
    assert record.out_size == dst.stat().st_size > 0
    assert record.ocr_status == "applied"
    expected_texts = ("Bottom line", "World", "中文", "Hello", "发票")
    assert record.ocr_chars == sum(len(text) for text in expected_texts)
    assert record.steps is None
    assert record.src_dpi_default is None
    assert record.duration_ms >= 0
    assert prepare_calls == [(src, opts)]
    assert factory_calls == [("ch", None)]
    assert engine.calls == [(400, 300)]

    xml = _assert_clean_package(dst)
    assert b"<w:tbl>" not in xml
    document = _open_doc(dst)
    assert _nonempty_texts(document) == ["Hello World", "中文发票", "Bottom line"]
    assert document.tables == []
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    first = document.paragraphs[0]
    from docx.oxml.ns import qn

    assert first.alignment in (None, WD_ALIGN_PARAGRAPH.LEFT)
    assert first.runs[0].text == "Hello World"
    assert first.runs[0].font.name == "Calibri"
    assert 6.0 <= first.runs[0].font.size.pt <= 72.0
    assert first.runs[0]._element.rPr.rFonts.get(qn("w:eastAsia")) == "宋体"

    width_scale = document.sections[0].page_width.pt / 400.0
    height_scale = document.sections[0].page_height.pt / 300.0
    assert first.paragraph_format.left_indent.pt == pytest.approx(20 * width_scale, abs=0.5)
    assert first.paragraph_format.space_before.pt == pytest.approx(40 * height_scale, abs=1.0)
    bottom = document.paragraphs[2]
    assert bottom.paragraph_format.left_indent.pt == pytest.approx(20 * width_scale, abs=0.5)
    second = document.paragraphs[1]
    assert second.paragraph_format.space_before.pt > 0
    assert first.paragraph_format.space_after.pt == pytest.approx(0.0, abs=0.1)
    assert _snapshot(src) == source_before


def test_mixed_cjk_latin_row_joining_keeps_all_characters(tmp_path, monkeypatch):
    src = _png(tmp_path, "src/mixed.png", (400, 300))
    boxes = [
        _box("Hello", 20, 40, 80, 64),
        _box("世界", 82, 40, 142, 64),
        _box("2026", 145, 40, 200, 64),
        _box("中文", 20, 100, 80, 124),
        _box("English", 81, 100, 180, 124),
        _box("   ", 20, 160, 80, 184),
    ]
    engine = FakeEngine(boxes)
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "mixed.docx")

    result = docxops.export_docx_item(src, dst, ConvertOptions())

    assert result.dst == dst
    document = _open_doc(dst)
    assert _nonempty_texts(document) == ["Hello世界2026", "中文English"]
    _assert_clean_package(dst)


def test_skewed_photo_wrapped_lines_stay_in_reading_order(tmp_path, monkeypatch):
    # Regression for issue #102: padded OCR boxes of wrapped lines on a
    # slightly skewed photo overlap vertically by more than half a box height
    # while spanning the same x range.  Row clustering used to merge them and
    # sort by x0, putting the continuation line (which starts farther left)
    # before its first line; reading order must remain top-to-bottom.
    src = _png(tmp_path, "src/skewed.png", (600, 500))
    boxes = [
        _box(
            "5.有一些最简真分数，它们的分子与分母的乘积都等于 140.把所有这样的分数从小",
            60,
            100,
            560,
            180,
        ),
        _box("到大排列，其中第三个分数是多少？", 20, 140, 310, 200),
        _box("6.小高在做一道计算两位数乘以两位数的乘法题时", 55, 210, 555, 260),
        _box("8.甲、乙、丙三人打靶，每人打三枪", 50, 300, 570, 380),
        _box("三人各自中靶的环数之积都是 60，且环数是不超过 10 的自然数", 10, 330, 575, 410),
        _box("那一枪是谁打的？", 10, 420, 130, 450),
    ]
    engine = FakeEngine(boxes)
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "skewed.docx")

    result = docxops.export_docx_item(src, dst, ConvertOptions())

    assert result.dst == dst
    document = _open_doc(dst)
    assert _nonempty_texts(document) == [box.text for box in boxes]
    _assert_clean_package(dst)


def test_font_sizes_are_clamped_to_6_72pt_and_positions_follow_coordinates(tmp_path, monkeypatch):
    src = _png(tmp_path, "src/fonts.png", (300, 300))
    boxes = [
        _box("tiny", 15, 10, 100, 12),
        _box("huge", 15, 200, 200, 400),
    ]
    engine = FakeEngine(boxes)
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "fonts.docx")
    opts = ConvertOptions(src_dpi=72)

    result = docxops.export_docx_item(src, dst, opts)

    assert result.dst == dst
    document = _open_doc(dst)
    assert _nonempty_texts(document) == ["tiny", "huge"]
    tiny, huge = document.paragraphs
    assert tiny.runs[0].font.size.pt == pytest.approx(6.0, abs=0.1)
    assert huge.runs[0].font.size.pt == pytest.approx(72.0, abs=0.1)
    assert tiny.paragraph_format.left_indent.pt == pytest.approx(15.0, abs=0.5)
    assert tiny.paragraph_format.space_before.pt == pytest.approx(10.0, abs=0.5)
    assert huge.paragraph_format.space_before.pt == pytest.approx(188.0, abs=0.5)
    assert document.sections[0].page_width.pt == pytest.approx(300.0, abs=0.5)
    assert document.sections[0].page_height.pt == pytest.approx(300.0, abs=0.5)


def test_ocr_rows_keep_source_line_pitch_beside_image_without_blank_overflow(tmp_path, monkeypatch):
    # Regression for issue #96: padded OCR boxes (tall sidebar rows) used to
    # become oversized paragraphs with default single spacing, stretching the
    # sidebar far past the photo and leaving a large blank area below it.
    src = _mixed_photo_page(tmp_path, "src/sidebar.png", (50, 180, 210, 340), size=(400, 600))
    intro = "九寨沟四季景色都十分迷人。春时嫩芽点绿，瀑流轻快：夏来绿荫围湖，莺飞燕舞："
    sidebar = [
        _box("侧栏文字甲乙丙", 300, 180 + index * 16, 380, 180 + index * 16 + 14)
        for index in range(6)
    ]
    boxes = [
        _box(intro, 40, 100, 440, 119),
        *sidebar,
        _box("图片下方正文继续", 40, 360, 240, 376),
    ]
    engine = FakeEngine(boxes)
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "sidebar.docx")

    result = docxops.export_docx_item(src, dst, ConvertOptions(src_dpi=72))

    assert result.dst == dst
    assert result.pages == 1
    anchors, media = _package_pictures(dst)
    assert len(anchors) == 1 and len(media) == 1
    document = _open_doc(dst)
    assert _nonempty_texts(document) == [intro, *(["侧栏文字甲乙丙"] * 6), "图片下方正文继续"]

    from docx.enum.text import WD_LINE_SPACING

    intro_paragraph = document.paragraphs[0]
    # 37 full-width chars across 400pt: density gives ~10.8pt, far below the
    # padded 19pt box height.
    assert intro_paragraph.runs[0].font.size.pt == pytest.approx(400.0 / 37.0, abs=0.5)
    assert intro_paragraph.paragraph_format.line_spacing.pt == pytest.approx(19.0, abs=0.1)
    assert intro_paragraph.paragraph_format.line_spacing_rule == WD_LINE_SPACING.EXACTLY

    sidebar_paragraphs = document.paragraphs[1:7]
    for paragraph in sidebar_paragraphs:
        # 7 chars across 80pt -> ~11.4pt, not the 14pt box height.
        assert paragraph.runs[0].font.size.pt == pytest.approx(80.0 / 7.0, abs=0.5)
        assert paragraph.paragraph_format.line_spacing.pt == pytest.approx(14.0, abs=0.1)
        assert paragraph.paragraph_format.line_spacing_rule == WD_LINE_SPACING.EXACTLY

    first_top = sidebar_paragraphs[0].paragraph_format.space_before.pt
    advance = first_top
    for index, paragraph in enumerate(sidebar_paragraphs):
        if index > 0:
            advance += paragraph.paragraph_format.space_before.pt
        advance += paragraph.paragraph_format.line_spacing.pt
    # Sidebar rows span y=180..274 in the source (6 rows at 16pt pitch), i.e.
    # 155pt below the intro row; they must stay beside the photo (y=180..340)
    # instead of stretching below it.
    assert advance == pytest.approx(155.0, abs=1.0)


# --- native tables and graceful fallback ------------------------------------


def _table_boxes(score: float = 0.99) -> list[TextBox]:
    return [
        _box("姓名", 20, 20, 120, 44, score=score),
        _box("金额", 180, 20, 280, 44, score=score),
        _box("张三", 20, 80, 120, 104, score=score),
        _box("100", 180, 80, 280, 104, score=score),
        _box("李四", 20, 140, 120, 164, score=score),
        _box("200", 180, 140, 280, 164, score=score),
    ]


def test_native_table_restores_rows_columns_and_editable_cell_text(tmp_path, monkeypatch):
    src = _png(tmp_path, "src/table.png", (400, 300))
    engine = FakeEngine(_table_boxes())
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "table.docx")

    result = docxops.export_docx_item(src, dst, ConvertOptions())

    assert result.dst == dst
    assert result.pages == 1
    assert result.warnings == []
    assert result.records[0].status == "success"
    xml = _assert_clean_package(dst)
    assert b"<w:tbl>" in xml
    document = _open_doc(dst)
    assert _nonempty_texts(document) == []
    assert len(document.tables) == 1
    table = document.tables[0]
    assert len(table.rows) == 3
    assert len(table.columns) == 2
    cells = [[cell.text for cell in row.cells] for row in table.rows]
    assert cells == [["姓名", "金额"], ["张三", "100"], ["李四", "200"]]


def _grid_table_image(tmp_path: Path, name: str) -> Path:
    """Draw a 3x4 ruled table whose middle row merges the two centre columns."""
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (440, 340), (250, 250, 250))
    draw = ImageDraw.Draw(image)
    x_lines = [20, 120, 220, 320, 400]
    y_lines = [40, 110, 180, 250]
    for y in y_lines:
        draw.line((x_lines[0], y, x_lines[-1], y), fill=(0, 0, 0), width=2)
    row_x_lines = [
        x_lines,
        [20, 120, 320, 400],
        x_lines,
    ]
    for (y0, y1), xs in zip(zip(y_lines, y_lines[1:]), row_x_lines):
        for x in xs:
            draw.line((x, y0, x, y1), fill=(0, 0, 0), width=2)
    image.save(path, format="PNG")
    return path


def _grid_table_boxes() -> list[TextBox]:
    return [
        _box("Title", 150, 8, 290, 32),
        _box("姓名", 30, 55, 95, 95),
        _box("性别", 140, 55, 200, 95),
        _box("出生", 240, 55, 300, 95),
        _box("职务", 330, 55, 390, 95),
        _box("单位", 30, 125, 95, 165),
        _box("合并内容", 130, 125, 310, 165),
        _box("值", 330, 125, 390, 165),
        _box("A", 30, 195, 95, 235),
        _box("B", 140, 195, 200, 235),
        _box("C", 240, 195, 300, 235),
        _box("D", 330, 195, 390, 235),
        _box("Footer", 20, 285, 160, 315),
    ]


def test_drawn_grid_table_restores_lines_merges_and_body_order(tmp_path, monkeypatch):
    src = _grid_table_image(tmp_path, "src/ruled.png")
    engine = FakeEngine(_grid_table_boxes())
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "ruled.docx")

    result = docxops.export_docx_item(src, dst, ConvertOptions())

    assert result.dst == dst
    assert result.warnings == []
    xml = _assert_clean_package(dst)
    assert b"<w:tbl>" in xml
    assert b"<w:gridSpan" in xml
    document = _open_doc(dst)
    kinds = [
        child.tag.rsplit("}", 1)[-1]
        for child in document.element.body.iterchildren()
        if child.tag.rsplit("}", 1)[-1] in {"p", "tbl"}
    ]
    assert kinds == ["p", "tbl", "p"]
    assert _nonempty_texts(document) == ["Title", "Footer"]
    assert len(document.tables) == 1
    table = document.tables[0]
    assert table.style is not None
    assert table.style.name == "Table Grid"
    assert len(table.rows) == 3
    assert len(table.columns) == 4
    cells = [[cell.text for cell in row.cells] for row in table.rows]
    assert cells == [
        ["姓名", "性别", "出生", "职务"],
        ["单位", "合并内容", "合并内容", "值"],
        ["A", "B", "C", "D"],
    ]
    merged = table.rows[1]
    unique_texts: list[str] = []
    seen: set[int] = set()
    for cell in merged.cells:
        cell_id = id(cell._tc)
        if cell_id not in seen:
            seen.add(cell_id)
            unique_texts.append(cell.text)
    assert unique_texts == ["单位", "合并内容", "值"]


def test_drawn_grid_table_add_failure_rolls_back_and_warns_once(tmp_path, monkeypatch):
    from docx.document import Document as DocxDocument

    original_add_table = DocxDocument.add_table

    def flaky_add_table(self, rows, cols):
        original_add_table(self, rows, cols)
        raise RuntimeError("table boom")

    monkeypatch.setattr(DocxDocument, "add_table", flaky_add_table)
    src = _grid_table_image(tmp_path, "src/ruled_fail.png")
    engine = FakeEngine(_grid_table_boxes())
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "ruled_fail.docx")

    result = docxops.export_docx_item(src, dst, ConvertOptions())

    assert result.dst == dst
    assert result.warnings == [TABLE_WARNING]
    document = _open_doc(dst)
    assert document.tables == []
    assert _nonempty_texts(document) == [
        "Title",
        "姓名性别出生职务",
        "单位合并内容值",
        "A B C D",
        "Footer",
    ]
    xml = _assert_clean_package(dst)
    assert b"<w:tbl>" not in xml


def test_text_and_table_keep_body_order(tmp_path, monkeypatch):
    src = _png(tmp_path, "src/mixed_table.png", (400, 300))
    boxes = [
        _box("Header", 20, 10, 160, 28),
        *_table_boxes(),
        _box("Footer", 20, 240, 160, 260),
    ]
    engine = FakeEngine(boxes)
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "mixed_table.docx")

    result = docxops.export_docx_item(src, dst, ConvertOptions())

    assert result.dst == dst
    document = _open_doc(dst)
    kinds = [
        child.tag.rsplit("}", 1)[-1]
        for child in document.element.body.iterchildren()
        if child.tag.rsplit("}", 1)[-1] in {"p", "tbl"}
    ]
    assert kinds == ["p", "tbl", "p"]
    assert _nonempty_texts(document) == ["Header", "Footer"]


def test_low_confidence_table_degrades_to_paragraphs_with_warning(tmp_path, monkeypatch):
    src = _png(tmp_path, "src/low.png", (400, 300))
    engine = FakeEngine(_table_boxes(score=0.2))
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "low.docx")

    result = docxops.export_docx_item(src, dst, ConvertOptions())

    assert result.dst == dst
    assert result.pages == 1
    assert result.warnings == [TABLE_WARNING]
    assert result.records[0].status == "success"
    assert result.records[0].ocr_status == "applied"
    assert result.records[0].ocr_chars > 0
    document = _open_doc(dst)
    assert document.tables == []
    assert _nonempty_texts(document) == ["姓名金额", "张三100", "李四200"]
    _assert_clean_package(dst)


def test_malformed_table_geometry_degrades_to_paragraphs_with_warning(tmp_path, monkeypatch):
    src = _png(tmp_path, "src/odd.png", (400, 300))
    boxes = [
        _box("A", 20, 20, 120, 44),
        _box("B", 180, 20, 280, 44),
        _box("C", 20, 80, 120, 104),
        _box("D", 320, 80, 390, 104),
    ]
    engine = FakeEngine(boxes)
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "odd.docx")

    result = docxops.export_docx_item(src, dst, ConvertOptions())

    assert result.dst == dst
    assert result.warnings == [TABLE_WARNING]
    document = _open_doc(dst)
    assert document.tables == []
    assert _nonempty_texts(document) == ["A B", "C D"]


def test_table_add_exception_rolls_back_and_degrades_to_paragraphs(tmp_path, monkeypatch):
    from docx.document import Document as DocxDocument

    original_add_table = DocxDocument.add_table

    def flaky_add_table(self, rows, cols):
        original_add_table(self, rows, cols)
        raise RuntimeError("table boom")

    monkeypatch.setattr(DocxDocument, "add_table", flaky_add_table)
    src = _png(tmp_path, "src/raise.png", (400, 300))
    engine = FakeEngine(_table_boxes())
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "raise.docx")

    result = docxops.export_docx_item(src, dst, ConvertOptions())

    assert result.dst == dst
    assert result.warnings == [TABLE_WARNING]
    document = _open_doc(dst)
    assert document.tables == []
    assert _nonempty_texts(document) == ["姓名金额", "张三100", "李四200"]
    xml = _assert_clean_package(dst)
    assert b"<w:tbl>" not in xml


@pytest.mark.parametrize(
    ("single_first", "expected"),
    [(True, ["Header", "A B"]), (False, ["A B", "Footer"])],
)
def test_incomplete_table_rows_degrade_with_warning(tmp_path, monkeypatch, single_first, expected):
    src = _png(tmp_path, f"src/incomplete_{single_first}.png", (400, 300))
    single_top = _box("Header", 20, 20, 120, 44)
    multi_top = [_box("A", 20, 20, 120, 44), _box("B", 160, 20, 260, 44)]
    if single_first:
        boxes = [single_top, _box("A", 20, 80, 120, 104), _box("B", 160, 80, 260, 104)]
    else:
        boxes = [*multi_top, _box("Footer", 20, 80, 120, 104)]
    engine = FakeEngine(boxes)
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, f"incomplete_{single_first}.docx")

    result = docxops.export_docx_item(src, dst, ConvertOptions())

    assert result.dst == dst
    assert result.warnings == [TABLE_WARNING]
    document = _open_doc(dst)
    assert document.tables == []
    assert _nonempty_texts(document) == expected


def _two_column_boxes() -> list[TextBox]:
    boxes: list[TextBox] = []
    for index in range(6):
        y0 = 20 + index * 14
        left_width = 140 if index < 5 else 70
        right_width = 140 if index < 5 else 60
        boxes.append(_box(f"L{index + 1}", 22 + index % 2, y0, 22 + left_width, y0 + 12))
        boxes.append(_box(f"R{index + 1}", 190 + index % 2, y0 + 0.5, 190 + right_width, y0 + 12.5))
    order = (7, 0, 11, 2, 4, 9, 1, 6, 3, 8, 10, 5)
    return [boxes[index] for index in order]


def test_two_column_text_is_emitted_in_reading_order_without_table_or_warning(
    tmp_path, monkeypatch
):
    src = _png(tmp_path, "src/columns.png", (400, 300))
    engine = FakeEngine(_two_column_boxes())
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "columns.docx")

    result = docxops.export_docx_item(src, dst, ConvertOptions())

    assert result.dst == dst
    assert result.pages == 1
    assert result.warnings == []
    assert result.records[0].status == "success"
    xml = _assert_clean_package(dst)
    assert b"<w:tbl>" not in xml
    assert xml.count(b'w:type="column"') == 1
    document = _open_doc(dst)
    assert document.tables == []
    from docx.oxml.ns import qn

    cols = document.sections[0]._sectPr.find(qn("w:cols"))
    assert cols is not None
    assert cols.get(qn("w:num")) == "2"
    assert _nonempty_texts(document) == [
        "L1",
        "L2",
        "L3",
        "L4",
        "L5",
        "L6",
        "R1",
        "R2",
        "R3",
        "R4",
        "R5",
        "R6",
    ]
    assert all(
        paragraph.paragraph_format.left_indent.pt <= 5.0 for paragraph in document.paragraphs
    )


def test_column_layout_does_not_leak_into_following_merged_page(tmp_path, monkeypatch):
    src_columns = _png(tmp_path, "src/columns_page.png", (400, 300))
    src_plain = _png(tmp_path, "src/plain_page.png", (420, 300))

    def respond(img: Image.Image) -> list[TextBox]:
        if img.width == 400:
            return _two_column_boxes()
        return [_box("Plain page", 20, 40, 200, 64)]

    engine = FakeEngine(responder=respond)
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "columns_merged.docx")

    result = docxops.export_merged_docx(
        [(src_columns, ConvertOptions()), (src_plain, ConvertOptions())], dst
    )

    assert result.dst == dst
    assert result.pages == 2
    assert result.warnings == []
    document = _open_doc(dst)
    from docx.oxml.ns import qn

    assert len(document.sections) == 2
    first = document.sections[0]._sectPr.find(qn("w:cols"))
    second = document.sections[1]._sectPr.find(qn("w:cols"))
    assert first is not None and first.get(qn("w:num")) == "2"
    assert second is not None and second.get(qn("w:num")) == "1"
    assert _nonempty_texts(document)[-1] == "Plain page"


# --- mixed-layout illustration restoration (issue #94) ----------------------


def test_mixed_layout_restores_photo_crop_at_approximate_position_and_size(tmp_path, monkeypatch):
    src = _mixed_photo_page(tmp_path, "src/mixed_photo.png", (60, 200, 300, 360))
    boxes = [
        _box("Title", 60, 40, 180, 60),
        _box("Side note", 330, 220, 470, 240),
        _box("Bottom", 60, 420, 200, 440),
    ]
    engine = FakeEngine(boxes)
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "mixed_photo.docx")

    result = docxops.export_docx_item(src, dst, ConvertOptions())

    assert result.dst == dst
    assert result.pages == 1
    assert result.warnings == []
    assert result.records[0].status == "success"
    anchors, media = _package_pictures(dst)
    assert len(anchors) == 1
    assert len(media) == 1
    anchor = anchors[0]
    assert anchor["relative_h"] == "page"
    assert anchor["relative_v"] == "page"
    assert anchor["wrap"] is True
    with zipfile.ZipFile(dst) as archive:
        xml = archive.read("word/document.xml")
    assert b"<wp:inline" not in xml
    assert b"<w:drawing>" in xml

    cropped = Image.open(io.BytesIO(media[0]))
    assert abs(cropped.width - 240) <= 4
    assert abs(cropped.height - 160) <= 4
    assert cropped.width * cropped.height < 0.5 * 500 * 792
    corner = cropped.getpixel((4, 4))
    assert corner[2] > 150 and corner[0] < 120

    document = _open_doc(dst)
    page_width_pt = document.sections[0].page_width.pt
    page_height_pt = document.sections[0].page_height.pt
    x_px = (float(anchor["x"]) / 12700.0) * 500.0 / page_width_pt
    y_px = (float(anchor["y"]) / 12700.0) * 792.0 / page_height_pt
    width_px = (float(anchor["cx"]) / 12700.0) * 500.0 / page_width_pt
    height_px = (float(anchor["cy"]) / 12700.0) * 792.0 / page_height_pt
    assert abs(x_px - 60) <= 4
    assert abs(y_px - 200) <= 4
    assert abs(width_px - cropped.width) <= 1
    assert abs(height_px - cropped.height) <= 1
    assert _nonempty_texts(document) == ["Title", "Side note", "Bottom"]


def test_mixed_layout_grayscale_figure_suppresses_ocr_text_inside_region(tmp_path, monkeypatch):
    src = _mixed_photo_page(tmp_path, "src/mixed_gray.png", (100, 150, 340, 320), grayscale=True)
    boxes = [
        _box("Inside label", 150, 200, 270, 225),
        _box("Caption", 100, 350, 260, 372),
    ]
    engine = FakeEngine(boxes)
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "mixed_gray.docx")

    result = docxops.export_docx_item(src, dst, ConvertOptions())

    assert result.dst == dst
    anchors, media = _package_pictures(dst)
    assert len(anchors) == 1
    assert len(media) == 1
    cropped = Image.open(io.BytesIO(media[0]))
    assert abs(cropped.width - 240) <= 4
    assert abs(cropped.height - 170) <= 4
    assert cropped.convert("L").getpixel((5, 5)) < 180
    assert _nonempty_texts(_open_doc(dst)) == ["Caption"]


def test_image_region_validation_rejects_photo_but_accepts_paper_table():
    import numpy as np

    table = docxops._DetectedTable(
        x_lines=(10.0, 60.0, 110.0),
        row_bounds=((10.0, 50.0), (50.0, 90.0)),
        row_spans=(((0, 1), (1, 2)), ((0, 1), (1, 2))),
        left=10.0,
        right=110.0,
        top=10.0,
        bottom=90.0,
    )
    photo = np.full((100, 120), 80, dtype=np.uint8)
    assert docxops._table_region_is_paper_like(photo, table) is False
    paper = np.full((100, 120), 250, dtype=np.uint8)
    assert docxops._table_region_is_paper_like(paper, table) is True


def test_merged_docx_restores_image_only_page_without_losing_text_pages(tmp_path, monkeypatch):
    src_photo = _mixed_photo_page(tmp_path, "src/photo.png", (50, 180, 250, 320))
    src_plain = _png(tmp_path, "src/plain.png", (400, 300))

    def respond(img: Image.Image) -> list[TextBox]:
        if img.width == 500:
            return [_box("Photo page", 50, 40, 180, 60)]
        return [_box("Plain page", 20, 40, 160, 64)]

    engine = FakeEngine(responder=respond)
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "merged_photo.docx")

    result = docxops.export_merged_docx(
        [(src_photo, ConvertOptions()), (src_plain, ConvertOptions())], dst
    )

    assert result.dst == dst
    assert result.pages == 2
    assert result.warnings == []
    anchors, media = _package_pictures(dst)
    assert len(anchors) == 1
    assert len(media) == 1
    assert _nonempty_texts(_open_doc(dst)) == ["Photo page", "Plain page"]


# --- empty OCR result -------------------------------------------------------


def test_empty_ocr_output_writes_valid_empty_paragraph_document(tmp_path, monkeypatch):
    src = _png(tmp_path, "src/blank.png", (200, 300))
    engine = FakeEngine([])
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "blank.docx")

    result = docxops.export_docx_item(src, dst, ConvertOptions())

    assert result.dst == dst
    assert result.pages == 1
    assert result.warnings == []
    assert len(result.records) == 1
    record = result.records[0]
    assert record.status == "success"
    assert record.ocr_status == "ocr-empty"
    assert record.ocr_chars == 0
    assert record.out_size == dst.stat().st_size > 0
    _assert_clean_package(dst)
    document = _open_doc(dst)
    assert len(document.paragraphs) == 1
    assert document.paragraphs[0].text == ""
    assert document.tables == []


# --- paper size mapping -----------------------------------------------------


def test_paper_size_maps_physical_a4_and_landscape_orientation(tmp_path, monkeypatch):
    from docx.enum.section import WD_ORIENT

    engine = FakeEngine([])
    _patch_engine(monkeypatch, engine)
    portrait_src = _png(tmp_path, "src/a4_portrait.png", (1240, 1754), dpi=(150, 150))
    landscape_src = _png(tmp_path, "src/a4_landscape.png", (1754, 1240), dpi=(150, 150))

    portrait_dst = _make_output(tmp_path, "a4_portrait.docx")
    portrait_result = docxops.export_docx_item(portrait_src, portrait_dst, ConvertOptions())
    assert portrait_result.dst == portrait_dst
    portrait_doc = _open_doc(portrait_dst)
    section = portrait_doc.sections[0]
    assert section.orientation == WD_ORIENT.PORTRAIT
    assert section.page_width.pt == pytest.approx(1240 * 72.0 / 150.0, abs=1.0)
    assert section.page_height.pt == pytest.approx(1754 * 72.0 / 150.0, abs=1.0)
    assert section.page_width.pt < section.page_height.pt

    landscape_dst = _make_output(tmp_path, "a4_landscape.docx")
    landscape_result = docxops.export_docx_item(landscape_src, landscape_dst, ConvertOptions())
    assert landscape_result.dst == landscape_dst
    landscape_doc = _open_doc(landscape_dst)
    section = landscape_doc.sections[0]
    assert section.orientation == WD_ORIENT.LANDSCAPE
    assert section.page_width.pt == pytest.approx(1754 * 72.0 / 150.0, abs=1.0)
    assert section.page_height.pt == pytest.approx(1240 * 72.0 / 150.0, abs=1.0)
    assert section.page_width.pt > section.page_height.pt


def test_paper_size_unknown_or_invalid_falls_back_to_a4(tmp_path, monkeypatch):
    from docx.enum.section import WD_ORIENT

    a4_short = 210.0 * 72.0 / 25.4
    a4_long = 297.0 * 72.0 / 25.4
    engine = FakeEngine([])
    _patch_engine(monkeypatch, engine)

    unknown_src = _png(tmp_path, "src/unknown.png", (200, 300))
    unknown_dst = _make_output(tmp_path, "unknown.docx")
    docxops.export_docx_item(unknown_src, unknown_dst, ConvertOptions())
    section = _open_doc(unknown_dst).sections[0]
    assert section.orientation == WD_ORIENT.PORTRAIT
    assert section.page_width.pt == pytest.approx(a4_short, abs=1.0)
    assert section.page_height.pt == pytest.approx(a4_long, abs=1.0)

    invalid_src = _png(tmp_path, "src/invalid.png", (100, 100))
    invalid_dst = _make_output(tmp_path, "invalid.docx")
    docxops.export_docx_item(invalid_src, invalid_dst, ConvertOptions(src_dpi=2400))
    section = _open_doc(invalid_dst).sections[0]
    assert section.orientation == WD_ORIENT.PORTRAIT
    assert section.page_width.pt == pytest.approx(a4_short, abs=1.0)
    assert section.page_height.pt == pytest.approx(a4_long, abs=1.0)

    explicit_src = _png(tmp_path, "src/explicit.png", (400, 300))
    explicit_dst = _make_output(tmp_path, "explicit.docx")
    docxops.export_docx_item(explicit_src, explicit_dst, ConvertOptions(src_dpi=200))
    section = _open_doc(explicit_dst).sections[0]
    assert section.orientation == WD_ORIENT.LANDSCAPE
    assert section.page_width.pt == pytest.approx(144.0, abs=0.5)
    assert section.page_height.pt == pytest.approx(108.0, abs=0.5)


def test_pdf_page_paper_size_uses_page_size_pt_and_falls_back_on_error(
    tmp_path, monkeypatch, make_pdf
):
    from docx.enum.section import WD_ORIENT

    pdf = make_pdf("source.pdf", pages=[(30, 60, 90)], page_size=(300.0, 400.0))
    engine = FakeEngine([])
    _patch_engine(monkeypatch, engine)
    size_calls: list[tuple[Path, int]] = []
    original_size = docxops.page_size_pt

    def spy_size(path, page_index):
        size_calls.append((Path(path), page_index))
        return original_size(path, page_index)

    monkeypatch.setattr(docxops, "page_size_pt", spy_size)
    opts = ConvertOptions(pdf_page=0)
    dst = _make_output(tmp_path, "pdf_page.docx")

    result = docxops.export_docx_item(pdf, dst, opts)

    assert result.dst == dst
    assert result.pages == 1
    assert result.records[0].status == "success"
    assert size_calls == [(pdf, 0)]
    section = _open_doc(dst).sections[0]
    assert section.orientation == WD_ORIENT.PORTRAIT
    assert section.page_width.pt == pytest.approx(300.0, abs=1.0)
    assert section.page_height.pt == pytest.approx(400.0, abs=1.0)

    def broken_size(_path, _page_index):
        raise RuntimeError("no page size")

    monkeypatch.setattr(docxops, "page_size_pt", broken_size)
    fallback_dst = _make_output(tmp_path, "pdf_page_fallback.docx")
    fallback = docxops.export_docx_item(pdf, fallback_dst, ConvertOptions(pdf_page=0))
    assert fallback.dst == fallback_dst
    a4_short = 210.0 * 72.0 / 25.4
    a4_long = 297.0 * 72.0 / 25.4
    section = _open_doc(fallback_dst).sections[0]
    assert section.orientation == WD_ORIENT.PORTRAIT
    assert section.page_width.pt == pytest.approx(a4_short, abs=1.0)
    assert section.page_height.pt == pytest.approx(a4_long, abs=1.0)


# --- OCR pipeline reuse and records -----------------------------------------


def test_export_uses_prepare_page_and_core_ocr_engine_with_option_passthrough(
    tmp_path, monkeypatch
):
    src = _png(tmp_path, "src/opts.png", (80, 40), dpi=(300, 300))
    models = tmp_path / "models"
    prepare_calls: list[tuple[Path, ConvertOptions]] = []
    original_prepare = docxops.prepare_page

    def spy_prepare(path, opts):
        prepare_calls.append((Path(path), opts))
        return original_prepare(path, opts)

    monkeypatch.setattr(docxops, "prepare_page", spy_prepare)
    engine = FakeEngine([_box("AB", 2, 2, 18, 12)])
    factory_calls = _patch_engine(monkeypatch, engine)
    opts = ConvertOptions(
        grayscale=True,
        orient="90",
        dpi=150,
        ocr_lang="en",
        ocr_model_dir=models,
        force=True,
        overwrite=False,
    )
    dst = _make_output(tmp_path, "opts.docx")

    result = docxops.export_docx_item(src, dst, opts)

    assert result.dst == dst
    assert prepare_calls == [(src, opts)]
    assert prepare_calls[0][1] is opts
    assert factory_calls == [("en", models)]
    assert engine.calls == [(20, 40)]
    record = result.records[0]
    assert record.status == "success"
    assert record.steps is not None and len(record.steps) >= 1
    assert record.src_dpi_default is None
    assert record.ocr_status == "applied"
    assert record.ocr_chars == 2


def test_success_record_reports_platform_default_dpi_when_dpi_was_assumed(tmp_path, monkeypatch):
    src = _png(tmp_path, "src/default_dpi.png", (100, 100))
    engine = FakeEngine([_box("Hi", 5, 5, 40, 20)])
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "default_dpi.docx")

    result = docxops.export_docx_item(src, dst, ConvertOptions(dpi=100))

    record = result.records[0]
    assert record.status == "success"
    assert record.src_dpi_default == PLATFORM_DEFAULT_DPI
    assert record.steps is None
    assert record.ocr_status == "applied"
    assert record.ocr_chars == 2
    assert record.out_size == dst.stat().st_size > 0


def test_export_isolates_preprocessing_and_ocr_failures(tmp_path, monkeypatch):
    missing = tmp_path / "src" / "missing.png"
    engine = FakeEngine([])
    factory_calls = _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "missing.docx")

    result = docxops.export_docx_item(missing, dst, ConvertOptions())

    assert result.dst is None
    assert result.pages == 0
    assert result.warnings == []
    assert len(result.records) == 1
    record = result.records[0]
    assert record.src == missing
    assert record.dst == dst
    assert record.status == "failed"
    assert record.reason
    assert record.ocr_status == "failed"
    assert record.ocr_chars == 0
    assert record.out_size == 0
    assert not dst.exists()
    assert factory_calls == []

    valid = _png(tmp_path, "src/valid.png", (200, 300))

    def raise_engine(_lang, _model_dir=None):
        raise OcrError("模型缺失")

    monkeypatch.setattr(docxops, "get_ocr_engine", raise_engine)
    init_dst = _make_output(tmp_path, "init_fail.docx")
    init_result = docxops.export_docx_item(valid, init_dst, ConvertOptions())
    assert init_result.dst is None and init_result.pages == 0
    assert init_result.records[0].status == "failed"
    assert "模型缺失" in init_result.records[0].reason
    assert init_result.records[0].ocr_status == "failed"
    assert not init_dst.exists()

    class RaisingEngine:
        def recognize(self, _img):
            raise OcrError("推理失败")

    monkeypatch.setattr(docxops, "get_ocr_engine", lambda *_a, **_k: RaisingEngine())
    ocr_dst = _make_output(tmp_path, "ocr_fail.docx")
    ocr_result = docxops.export_docx_item(valid, ocr_dst, ConvertOptions())
    assert ocr_result.dst is None and ocr_result.pages == 0
    assert ocr_result.records[0].status == "failed"
    assert "推理失败" in ocr_result.records[0].reason
    assert ocr_result.records[0].ocr_status == "failed"
    assert not ocr_dst.exists()


# --- conflicts, atomic writes -----------------------------------------------


def test_export_never_overwrites_existing_target_and_uses_suffixes(tmp_path, monkeypatch):
    src = _png(tmp_path, "src/page.png", (400, 300))
    engine = FakeEngine([_box("First", 20, 20, 120, 44)])
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "page.docx")
    dst.write_bytes(b"existing-docx-sentinel")
    digest = _snapshot(dst)
    conflict_calls: list[tuple[Path, bool]] = []
    original_conflict = docxops.resolve_conflict

    def spy_conflict(path, overwrite=False):
        conflict_calls.append((Path(path), overwrite))
        return original_conflict(path, overwrite=overwrite)

    monkeypatch.setattr(docxops, "resolve_conflict", spy_conflict)
    opts = ConvertOptions()

    first = docxops.export_docx_item(src, dst, opts)

    dst_1 = dst.with_name("page_1.docx")
    assert first.dst == dst_1
    assert first.records[0].dst == dst_1
    assert _snapshot(dst) == digest
    assert _nonempty_texts(_open_doc(dst_1)) == ["First"]
    assert conflict_calls == [(dst, False)]
    _assert_clean_package(dst_1)

    digest_1 = _snapshot(dst_1)
    second = docxops.export_docx_item(src, dst, opts)

    dst_2 = dst.with_name("page_2.docx")
    assert second.dst == dst_2
    assert _snapshot(dst) == digest
    assert _snapshot(dst_1) == digest_1
    assert _nonempty_texts(_open_doc(dst_2)) == ["First"]
    assert conflict_calls == [(dst, False), (dst, False)]


def test_export_item_write_and_replace_failures_propagate_and_clean_temp(tmp_path, monkeypatch):
    from docx.document import Document as DocxDocument

    src = _png(tmp_path, "src/page.png", (200, 300))
    engine = FakeEngine([_box("Text", 10, 10, 80, 30)])
    _patch_engine(monkeypatch, engine)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    original_save = DocxDocument.save

    def broken_save(self, path):
        raise OSError("disk full")

    monkeypatch.setattr(DocxDocument, "save", broken_save)
    dst = out_dir / "save_fail.docx"
    with pytest.raises(OSError, match="disk full"):
        docxops.export_docx_item(src, dst, ConvertOptions())
    assert not dst.exists()
    assert list(out_dir.iterdir()) == []

    monkeypatch.setattr(DocxDocument, "save", original_save)

    def broken_replace(_src, _dst):
        raise OSError("replace failed")

    monkeypatch.setattr(docxops.os, "replace", broken_replace)
    dst = out_dir / "replace_fail.docx"
    with pytest.raises(OSError, match="replace failed"):
        docxops.export_docx_item(src, dst, ConvertOptions())
    assert not dst.exists()
    assert list(out_dir.iterdir()) == []


# --- merged document --------------------------------------------------------


def test_merged_docx_orders_sections_and_reuses_one_engine(tmp_path, monkeypatch):
    from docx.enum.section import WD_ORIENT

    src_a = _png(tmp_path, "src/a.png", (200, 300))
    src_b = _png(tmp_path, "src/b.png", (400, 200))
    before = {src_a: _snapshot(src_a), src_b: _snapshot(src_b)}

    def responder(img):
        width, height = img.size
        return [_box(f"Page {width}x{height}", 10, 10, 100, 30)]

    engine = FakeEngine(responder=responder)
    factory_calls = _patch_engine(monkeypatch, engine)
    opts = ConvertOptions(src_dpi=72)
    dst = _make_output(tmp_path, "merged.docx")

    result = docxops.export_merged_docx([(src_a, opts), (src_b, opts)], dst)

    assert result.dst == dst
    assert result.pages == 2
    assert result.warnings == []
    assert factory_calls == [("ch", None)]
    assert engine.calls == [(200, 300), (400, 200)]
    assert len(result.records) == 2
    assert [record.src for record in result.records] == [src_a, src_b]
    assert [record.status for record in result.records] == ["success", "success"]
    for record in result.records:
        assert record.dst == dst
        assert record.out_size == dst.stat().st_size
        assert record.ocr_status == "applied"
        assert record.ocr_chars == len("Page 200x300")
    _assert_clean_package(dst)
    document = _open_doc(dst)
    assert len(document.sections) == 2
    first_section, second_section = document.sections
    assert first_section.orientation == WD_ORIENT.PORTRAIT
    assert first_section.page_width.pt == pytest.approx(200.0, abs=0.5)
    assert first_section.page_height.pt == pytest.approx(300.0, abs=0.5)
    assert second_section.orientation == WD_ORIENT.LANDSCAPE
    assert second_section.page_width.pt == pytest.approx(400.0, abs=0.5)
    assert second_section.page_height.pt == pytest.approx(200.0, abs=0.5)
    assert _nonempty_texts(document) == ["Page 200x300", "Page 400x200"]
    unchanged = {path: _snapshot(path) for path in (src_a, src_b)}
    assert unchanged == before


def test_merged_docx_isolates_single_item_failures_in_records_order(tmp_path, monkeypatch):
    src_a = _png(tmp_path, "src/a.png", (120, 160))
    missing = tmp_path / "src" / "missing.png"
    src_c = _png(tmp_path, "src/c.png", (140, 180))

    def responder(img):
        label = "A" if img.size == (120, 160) else "C"
        return [_box(label, 10, 10, 80, 30)]

    engine = FakeEngine(responder=responder)
    factory_calls = _patch_engine(monkeypatch, engine)
    opts = ConvertOptions()
    dst = _make_output(tmp_path, "partial.docx")

    result = docxops.export_merged_docx([(src_a, opts), (missing, opts), (src_c, opts)], dst)

    assert result.dst == dst
    assert result.pages == 2
    assert result.warnings == []
    assert factory_calls == [("ch", None)]
    assert engine.calls == [(120, 160), (140, 180)]
    assert len(result.records) == 3
    assert [record.src for record in result.records] == [src_a, missing, src_c]
    assert [record.status for record in result.records] == ["success", "failed", "success"]
    failed = result.records[1]
    assert failed.dst == dst
    assert failed.reason
    assert failed.ocr_status == "failed"
    assert failed.ocr_chars == 0
    for record in (result.records[0], result.records[2]):
        assert record.dst == dst
        assert record.out_size == dst.stat().st_size
        assert record.ocr_status == "applied"
    document = _open_doc(dst)
    assert len(document.sections) == 2
    assert _nonempty_texts(document) == ["A", "C"]


def test_merged_docx_aggregates_table_fallback_warnings(tmp_path, monkeypatch):
    src_a = _png(tmp_path, "src/a.png", (400, 300))
    src_b = _png(tmp_path, "src/b.png", (400, 300))
    engine = FakeEngine(_table_boxes(score=0.2))
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "warnings.docx")

    result = docxops.export_merged_docx([(src_a, ConvertOptions()), (src_b, ConvertOptions())], dst)

    assert result.dst == dst
    assert result.pages == 2
    assert result.warnings == [TABLE_WARNING, TABLE_WARNING]
    assert [record.status for record in result.records] == ["success", "success"]
    document = _open_doc(dst)
    assert document.tables == []
    assert _nonempty_texts(document) == [
        "姓名金额",
        "张三100",
        "李四200",
        "姓名金额",
        "张三100",
        "李四200",
    ]


def test_merged_docx_no_successful_page_writes_no_file(tmp_path, monkeypatch):
    missing_a = tmp_path / "src" / "missing_a.png"
    missing_b = tmp_path / "src" / "missing_b.png"
    engine = FakeEngine([])
    _patch_engine(monkeypatch, engine)
    dst = _make_output(tmp_path, "none.docx")
    opts = ConvertOptions()

    result = docxops.export_merged_docx([(missing_a, opts), (missing_b, opts)], dst)

    assert result.dst is None
    assert result.pages == 0
    assert result.warnings == []
    assert [record.src for record in result.records] == [missing_a, missing_b]
    assert [record.status for record in result.records] == ["failed", "failed"]
    assert not dst.exists()

    empty = docxops.export_merged_docx([], dst)
    assert empty.dst is None
    assert empty.pages == 0
    assert empty.records == []
    assert empty.warnings == []


def test_merged_docx_engine_init_ocr_error_marks_all_failed_without_raising(tmp_path, monkeypatch):
    src_a = _png(tmp_path, "src/a.png", (200, 300))
    src_b = _png(tmp_path, "src/b.png", (220, 320))

    def raise_factory(_lang, _model_dir=None):
        raise OcrError("模型下载失败: 网络不可用")

    monkeypatch.setattr(docxops, "get_ocr_engine", raise_factory)
    opts = ConvertOptions()
    dst = _make_output(tmp_path, "engine_fail.docx")

    result = docxops.export_merged_docx([(src_a, opts), (src_b, opts)], dst)

    assert result.dst is None
    assert result.pages == 0
    assert result.warnings == []
    assert [record.src for record in result.records] == [src_a, src_b]
    for record in result.records:
        assert record.status == "failed"
        assert record.reason == "模型下载失败: 网络不可用"
        assert record.ocr_status == "failed"
        assert record.ocr_chars == 0
    assert not dst.exists()


def test_merged_docx_conflict_and_write_failures(tmp_path, monkeypatch):
    from docx.document import Document as DocxDocument

    src = _png(tmp_path, "src/a.png", (200, 300))
    engine = FakeEngine([_box("Merged", 10, 10, 100, 30)])
    _patch_engine(monkeypatch, engine)
    opts = ConvertOptions()
    dst = _make_output(tmp_path, "merged.docx")
    dst.write_bytes(b"existing-merged")
    digest = _snapshot(dst)

    result = docxops.export_merged_docx([(src, opts)], dst)

    dst_1 = dst.with_name("merged_1.docx")
    assert result.dst == dst_1
    assert result.pages == 1
    assert result.records[0].dst == dst_1
    assert _snapshot(dst) == digest
    assert _nonempty_texts(_open_doc(dst_1)) == ["Merged"]

    out_dir = tmp_path / "fail_out"
    out_dir.mkdir()
    original_save = DocxDocument.save

    def broken_save(self, path):
        raise OSError("merged disk full")

    monkeypatch.setattr(DocxDocument, "save", broken_save)
    fail_dst = out_dir / "merged_fail.docx"
    with pytest.raises(OSError, match="merged disk full"):
        docxops.export_merged_docx([(src, opts)], fail_dst)
    assert not fail_dst.exists()
    assert list(out_dir.iterdir()) == []

    monkeypatch.setattr(DocxDocument, "save", original_save)

    def broken_replace(_src, _dst):
        raise OSError("merged replace failed")

    monkeypatch.setattr(docxops.os, "replace", broken_replace)
    replace_dst = out_dir / "merged_replace.docx"
    with pytest.raises(OSError, match="merged replace failed"):
        docxops.export_merged_docx([(src, opts)], replace_dst)
    assert not replace_dst.exists()
    assert list(out_dir.iterdir()) == []
