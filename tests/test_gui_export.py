"""T-GUI-08 tests: format conversion export (FR-21 / AC-37).

All tests run under the offscreen Qt platform via pytest-qt; sample images are
generated at runtime with Pillow and waits use ``qtbot.waitUntil`` only (no
real display, system dialogs, network or sleep).  Export snapshots targets on
the GUI thread, runs core ``convert_one`` / ``export_merged_pdf`` on the serial
``batch_pool`` without touching the session state, and reports through the
status bar progress and the non-modal NoticeBar.
"""

from __future__ import annotations

import base64
import hashlib
import io
import re
import threading
from pathlib import Path

import pytest
from lxml import etree
from PIL import Image
from PySide6.QtCore import QItemSelectionModel, QModelIndex, Qt
from PySide6.QtWidgets import QApplication

from imgconv.core import converter, guiops, scanops
from imgconv.gui import strings, theme
from imgconv.gui.main_window import MainWindow
from imgconv.gui.models import (
    ImageItem,
    ItemStatus,
    ProcessParams,
    opts_from_params,
)
from imgconv.gui.workers import ExportBatchResult, ExportTarget, ExportTask

_TIMEOUT_MS = 8000
_TOLERANCE = 20
_SVG_NS = "http://www.w3.org/2000/svg"
_DATA_URI_PREFIX = "data:image/png;base64,"
_OBJ_RE = re.compile(rb"(?m)^(\d+)\s+(\d+)\s+obj\b(.*?)endobj\b", re.DOTALL)
_TRAILER_RE = re.compile(rb"startxref\s+(\d+)\s+%%EOF")
_FORMAT_NAMES = {
    "bmp": "BMP",
    "png": "PNG",
    "jpg": "JPEG",
    "webp": "WEBP",
    "tiff": "TIFF",
    "gif": "GIF",
}


@pytest.fixture(autouse=True)
def _stub_ocr_orientation(monkeypatch):
    """Guard processed ``orient=auto`` thumbnails from downloading OCR models."""

    class _NoTextEngine:
        def detect_orientation(self, _img):
            return None

    monkeypatch.setattr(scanops, "get_ocr_engine", lambda *_args, **_kwargs: _NoTextEngine())


class FakeDialogProvider:
    """Injectable picker double returning a configured output directory."""

    def __init__(self, output_directory: Path | str | None = None) -> None:
        self.output_directory = None if output_directory is None else Path(output_directory)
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
        return None


