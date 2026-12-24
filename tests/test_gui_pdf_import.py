"""T-GUI-14 tests: PDF import, page rasterization and page-item parity (FR-29/AC-45).

All tests run under the offscreen Qt platform via pytest-qt; PDF samples are
generated at runtime through the conftest reportlab factories and images with
Pillow.  Background work is awaited through ``qtbot.waitUntil`` and threading
assertions use ``threading.Event`` rather than sleeps.  PDF page items must
match regular image items for selection, processing, processing DPI, restore,
zoom, drag reorder, removal and export while source PDFs stay read-only.
"""

from __future__ import annotations

import gc
import hashlib
import threading
import weakref
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import QItemSelectionModel, QModelIndex, QRect, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QMessageBox, QStyle, QStyleOptionViewItem

from imgconv.core import batch, converter, guiops, pdfimport, scanops
from imgconv.core.errors import DecodeError
from imgconv.core.ocrops import TextBox
from imgconv.gui import strings, theme, workers
from imgconv.gui.grid_view import ThumbnailDelegate
from imgconv.gui.main_window import MainWindow
from imgconv.gui.models import (
    ImageItem,
    ItemStatus,
    ProcessParams,
    format_process_failed,
    format_process_summary,
    opts_from_params,
    tooltip_for_item,
)
from imgconv.gui.thumbnails import THUMBNAIL_MAX_EDGE, dpr_bucket
from imgconv.gui.workers import ImportTask, TaskSignals

_TIMEOUT_MS = 15000
_PAGE_SIZE = (100.0, 150.0)
_PAGE_PX = (417, 625)
_RED = (200, 30, 30)
_GREEN = (30, 160, 60)
_BLUE = (30, 30, 200)
_TOLERANCE = 20

_FILTER_TEXT = (
    "图片文件 (*.bmp *.png *.jpg *.jpeg *.webp *.tif *.tiff *.gif *.heic *.heif *.svg "
    "*.pdf);;所有文件 (*)"
)

_EXECUTION_ACTIONS = (
    "menu.convert.bmp",
    "menu.convert.png",
    "menu.convert.jpg",
    "menu.convert.webp",
    "menu.convert.tiff",
    "menu.convert.gif",
    "menu.convert.svg",
    "menu.convert.pdf_single",
    "menu.convert.pdf_merge",
    "menu.ocr.merge",
    "menu.ocr.single",
    "menu.process.settings",
    "menu.restore.selected",
    "menu.restore.all",
)


@pytest.fixture(autouse=True)
def _offline_environment(monkeypatch):
    """Keep orient=auto offline, OCR model selection deterministic and modal-free."""

    class _NoTextEngine:
        def detect_orientation(self, _img):
            return None

    def _forbidden_dialog(*_args, **_kwargs):
        raise AssertionError("PDF page flows must never open a modal dialog")

    monkeypatch.delenv("IMGCONV_OCR_MODEL_DIR", raising=False)
    monkeypatch.setattr(scanops, "get_ocr_engine", lambda *_args, **_kwargs: _NoTextEngine())
    for name in ("information", "question", "warning", "critical", "exec"):
        monkeypatch.setattr(QMessageBox, name, _forbidden_dialog)


class FakeDialogProvider:
    """Injectable picker double for import and output directories."""

    def __init__(
        self,
        *,
        files: list[Path] | None = None,
        directory: Path | str | None = None,
        output_directory: Path | str | None = None,
        model_dir: Path | str | None = None,
    ) -> None:
        self.files = [Path(path) for path in (files or [])]
        self.directory = None if directory is None else Path(directory)
        self.output_directory = None if output_directory is None else Path(output_directory)
        self.model_dir = None if model_dir is None else Path(model_dir)
        self.calls: list[tuple[str, object]] = []

    def pick_files(self, parent=None):
        self.calls.append(("files", parent))
        return [Path(path) for path in self.files]

    def pick_directory(self, parent=None):
        self.calls.append(("directory", parent))
        return None if self.directory is None else Path(self.directory)

    def pick_output_directory(self, parent=None):
        self.calls.append(("output_directory", parent))
        return None if self.output_directory is None else Path(self.output_directory)

    def pick_model_directory(self, parent=None):
        self.calls.append(("model_directory", parent))
        return self.model_dir


@pytest.fixture
def make_window(qtbot):
    created: list[MainWindow] = []

    def _make(provider: FakeDialogProvider) -> MainWindow:
        window = MainWindow(dialog_provider=provider)
        qtbot.addWidget(window)
        window.resize(1000, 700)
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=3000)
        created.append(window)
        return window

    yield _make
    for window in created:
        window.thumbnails.shutdown(3000)


