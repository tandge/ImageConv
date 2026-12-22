"""T-GUI-09 tests: double-layer OCR PDF export (FR-22 / AC-38).

All tests run under the offscreen Qt platform via pytest-qt; sample images are
Pillow-generated at runtime (Chinese + English document pages) and waits use
``qtbot.waitUntil`` only (no real display, system dialogs, network or sleep).
A deterministic fake OCR engine is injected for most scenarios so the suite
runs offline on every CI matrix job; explicit/missing model directories are
exercised against the real offline core resolver.
"""

from __future__ import annotations

import hashlib
import io
import re
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image, ImageOps
from PySide6.QtCore import QItemSelectionModel, QModelIndex, Qt
from PySide6.QtWidgets import QApplication

from imgconv.core import converter, guiops
from imgconv.core.errors import OcrError
from imgconv.core.ocrops import TextBox
from imgconv.gui import strings, theme
from imgconv.gui.main_window import MainWindow, StatusBar
from imgconv.gui.models import ImageItem, ItemStatus, ProcessParams, opts_from_params

_TIMEOUT_MS = 8000
_TOLERANCE = 20
_WIDTH_LABELS = {900: "A", 940: "B", 980: "C"}
_OBJ_RE = re.compile(rb"(?m)^(\d+)\s+(\d+)\s+obj\b(.*?)endobj\b", re.DOTALL)
_TRAILER_RE = re.compile(rb"startxref\s+(\d+)\s+%%EOF")


class FakeDialogProvider:
    """Injectable picker double for output and OCR model directories."""

    def __init__(
        self,
        output_directory: Path | str | None = None,
        model_directory: Path | str | None = None,
    ) -> None:
        self.output_directory = None if output_directory is None else Path(output_directory)
        self.model_directory = None if model_directory is None else Path(model_directory)
        self.calls: list[tuple[str, object]] = []
        self.on_output_pick = None

    def pick_files(self, parent=None):
        self.calls.append(("files", parent))
        return []

    def pick_directory(self, parent=None):
        self.calls.append(("directory", parent))
        return None

    def pick_output_directory(self, parent=None):
        self.calls.append(("output_directory", parent))
        if self.on_output_pick is not None:
            self.on_output_pick()
        return self.output_directory

    def pick_model_directory(self, parent=None):
        self.calls.append(("model_directory", parent))
        return self.model_directory


def _item(uid: str, path: Path, **kwargs: object) -> ImageItem:
    defaults: dict[str, object] = {
        "uid": uid,
        "source_path": path,
        "source_key": f"key-{uid}",
        "display_name": path.name,
    }
    defaults.update(kwargs)
    return ImageItem(**defaults)  # type: ignore[arg-type]


def _select_rows(window: MainWindow, *rows: int) -> None:
    selection = window.grid.selection_model
    assert selection is not None
    selection.clearSelection()
    for row in rows:
        index = window.image_model.index(row, 0)
        selection.select(
            index,
            QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
        )