def _write_image(
    directory: Path,
    name: str,
    *,
    size: tuple[int, int] = (80, 60),
    color: tuple[int, int, int] = (200, 100, 50),
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    Image.new("RGB", size, color).save(path)
    return path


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


# --- independent PDF/SVG validation helpers --------------------------------


def _live_pdf(data: bytes) -> list[dict]:
    """Resolve live page dictionaries and validate every xref subsection."""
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
                    offsets.setdefault(obj_num, obj_offset)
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
            refs = [int(m.group(1)) for m in re.finditer(rb"(\d+)\s+\d+\s+R", kids.group(1))]
            stack = refs + stack
        else:
            pages.append({"num": node_num, "body": body, "objects": objects})
    return pages


def _assert_plain_pdf(data: bytes, page_count: int) -> None:
    pages = _live_pdf(data)
    assert len(pages) == page_count
    for page in pages:
        body = page["body"]
        assert b"/Font" not in body
        contents = re.search(rb"/Contents\s*(\[(.*?)\]|(\d+)\s+\d+\s+R)", body, re.DOTALL)
        assert contents, "page has no /Contents"
        refs = [int(m.group(1)) for m in re.finditer(rb"(\d+)\s+\d+\s+R", contents.group(0))]
        streams = []
        for ref in refs:
            stream = page["objects"][ref][1]
            assert stream is not None
            streams.append(stream)
        joined = b"\n".join(streams)
        assert re.search(rb"\bBT\b", joined) is None
        assert re.search(rb"\bT[jJ]\b", joined) is None


def _page_images(data: bytes, count: int) -> list[Image.Image]:
    streams = re.findall(rb"\xff\xd8.*?\xff\xd9", data, re.DOTALL)
    assert len(streams) >= count, "not enough embedded page images"
    return [Image.open(io.BytesIO(stream)) for stream in streams[-count:]]


def _embedded_svg_png(path: Path) -> Image.Image:
    root = etree.parse(str(path)).getroot()
    assert root.tag == f"{{{_SVG_NS}}}svg"
    image_el = root.find(f"{{{_SVG_NS}}}image")
    assert image_el is not None
    href = image_el.get("href")
    assert href is not None and href.startswith(_DATA_URI_PREFIX)
    payload = base64.b64decode(href[len(_DATA_URI_PREFIX) :])
    image = Image.open(io.BytesIO(payload))
    image.load()
    assert image.format == "PNG"
    return image


def _file_rgb_bytes(path: Path, fmt: str) -> bytes:
    if fmt == "svg":
        return _embedded_svg_png(path).convert("RGB").tobytes()
    if fmt == "pdf":
        data = path.read_bytes()
        _assert_plain_pdf(data, 1)
        return _page_images(data, 1)[0].convert("RGB").tobytes()
    with Image.open(path) as image:
        assert image.format == _FORMAT_NAMES[fmt]
        image.load()
        return image.convert("RGB").tobytes()


def _reference_opts(params: ProcessParams | None) -> converter.ConvertOptions:
    base = opts_from_params(params)
    return converter.ConvertOptions(
        quality=85,
        lossless=False,
        bg=(255, 255, 255),
        recursive=True,
        force=True,
        overwrite=False,
        frames="first",
        svg_scale=1.0,
        pdf_merge=False,
        dpi=base.dpi,
        src_dpi=base.src_dpi,
        perspective=base.perspective,
        orient=base.orient,
        deskew=base.deskew,
        trim=base.trim,
        brightness=base.brightness,
        contrast=base.contrast,
        grayscale=base.grayscale,
        bw=base.bw,
        ocr=False,
    )


def _assert_pixel_near(pixel: tuple[int, ...], expected: tuple[int, int, int]) -> None:
    assert all(abs(a - b) <= _TOLERANCE for a, b in zip(pixel[:3], expected)), (pixel, expected)


# --- per-file export across all formats (FR-21 / AC-37) --------------------


@pytest.mark.parametrize(
    ("fmt", "action_key"),
    [
        ("bmp", "menu.convert.bmp"),
        ("png", "menu.convert.png"),
        ("jpg", "menu.convert.jpg"),
        ("webp", "menu.convert.webp"),
        ("tiff", "menu.convert.tiff"),
        ("gif", "menu.convert.gif"),
        ("svg", "menu.convert.svg"),
        ("pdf", "menu.convert.pdf_single"),
    ],
)
def test_export_per_file_formats_generate_valid_outputs(
    qtbot, tmp_path, make_window, fmt, action_key
):
    sources = tmp_path / "sources"
    first = _write_image(sources, "alpha.png", color=(220, 40, 30))
    second = _write_image(sources, "beta.png", color=(30, 160, 220))
    third = _write_image(sources, "gamma.png", color=(240, 200, 20))
    params = ProcessParams(orient="90", grayscale=True, brightness=10, contrast=-5)
    items = [
        _item("uid-a", first),
        _item(
            "uid-b",
            second,
            params=params,
            status=ItemStatus.PROCESSED,
            state_rev=1,
        ),
        _item("uid-c", third),
    ]
    out = tmp_path / "missing" / "nested" / "out"
    provider = FakeDialogProvider(output_directory=out)
    window = make_window(provider)
    window.image_model.append_items(items)
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 3, timeout=3000)
    before = _snapshot_files([first, second, third])

    window.actions[action_key].trigger()
    _wait_export_done(qtbot, window)

    assert out.is_dir()
    ext = "jpg" if fmt == "jpg" else fmt
    expected_paths = [out / f"{stem}.{ext}" for stem in ("alpha", "beta", "gamma")]
    assert sorted(path.name for path in out.iterdir()) == sorted(
        path.name for path in expected_paths
    )
    for path in expected_paths:
        assert path.is_file() and path.stat().st_size > 0
        _file_rgb_bytes(path, fmt)

    reference_dst = tmp_path / f"reference_beta.{ext}"
    record = converter.convert_one(second, reference_dst, fmt, _reference_opts(params))
    assert record.status == "success", record.reason
    assert _file_rgb_bytes(expected_paths[1], fmt) == _file_rgb_bytes(reference_dst, fmt)

    notice = window.notice_bar
    assert notice.level == "success"
    assert not notice.isHidden()
    assert notice.message_label.text() == strings.get(
        "export.done", success=3, failed=0, output_dir=str(out)
    )
    assert notice.auto_hide_timer.isActive()
    assert notice.auto_hide_timer.interval() == theme.NOTICE_AUTO_HIDE_MS == 6000
    assert provider.calls == [("output_directory", window)]
    assert window.status_bar.progress_container.isHidden()
    assert window._active_export_tasks == []
    assert _snapshot_files([first, second, third]) == before
    assert [item.uid for item in window.image_model.items()] == ["uid-a", "uid-b", "uid-c"]
    assert [item.state_rev for item in window.image_model.items()] == [0, 1, 0]
    assert QApplication.activeModalWidget() is None


