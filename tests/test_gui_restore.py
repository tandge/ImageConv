"""T-GUI-07 tests: restore to source (FR-24 / AC-40).

All tests run under the offscreen Qt platform via pytest-qt; sample images are
generated at runtime with Pillow and waits use ``qtbot.waitUntil`` only (no
real display, system dialogs, network or sleep).  Restoring clears the model
processing state, brings thumbnails back to the source image (cached hit or
asynchronous ``thumb_pool`` rebuild), invalidates stale processed results and
never touches source files, list order, selection or other session state.
"""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QMessageBox

from imgconv.core import converter
from imgconv.gui import strings, workers
from imgconv.gui.main_window import MainWindow
from imgconv.gui.models import (
    ImageItem,
    ImageListModel,
    ItemStatus,
    ProcessParams,
    opts_from_params,
)
from imgconv.gui.thumbnails import ThumbnailManager, dpr_bucket
from imgconv.gui.workers import ProcessBatchResult, ProcessResult, ProcessTarget, ProcessTask

_TIMEOUT_MS = 8000


# --- helpers -----------------------------------------------------------------


def _write_image(
    directory: Path,
    name: str,
    *,
    size: tuple[int, int] = (80, 60),
    color: tuple[int, int, int] = (200, 100, 50),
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


def _dpr(window: MainWindow) -> float:
    return dpr_bucket(float(window.grid.view.devicePixelRatioF()))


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


def _wait_thumbnails_idle(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(lambda: not window.thumbnails.pending_keys, timeout=_TIMEOUT_MS)


def _wait_process_done(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(
        lambda: not window._process_running
        and not window._active_process_tasks
        and not window.thumbnails.pending_keys,
        timeout=_TIMEOUT_MS,
    )


def _qimage_rgb_bytes(image: QImage) -> bytes:
    rgb = image.convertToFormat(QImage.Format.Format_RGB888)
    width, height = rgb.width(), rgb.height()
    raw = bytes(rgb.constBits())
    stride = rgb.bytesPerLine()
    return b"".join(raw[row * stride : row * stride + width * 3] for row in range(height))


def _pixmap_rgb_bytes(pixmap) -> bytes:
    return _qimage_rgb_bytes(pixmap.toImage())


def _source_rgb_bytes(path: Path) -> bytes:
    with Image.open(path) as image:
        return image.convert("RGB").tobytes()


def _file_snapshot(path: Path) -> tuple[int, int, str]:
    stat = path.stat()
    return (
        stat.st_size,
        stat.st_mtime_ns,
        hashlib.sha256(path.read_bytes()).hexdigest(),
    )


def _run_window_item_process(
    window: MainWindow, item: ImageItem, params: ProcessParams
) -> ProcessResult:
    target = ProcessTarget(
        uid=item.uid,
        state_rev=item.state_rev,
        source_path=item.source_path,
        display_name=item.display_name,
        params=item.params.copy() if isinstance(item.params, ProcessParams) else None,
    )
    task = ProcessTask(
        [target],
        params.copy(),
        dpr=_dpr(window),
        max_edge=window.thumbnails.max_edge,
    )
    results: list[ProcessResult] = []
    finished: list[ProcessBatchResult] = []
    task.signals.item_done.connect(lambda _uid, _rev, payload: results.append(payload))
    task.signals.finished.connect(finished.append)
    task.run()
    assert len(results) == 1 and len(finished) == 1
    result = results[0]
    window._on_process_item_done(result.uid, result.state_rev, result)
    return result


@pytest.fixture
def window(qtbot):
    win = MainWindow()
    qtbot.addWidget(win)
    win.resize(1000, 700)
    win.show()
    qtbot.waitUntil(win.isVisible, timeout=3000)
    yield win
    win.thumbnails.shutdown(3000)


# --- model transitions (ARCHITECTURE §10.4 / FR-24) -------------------------


def test_restore_uids_resets_only_processed_rows_without_reset_or_reorder():
    model = ImageListModel()
    clean = _item("u-clean", Path("clean.png"))
    processed = _item(
        "u-proc",
        Path("proc.png"),
        params=ProcessParams(grayscale=True),
        status=ItemStatus.PROCESSED,
        state_rev=2,
    )
    degraded = _item(
        "u-deg",
        Path("deg.png"),
        params=ProcessParams(orient="rotate90"),
        status=ItemStatus.DEGRADED,
        degraded_steps=["orient:detect-failed"],
        state_rev=1,
    )
    failed = _item(
        "u-fail",
        Path("fail.png"),
        status=ItemStatus.FAILED,
        error="decode failed",
        state_rev=3,
    )
    clean2 = _item("u-clean2", Path("clean2.png"), state_rev=4)
    originals = [clean, processed, degraded, failed, clean2]
    model.append_items(originals)

    assert model.restorable_uids(["unknown", "u-clean", "u-deg", "u-proc", "u-fail"]) == [
        "u-proc",
        "u-deg",
        "u-fail",
    ]

    events: list[tuple[int, int, tuple[object, ...]]] = []
    resets: list[bool] = []
    layouts: list[bool] = []
    model.dataChanged.connect(
        lambda top, bottom, roles=None: events.append((top.row(), bottom.row(), tuple(roles or ())))
    )
    model.modelReset.connect(lambda *_: resets.append(True))
    model.layoutChanged.connect(lambda *_: layouts.append(True))

    restored = model.restore_uids(["u-proc", "u-deg", "u-fail", "u-clean", "unknown"])

    expected_roles = (
        Qt.ItemDataRole.DisplayRole,
        Qt.ItemDataRole.ToolTipRole,
        Qt.ItemDataRole.UserRole,
    )
    assert restored == 3
    assert [event[:2] for event in events] == [(1, 1), (2, 2), (3, 3)]
    assert all(event[2] == expected_roles for event in events)
    assert resets == [] and layouts == []
    assert [item is original for item, original in zip(model.items(), originals)] == [True] * 5
    assert model.uids() == ["u-clean", "u-proc", "u-deg", "u-fail", "u-clean2"]

    assert clean.params is None
    assert clean.status is ItemStatus.ORIGINAL
    assert clean.degraded_steps == []
    assert clean.error is None
    assert clean.state_rev == 0
    assert clean2.state_rev == 4

    assert processed.params is None
    assert processed.status is ItemStatus.ORIGINAL
    assert processed.degraded_steps == []
    assert processed.error is None
    assert processed.state_rev == 3

    assert degraded.params is None
    assert degraded.status is ItemStatus.ORIGINAL
    assert degraded.degraded_steps == []
    assert degraded.error is None
    assert degraded.state_rev == 2

    assert failed.params is None
    assert failed.status is ItemStatus.ORIGINAL
    assert failed.degraded_steps == []
    assert failed.error is None
    assert failed.state_rev == 4

    assert model.data(model.index(1, 0), Qt.ItemDataRole.ToolTipRole) == "proc.png"
    assert model.data(model.index(2, 0), Qt.ItemDataRole.ToolTipRole) == "deg.png"
    assert model.data(model.index(3, 0), Qt.ItemDataRole.ToolTipRole) == "fail.png"

    events.clear()
    assert model.restorable_uids(["u-proc", "u-deg", "u-fail"]) == []
    assert model.restore_uids(["u-proc", "u-deg", "u-fail"]) == 0
    assert model.restore_uids([]) == 0
    assert events == [] and resets == [] and layouts == []


# --- restore menu actions and notices (UI-Spec §4.4/§4.7) -------------------


def test_restore_selected_restores_only_selected_and_preserves_session_state(
    qtbot, window, tmp_path, monkeypatch
):
    paths = [
        _write_image(tmp_path, f"img{index}.png", color=(30 + index * 30, 100, 200))
        for index in range(4)
    ]
    item0 = _item(
        "u0",
        paths[0],
        params=ProcessParams(grayscale=True),
        status=ItemStatus.PROCESSED,
        state_rev=1,
    )
    item1 = _item("u1", paths[1])
    item2 = _item(
        "u2",
        paths[2],
        params=ProcessParams(contrast=20),
        status=ItemStatus.DEGRADED,
        degraded_steps=["orient:detect-failed"],
        state_rev=2,
    )
    item3 = _item(
        "u3",
        paths[3],
        params=ProcessParams(bw=True),
        status=ItemStatus.PROCESSED,
        state_rev=5,
    )
    window.image_model.append_items([item0, item1, item2, item3])
    qtbot.waitUntil(lambda: window.grid.item_count() == 4, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)

    window.grid.set_cell_width(200)
    window.process_dialog.perspective_check.setChecked(True)
    window.process_dialog.bw_check.setChecked(True)
    window.actions["menu.ocr.lang.en"].trigger()
    window.ocr_model_dir = tmp_path / "models"
    _select_rows(window, 2, 0, 1)
    qtbot.waitUntil(lambda: window.grid.selected_rows() == [0, 1, 2], timeout=3000)

    order_before = window.image_model.uids()
    items_before = window.image_model.items()
    selection_before = window.grid.selected_rows()
    zoom_before = window.grid.cell_width
    panel_before = window.process_dialog.build_params()
    ocr_lang_before = window.ocr_lang
    ocr_dir_before = window.ocr_model_dir
    file_snapshots = {path: _file_snapshot(path) for path in paths}

    def _forbidden_dialog(*_args, **_kwargs):
        raise AssertionError("restore must not open a confirmation or modal dialog")

    for name in ("information", "question", "warning", "critical", "exec"):
        monkeypatch.setattr(QMessageBox, name, _forbidden_dialog)

    changed: list[tuple[int, int]] = []
    window.image_model.dataChanged.connect(
        lambda top, bottom, _roles=None: changed.append((top.row(), bottom.row()))
    )
    window.actions["menu.restore.selected"].trigger()

    assert changed == [(0, 0), (2, 2)]
    assert window.notice_bar.message_label.text() == strings.get("restore.selected_done", n=2)
    assert window.notice_bar.level in ("info", "success")
    assert window.notice_bar.auto_hide_timer.isActive()
    assert window.notice_bar.isVisible()
    assert QApplication.activeModalWidget() is None

    assert item0.status is ItemStatus.ORIGINAL
    assert item0.params is None and item0.degraded_steps == [] and item0.error is None
    assert item0.state_rev == 2
    assert item2.status is ItemStatus.ORIGINAL
    assert item2.params is None and item2.degraded_steps == [] and item2.error is None
    assert item2.state_rev == 3
    assert item1.status is ItemStatus.ORIGINAL and item1.params is None
    assert item1.state_rev == 0
    assert item3.status is ItemStatus.PROCESSED
    assert item3.params == ProcessParams(bw=True)
    assert item3.state_rev == 5

    delegate = window.grid.delegate
    assert delegate.badge_text(item0) == strings.STRINGS["grid.badge.original"]
    assert delegate.badge_text(item2) == strings.STRINGS["grid.badge.original"]
    assert delegate.badge_text(item3) == strings.STRINGS["grid.badge.processed"]
    assert (
        window.image_model.data(window.image_model.index(2, 0), Qt.ItemDataRole.ToolTipRole)
        == item2.display_name
    )

    assert window.image_model.uids() == order_before
    assert all(
        current is original for current, original in zip(window.image_model.items(), items_before)
    )
    assert window.grid.selected_rows() == selection_before
    assert window.grid.cell_width == zoom_before
    assert window.process_dialog.build_params() == panel_before
    assert window.ocr_lang == ocr_lang_before
    assert window.ocr_model_dir == ocr_dir_before
    assert {path: _file_snapshot(path) for path in paths} == file_snapshots

    # Selected rows are now all original while an unselected processed row
    # remains: selecting "restore selected" must not fall back to restoring all.
    changed.clear()
    window.actions["menu.restore.selected"].trigger()
    assert changed == []
    assert window.notice_bar.message_label.text() == strings.STRINGS["restore.none"]
    assert window.notice_bar.level == "info"
    assert window.notice_bar.auto_hide_timer.isActive()
    assert item3.status is ItemStatus.PROCESSED and item3.state_rev == 5
    assert item3.params == ProcessParams(bw=True)
    _wait_thumbnails_idle(qtbot, window)


def test_restore_selected_without_selection_restores_all_with_all_notice(qtbot, window, tmp_path):
    paths = [_write_image(tmp_path, f"all{index}.png") for index in range(3)]
    item0 = _item(
        "a0",
        paths[0],
        params=ProcessParams(grayscale=True),
        status=ItemStatus.PROCESSED,
        state_rev=1,
    )
    item1 = _item("a1", paths[1])
    item2 = _item(
        "a2",
        paths[2],
        params=ProcessParams(deskew=True),
        status=ItemStatus.DEGRADED,
        degraded_steps=["deskew:fallback"],
        state_rev=3,
    )
    window.image_model.append_items([item0, item1, item2])
    qtbot.waitUntil(lambda: window.grid.item_count() == 3, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)
    window.grid.clear_selection()
    assert window.grid.selected_uids() == []

    window.actions["menu.restore.selected"].trigger()

    assert window.notice_bar.message_label.text() == strings.STRINGS["restore.all_done"]
    assert window.notice_bar.level in ("info", "success")
    assert item0.status is ItemStatus.ORIGINAL and item0.params is None
    assert item0.state_rev == 2
    assert item1.status is ItemStatus.ORIGINAL and item1.params is None
    assert item1.state_rev == 0
    assert item2.status is ItemStatus.ORIGINAL and item2.params is None
    assert item2.degraded_steps == []
    assert item2.state_rev == 4
    _wait_thumbnails_idle(qtbot, window)


def test_restore_all_original_items_is_noop_and_shows_info_notice(
    qtbot, window, tmp_path, monkeypatch
):
    path = _write_image(tmp_path, "original.png")
    item = _item("u-original", path)
    window.image_model.append_items([item])
    qtbot.waitUntil(lambda: window.grid.item_count() == 1, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)

    def _forbidden_dialog(*_args, **_kwargs):
        raise AssertionError("restore must not open a confirmation or modal dialog")

    for name in ("information", "question", "warning", "critical", "exec"):
        monkeypatch.setattr(QMessageBox, name, _forbidden_dialog)

    changed: list[tuple[int, int]] = []
    window.image_model.dataChanged.connect(
        lambda top, bottom, _roles=None: changed.append((top.row(), bottom.row()))
    )
    for key in ("menu.restore.selected", "menu.restore.all"):
        window.actions[key].trigger()
        assert changed == []
        assert item.params is None
        assert item.status is ItemStatus.ORIGINAL
        assert item.degraded_steps == [] and item.error is None
        assert item.state_rev == 0
        assert window.notice_bar.message_label.text() == strings.STRINGS["restore.none"]
        assert window.notice_bar.level == "info"
        assert window.notice_bar.auto_hide_timer.isActive()
        assert window.notice_bar.isVisible()
        assert QApplication.activeModalWidget() is None


def test_restore_notices_auto_hide_after_injected_timeout(qtbot, tmp_path):
    win = MainWindow(notice_auto_hide_ms=60)
    qtbot.addWidget(win)
    win.resize(1000, 700)
    win.show()
    qtbot.waitUntil(win.isVisible, timeout=3000)
    try:
        path = _write_image(tmp_path, "auto.png")
        item = _item(
            "u-auto",
            path,
            params=ProcessParams(grayscale=True),
            status=ItemStatus.PROCESSED,
            state_rev=1,
        )
        win.image_model.append_items([item])
        qtbot.waitUntil(lambda: win.grid.item_count() == 1, timeout=3000)
        _wait_thumbnails_idle(qtbot, win)

        win.actions["menu.restore.all"].trigger()
        assert win.notice_bar.message_label.text() == strings.STRINGS["restore.all_done"]
        assert win.notice_bar.level in ("info", "success")
        assert win.notice_bar.auto_hide_timer.isActive()
        assert win.notice_bar.isVisible()
        qtbot.waitUntil(win.notice_bar.isHidden, timeout=2000)
        assert not win.notice_bar.auto_hide_timer.isActive()

        win.actions["menu.restore.all"].trigger()
        assert win.notice_bar.message_label.text() == strings.STRINGS["restore.none"]
        assert win.notice_bar.level == "info"
        assert win.notice_bar.auto_hide_timer.isActive()
        assert win.notice_bar.isVisible()
        qtbot.waitUntil(win.notice_bar.isHidden, timeout=2000)
        assert not win.notice_bar.auto_hide_timer.isActive()
    finally:
        win.thumbnails.shutdown(3000)


# --- thumbnail source return, cache invalidation and pixel equality ---------


def test_restore_returns_to_cached_source_thumbnail_and_export_uses_source(qtbot, window, tmp_path):
    path = _write_image(tmp_path, "hit.png", color=(40, 130, 220))
    item = _item("u-hit", path)
    window.image_model.append_items([item])
    qtbot.waitUntil(lambda: window.grid.item_count() == 1, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)

    dpr = _dpr(window)
    source_key = ThumbnailManager.source_key(item.uid, dpr)
    assert source_key in window.thumbnails.cache
    source_pixmap = window.thumbnails.get(source_key)
    assert source_pixmap is not None
    assert _pixmap_rgb_bytes(source_pixmap) == _source_rgb_bytes(path)

    processed = _run_window_item_process(window, item, ProcessParams(grayscale=True))
    processed_key = ThumbnailManager.processed_key(item.uid, processed.state_rev, dpr)
    assert processed_key in window.thumbnails.cache
    assert source_key in window.thumbnails.cache
    processed_pixmap = window.thumbnails.get(processed_key)
    assert processed_pixmap is not None
    assert _pixmap_rgb_bytes(processed_pixmap) != _source_rgb_bytes(path)
    source_snapshot = _file_snapshot(path)

    window.actions["menu.restore.all"].trigger()

    assert item.status is ItemStatus.ORIGINAL and item.params is None
    assert item.state_rev == 2
    assert processed_key not in window.thumbnails.cache
    assert source_key in window.thumbnails.cache
    assert window.thumbnails.pending_count() == 0
    restored_pixmap = window.thumbnails.get(source_key)
    assert restored_pixmap is not None
    assert _pixmap_rgb_bytes(restored_pixmap) == _source_rgb_bytes(path)

    assert opts_from_params(item.params) == converter.ConvertOptions()
    export_path = tmp_path / "restored-export.png"
    converter.convert_one(path, export_path, "PNG", opts_from_params(item.params))
    assert _source_rgb_bytes(export_path) == _source_rgb_bytes(path)
    assert _file_snapshot(path) == source_snapshot


def test_restore_without_source_cache_rebuilds_on_thumb_pool_off_ui_thread(
    qtbot, window, tmp_path, monkeypatch
):
    path = _write_image(tmp_path, "rebuild.png", color=(220, 90, 40))
    item = _item(
        "u-rebuild",
        path,
        params=ProcessParams(bw=True),
        status=ItemStatus.PROCESSED,
        state_rev=1,
    )
    window.image_model.append_items([item])
    qtbot.waitUntil(lambda: window.grid.item_count() == 1, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)

    dpr = _dpr(window)
    source_key = ThumbnailManager.source_key(item.uid, dpr)
    old_processed_key = ThumbnailManager.processed_key(item.uid, 1, dpr)
    assert source_key not in window.thumbnails.cache
    assert old_processed_key in window.thumbnails.cache

    started = threading.Event()
    release = threading.Event()
    calls: list[int] = []
    original_decode = workers.decode_image

    def blocking_decode(src, opts):
        calls.append(threading.get_ident())
        started.set()
        release.wait(timeout=5.0)
        return original_decode(src, opts)

    monkeypatch.setattr(workers, "decode_image", blocking_decode)
    try:
        window.actions["menu.restore.all"].trigger()
        assert old_processed_key not in window.thumbnails.cache
        assert item.status is ItemStatus.ORIGINAL
        qtbot.waitUntil(started.is_set, timeout=_TIMEOUT_MS)
        assert source_key in window.thumbnails.pending_keys
        assert source_key not in window.thumbnails.cache
        assert len(calls) == 1
        assert calls[0] != threading.get_ident()
        release.set()
        qtbot.waitUntil(lambda: source_key in window.thumbnails.cache, timeout=_TIMEOUT_MS)
        _wait_thumbnails_idle(qtbot, window)
        pixmap = window.thumbnails.get(source_key)
        assert pixmap is not None
        assert _pixmap_rgb_bytes(pixmap) == _source_rgb_bytes(path)
        assert source_key not in window.thumbnails.failed_keys
    finally:
        release.set()


def test_restore_invalidates_inflight_processed_thumbnail_and_discards_stale(
    qtbot, window, tmp_path, monkeypatch
):
    path = _write_image(tmp_path, "inflight.png", color=(25, 140, 210))
    started = threading.Event()
    release = threading.Event()
    original_prepare = workers.prepare_page

    def blocking_prepare(src, opts):
        started.set()
        release.wait(timeout=5.0)
        return original_prepare(src, opts)

    monkeypatch.setattr(workers, "prepare_page", blocking_prepare)
    item = _item(
        "u-inflight",
        path,
        params=ProcessParams(grayscale=True),
        status=ItemStatus.PROCESSED,
        state_rev=1,
    )
    window.image_model.append_items([item])
    qtbot.waitUntil(lambda: window.grid.item_count() == 1, timeout=3000)
    dpr = _dpr(window)
    stale_key = ThumbnailManager.processed_key("u-inflight", 1, dpr)
    source_key = ThumbnailManager.source_key("u-inflight", dpr)
    ready_events: list[tuple[str, int]] = []
    window.thumbnails.thumbnail_ready.connect(
        lambda uid, rev, _pixmap: ready_events.append((uid, rev))
    )
    try:
        qtbot.waitUntil(started.is_set, timeout=_TIMEOUT_MS)
        assert stale_key in window.thumbnails.pending_keys
        window.actions["menu.restore.all"].trigger()
        assert stale_key not in window.thumbnails.pending_keys
        assert item.status is ItemStatus.ORIGINAL
        assert item.state_rev == 2
        qtbot.waitUntil(lambda: source_key in window.thumbnails.cache, timeout=_TIMEOUT_MS)
        release.set()
        qtbot.waitUntil(lambda: window.thumb_pool.activeThreadCount() == 0, timeout=_TIMEOUT_MS)
        _wait_thumbnails_idle(qtbot, window)
        assert stale_key not in window.thumbnails.cache
        assert stale_key not in window.thumbnails.failed_keys
        assert source_key in window.thumbnails.cache
        assert not any(uid == "u-inflight" and rev == 1 for uid, rev in ready_events)
        pixmap = window.thumbnails.get(source_key)
        assert pixmap is not None
        assert _pixmap_rgb_bytes(pixmap) == _source_rgb_bytes(path)
    finally:
        release.set()


def test_stale_process_result_after_restore_is_discarded(qtbot, window, tmp_path):
    path = _write_image(tmp_path, "stale-process.png")
    item = _item(
        "u-stale-restore",
        path,
        params=ProcessParams(grayscale=True),
        status=ItemStatus.PROCESSED,
        state_rev=1,
    )
    window.image_model.append_items([item])
    qtbot.waitUntil(lambda: window.grid.item_count() == 1, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)
    dpr = _dpr(window)
    old_processed_key = ThumbnailManager.processed_key(item.uid, 1, dpr)

    window.actions["menu.restore.all"].trigger()
    assert item.status is ItemStatus.ORIGINAL and item.params is None
    assert item.state_rev == 2

    changed: list[tuple[int, int]] = []
    window.image_model.dataChanged.connect(
        lambda top, bottom, _roles=None: changed.append((top.row(), bottom.row()))
    )
    image = QImage(4, 4, QImage.Format.Format_RGB888)
    image.fill(Qt.GlobalColor.white)
    stale = ProcessResult(
        uid=item.uid,
        base_state_rev=1,
        state_rev=2,
        index=1,
        display_name=item.display_name,
        status=ItemStatus.PROCESSED,
        params=ProcessParams(bw=True),
        degraded_steps=(),
        error=None,
        image=image,
        dpr=1.0,
    )
    window._on_process_item_done(item.uid, 2, stale)

    assert changed == []
    assert item.status is ItemStatus.ORIGINAL
    assert item.params is None and item.degraded_steps == [] and item.error is None
    assert item.state_rev == 2
    assert old_processed_key not in window.thumbnails.cache
    assert window.thumbnails.get(ThumbnailManager.processed_key(item.uid, 2, dpr)) is None
    assert window._process_results == []
    assert window.grid.delegate.badge_text(item) == strings.STRINGS["grid.badge.original"]
    assert QApplication.activeModalWidget() is None


def test_restore_during_background_process_discards_stale_result(
    qtbot, window, tmp_path, monkeypatch
):
    path = _write_image(tmp_path, "process-inflight.png", color=(60, 160, 90))
    item = _item(
        "u-proc-inflight",
        path,
        params=ProcessParams(grayscale=True),
        status=ItemStatus.PROCESSED,
        state_rev=1,
    )
    window.image_model.append_items([item])
    qtbot.waitUntil(lambda: window.grid.item_count() == 1, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)
    dpr = _dpr(window)
    source_key = ThumbnailManager.source_key(item.uid, dpr)
    old_processed_key = ThumbnailManager.processed_key(item.uid, 1, dpr)

    started = threading.Event()
    release = threading.Event()
    original_prepare = workers.prepare_page

    def blocking_prepare(src, opts):
        started.set()
        release.wait(timeout=5.0)
        return original_prepare(src, opts)

    monkeypatch.setattr(workers, "prepare_page", blocking_prepare)
    try:
        window._start_process(ProcessParams(bw=True))
        qtbot.waitUntil(started.is_set, timeout=_TIMEOUT_MS)
        assert window._process_running
        assert item.uid in window.grid.running_uids

        window.actions["menu.restore.all"].trigger()
        assert item.status is ItemStatus.ORIGINAL and item.params is None
        assert item.state_rev == 2
        assert item.uid not in window.grid.running_uids
        assert window.notice_bar.message_label.text() == strings.STRINGS["restore.all_done"]

        release.set()
        _wait_process_done(qtbot, window)

        assert item.status is ItemStatus.ORIGINAL
        assert item.params is None and item.degraded_steps == [] and item.error is None
        assert item.state_rev == 2
        assert window._process_results == []
        assert window._process_discarded is False
        assert window.process_dialog.is_running is False
        assert window.notice_bar.message_label.text() == strings.STRINGS["restore.all_done"]
        assert window.thumbnails.get(old_processed_key) is None
        assert window.thumbnails.get(ThumbnailManager.processed_key(item.uid, 2, dpr)) is None
        assert source_key in window.thumbnails.cache
        assert window.grid.delegate.badge_text(item) == strings.STRINGS["grid.badge.original"]
        assert QApplication.activeModalWidget() is None
    finally:
        release.set()


def test_process_restore_process_cycle_returns_badge_to_original(qtbot, window, tmp_path):
    path = _write_image(tmp_path, "cycle.png", color=(180, 70, 140))
    item = _item("u-cycle", path)
    window.image_model.append_items([item])
    qtbot.waitUntil(lambda: window.grid.item_count() == 1, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)
    delegate = window.grid.delegate
    assert delegate.badge_text(item) == strings.STRINGS["grid.badge.original"]

    _run_window_item_process(window, item, ProcessParams(grayscale=True))
    assert item.status is ItemStatus.PROCESSED
    assert item.params == ProcessParams(grayscale=True)
    assert item.state_rev == 1
    assert delegate.badge_text(item) == strings.STRINGS["grid.badge.processed"]

    window.actions["menu.restore.all"].trigger()
    assert item.status is ItemStatus.ORIGINAL and item.params is None
    assert item.state_rev == 2
    assert delegate.badge_text(item) == strings.STRINGS["grid.badge.original"]
    assert (
        window.image_model.data(window.image_model.index(0, 0), Qt.ItemDataRole.ToolTipRole)
        == item.display_name
    )

    second = _run_window_item_process(window, item, ProcessParams(bw=True))
    assert second.base_state_rev == 2 and second.state_rev == 3
    assert item.status is ItemStatus.PROCESSED
    assert item.params == ProcessParams(bw=True)
    assert item.state_rev == 3
    assert delegate.badge_text(item) == strings.STRINGS["grid.badge.processed"]

    window.grid.clear_selection()
    window.actions["menu.restore.selected"].trigger()
    assert item.status is ItemStatus.ORIGINAL
    assert item.params is None
    assert item.state_rev == 4
    assert window.notice_bar.message_label.text() == strings.STRINGS["restore.all_done"]
    _wait_thumbnails_idle(qtbot, window)
