"""T-GUI-03 tests: grid view, delegate, multi-select and thumbnail pipeline.

All tests run offscreen through pytest-qt; waits use ``qtbot.waitSignal`` /
``qtbot.waitUntil`` only (no real display, no ``time.sleep``).
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt
from PySide6.QtGui import QHelpEvent, QImage, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QGraphicsView,
    QLineEdit,
    QListView,
    QStyle,
    QStyleOptionViewItem,
    QToolTip,
)

from imgconv.core import converter
from imgconv.gui import strings, theme
from imgconv.gui.grid_view import GridListView, GridView, ThumbnailDelegate
from imgconv.gui.main_window import MainWindow
from imgconv.gui.models import ImageItem, ImageListModel, ItemStatus, ProcessParams
from imgconv.gui.thumbnails import ThumbnailManager, dpr_bucket
from imgconv.gui.workers import THUMB_POOL_MAX_THREADS

# --- helpers -----------------------------------------------------------------


def _write_image(
    directory: Path,
    name: str,
    size: tuple[int, int] = (40, 30),
    mode: str = "RGB",
    color: object = (12, 34, 56),
) -> Path:
    path = directory / name
    Image.new(mode, size, color).save(path)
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


def _append_png_items(
    window: MainWindow,
    tmp_path: Path,
    count: int,
    *,
    prefix: str = "img",
) -> list[ImageItem]:
    items = []
    for index in range(count):
        path = _write_image(tmp_path, f"{prefix}{index}.png")
        items.append(_item(f"u{index}", path, display_name=f"{prefix}{index}.png"))
    window.image_model.append_items(items)
    return items


@pytest.fixture
def window(qtbot):
    win = MainWindow()
    qtbot.addWidget(win)
    win.resize(1000, 700)
    win.show()
    qtbot.waitUntil(win.isVisible, timeout=3000)
    yield win
    win.thumbnails.shutdown(3000)


def _cell_center(view: QListView, row: int):
    model = view.model()
    index = model.index(row, 0)
    view.scrollTo(index)
    return view.visualRect(index).center()


def _click_row(qtbot, view: QListView, row: int, modifier=Qt.KeyboardModifier.NoModifier):
    pos = _cell_center(view, row)
    qtbot.mouseClick(
        view.viewport(),
        Qt.MouseButton.LeftButton,
        stateKey=modifier,
        pos=pos,
    )


def _render_delegate(
    delegate: ThumbnailDelegate,
    index,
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


# --- view type / configuration ----------------------------------------------


def test_grid_view_is_configured_qlistview_without_item_widgets(qtbot):
    grid = GridView()
    qtbot.addWidget(grid)
    grid.resize(800, 600)
    grid.show()
    qtbot.waitUntil(grid.isVisible, timeout=3000)
    view = grid.view
    assert isinstance(grid.list_view, GridListView)
    assert isinstance(view, QListView)
    assert not grid.findChildren(QGraphicsView)
    assert view.viewMode() == QListView.ViewMode.IconMode
    assert view.uniformItemSizes() is True
    assert view.resizeMode() == QListView.ResizeMode.Adjust
    assert view.movement() == QListView.Movement.Static
    assert view.selectionMode() == QAbstractItemView.SelectionMode.ExtendedSelection
    assert view.itemDelegate() is grid.delegate
    assert isinstance(grid.delegate, ThumbnailDelegate)

    model = ImageListModel()
    grid.set_model(model)
    model.append_items([_item("u0", Path("a.png")), _item("u1", Path("b.png"))])
    for row in range(2):
        index = model.index(row, 0)
        assert view.indexWidget(index) is None
    grid.thumbnails.shutdown(1000)


def test_grid_empty_state_strings_and_count_toggle(qtbot):
    grid = GridView()
    qtbot.addWidget(grid)
    grid.resize(640, 480)
    grid.show()
    qtbot.waitUntil(grid.isVisible, timeout=3000)
    assert grid.empty_title_label.text() == strings.STRINGS["grid.empty.title"]
    assert grid.empty_title_label.text() == "列表为空"
    assert grid.empty_hint_label.text() == strings.STRINGS["grid.empty.hint"]
    assert grid.empty_hint_label.text() == "点击左上角『导入图片』开始整理扫描件"
    assert not grid.empty_state.isHidden()
    assert grid.view.isHidden()

    grid.set_items_count(2)
    assert grid.empty_state.isHidden()
    assert not grid.view.isHidden()
    grid.set_items_count(0)
    assert not grid.empty_state.isHidden()
    assert grid.view.isHidden()
    grid.thumbnails.shutdown(1000)


# --- responsive layout -------------------------------------------------------


@pytest.mark.parametrize(
    ("width", "expected_columns"),
    [(1000, 5), (800, 4), (560, 2), (400, 2), (250, 1)],
)
def test_responsive_columns_follow_viewport_formula(qtbot, width, expected_columns):
    grid = GridView()
    qtbot.addWidget(grid)
    grid.resize(width, 600)
    grid.show()
    qtbot.waitUntil(lambda: grid.view.width() == grid.width(), timeout=3000)
    cell_w = grid.cell_width
    assert grid.cell_width == theme.CELL_DEFAULT == 160
    assert grid.cell_height == cell_w + theme.CELL_TEXT_BAND == 196
    assert grid.grid_size == QSize(cell_w + 16, cell_w + 36 + 16)
    expected = max(1, (grid.width() - theme.GRID_PADDING * 2) // (cell_w + theme.CELL_GAP))
    assert expected == expected_columns
    assert grid.columns == expected_columns
    assert grid.column_count() == expected_columns
    assert grid.view.gridSize() == grid.grid_size
    grid.thumbnails.shutdown(1000)


def test_resize_and_cell_width_clamp_relayout_grid(qtbot):
    grid = GridView()
    qtbot.addWidget(grid)
    grid.resize(1000, 600)
    grid.show()
    qtbot.waitUntil(lambda: grid.view.width() == 1000, timeout=3000)
    assert grid.columns == 5
    grid.resize(600, 600)
    qtbot.waitUntil(lambda: grid.view.width() == 600, timeout=3000)
    assert grid.columns == 3
    assert grid.view.gridSize() == QSize(176, 212)

    grid.set_cell_width(10)
    assert grid.cell_width == theme.CELL_MIN == 80
    assert grid.cell_height == 116
    assert grid.grid_size == QSize(96, 132)
    assert grid.view.gridSize() == QSize(96, 132)
    grid.set_cell_width(9999)
    assert grid.cell_width == theme.CELL_MAX == 400
    assert grid.grid_size == QSize(416, 452)
    assert grid.view.gridSize() == QSize(416, 452)
    grid.set_cell_width(200)
    assert grid.cell_width == 200
    assert grid.cell_height == 236
    assert grid.grid_size == QSize(216, 252)
    assert grid.view.gridSize() == QSize(216, 252)
    expected = max(1, (600 - 40) // (200 + 16))
    assert grid.columns == expected
    grid.thumbnails.shutdown(1000)


# --- delegate / model --------------------------------------------------------


def test_delegate_badge_mapping_tooltips_index_and_elision(qtbot, tmp_path):
    path = _write_image(tmp_path, "very_long_file_name_for_elision_test.png")
    long_name = "a_really_long_filename_" * 8 + ".png"
    items = [
        _item("u0", path, display_name="original.png", status=ItemStatus.ORIGINAL),
        _item(
            "u1",
            path,
            display_name="processed.png",
            status=ItemStatus.PROCESSED,
            params=ProcessParams(grayscale=True),
            state_rev=1,
        ),
        _item(
            "u2",
            path,
            display_name="degraded.png",
            status=ItemStatus.DEGRADED,
            degraded_steps=["deskew", "trim"],
        ),
        _item(
            "u3",
            path,
            display_name="failed.png",
            status=ItemStatus.FAILED,
            error="decode failed",
        ),
        _item("u4", path, display_name=long_name),
    ]
    model = ImageListModel()
    model.append_items(items)
    manager = ThumbnailManager()
    delegate = ThumbnailDelegate(manager)
    try:
        assert delegate.badge_text(items[0]) == "原图"
        assert delegate.badge_text(items[1]) == "已处理"
        assert delegate.badge_text(items[2]) == "已降级"
        assert delegate.badge_text(items[3]) == "失败"
        assert delegate.badge_colors(items[0]) == (
            theme.BADGE_ORIGINAL_TEXT,
            theme.BADGE_ORIGINAL_BG,
        )
        assert delegate.badge_colors(items[1]) == (
            theme.BADGE_PROCESSED_TEXT,
            theme.BADGE_PROCESSED_BG,
        )
        assert delegate.badge_colors(items[2]) == (
            theme.BADGE_DEGRADED_TEXT,
            theme.BADGE_DEGRADED_BG,
        )
        assert delegate.badge_colors(items[3]) == (
            theme.BADGE_FAILED_TEXT,
            theme.BADGE_FAILED_BG,
        )
        assert delegate.index_text(0) == "#1"
        assert delegate.index_text(41) == "#42"

        degraded_tip = delegate.tooltip_for(items[2])
        assert "degraded.png" in degraded_tip
        assert strings.get("grid.tooltip.degraded", steps="deskew, trim") in degraded_tip
        failed_tip = delegate.tooltip_for(items[3])
        assert "failed.png" in failed_tip
        assert strings.get("grid.tooltip.failed", reason="decode failed") in failed_tip
        assert delegate.tooltip_for(items[0]) == "original.png"
        assert model.data(model.index(0, 0), Qt.ItemDataRole.ToolTipRole) == "original.png"

        elided = delegate.elided_filename(long_name)
        assert elided != long_name
        assert "\u2026" in elided

        # Transient running state overrides the badge without touching ItemStatus.
        delegate.set_running("u0")
        assert delegate.badge_text(items[0]) == strings.STRINGS["grid.badge.running"]
        assert delegate.badge_text(items[0]) == "处理中"
        assert delegate.badge_colors(items[0]) == (
            theme.BADGE_RUNNING_TEXT,
            theme.BADGE_RUNNING_BG,
        )
        assert "处理中" in delegate.tooltip_for(items[0])
        assert delegate.badge_info(items[0])[3] is True
        assert items[0].status is ItemStatus.ORIGINAL
        delegate.set_running("u0", False)
        assert delegate.badge_text(items[0]) == "原图"
        delegate.set_running_uids(["u2", "u3"])
        assert delegate.running_uids == {"u2", "u3"}
        delegate.clear_running()
        assert delegate.running_uids == set()
    finally:
        manager.shutdown(1000)


def test_delegate_paint_all_states_offscreen_without_decoding(qtbot, tmp_path, monkeypatch):
    path = _write_image(tmp_path, "paint.png")
    items = [
        _item("u0", path, status=ItemStatus.ORIGINAL),
        _item(
            "u1",
            path,
            status=ItemStatus.PROCESSED,
            params=ProcessParams(contrast=10),
            state_rev=1,
        ),
        _item(
            "u2",
            path,
            status=ItemStatus.DEGRADED,
            degraded_steps=["orient"],
        ),
        _item("u3", path, status=ItemStatus.FAILED, error="bad"),
    ]
    model = ImageListModel()
    model.append_items(items)
    manager = ThumbnailManager()
    delegate = ThumbnailDelegate(manager)
    delegate.set_cell_size(theme.CELL_DEFAULT, theme.CELL_DEFAULT + theme.CELL_TEXT_BAND)

    def _forbid_decode(*_args, **_kwargs):
        raise AssertionError("delegate paint must never decode images")

    monkeypatch.setattr(converter, "decode_image", _forbid_decode)
    monkeypatch.setattr(converter, "prepare_page", _forbid_decode)
    try:
        for row in range(model.rowCount()):
            index = model.index(row, 0)
            assert not _render_delegate(delegate, index, row=row).isNull()
            assert not _render_delegate(delegate, index, row=row, selected=True).isNull()
            assert not _render_delegate(delegate, index, row=row, hovered=True).isNull()
            assert not _render_delegate(delegate, index, row=row, selected=True, dpr=2.0).isNull()
        delegate.set_running("u0")
        assert not _render_delegate(delegate, model.index(0, 0), row=0, selected=True).isNull()
        assert manager.pending_count() == 0
        assert manager.cache_count() == 0
    finally:
        delegate.clear_running()
        manager.shutdown(1000)


# --- multi-selection / target_uids / status bar -----------------------------


def test_multi_select_clicks_ctrl_shift_select_all_blank_and_target_uids(qtbot, window, tmp_path):
    assert window.target_uids() == []
    assert window.grid.selected_count() == 0
    items = _append_png_items(window, tmp_path, 6)
    view = window.grid.view
    qtbot.waitUntil(lambda: window.grid.item_count() == 6, timeout=3000)
    assert window.grid.empty_state.isHidden()
    assert window.grid.view.isVisible()
    assert window.status_bar.total_label.text() == strings.get("status.total", total=6)
    assert window.status_bar.total_label.text() == "共 6 张"
    assert window.status_bar.selected_label.text() == "选中 0"
    all_uids = [item.uid for item in items]
    assert window.target_uids() == all_uids

    _click_row(qtbot, view, 0)
    qtbot.waitUntil(lambda: window.grid.selected_count() == 1, timeout=2000)
    assert window.grid.selected_uids() == [items[0].uid]
    assert window.status_bar.selected_label.text() == "选中 1"
    assert window.target_uids() == [items[0].uid]

    _click_row(qtbot, view, 2, modifier=Qt.KeyboardModifier.ControlModifier)
    qtbot.waitUntil(lambda: window.grid.selected_count() == 2, timeout=2000)
    assert window.grid.selected_uids() == [items[0].uid, items[2].uid]
    assert window.target_uids() == [items[0].uid, items[2].uid]

    _click_row(qtbot, view, 0, modifier=Qt.KeyboardModifier.ControlModifier)
    qtbot.waitUntil(lambda: window.grid.selected_count() == 1, timeout=2000)
    assert window.grid.selected_uids() == [items[2].uid]

    # Shift+click selects the anchored range and reports in model order.
    _click_row(qtbot, view, 1)
    qtbot.waitUntil(lambda: window.grid.selected_uids() == [items[1].uid], timeout=2000)
    _click_row(qtbot, view, 3, modifier=Qt.KeyboardModifier.ShiftModifier)
    qtbot.waitUntil(lambda: window.grid.selected_count() == 3, timeout=2000)
    assert window.grid.selected_uids() == [items[1].uid, items[2].uid, items[3].uid]
    assert window.target_uids() == [items[1].uid, items[2].uid, items[3].uid]
    assert window.status_bar.selected_label.text() == "选中 3"

    # Clicking blank viewport area clears the selection.
    viewport = view.viewport()
    blank = QPoint(viewport.width() - 5, viewport.height() - 5)
    assert not view.indexAt(blank).isValid()
    qtbot.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=blank)
    qtbot.waitUntil(lambda: window.grid.selected_count() == 0, timeout=2000)
    assert window.status_bar.selected_label.text() == "选中 0"
    assert window.target_uids() == all_uids

    # Ctrl+A only selects while the grid has focus.
    view.setFocus()
    qtbot.waitUntil(view.hasFocus, timeout=2000)
    qtbot.keyClick(view, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    qtbot.waitUntil(lambda: window.grid.selected_count() == 6, timeout=2000)
    assert window.grid.selected_uids() == all_uids
    assert window.status_bar.selected_label.text() == "选中 6"

    window.grid.clear_selection()
    qtbot.waitUntil(lambda: window.grid.selected_count() == 0, timeout=2000)
    edit = QLineEdit(window)
    edit.setText("focus text")
    edit.show()
    edit.setFocus()
    qtbot.waitUntil(edit.hasFocus, timeout=2000)
    qtbot.keyClick(edit, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    assert edit.selectedText() == "focus text"
    assert window.grid.selected_count() == 0
    assert window.status_bar.selected_label.text() == "选中 0"
    edit.close()


def test_append_preserves_selection_and_status_bar_sync(qtbot, window, tmp_path):
    items = _append_png_items(window, tmp_path, 4)
    view = window.grid.view
    qtbot.waitUntil(lambda: window.grid.item_count() == 4, timeout=3000)
    _click_row(qtbot, view, 2)
    qtbot.waitUntil(lambda: window.grid.selected_uids() == [items[2].uid], timeout=2000)
    assert window.status_bar.selected_label.text() == "选中 1"

    new_path = _write_image(tmp_path, "appended.png")
    new_item = _item("u-new", new_path, display_name="appended.png")
    window.image_model.append_items([new_item])
    qtbot.waitUntil(lambda: window.grid.item_count() == 5, timeout=2000)
    assert window.grid.selected_uids() == [items[2].uid]
    assert window.grid.selected_count() == 1
    assert window.status_bar.total_label.text() == "共 5 张"
    assert window.status_bar.selected_label.text() == "选中 1"
    assert window.target_uids() == [items[2].uid]
    assert new_item.uid not in window.grid.selected_uids()


def test_transient_running_state_driver(qtbot, window, tmp_path):
    items = _append_png_items(window, tmp_path, 2)
    qtbot.waitUntil(lambda: window.grid.item_count() == 2, timeout=3000)
    delegate = window.grid.delegate
    assert delegate.badge_text(items[0]) == "原图"
    window.set_item_running(items[0].uid)
    assert delegate.badge_text(items[0]) == "处理中"
    assert "处理中" in delegate.tooltip_for(items[0])
    assert window.grid.running_uids == {items[0].uid}
    assert items[0].status is ItemStatus.ORIGINAL
    window.set_running_uids({items[0].uid, items[1].uid})
    assert delegate.badge_text(items[1]) == "处理中"
    window.clear_running()
    assert delegate.badge_text(items[0]) == "原图"
    assert delegate.badge_text(items[1]) == "原图"


# --- thumbnail pipeline: background thread, dedup, concurrency, LRU ----------


def _request_and_wait(qtbot, manager: ThumbnailManager, item, dpr: float = 1.0):
    key = manager.key_for(item, dpr)
    manager.request(item, dpr=dpr)
    qtbot.waitUntil(lambda: key in manager.cache or key in manager.failed_keys, timeout=5000)
    assert key in manager.cache, f"thumbnail failed for {key}: {manager.failed_keys}"
    return key


def test_thumbnail_tasks_run_in_background_and_dedup(qtbot, tmp_path, monkeypatch):
    path = _write_image(tmp_path, "bg.png", (80, 60))
    main_ident = threading.get_ident()
    decode_threads: list[int] = []
    prepare_threads: list[int] = []
    original_decode = converter.decode_image
    original_prepare = converter.prepare_page

    def decode_spy(src, opts):
        decode_threads.append(threading.get_ident())
        return original_decode(src, opts)

    def prepare_spy(src, opts):
        prepare_threads.append(threading.get_ident())
        return original_prepare(src, opts)

    monkeypatch.setattr(converter, "decode_image", decode_spy)
    monkeypatch.setattr(converter, "prepare_page", prepare_spy)
    manager = ThumbnailManager(max_threads=2)
    try:
        source = _item("u-src", path)
        processed = _item(
            "u-proc",
            path,
            status=ItemStatus.PROCESSED,
            params=ProcessParams(grayscale=True),
            state_rev=1,
        )
        manager.request(source)
        manager.request(source)  # deduplicated in-flight request
        manager.request(processed)
        manager.request(processed)
        qtbot.waitUntil(lambda: manager.cache_count() == 2, timeout=5000)
        # Source dedup -> one decode; processed dedup -> one prepare_page
        # (prepare_page itself calls decode_image internally, also off-thread).
        assert len(prepare_threads) == 1
        assert 1 <= len(decode_threads) <= 2
        assert all(ident != main_ident for ident in decode_threads)
        assert all(ident != main_ident for ident in prepare_threads)
        assert manager.source_key("u-src") in manager.cache
        assert manager.processed_key("u-proc", 1) in manager.cache
        # Cache hit returns the pixmap and never enqueues another decode.
        calls_before = (len(decode_threads), len(prepare_threads))
        assert manager.request(source) is not None
        assert manager.request(processed) is not None
        assert (len(decode_threads), len(prepare_threads)) == calls_before
    finally:
        manager.shutdown(2000)


def test_thumbnail_pool_concurrency_bounded_to_two(qtbot, tmp_path, monkeypatch):
    path = _write_image(tmp_path, "concurrent.png", (24, 24))
    release = threading.Event()
    lock = threading.Lock()
    state = {"active": 0, "max": 0, "calls": 0}
    original_decode = converter.decode_image

    def blocking_decode(src, opts):
        with lock:
            state["active"] += 1
            state["calls"] += 1
            state["max"] = max(state["max"], state["active"])
        try:
            release.wait(timeout=5.0)
            return original_decode(src, opts)
        finally:
            with lock:
                state["active"] -= 1

    monkeypatch.setattr(converter, "decode_image", blocking_decode)
    manager = ThumbnailManager(max_threads=2)
    items = [_item(f"u{i}", path) for i in range(4)]
    try:
        for item in items:
            manager.request(item)
        qtbot.waitUntil(lambda: state["active"] == 2, timeout=3000)
        assert THUMB_POOL_MAX_THREADS == 2
        assert manager.thumb_pool.maxThreadCount() == 2
        assert state["max"] <= 2
        release.set()
        qtbot.waitUntil(
            lambda: manager.pending_count() == 0 and manager.cache_count() == 4,
            timeout=5000,
        )
        assert state["max"] == 2
        assert state["calls"] == 4
    finally:
        release.set()
        manager.shutdown(3000)


def test_lru_item_limit_eviction_and_hit_refresh(qtbot, tmp_path):
    path = _write_image(tmp_path, "lru.png", (16, 16))
    manager = ThumbnailManager(max_items=2)
    items = [_item(f"u{i}", path) for i in range(3)]
    try:
        key0 = _request_and_wait(qtbot, manager, items[0])
        key1 = _request_and_wait(qtbot, manager, items[1])
        assert manager.cache_size == 2
        # Touch key0 so key1 becomes least-recently-used.
        assert manager.get(items[0]) is not None
        key2 = _request_and_wait(qtbot, manager, items[2])
        assert manager.cache_size == 2
        assert key0 in manager.cache
        assert key1 not in manager.cache
        assert key2 in manager.cache
        assert list(manager.cache.keys())[0] == key0
        assert list(manager.cache.keys())[1] == key2
        # A cache hit returns immediately and moves the key to the MRU end.
        cached = manager.request(items[0])
        assert cached is not None
        assert list(manager.cache.keys())[-1] == key0
    finally:
        manager.shutdown(2000)


def test_lru_byte_limit_eviction(qtbot, tmp_path):
    path = _write_image(tmp_path, "bytes.png", (16, 16))
    # 16x16 thumbnail at dpr 1.0 -> 16*16*4 = 1024 estimated bytes.
    manager = ThumbnailManager(max_items=100, max_bytes=1536)
    items = [_item(f"u{i}", path) for i in range(2)]
    try:
        key0 = _request_and_wait(qtbot, manager, items[0])
        first = manager.get(items[0])
        assert first is not None
        assert ThumbnailManager.estimate_bytes(first) == 1024
        assert manager.cache_bytes == 1024
        key1 = _request_and_wait(qtbot, manager, items[1])
        assert manager.cache_size == 1
        assert key0 not in manager.cache
        assert key1 in manager.cache
        assert manager.cache_bytes <= manager.max_bytes == 1536
    finally:
        manager.shutdown(2000)


def test_source_processed_dual_keys_state_rev_invalidation_and_restore(qtbot, tmp_path):
    path = _write_image(tmp_path, "state.png", (20, 20))
    manager = ThumbnailManager()
    item = _item("u-state", path)
    try:
        source_key = _request_and_wait(qtbot, manager, item)
        assert source_key == ("u-state", "source", 1.0)
        item.params = ProcessParams(grayscale=True)
        item.status = ItemStatus.PROCESSED
        item.state_rev = 1
        key1 = _request_and_wait(qtbot, manager, item)
        assert key1 == ("u-state", 1, 1.0)
        assert source_key in manager.cache
        assert key1 in manager.cache
        assert manager.cache_size == 2

        item.params = ProcessParams(contrast=20)
        item.state_rev = 2
        key2 = _request_and_wait(qtbot, manager, item)
        assert key2 == ("u-state", 2, 1.0)
        assert key1 not in manager.cache
        assert source_key in manager.cache
        assert key2 in manager.cache

        # Restoring the original view hits the retained source key instantly.
        item.params = None
        item.status = ItemStatus.ORIGINAL
        restored = manager.request(item)
        assert restored is not None
        assert source_key in manager.cache
        assert key2 not in manager.cache
        assert manager.pending_count() == 0
    finally:
        manager.shutdown(2000)


# --- thumbnail content: transparency, scale, DPR, bounded cache, failures ----


def test_thumbnail_transparency_white_background_and_long_edge(qtbot, tmp_path):
    alpha_path = tmp_path / "alpha.png"
    image = Image.new("RGBA", (800, 400), (0, 0, 0, 0))
    image.paste((255, 0, 0, 255), (0, 0, 400, 400))
    image.save(alpha_path)
    manager = ThumbnailManager()
    try:
        item = _item("u-alpha", alpha_path)
        manager.request(item, dpr=1.0)
        key = manager.source_key("u-alpha", 1.0)
        qtbot.waitUntil(lambda: key in manager.cache or key in manager.failed_keys, timeout=5000)
        assert key in manager.cache
        pixmap = manager.get(item)
        assert pixmap is not None
        assert (pixmap.width(), pixmap.height()) == (400, 200)
        assert max(pixmap.width(), pixmap.height()) <= 400
        rendered = pixmap.toImage()
        left = rendered.pixelColor(50, 100)
        right = rendered.pixelColor(350, 100)
        assert (left.red(), left.green(), left.blue()) == (255, 0, 0)
        assert (right.red(), right.green(), right.blue()) == (255, 255, 255)

        tall_path = _write_image(tmp_path, "tall.png", (300, 600), color=(1, 2, 3))
        tall = _item("u-tall", tall_path)
        _request_and_wait(qtbot, manager, tall)
        tall_pm = manager.get(tall)
        assert tall_pm is not None
        assert (tall_pm.width(), tall_pm.height()) == (200, 400)
        assert max(tall_pm.width(), tall_pm.height()) == 400

        small_path = _write_image(tmp_path, "small.png", (50, 25), color=(9, 9, 9))
        small = _item("u-small", small_path)
        _request_and_wait(qtbot, manager, small)
        small_pm = manager.get(small)
        assert small_pm is not None
        assert (small_pm.width(), small_pm.height()) == (50, 25)
    finally:
        manager.shutdown(2000)


def test_thumbnail_dpr_bucket_and_high_dpi_physical_size(qtbot, tmp_path):
    path = _write_image(tmp_path, "huge.png", (1600, 800))
    assert dpr_bucket(1.0) == 1.0
    assert dpr_bucket(1.1) == 1.0
    assert dpr_bucket(1.26) == 1.25
    assert dpr_bucket(2.0) == 2.0
    assert ThumbnailManager.source_key("u", 2.0) == ("u", "source", 2.0)
    assert ThumbnailManager.processed_key("u", 3, 2.0) == ("u", 3, 2.0)
    manager = ThumbnailManager()
    item = _item("u-dpr", path)
    try:
        key = manager.key_for(item, 2.0)
        assert key == ("u-dpr", "source", 2.0)
        manager.request(item, dpr=2.0)
        qtbot.waitUntil(lambda: key in manager.cache, timeout=5000)
        pixmap = manager.get(item, dpr=2.0)
        assert pixmap is not None
        assert (pixmap.width(), pixmap.height()) == (800, 400)
        assert pixmap.devicePixelRatio() == 2.0
        logical_long_edge = max(pixmap.width(), pixmap.height()) / pixmap.devicePixelRatio()
        assert logical_long_edge == 400
    finally:
        manager.shutdown(2000)


def test_hundred_items_bounded_cache_no_full_resolution(qtbot, tmp_path):
    path = _write_image(tmp_path, "fullres.png", (1200, 800))
    manager = ThumbnailManager(max_items=8)
    items = [_item(f"u{index:03d}", path) for index in range(100)]
    try:
        for item in items:
            manager.request(item)
        qtbot.waitUntil(
            lambda: manager.pending_count() == 0 and manager.cache_count() == 8,
            timeout=15000,
        )
        assert manager.cache_size <= 8
        assert manager.cache_bytes <= manager.max_bytes
        for pixmap in manager.cache.values():
            assert max(pixmap.width(), pixmap.height()) <= 400
            assert max(pixmap.width(), pixmap.height()) / pixmap.devicePixelRatio() <= 400
        # Lookups never trigger decoding or retain full-resolution images.
        missing = _item("u-missing", tmp_path / "missing.png")
        pending_before = manager.pending_count()
        assert manager.lookup(missing) is None
        assert manager.pending_count() == pending_before
    finally:
        manager.shutdown(3000)


def test_thumbnail_failure_keeps_placeholder_and_does_not_crash(qtbot, tmp_path):
    bad_path = tmp_path / "corrupt.png"
    bad_path.write_bytes(b"this is not an image")
    manager = ThumbnailManager()
    item = _item("u-bad", bad_path)
    try:
        with qtbot.waitSignal(manager.thumbnail_failed, timeout=5000) as blocker:
            manager.request(item)
        uid, state_rev, message = blocker.args
        assert uid == "u-bad"
        assert state_rev == 0
        assert message
        assert manager.cache_count() == 0
        assert manager.is_failed(item)
        assert manager.request(item) is None
        assert manager.pending_count() == 0

        model = ImageListModel()
        model.append_items([item])
        delegate = ThumbnailDelegate(manager)
        assert not _render_delegate(delegate, model.index(0, 0), row=0).isNull()

        with qtbot.waitSignal(manager.thumbnail_failed, timeout=5000):
            manager.request(item, force=True)
        assert manager.cache_count() == 0
    finally:
        manager.shutdown(2000)


def test_clear_uid_removes_cache_and_dedup_records(qtbot, tmp_path, monkeypatch):
    path = _write_image(tmp_path, "clear.png", (16, 16))
    manager = ThumbnailManager()
    try:
        item = _item("u-clear", path)
        key = _request_and_wait(qtbot, manager, item)
        assert key in manager.cache
        assert manager.clear_uid("u-clear") >= 1
        assert key not in manager.cache
        assert manager.cache_count() == 0
        assert manager.pending_count() == 0

        release = threading.Event()
        original_decode = converter.decode_image

        def slow_decode(src, opts):
            release.wait(timeout=5.0)
            return original_decode(src, opts)

        monkeypatch.setattr(converter, "decode_image", slow_decode)
        pending_item = _item("u-pending", path)
        manager.request(pending_item)
        assert manager.is_pending(pending_item)
        manager.clear_uid("u-pending")
        assert not manager.is_pending(pending_item)
        release.set()
        qtbot.waitUntil(lambda: manager.thumb_pool.activeThreadCount() == 0, timeout=3000)
        qtbot.waitUntil(lambda: manager.pending_count() == 0, timeout=2000)
        assert manager.cache_count() == 0
    finally:
        release_event = locals().get("release")
        if release_event is not None:
            release_event.set()
        manager.shutdown(2000)


# --- integration -------------------------------------------------------------


def test_window_integration_thumbnails_ready_grid_displays_and_selection(qtbot, window, tmp_path):
    assert window.is_list_empty()
    assert not window.grid.empty_state.isHidden()
    items = _append_png_items(window, tmp_path, 6)
    view = window.grid.view
    qtbot.waitUntil(lambda: window.grid.item_count() == 6, timeout=3000)
    assert not window.is_list_empty()
    assert window.grid.empty_state.isHidden()
    assert view.isVisible()
    assert window.status_bar.total_label.text() == "共 6 张"

    dpr = window.grid.delegate.dpr
    keys = [window.thumbnails.source_key(item.uid, dpr) for item in items]
    qtbot.waitUntil(lambda: all(key in window.thumbnails.cache for key in keys), timeout=10000)
    assert window.thumbnails.cache_count() == 6
    assert window.thumbnails.pending_count() == 0
    assert window.thumbnails.cache_bytes <= window.thumbnails.max_bytes

    for row, item in enumerate(items):
        pixmap = window.thumbnails.lookup(item, dpr=dpr)
        assert pixmap is not None
        assert max(pixmap.width(), pixmap.height()) <= 400 * max(1.0, dpr)
        index = window.image_model.index(row, 0)
        assert view.indexWidget(index) is None
        assert not _render_delegate(window.grid.delegate, index, row=row).isNull()

    _click_row(qtbot, view, 1, modifier=Qt.KeyboardModifier.ControlModifier)
    _click_row(qtbot, view, 2, modifier=Qt.KeyboardModifier.ControlModifier)
    qtbot.waitUntil(lambda: window.grid.selected_count() == 2, timeout=2000)
    assert window.target_uids() == [items[1].uid, items[2].uid]
    assert window.status_bar.selected_label.text() == "选中 2"


def test_hover_state_and_tooltip_help_event(qtbot, window, tmp_path):
    items = _append_png_items(window, tmp_path, 2)
    view = window.grid.view
    qtbot.waitUntil(lambda: window.grid.item_count() == 2, timeout=3000)
    pos = _cell_center(view, 0)
    qtbot.mouseMove(view.viewport(), pos)
    qtbot.waitUntil(lambda: window.grid.delegate.hovered_row == 0, timeout=2000)
    assert view.hovered_row == 0
    assert not _render_delegate(
        window.grid.delegate,
        window.image_model.index(0, 0),
        row=0,
        hovered=True,
    ).isNull()
    blank = QPoint(view.viewport().width() - 5, view.viewport().height() - 5)
    qtbot.mouseMove(view.viewport(), blank)
    qtbot.waitUntil(lambda: window.grid.delegate.hovered_row == -1, timeout=2000)

    delegate = window.grid.delegate
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 176, 212)
    event = QHelpEvent(
        QEvent.Type.ToolTip,
        QPoint(4, 4),
        view.viewport().mapToGlobal(QPoint(4, 4)),
    )
    try:
        assert delegate.helpEvent(event, view, option, window.image_model.index(0, 0))
        window.set_item_running(items[0].uid)
        assert delegate.helpEvent(event, view, option, window.image_model.index(0, 0))
    finally:
        QToolTip.hideText()
        window.clear_running()


def test_external_view_set_model_and_vertical_scrollbar(qtbot, tmp_path):
    path = _write_image(tmp_path, "scroll.png", (8, 8))
    model = ImageListModel()
    grid = GridView()
    qtbot.addWidget(grid)
    grid.resize(600, 300)
    grid.show()
    qtbot.waitUntil(grid.isVisible, timeout=3000)
    try:
        grid.view.setModel(model)
        items = [_item(f"u{i}", path) for i in range(10)]
        model.append_items(items)
        qtbot.waitUntil(lambda: grid.item_count() == 10, timeout=2000)
        assert grid.model is model
        assert grid.empty_state.isHidden()
        assert not grid.view.isHidden()
        assert grid.target_uids() == [item.uid for item in items]
        scrollbar = grid.view.verticalScrollBar()
        assert scrollbar.maximum() > 0
        assert scrollbar.isVisible()
        assert grid.view.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
    finally:
        grid.thumbnails.shutdown(3000)


def test_state_rev_change_during_pending_discards_stale_result(qtbot, tmp_path, monkeypatch):
    path = _write_image(tmp_path, "stale.png", (16, 16))
    started = threading.Event()
    release = threading.Event()
    original_prepare = converter.prepare_page

    def slow_prepare(src, opts):
        started.set()
        release.wait(timeout=5.0)
        return original_prepare(src, opts)

    monkeypatch.setattr(converter, "prepare_page", slow_prepare)
    manager = ThumbnailManager(max_threads=2)
    item = _item(
        "u-stale",
        path,
        status=ItemStatus.PROCESSED,
        params=ProcessParams(grayscale=True),
        state_rev=1,
    )
    try:
        manager.request(item, dpr=1.0)
        qtbot.waitUntil(started.is_set, timeout=3000)
        stale_key = manager.processed_key("u-stale", 1, 1.0)
        item.state_rev = 2
        item.params = ProcessParams(contrast=10)
        fresh_key = manager.processed_key("u-stale", 2, 1.0)
        manager.request(item, dpr=1.0)
        release.set()
        qtbot.waitUntil(lambda: fresh_key in manager.cache, timeout=5000)
        assert stale_key not in manager.cache
        assert manager.pending_count() == 0
        assert manager.cache_size == 1
    finally:
        release.set()
        manager.shutdown(3000)