def test_export_passes_fixed_options_and_spies_core_adapters(
    qtbot, tmp_path, make_window, monkeypatch
):
    sources = tmp_path / "sources"
    first = _write_image(sources, "first.png", color=(180, 40, 30))
    second = _write_image(sources, "second.png", color=(20, 140, 210))
    params = ProcessParams(grayscale=True, brightness=15)
    window = make_window(FakeDialogProvider(output_directory=tmp_path / "out"))
    window.image_model.append_items(
        [
            _item("uid-a", first),
            _item(
                "uid-b",
                second,
                params=params,
                status=ItemStatus.PROCESSED,
                state_rev=2,
            ),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 2, timeout=3000)

    convert_calls: list[tuple[Path, Path, str, converter.ConvertOptions]] = []
    original_convert = converter.convert_one

    def spy_convert(src, dst, fmt, opts):
        convert_calls.append((Path(src), Path(dst), fmt, opts))
        return original_convert(src, dst, fmt, opts)

    merge_calls: list[tuple[list[tuple[Path, converter.ConvertOptions]], Path, bool]] = []
    original_merge = guiops.export_merged_pdf

    def spy_merge(items, dst, *, ocr=False):
        merge_calls.append(([(Path(src), opts) for src, opts in items], Path(dst), ocr))
        return original_merge(items, dst, ocr=ocr)

    monkeypatch.setattr(converter, "convert_one", spy_convert)
    monkeypatch.setattr(guiops, "export_merged_pdf", spy_merge)

    window.actions["menu.convert.png"].trigger()
    _wait_export_done(qtbot, window)
    assert [call[0] for call in convert_calls] == [first, second]
    assert [call[1] for call in convert_calls] == [
        tmp_path / "out" / "first.png",
        tmp_path / "out" / "second.png",
    ]
    assert all(call[2] == "png" for call in convert_calls)
    assert convert_calls[0][3] == _reference_opts(None)
    assert convert_calls[1][3] == _reference_opts(params)
    for _src, _dst, _fmt, opts in convert_calls:
        assert opts.force is True
        assert opts.overwrite is False
        assert opts.frames == "first"
        assert opts.quality == 85
        assert opts.lossless is False
        assert opts.bg == (255, 255, 255)
        assert opts.svg_scale == 1.0
        assert opts.ocr is False

    window.actions["menu.convert.pdf_single"].trigger()
    _wait_export_done(qtbot, window)
    assert len(convert_calls) == 4
    assert convert_calls[-1][2] == "pdf"
    assert convert_calls[-1][3] == _reference_opts(params)
    assert convert_calls[-1][3].ocr is False

    window.actions["menu.convert.pdf_merge"].trigger()
    _wait_export_done(qtbot, window)
    assert len(merge_calls) == 1
    items, dst, ocr = merge_calls[0]
    assert [src for src, _opts in items] == [first, second]
    assert dst == tmp_path / "out" / "合并文档.pdf"
    assert ocr is False
    assert items[0][1] == _reference_opts(None)
    assert items[1][1] == _reference_opts(params)
    assert all(opts.force is True and opts.ocr is False for _src, opts in items)
    assert dst.exists()
    _assert_plain_pdf(dst.read_bytes(), 2)

    assert window.notice_bar.level == "success"
    assert window.notice_bar.message_label.text() == strings.get(
        "export.pdf_merge_done", path=str(dst), pages=2
    )


def test_same_format_source_target_still_reencodes_and_source_is_unchanged(
    qtbot, tmp_path, make_window, monkeypatch
):
    src = tmp_path / "same.png"
    Image.new("RGB", (80, 60), (190, 80, 40)).save(src, format="PNG", compress_level=0)
    before_bytes = src.read_bytes()
    before = _snapshot_files([src])
    out = tmp_path / "out"
    window = make_window(FakeDialogProvider(output_directory=out))
    window.image_model.append_items([_item("uid-same", src)])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)

    calls: list[tuple[Path, Path, str, converter.ConvertOptions]] = []
    original_convert = converter.convert_one

    def spy_convert(src_path, dst, fmt, opts):
        calls.append((Path(src_path), Path(dst), fmt, opts))
        return original_convert(src_path, dst, fmt, opts)

    monkeypatch.setattr(converter, "convert_one", spy_convert)
    window.actions["menu.convert.png"].trigger()
    _wait_export_done(qtbot, window)

    assert len(calls) == 1
    assert calls[0][0] == src
    assert calls[0][1] == out / "same.png"
    assert calls[0][2] == "png"
    assert calls[0][3].force is True
    dst = out / "same.png"
    assert dst.is_file()
    assert dst.read_bytes() != before_bytes
    with Image.open(dst) as image:
        assert image.format == "PNG"
    assert _snapshot_files([src]) == before
    assert src.read_bytes() == before_bytes
    assert window.notice_bar.level == "success"