def _wait_export_done(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(
        lambda: not window._active_export_tasks and window.status_bar.progress_container.isHidden(),
        timeout=_TIMEOUT_MS,
    )


def _wait_thumbnails_idle(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(lambda: not window.thumbnails.pending_keys, timeout=_TIMEOUT_MS)


def _select_ocr_langs(window: MainWindow, *langs: str) -> None:
    """Drive the OCR language menu actions to leave exactly *langs* checked."""
    wanted = set(langs)
    for lang in ("ch", "en"):
        action = window.actions[f"menu.ocr.lang.{lang}"]
        if lang in wanted and not action.isChecked():
            action.trigger()
    for lang in ("ch", "en"):
        action = window.actions[f"menu.ocr.lang.{lang}"]
        if lang not in wanted and action.isChecked():
            action.trigger()


def _snapshot_files(paths: list[Path]) -> dict[Path, tuple[int, int, str]]:
    return {
        path: (
            path.stat().st_size,
            path.stat().st_mtime_ns,
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        for path in paths
    }


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(autouse=True)
def _clear_ocr_model_env(monkeypatch):
    monkeypatch.delenv("IMGCONV_OCR_MODEL_DIR", raising=False)


@pytest.fixture
def make_window(qtbot):
    created: list[MainWindow] = []

    def _make(provider: FakeDialogProvider, **kwargs) -> MainWindow:
        window = MainWindow(dialog_provider=provider, **kwargs)
        qtbot.addWidget(window)
        window.resize(1000, 700)
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=3000)
        created.append(window)
        return window

    yield _make
    for window in created:
        window.thumbnails.shutdown(3000)


def _make_ocr_window(make_window, provider: FakeDialogProvider, **kwargs) -> MainWindow:
    """Create a window and select *provider.model_directory* explicitly when set."""
    window = make_window(provider, **kwargs)
    if provider.model_directory is not None:
        window.actions["menu.ocr.model_dir"].trigger()
    return window


def _tint_light_pixels(
    path: Path,
    white_color: tuple[int, int, int] = (180, 215, 245),
    black_color: tuple[int, int, int] = (12, 12, 12),
) -> None:
    """Colourise the white page background while keeping the text crisp."""
    with Image.open(path) as image:
        gray = image.convert("L")
    tinted = ImageOps.colorize(gray, black=black_color, white=white_color)
    tinted.save(path)
    gray.close()
    tinted.close()


@pytest.fixture
def ocr_sources(make_ocr_document, tmp_path):
    """Three runtime-drawn Chinese/English pages A, B (tinted), C."""
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir(parents=True, exist_ok=True)
    specs = {
        "a": ("page_a.png", (900, 260)),
        "b": ("page_b.png", (940, 260)),
        "c": ("page_c.png", (980, 260)),
    }
    paths: dict[str, Path] = {}
    for key, (name, size) in specs.items():
        generated, _snippets = make_ocr_document(size=size)
        dest = sources_dir / name
        generated.replace(dest)
        paths[key] = dest
    _tint_light_pixels(paths["b"])
    return paths


def _boxes(label: str) -> list[TextBox]:
    return [
        TextBox(
            points=((20.0, 20.0), (140.0, 20.0), (140.0, 32.0), (20.0, 32.0)),
            text=f"Page {label} Invoice",
            score=0.99,
        ),
        TextBox(
            points=((20.0, 44.0), (100.0, 44.0), (100.0, 60.0), (20.0, 60.0)),
            text=f"中文{label}",
            score=0.98,
        ),
    ]


class FakeOcrEngine:
    """Deterministic offline stand-in keyed by the processed raster width."""

    def __init__(
        self,
        *,
        fail_widths: set[int] | frozenset[int] = frozenset(),
        empty: bool = False,
    ) -> None:
        self.fail_widths = set(fail_widths)
        self.empty = empty
        self.recognize_calls: list[tuple[int, int]] = []

    def recognize(self, img: Image.Image) -> list[TextBox]:
        self.recognize_calls.append((img.width, img.height))
        if img.width in self.fail_widths:
            raise OcrError(reason="识别失败:坏页")
        if self.empty:
            return []
        label = _WIDTH_LABELS.get(img.width, str(img.width))
        return _boxes(label)


def _patch_engine(monkeypatch, engine: FakeOcrEngine) -> list[tuple[str, object]]:
    factory_calls: list[tuple[str, object]] = []

    def factory(lang, model_dir=None):
        factory_calls.append((lang, model_dir))
        return engine

    monkeypatch.setattr(converter, "get_ocr_engine", factory)
    monkeypatch.setattr(guiops, "get_ocr_engine", factory)
    return factory_calls


def _spy_progress(monkeypatch) -> list[tuple[str, int, int, str]]:
    calls: list[tuple[str, int, int, str]] = []
    original = StatusBar.set_progress

    def spy(self, phase: str, done: int, total: int) -> None:
        original(self, phase, done, total)
        calls.append((phase, done, total, self.progress_label.text()))

    monkeypatch.setattr(StatusBar, "set_progress", spy)
    return calls


# --- independent PDF structure / text-layer validation helpers --------------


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
                    if obj_num not in offsets:
                        offsets[obj_num] = obj_offset
                pos = entry.end()
        trailer_start = pos + 7
        trailer_end = data.index(b">>", trailer_start) + 2
        current_trailer = data[trailer_start:trailer_end]
        if not trailer_body:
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
    images = []
    for stream in streams[-count:]:
        image = Image.open(io.BytesIO(stream))
        image.load()
        images.append(image)
    return images


def _assert_mediabox(page: dict, width: int, height: int) -> None:
    pattern = (
        rb"/MediaBox\s*\[\s*0\s+0\s+"
        + str(width).encode()
        + rb"(?:\.0+)?\s+"
        + str(height).encode()
        + rb"(?:\.0+)?\s*\]"
    )
    assert re.search(pattern, page["body"]), page["body"][:200]


def _assert_text_layer(page: dict, label: str, height: int) -> None:
    runs = _extract_text_runs(page)
    assert [run["text"] for run in runs] == [f"Page {label} Invoice", f"中文{label}"]
    latin, cjk = runs
    assert latin["encoding"] == b"WinAnsiEncoding"
    assert cjk["encoding"] == b"UniGB-UCS2-H"
    assert latin["size"] == pytest.approx(12.0)
    assert cjk["size"] == pytest.approx(16.0)
    assert latin["matrix"] == pytest.approx((1.0, 0.0, 0.0, 1.0, 20.0, height - 32.0))
    assert cjk["matrix"] == pytest.approx((1.0, 0.0, 0.0, 1.0, 20.0, height - 60.0))


def _reference_raster(src: Path, params: ProcessParams | None) -> Image.Image:
    image, _steps = converter.prepare_page(src, opts_from_params(params))
    rgb = image.convert("RGB")
    if rgb is not image:
        image.close()
    return rgb


def _assert_page_image(decoded: Image.Image, src: Path, params: ProcessParams | None) -> None:
    reference = _reference_raster(src, params)
    try:
        assert decoded.size == reference.size
        rgb = decoded.convert("RGB")
        for point in ((5, 5), (reference.width - 5, 5), (5, reference.height - 5)):
            actual = rgb.getpixel(point)
            expected = reference.getpixel(point)
            assert all(abs(a - b) <= _TOLERANCE for a, b in zip(actual, expected)), (
                point,
                actual,
                expected,
            )
    finally:
        reference.close()


def _assert_single_page_pdf(
    path: Path,
    label: str,
    src: Path,
    params: ProcessParams | None,
    size: tuple[int, int],
) -> None:
    data = path.read_bytes()
    pages, _offsets = _live_pdf(data)
    assert len(pages) == 1
    _assert_mediabox(pages[0], *size)
    _assert_text_layer(pages[0], label, size[1])
    images = _page_images(data, 1)
    assert len(images) == 1
    _assert_page_image(images[0], src, params)


# --- merged / per-file double-layer PDF export ------------------------------


def test_ocr_merge_creates_three_page_double_layer_pdf_and_conflict(
    qtbot, tmp_path, make_window, monkeypatch, ocr_sources
):
    out = tmp_path / "merge_out"
    models = tmp_path / "models"
    provider = FakeDialogProvider(output_directory=out, model_directory=models)
    window = _make_ocr_window(make_window, provider)
    params_b = ProcessParams(grayscale=True, brightness=10, contrast=-5)
    window.image_model.append_items(
        [
            _item("uid-a", ocr_sources["a"]),
            _item(
                "uid-b",
                ocr_sources["b"],
                params=params_b,
                status=ItemStatus.PROCESSED,
                state_rev=1,
            ),
            _item("uid-c", ocr_sources["c"]),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 3, timeout=3000)
    _select_ocr_langs(window, "en")
    engine = FakeOcrEngine()
    factory_calls = _patch_engine(monkeypatch, engine)

    window.actions["menu.ocr.merge"].trigger()
    _wait_export_done(qtbot, window)

    dst = out / "合并文档.pdf"
    assert dst.is_file()
    assert factory_calls == [("en", models)]
    assert engine.recognize_calls == [(900, 260), (940, 260), (980, 260)]
    data = dst.read_bytes()
    pages, _offsets = _live_pdf(data)
    assert len(pages) == 3
    sizes = ((900, 260), (940, 260), (980, 260))
    for page, label, size in zip(pages, ("A", "B", "C"), sizes):
        _assert_mediabox(page, *size)
        _assert_text_layer(page, label, size[1])
    images = _page_images(data, 3)
    assert [image.size for image in images] == list(sizes)
    _assert_page_image(images[0], ocr_sources["a"], None)
    _assert_page_image(images[1], ocr_sources["b"], params_b)
    _assert_page_image(images[2], ocr_sources["c"], None)
    gray_bg = images[1].convert("RGB").getpixel((5, 5))
    assert abs(gray_bg[0] - gray_bg[1]) <= 3
    assert abs(gray_bg[1] - gray_bg[2]) <= 3

    notice = window.notice_bar
    assert notice.level == "success"
    assert not notice.isHidden()
    assert notice.message_label.text() == strings.get(
        "export.ocr_merge_done", path=str(dst), pages=3
    )
    assert notice.auto_hide_timer.isActive()
    assert notice.auto_hide_timer.interval() == theme.NOTICE_AUTO_HIDE_MS
    assert QApplication.activeModalWidget() is None

    first_digest = _sha256(dst)
    window.actions["menu.ocr.merge"].trigger()
    _wait_export_done(qtbot, window)
    dst_1 = out / "合并文档_1.pdf"
    assert dst_1.is_file()
    assert _sha256(dst) == first_digest
    assert len(_live_pdf(dst_1.read_bytes())[0]) == 3
    assert notice.level == "success"
    assert notice.message_label.text() == strings.get(
        "export.ocr_merge_done", path=str(dst_1), pages=3
    )
    assert not notice.isHidden()
    assert notice.auto_hide_timer.isActive()


def test_ocr_single_creates_single_page_pdfs_auto_creates_dir_and_conflicts(
    qtbot, tmp_path, make_window, monkeypatch, ocr_sources
):
    models = tmp_path / "models"
    out = tmp_path / "nested" / "single_out"
    assert not out.exists()
    provider = FakeDialogProvider(output_directory=out, model_directory=models)
    window = _make_ocr_window(make_window, provider)
    params_b = ProcessParams(grayscale=True, brightness=10, contrast=-5)
    window.image_model.append_items(
        [
            _item("uid-a", ocr_sources["a"]),
            _item(
                "uid-b",
                ocr_sources["b"],
                params=params_b,
                status=ItemStatus.PROCESSED,
                state_rev=1,
            ),
            _item("uid-c", ocr_sources["c"]),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 3, timeout=3000)
    engine = FakeOcrEngine()
    _patch_engine(monkeypatch, engine)

    window.actions["menu.ocr.single"].trigger()
    _wait_export_done(qtbot, window)

    assert out.is_dir()
    assert sorted(path.name for path in out.iterdir()) == [
        "page_a.pdf",
        "page_b.pdf",
        "page_c.pdf",
    ]
    _assert_single_page_pdf(out / "page_a.pdf", "A", ocr_sources["a"], None, (900, 260))
    _assert_single_page_pdf(out / "page_b.pdf", "B", ocr_sources["b"], params_b, (940, 260))
    _assert_single_page_pdf(out / "page_c.pdf", "C", ocr_sources["c"], None, (980, 260))
    notice = window.notice_bar
    assert notice.level == "success"
    assert not notice.isHidden()
    assert notice.message_label.text() == strings.get(
        "export.ocr_single_done", success=3, failed=0, output_dir=str(out)
    )
    assert notice.auto_hide_timer.isActive()

    original_digests = {
        name: _sha256(out / name) for name in ("page_a.pdf", "page_b.pdf", "page_c.pdf")
    }
    source_snapshot = _snapshot_files([ocr_sources["a"], ocr_sources["b"], ocr_sources["c"]])
    window.actions["menu.ocr.single"].trigger()
    _wait_export_done(qtbot, window)

    assert sorted(path.name for path in out.iterdir()) == [
        "page_a.pdf",
        "page_a_1.pdf",
        "page_b.pdf",
        "page_b_1.pdf",
        "page_c.pdf",
        "page_c_1.pdf",
    ]
    for name, digest in original_digests.items():
        assert _sha256(out / name) == digest
    _assert_single_page_pdf(out / "page_a_1.pdf", "A", ocr_sources["a"], None, (900, 260))
    _assert_single_page_pdf(out / "page_b_1.pdf", "B", ocr_sources["b"], params_b, (940, 260))
    _assert_single_page_pdf(out / "page_c_1.pdf", "C", ocr_sources["c"], None, (980, 260))
    assert notice.level == "success"
    assert notice.message_label.text() == strings.get(
        "export.ocr_single_done", success=3, failed=0, output_dir=str(out)
    )
    assert (
        _snapshot_files([ocr_sources["a"], ocr_sources["b"], ocr_sources["c"]]) == source_snapshot
    )


def test_ocr_merge_after_drag_reorder_follows_current_model_order(
    qtbot, tmp_path, make_window, monkeypatch, ocr_sources
):
    models = tmp_path / "models"
    out = tmp_path / "merge_out"
    provider = FakeDialogProvider(output_directory=out, model_directory=models)
    window = _make_ocr_window(make_window, provider)
    window.image_model.append_items(
        [
            _item("uid-a", ocr_sources["a"]),
            _item("uid-b", ocr_sources["b"]),
            _item("uid-c", ocr_sources["c"]),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 3, timeout=3000)
    model = window.image_model
    mime = model.mimeData([model.index(2, 0)])
    assert mime is not None
    assert model.dropMimeData(mime, Qt.DropAction.MoveAction, 0, 0, QModelIndex())
    assert model.uids() == ["uid-c", "uid-a", "uid-b"]
    _patch_engine(monkeypatch, FakeOcrEngine())

    window.actions["menu.ocr.merge"].trigger()
    _wait_export_done(qtbot, window)

    dst = out / "合并文档.pdf"
    assert dst.is_file()
    data = dst.read_bytes()
    pages, _offsets = _live_pdf(data)
    assert len(pages) == 3
    for page, label in zip(pages, ("C", "A", "B")):
        _assert_text_layer(page, label, 260)
    images = _page_images(data, 3)
    assert [image.size for image in images] == [(980, 260), (900, 260), (940, 260)]
    _assert_page_image(images[0], ocr_sources["c"], None)
    _assert_page_image(images[1], ocr_sources["a"], None)
    _assert_page_image(images[2], ocr_sources["b"], None)
    assert window.notice_bar.message_label.text() == strings.get(
        "export.ocr_merge_done", path=str(dst), pages=3
    )


def test_ocr_export_snapshots_before_picker_and_respects_selection(
    qtbot, tmp_path, make_window, monkeypatch, ocr_sources
):
    models = tmp_path / "models"
    out_all = tmp_path / "all_out"
    provider = FakeDialogProvider(output_directory=out_all, model_directory=models)
    window = _make_ocr_window(make_window, provider)
    window.image_model.append_items(
        [
            _item("uid-a", ocr_sources["a"]),
            _item("uid-b", ocr_sources["b"]),
            _item("uid-c", ocr_sources["c"]),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 3, timeout=3000)
    _patch_engine(monkeypatch, FakeOcrEngine())
    provider.on_output_pick = lambda: _select_rows(window, 0)

    window.actions["menu.ocr.single"].trigger()
    _wait_export_done(qtbot, window)

    assert sorted(path.name for path in out_all.iterdir()) == [
        "page_a.pdf",
        "page_b.pdf",
        "page_c.pdf",
    ]
    assert window.grid.selected_uids() == ["uid-a"]
    assert window.notice_bar.message_label.text() == strings.get(
        "export.ocr_single_done", success=3, failed=0, output_dir=str(out_all)
    )

    out_selected = tmp_path / "selected_out"
    provider.on_output_pick = None
    provider.output_directory = out_selected
    _select_rows(window, 1)
    window.actions["menu.ocr.single"].trigger()
    _wait_export_done(qtbot, window)

    assert sorted(path.name for path in out_selected.iterdir()) == ["page_b.pdf"]
    assert window.notice_bar.message_label.text() == strings.get(
        "export.ocr_single_done", success=1, failed=0, output_dir=str(out_selected)
    )


def test_ocr_merge_partial_inference_failure_warns_and_keeps_good_pages(
    qtbot, tmp_path, make_window, monkeypatch, ocr_sources
):
    models = tmp_path / "models"
    out = tmp_path / "merge_out"
    provider = FakeDialogProvider(output_directory=out, model_directory=models)
    window = _make_ocr_window(make_window, provider)
    window.image_model.append_items(
        [
            _item("uid-a", ocr_sources["a"]),
            _item("uid-b", ocr_sources["b"]),
            _item("uid-c", ocr_sources["c"]),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 3, timeout=3000)
    _patch_engine(monkeypatch, FakeOcrEngine(fail_widths={940}))

    window.actions["menu.ocr.merge"].trigger()
    _wait_export_done(qtbot, window)

    dst = out / "合并文档.pdf"
    assert dst.is_file()
    data = dst.read_bytes()
    pages, _offsets = _live_pdf(data)
    assert len(pages) == 2
    _assert_text_layer(pages[0], "A", 260)
    _assert_text_layer(pages[1], "C", 260)
    images = _page_images(data, 2)
    assert [image.size for image in images] == [(900, 260), (980, 260)]
    _assert_page_image(images[0], ocr_sources["a"], None)
    _assert_page_image(images[1], ocr_sources["c"], None)

    notice = window.notice_bar
    assert notice.level == "warning"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    lines = notice.message_label.text().splitlines()
    assert lines[0] == strings.get("export.ocr_merge_done", path=str(dst), pages=2)
    assert lines[1] == strings.get("export.failed_line", name="page_b.png", reason="识别失败:坏页")
    assert len(lines) == 2
    assert QApplication.activeModalWidget() is None


def test_ocr_merge_all_inference_failures_is_error_without_product(
    qtbot, tmp_path, make_window, monkeypatch, ocr_sources
):
    models = tmp_path / "models"
    out = tmp_path / "merge_out"
    provider = FakeDialogProvider(output_directory=out, model_directory=models)
    window = _make_ocr_window(make_window, provider)
    window.image_model.append_items(
        [_item("uid-a", ocr_sources["a"]), _item("uid-b", ocr_sources["b"])]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 2, timeout=3000)
    _patch_engine(monkeypatch, FakeOcrEngine(fail_widths={900, 940}))

    window.actions["menu.ocr.merge"].trigger()
    _wait_export_done(qtbot, window)

    assert not (out / "合并文档.pdf").exists()
    notice = window.notice_bar
    assert notice.level == "error"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    lines = notice.message_label.text().splitlines()
    assert lines[0] == strings.get("export.failed_global", reason="识别失败:坏页")
    assert lines[1] == strings.get("export.failed_line", name="page_a.png", reason="识别失败:坏页")
    assert lines[2] == strings.get("export.failed_line", name="page_b.png", reason="识别失败:坏页")
    assert len(lines) == 3
    assert window._active_export_tasks == []
    assert window.status_bar.progress_container.isHidden()
    assert QApplication.activeModalWidget() is None


def test_ocr_single_partial_inference_failure_is_isolated_warning(
    qtbot, tmp_path, make_window, monkeypatch, ocr_sources
):
    models = tmp_path / "models"
    out = tmp_path / "single_out"
    provider = FakeDialogProvider(output_directory=out, model_directory=models)
    window = _make_ocr_window(make_window, provider)
    window.image_model.append_items(
        [
            _item("uid-a", ocr_sources["a"]),
            _item("uid-b", ocr_sources["b"]),
            _item("uid-c", ocr_sources["c"]),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 3, timeout=3000)
    _patch_engine(monkeypatch, FakeOcrEngine(fail_widths={940}))

    window.actions["menu.ocr.single"].trigger()
    _wait_export_done(qtbot, window)

    _assert_single_page_pdf(out / "page_a.pdf", "A", ocr_sources["a"], None, (900, 260))
    _assert_single_page_pdf(out / "page_c.pdf", "C", ocr_sources["c"], None, (980, 260))
    notice = window.notice_bar
    assert notice.level == "warning"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    lines = notice.message_label.text().splitlines()
    assert lines[0] == strings.get(
        "export.ocr_single_done", success=2, failed=1, output_dir=str(out)
    )
    assert lines[1] == strings.get("export.failed_line", name="page_b.png", reason="识别失败:坏页")
    assert len(lines) == 2
    assert QApplication.activeModalWidget() is None


def test_ocr_single_all_failed_is_error_and_truncates_failure_lines(qtbot, tmp_path, make_window):
    sources = tmp_path / "missing_sources"
    sources.mkdir()
    provider = FakeDialogProvider(
        output_directory=tmp_path / "out",
        model_directory=tmp_path / "models_absent",
    )
    window = _make_ocr_window(make_window, provider)
    window.image_model.append_items(
        [_item(f"uid-{index:02d}", sources / f"missing_{index:02d}.png") for index in range(12)]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 12, timeout=3000)

    window.actions["menu.ocr.single"].trigger()
    _wait_export_done(qtbot, window)

    out = tmp_path / "out"
    assert list(out.iterdir()) == []
    notice = window.notice_bar
    assert notice.level == "error"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    lines = notice.message_label.text().splitlines()
    assert len(lines) == 12
    assert lines[0] == strings.get(
        "export.ocr_single_done", success=0, failed=12, output_dir=str(out)
    )
    for index, line in enumerate(lines[1:11]):
        name = f"missing_{index:02d}.png"
        assert line.startswith(f"失败:{name}:")
        assert line.removeprefix(f"失败:{name}:").strip()
    assert lines[11] == strings.get("notice.more_failures", n=2)
    assert QApplication.activeModalWidget() is None


def test_ocr_missing_explicit_model_dir_fails_offline_for_single_and_merge(
    qtbot, tmp_path, make_window, ocr_sources
):
    missing_models = tmp_path / "missing_models"
    single_out = tmp_path / "single_out"
    merge_out = tmp_path / "merge_out"
    provider = FakeDialogProvider(output_directory=single_out, model_directory=missing_models)
    window = _make_ocr_window(make_window, provider)
    window.image_model.append_items(
        [_item("uid-a", ocr_sources["a"]), _item("uid-b", ocr_sources["b"])]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 2, timeout=3000)

    window.actions["menu.ocr.single"].trigger()
    _wait_export_done(qtbot, window)

    assert not missing_models.exists()
    notice = window.notice_bar
    assert notice.level == "error"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    lines = notice.message_label.text().splitlines()
    assert lines[0] == strings.get(
        "export.ocr_single_done", success=0, failed=2, output_dir=str(single_out)
    )
    assert len(lines) == 3
    assert lines[1].startswith("失败:page_a.png:")
    assert "离线模型目录缺少或为空" in lines[1]
    assert lines[2].startswith("失败:page_b.png:")
    assert "离线模型目录缺少或为空" in lines[2]

    provider.output_directory = merge_out
    window.actions["menu.ocr.merge"].trigger()
    _wait_export_done(qtbot, window)

    assert not (merge_out / "合并文档.pdf").exists()
    assert not missing_models.exists()
    notice = window.notice_bar
    assert notice.level == "error"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    lines = notice.message_label.text().splitlines()
    assert lines[0].startswith("导出失败:")
    assert "离线模型目录缺少或为空" in lines[0]
    assert lines[1].startswith("失败:page_a.png:")
    assert lines[2].startswith("失败:page_b.png:")
    assert len(lines) == 3
    assert QApplication.activeModalWidget() is None


def test_ocr_download_failure_on_default_cache_maps_to_file_and_no_page_errors(
    qtbot, tmp_path, make_window, monkeypatch, ocr_sources
):
    factory_calls: list[tuple[str, object]] = []

    def failing_engine(lang, model_dir=None):
        factory_calls.append((lang, model_dir))
        raise OcrError(reason="模型下载失败: 网络不可用")

    monkeypatch.setattr(converter, "get_ocr_engine", failing_engine)
    monkeypatch.setattr(guiops, "get_ocr_engine", failing_engine)
    merge_out = tmp_path / "merge_out"
    single_out = tmp_path / "single_out"
    provider = FakeDialogProvider(output_directory=merge_out)
    window = _make_ocr_window(make_window, provider)
    assert window.effective_ocr_model_dir() is None
    window.image_model.append_items(
        [_item("uid-a", ocr_sources["a"]), _item("uid-b", ocr_sources["b"])]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 2, timeout=3000)

    window.actions["menu.ocr.merge"].trigger()
    _wait_export_done(qtbot, window)

    assert not (merge_out / "合并文档.pdf").exists()
    assert factory_calls == [("ch", None)]
    notice = window.notice_bar
    assert notice.level == "error"
    assert not notice.auto_hide_timer.isActive()
    lines = notice.message_label.text().splitlines()
    assert lines[0] == strings.get("export.failed_global", reason="模型下载失败: 网络不可用")
    assert lines[1] == strings.get(
        "export.failed_line", name="page_a.png", reason="模型下载失败: 网络不可用"
    )
    assert lines[2] == strings.get(
        "export.failed_line", name="page_b.png", reason="模型下载失败: 网络不可用"
    )

    provider.output_directory = single_out
    window.actions["menu.ocr.single"].trigger()
    _wait_export_done(qtbot, window)

    assert factory_calls == [("ch", None)] * 3
    notice = window.notice_bar
    assert notice.level == "error"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    lines = notice.message_label.text().splitlines()
    assert lines[0] == strings.get(
        "export.ocr_single_done", success=0, failed=2, output_dir=str(single_out)
    )
    assert len(lines) == 3
    assert all("模型下载失败: 网络不可用" in line for line in lines[1:])
    assert QApplication.activeModalWidget() is None


def test_ocr_merge_fatal_exception_shows_failed_global_error(
    qtbot, tmp_path, make_window, monkeypatch, ocr_sources
):
    out = tmp_path / "merge_out"
    provider = FakeDialogProvider(output_directory=out, model_directory=tmp_path / "models")
    window = _make_ocr_window(make_window, provider)
    window.image_model.append_items([_item("uid-a", ocr_sources["a"])])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)

    def boom(items, dst, *, ocr=False, ocr_lang="ch", ocr_model_dir=None):
        raise RuntimeError("ocr merge exploded")

    monkeypatch.setattr(guiops, "export_merged_pdf", boom)
    window.actions["menu.ocr.merge"].trigger()
    _wait_export_done(qtbot, window)

    assert not (out / "合并文档.pdf").exists()
    notice = window.notice_bar
    assert notice.level == "error"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    assert notice.message_label.text() == strings.get(
        "export.failed_global", reason="ocr merge exploded"
    )
    assert window._active_export_tasks == []
    assert window.status_bar.progress_container.isHidden()
    assert QApplication.activeModalWidget() is None


def test_ocr_empty_counts_as_success_for_single_and_merged(
    qtbot, tmp_path, make_window, monkeypatch, make_solid_image
):
    solid_a = make_solid_image(size=(120, 80))
    solid_b = make_solid_image(size=(140, 90))
    models = tmp_path / "models"
    single_out = tmp_path / "single_out"
    merge_out = tmp_path / "merge_out"
    provider = FakeDialogProvider(output_directory=single_out, model_directory=models)
    window = _make_ocr_window(make_window, provider)
    window.image_model.append_items([_item("uid-a", solid_a), _item("uid-b", solid_b)])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 2, timeout=3000)
    _patch_engine(monkeypatch, FakeOcrEngine(empty=True))

    window.actions["menu.ocr.single"].trigger()
    _wait_export_done(qtbot, window)

    expected_names = sorted(f"{path.stem}.pdf" for path in (solid_a, solid_b))
    assert sorted(path.name for path in single_out.iterdir()) == expected_names
    for src in (solid_a, solid_b):
        data = (single_out / f"{src.stem}.pdf").read_bytes()
        pages, _offsets = _live_pdf(data)
        assert len(pages) == 1
        assert _extract_text_runs(pages[0]) == []
    notice = window.notice_bar
    assert notice.level == "success"
    assert notice.message_label.text() == strings.get(
        "export.ocr_single_done", success=2, failed=0, output_dir=str(single_out)
    )
    assert notice.auto_hide_timer.isActive()

    provider.output_directory = merge_out
    window.actions["menu.ocr.merge"].trigger()
    _wait_export_done(qtbot, window)

    dst = merge_out / "合并文档.pdf"
    assert dst.is_file()
    data = dst.read_bytes()
    pages, _offsets = _live_pdf(data)
    assert len(pages) == 2
    for page in pages:
        assert _extract_text_runs(page) == []
    assert [image.size for image in _page_images(data, 2)] == [(120, 80), (140, 90)]
    assert notice.level == "success"
    assert notice.message_label.text() == strings.get(
        "export.ocr_merge_done", path=str(dst), pages=2
    )
    assert notice.auto_hide_timer.isActive()


def test_ocr_success_notice_auto_hides_with_injected_timeout(
    qtbot, tmp_path, make_window, monkeypatch, ocr_sources
):
    out = tmp_path / "single_out"
    provider = FakeDialogProvider(output_directory=out, model_directory=tmp_path / "models")
    window = _make_ocr_window(make_window, provider, notice_auto_hide_ms=25)
    window.image_model.append_items([_item("uid-a", ocr_sources["a"])])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)
    _patch_engine(monkeypatch, FakeOcrEngine())

    window.actions["menu.ocr.single"].trigger()
    _wait_export_done(qtbot, window)

    notice = window.notice_bar
    assert notice.level == "success"
    assert notice.message_label.text() == strings.get(
        "export.ocr_single_done", success=1, failed=0, output_dir=str(out)
    )
    qtbot.waitUntil(notice.isHidden, timeout=2000)
    assert not notice.auto_hide_timer.isActive()


def test_ocr_export_cancelled_output_directory_is_silent(qtbot, tmp_path, make_window, ocr_sources):
    provider = FakeDialogProvider(output_directory=None, model_directory=tmp_path / "models")
    window = make_window(provider)
    window.image_model.append_items(
        [_item("uid-a", ocr_sources["a"]), _item("uid-b", ocr_sources["b"])]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 2, timeout=3000)
    before = _snapshot_files([ocr_sources["a"], ocr_sources["b"]])

    window.actions["menu.ocr.single"].trigger()
    assert provider.calls == [("output_directory", window)]
    assert window._active_export_tasks == []
    assert window.notice_bar.isHidden()
    assert window.status_bar.progress_container.isHidden()

    window.actions["menu.ocr.merge"].trigger()
    assert provider.calls == [
        ("output_directory", window),
        ("output_directory", window),
    ]
    assert window._active_export_tasks == []
    assert window.notice_bar.isHidden()
    assert window.status_bar.progress_container.isHidden()
    assert window.image_model.uids() == ["uid-a", "uid-b"]
    assert _snapshot_files([ocr_sources["a"], ocr_sources["b"]]) == before
    assert QApplication.activeModalWidget() is None


# --- progress, core call spies, language and model directory session rules --


def test_ocr_single_spy_convert_one_receives_ocr_options_and_progress_phase(
    qtbot, tmp_path, make_window, monkeypatch, ocr_sources
):
    models = tmp_path / "explicit_models"
    out = tmp_path / "single_out"
    provider = FakeDialogProvider(output_directory=out, model_directory=models)
    window = _make_ocr_window(make_window, provider)
    params_b = ProcessParams(grayscale=True, brightness=10, contrast=-5)
    window.image_model.append_items(
        [
            _item("uid-a", ocr_sources["a"]),
            _item(
                "uid-b",
                ocr_sources["b"],
                params=params_b,
                status=ItemStatus.PROCESSED,
                state_rev=1,
            ),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 2, timeout=3000)
    _select_ocr_langs(window, "en")
    factory_calls = _patch_engine(monkeypatch, FakeOcrEngine())
    convert_calls = []
    original_convert = converter.convert_one

    def spy_convert(src, dst, fmt, opts):
        convert_calls.append((Path(src), Path(dst), fmt, opts))
        return original_convert(src, dst, fmt, opts)

    monkeypatch.setattr(converter, "convert_one", spy_convert)
    progress_calls = _spy_progress(monkeypatch)

    window.actions["menu.ocr.single"].trigger()
    _wait_export_done(qtbot, window)

    assert [src for src, _dst, _fmt, _opts in convert_calls] == [
        ocr_sources["a"],
        ocr_sources["b"],
    ]
    expected_specs = [(out / "page_a.pdf", None), (out / "page_b.pdf", params_b)]
    for (src, dst, fmt, opts), (expected_dst, params) in zip(convert_calls, expected_specs):
        assert fmt == "pdf"
        assert dst == expected_dst
        expected_opts = replace(
            opts_from_params(params),
            force=True,
            overwrite=False,
            frames="first",
            quality=85,
            lossless=False,
            bg=(255, 255, 255),
            svg_scale=1.0,
            ocr=True,
            ocr_lang="en",
            ocr_model_dir=models,
        )
        assert opts == expected_opts, (src, opts, expected_opts)
    assert factory_calls == [("en", models), ("en", models)]
    assert progress_calls
    assert {phase for phase, _done, _total, _label in progress_calls} == {"ocr_pdf"}
    assert {(done, total) for _p, done, total, _l in progress_calls} >= {
        (0, 2),
        (1, 2),
        (2, 2),
    }
    for _phase, done, total, label in progress_calls:
        assert label == strings.get("status.progress.ocr_pdf", done=done, total=total)
    assert window.status_bar.progress_container.isHidden()
    assert window.notice_bar.level == "success"
    assert window.notice_bar.message_label.text() == strings.get(
        "export.ocr_single_done", success=2, failed=0, output_dir=str(out)
    )


def test_ocr_merge_spy_receives_opts_from_params_and_progress_phase(
    qtbot, tmp_path, make_window, monkeypatch, ocr_sources
):
    models = tmp_path / "explicit_models"
    out = tmp_path / "merge_out"
    provider = FakeDialogProvider(output_directory=out, model_directory=models)
    window = _make_ocr_window(make_window, provider)
    params_b = ProcessParams(grayscale=True, brightness=10, contrast=-5)
    window.image_model.append_items(
        [
            _item("uid-a", ocr_sources["a"]),
            _item(
                "uid-b",
                ocr_sources["b"],
                params=params_b,
                status=ItemStatus.PROCESSED,
                state_rev=1,
            ),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 2, timeout=3000)
    _select_ocr_langs(window, "en")
    _patch_engine(monkeypatch, FakeOcrEngine())
    merge_calls = []
    original_merge = guiops.export_merged_pdf

    def spy_merge(items, dst, *, ocr=False, ocr_lang="ch", ocr_model_dir=None):
        merge_calls.append(
            (
                [(Path(src), opts) for src, opts in items],
                Path(dst),
                ocr,
                ocr_lang,
                ocr_model_dir,
            )
        )
        return original_merge(items, dst, ocr=ocr, ocr_lang=ocr_lang, ocr_model_dir=ocr_model_dir)

    monkeypatch.setattr(guiops, "export_merged_pdf", spy_merge)
    progress_calls = _spy_progress(monkeypatch)

    window.actions["menu.ocr.merge"].trigger()
    _wait_export_done(qtbot, window)

    assert len(merge_calls) == 1
    items, dst, ocr, lang, model_dir = merge_calls[0]
    assert dst == out / "合并文档.pdf"
    assert ocr is True
    assert lang == "en"
    assert model_dir == models
    assert [src for src, _opts in items] == [ocr_sources["a"], ocr_sources["b"]]
    assert items[0][1] == opts_from_params(None)
    assert items[1][1] == opts_from_params(params_b)
    assert items[1][1].force is False
    assert items[1][1].grayscale is True
    assert items[1][1].brightness == 10
    assert items[1][1].contrast == -5
    assert all(opts.ocr is False for _src, opts in items)
    assert progress_calls
    assert {phase for phase, _done, _total, _label in progress_calls} == {"ocr_pdf"}
    for _phase, done, total, label in progress_calls:
        assert label == strings.get("status.progress.ocr_pdf", done=done, total=total)
    assert window.status_bar.progress_container.isHidden()
    assert window.notice_bar.level == "success"
    assert window.notice_bar.message_label.text() == strings.get(
        "export.ocr_merge_done", path=str(dst), pages=2
    )


def test_ocr_language_actions_are_multi_select_and_update_status(qtbot, make_window):
    provider = FakeDialogProvider()
    window = _make_ocr_window(make_window, provider)
    ch = window.actions["menu.ocr.lang.ch"]
    en = window.actions["menu.ocr.lang.en"]
    assert window.ocr_lang == "ch"
    assert window.ocr_langs == ("ch",)
    assert ch.isCheckable() and en.isCheckable()
    assert ch.isChecked() and not en.isChecked()
    assert ch.actionGroup() is window.ocr_lang_group
    assert en.actionGroup() is window.ocr_lang_group
    assert not window.ocr_lang_group.isExclusive()
    assert window.status_bar.ocr_lang_label.text() == strings.ocr_lang_status("ch")

    en.trigger()
    assert window.ocr_langs == ("ch", "en")
    assert window.ocr_lang == "ch"  # mixed Chinese/English uses the ch model
    assert ch.isChecked() and en.isChecked()
    assert window.status_bar.ocr_lang_label.text() == strings.ocr_lang_status(("ch", "en"))

    ch.trigger()
    assert window.ocr_langs == ("en",)
    assert window.ocr_lang == "en"
    assert en.isChecked() and not ch.isChecked()
    assert window.status_bar.ocr_lang_label.text() == strings.ocr_lang_status("en")

    ch.trigger()
    assert window.ocr_langs == ("ch", "en")
    assert window.ocr_lang == "ch"
    assert ch.isChecked() and en.isChecked()
    assert window.status_bar.ocr_lang_label.text() == strings.ocr_lang_status(("ch", "en"))


def test_ocr_multilang_selection_uses_ch_engine_for_mixed_documents(
    qtbot, tmp_path, make_window, monkeypatch, ocr_sources
):
    out = tmp_path / "mixed_out"
    models = tmp_path / "models"
    provider = FakeDialogProvider(output_directory=out, model_directory=models)
    window = _make_ocr_window(make_window, provider)
    window.image_model.append_items([_item("uid-a", ocr_sources["a"])])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)
    window.actions["menu.ocr.lang.en"].trigger()
    assert window.ocr_langs == ("ch", "en")
    engine = FakeOcrEngine()
    factory_calls = _patch_engine(monkeypatch, engine)

    window.actions["menu.ocr.merge"].trigger()
    _wait_export_done(qtbot, window)

    assert (out / "合并文档.pdf").is_file()
    assert factory_calls == [("ch", models)]
    assert engine.recognize_calls == [(900, 260)]
    assert window.notice_bar.level == "success"


def test_ocr_model_dir_priority_env_reset_and_session_only(
    qtbot, tmp_path, make_window, monkeypatch
):
    env_dir = tmp_path / "env_models_absent"
    explicit = tmp_path / "picked_models_absent"
    cache_text = strings.STRINGS["status.ocr.cache"]
    custom_text = strings.STRINGS["status.ocr.custom"]
    env_text = strings.STRINGS["status.ocr.env"]

    provider = FakeDialogProvider(model_directory=explicit)
    window = make_window(provider)
    reset = window.actions["menu.ocr.model_reset"]
    assert window.ocr_model_dir is None
    assert window.effective_ocr_model_dir() is None
    assert window.status_bar.model_label.text() == cache_text
    assert not reset.isEnabled()

    provider.model_directory = None
    window.actions["menu.ocr.model_dir"].trigger()
    assert window.ocr_model_dir is None
    assert window.effective_ocr_model_dir() is None
    assert window.status_bar.model_label.text() == cache_text
    assert not reset.isEnabled()

    provider.model_directory = explicit
    window.actions["menu.ocr.model_dir"].trigger()
    assert window.ocr_model_dir == explicit
    assert window.effective_ocr_model_dir() == explicit
    assert window.status_bar.model_label.text() == custom_text
    assert reset.isEnabled()
    assert not explicit.exists()

    monkeypatch.setenv("IMGCONV_OCR_MODEL_DIR", str(env_dir))
    assert window.effective_ocr_model_dir() == explicit
    assert window.status_bar.model_label.text() == custom_text

    env_provider = FakeDialogProvider()
    env_window = make_window(env_provider)
    assert env_window.ocr_model_dir is None
    assert env_window.effective_ocr_model_dir() == env_dir
    assert env_window.status_bar.model_label.text() == env_text
    env_reset = env_window.actions["menu.ocr.model_reset"]
    assert not env_reset.isEnabled()
    assert not env_dir.exists()
    assert window.effective_ocr_model_dir() == explicit

    env_provider.model_directory = explicit
    env_window.actions["menu.ocr.model_dir"].trigger()
    assert env_window.effective_ocr_model_dir() == explicit
    assert env_window.status_bar.model_label.text() == custom_text
    assert env_reset.isEnabled()
    env_reset.trigger()
    assert env_window.ocr_model_dir is None
    assert env_window.effective_ocr_model_dir() == env_dir
    assert env_window.status_bar.model_label.text() == env_text
    assert not env_reset.isEnabled()

    monkeypatch.setenv("IMGCONV_OCR_MODEL_DIR", str(tmp_path / "other_env"))
    assert env_window.effective_ocr_model_dir() == env_dir

    monkeypatch.delenv("IMGCONV_OCR_MODEL_DIR", raising=False)
    fresh = make_window(FakeDialogProvider())
    assert fresh.ocr_model_dir is None
    assert fresh.effective_ocr_model_dir() is None
    assert fresh.status_bar.model_label.text() == cache_text
    assert not fresh.actions["menu.ocr.model_reset"].isEnabled()

    reset.trigger()
    assert window.ocr_model_dir is None
    assert window.effective_ocr_model_dir() is None
    assert window.status_bar.model_label.text() == cache_text
    assert not reset.isEnabled()


def test_ocr_export_uses_env_model_dir_when_no_explicit_selection(
    qtbot, tmp_path, make_window, monkeypatch, ocr_sources
):
    env_dir = tmp_path / "env_models_absent"
    monkeypatch.setenv("IMGCONV_OCR_MODEL_DIR", str(env_dir))
    out = tmp_path / "single_out"
    provider = FakeDialogProvider(output_directory=out)
    window = _make_ocr_window(make_window, provider)
    window.image_model.append_items([_item("uid-a", ocr_sources["a"])])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)
    factory_calls = _patch_engine(monkeypatch, FakeOcrEngine())

    window.actions["menu.ocr.single"].trigger()
    _wait_export_done(qtbot, window)

    assert factory_calls == [("ch", env_dir)]
    assert not env_dir.exists()
    assert window.status_bar.model_label.text() == strings.STRINGS["status.ocr.env"]
    assert window.notice_bar.level == "success"
    assert window.notice_bar.message_label.text() == strings.get(
        "export.ocr_single_done", success=1, failed=0, output_dir=str(out)
    )


def test_ocr_export_preserves_order_selection_state_thumbnails_and_sources(
    qtbot, tmp_path, make_window, monkeypatch, ocr_sources
):
    models = tmp_path / "models"
    out = tmp_path / "single_out"
    provider = FakeDialogProvider(output_directory=out, model_directory=models)
    window = _make_ocr_window(make_window, provider)
    params_b = ProcessParams(grayscale=True, brightness=10, contrast=-5)
    window.image_model.append_items(
        [
            _item("uid-a", ocr_sources["a"]),
            _item(
                "uid-b",
                ocr_sources["b"],
                params=params_b,
                status=ItemStatus.PROCESSED,
                state_rev=2,
            ),
            _item("uid-c", ocr_sources["c"]),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 3, timeout=3000)
    _patch_engine(monkeypatch, FakeOcrEngine())
    _select_rows(window, 1)
    for item in window.image_model.items():
        window.thumbnails.request(item)
    _wait_thumbnails_idle(qtbot, window)
    qtbot.waitUntil(lambda: window.thumbnails.cache_count() >= 2, timeout=_TIMEOUT_MS)
    assert window.grid.selected_uids() == ["uid-b"]

    before_items = [
        (
            item.uid,
            item.source_path,
            item.display_name,
            item.params,
            item.status,
            list(item.degraded_steps),
            item.error,
            item.state_rev,
        )
        for item in window.image_model.items()
    ]
    before_cache = dict(window.thumbnails.cache)
    before_cache_bytes = window.thumbnails.cache_bytes
    before_sources = _snapshot_files([ocr_sources["a"], ocr_sources["b"], ocr_sources["c"]])

    window.actions["menu.ocr.single"].trigger()
    _wait_export_done(qtbot, window)

    assert sorted(path.name for path in out.iterdir()) == ["page_b.pdf"]
    _assert_single_page_pdf(out / "page_b.pdf", "B", ocr_sources["b"], params_b, (940, 260))
    after_items = [
        (
            item.uid,
            item.source_path,
            item.display_name,
            item.params,
            item.status,
            list(item.degraded_steps),
            item.error,
            item.state_rev,
        )
        for item in window.image_model.items()
    ]
    assert after_items == before_items
    assert window.image_model.uids() == ["uid-a", "uid-b", "uid-c"]
    assert window.grid.selected_uids() == ["uid-b"]
    assert window.status_bar.total_label.text() == strings.get("status.total", total=3)
    assert window.status_bar.selected_label.text() == strings.get("status.selected", selected=1)
    assert set(window.thumbnails.cache.keys()) == set(before_cache.keys())
    for key, pixmap in before_cache.items():
        assert window.thumbnails.cache[key] is pixmap
    assert window.thumbnails.cache_bytes == before_cache_bytes
    assert _snapshot_files([ocr_sources["a"], ocr_sources["b"], ocr_sources["c"]]) == before_sources
    assert window.notice_bar.level == "success"
    assert window.notice_bar.message_label.text() == strings.get(
        "export.ocr_single_done", success=1, failed=0, output_dir=str(out)
    )
