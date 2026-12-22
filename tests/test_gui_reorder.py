"""T-GUI-05 tests: internal drag reorder (FR-26 / NFR-01 / AC-42).

All tests run offscreen through pytest-qt; waits use ``qtbot.waitSignal`` /
``qtbot.waitUntil`` only (no real display, no ``time.sleep``).
"""

from __future__ import annotations

import hashlib
import time
from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import (
    QItemSelectionModel,
    QMimeData,
    QModelIndex,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    Qt,
    QUrl,
)
from PySide6.QtGui import (
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QImage,
    QPainter,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QStyleOptionViewItem,
)

from imgconv.core import converter
from imgconv.gui import theme, workers
from imgconv.gui.grid_view import DropTarget, ThumbnailDelegate
from imgconv.gui.main_window import MainWindow
from imgconv.gui.models import (
    ITEM_UIDS_MIME,
    ImageItem,
    ImageListModel,
    ItemStatus,
    ProcessParams,
)

# --- helpers -----------------------------------------------------------------


def _write_image(
    directory: Path,
    name: str,
    size: tuple[int, int] = (40, 30),
    color: tuple[int, int, int] = (12, 34, 56),
) -> Path:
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


def _model_with_uids(*uids: str) -> ImageListModel:
    model = ImageListModel()
    model.append_items([_item(uid, Path(f"{uid}.png")) for uid in uids])
    return model


def _mime_for_uids(model: ImageListModel, uids: list[str]) -> QMimeData:
    indexes = [model.index(model.row_for_uid(uid), 0) for uid in uids]
    mime = model.mimeData(indexes)
    assert mime is not None
    return mime