def test_conflict_appends_suffix_and_never_overwrites(qtbot, tmp_path, make_window):
    src = _write_image(tmp_path / "sources", "photo.png", color=(50, 180, 90))
    out = tmp_path / "out"
    out.mkdir()
    existing = out / "photo.png"
    existing.write_bytes(b"existing-photo")
    window = make_window(FakeDialogProvider(output_directory=out))
    window.image_model.append_items([_item("uid-photo", src)])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)

    window.actions["menu.convert.png"].trigger()
    _wait_export_done(qtbot, window)
    first = out / "photo_1.png"
    assert first.is_file()
    assert existing.read_bytes() == b"existing-photo"
    _file_rgb_bytes(first, "png")
    first_digest = _sha256(first)

    window.actions["menu.convert.png"].trigger()
    _wait_export_done(qtbot, window)
    assert (out / "photo_2.png").is_file()
    assert existing.read_bytes() == b"existing-photo"
    assert first_digest == _sha256(first)
    assert window.notice_bar.level == "success"


def test_batch_same_name_disambiguates_sequentially(qtbot, tmp_path, make_window):
    first = _write_image(tmp_path / "one", "dup.png", color=(210, 30, 30))
    second = _write_image(tmp_path / "two", "dup.png", color=(30, 30, 210))
    out = tmp_path / "out"
    window = make_window(FakeDialogProvider(output_directory=out))
    window.image_model.append_items([_item("uid-1", first), _item("uid-2", second)])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 2, timeout=3000)

    window.actions["menu.convert.png"].trigger()
    _wait_export_done(qtbot, window)

    plain = out / "dup.png"
    suffixed = out / "dup_1.png"
    assert plain.is_file() and suffixed.is_file()
    with Image.open(plain) as image:
        pixel = image.convert("RGB").getpixel((10, 10))
    assert pixel == (210, 30, 30)
    with Image.open(suffixed) as image:
        pixel = image.convert("RGB").getpixel((10, 10))
    assert pixel == (30, 30, 210)
    assert window.notice_bar.level == "success"
    assert window.notice_bar.message_label.text() == strings.get(
        "export.done", success=2, failed=0, output_dir=str(out)
    )


def test_cancelled_output_directory_is_silent(qtbot, tmp_path, make_window):
    src = _write_image(tmp_path / "sources", "photo.png")
    provider = FakeDialogProvider(output_directory=None)
    window = make_window(provider)
    window.image_model.append_items([_item("uid-photo", src)])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)
    before = _snapshot_files([src])

    window.actions["menu.convert.png"].trigger()
    assert provider.calls == [("output_directory", window)]
    assert window._active_export_tasks == []
    assert window.notice_bar.isHidden()
    assert window.status_bar.progress_container.isHidden()
    window.actions["menu.convert.pdf_merge"].trigger()
    assert provider.calls == [("output_directory", window), ("output_directory", window)]
    assert window._active_export_tasks == []
    assert window.notice_bar.isHidden()
    assert window.status_bar.progress_container.isHidden()
    assert _snapshot_files([src]) == before
    assert [item.uid for item in window.image_model.items()] == ["uid-photo"]


