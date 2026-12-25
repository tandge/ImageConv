"""T-GUI-19 tests: phone-photo optimisation in the GUI process flow (FR-31, AC-47).

All tests run under the offscreen Qt platform via pytest-qt; sample images are
synthesised at runtime by the conftest fixtures (no binaries committed) and
waits use qtbot.waitUntil only.  The phone checkbox is the ninth panel group:
one checkbox, no sub-options, default unchecked, freely combinable with every
other switch.  Execution goes through the ordinary background ProcessTask /
core prepare_page pipeline; degraded phone results use the existing DEGRADED
badge/detail surfaces without a modal error, and restore returns the item to
its source state.
"""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path

import pytest
from PySide6.QtCore import QItemSelectionModel
from PySide6.QtGui import QImage
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QRadioButton,
    QSpinBox,
)

from imgconv.core import converter, phoneops
from imgconv.core.preprocess import ALPHA_MODES, flatten_alpha, normalize_color_mode
from imgconv.gui import dialogs, strings, theme, workers
from imgconv.gui.main_window import MainWindow
from imgconv.gui.models import (
    ImageItem,
    ItemStatus,
    ProcessParams,
    format_process_degraded,
    format_process_summary,
    opts_from_params,
)
from imgconv.gui.thumbnails import ThumbnailManager, dpr_bucket
from imgconv.gui.workers import (
    ProcessBatchResult,
    ProcessResult,
    ProcessTarget,
    ProcessTask,
)

_TIMEOUT_MS = 8000


# --- helpers -----------------------------------------------------------------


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