def _field_snapshot(item: ImageItem) -> tuple[object, ...]:
    return (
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


def _disk_snapshot(path: Path) -> tuple[int, str]:
    return (
        path.stat().st_mtime_ns,
        hashlib.sha256(path.read_bytes()).hexdigest(),
    )


def _card_rect(view, row: int) -> QRectF:
    model = view.model()
    index = model.index(row, 0)
    rect = view.visualRect(index)
    delegate = view.itemDelegate()
    return QRectF(
        rect.left(),
        rect.top(),
        min(float(rect.width()), float(delegate.cell_width)),
        min(float(rect.height()), float(delegate.cell_height)),
    )


def _point_in_card(view, row: int, fraction: float) -> QPoint:
    rect = _card_rect(view, row)
    return QPoint(
        int(round(rect.center().x())),
        int(round(rect.top() + rect.height() * fraction)),
    )


def _blank_point(view) -> QPoint:
    viewport = view.viewport()
    point = QPoint(theme.GRID_PADDING, viewport.height() - theme.GRID_PADDING)
    assert not view.indexAt(point).isValid()
    return point


def _drag_enter(view, mime: QMimeData, pos: QPoint) -> QDragEnterEvent:
    event = QDragEnterEvent(
        QPointF(pos),
        Qt.DropAction.MoveAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    view.dragEnterEvent(event)
    return event


def _drag_move(view, mime: QMimeData, pos: QPoint) -> QDragMoveEvent:
    event = QDragMoveEvent(
        QPointF(pos),
        Qt.DropAction.MoveAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    view.dragMoveEvent(event)
    return event


def _drop(view, mime: QMimeData, pos: QPoint) -> QDropEvent:
    event = QDropEvent(
        QPointF(pos),
        Qt.DropAction.MoveAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    view.dropEvent(event)
    return event


def _perform_drag(view, mime: QMimeData, pos: QPoint) -> QDropEvent:
    enter = _drag_enter(view, mime, pos)
    assert enter.isAccepted()
    move = _drag_move(view, mime, pos)
    assert move.isAccepted()
    return _drop(view, mime, pos)


@pytest.fixture
def make_window(qtbot, tmp_path):
    windows: list[MainWindow] = []

    def _make(
        count: int = 3,
        *,
        size: tuple[int, int] = (1000, 700),
        wait_thumbs: bool = True,
        processed: tuple[int, ...] = (),
    ):
        win = MainWindow()
        qtbot.addWidget(win)
        windows.append(win)
        win.resize(*size)
        win.show()
        qtbot.waitUntil(win.isVisible, timeout=3000)
        items: list[ImageItem] = []
        if count:
            for index in range(count):
                path = _write_image(
                    tmp_path,
                    f"img{index}.png",
                    color=((index * 20) % 255, 30, 40),
                )
                if index in processed:
                    items.append(
                        _item(
                            f"u{index}",
                            path,
                            display_name=f"img{index}.png",
                            params=ProcessParams(grayscale=True, brightness=10),
                            status=ItemStatus.PROCESSED,
                            state_rev=1,
                        )
                    )
                else:
                    items.append(_item(f"u{index}", path, display_name=f"img{index}.png"))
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


# --- model contract ----------------------------------------------------------


def test_model_flags_enable_drag_and_root_drop():
    model = _model_with_uids("a", "b")
    root_flags = model.flags(QModelIndex())
    assert root_flags & Qt.ItemFlag.ItemIsDropEnabled
    item_flags = model.flags(model.index(0, 0))
    assert item_flags & Qt.ItemFlag.ItemIsEnabled
    assert item_flags & Qt.ItemFlag.ItemIsSelectable
    assert item_flags & Qt.ItemFlag.ItemIsDragEnabled


def test_model_mime_types_and_drop_actions():
    model = _model_with_uids("a", "b")
    assert ITEM_UIDS_MIME == "application/x-imgconv-item-uids"
    assert model.mimeTypes() == [ITEM_UIDS_MIME]
    assert model.supportedDropActions() == Qt.DropAction.MoveAction
    assert model.supportedDragActions() == Qt.DropAction.MoveAction


def test_mime_data_carries_only_uids_not_image_payload():
    model = _model_with_uids("a", "b", "c")
    model._items[1].params = ProcessParams(grayscale=True)  # noqa: SLF001
    model._items[1].status = ItemStatus.PROCESSED  # noqa: SLF001
    model._items[1].state_rev = 2  # noqa: SLF001
    mime = model.mimeData([model.index(1, 0)])
    assert mime is not None
    assert mime.formats() == [ITEM_UIDS_MIME]
    assert not mime.hasUrls()
    assert not mime.hasText()
    assert model.decode_uids(mime) == ["b"]
    raw = bytes(mime.data(ITEM_UIDS_MIME))
    assert b"b.png" not in raw
    assert b"grayscale" not in raw
    multi = model.mimeData([model.index(2, 0), model.index(0, 0), model.index(2, 0)])
    assert multi is not None
    assert model.decode_uids(multi) == ["a", "c"]
    assert model.mimeData([]) is None


def test_can_drop_mime_data_accepts_only_internal_mime_and_legal_rows():
    model = _model_with_uids("a", "b", "c")
    mime = _mime_for_uids(model, ["b"])
    move = Qt.DropAction.MoveAction
    for row in (-1, 0, 1, 2, 3):
        assert model.canDropMimeData(mime, move, row, 0, QModelIndex())
    for row in (-2, 4, 99):
        assert not model.canDropMimeData(mime, move, row, 0, QModelIndex())
    assert not model.canDropMimeData(None, move, 0, 0, QModelIndex())
    assert not model.canDropMimeData(mime, Qt.DropAction.IgnoreAction, 0, 0, QModelIndex())
    assert not model.canDropMimeData(mime, Qt.DropAction.CopyAction, 0, 0, QModelIndex())
    assert not model.canDropMimeData(mime, move, 0, 0, model.index(0, 0))

    external_text = QMimeData()
    external_text.setText("b")
    assert not model.canDropMimeData(external_text, move, 0, 0, QModelIndex())
    external_urls = QMimeData()
    external_urls.setUrls([QUrl.fromLocalFile("c.png")])
    assert not model.canDropMimeData(external_urls, move, 0, 0, QModelIndex())
    unknown = QMimeData()
    unknown.setData(ITEM_UIDS_MIME, model.encode_uids(["missing"]))
    assert not model.canDropMimeData(unknown, move, 0, 0, QModelIndex())
    spoofed = QMimeData()
    spoofed.setData(ITEM_UIDS_MIME, model.encode_uids(["b"]))
    spoofed.setText("external")
    assert not model.canDropMimeData(spoofed, move, 0, 0, QModelIndex())


@pytest.mark.parametrize(
    ("uids", "drag_uid", "drop_row", "expected_order", "expected_move"),
    [
        (("a", "b", "c"), "c", 0, ["c", "a", "b"], (2, 2, 0)),
        (("a", "b", "c"), "c", 1, ["a", "c", "b"], (2, 2, 1)),
        (("a", "b", "c"), "a", 3, ["b", "c", "a"], (0, 0, 3)),
        (("a", "b", "c"), "a", 2, ["b", "a", "c"], (0, 0, 2)),
        (("a", "b", "c", "d"), "b", -1, ["a", "c", "d", "b"], (1, 1, 4)),
    ],
)
def test_drop_mime_data_moves_upward_downward_first_last(
    uids, drag_uid, drop_row, expected_order, expected_move
):
    model = _model_with_uids(*uids)
    objects = {item.uid: item for item in model.items()}
    mime = _mime_for_uids(model, [drag_uid])
    moves: list[tuple[bool, int, int, bool, int]] = []
    order_changes: list[list[str]] = []
    resets: list[int] = []
    inserts: list[int] = []
    removes: list[int] = []
    model.rowsMoved.connect(
        lambda parent, start, end, dest_parent, dest: moves.append(
            (parent.isValid(), start, end, dest_parent.isValid(), dest)
        )
    )
    model.orderChanged.connect(lambda: order_changes.append(model.uids()))
    model.modelReset.connect(lambda: resets.append(1))
    model.rowsInserted.connect(lambda *_: inserts.append(1))
    model.rowsRemoved.connect(lambda *_: removes.append(1))

    assert model.dropMimeData(mime, Qt.DropAction.MoveAction, drop_row, 0, QModelIndex())
    assert model.uids() == expected_order
    assert moves == [(False, *expected_move[:2], False, expected_move[2])]
    assert order_changes == [expected_order]
    assert resets == [] and inserts == [] and removes == []
    for item in model.items():
        assert item is objects[item.uid]


def test_drop_mime_data_noop_and_illegal_drop_are_signal_free():
    model = _model_with_uids("a", "b", "c")
    mime = _mime_for_uids(model, ["b"])
    events = {"moved": 0, "order": 0, "reset": 0, "inserted": 0, "removed": 0}
    model.rowsMoved.connect(lambda *_: events.__setitem__("moved", events["moved"] + 1))
    model.orderChanged.connect(lambda: events.__setitem__("order", events["order"] + 1))
    model.modelReset.connect(lambda: events.__setitem__("reset", events["reset"] + 1))
    model.rowsInserted.connect(lambda *_: events.__setitem__("inserted", events["inserted"] + 1))
    model.rowsRemoved.connect(lambda *_: events.__setitem__("removed", events["removed"] + 1))

    for row in (1, 2):
        assert model.dropMimeData(mime, Qt.DropAction.MoveAction, row, 0, QModelIndex())
        assert model.uids() == ["a", "b", "c"]
    assert not model.dropMimeData(mime, Qt.DropAction.MoveAction, 99, 0, QModelIndex())
    assert not model.dropMimeData(mime, Qt.DropAction.CopyAction, 0, 0, QModelIndex())
    assert model.uids() == ["a", "b", "c"]
    assert events == {"moved": 0, "order": 0, "reset": 0, "inserted": 0, "removed": 0}


def test_drop_mime_data_multi_item_preserves_relative_order():
    model = _model_with_uids("a", "b", "c", "d", "e")
    objects = {item.uid: item for item in model.items()}
    mime = model.mimeData([model.index(0, 0), model.index(2, 0)])
    assert mime is not None
    assert model.decode_uids(mime) == ["a", "c"]
    moves: list[int] = []
    order_changes: list[list[str]] = []
    resets: list[int] = []
    model.rowsMoved.connect(lambda *_: moves.append(1))
    model.orderChanged.connect(lambda: order_changes.append(model.uids()))
    model.modelReset.connect(lambda: resets.append(1))

    assert model.dropMimeData(mime, Qt.DropAction.MoveAction, -1, 0, QModelIndex())
    assert model.uids() == ["b", "d", "e", "a", "c"]
    assert moves
    assert order_changes == [["b", "d", "e", "a", "c"]]
    assert resets == []
    for item in model.items():
        assert item is objects[item.uid]


def test_drop_moves_whole_items_without_changing_fields():
    a = _item("a", Path("a.png"))
    b = _item(
        "b",
        Path("b.png"),
        params=ProcessParams(grayscale=True, contrast=15),
        status=ItemStatus.PROCESSED,
        state_rev=4,
    )
    c = _item(
        "c",
        Path("c.png"),
        status=ItemStatus.DEGRADED,
        degraded_steps=["deskew"],
        error="partial",
    )
    model = ImageListModel()
    model.append_items([a, b, c])
    snapshots = {item.uid: _field_snapshot(item) for item in (a, b, c)}
    mime = _mime_for_uids(model, ["c"])
    assert model.dropMimeData(mime, Qt.DropAction.MoveAction, 0, 0, QModelIndex())
    assert model.uids() == ["c", "a", "b"]
    for item in (a, b, c):
        assert model.item_for_uid(item.uid) is item
        assert _field_snapshot(item) == snapshots[item.uid]


# --- view drag/drop interaction ---------------------------------------------


def test_grid_list_view_configures_internal_move(qtbot, make_window):
    window, _items = make_window(2)
    view = window.grid.view
    assert view.dragDropMode() == QAbstractItemView.DragDropMode.InternalMove
    assert view.dragEnabled() is True
    assert view.acceptDrops() is True
    assert view.viewport().acceptDrops() is True
    assert view.defaultDropAction() == Qt.DropAction.MoveAction


def test_drop_target_upper_lower_append_and_illegal_points(qtbot, make_window):
    window, _items = make_window(4)
    view = window.grid.view
    for row in range(4):
        upper = view.drop_target_at(_point_in_card(view, row, 0.25))
        lower = view.drop_target_at(_point_in_card(view, row, 0.75))
        assert upper == DropTarget(insert_row=row, indicator_row=row, below=False)
        assert lower == DropTarget(insert_row=row + 1, indicator_row=row, below=True)
    blank = _blank_point(view)
    assert view.drop_target_at(blank) == DropTarget(insert_row=4, indicator_row=3, below=True)
    viewport_rect = view.viewport().rect()
    illegal_points = (
        QPoint(-1, -1),
        QPoint(viewport_rect.width() + 5, 10),
        QPoint(10, viewport_rect.height() + 5),
    )
    for point in illegal_points:
        assert view.drop_target_at(point) is None
    assert view.drop_target_at(QPointF(-1.0, -1.0)) is None


def test_empty_model_has_no_drop_target(qtbot, make_window):
    window, items = make_window(0)
    assert items == []
    view = window.grid.view
    assert view.drop_target_at(QPoint(50, 50)) is None
    external = QMimeData()
    external.setText("empty")
    enter = _drag_enter(view, external, QPoint(50, 50))
    assert not enter.isAccepted()
    assert window.target_uids() == []


def test_view_drag_move_tracks_source_indicator_and_leave_clears(qtbot, make_window):
    window, _items = make_window(3)
    grid = window.grid
    view = grid.view
    model = window.image_model
    delegate = grid.delegate
    mime = _mime_for_uids(model, ["u2"])

    enter = _drag_enter(view, mime, _point_in_card(view, 0, 0.25))
    assert enter.isAccepted()
    assert enter.dropAction() == Qt.DropAction.MoveAction
    assert view.is_dragging is True
    assert view.drag_source_uids == {"u2"}
    assert delegate.drag_source_uids == {"u2"}
    assert view.drop_target == DropTarget(0, 0, False)
    assert delegate.drop_indicator == (0, False)

    move = _drag_move(view, mime, _point_in_card(view, 1, 0.75))
    assert move.isAccepted()
    assert view.drop_target == DropTarget(2, 1, True)
    assert delegate.drop_indicator == (1, True)

    move_blank = _drag_move(view, mime, _blank_point(view))
    assert move_blank.isAccepted()
    assert view.drop_target == DropTarget(3, 2, True)
    assert delegate.drop_indicator == (2, True)

    _drag_move(view, mime, QPoint(-20, -20))
    assert view.drop_target is None
    assert delegate.drop_indicator is None
    assert delegate.drag_source_uids == {"u2"}

    leave = QDragLeaveEvent()
    view.dragLeaveEvent(leave)
    assert view.drag_source_uids == set()
    assert view.drop_target is None
    assert view.is_dragging is False
    assert delegate.drag_source_uids == set()
    assert delegate.drop_indicator is None
    assert model.uids() == ["u0", "u1", "u2"]


def test_external_payloads_are_rejected_without_side_effects(qtbot, make_window, tmp_path):
    window, _items = make_window(3)
    view = window.grid.view
    model = window.image_model
    delegate = window.grid.delegate
    order_changes: list[list[str]] = []
    model.orderChanged.connect(lambda: order_changes.append(model.uids()))

    external_urls = QMimeData()
    external_urls.setUrls([QUrl.fromLocalFile(str(tmp_path / "img0.png"))])
    external_text = QMimeData()
    external_text.setText("img0.png")
    unknown = QMimeData()
    unknown.setData(ITEM_UIDS_MIME, model.encode_uids(["unknown"]))
    spoofed = QMimeData()
    spoofed.setData(ITEM_UIDS_MIME, model.encode_uids(["u2"]))
    spoofed.setText("external")

    pos = _point_in_card(view, 0, 0.25)
    for payload in (external_urls, external_text, unknown, spoofed):
        assert not model.canDropMimeData(payload, Qt.DropAction.MoveAction, 0, 0, QModelIndex())
        assert not _drag_enter(view, payload, pos).isAccepted()
        assert not _drag_move(view, payload, pos).isAccepted()
        assert not _drop(view, payload, pos).isAccepted()
        assert view.drag_source_uids == set()
        assert view.drop_target is None
        assert delegate.drag_source_uids == set()
        assert delegate.drop_indicator is None
        assert model.uids() == ["u0", "u1", "u2"]
    assert order_changes == []


@pytest.mark.parametrize(
    ("drag_uid", "target_row", "fraction", "expected_order"),
    [
        ("u0", 1, 0.75, ["u1", "u0", "u2"]),
        ("u2", 1, 0.25, ["u0", "u2", "u1"]),
        ("u1", 0, 0.25, ["u1", "u0", "u2"]),
        ("u1", 2, 0.75, ["u0", "u2", "u1"]),
    ],
)
def test_view_drop_inserts_before_or_after_target_cell(
    qtbot, make_window, drag_uid, target_row, fraction, expected_order
):
    window, _items = make_window(3)
    grid = window.grid
    view = grid.view
    model = window.image_model
    mime = _mime_for_uids(model, [drag_uid])
    pos = _point_in_card(view, target_row, fraction)
    drop = _perform_drag(view, mime, pos)
    assert drop.isAccepted()
    assert model.uids() == expected_order
    assert view.drag_source_uids == set()
    assert view.drop_target is None
    assert grid.delegate.drag_source_uids == set()
    assert grid.delegate.drop_indicator is None


def test_view_drop_on_blank_space_appends_at_end(qtbot, make_window):
    window, _items = make_window(3)
    view = window.grid.view
    model = window.image_model
    mime = _mime_for_uids(model, ["u0"])
    pos = _blank_point(view)
    target = view.drop_target_at(pos)
    assert target == DropTarget(insert_row=3, indicator_row=2, below=True)
    drop = _perform_drag(view, mime, pos)
    assert drop.isAccepted()
    assert model.uids() == ["u1", "u2", "u0"]


def test_drop_out_of_bounds_hides_indicator_and_leaves_list_unchanged(qtbot, make_window):
    window, _items = make_window(3)
    grid = window.grid
    view = grid.view
    model = window.image_model
    delegate = grid.delegate
    order_changes: list[list[str]] = []
    model.orderChanged.connect(lambda: order_changes.append(model.uids()))
    mime = _mime_for_uids(model, ["u2"])

    assert _drag_enter(view, mime, _point_in_card(view, 0, 0.25)).isAccepted()
    assert delegate.drop_indicator == (0, False)
    outside = QPoint(view.viewport().width() + 20, 10)
    _drag_move(view, mime, outside)
    assert view.drop_target is None
    assert delegate.drop_indicator is None
    drop = _drop(view, mime, outside)
    assert not drop.isAccepted()
    assert model.uids() == ["u0", "u1", "u2"]
    assert order_changes == []
    assert view.drag_source_uids == set()
    assert view.drop_target is None
    assert delegate.drag_source_uids == set()
    assert delegate.drop_indicator is None


def test_view_drop_on_own_position_is_noop_without_signals(qtbot, make_window):
    window, _items = make_window(3)
    grid = window.grid
    view = grid.view
    model = window.image_model
    moves: list[int] = []
    order_changes: list[list[str]] = []
    model.rowsMoved.connect(lambda *_: moves.append(1))
    model.orderChanged.connect(lambda: order_changes.append(model.uids()))
    mime = _mime_for_uids(model, ["u1"])
    drop = _perform_drag(view, mime, _point_in_card(view, 1, 0.25))
    assert drop.isAccepted()
    assert model.uids() == ["u0", "u1", "u2"]
    assert moves == [] and order_changes == []
    assert view.drag_source_uids == set()
    assert grid.delegate.drop_indicator is None


def test_view_drop_emits_one_rows_moved_and_order_changed(qtbot, make_window):
    window, _items = make_window(3)
    grid = window.grid
    view = grid.view
    model = window.image_model
    moves: list[tuple[bool, int, int, bool, int]] = []
    order_changes: list[list[str]] = []
    resets: list[int] = []
    inserts: list[int] = []
    removes: list[int] = []
    model.rowsMoved.connect(
        lambda parent, start, end, dest_parent, dest: moves.append(
            (parent.isValid(), start, end, dest_parent.isValid(), dest)
        )
    )
    model.orderChanged.connect(lambda: order_changes.append(model.uids()))
    model.modelReset.connect(lambda: resets.append(1))
    model.rowsInserted.connect(lambda *_: inserts.append(1))
    model.rowsRemoved.connect(lambda *_: removes.append(1))

    mime = _mime_for_uids(model, ["u2"])
    drop = _perform_drag(view, mime, _point_in_card(view, 0, 0.25))
    assert drop.isAccepted()
    assert model.uids() == ["u2", "u0", "u1"]
    assert moves == [(False, 2, 2, False, 0)]
    assert order_changes == [["u2", "u0", "u1"]]
    assert resets == [] and inserts == [] and removes == []
    # The very next row query/repaint reflects the new order immediately.
    for row, uid in enumerate(["u2", "u0", "u1"]):
        index = model.index(row, 0)
        assert index.data(Qt.ItemDataRole.UserRole).uid == uid
        assert view.indexAt(_card_rect(view, row).center().toPoint()).row() == row
    QApplication.processEvents()
    view.viewport().repaint()


def test_ac42_c_reordered_before_a_preserves_state_and_disk_and_thumbnails(
    qtbot, make_window, monkeypatch
):
    window, items = make_window(3, processed=(1,))
    grid = window.grid
    view = grid.view
    model = window.image_model
    manager = window.thumbnails
    a, b, c = items
    assert model.uids() == ["u0", "u1", "u2"]
    assert window.target_uids() == ["u0", "u1", "u2"]
    assert b.status is ItemStatus.PROCESSED
    assert b.params == ProcessParams(grayscale=True, brightness=10)
    assert b.state_rev == 1
    assert manager.cache_count() >= 3

    snapshots = {item.uid: _field_snapshot(item) for item in items}
    disk_before = {item.uid: _disk_snapshot(item.source_path) for item in items}
    listing_before = sorted(path.name for path in a.source_path.parent.iterdir())
    cache_keys_before = set(manager.cache.keys())
    cache_bytes_before = manager.cache_bytes
    calls = {"request": 0, "decode": 0, "prepare": 0}

    def forbidden_request(*args, **kwargs):
        calls["request"] += 1
        raise AssertionError("thumbnail request during reorder")

    def forbidden_decode(*args, **kwargs):
        calls["decode"] += 1
        raise AssertionError("decode during reorder")

    def forbidden_prepare(*args, **kwargs):
        calls["prepare"] += 1
        raise AssertionError("prepare during reorder")

    monkeypatch.setattr(manager, "request", forbidden_request)
    monkeypatch.setattr(workers, "decode_image", forbidden_decode)
    monkeypatch.setattr(workers, "prepare_page", forbidden_prepare)
    monkeypatch.setattr(converter, "decode_image", forbidden_decode)
    monkeypatch.setattr(converter, "prepare_page", forbidden_prepare)

    mime = _mime_for_uids(model, ["u2"])
    drop = _perform_drag(view, mime, _point_in_card(view, 0, 0.25))
    QApplication.processEvents()
    assert drop.isAccepted()
    assert model.uids() == ["u2", "u0", "u1"]
    assert [item.uid for item in model.items()] == ["u2", "u0", "u1"]
    assert model.item_for_uid("u0") is a
    assert model.item_for_uid("u1") is b
    assert model.item_for_uid("u2") is c
    assert window.target_uids() == ["u2", "u0", "u1"]
    assert [grid.delegate.index_text(row) for row in range(3)] == ["#1", "#2", "#3"]
    assert grid.delegate.badge_text(b) == "已处理"
    assert grid.delegate.badge_text(a) == "原图"
    for item in items:
        assert _field_snapshot(item) == snapshots[item.uid]
        assert _disk_snapshot(item.source_path) == disk_before[item.uid]
    assert sorted(path.name for path in a.source_path.parent.iterdir()) == listing_before
    assert calls == {"request": 0, "decode": 0, "prepare": 0}
    assert manager.pending_count() == 0
    assert set(manager.cache.keys()) == cache_keys_before
    assert manager.cache_bytes == cache_bytes_before
    assert {key[0] for key in manager.cache.keys()} == {"u0", "u1", "u2"}
    assert window.status_bar.total_label.text() == "共 3 张"
    assert window.status_bar.selected_label.text() == "选中 0"
    assert grid.empty_state.isHidden()
    assert view.drag_source_uids == set()
    assert view.drop_target is None


def test_reorder_preserves_zoom_selection_status_and_thumbnail_cache(
    qtbot, make_window, monkeypatch
):
    window, _items = make_window(5)
    grid = window.grid
    view = grid.view
    model = window.image_model
    manager = window.thumbnails
    assert grid.zoom_by_steps(2) == 194
    assert grid.cell_width == 194
    assert window.status_bar.zoom_label.text() == "缩略图 194 px"
    columns_before = grid.columns
    grid_size_before = grid.grid_size
    cell_width_before = grid.cell_width

    selection = grid.selection_model
    selection.select(model.index(1, 0), QItemSelectionModel.SelectionFlag.Select)
    selection.select(model.index(3, 0), QItemSelectionModel.SelectionFlag.Select)
    assert grid.selected_uids() == ["u1", "u3"]
    assert window.status_bar.total_label.text() == "共 5 张"
    assert window.status_bar.selected_label.text() == "选中 2"
    cache_keys_before = set(manager.cache.keys())

    def forbidden_request(*args, **kwargs):
        raise AssertionError("thumbnail request during reorder")

    monkeypatch.setattr(manager, "request", forbidden_request)

    mime = _mime_for_uids(model, ["u3"])
    drop = _perform_drag(view, mime, _point_in_card(view, 0, 0.25))
    QApplication.processEvents()
    assert drop.isAccepted()
    assert model.uids() == ["u3", "u0", "u1", "u2", "u4"]
    assert set(grid.selected_uids()) == {"u1", "u3"}
    assert len(grid.selected_uids()) == 2
    assert grid.selected_count() == 2
    assert window.status_bar.selected_label.text() == "选中 2"
    assert window.status_bar.total_label.text() == "共 5 张"
    assert grid.cell_width == cell_width_before == 194
    assert grid.columns == columns_before
    assert grid.grid_size == grid_size_before
    assert view.gridSize() == grid_size_before
    assert grid.delegate.cell_width == 194
    assert window.status_bar.zoom_label.text() == "缩略图 194 px"
    assert grid.empty_state.isHidden()
    assert manager.pending_count() == 0
    assert set(manager.cache.keys()) == cache_keys_before


def test_start_drag_uses_only_pressed_item_when_multiple_selected(qtbot, make_window, monkeypatch):
    window, _items = make_window(3)
    grid = window.grid
    view = grid.view
    model = window.image_model
    delegate = grid.delegate
    selection = grid.selection_model
    select = QItemSelectionModel.SelectionFlag.Select
    selection.select(model.index(0, 0), select)
    selection.select(model.index(1, 0), select)
    assert grid.selected_uids() == ["u0", "u1"]

    pos_row1 = _card_rect(view, 1).center().toPoint()
    qtbot.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=pos_row1)
    selection.select(model.index(0, 0), select)
    selection.select(model.index(1, 0), select)
    assert view.pressed_index.row() == 1
    assert grid.selected_uids() == ["u0", "u1"]

    captured: dict[str, object] = {}

    def fake_exec(drag):
        mime = drag.mimeData()
        captured["formats"] = list(mime.formats())
        captured["uids"] = ImageListModel.decode_uids(mime)
        captured["source_uids"] = set(view.drag_source_uids)
        captured["delegate_sources"] = set(delegate.drag_source_uids)
        return Qt.DropAction.MoveAction

    monkeypatch.setattr(view, "_exec_drag", fake_exec)
    view.startDrag(Qt.DropAction.MoveAction)
    assert captured["formats"] == [ITEM_UIDS_MIME]
    assert captured["uids"] == ["u1"]
    assert captured["source_uids"] == {"u1"}
    assert captured["delegate_sources"] == {"u1"}
    assert view.drag_source_uids == set()
    assert delegate.drag_source_uids == set()
    assert model.uids() == ["u0", "u1", "u2"]


def test_order_changed_updates_status_bar_and_keeps_selection(qtbot, make_window):
    window, _items = make_window(3)
    grid = window.grid
    view = grid.view
    model = window.image_model
    grid.selection_model.select(model.index(1, 0), QItemSelectionModel.SelectionFlag.Select)
    assert grid.selected_uids() == ["u1"]
    assert window.status_bar.total_label.text() == "共 3 张"
    assert window.status_bar.selected_label.text() == "选中 1"
    changes: list[list[str]] = []
    model.orderChanged.connect(lambda: changes.append(model.uids()))

    mime = _mime_for_uids(model, ["u2"])
    drop = _perform_drag(view, mime, _point_in_card(view, 0, 0.25))
    assert drop.isAccepted()
    assert changes == [["u2", "u0", "u1"]]
    assert window.image_model.uids() == ["u2", "u0", "u1"]
    assert window.grid.selected_uids() == ["u1"]
    assert window.status_bar.total_label.text() == "共 3 张"
    assert window.status_bar.selected_label.text() == "选中 1"


def test_delegate_paints_drag_source_opacity_and_drop_indicator_from_tokens():
    assert theme.DRAG_SOURCE_OPACITY == 0.45
    assert theme.DRAG_INDICATOR_COLOR == theme.ACCENT == "#007AFF"
    assert theme.DRAG_INDICATOR_GLOW_COLOR == "rgba(0,122,255,0.18)"
    assert theme.DRAG_INDICATOR_OFFSET == 3
    assert theme.INDICATOR_WIDTH == 3
    assert theme.DRAG_INDICATOR_GLOW_WIDTH == 3
    assert theme.DRAG_INDICATOR_RADIUS == theme.RADIUS_PILL

    model = ImageListModel()
    model.append_items([_item("a", Path("a.png"))])
    index = model.index(0, 0)
    delegate = ThumbnailDelegate(None)
    delegate.set_cell_size(160, 196)

    def render(*, source: bool = False, indicator=None) -> QImage:
        image = QImage(360, 300, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(0)
        painter = QPainter(image)
        try:
            option = QStyleOptionViewItem()
            option.rect = QRect(30, 30, 160 + theme.CELL_GAP, 196 + theme.CELL_GAP)
            delegate.set_drag_source_uids({"a"} if source else set())
            if indicator is None:
                delegate.clear_drop_indicator()
            else:
                delegate.set_drop_indicator(*indicator)
            delegate.paint(painter, option, index)
        finally:
            painter.end()
        return image

    plain = render()
    dragged = render(source=True)
    surface_x = 30 + 160 - 5
    surface_y = 30 + 50
    assert plain.pixelColor(surface_x, surface_y).alpha() == 255
    dragged_alpha = dragged.pixelColor(surface_x, surface_y).alpha()
    assert 0 < dragged_alpha < 255

    plain_below = plain.pixelColor(30 + 80, 231)
    below = render(indicator=(0, True))
    indicator_pixel = below.pixelColor(30 + 80, 231)
    assert plain_below.alpha() == 0
    assert indicator_pixel.alpha() == 255
    assert indicator_pixel.blue() > indicator_pixel.red()
    above = render(indicator=(0, False))
    assert not above.isNull()
    delegate.clear_drop_indicator()
    assert delegate.drop_indicator is None


def test_hundred_items_reorder_is_recorded_and_reuses_thumbnails(qtbot, make_window, monkeypatch):
    window, items = make_window(100, size=(1280, 800))
    grid = window.grid
    view = grid.view
    model = window.image_model
    manager = window.thumbnails
    assert len(items) == 100
    assert model.rowCount() == 100
    assert manager.cache_count() >= 100
    cache_keys_before = set(manager.cache.keys())

    calls = {"request": 0, "decode": 0, "prepare": 0}

    def forbidden_request(*args, **kwargs):
        calls["request"] += 1
        raise AssertionError("thumbnail request during reorder")

    def forbidden_decode(*args, **kwargs):
        calls["decode"] += 1
        raise AssertionError("decode during reorder")

    def forbidden_prepare(*args, **kwargs):
        calls["prepare"] += 1
        raise AssertionError("prepare during reorder")

    monkeypatch.setattr(manager, "request", forbidden_request)
    monkeypatch.setattr(workers, "decode_image", forbidden_decode)
    monkeypatch.setattr(workers, "prepare_page", forbidden_prepare)
    monkeypatch.setattr(converter, "decode_image", forbidden_decode)
    monkeypatch.setattr(converter, "prepare_page", forbidden_prepare)

    times_ms: list[float] = []
    for _ in range(4):
        drag_uid = model.uids()[-1]
        mime = _mime_for_uids(model, [drag_uid])
        pos = _point_in_card(view, 0, 0.25)
        start = time.perf_counter()
        enter = _drag_enter(view, mime, pos)
        move = _drag_move(view, mime, pos)
        drop = _drop(view, mime, pos)
        QApplication.processEvents()
        view.viewport().repaint()
        times_ms.append((time.perf_counter() - start) * 1000.0)
        assert enter.isAccepted() and move.isAccepted() and drop.isAccepted()
        assert model.uids()[0] == drag_uid
        assert model.rowCount() == 100

    assert calls == {"request": 0, "decode": 0, "prepare": 0}
    assert manager.pending_count() == 0
    assert set(manager.cache.keys()) == cache_keys_before
    assert view.drag_source_uids == set()
    assert view.drop_target is None
    assert grid.delegate.drag_source_uids == set()
    assert grid.delegate.drop_indicator is None
    assert grid.cell_width == theme.CELL_DEFAULT
    assert window.status_bar.total_label.text() == "共 100 张"
    print("100-item reorder ms:", [round(value, 2) for value in times_ms])
    assert max(times_ms) < 5000.0