def test_merged_plain_pdf_preserves_list_order_after_drag_and_conflicts(
    qtbot, tmp_path, make_window, monkeypatch
):
    sources = tmp_path / "sources"
    src_a = _write_image(sources, "a.png", color=(230, 30, 30))
    src_b = _write_image(sources, "b.png", color=(30, 210, 30))
    src_c = _write_image(sources, "c.png", color=(30, 30, 220))
    params = ProcessParams(grayscale=True)
    window = make_window(FakeDialogProvider(output_directory=tmp_path / "merge_out"))
    window.image_model.append_items(
        [
            _item("uid-a", src_a),
            _item("uid-b", src_b, params=params, status=ItemStatus.PROCESSED, state_rev=1),
            _item("uid-c", src_c),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 3, timeout=3000)
    model = window.image_model
    mime = model.mimeData([model.index(2, 0)])
    assert mime is not None
    assert model.dropMimeData(mime, Qt.DropAction.MoveAction, 0, 0, QModelIndex())
    assert model.uids() == ["uid-c", "uid-a", "uid-b"]

    merge_calls: list[tuple[list[tuple[Path, converter.ConvertOptions]], Path, bool]] = []
    original_merge = guiops.export_merged_pdf

    def spy_merge(items, dst, *, ocr=False):
        merge_calls.append(([(Path(src), opts) for src, opts in items], Path(dst), ocr))
        return original_merge(items, dst, ocr=ocr)

    monkeypatch.setattr(guiops, "export_merged_pdf", spy_merge)
    out = tmp_path / "merge_out"
    window.actions["menu.convert.pdf_merge"].trigger()
    _wait_export_done(qtbot, window)

    dst = out / "合并文档.pdf"
    assert dst.is_file()
    data = dst.read_bytes()
    _assert_plain_pdf(data, 3)
    decoded = _page_images(data, 3)
    for page, expected in zip(decoded, [(30, 30, 220), (230, 30, 30)]):
        _assert_pixel_near(page.getpixel((10, 10)), expected)
    gray_pixel = decoded[2].getpixel((10, 10))
    assert abs(gray_pixel[0] - gray_pixel[1]) <= 2
    assert abs(gray_pixel[1] - gray_pixel[2]) <= 2

    assert len(merge_calls) == 1
    items, requested_dst, ocr = merge_calls[0]
    assert [src for src, _opts in items] == [src_c, src_a, src_b]
    assert requested_dst == dst
    assert ocr is False
    assert items[0][1].ocr is False and items[0][1].force is True
    assert items[2][1] == _reference_opts(params)
    notice = window.notice_bar
    assert notice.level == "success"
    assert notice.message_label.text() == strings.get(
        "export.pdf_merge_done", path=str(dst), pages=3
    )
    assert notice.auto_hide_timer.isActive()
    first_digest = _sha256(dst)

    window.actions["menu.convert.pdf_merge"].trigger()
    _wait_export_done(qtbot, window)
    dst_1 = out / "合并文档_1.pdf"
    assert dst_1.is_file()
    assert first_digest == _sha256(dst)
    _assert_plain_pdf(dst_1.read_bytes(), 3)
    assert len(merge_calls) == 2
    assert merge_calls[1][1] == dst
    assert window.notice_bar.level == "success"
    assert window.notice_bar.message_label.text() == strings.get(
        "export.pdf_merge_done", path=str(dst_1), pages=3
    )
    assert [item.uid for item in model.items()] == ["uid-c", "uid-a", "uid-b"]


def test_single_file_failure_is_isolated_with_core_reason_in_warning_notice(
    qtbot, tmp_path, make_window
):
    sources = tmp_path / "sources"
    first = _write_image(sources, "good_a.png", color=(200, 60, 40))
    missing = sources / "missing.png"
    second = _write_image(sources, "good_b.png", color=(40, 120, 220))
    out = tmp_path / "out"
    window = make_window(FakeDialogProvider(output_directory=out))
    window.image_model.append_items(
        [_item("uid-a", first), _item("uid-missing", missing), _item("uid-b", second)]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 3, timeout=3000)

    window.actions["menu.convert.png"].trigger()
    _wait_export_done(qtbot, window)

    assert (out / "good_a.png").is_file()
    assert (out / "good_b.png").is_file()
    assert not (out / "missing.png").exists()
    probe = converter.convert_one(missing, tmp_path / "probe.png", "png", _reference_opts(None))
    assert probe.status == "failed" and probe.reason
    notice = window.notice_bar
    assert notice.level == "warning"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    lines = notice.message_label.text().splitlines()
    assert lines[0] == strings.get("export.done", success=2, failed=1, output_dir=str(out))
    assert lines[1] == strings.get("export.failed_line", name=missing.name, reason=probe.reason)
    assert len(lines) == 2
    assert QApplication.activeModalWidget() is None


def test_unexpected_per_file_exception_is_isolated_and_batch_continues(
    qtbot, tmp_path, make_window, monkeypatch
):
    sources = tmp_path / "sources"
    first = _write_image(sources, "one.png", color=(210, 50, 50))
    middle = _write_image(sources, "two.png", color=(50, 210, 50))
    last = _write_image(sources, "three.png", color=(50, 50, 210))
    out = tmp_path / "out"
    window = make_window(FakeDialogProvider(output_directory=out))
    window.image_model.append_items(
        [_item("uid-1", first), _item("uid-2", middle), _item("uid-3", last)]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 3, timeout=3000)

    seen: list[Path] = []
    original_convert = converter.convert_one

    def spy_convert(src, dst, fmt, opts):
        seen.append(Path(src))
        if Path(src) == middle:
            raise RuntimeError("boom adapter")
        return original_convert(src, dst, fmt, opts)

    monkeypatch.setattr(converter, "convert_one", spy_convert)
    window.actions["menu.convert.png"].trigger()
    _wait_export_done(qtbot, window)

    assert seen == [first, middle, last]
    assert (out / "one.png").is_file()
    assert (out / "three.png").is_file()
    assert not (out / "two.png").exists()
    notice = window.notice_bar
    assert notice.level == "warning"
    assert not notice.auto_hide_timer.isActive()
    lines = notice.message_label.text().splitlines()
    assert lines[0] == strings.get("export.done", success=2, failed=1, output_dir=str(out))
    assert lines[1] == strings.get("export.failed_line", name=middle.name, reason="boom adapter")


def test_all_files_failing_shows_error_notice_and_truncates_details(qtbot, tmp_path, make_window):
    missing = [tmp_path / "missing" / f"bad_{index:02d}.png" for index in range(12)]
    out = tmp_path / "out"
    window = make_window(FakeDialogProvider(output_directory=out))
    window.image_model.append_items(
        [_item(f"uid-{index}", path) for index, path in enumerate(missing)]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 12, timeout=3000)

    window.actions["menu.convert.png"].trigger()
    _wait_export_done(qtbot, window)

    notice = window.notice_bar
    assert notice.level == "error"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    lines = notice.message_label.text().splitlines()
    assert lines[0] == strings.get("export.done", success=0, failed=12, output_dir=str(out))
    failure_lines = [line for line in lines if line.startswith("失败:")]
    assert len(failure_lines) == 10
    for index in range(10):
        assert failure_lines[index].startswith(f"失败:bad_{index:02d}.png:")
        assert failure_lines[index].removeprefix(f"失败:bad_{index:02d}.png:").strip()
    assert lines[-1] == strings.get("notice.more_failures", n=2)
    assert "bad_10.png" not in notice.message_label.text()
    assert "bad_11.png" not in notice.message_label.text()
    assert not out.exists() or not any(out.iterdir())


def test_merged_pdf_partial_failure_warns_with_details(qtbot, tmp_path, make_window):
    sources = tmp_path / "sources"
    first = _write_image(sources, "first.png", color=(230, 30, 30))
    missing = sources / "missing.png"
    second = _write_image(sources, "second.png", color=(30, 30, 230))
    out = tmp_path / "merge_out"
    window = make_window(FakeDialogProvider(output_directory=out))
    window.image_model.append_items(
        [_item("uid-a", first), _item("uid-missing", missing), _item("uid-b", second)]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 3, timeout=3000)

    window.actions["menu.convert.pdf_merge"].trigger()
    _wait_export_done(qtbot, window)

    dst = out / "合并文档.pdf"
    assert dst.is_file()
    data = dst.read_bytes()
    _assert_plain_pdf(data, 2)
    decoded = _page_images(data, 2)
    _assert_pixel_near(decoded[0].getpixel((10, 10)), (230, 30, 30))
    _assert_pixel_near(decoded[1].getpixel((10, 10)), (30, 30, 230))
    notice = window.notice_bar
    assert notice.level == "warning"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    lines = notice.message_label.text().splitlines()
    assert lines[0] == strings.get("export.pdf_merge_done", path=str(dst), pages=2)
    assert lines[1].startswith("失败:missing.png:")
    assert lines[1].removeprefix("失败:missing.png:").strip()
    assert len(lines) == 2


def test_merged_pdf_all_failed_is_error_without_product(qtbot, tmp_path, make_window):
    missing = tmp_path / "sources" / "missing.png"
    out = tmp_path / "merge_out"
    window = make_window(FakeDialogProvider(output_directory=out))
    window.image_model.append_items([_item("uid-missing", missing)])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)

    window.actions["menu.convert.pdf_merge"].trigger()
    _wait_export_done(qtbot, window)

    assert not (out / "合并文档.pdf").exists()
    notice = window.notice_bar
    assert notice.level == "error"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    lines = notice.message_label.text().splitlines()
    assert lines[0].startswith("导出失败:")
    assert lines[0] != "导出失败:"
    assert lines[1].startswith("失败:missing.png:")
    assert lines[1].removeprefix("失败:missing.png:").strip()
    assert QApplication.activeModalWidget() is None


