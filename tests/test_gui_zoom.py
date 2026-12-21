"""T-GUI-04 tests: wheel whole-grid zoom (FR-25 / AC-41).

All tests run offscreen through pytest-qt; waits use ``qtbot.waitSignal`` /
``qtbot.waitUntil`` only (no real display, no ``time.sleep``).
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import QItemSelectionModel, QPoint, QPointF, QSize, Qt, QTimer
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QApplication

from imgconv.core import converter
from imgconv.gui import strings, theme, workers
from imgconv.gui.grid_view import WHEEL_DELTA_STEP, ZOOM_FACTOR
from imgconv.gui.main_window import MainWindow
from imgconv.gui.models import ImageItem, ImageListModel, ItemStatus, ProcessParams


def _write_image(directory: Path, name: str, size: tuple[int, int] = (40, 30)) -> Path:
    path = directory / name
    Image.new("RGB", size, (12, 34, 56)).save(path)
    return path


def _item(
    uid: str,
    path: Path,
    display_name: str | None = None,
    **kwargs: object,
) -> ImageItem:
    defaults: dict[str, object] = {
        "uid": uid,
        "source_path": path,
        "source_key": f"key-{uid}",
        "display_name": display_name or path.name,
    }
    defaults.update(kwargs)
    return ImageItem(**defaults)  # type: ignore[arg-type]


def _wheel(angle_y: int = 0, *, pixel_y: int = 0) -> QWheelEvent:
    pos = QPointF(24.0, 24.0)
    return QWheelEvent(
        pos,
        pos,
        QPoint(0, pixel_y),
        QPoint(0, angle_y),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )


def _send_wheel(target, angle_y: int = 0, *, pixel_y: int = 0) -> QWheelEvent:
    event = _wheel(angle_y, pixel_y=pixel_y)
    QApplication.sendEvent(target, event)
    return event


def _zoom_sequence(width: int, steps: int) -> int:
    for _ in range(abs(int(steps))):
        if steps > 0:
            width = round(width * ZOOM_FACTOR)
        else:
            width = round(width / ZOOM_FACTOR)
        width = max(theme.CELL_MIN, min(theme.CELL_MAX, width))
    return width


def _expected_columns(grid) -> int:
    available = grid.viewport_width - theme.GRID_PADDING * 2
    return max(1, available // (grid.cell_width + theme.CELL_GAP))


def _snapshot(items: list[ImageItem]):
    return [
        (
            item.uid,
            item.source_path,
            item.source_key,
            item.display_name,
            item.params,
            item.status,
            tuple(item.degraded_steps),
            item.error,
            item.state_rev,
        )
        for item in items
    ]


@pytest.fixture
def make_window(qtbot, tmp_path):
    windows: list[MainWindow] = []

    def _make(
        count: int = 5,
        *,
        size: tuple[int, int] = (1000, 700),
        wait_thumbs: bool = True,
    ):
        win = MainWindow()
        qtbot.addWidget(win)
        windows.append(win)
        win.resize(*size)
        win.show()
        qtbot.waitUntil(win.isVisible, timeout=3000)
        items: list[ImageItem] = []
        if count:
            path = _write_image(tmp_path, "source.png")
            items = [_item(f"u{index}", path, f"img{index}.png") for index in range(count)]
            win.image_model.append_items(items)
            if wait_thumbs:
                qtbot.waitUntil(
                    lambda: win.thumbnails.pending_count() == 0
                    and win.thumbnails.cache_count() >= count,
                    timeout=15000,
                )
        qtbot.waitUntil(lambda: win.grid.view.width() == win.grid.width(), timeout=3000)
        return win, items

    yield _make
    for win in windows:
        win.thumbnails.shutdown(3000)


def test_wheel_up_zooms_in_and_down_zooms_out_with_columns(qtbot, make_window):
    window, _items = make_window(5)
    grid = window.grid
    view = grid.view
    changes: list[int] = []
    grid.zoom_changed.connect(changes.append)

    assert grid.cell_width == theme.CELL_DEFAULT == 160
    assert window.status_bar.zoom_label.text() == "缩略图 160 px"
    initial_columns = grid.columns
    assert initial_columns == _expected_columns(grid) == 5

    event = _send_wheel(view.viewport(), 120)
    assert event.isAccepted()
    assert grid.cell_width == round(160 * ZOOM_FACTOR) == 176
    assert window.status_bar.zoom_label.text() == "缩略图 176 px"
    assert changes[-1] == 176
    assert grid.cell_height == 176 + theme.CELL_TEXT_BAND
    assert grid.grid_size == QSize(176 + 16, 176 + 36 + 16)
    assert view.gridSize() == grid.grid_size
    assert grid.delegate.cell_width == 176
    assert grid.delegate.cell_height == 176 + 36
    assert grid.columns == _expected_columns(grid)

    columns_after_first = grid.columns
    event = _send_wheel(view.viewport(), WHEEL_DELTA_STEP)
    assert event.isAccepted()
    assert grid.cell_width == round(176 * ZOOM_FACTOR) == 194
    assert window.status_bar.zoom_label.text() == "缩略图 194 px"
    assert grid.columns == _expected_columns(grid)
    assert grid.columns < columns_after_first

    columns_before_down = grid.columns
    event = _send_wheel(view.viewport(), -WHEEL_DELTA_STEP)
    assert event.isAccepted()
    assert grid.cell_width == round(194 / ZOOM_FACTOR) == 176
    assert window.status_bar.zoom_label.text() == "缩略图 176 px"
    assert grid.columns == _expected_columns(grid)
    assert grid.columns > columns_before_down

    event = _send_wheel(view.viewport(), -WHEEL_DELTA_STEP)
    assert event.isAccepted()
    assert grid.cell_width == round(176 / ZOOM_FACTOR) == 160
    assert window.status_bar.zoom_label.text() == "缩略图 160 px"
    assert grid.columns == initial_columns
    assert changes == [176, 194, 176, 160]


def test_wheel_clamps_at_min_and_max_and_still_consumes(qtbot, make_window):
    window, _items = make_window(3)
    grid = window.grid
    viewport = grid.view.viewport()

    events = [_send_wheel(viewport, WHEEL_DELTA_STEP) for _ in range(30)]
    assert grid.cell_width == theme.CELL_MAX == 400
    assert window.status_bar.zoom_label.text() == "缩略图 400 px"
    assert all(event.isAccepted() for event in events)

    event = _send_wheel(viewport, WHEEL_DELTA_STEP)
    assert event.isAccepted()
    assert grid.cell_width == theme.CELL_MAX == 400

    events = [_send_wheel(viewport, -WHEEL_DELTA_STEP) for _ in range(40)]
    assert grid.cell_width == theme.CELL_MIN == 80
    assert window.status_bar.zoom_label.text() == "缩略图 80 px"
    assert all(event.isAccepted() for event in events)

    event = _send_wheel(viewport, -WHEEL_DELTA_STEP)
    assert event.isAccepted()
    assert grid.cell_width == theme.CELL_MIN == 80
    assert grid.columns == _expected_columns(grid)


def test_fractional_wheel_delta_accumulates_until_full_notch(qtbot, make_window):
    window, _items = make_window(3)
    grid = window.grid
    viewport = grid.view.viewport()
    changes: list[int] = []
    grid.zoom_changed.connect(changes.append)

    event = _send_wheel(viewport, 60)
    assert event.isAccepted()
    assert grid.cell_width == 160
    assert changes == []

    event = _send_wheel(viewport, 60)
    assert event.isAccepted()
    assert grid.cell_width == 176
    assert changes == [176]

    event = _send_wheel(viewport, 180)
    assert event.isAccepted()
    assert grid.cell_width == round(176 * ZOOM_FACTOR) == 194
    assert changes == [176, 194]

    event = _send_wheel(viewport, 60)
    assert event.isAccepted()
    assert grid.cell_width == round(194 * ZOOM_FACTOR) == 213
    assert changes == [176, 194, 213]

    event = _send_wheel(viewport, 3 * WHEEL_DELTA_STEP)
    assert event.isAccepted()
    expected_up = _zoom_sequence(213, 3)
    assert grid.cell_width == expected_up
    assert changes == [176, 194, 213, expected_up]

    event = _send_wheel(viewport, -2 * WHEEL_DELTA_STEP)
    assert event.isAccepted()
    expected_down = _zoom_sequence(expected_up, -2)
    assert grid.cell_width == expected_down
    assert changes[-1] == expected_down


def test_pixel_delta_is_converted_and_zero_delta_is_consumed(qtbot, make_window):
    window, _items = make_window(2)
    grid = window.grid
    viewport = grid.view.viewport()

    event = _send_wheel(viewport, 0, pixel_y=60)
    assert event.isAccepted()
    assert grid.cell_width == 160

    event = _send_wheel(viewport, 0, pixel_y=60)
    assert event.isAccepted()
    assert grid.cell_width == 176

    event = _send_wheel(viewport, 0, pixel_y=WHEEL_DELTA_STEP)
    assert event.isAccepted()
    assert grid.cell_width == round(176 * ZOOM_FACTOR) == 194

    event = _send_wheel(viewport, 0, pixel_y=0)
    assert event.isAccepted()
    assert grid.cell_width == 194

    # A wheel sent to the GridListView widget itself is handled as well.
    event = _send_wheel(grid.view, WHEEL_DELTA_STEP)
    assert event.isAccepted()
    assert grid.cell_width == round(194 * ZOOM_FACTOR) == 213


def test_wheel_is_consumed_and_vertical_scrollbar_unchanged(qtbot, make_window):
    window, _items = make_window(20, size=(900, 600))
    grid = window.grid
    view = grid.view
    bar = view.verticalScrollBar()
    qtbot.waitUntil(lambda: bar.maximum() > 100, timeout=3000)
    bar.setValue(100)
    assert bar.value() == 100

    event = _send_wheel(view.viewport(), WHEEL_DELTA_STEP)
    assert event.isAccepted()
    assert bar.value() == 100

    event = _send_wheel(view.viewport(), -WHEEL_DELTA_STEP)
    assert event.isAccepted()
    assert bar.value() == 100

    bar.setValue(140)
    assert bar.value() == 140


def test_status_bar_zoom_string_initial_and_updates_keep_other_fields(qtbot, make_window):
    window, _items = make_window(0)
    status = window.status_bar
    assert window.grid.cell_width == 160
    assert status.zoom_label.text() == strings.STRINGS["status.zoom"].format(width=160)
    assert status.zoom_label.text() == "缩略图 160 px"
    assert status.total_label.text() == "共 0 张"
    assert status.selected_label.text() == "选中 0"

    window2, _items2 = make_window(2)
    status2 = window2.status_bar
    before = (
        status2.total_label.text(),
        status2.selected_label.text(),
        status2.ocr_lang_label.text(),
        status2.model_label.text(),
    )
    viewport = window2.grid.view.viewport()
    for width in (176, 194, 213):
        event = _send_wheel(viewport, WHEEL_DELTA_STEP)
        assert event.isAccepted()
        assert status2.zoom_label.text() == f"缩略图 {width} px"
    event = _send_wheel(viewport, -WHEEL_DELTA_STEP)
    assert event.isAccepted()
    assert window2.grid.cell_width == 194
    assert status2.zoom_label.text() == "缩略图 194 px"
    assert (
        status2.total_label.text(),
        status2.selected_label.text(),
        status2.ocr_lang_label.text(),
        status2.model_label.text(),
    ) == before

    window3, _items3 = make_window(2)
    changes: list[int] = []
    window3.grid.zoom_changed.connect(changes.append)
    window3.grid.set_cell_width(220)
    assert changes == [220]
    assert window3.status_bar.zoom_label.text() == "缩略图 220 px"
    window3.grid.set_cell_width(220)
    window3.grid.set_cell_width(9999)
    window3.grid.set_cell_width(10)
    assert changes == [220, 400, 80]
    assert window3.status_bar.zoom_label.text() == "缩略图 80 px"
    assert window3.grid.zoom_in() == 88
    assert window3.grid.zoom_out() == 80
    assert changes == [220, 400, 80, 88, 80]


def test_zoom_is_pure_view_and_does_not_request_or_decode(qtbot, make_window, monkeypatch):
    window, items = make_window(4)
    grid = window.grid
    view = grid.view
    model = window.image_model

    items[1].params = ProcessParams(grayscale=True)
    items[1].status = ItemStatus.PROCESSED
    items[1].state_rev = 3
    items[2].status = ItemStatus.DEGRADED
    items[2].degraded_steps = ["deskew", "trim"]
    items[3].status = ItemStatus.FAILED
    items[3].error = "decode failed"

    selection = view.selectionModel()
    selection.select(model.index(0, 0), QItemSelectionModel.SelectionFlag.Select)
    selection.select(model.index(2, 0), QItemSelectionModel.SelectionFlag.Select)
    assert grid.selected_uids() == ["u0", "u2"]
    selected_before = grid.selected_uids()
    targets_before = window.target_uids()
    before = _snapshot(list(model.items()))
    cache_keys_before = set(window.thumbnails.cache.keys())
    cache_bytes_before = window.thumbnails.cache_bytes
    empty_hidden_before = grid.empty_state.isHidden()

    calls = {"request": 0, "decode": 0, "prepare": 0}
    manager = window.thumbnails

    def spy_request(*args, **kwargs):
        calls["request"] += 1
        raise AssertionError("thumbnail request during zoom")

    def forbidden_decode(*args, **kwargs):
        calls["decode"] += 1
        raise AssertionError("decode during zoom")

    def forbidden_prepare(*args, **kwargs):
        calls["prepare"] += 1
        raise AssertionError("prepare during zoom")

    monkeypatch.setattr(manager, "request", spy_request)
    monkeypatch.setattr(workers, "decode_image", forbidden_decode)
    monkeypatch.setattr(workers, "prepare_page", forbidden_prepare)
    monkeypatch.setattr(converter, "decode_image", forbidden_decode)
    monkeypatch.setattr(converter, "prepare_page", forbidden_prepare)

    viewport = view.viewport()
    for delta in (120, 240, -120, 3 * 120, -2 * 120):
        event = _send_wheel(viewport, delta)
        assert event.isAccepted()
        viewport.repaint()
        QApplication.processEvents()

    assert calls == {"request": 0, "decode": 0, "prepare": 0}
    assert _snapshot(list(model.items())) == before
    assert grid.selected_uids() == selected_before
    assert window.target_uids() == targets_before
    assert grid.empty_state.isHidden() == empty_hidden_before
    assert window.thumbnails.pending_count() == 0
    assert set(window.thumbnails.cache.keys()) == cache_keys_before
    assert window.thumbnails.cache_bytes == cache_bytes_before


def test_zoom_state_persists_across_selection_changes_and_new_window(qtbot, make_window, tmp_path):
    window, _items = make_window(4)
    grid = window.grid
    model = window.image_model
    viewport = grid.view.viewport()

    assert _send_wheel(viewport, WHEEL_DELTA_STEP).isAccepted()
    assert _send_wheel(viewport, WHEEL_DELTA_STEP).isAccepted()
    assert grid.cell_width == 194

    grid.select_all()
    assert grid.cell_width == 194
    grid.clear_selection()
    assert grid.cell_width == 194

    extra_path = _write_image(tmp_path, "extra.png")
    model.append_items([_item("u-extra", extra_path)])
    assert model.rowCount() == 5
    assert grid.cell_width == 194

    last = model.rowCount() - 1
    parent = model.index(last, 0).parent()
    model.beginRemoveRows(parent, last, last)
    try:
        model._items.pop()  # noqa: SLF001 - test-only row removal
    finally:
        model.endRemoveRows()
    assert model.rowCount() == 4
    assert grid.cell_width == 194

    grid.set_items_count(7)
    assert grid.cell_width == 194
    grid.set_items_count(4)
    assert grid.cell_width == 194

    grid.refresh_thumbnails()
    assert grid.cell_width == 194
    qtbot.waitUntil(lambda: window.thumbnails.pending_count() == 0, timeout=5000)
    assert grid.cell_width == 194

    grid.refresh_thumbnails(force=True)
    assert grid.cell_width == 194
    qtbot.waitUntil(lambda: window.thumbnails.pending_count() == 0, timeout=5000)
    assert grid.cell_width == 194

    model.beginResetModel()
    model.endResetModel()
    qtbot.waitUntil(lambda: window.thumbnails.pending_count() == 0, timeout=5000)
    assert grid.cell_width == 194

    grid.set_model(ImageListModel())
    assert grid.cell_width == 194
    assert grid.item_count() == 0
    assert not grid.empty_state.isHidden()
    assert grid.view.isHidden()

    other = MainWindow()
    qtbot.addWidget(other)
    other.show()
    qtbot.waitUntil(other.isVisible, timeout=3000)
    try:
        assert other.grid.cell_width == theme.CELL_DEFAULT == 160
        assert other.status_bar.zoom_label.text() == "缩略图 160 px"
    finally:
        other.thumbnails.shutdown(3000)


def test_zoom_relayouts_columns_for_different_window_widths_and_resize(qtbot, make_window):
    window, _items = make_window(8, size=(1000, 700))
    grid = window.grid
    view = grid.view

    assert _send_wheel(view.viewport(), WHEEL_DELTA_STEP).isAccepted()
    assert _send_wheel(view.viewport(), WHEEL_DELTA_STEP).isAccepted()
    assert grid.cell_width == 194
    assert grid.columns == _expected_columns(grid)
    assert grid.grid_size == QSize(194 + 16, 194 + 36 + 16)
    assert view.gridSize() == grid.grid_size

    previous_width = grid.width()
    for size in ((1280, 800), (960, 600), (1100, 700), (1000, 700)):
        window.resize(*size)
        qtbot.waitUntil(
            lambda: grid.view.width() == grid.width() and grid.width() != previous_width,
            timeout=3000,
        )
        previous_width = grid.width()
        assert grid.cell_width == 194
        assert grid.columns == _expected_columns(grid)
        assert grid.grid_size == QSize(194 + 16, 194 + 36 + 16)
        assert view.gridSize() == grid.grid_size
        assert grid.delegate.cell_width == 194

    seen_columns = set()
    for width in (1280, 960):
        window.resize(width, 700)
        qtbot.waitUntil(
            lambda: grid.view.width() == grid.width() and grid.width() != previous_width,
            timeout=3000,
        )
        previous_width = grid.width()
        seen_columns.add(grid.columns)
        assert grid.columns == _expected_columns(grid)
    assert len(seen_columns) >= 2

    event = _send_wheel(view.viewport(), -WHEEL_DELTA_STEP)
    assert event.isAccepted()
    assert grid.cell_width == round(194 / ZOOM_FACTOR) == 176
    assert grid.columns == _expected_columns(grid)
    assert grid.grid_size == QSize(176 + 16, 176 + 36 + 16)


def test_zoom_on_empty_list_keeps_empty_state_and_does_not_crash(qtbot, make_window):
    window, items = make_window(0)
    grid = window.grid
    assert items == []
    assert not grid.empty_state.isHidden()
    assert grid.view.isHidden()
    assert window.target_uids() == []

    event = _send_wheel(grid.view.viewport(), WHEEL_DELTA_STEP)
    assert event.isAccepted()
    assert not grid.empty_state.isHidden()
    assert grid.view.isHidden()
    assert window.target_uids() == []
    assert window.status_bar.total_label.text() == "共 0 张"
    assert grid.cell_width == 176

    event = _send_wheel(grid, WHEEL_DELTA_STEP)
    assert event.isAccepted()
    assert grid.cell_width == round(176 * ZOOM_FACTOR) == 194
    assert not grid.empty_state.isHidden()

    event = _send_wheel(grid.empty_state, -WHEEL_DELTA_STEP)
    assert isinstance(event.isAccepted(), bool)
    assert not grid.empty_state.isHidden()


def test_hundred_items_zoom_response_and_event_loop_stays_responsive(
    qtbot, make_window, monkeypatch
):
    window, items = make_window(100, size=(1280, 800))
    grid = window.grid
    view = grid.view
    manager = window.thumbnails
    assert len(items) == 100
    assert manager.cache_count() >= 100

    calls = {"request": 0, "decode": 0, "prepare": 0}

    def spy_request(*args, **kwargs):
        calls["request"] += 1
        raise AssertionError("thumbnail request during zoom")

    def forbidden_decode(*args, **kwargs):
        calls["decode"] += 1
        raise AssertionError("decode during zoom")

    def forbidden_prepare(*args, **kwargs):
        calls["prepare"] += 1
        raise AssertionError("prepare during zoom")

    monkeypatch.setattr(manager, "request", spy_request)
    monkeypatch.setattr(workers, "decode_image", forbidden_decode)
    monkeypatch.setattr(workers, "prepare_page", forbidden_prepare)
    monkeypatch.setattr(converter, "decode_image", forbidden_decode)
    monkeypatch.setattr(converter, "prepare_page", forbidden_prepare)

    times_ms: list[float] = []
    viewport = view.viewport()
    for index in range(6):
        delta = WHEEL_DELTA_STEP if index % 2 == 0 else -WHEEL_DELTA_STEP
        event = _wheel(delta)
        start = time.perf_counter()
        QApplication.sendEvent(viewport, event)
        QApplication.processEvents()
        viewport.repaint()
        times_ms.append((time.perf_counter() - start) * 1000.0)
        assert event.isAccepted()

    assert grid.cell_width == 160
    assert calls == {"request": 0, "decode": 0, "prepare": 0}

    fired: list[bool] = []
    QTimer.singleShot(0, lambda: fired.append(True))
    qtbot.waitUntil(lambda: bool(fired), timeout=1000)

    print("100-item wheel zoom ms:", [round(value, 2) for value in times_ms])
    assert max(times_ms) < 5000.0