def _write_image(
    directory: Path,
    name: str,
    *,
    size: tuple[int, int] = (80, 60),
    color: tuple[int, int, int] = (12, 34, 56),
) -> Path:
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)
    return path


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _file_snapshot(paths: list[Path]) -> dict[Path, tuple[int, int, str]]:
    return {path: (path.stat().st_size, path.stat().st_mtime_ns, _sha256(path)) for path in paths}


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int, str]]:
    snapshot: dict[str, tuple[int, int, str]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            stat = path.stat()
            snapshot[path.relative_to(root).as_posix()] = (
                stat.st_size,
                stat.st_mtime_ns,
                _sha256(path),
            )
    return snapshot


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


def _dpr(window: MainWindow) -> float:
    return dpr_bucket(float(window.grid.view.devicePixelRatioF()))


def _wait_import_done(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(
        lambda: not window._active_import_tasks and window.status_bar.progress_container.isHidden(),
        timeout=_TIMEOUT_MS,
    )


def _wait_thumbnails_idle(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(lambda: not window.thumbnails.pending_keys, timeout=_TIMEOUT_MS)


def _wait_process_done(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(
        lambda: not window._process_running
        and not window._active_process_tasks
        and window.status_bar.progress_container.isHidden()
        and not window.thumbnails.pending_keys,
        timeout=_TIMEOUT_MS,
    )


def _wait_export_done(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(
        lambda: not window._active_export_tasks and window.status_bar.progress_container.isHidden(),
        timeout=_TIMEOUT_MS,
    )


def _import_files(qtbot, window: MainWindow, provider: FakeDialogProvider, files) -> None:
    provider.files = [Path(path) for path in files]
    window.actions["menu.import.file"].trigger()
    _wait_import_done(qtbot, window)


def _import_directory(
    qtbot, window: MainWindow, provider: FakeDialogProvider, directory: Path
) -> None:
    provider.directory = Path(directory)
    window.actions["menu.import.dir"].trigger()
    _wait_import_done(qtbot, window)


def _failure_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("失败:")]


def _qimage_rgb_bytes(image: QImage) -> bytes:
    rgb = image.convertToFormat(QImage.Format.Format_RGB888)
    width, height = rgb.width(), rgb.height()
    raw = bytes(rgb.constBits())
    stride = rgb.bytesPerLine()
    return b"".join(raw[row * stride : row * stride + width * 3] for row in range(height))


def _pixmap_rgb_bytes(pixmap) -> bytes:
    return _qimage_rgb_bytes(pixmap.toImage())


def _qimage_center_rgb(image: QImage) -> tuple[int, int, int]:
    color = image.pixelColor(image.width() // 2, image.height() // 2)
    return color.red(), color.green(), color.blue()


def _pil_center_rgb(image: Image.Image) -> tuple[int, int, int]:
    rgb = image.convert("RGB")
    try:
        red, green, blue = rgb.getpixel((rgb.width // 2, rgb.height // 2))[:3]
        return int(red), int(green), int(blue)
    finally:
        if rgb is not image:
            rgb.close()


def _assert_rgb_near(
    actual: tuple[int, int, int],
    expected: tuple[int, int, int],
    tolerance: int = _TOLERANCE,
) -> None:
    assert all(abs(a - e) <= tolerance for a, e in zip(actual, expected)), (actual, expected)


def _expected_thumbnail_qimage(
    src: Path,
    *,
    pdf_page: int | None,
    params: ProcessParams | None = None,
    processed: bool = False,
    dpr: float = 1.0,
) -> QImage:
    """Independent replica of the thumbnail scaling contract for parity checks."""
    if processed:
        opts = replace(opts_from_params(params), pdf_page=pdf_page)
        page, _steps = converter.prepare_page(src, opts)
    else:
        opts = replace(converter.ConvertOptions(), pdf_page=pdf_page)
        page = converter.decode_image(src, opts)
    try:
        rgb = page.convert("RGB")
        try:
            width, height = rgb.size
            raw = rgb.tobytes("raw", "RGB")
        finally:
            if rgb is not page:
                rgb.close()
    finally:
        page.close()
    qimage = QImage(raw, width, height, width * 3, QImage.Format.Format_RGB888).copy()
    ratio = max(0.25, float(dpr))
    physical_max = max(1, int(round(max(1, THUMBNAIL_MAX_EDGE) * ratio)))
    if max(width, height) > physical_max:
        qimage = qimage.scaled(
            physical_max,
            physical_max,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    qimage.setDevicePixelRatio(ratio)
    return qimage


def _render_delegate(
    delegate: ThumbnailDelegate,
    index: QModelIndex,
    *,
    row: int,
    selected: bool = False,
    hovered: bool = False,
    dpr: float = 1.0,
) -> QImage:
    image = QImage(360, 280, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    painter = QPainter(image)
    try:
        option = QStyleOptionViewItem()
        option.rect = QRect(4, 4, delegate.cell_width + 16, delegate.cell_height + 16)
        if selected:
            option.state |= QStyle.StateFlag.State_Selected
        delegate.set_hovered_row(row if hovered else -1)
        delegate.set_dpr(dpr)
        delegate.paint(painter, option, index)
    finally:
        painter.end()
        delegate.set_hovered_row(-1)
        delegate.set_dpr(1.0)
    return image


def _pixel_counts(image: QImage) -> tuple[int, int]:
    """Return ``(failure_red_pixels, painted_non_black_pixels)``."""
    rgb = image.convertToFormat(QImage.Format.Format_RGB32)
    raw = bytes(rgb.constBits())
    stride = rgb.bytesPerLine()
    red = 0
    nonblack = 0
    for y in range(rgb.height()):
        row = raw[y * stride : y * stride + rgb.width() * 4]
        for x in range(0, len(row), 4):
            blue = row[x]
            green = row[x + 1]
            red_value = row[x + 2]
            if red_value or green or blue:
                nonblack += 1
            if red_value >= 180 and green <= 130 and blue <= 130:
                red += 1
    return red, nonblack


class _ExplodingManager:
    """Delegate double proving pending/loading/failed cells never look up a pixmap."""

    def lookup(self, *_args, **_kwargs):
        raise AssertionError("placeholder/failed cells must not query the thumbnail cache")


class FakeOcrEngine:
    """Offline OCR engine recording raster size and center pixel per page."""

    def __init__(self) -> None:
        self.recognize_calls: list[tuple[int, int, tuple[int, int, int]]] = []

    def recognize(self, img: Image.Image) -> list[TextBox]:
        rgb = img.convert("RGB")
        try:
            center = rgb.getpixel((rgb.width // 2, rgb.height // 2))[:3]
            self.recognize_calls.append(
                (img.width, img.height, (int(center[0]), int(center[1]), int(center[2])))
            )
        finally:
            if rgb is not img:
                rgb.close()
        return [
            TextBox(
                points=((10.0, 10.0), (80.0, 10.0), (80.0, 24.0), (10.0, 24.0)),
                text="PDF Page",
                score=0.99,
            )
        ]


def _patch_engine(monkeypatch, engine: FakeOcrEngine) -> list[tuple[str, object]]:
    factory_calls: list[tuple[str, object]] = []

    def factory(lang, model_dir=None):
        factory_calls.append((lang, model_dir))
        return engine

    monkeypatch.setattr(converter, "get_ocr_engine", factory)
    monkeypatch.setattr(guiops, "get_ocr_engine", factory)
    return factory_calls


# --- import expansion / rendering (ARCHITECTURE §11.11 items 1-5) ------------


def test_import_pdf_expands_pages_in_order_and_renders_thumbnails(
    qtbot, tmp_path, make_pdf, make_window
):
    pdf = make_pdf("doc.pdf", pages=[_RED, _GREEN, _BLUE], page_size=_PAGE_SIZE)
    img1 = _write_image(tmp_path, "img1.png", color=(40, 120, 200))
    img2 = _write_image(tmp_path, "img2.png", color=(200, 180, 40))
    before = _snapshot_tree(tmp_path)
    provider = FakeDialogProvider(files=[pdf, img1, img2])
    window = make_window(provider)
    assert window.import_button.text() == strings.STRINGS["toolbar.import"] == "导入图片"
    inserted: list[list[str]] = []
    window.image_model.rowsInserted.connect(
        lambda _parent, first, last: inserted.append(
            [window.image_model.items()[row].render_status for row in range(first, last + 1)]
        )
    )

    _import_files(qtbot, window, provider, [pdf, img1, img2])
    _wait_thumbnails_idle(qtbot, window)

    items = window.image_model.items()
    assert [item.display_name for item in items] == [
        "doc.pdf · 第 1 页",
        "doc.pdf · 第 2 页",
        "doc.pdf · 第 3 页",
        "img1.png",
        "img2.png",
    ]
    assert [item.source_path for item in items] == [pdf, pdf, pdf, img1, img2]
    assert [item.pdf_page for item in items] == [0, 1, 2, None, None]
    assert [item.pdf_page_count for item in items] == [3, 3, 3, None, None]
    assert [item.source_key for item in items] == [
        guiops.normalize_source_key(pdf, 0),
        guiops.normalize_source_key(pdf, 1),
        guiops.normalize_source_key(pdf, 2),
        guiops.normalize_source_key(img1),
        guiops.normalize_source_key(img2),
    ]
    assert inserted == [["pending", "pending", "pending", "ready", "ready"]]
    assert len({item.uid for item in items}) == 5
    for item in items:
        assert item.status is ItemStatus.ORIGINAL
        assert item.params is None and item.error is None and item.degraded_steps == []
        assert item.render_status == "ready" and item.render_error is None

    dpr = _dpr(window)
    expected_max = int(round(THUMBNAIL_MAX_EDGE * dpr))
    expected_colors = [_RED, _GREEN, _BLUE, (40, 120, 200), (200, 180, 40)]
    for item, expected_color in zip(items, expected_colors):
        key = window.thumbnails.source_key(item.uid, dpr)
        assert key in window.thumbnails.cache
        pixmap = window.thumbnails.get(key)
        if item.pdf_page is not None:
            assert max(pixmap.width(), pixmap.height()) == expected_max
        _assert_rgb_near(_qimage_center_rgb(pixmap.toImage()), expected_color)

    notice = window.notice_bar
    assert not notice.isHidden()
    assert notice.level == "success"
    assert notice.message_label.text() == strings.get(
        "import.done", added=5, duplicate=0, unsupported=0, failed=0
    )
    assert window.status_bar.total_label.text() == strings.get("status.total", total=5)
    assert window.grid.item_count() == 5
    assert window.grid.empty_state.isHidden()
    for key in _EXECUTION_ACTIONS:
        assert window.actions[key].isEnabled(), key
    assert _snapshot_tree(tmp_path) == before


def test_import_directory_recursively_expands_pdf_and_images_in_path_order(
    qtbot, tmp_path, make_pdf, make_window
):
    tree = tmp_path / "tree"
    a = _write_image(tree, "a.png", color=(9, 9, 9))
    b = make_pdf("b.pdf", pages=[_RED, _BLUE], directory=tree, page_size=_PAGE_SIZE)
    c = _write_image(tree, "c.jpg", color=(20, 30, 40))
    sub = tree / "sub"
    d = make_pdf("d.PDF", pages=[_GREEN], directory=sub, page_size=_PAGE_SIZE)
    e = _write_image(sub, "e.png", color=(50, 60, 70))
    (sub / "skip.txt").write_text("ignored", encoding="utf-8")
    before = _snapshot_tree(tree)
    provider = FakeDialogProvider(directory=tree)
    window = make_window(provider)

    _import_directory(qtbot, window, provider, tree)
    _wait_thumbnails_idle(qtbot, window)

    items = window.image_model.items()
    assert [item.display_name for item in items] == [
        "a.png",
        "b.pdf · 第 1 页",
        "b.pdf · 第 2 页",
        "c.jpg",
        "d.PDF · 第 1 页",
        "e.png",
    ]
    assert [item.source_path for item in items] == [a, b, b, c, d, e]
    assert [item.pdf_page for item in items] == [None, 0, 1, None, 0, None]
    assert [item.pdf_page_count for item in items] == [None, 2, 2, None, 1, None]
    assert all(item.render_status == "ready" for item in items)
    notice = window.notice_bar
    assert notice.level == "success"
    assert notice.message_label.text() == strings.get(
        "import.done", added=6, duplicate=0, unsupported=0, failed=0
    )
    assert window.status_bar.total_label.text() == strings.get("status.total", total=6)
    assert _snapshot_tree(tree) == before


def test_import_precheck_probes_pdf_without_rendering_or_modifying(tmp_path, make_pdf, monkeypatch):
    pdf = make_pdf("doc.pdf", pages=[_RED, _BLUE], page_size=_PAGE_SIZE)
    before = _file_snapshot([pdf])
    probe_calls: list[Path] = []
    original_probe = pdfimport.probe_pdf

    def spy_probe(src):
        probe_calls.append(Path(src))
        return original_probe(src)

    def fail_render(*_args, **_kwargs):
        raise AssertionError("precheck must not render PDF pages")

    monkeypatch.setattr(pdfimport, "probe_pdf", spy_probe)
    monkeypatch.setattr(pdfimport, "render_pdf_page", fail_render)

    task = ImportTask([pdf], signals=TaskSignals())
    finished: list[workers.ImportResult] = []
    failed: list[str] = []
    task.signals.finished.connect(finished.append)
    task.signals.failed.connect(failed.append)
    task.run()

    assert failed == []
    assert len(finished) == 1
    result = finished[0]
    assert result.empty_directory is False
    assert [
        (candidate.status, candidate.src, candidate.pdf_page, candidate.pdf_page_count)
        for candidate in result.candidates
    ] == [
        ("ok", pdf, 0, 2),
        ("ok", pdf, 1, 2),
    ]
    assert list(result.source_keys) == [
        guiops.normalize_source_key(pdf, 0),
        guiops.normalize_source_key(pdf, 1),
    ]
    assert probe_calls == [pdf]
    assert _file_snapshot([pdf]) == before


def test_pdf_thumbnails_render_in_background_with_states_and_ui_stays_responsive(
    qtbot, tmp_path, make_pdf, make_window, monkeypatch
):
    pdf = make_pdf("slow.pdf", pages=[_RED, _GREEN, _BLUE], page_size=_PAGE_SIZE)
    before = _file_snapshot([pdf])
    provider = FakeDialogProvider()
    window = make_window(provider)
    main_ident = threading.get_ident()
    release = threading.Event()
    entered = threading.Event()
    calls: list[tuple[int, Path, int, int]] = []
    weak_refs: list[weakref.ReferenceType] = []
    original = pdfimport.render_pdf_page

    def slow_render(src, page_index, dpi=300):
        calls.append((threading.get_ident(), Path(src), int(page_index), int(dpi)))
        entered.set()
        release.wait(timeout=10)
        image = original(src, page_index, dpi)
        weak_refs.append(weakref.ref(image))
        return image

    monkeypatch.setattr(pdfimport, "render_pdf_page", slow_render)
    assert window.thumb_pool.maxThreadCount() == workers.THUMB_POOL_MAX_THREADS == 2
    initial_statuses: list[list[str]] = []
    window.image_model.rowsInserted.connect(
        lambda _parent, first, last: initial_statuses.append(
            [window.image_model.items()[row].render_status for row in range(first, last + 1)]
        )
    )
    try:
        _import_files(qtbot, window, provider, [pdf])
        items = window.image_model.items()
        assert len(items) == 3
        assert initial_statuses == [["pending", "pending", "pending"]]
        assert entered.wait(timeout=5)
        qtbot.waitUntil(
            lambda: [item.render_status for item in items].count("loading") == 2
            and [item.render_status for item in items].count("pending") == 1,
            timeout=_TIMEOUT_MS,
        )
        assert len(window.thumbnails.pending_keys) == 3
        assert len(calls) == 2
        assert main_ident not in {call[0] for call in calls}
        assert all(call[1] == pdf and call[3] == pdfimport.PDF_RENDER_DPI for call in calls)

        # The UI stays responsive while both thumbnail slots are blocked.
        _select_rows(window, 0)
        assert window.grid.selected_count() == 1
        assert window.status_bar.selected_label.text() == strings.get("status.selected", selected=1)
        old_width = window.grid.cell_width
        assert old_width == theme.CELL_DEFAULT
        assert window.grid.zoom_in() > old_width
        assert window.status_bar.zoom_label.text() == strings.get(
            "status.zoom", width=window.grid.cell_width
        )
        assert window.grid.zoom_out() == old_width
        for key in _EXECUTION_ACTIONS:
            assert window.actions[key].isEnabled(), key
        assert window.grid.running_uids == set()
        assert window.grid.delegate.badge_text(items[0]) == strings.STRINGS["grid.badge.original"]
        assert window.grid.delegate.tooltip_for(items[0]) == items[0].display_name

        delegate = ThumbnailDelegate(_ExplodingManager())
        for row in range(3):
            image = _render_delegate(delegate, window.image_model.index(row, 0), row=row)
            red, nonblack = _pixel_counts(image)
            assert red == 0, f"row {row} must not paint failure red while pending/loading"
            assert nonblack > 0, f"row {row} placeholder/card must paint"
    finally:
        release.set()

    _wait_thumbnails_idle(qtbot, window)
    qtbot.waitUntil(
        lambda: all(item.render_status == "ready" for item in items),
        timeout=_TIMEOUT_MS,
    )
    assert sorted(call[2] for call in calls) == [0, 1, 2]
    assert all(call[1] == pdf and call[3] == pdfimport.PDF_RENDER_DPI for call in calls)
    assert main_ident not in {call[0] for call in calls}
    assert len({call[0] for call in calls}) >= 2
    dpr = _dpr(window)
    expected_max = int(round(THUMBNAIL_MAX_EDGE * dpr))
    for item, color in zip(items, (_RED, _GREEN, _BLUE)):
        assert item.render_status == "ready" and item.render_error is None
        key = window.thumbnails.source_key(item.uid, dpr)
        assert key in window.thumbnails.cache
        pixmap = window.thumbnails.get(key)
        assert max(pixmap.width(), pixmap.height()) == expected_max
        _assert_rgb_near(_qimage_center_rgb(pixmap.toImage()), color)
    gc.collect()
    qtbot.waitUntil(lambda: all(ref() is None for ref in weak_refs), timeout=_TIMEOUT_MS)
    assert len(weak_refs) == 3
    assert _file_snapshot([pdf]) == before


def test_pdf_page_render_failure_is_isolated_with_placeholder_and_tooltip(
    qtbot, tmp_path, make_pdf, make_window, monkeypatch
):
    pdf = make_pdf("doc.pdf", pages=[_RED, _GREEN, _BLUE], page_size=_PAGE_SIZE)
    before = _file_snapshot([pdf])
    original = pdfimport.render_pdf_page

    def flaky(src, page_index, dpi=300):
        if int(page_index) == 1:
            raise DecodeError(src, "simulated raster failure")
        return original(src, page_index, dpi)

    monkeypatch.setattr(pdfimport, "render_pdf_page", flaky)
    provider = FakeDialogProvider(files=[pdf])
    window = make_window(provider)

    _import_files(qtbot, window, provider, [pdf])
    _wait_thumbnails_idle(qtbot, window)
    qtbot.waitUntil(
        lambda: all(
            item.render_status in ("ready", "failed") for item in window.image_model.items()
        ),
        timeout=_TIMEOUT_MS,
    )

    items = window.image_model.items()
    assert [item.render_status for item in items] == ["ready", "failed", "ready"]
    expected_error = str(DecodeError(pdf, "simulated raster failure"))
    failed_item = items[1]
    assert failed_item.render_error == expected_error
    dpr = _dpr(window)
    failed_key = window.thumbnails.source_key(failed_item.uid, dpr)
    assert failed_key in window.thumbnails.failed_keys
    assert failed_key not in window.thumbnails.cache
    for row, color in ((0, _RED), (2, _BLUE)):
        key = window.thumbnails.source_key(items[row].uid, dpr)
        assert key in window.thumbnails.cache
        _assert_rgb_near(_qimage_center_rgb(window.thumbnails.get(key).toImage()), color)

    expected_tooltip = (
        failed_item.display_name
        + "\n"
        + strings.get("grid.tooltip.render_failed", reason=expected_error)
    )
    assert tooltip_for_item(failed_item) == expected_tooltip
    delegate = ThumbnailDelegate(_ExplodingManager())
    assert delegate.tooltip_for(failed_item) == expected_tooltip
    image = _render_delegate(delegate, window.image_model.index(1, 0), row=1)
    red, nonblack = _pixel_counts(image)
    assert red > 0
    assert nonblack > 0
    assert _file_snapshot([pdf]) == before


# --- error isolation / dedup / parity (ARCHITECTURE §11.11 items 6-8) --------


def test_import_mixed_good_and_bad_pdfs_isolates_failures(
    qtbot, tmp_path, make_pdf, make_bad_pdf, make_window
):
    good = make_pdf("good.pdf", pages=[_RED, _BLUE], page_size=_PAGE_SIZE)
    corrupt = make_bad_pdf("corrupt", "corrupt.pdf")
    image = _write_image(tmp_path, "ok.png", size=(20, 16), color=(10, 20, 30))
    truncated = make_bad_pdf("truncated", "truncated.pdf")
    encrypted = make_bad_pdf("encrypted", "encrypted.pdf")
    zero_page = make_bad_pdf("zero_page", "zero_page.pdf")
    bads = [corrupt, truncated, encrypted, zero_page]
    before = _snapshot_tree(tmp_path)
    inputs = [good, corrupt, image, truncated, encrypted, zero_page]
    provider = FakeDialogProvider(files=inputs)
    window = make_window(provider)

    _import_files(qtbot, window, provider, inputs)
    _wait_thumbnails_idle(qtbot, window)

    items = window.image_model.items()
    assert [item.display_name for item in items] == [
        "good.pdf · 第 1 页",
        "good.pdf · 第 2 页",
        "ok.png",
    ]
    assert [item.source_path for item in items] == [good, good, image]
    assert all(item.render_status == "ready" for item in items)
    notice = window.notice_bar
    assert notice.level == "success"
    assert notice.message_label.text().splitlines()[0] == strings.get(
        "import.done", added=3, duplicate=0, unsupported=0, failed=4
    )
    failures = _failure_lines(notice.message_label.text())
    assert len(failures) == 4
    for line, bad in zip(failures, bads):
        prefix = f"失败:{bad.name}:"
        assert line.startswith(prefix), line
        reason = line.removeprefix(prefix).strip()
        assert reason and reason != "path does not exist"
    assert _snapshot_tree(tmp_path) == before


def test_import_all_bad_pdfs_keeps_list_empty_with_warning_notice(
    qtbot, tmp_path, make_bad_pdf, make_window
):
    bads = [
        make_bad_pdf("corrupt", "corrupt.pdf"),
        make_bad_pdf("truncated", "truncated.pdf"),
        make_bad_pdf("encrypted", "encrypted.pdf"),
        make_bad_pdf("zero_page", "zero_page.pdf"),
    ]
    before = _snapshot_tree(tmp_path)
    provider = FakeDialogProvider(files=bads)
    window = make_window(provider)

    _import_files(qtbot, window, provider, bads)
    _wait_thumbnails_idle(qtbot, window)

    assert window.image_model.rowCount() == 0
    assert window.grid.item_count() == 0
    assert not window.grid.empty_state.isHidden()
    assert window.status_bar.total_label.text() == strings.get("status.total", total=0)
    assert window.thumbnails.cache_count() == 0
    assert not window.thumbnails.pending_keys and not window.thumbnails.failed_keys
    for key in _EXECUTION_ACTIONS:
        assert not window.actions[key].isEnabled(), key
    notice = window.notice_bar
    assert not notice.isHidden()
    assert notice.level == "warning"
    assert notice.auto_hide_timer.isActive() is False
    lines = notice.message_label.text().splitlines()
    assert lines[:2] == [
        strings.STRINGS["import.none"],
        strings.get("import.done", added=0, duplicate=0, unsupported=0, failed=4),
    ]
    assert len(lines) == 6
    for line, bad in zip(lines[2:], bads):
        assert line.startswith(f"失败:{bad.name}:")
    assert provider.calls == [("files", window)]
    assert _snapshot_tree(tmp_path) == before


def test_pdf_page_dedup_keys_pages_and_equivalent_paths(qtbot, tmp_path, make_pdf, make_window):
    base = tmp_path / "base"
    sub = base / "sub"
    other = tmp_path / "other"
    pdf = make_pdf("doc.pdf", pages=[_RED, _GREEN, _BLUE], directory=base, page_size=_PAGE_SIZE)
    other_pdf = make_pdf("doc.pdf", pages=[_RED, _BLUE], directory=other, page_size=_PAGE_SIZE)
    sub.mkdir(parents=True, exist_ok=True)
    equivalent = base / "sub" / ".." / "doc.pdf"
    provider = FakeDialogProvider(files=[pdf])
    window = make_window(provider)

    _import_files(qtbot, window, provider, [pdf])
    _wait_thumbnails_idle(qtbot, window)
    first_items = window.image_model.items()
    assert [item.display_name for item in first_items] == [
        "doc.pdf · 第 1 页",
        "doc.pdf · 第 2 页",
        "doc.pdf · 第 3 页",
    ]

    # Re-importing the same PDF skips every page and keeps the rows identical.
    _import_files(qtbot, window, provider, [pdf])
    _wait_thumbnails_idle(qtbot, window)
    notice = window.notice_bar
    assert notice.level == "warning"
    assert notice.auto_hide_timer.isActive() is False
    assert notice.message_label.text().splitlines() == [
        strings.STRINGS["import.none"],
        strings.get("import.done", added=0, duplicate=3, unsupported=0, failed=0),
    ]
    assert window.image_model.items() == first_items

    # Removing page 2 makes it importable again, appended after the existing rows.
    _select_rows(window, 1)
    assert window.remove_selected() == 1
    _wait_thumbnails_idle(qtbot, window)
    assert [item.display_name for item in window.image_model.items()] == [
        "doc.pdf · 第 1 页",
        "doc.pdf · 第 3 页",
    ]
    _import_files(qtbot, window, provider, [pdf])
    _wait_thumbnails_idle(qtbot, window)
    items_after = window.image_model.items()
    assert [item.pdf_page for item in items_after] == [0, 2, 1]
    assert [item.display_name for item in items_after] == [
        "doc.pdf · 第 1 页",
        "doc.pdf · 第 3 页",
        "doc.pdf · 第 2 页",
    ]
    reimported = items_after[2]
    assert reimported.uid not in {item.uid for item in first_items}
    assert reimported.pdf_page_count == 3
    assert reimported.source_key == guiops.normalize_source_key(pdf, 1)
    notice = window.notice_bar
    assert notice.level == "success"
    lines = notice.message_label.text().splitlines()
    assert lines[0] == strings.get("import.done", added=1, duplicate=2, unsupported=0, failed=0)
    assert lines[1:] == ["重复跳过:doc.pdf", "重复跳过:doc.pdf"]

    # Another PDF with the same file name (different path) stays distinct.
    _import_files(qtbot, window, provider, [other_pdf])
    _wait_thumbnails_idle(qtbot, window)
    items_other = window.image_model.items()
    assert len(items_other) == 5
    added_other = items_other[3:]
    assert [item.pdf_page for item in added_other] == [0, 1]
    assert all(item.source_path == other_pdf for item in added_other)
    assert all(item.pdf_page_count == 2 for item in added_other)
    assert [item.display_name for item in added_other] == [
        "doc.pdf · 第 1 页",
        "doc.pdf · 第 2 页",
    ]
    assert [item.source_key for item in added_other] == [
        guiops.normalize_source_key(other_pdf, 0),
        guiops.normalize_source_key(other_pdf, 1),
    ]
    notice = window.notice_bar
    assert notice.level == "success"
    assert notice.message_label.text().splitlines()[0] == strings.get(
        "import.done", added=2, duplicate=0, unsupported=0, failed=0
    )

    # An equivalent path resolves to the same canonical keys for all pages.
    _import_files(qtbot, window, provider, [equivalent])
    _wait_thumbnails_idle(qtbot, window)
    assert len(window.image_model.items()) == 5
    notice = window.notice_bar
    assert notice.level == "warning"
    assert notice.message_label.text().splitlines() == [
        strings.STRINGS["import.none"],
        strings.get("import.done", added=0, duplicate=3, unsupported=0, failed=0),
    ]


def test_pdf_page_process_uses_same_prepare_page_and_dpi_resample(
    qtbot, tmp_path, make_pdf, make_window, monkeypatch
):
    pdf = make_pdf("doc.pdf", pages=[_RED, _BLUE], page_size=_PAGE_SIZE)
    before = _file_snapshot([pdf])
    provider = FakeDialogProvider(files=[pdf])
    window = make_window(provider)
    _import_files(qtbot, window, provider, [pdf])
    _wait_thumbnails_idle(qtbot, window)
    items = window.image_model.items()
    uid0, uid1 = items[0].uid, items[1].uid
    dpr = _dpr(window)
    calls: list[tuple[Path, converter.ConvertOptions]] = []
    original_prepare = workers.prepare_page

    def spy_prepare(src, opts):
        calls.append((Path(src), opts))
        return original_prepare(src, opts)

    monkeypatch.setattr(workers, "prepare_page", spy_prepare)

    _select_rows(window, 1)
    window._start_process(ProcessParams(grayscale=True))
    _wait_process_done(qtbot, window)
    assert len(calls) == 1
    src, opts = calls[0]
    assert src == pdf
    assert opts.pdf_page == 1
    assert opts == replace(
        opts_from_params(ProcessParams(grayscale=True)),
        ocr_lang="ch",
        ocr_model_dir=None,
        pdf_page=1,
    )
    items = window.image_model.items()
    row0, row1 = items
    assert row0.status is ItemStatus.ORIGINAL and row0.state_rev == 0
    assert row1.status is ItemStatus.PROCESSED
    assert row1.params == ProcessParams(grayscale=True)
    assert row1.state_rev == 1
    assert row1.error is None and row1.degraded_steps == []
    assert row1.render_status == "ready" and row1.render_error is None
    assert window.thumbnails.source_key(uid0, dpr) in window.thumbnails.cache
    assert window.thumbnails.source_key(uid1, dpr) in window.thumbnails.cache
    processed_key = window.thumbnails.processed_key(uid1, 1, dpr)
    assert processed_key in window.thumbnails.cache
    expected = _expected_thumbnail_qimage(
        pdf,
        pdf_page=1,
        params=ProcessParams(grayscale=True),
        processed=True,
        dpr=dpr,
    )
    actual = window.thumbnails.get(processed_key).toImage()
    assert _qimage_rgb_bytes(actual) == _qimage_rgb_bytes(expected)

    calls.clear()
    _select_rows(window, 0)
    window._start_process(ProcessParams(dpi=150))
    _wait_process_done(qtbot, window)
    assert len(calls) == 1
    src2, opts2 = calls[0]
    assert src2 == pdf and opts2.pdf_page == 0
    assert opts2 == replace(
        opts_from_params(ProcessParams(dpi=150)),
        ocr_lang="ch",
        ocr_model_dir=None,
        pdf_page=0,
    )
    row0, row1 = window.image_model.items()
    assert row0.status is ItemStatus.PROCESSED
    assert row0.params == ProcessParams(dpi=150)
    assert row0.state_rev == 1
    assert row1.status is ItemStatus.PROCESSED
    assert row1.params == ProcessParams(grayscale=True)
    assert row1.state_rev == 1
    processed_key0 = window.thumbnails.processed_key(uid0, 1, dpr)
    assert processed_key0 in window.thumbnails.cache
    expected2 = _expected_thumbnail_qimage(
        pdf,
        pdf_page=0,
        params=ProcessParams(dpi=150),
        processed=True,
        dpr=dpr,
    )
    actual2 = window.thumbnails.get(processed_key0).toImage()
    assert _qimage_rgb_bytes(actual2) == _qimage_rgb_bytes(expected2)
    reference, _steps = converter.prepare_page(
        pdf, replace(opts_from_params(ProcessParams(dpi=150)), pdf_page=0)
    )
    try:
        assert reference.width < _PAGE_PX[0] and reference.height < _PAGE_PX[1]
        reference_size = reference.size
    finally:
        reference.close()
    assert (actual2.width(), actual2.height()) == reference_size
    assert _file_snapshot([pdf]) == before


def test_pdf_page_format_export_uses_current_display_state_and_conflict_suffixes(
    qtbot, tmp_path, make_pdf, make_window, monkeypatch
):
    pdf = make_pdf("doc.pdf", pages=[_RED, _BLUE], page_size=_PAGE_SIZE)
    before = _file_snapshot([pdf])
    out = tmp_path / "out"
    out.mkdir()
    sentinel = out / "doc.png"
    sentinel.write_bytes(b"sentinel-old")
    provider = FakeDialogProvider(files=[pdf], output_directory=out)
    window = make_window(provider)
    _import_files(qtbot, window, provider, [pdf])
    _wait_thumbnails_idle(qtbot, window)
    _select_rows(window, 1)
    window._start_process(ProcessParams(grayscale=True))
    _wait_process_done(qtbot, window)
    window.grid.clear_selection()

    calls: list[tuple[Path, Path, str, converter.ConvertOptions]] = []
    original_convert = workers.convert_one

    def spy_convert(src, dst, fmt, opts):
        calls.append((Path(src), Path(dst), fmt, opts))
        return original_convert(src, dst, fmt, opts)

    monkeypatch.setattr(workers, "convert_one", spy_convert)
    window.actions["menu.convert.png"].trigger()
    _wait_export_done(qtbot, window)

    assert [dst.name for _src, dst, _fmt, _opts in calls] == ["doc_1.png", "doc_2.png"]
    assert all(src == pdf for src, _dst, _fmt, _opts in calls)
    assert all(fmt == "png" for _src, _dst, fmt, _opts in calls)
    assert [opts.pdf_page for _s, _d, _f, opts in calls] == [0, 1]
    assert calls[0][3] == replace(workers.export_options_from_params(ProcessParams()), pdf_page=0)
    assert calls[1][3] == replace(
        workers.export_options_from_params(ProcessParams(grayscale=True)), pdf_page=1
    )
    assert sentinel.read_bytes() == b"sentinel-old"
    with Image.open(out / "doc_1.png") as doc1:
        assert doc1.size == _PAGE_PX
        _assert_rgb_near(_pil_center_rgb(doc1), _RED)
    with Image.open(out / "doc_2.png") as doc2:
        assert doc2.size == _PAGE_PX
        red, green, blue = _pil_center_rgb(doc2)
        assert red == green == blue
    notice = window.notice_bar
    assert notice.level == "success"
    assert notice.message_label.text() == strings.get(
        "export.done", success=2, failed=0, output_dir=str(out)
    )
    assert _file_snapshot([pdf]) == before


# --- merged / OCR export, restore and failure flows (items 8-9) -------------


def test_pdf_page_merged_pdf_export_follows_list_order_and_current_state(
    qtbot, tmp_path, make_pdf, make_window, monkeypatch
):
    pdf = make_pdf("doc.pdf", pages=[_RED, _BLUE], page_size=_PAGE_SIZE)
    before = _file_snapshot([pdf])
    out = tmp_path / "out"
    provider = FakeDialogProvider(files=[pdf], output_directory=out)
    window = make_window(provider)
    _import_files(qtbot, window, provider, [pdf])
    _wait_thumbnails_idle(qtbot, window)

    model = window.image_model
    mime = model.mimeData([model.index(1, 0)])
    assert mime is not None
    assert model.dropMimeData(mime, Qt.DropAction.MoveAction, 0, 0, QModelIndex())
    assert [item.pdf_page for item in model.items()] == [1, 0]

    calls: list[tuple[list, Path, dict]] = []
    original_export = guiops.export_merged_pdf

    def spy_export(items, dst, *args, **kwargs):
        snapshot = [(Path(src), opts) for src, opts in items]
        calls.append((snapshot, Path(dst), dict(kwargs)))
        return original_export(items, dst, *args, **kwargs)

    monkeypatch.setattr(guiops, "export_merged_pdf", spy_export)
    window.actions["menu.convert.pdf_merge"].trigger()
    _wait_export_done(qtbot, window)

    merged = out / "合并文档.pdf"
    assert len(calls) == 1
    snapshot, dst, kwargs = calls[0]
    assert dst == merged
    assert kwargs == {"ocr": False}
    assert [src for src, _opts in snapshot] == [pdf, pdf]
    assert [opts.pdf_page for _src, opts in snapshot] == [1, 0]
    assert [opts.grayscale for _s, opts in snapshot] == [False, False]
    assert all(opts.force is True and opts.overwrite is False for _s, opts in snapshot)
    assert all(opts.frames == "first" for _s, opts in snapshot)
    assert merged.is_file()
    assert pdfimport.probe_pdf(merged) == 2
    for index, expected_color in ((0, _BLUE), (1, _RED)):
        page = pdfimport.render_pdf_page(merged, index, dpi=72)
        try:
            assert page.size == _PAGE_PX
            _assert_rgb_near(_pil_center_rgb(page), expected_color)
        finally:
            page.close()
    notice = window.notice_bar
    assert notice.level == "success"
    assert notice.message_label.text() == strings.get(
        "export.pdf_merge_done", path=str(merged), pages=2
    )
    assert _file_snapshot([pdf]) == before


def test_pdf_page_ocr_merged_and_single_exports_rasterize_pages_before_ocr(
    qtbot, tmp_path, make_pdf, make_window, monkeypatch
):
    pdf = make_pdf("doc.pdf", pages=[_RED, _BLUE], page_size=_PAGE_SIZE)
    before = _file_snapshot([pdf])
    out_merge = tmp_path / "out_merge"
    out_single = tmp_path / "out_single"
    provider = FakeDialogProvider(files=[pdf], output_directory=out_merge)
    window = make_window(provider)
    _import_files(qtbot, window, provider, [pdf])
    _wait_thumbnails_idle(qtbot, window)

    engine = FakeOcrEngine()
    factory_calls = _patch_engine(monkeypatch, engine)
    merge_calls: list[tuple[list[int], Path, dict]] = []
    original_export = guiops.export_merged_pdf

    def spy_export(items, dst, *args, **kwargs):
        merge_calls.append(([opts.pdf_page for _src, opts in items], Path(dst), dict(kwargs)))
        return original_export(items, dst, *args, **kwargs)

    monkeypatch.setattr(guiops, "export_merged_pdf", spy_export)
    single_calls: list[tuple[str, int | None, bool]] = []
    original_convert = workers.convert_one

    def spy_convert(src, dst, fmt, opts):
        single_calls.append((fmt, opts.pdf_page, opts.ocr))
        return original_convert(src, dst, fmt, opts)

    monkeypatch.setattr(workers, "convert_one", spy_convert)

    window.actions["menu.ocr.merge"].trigger()
    _wait_export_done(qtbot, window)

    merged = out_merge / "合并文档.pdf"
    assert merge_calls == [([0, 1], merged, {"ocr": True, "ocr_lang": "ch", "ocr_model_dir": None})]
    assert merged.is_file()
    assert pdfimport.probe_pdf(merged) == 2
    assert engine.recognize_calls == [
        (_PAGE_PX[0], _PAGE_PX[1], _RED),
        (_PAGE_PX[0], _PAGE_PX[1], _BLUE),
    ]
    assert factory_calls == [("ch", None)]
    for index, expected_color in ((0, _RED), (1, _BLUE)):
        page = pdfimport.render_pdf_page(merged, index, dpi=72)
        try:
            assert page.size == _PAGE_PX
            _assert_rgb_near(_pil_center_rgb(page), expected_color)
        finally:
            page.close()
    notice = window.notice_bar
    assert notice.level == "success"
    assert notice.message_label.text() == strings.get(
        "export.ocr_merge_done", path=str(merged), pages=2
    )

    provider.output_directory = out_single
    window.actions["menu.ocr.single"].trigger()
    _wait_export_done(qtbot, window)

    assert sorted(path.name for path in out_single.iterdir()) == ["doc.pdf", "doc_1.pdf"]
    assert single_calls == [("pdf", 0, True), ("pdf", 1, True)]
    assert engine.recognize_calls == [
        (_PAGE_PX[0], _PAGE_PX[1], _RED),
        (_PAGE_PX[0], _PAGE_PX[1], _BLUE),
        (_PAGE_PX[0], _PAGE_PX[1], _RED),
        (_PAGE_PX[0], _PAGE_PX[1], _BLUE),
    ]
    assert factory_calls == [("ch", None), ("ch", None), ("ch", None)]
    for name, expected_color in (("doc.pdf", _RED), ("doc_1.pdf", _BLUE)):
        path = out_single / name
        assert pdfimport.probe_pdf(path) == 1
        page = pdfimport.render_pdf_page(path, 0, dpi=72)
        try:
            assert page.size == _PAGE_PX
            _assert_rgb_near(_pil_center_rgb(page), expected_color)
        finally:
            page.close()
    notice = window.notice_bar
    assert notice.level == "success"
    assert notice.message_label.text() == strings.get(
        "export.ocr_single_done", success=2, failed=0, output_dir=str(out_single)
    )
    assert _file_snapshot([pdf]) == before


def test_pdf_page_restore_clears_processing_and_rebuilds_source_thumbnail(
    qtbot, tmp_path, make_pdf, make_window, monkeypatch
):
    pdf = make_pdf("doc.pdf", pages=[_RED, _BLUE], page_size=_PAGE_SIZE)
    before = _file_snapshot([pdf])
    provider = FakeDialogProvider(files=[pdf])
    window = make_window(provider)
    _import_files(qtbot, window, provider, [pdf])
    _wait_thumbnails_idle(qtbot, window)
    items = window.image_model.items()
    uid0, uid1 = items[0].uid, items[1].uid
    dpr = _dpr(window)
    source_key0 = window.thumbnails.source_key(uid0, dpr)
    source_key1 = window.thumbnails.source_key(uid1, dpr)
    original_bytes0 = _pixmap_rgb_bytes(window.thumbnails.get(source_key0))

    _select_rows(window, 0)
    window._start_process(ProcessParams(grayscale=True))
    _wait_process_done(qtbot, window)
    assert items[0].state_rev == 1
    assert window.thumbnails.processed_key(uid0, 1, dpr) in window.thumbnails.cache

    window.actions["menu.restore.all"].trigger()
    _wait_thumbnails_idle(qtbot, window)
    notice = window.notice_bar
    assert notice.level == "success"
    assert notice.message_label.text() == strings.STRINGS["restore.all_done"]
    items = window.image_model.items()
    assert [item.display_name for item in items] == ["doc.pdf · 第 1 页", "doc.pdf · 第 2 页"]
    assert [item.pdf_page for item in items] == [0, 1]
    assert [item.pdf_page_count for item in items] == [2, 2]
    row0, row1 = items
    assert row0.params is None and row0.status is ItemStatus.ORIGINAL
    assert row0.degraded_steps == [] and row0.error is None
    assert row0.state_rev == 2
    assert row1.state_rev == 0 and row1.status is ItemStatus.ORIGINAL
    assert window.thumbnails.processed_key(uid0, 1, dpr) not in window.thumbnails.cache
    assert source_key0 in window.thumbnails.cache and source_key1 in window.thumbnails.cache
    assert _pixmap_rgb_bytes(window.thumbnails.get(source_key0)) == original_bytes0

    # Evict the source cache, process again, then restore: the GUI must rebuild
    # the original PDF-page thumbnail through pdfimport.render_pdf_page off-thread.
    window.thumbnails._remove_cache_key(source_key0)
    assert source_key0 not in window.thumbnails.cache
    _select_rows(window, 0)
    window._start_process(ProcessParams(grayscale=True))
    _wait_process_done(qtbot, window)
    assert row0.state_rev == 3
    processed_key3 = window.thumbnails.processed_key(uid0, 3, dpr)
    assert processed_key3 in window.thumbnails.cache

    render_calls: list[tuple[int, Path, int, int]] = []
    original_render = pdfimport.render_pdf_page

    def spy_render(src, page_index, dpi=300):
        render_calls.append((threading.get_ident(), Path(src), int(page_index), int(dpi)))
        return original_render(src, page_index, dpi)

    monkeypatch.setattr(pdfimport, "render_pdf_page", spy_render)
    _select_rows(window, 0)
    window.actions["menu.restore.selected"].trigger()
    _wait_thumbnails_idle(qtbot, window)

    assert row0.params is None and row0.status is ItemStatus.ORIGINAL and row0.state_rev == 4
    assert row0.render_status == "ready" and row0.render_error is None
    assert processed_key3 not in window.thumbnails.cache
    assert source_key0 in window.thumbnails.cache
    assert _pixmap_rgb_bytes(window.thumbnails.get(source_key0)) == original_bytes0
    assert len(render_calls) == 1
    ident, src, page_index, dpi = render_calls[0]
    assert ident != threading.get_ident()
    assert src == pdf and page_index == 0 and dpi == pdfimport.PDF_RENDER_DPI
    notice = window.notice_bar
    assert notice.level == "success"
    assert notice.message_label.text() == strings.get("restore.selected_done", n=1)
    assert _file_snapshot([pdf]) == before


def test_pdf_page_process_failure_is_isolated_and_restorable(
    qtbot, tmp_path, make_pdf, make_window, monkeypatch
):
    pdf = make_pdf("doc.pdf", pages=[_RED, _BLUE], page_size=_PAGE_SIZE)
    before = _file_snapshot([pdf])
    provider = FakeDialogProvider(files=[pdf])
    window = make_window(provider)
    _import_files(qtbot, window, provider, [pdf])
    _wait_thumbnails_idle(qtbot, window)
    items = window.image_model.items()
    uid0, uid1 = items[0].uid, items[1].uid
    dpr = _dpr(window)
    error_text = str(DecodeError(pdf, "simulated page failure"))
    original_prepare = workers.prepare_page

    def flaky_prepare(src, opts):
        if getattr(opts, "pdf_page", None) == 1:
            raise DecodeError(src, "simulated page failure")
        return original_prepare(src, opts)

    monkeypatch.setattr(workers, "prepare_page", flaky_prepare)
    window.grid.select_all()
    assert window.grid.selected_count() == 2
    window._start_process(ProcessParams(grayscale=True))
    _wait_process_done(qtbot, window)

    items = window.image_model.items()
    row0, row1 = items
    assert row0.status is ItemStatus.PROCESSED
    assert row0.params == ProcessParams(grayscale=True)
    assert row0.state_rev == 1 and row0.error is None
    assert window.thumbnails.processed_key(uid0, 1, dpr) in window.thumbnails.cache
    assert row1.status is ItemStatus.FAILED
    assert row1.params is None
    assert row1.error == error_text
    assert row1.degraded_steps == []
    assert row1.state_rev == 1
    assert row1.pdf_page == 1 and row1.pdf_page_count == 2
    assert row1.render_status == "ready" and row1.render_error is None
    assert window.thumbnails.source_key(uid1, dpr) in window.thumbnails.cache
    failed_processed_key = window.thumbnails.processed_key(uid1, 1, dpr)
    assert failed_processed_key in window.thumbnails.failed_keys
    assert failed_processed_key not in window.thumbnails.cache
    delegate = ThumbnailDelegate(window.thumbnails)
    assert delegate.badge_text(row1) == strings.STRINGS["grid.badge.failed"]
    expected_tooltip = (
        row1.display_name + "\n" + strings.get("grid.tooltip.failed", reason=error_text)
    )
    assert tooltip_for_item(row1) == expected_tooltip
    assert delegate.tooltip_for(row1) == expected_tooltip
    notice = window.notice_bar
    assert notice.level == "error"
    assert notice.message_label.text().splitlines() == [
        format_process_summary(1, 0, 1),
        format_process_failed(2, row1.display_name, error_text),
    ]

    window.actions["menu.restore.all"].trigger()
    _wait_thumbnails_idle(qtbot, window)
    items = window.image_model.items()
    assert [item.status for item in items] == [ItemStatus.ORIGINAL, ItemStatus.ORIGINAL]
    assert all(item.params is None and item.error is None for item in items)
    assert all(item.degraded_steps == [] for item in items)
    assert [item.state_rev for item in items] == [2, 2]
    row0, row1 = items
    assert row1.pdf_page == 1 and row1.pdf_page_count == 2
    assert row1.render_status == "ready" and row1.render_error is None
    assert window.thumbnails.processed_key(uid0, 1, dpr) not in window.thumbnails.cache
    assert failed_processed_key not in window.thumbnails.cache
    assert failed_processed_key not in window.thumbnails.failed_keys
    assert window.thumbnails.source_key(uid0, dpr) in window.thumbnails.cache
    assert window.thumbnails.source_key(uid1, dpr) in window.thumbnails.cache
    assert tooltip_for_item(row1) == row1.display_name
    notice = window.notice_bar
    assert notice.level == "success"
    assert notice.message_label.text() == strings.STRINGS["restore.all_done"]
    assert _file_snapshot([pdf]) == before


def test_pdf_page_items_match_images_for_selection_zoom_reorder_remove_clear(
    qtbot, tmp_path, make_pdf, make_window
):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    pdf = make_pdf("doc.pdf", pages=[_RED, _BLUE], directory=src_dir, page_size=_PAGE_SIZE)
    image = _write_image(src_dir, "pic.png", size=(30, 20), color=(12, 34, 56))
    before = _snapshot_tree(src_dir)
    provider = FakeDialogProvider(files=[pdf, image])
    window = make_window(provider)
    _import_files(qtbot, window, provider, [pdf, image])
    _wait_thumbnails_idle(qtbot, window)

    model = window.image_model
    items = model.items()
    assert [item.display_name for item in items] == [
        "doc.pdf · 第 1 页",
        "doc.pdf · 第 2 页",
        "pic.png",
    ]
    assert [item.pdf_page for item in items] == [0, 1, None]
    assert [item.pdf_page_count for item in items] == [2, 2, None]
    assert all(item.render_status == "ready" for item in items)
    uid0, uid1, uid2 = items[0].uid, items[1].uid, items[2].uid
    dpr = _dpr(window)
    cache_keys = set(window.thumbnails.cache)
    assert cache_keys == {
        window.thumbnails.source_key(uid0, dpr),
        window.thumbnails.source_key(uid1, dpr),
        window.thumbnails.source_key(uid2, dpr),
    }

    window.grid.select_all()
    assert window.grid.selected_count() == 3
    assert window.status_bar.selected_label.text() == strings.get("status.selected", selected=3)
    window.grid.clear_selection()
    assert window.grid.selected_count() == 0
    assert window.status_bar.selected_label.text() == strings.get("status.selected", selected=0)

    old_width = window.grid.cell_width
    old_zoom_text = window.status_bar.zoom_label.text()
    assert old_width == theme.CELL_DEFAULT
    zoomed = window.grid.zoom_in()
    assert zoomed > old_width
    assert window.status_bar.zoom_label.text() == strings.get("status.zoom", width=zoomed)
    assert set(window.thumbnails.cache) == cache_keys
    assert not window.thumbnails.pending_keys
    assert window.grid.zoom_out() == old_width
    assert window.status_bar.zoom_label.text() == old_zoom_text
    assert set(window.thumbnails.cache) == cache_keys

    mime = model.mimeData([model.index(2, 0)])
    assert mime is not None
    assert model.dropMimeData(mime, Qt.DropAction.MoveAction, 0, 0, QModelIndex())
    reordered = model.items()
    assert [item.display_name for item in reordered] == [
        "pic.png",
        "doc.pdf · 第 1 页",
        "doc.pdf · 第 2 页",
    ]
    assert [item.pdf_page for item in reordered] == [None, 0, 1]
    assert [item.pdf_page_count for item in reordered] == [None, 2, 2]
    assert [item.uid for item in reordered] == [uid2, uid0, uid1]
    assert set(window.thumbnails.cache) == cache_keys

    _select_rows(window, 1)
    assert window.remove_selected() == 1
    _wait_thumbnails_idle(qtbot, window)
    remaining = model.items()
    assert [item.display_name for item in remaining] == [
        "pic.png",
        "doc.pdf · 第 2 页",
    ]
    assert [item.pdf_page for item in remaining] == [None, 1]
    assert [item.pdf_page_count for item in remaining] == [None, 2]
    assert set(window.thumbnails.cache) == {
        window.thumbnails.source_key(uid2, dpr),
        window.thumbnails.source_key(uid1, dpr),
    }
    notice = window.notice_bar
    assert notice.level == "info"
    assert notice.message_label.text() == strings.get("remove.done", n=1)
    assert window.status_bar.total_label.text() == strings.get("status.total", total=2)
    assert window.grid.item_count() == 2

    assert window.clear_list() == 2
    _wait_thumbnails_idle(qtbot, window)
    assert model.rowCount() == 0
    assert window.is_list_empty()
    assert window.grid.item_count() == 0
    assert not window.grid.empty_state.isHidden()
    assert window.status_bar.total_label.text() == strings.get("status.total", total=0)
    assert window.status_bar.selected_label.text() == strings.get("status.selected", selected=0)
    assert window.thumbnails.cache_count() == 0
    assert not window.thumbnails.pending_keys and not window.thumbnails.failed_keys
    notice = window.notice_bar
    assert notice.level == "info"
    assert notice.message_label.text() == strings.STRINGS["clear.done"]
    assert _snapshot_tree(src_dir) == before


def test_pdf_pages_never_modify_sources_and_session_exit_leaves_no_cache(
    qtbot, tmp_path, make_pdf, make_window
):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    out_export = tmp_path / "out_export"
    out_export.mkdir()
    out_merge = tmp_path / "out_merge"
    out_merge.mkdir()
    make_pdf("doc.pdf", pages=[_RED, _BLUE], directory=src_dir, page_size=_PAGE_SIZE)
    _write_image(src_dir, "pic.png", size=(40, 30), color=(30, 90, 150))
    before = _snapshot_tree(src_dir)
    provider = FakeDialogProvider(directory=src_dir, output_directory=out_export)
    window = make_window(provider)

    _import_directory(qtbot, window, provider, src_dir)
    _wait_thumbnails_idle(qtbot, window)
    items = window.image_model.items()
    assert [item.display_name for item in items] == [
        "doc.pdf · 第 1 页",
        "doc.pdf · 第 2 页",
        "pic.png",
    ]

    window._start_process(ProcessParams(grayscale=True))
    _wait_process_done(qtbot, window)
    assert all(item.status == ItemStatus.PROCESSED for item in items)

    window.actions["menu.convert.png"].trigger()
    _wait_export_done(qtbot, window)
    assert sorted(path.name for path in out_export.iterdir()) == [
        "doc.png",
        "doc_1.png",
        "pic.png",
    ]
    for name in ("doc.png", "doc_1.png"):
        with Image.open(out_export / name) as exported:
            red, green, blue = _pil_center_rgb(exported)
            assert red == green == blue

    provider.output_directory = out_merge
    window.actions["menu.convert.pdf_merge"].trigger()
    _wait_export_done(qtbot, window)
    merged = out_merge / "合并文档.pdf"
    assert merged.is_file()
    assert pdfimport.probe_pdf(merged) == 3

    assert _snapshot_tree(src_dir) == before
    assert sorted(path.name for path in src_dir.iterdir()) == ["doc.pdf", "pic.png"]

    window.close()
    assert window.thumbnails.shutdown(3000) is True
    assert window.thumbnails.cache_count() == 0
    assert not window.thumbnails.pending_keys and not window.thumbnails.failed_keys
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "out_export",
        "out_merge",
        "src",
    ]
    assert _snapshot_tree(src_dir) == before

    fresh = make_window(FakeDialogProvider())
    assert fresh.image_model.rowCount() == 0
    assert fresh.is_list_empty()
    assert not fresh.grid.empty_state.isHidden()
    assert fresh.thumbnails.cache_count() == 0
    assert not fresh.thumbnails.pending_keys and not fresh.thumbnails.failed_keys
    assert fresh.status_bar.total_label.text() == strings.get("status.total", total=0)


def test_pdf_strings_cli_boundary_and_image_item_defaults(qtbot, tmp_path, make_pdf):
    pdf = make_pdf("doc.pdf", pages=[_RED, _BLUE], page_size=_PAGE_SIZE)
    image = _write_image(tmp_path, "pic.png", size=(20, 16), color=(1, 2, 3))

    assert ".pdf" not in batch.SUPPORTED_EXTENSIONS
    assert strings.STRINGS["toolbar.import"] == "导入图片"
    assert strings.STRINGS["grid.name.pdf_page"] == "{name} · 第 {page} 页"
    assert strings.STRINGS["grid.tooltip.render_failed"] == "栅格化失败:{reason}"
    assert strings.get("grid.name.pdf_page", name="doc.pdf", page=1) == "doc.pdf · 第 1 页"
    assert strings.get("grid.tooltip.render_failed", reason="boom") == "栅格化失败:boom"

    filter_text = strings.STRINGS["dialog.file.filter"]
    assert filter_text == _FILTER_TEXT
    assert "*.pdf" in filter_text
    pattern_part = filter_text.split(";;", 1)[0]
    assert pattern_part.startswith("图片文件 (") and pattern_part.endswith(")")
    tokens = pattern_part[pattern_part.index("(") + 1 : -1].split()
    assert tokens == [
        "*.bmp",
        "*.png",
        "*.jpg",
        "*.jpeg",
        "*.webp",
        "*.tif",
        "*.tiff",
        "*.gif",
        "*.heic",
        "*.heif",
        "*.svg",
        "*.pdf",
    ]

    default_candidates = guiops.inspect_import_paths([pdf])
    assert len(default_candidates) == 1
    skipped = default_candidates[0]
    assert skipped.status == "skipped"
    assert skipped.reason == "unsupported format: .pdf"
    assert skipped.pdf_page is None and skipped.pdf_page_count is None
    expanded = guiops.inspect_import_paths([pdf], include_pdf=True)
    assert [
        (candidate.status, candidate.pdf_page, candidate.pdf_page_count) for candidate in expanded
    ] == [("ok", 0, 2), ("ok", 1, 2)]
    assert converter.ConvertOptions().pdf_page is None

    default_item = ImageItem(uid="u", source_path=pdf, source_key="k", display_name="doc.pdf")
    assert default_item.pdf_page is None and default_item.pdf_page_count is None
    assert default_item.render_status == "ready" and default_item.render_error is None
    assert tooltip_for_item(default_item) == "doc.pdf"

    delegate = ThumbnailDelegate()
    image_item = ImageItem(
        uid="img", source_path=image, source_key="img-key", display_name="pic.png"
    )
    pending = ImageItem(
        uid="page",
        source_path=pdf,
        source_key="page-key",
        display_name="doc.pdf · 第 1 页",
        pdf_page=0,
        pdf_page_count=2,
        render_status="pending",
    )
    loading = replace(pending, render_status="loading")
    for item in (pending, loading):
        assert delegate.badge_text(item) == strings.STRINGS["grid.badge.original"]
        assert delegate.badge_text(item) == delegate.badge_text(image_item)
        assert delegate.badge_colors(item) == delegate.badge_colors(image_item)
        assert tooltip_for_item(item) == "doc.pdf · 第 1 页"
        assert delegate.tooltip_for(item) == "doc.pdf · 第 1 页"

    failed_render = replace(pending, render_status="failed", render_error="boom")
    assert delegate.badge_text(failed_render) == strings.STRINGS["grid.badge.original"]
    expected_render_tooltip = "doc.pdf · 第 1 页\n栅格化失败:boom"
    assert tooltip_for_item(failed_render) == expected_render_tooltip
    assert delegate.tooltip_for(failed_render) == expected_render_tooltip

    failed_both = replace(failed_render, status=ItemStatus.FAILED, error="proc")
    expected_both_tooltip = "doc.pdf · 第 1 页\n处理失败:proc\n栅格化失败:boom"
    assert tooltip_for_item(failed_both) == expected_both_tooltip
    assert delegate.tooltip_for(failed_both) == expected_both_tooltip