def _wait_process_done(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(
        lambda: not window._process_running
        and not window._active_process_tasks
        and window.status_bar.progress_container.isHidden(),
        timeout=_TIMEOUT_MS,
    )


def _wait_thumbnails_idle(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(lambda: not window.thumbnails.pending_keys, timeout=_TIMEOUT_MS)


def _qimage_rgb_bytes(image: QImage) -> bytes:
    rgb = image.convertToFormat(QImage.Format.Format_RGB888)
    width, height = rgb.width(), rgb.height()
    raw = bytes(rgb.constBits())
    stride = rgb.bytesPerLine()
    return b"".join(raw[row * stride : row * stride + width * 3] for row in range(height))


def _expected_rgb_bytes(src: Path, params: ProcessParams) -> tuple[bytes, int, int]:
    page, _steps = converter.prepare_page(src, opts_from_params(params))
    try:
        page = normalize_color_mode(page)
        if page.mode in ALPHA_MODES:
            page = flatten_alpha(page, (255, 255, 255))
        if page.mode != "RGB":
            page = page.convert("RGB")
        width, height = page.size
        return page.tobytes("raw", "RGB"), width, height
    finally:
        close = getattr(page, "close", None)
        if callable(close):
            close()


def _run_task_sync(task: ProcessTask) -> tuple[list[ProcessResult], ProcessBatchResult]:
    items: list[ProcessResult] = []
    finished: list[ProcessBatchResult] = []
    task.signals.item_done.connect(lambda _uid, _rev, payload: items.append(payload))
    task.signals.finished.connect(finished.append)
    task.run()
    assert len(finished) == 1
    return items, finished[0]


def _file_snapshot(path: Path) -> tuple[int, int, str]:
    stat = path.stat()
    return (stat.st_size, stat.st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())


def _expected_degraded(src: Path, params: ProcessParams) -> list[str]:
    page, steps = converter.prepare_page(src, opts_from_params(params))
    page.close()
    return [f"{step.name}:{step.detail}" for step in steps if step.status == "detect-failed"]


@pytest.fixture
def window(qtbot):
    win = MainWindow()
    qtbot.addWidget(win)
    win.resize(1000, 700)
    win.show()
    qtbot.waitUntil(win.isVisible, timeout=3000)
    yield win
    win.thumbnails.shutdown(3000)


@pytest.fixture
def dialog(qtbot):
    dlg = dialogs.ImageProcessDialog()
    qtbot.addWidget(dlg)
    return dlg


# --- process panel: ninth group, single checkbox, no sub-options ------------


def test_process_dialog_phone_is_ninth_single_checkbox_group_default_unchecked(dialog):
    assert strings.STRINGS["dialog.process.opt.phone"] == "手机照片优化"
    assert dialog.phone_check.text() == "手机照片优化"
    assert dialog.phone_check.objectName() == "processPhoneCheck"
    assert isinstance(dialog.phone_check, QCheckBox)
    assert dialog.phone_check.isChecked() is False
    assert dialog.phone_check.isEnabled() is True

    group = dialog.phone_check.parentWidget()
    assert group is not None
    body_layout = dialog.body.layout()
    widgets = [body_layout.itemAt(i).widget() for i in range(body_layout.count())]
    separators = [w for w in widgets if w is not None and w.objectName() == "processSeparator"]
    groups = [w for w in widgets if w is not None and w.objectName() != "processSeparator"]
    assert len(groups) == 9
    assert len(separators) == 8
    assert groups[-1] is group

    # The ninth group is exactly one checkbox: no sub-options, combos, radios
    # or spin boxes, and no phone-specific extra options.
    assert group.layout().count() == 1
    assert group.layout().itemAt(0).widget() is dialog.phone_check
    assert group.findChildren(QCheckBox) == [dialog.phone_check]
    assert group.findChildren(QComboBox) == []
    assert group.findChildren(QRadioButton) == []
    assert group.findChildren(QSpinBox) == []

    assert dialog.build_params() == ProcessParams()
    assert ProcessParams().phone_optimize is False
    assert ProcessParams().any_enabled() is False
    assert opts_from_params(ProcessParams()).phone_optimize is False
    assert converter.ConvertOptions().phone_optimize is False


def test_process_dialog_phone_toggles_independently_and_builds_params(dialog):
    emitted: list[ProcessParams] = []
    dialog.execute_requested.connect(emitted.append)

    dialog.phone_check.setChecked(True)
    assert dialog.no_op_label.isHidden()
    assert dialog.execute_button.isEnabled()
    assert dialog.build_params() == ProcessParams(phone_optimize=True)
    assert opts_from_params(dialog.build_params()).phone_optimize is True
    dialog.execute_button.click()
    assert emitted[-1] == ProcessParams(phone_optimize=True)
    assert opts_from_params(emitted[-1]).phone_optimize is True

    # Combine with every other group at once; phone maps 1:1 without owning
    # any sub-option.
    dialog.perspective_check.setChecked(True)
    dialog.rotate_check.setChecked(True)
    dialog.rotate_90_radio.setChecked(True)
    dialog.deskew_check.setChecked(True)
    dialog.trim_check.setChecked(True)
    dialog.brightness_check.setChecked(True)
    dialog.brightness_manual_radio.setChecked(True)
    dialog.brightness_spin.lineEdit().setText("25")
    dialog.contrast_check.setChecked(True)
    dialog.contrast_auto_radio.setChecked(True)
    dialog.grayscale_check.setChecked(True)
    dialog.bw_check.setChecked(True)
    dialog.dpi_chips[300].click()
    dialog.phone_check.setChecked(True)
    dialog.execute_button.click()
    combined = emitted[-1]
    assert combined == ProcessParams(
        perspective=True,
        orient="90",
        deskew=True,
        trim=True,
        brightness=25,
        contrast="auto",
        grayscale=True,
        bw=True,
        phone_optimize=True,
        dpi=300,
    )
    opts = opts_from_params(combined)
    assert (
        opts.perspective,
        opts.orient,
        opts.deskew,
        opts.trim,
        opts.brightness,
        opts.contrast,
        opts.grayscale,
        opts.bw,
        opts.phone_optimize,
        opts.dpi,
    ) == (True, "90", True, True, 25, "auto", True, True, True, 300)

    # Turning phone off leaves every other option intact and vice versa.
    dialog.phone_check.setChecked(False)
    without_phone = dialog.build_params()
    assert without_phone.phone_optimize is False
    assert (
        without_phone.perspective,
        without_phone.orient,
        without_phone.deskew,
        without_phone.trim,
        without_phone.brightness,
        without_phone.contrast,
        without_phone.grayscale,
        without_phone.bw,
        without_phone.dpi,
    ) == (True, "90", True, True, 25, "auto", True, True, 300)
    assert opts_from_params(without_phone).phone_optimize is False
    assert combined.phone_optimize is True

    dialog.phone_check.setChecked(True)
    for name in (
        "perspective_check",
        "rotate_check",
        "deskew_check",
        "trim_check",
        "brightness_check",
        "contrast_check",
        "grayscale_check",
        "bw_check",
        "dpi_check",
    ):
        checkbox = getattr(dialog, name)
        original = checkbox.isChecked()
        checkbox.setChecked(not original)
        assert dialog.phone_check.isChecked() is True
        assert dialog.build_params().phone_optimize is True
        checkbox.setChecked(original)
    assert dialog.build_params().phone_optimize is True
    assert opts_from_params(dialog.build_params()).phone_optimize is True


# --- selected scope: background execution, progress, live thumbnails, restore


def test_phone_selected_scope_runs_in_background_with_progress_thumbnails_restore(
    qtbot,
    window,
    tmp_path,
    monkeypatch,
    make_phone_document_photo,
    make_phone_crisp_page,
):
    doc_a = make_phone_document_photo()
    crisp_b = make_phone_crisp_page()
    doc_c = make_phone_document_photo()
    snapshot = {path: _file_snapshot(path) for path in (doc_a, crisp_b, doc_c)}
    items = [
        _item("uid-a", doc_a),
        _item("uid-b", crisp_b),
        _item("uid-c", doc_c),
    ]
    window.image_model.append_items(items)
    qtbot.waitUntil(lambda: window.grid.item_count() == 3, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)

    main_thread = threading.get_ident()
    entered = threading.Event()
    release = threading.Event()
    prepare_calls: list[tuple[int, Path, converter.ConvertOptions]] = []
    original_prepare = workers.prepare_page

    def blocking_prepare(src, opts):
        prepare_calls.append((threading.get_ident(), Path(src), opts))
        if len(prepare_calls) == 1:
            entered.set()
            release.wait(timeout=10)
        return original_prepare(src, opts)

    phone_calls: list[tuple[str, tuple[int, int], str, tuple[int, int]]] = []
    original_phone = phoneops.apply_phone_pipeline

    def spy_phone(img):
        out, steps = original_phone(img)
        phone_calls.append((img.mode, img.size, out.mode, out.size))
        return out, steps

    monkeypatch.setattr(workers, "prepare_page", blocking_prepare)
    monkeypatch.setattr(phoneops, "apply_phone_pipeline", spy_phone)

    _select_rows(window, 0, 2)
    qtbot.waitUntil(lambda: window.grid.selected_uids() == ["uid-a", "uid-c"], timeout=2000)
    process_dialog = window.process_dialog
    window.actions["menu.process.settings"].trigger()
    qtbot.waitUntil(process_dialog.isVisible, timeout=3000)
    assert process_dialog.scope_label.text() == strings.get("dialog.process.scope.selected", n=2)
    assert process_dialog.phone_check.isChecked() is False
    process_dialog.phone_check.setChecked(True)
    process_dialog.execute_button.click()
    qtbot.waitUntil(entered.is_set, timeout=_TIMEOUT_MS)
    try:
        assert len(prepare_calls) == 1
        ident, src, opts = prepare_calls[0]
        assert ident != main_thread
        assert src == doc_a
        assert opts.phone_optimize is True
        assert opts == opts_from_params(ProcessParams(phone_optimize=True))
        assert window.batch_pool.maxThreadCount() == workers.BATCH_POOL_MAX_THREADS == 1
        assert window.batch_pool.activeThreadCount() >= 1
        assert window._process_running is True
        assert len(window._active_process_tasks) == 1
        assert process_dialog.is_running is True
        assert not process_dialog.progress_container.isHidden()
        assert process_dialog.execute_button.isEnabled() is False
        assert process_dialog.execute_button.text() == strings.STRINGS["dialog.process.executing"]
        assert process_dialog.cancel_button.isEnabled() is False
        assert process_dialog.title_close_button.isEnabled() is False
        assert window.grid.running_uids == {"uid-a", "uid-c"}
        assert process_dialog.result_container.isHidden()
    finally:
        release.set()

    qtbot.waitUntil(lambda: len(prepare_calls) == 2, timeout=_TIMEOUT_MS)
    _wait_process_done(qtbot, window)
    qtbot.waitUntil(
        lambda: all(
            item.state_rev == 1
            for item in (
                window.image_model.item_for_uid("uid-a"),
                window.image_model.item_for_uid("uid-c"),
            )
        ),
        timeout=_TIMEOUT_MS,
    )
    _wait_thumbnails_idle(qtbot, window)

    assert [call[1] for call in prepare_calls] == [doc_a, doc_c]
    assert all(call[0] != main_thread for call in prepare_calls)
    assert all(call[2].phone_optimize is True for call in prepare_calls)
    assert len(phone_calls) == 2
    assert all(
        in_mode == "RGB" and in_size == (360, 460) and out_mode == "L" and out_size == (240, 360)
        for in_mode, in_size, out_mode, out_size in phone_calls
    )

    dpr = dpr_bucket(float(window.grid.view.devicePixelRatioF()))
    delegate = window.grid.delegate
    for uid in ("uid-a", "uid-c"):
        item = window.image_model.item_for_uid(uid)
        assert item is not None
        assert item.status is ItemStatus.PROCESSED
        assert item.state_rev == 1
        assert item.params == ProcessParams(phone_optimize=True)
        assert item.degraded_steps == []
        assert item.error is None
        assert delegate.badge_text(item) == strings.STRINGS["grid.badge.processed"]
        assert delegate.tooltip_for(item) == item.display_name
        processed_key = ThumbnailManager.processed_key(uid, 1, dpr)
        assert processed_key in window.thumbnails.cache
        pixmap = window.thumbnails.get(processed_key)
        assert pixmap is not None and not pixmap.isNull()

    untouched = window.image_model.item_for_uid("uid-b")
    assert untouched is not None
    assert untouched.status is ItemStatus.ORIGINAL
    assert untouched.state_rev == 0
    assert untouched.params is None
    assert untouched.degraded_steps == []
    assert untouched.error is None
    assert ThumbnailManager.processed_key("uid-b", 1, dpr) not in window.thumbnails.cache

    assert window.grid.running_uids == set()
    assert process_dialog.is_running is False
    assert process_dialog.summary_label.text() == format_process_summary(2, 0, 0)
    assert theme.GREEN_TEXT in process_dialog.summary_label.styleSheet()
    assert window.notice_bar.level == "success"
    assert QApplication.activeModalWidget() is None
    assert {path: _file_snapshot(path) for path in snapshot} == snapshot

    # Restore returns both processed rows to the source view and drops their
    # processed thumbnails; the unselected row is untouched.
    window.actions["menu.restore.all"].trigger()
    _wait_thumbnails_idle(qtbot, window)
    for uid in ("uid-a", "uid-c"):
        item = window.image_model.item_for_uid(uid)
        assert item is not None
        assert item.status is ItemStatus.ORIGINAL
        assert item.params is None
        assert item.degraded_steps == []
        assert item.error is None
        assert item.state_rev == 2
        assert delegate.badge_text(item) == strings.STRINGS["grid.badge.original"]
        assert ThumbnailManager.processed_key(uid, 1, dpr) not in window.thumbnails.cache
    assert untouched.state_rev == 0
    assert {path: _file_snapshot(path) for path in snapshot} == snapshot
    process_dialog.hide()


# --- all scope: degraded phone results use existing DEGRADED surfaces -------


def test_phone_all_scope_degraded_badges_details_without_modal_and_restore(
    qtbot,
    window,
    tmp_path,
    make_phone_blank,
    make_phone_defocused,
):
    blank = make_phone_blank()
    defocused = make_phone_defocused()
    params = ProcessParams(phone_optimize=True)
    expected = {
        "uid-blank": _expected_degraded(blank, params),
        "uid-defocused": _expected_degraded(defocused, params),
    }
    assert expected["uid-blank"] and expected["uid-blank"][0].startswith("phone:")
    assert "页面定位:未检出文档边界" in expected["uid-blank"][0]
    assert "锐化:严重失焦" in expected["uid-blank"][0]
    assert expected["uid-defocused"] and expected["uid-defocused"][0].startswith("phone:")
    assert "锐化:严重失焦" in expected["uid-defocused"][0]

    items = [
        _item("uid-blank", blank),
        _item("uid-defocused", defocused),
    ]
    window.image_model.append_items(items)
    qtbot.waitUntil(lambda: window.grid.item_count() == 2, timeout=3000)
    _wait_thumbnails_idle(qtbot, window)

    process_dialog = window.process_dialog
    window.actions["menu.process.settings"].trigger()
    qtbot.waitUntil(process_dialog.isVisible, timeout=3000)
    assert process_dialog.scope_label.text() == strings.get("dialog.process.scope.all", n=2)
    process_dialog.phone_check.setChecked(True)
    process_dialog.execute_button.click()
    _wait_process_done(qtbot, window)
    qtbot.waitUntil(lambda: all(item.state_rev == 1 for item in items), timeout=_TIMEOUT_MS)
    _wait_thumbnails_idle(qtbot, window)

    dpr = dpr_bucket(float(window.grid.view.devicePixelRatioF()))
    delegate = window.grid.delegate
    for item in items:
        steps = expected[item.uid]
        assert item.status is ItemStatus.DEGRADED
        assert item.state_rev == 1
        assert item.params == params
        assert item.degraded_steps == steps
        assert item.error is None
        assert delegate.badge_text(item) == strings.STRINGS["grid.badge.degraded"]
        assert delegate.tooltip_for(item) == (
            item.display_name + "\n" + strings.get("grid.tooltip.degraded", steps=", ".join(steps))
        )
        assert ThumbnailManager.processed_key(item.uid, 1, dpr) in window.thumbnails.cache

    summary = format_process_summary(0, 2, 0)
    expected_lines = [
        format_process_degraded(index, item.display_name, ", ".join(expected[item.uid]))
        for index, item in enumerate(items, start=1)
    ]
    assert process_dialog.summary_label.text() == summary
    assert theme.ORANGE_TEXT in process_dialog.summary_label.styleSheet()
    assert not process_dialog.result_container.isHidden()
    assert process_dialog.details_label.text().splitlines() == expected_lines
    assert not process_dialog.details_scroll.isHidden()
    notice = window.notice_bar
    assert notice.level == "warning"
    assert notice.message_label.text().splitlines() == [summary, *expected_lines]
    assert not notice.isHidden()
    assert QApplication.activeModalWidget() is None

    window.actions["menu.restore.all"].trigger()
    _wait_thumbnails_idle(qtbot, window)
    for item in items:
        assert item.status is ItemStatus.ORIGINAL
        assert item.params is None
        assert item.degraded_steps == []
        assert item.error is None
        assert item.state_rev == 2
        assert delegate.badge_text(item) == strings.STRINGS["grid.badge.original"]
    process_dialog.hide()


# --- ProcessTask reuses prepare_page / phoneops and is deterministic -------


def test_process_task_phone_reuses_core_and_matches_prepare_page_deterministically(
    tmp_path, monkeypatch, make_phone_document_photo
):
    src = make_phone_document_photo()
    params = ProcessParams(phone_optimize=True)
    expected_opts = opts_from_params(params)
    assert expected_opts.phone_optimize is True
    export_opts = workers.export_options_from_params(params)
    assert export_opts.phone_optimize is True
    assert export_opts.force is True and export_opts.ocr is False
    assert params.copy() == params and params.copy() is not params
    expected_bytes, expected_width, expected_height = _expected_rgb_bytes(src, params)

    prepare_calls: list[tuple[Path, converter.ConvertOptions]] = []
    original_prepare = workers.prepare_page

    def spy_prepare(path, opts):
        prepare_calls.append((Path(path), opts))
        return original_prepare(path, opts)

    phone_calls: list[tuple[str, tuple[int, int], str, tuple[int, int]]] = []
    original_phone = phoneops.apply_phone_pipeline

    def spy_phone(img):
        out, steps = original_phone(img)
        phone_calls.append((img.mode, img.size, out.mode, out.size))
        return out, steps

    monkeypatch.setattr(workers, "prepare_page", spy_prepare)
    monkeypatch.setattr(phoneops, "apply_phone_pipeline", spy_phone)

    snapshots = {path: _file_snapshot(path) for path in (src,)}
    results: list[ProcessResult] = []
    for base_rev in (0, 1):
        target = ProcessTarget("uid-phone", base_rev, src, src.name)
        task = ProcessTask([target], params, dpr=1.0, max_edge=4000)
        items, batch = _run_task_sync(task)
        assert len(items) == 1
        assert batch.total == 1 and batch.success == 1
        assert batch.degraded == 0 and batch.failed == 0 and batch.cancelled is False
        result = items[0]
        assert result.uid == "uid-phone"
        assert result.base_state_rev == base_rev and result.state_rev == base_rev + 1
        assert result.status is ItemStatus.PROCESSED
        assert result.params == params
        assert result.degraded_steps == ()
        assert result.error is None
        assert result.image is not None and not result.image.isNull()
        assert (result.image.width(), result.image.height()) == (
            expected_width,
            expected_height,
        )
        assert _qimage_rgb_bytes(result.image) == expected_bytes
        results.append(result)

    assert _qimage_rgb_bytes(results[0].image) == _qimage_rgb_bytes(results[1].image)
    assert len(prepare_calls) == 2
    for path, opts in prepare_calls:
        assert path == src
        assert opts == expected_opts
        assert opts.phone_optimize is True
    assert len(phone_calls) == 2
    assert phone_calls == [
        ("RGB", (360, 460), "L", (240, 360)),
        ("RGB", (360, 460), "L", (240, 360)),
    ]
    assert {path: _file_snapshot(path) for path in snapshots} == snapshots