def test_global_export_exception_shows_failed_global_error(
    qtbot, tmp_path, make_window, monkeypatch
):
    src = _write_image(tmp_path / "sources", "photo.png")
    out = tmp_path / "out"
    window = make_window(FakeDialogProvider(output_directory=out))
    window.image_model.append_items([_item("uid-photo", src)])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)

    def boom(items, dst, *, ocr=False):
        raise RuntimeError("merge exploded")

    monkeypatch.setattr(guiops, "export_merged_pdf", boom)
    window.actions["menu.convert.pdf_merge"].trigger()
    _wait_export_done(qtbot, window)

    notice = window.notice_bar
    assert notice.level == "error"
    assert not notice.isHidden()
    assert not notice.auto_hide_timer.isActive()
    assert notice.message_label.text() == strings.get(
        "export.failed_global", reason="merge exploded"
    )
    assert window._active_export_tasks == []
    assert window.status_bar.progress_container.isHidden()
    assert QApplication.activeModalWidget() is None


def test_export_success_notice_auto_hides_with_injected_timeout(qtbot, tmp_path, make_window):
    src = _write_image(tmp_path / "sources", "photo.png")
    out = tmp_path / "out"
    provider = FakeDialogProvider(output_directory=out)
    window = make_window(provider, notice_auto_hide_ms=25)
    window.image_model.append_items([_item("uid-photo", src)])
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 1, timeout=3000)

    window.actions["menu.convert.png"].trigger()
    _wait_export_done(qtbot, window)
    notice = window.notice_bar
    assert notice.level == "success"
    assert notice.message_label.text() == strings.get(
        "export.done", success=1, failed=0, output_dir=str(out)
    )
    qtbot.waitUntil(notice.isHidden, timeout=2000)
    assert not notice.auto_hide_timer.isActive()


def test_export_selected_subset_preserves_state_order_selection_cache_and_sources(
    qtbot, tmp_path, make_window
):
    sources = tmp_path / "sources"
    src_a = _write_image(sources, "alpha.png", color=(200, 60, 40))
    src_b = _write_image(sources, "beta.png", color=(40, 180, 80))
    src_c = _write_image(sources, "gamma.png", color=(40, 80, 220))
    params_b = ProcessParams(grayscale=True, brightness=10)
    window = make_window(FakeDialogProvider(output_directory=tmp_path / "out"))
    window.image_model.append_items(
        [
            _item("uid-a", src_a),
            _item(
                "uid-b",
                src_b,
                params=params_b,
                status=ItemStatus.PROCESSED,
                state_rev=2,
            ),
            _item(
                "uid-c",
                src_c,
                params=ProcessParams(orient="auto"),
                status=ItemStatus.DEGRADED,
                degraded_steps=["orient:detect-failed"],
                state_rev=1,
            ),
        ]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 3, timeout=3000)
    for item in window.image_model.items():
        window.thumbnails.request(item)
    _wait_thumbnails_idle(qtbot, window)
    qtbot.waitUntil(lambda: window.thumbnails.cache_count() >= 2, timeout=_TIMEOUT_MS)
    _select_rows(window, 1)
    assert window.grid.selected_uids() == ["uid-b"]

    item_b = window.image_model.item_for_uid("uid-b")
    assert item_b is not None
    snapshot = window._export_target_snapshot()
    assert len(snapshot) == 1
    assert snapshot[0].uid == "uid-b"
    assert snapshot[0].state_rev == 2
    assert snapshot[0].source_path == src_b
    assert snapshot[0].display_name == "beta.png"
    assert snapshot[0].params == params_b
    assert snapshot[0].params is not item_b.params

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
    before_sources = _snapshot_files([src_a, src_b, src_c])

    window.actions["menu.convert.png"].trigger()
    _wait_export_done(qtbot, window)

    out = tmp_path / "out"
    assert [path.name for path in out.iterdir()] == ["beta.png"]
    _file_rgb_bytes(out / "beta.png", "png")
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
    assert [item.uid for item in window.image_model.items()] == ["uid-a", "uid-b", "uid-c"]
    assert window.grid.selected_uids() == ["uid-b"]
    assert set(window.thumbnails.cache.keys()) == set(before_cache.keys())
    for key, pixmap in before_cache.items():
        assert window.thumbnails.cache[key] is pixmap
    assert window.thumbnails.cache_bytes == before_cache_bytes
    assert _snapshot_files([src_a, src_b, src_c]) == before_sources
    assert window.notice_bar.level == "success"
    assert window.notice_bar.message_label.text() == strings.get(
        "export.done", success=1, failed=0, output_dir=str(out)
    )


def test_export_snapshots_targets_before_output_directory_picker(qtbot, tmp_path, make_window):
    sources = tmp_path / "sources"
    paths = [
        _write_image(sources, f"img{index}.png", color=(40 * index, 80, 160)) for index in range(3)
    ]
    out = tmp_path / "out"
    provider = FakeDialogProvider(output_directory=out)
    window = make_window(provider)
    window.image_model.append_items(
        [_item(f"uid-{index}", path) for index, path in enumerate(paths)]
    )
    qtbot.waitUntil(lambda: window.image_model.rowCount() == 3, timeout=3000)
    provider.on_output_pick = lambda: _select_rows(window, 0)

    window.actions["menu.convert.png"].trigger()
    _wait_export_done(qtbot, window)

    assert sorted(path.name for path in out.iterdir()) == [
        "img0.png",
        "img1.png",
        "img2.png",
    ]
    assert window.grid.selected_uids() == ["uid-0"]
    assert window.notice_bar.message_label.text() == strings.get(
        "export.done", success=3, failed=0, output_dir=str(out)
    )


def test_export_task_zero_arg_empty_and_cancelled(tmp_path):
    progress: list[tuple[int, int, str]] = []
    finished: list[ExportBatchResult] = []
    failed: list[str] = []
    task = ExportTask()
    task.signals.progress.connect(lambda done, total, phase: progress.append((done, total, phase)))
    task.signals.finished.connect(finished.append)
    task.signals.failed.connect(failed.append)
    task.run()
    assert progress == []
    assert failed == []
    assert len(finished) == 1
    result = finished[0]
    assert isinstance(result, ExportBatchResult)
    assert result.mode == "files"
    assert result.total == 0 and result.success == 0 and result.failed == 0
    assert result.results == () and result.merged_dst is None and result.pages == 0

    src = _write_image(tmp_path / "sources", "photo.png")
    cancel_event = threading.Event()
    cancel_event.set()
    cancelled_task = ExportTask(
        [ExportTarget("uid-photo", 0, src, src.name)],
        "png",
        tmp_path / "out",
        cancel_event=cancel_event,
    )
    cancelled: list[ExportBatchResult] = []
    cancelled_task.signals.finished.connect(cancelled.append)
    cancelled_task.run()
    assert len(cancelled) == 1
    assert cancelled[0].cancelled is True
    assert cancelled[0].total == 1
    assert cancelled[0].results == ()
    assert not (tmp_path / "out" / "photo.png").exists()
