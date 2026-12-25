"""T-GUI-06 tests: process panel, background execution and live preview.

All tests run under the offscreen Qt platform via pytest-qt; sample images
are generated at runtime with Pillow, waits use ``qtbot.waitUntil`` /
``qtbot.waitSignal`` only (no real display, system dialogs, network or
sleep).  AC-39: results and pixels must match the core/CLI pipeline for the
same options, while source files are never modified.
"""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import QItemSelectionModel, QPoint, Qt
from PySide6.QtGui import QImage, QIntValidator
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QGraphicsDropShadowEffect,
    QGraphicsOpacityEffect,
)

from imgconv.core import converter, scanops
from imgconv.core.preprocess import ALPHA_MODES, flatten_alpha, normalize_color_mode
from imgconv.gui import dialogs, strings, theme, workers
from imgconv.gui.main_window import MainWindow
from imgconv.gui.models import (
    ImageItem,
    ImageListModel,
    ItemStatus,
    ProcessParams,
    format_process_degraded,
    format_process_failed,
    format_process_summary,
    opts_from_params,
)
from imgconv.gui.thumbnails import THUMBNAIL_MAX_EDGE, ThumbnailManager, dpr_bucket
from imgconv.gui.workers import (
    ProcessBatchResult,
    ProcessResult,
    ProcessTarget,
    ProcessTask,
)

_TIMEOUT_MS = 8000


@pytest.fixture(autouse=True)
def _stub_ocr_orientation(monkeypatch):
    """Keep orient=auto offline/deterministic in process-panel tests."""

    class _NoTextEngine:
        def detect_orientation(self, _img):
            return None

    monkeypatch.setattr(scanops, "get_ocr_engine", lambda *_args, **_kwargs: _NoTextEngine())


# --- helpers -----------------------------------------------------------------


def _write_image(
    directory: Path,
    name: str,
    *,
    size: tuple[int, int] = (80, 60),
    color: tuple[int, int, int] = (200, 100, 50),
    mode: str = "RGB",
) -> Path:
    path = directory / name
    fill = (*color, 255) if mode == "RGBA" else color
    Image.new(mode, size, fill).save(path)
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


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int, str]]:
    snapshot: dict[str, tuple[int, int, str]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            stat = path.stat()
            snapshot[path.relative_to(root).as_posix()] = (
                stat.st_size,
                stat.st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest(),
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


def _wait_process_done(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(
        lambda: not window._process_running
        and not window._active_process_tasks
        and window.status_bar.progress_container.isHidden(),
        timeout=_TIMEOUT_MS,
    )


def _wait_thumbnails_idle(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(
        lambda: not window.thumbnails.pending_keys,
        timeout=_TIMEOUT_MS,
    )


def _qimage_rgb_bytes(image: QImage) -> bytes:
    rgb = image.convertToFormat(QImage.Format.Format_RGB888)
    width, height = rgb.width(), rgb.height()
    raw = bytes(rgb.constBits())
    stride = rgb.bytesPerLine()
    return b"".join(raw[row * stride : row * stride + width * 3] for row in range(height))


def _expected_rgb_bytes(src: Path, params: ProcessParams | None) -> tuple[bytes, int, int]:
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


# --- process panel (UI-Spec §3.2 / §4.5-§4.7) --------------------------------


def test_process_dialog_is_non_modal_panel_with_defaults(dialog):
    assert dialog.isModal() is False
    assert dialog.windowModality() == Qt.WindowModality.NonModal
    assert dialog.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    assert dialog.width() == theme.DIALOG_PROCESS_WIDTH == 380
    assert dialog.panel.width() == 380
    assert isinstance(dialog.panel, QFrame)
    assert dialog.panel.objectName() == "processPanel"
    panel_style = dialog.panel.styleSheet()
    assert theme.MENU_MATERIAL in panel_style
    assert theme.SEP in panel_style
    assert f"border-radius: {theme.DIALOG_PROCESS_RADIUS}px" in panel_style
    shadow = dialog.panel_shadow
    assert isinstance(shadow, QGraphicsDropShadowEffect)
    assert dialog.panel.graphicsEffect() is shadow
    assert shadow.blurRadius() == pytest.approx(float(theme.DIALOG_PROCESS_SHADOW_BLUR))
    assert shadow.offset().y() == pytest.approx(float(theme.DIALOG_PROCESS_SHADOW_OFFSET_Y))
    assert shadow.color().getRgb() == dialogs._qcolor(theme.DIALOG_PROCESS_SHADOW_COLOR).getRgb()

    assert dialog.title_label.text() == strings.STRINGS["dialog.process.title"]
    checkboxes = (
        dialog.perspective_check,
        dialog.rotate_check,
        dialog.deskew_check,
        dialog.trim_check,
        dialog.brightness_check,
        dialog.contrast_check,
        dialog.grayscale_check,
        dialog.bw_check,
        dialog.dpi_check,
        dialog.phone_check,
    )
    assert all(not checkbox.isChecked() for checkbox in checkboxes)
    assert all(checkbox.isEnabled() for checkbox in checkboxes)
    assert dialog.phone_check.text() == strings.STRINGS["dialog.process.opt.phone"]
    assert dialog.phone_check.objectName() == "processPhoneCheck"
    assert dialog.build_params() == ProcessParams()

    # Rotation is four exclusive radios, not a dropdown.
    assert list(dialog.rotate_radios) == ["auto", "90", "180", "270"]
    assert dialog.rotate_auto_radio.text() == strings.STRINGS["dialog.process.opt.rotate.auto"]
    assert dialog.rotate_90_radio.text() == strings.STRINGS["dialog.process.opt.rotate.90"]
    assert dialog.rotate_180_radio.text() == strings.STRINGS["dialog.process.opt.rotate.180"]
    assert dialog.rotate_270_radio.text() == strings.STRINGS["dialog.process.opt.rotate.270"]
    assert dialog.rotate_auto_radio.isChecked()
    assert all(not radio.isEnabled() for radio in dialog.rotate_radios.values())
    assert dialog.findChildren(QComboBox) == [dialog.dpi_combo]

    for check, auto_radio, manual_radio, spin in (
        (
            dialog.brightness_check,
            dialog.brightness_auto_radio,
            dialog.brightness_manual_radio,
            dialog.brightness_spin,
        ),
        (
            dialog.contrast_check,
            dialog.contrast_auto_radio,
            dialog.contrast_manual_radio,
            dialog.contrast_spin,
        ),
    ):
        assert auto_radio.text() == strings.STRINGS["dialog.process.opt.auto"]
        assert manual_radio.text() == strings.STRINGS["dialog.process.opt.manual"]
        assert auto_radio.isChecked() and not manual_radio.isChecked()
        assert not auto_radio.isEnabled() and not manual_radio.isEnabled()
        assert not spin.isEnabled()
        assert check.isChecked() is False
        assert (spin.minimum(), spin.maximum()) == (-100, 100)
        assert spin.lineEdit().text() == "0"
        assert spin.width() == theme.PROCESS_INPUT_WIDTH

    assert dialog.dpi_combo.isEditable()
    assert not dialog.dpi_combo.isEnabled()
    assert [dialog.dpi_combo.itemText(i) for i in range(dialog.dpi_combo.count())] == [
        "100",
        "150",
        "200",
        "300",
        "600",
    ]
    assert dialog.dpi_combo.currentText() == "300"
    validator = dialog.dpi_combo.validator()
    assert isinstance(validator, QIntValidator)
    assert (validator.bottom(), validator.top()) == (1, 2400)
    assert sorted(dialog.dpi_chips) == [100, 150, 200, 300, 600]
    assert all(chip.isEnabled() for chip in dialog.dpi_chips.values())
    assert dialog.bw_hint_label.text() == strings.STRINGS["dialog.process.opt.bw_hint"]
    assert dialog.hint_label.text() == strings.STRINGS["dialog.process.no_op_hint"]
    assert dialog.error_label.isHidden()
    assert dialog.execute_button.isEnabled() is False
    assert dialog.execute_button.text() == strings.STRINGS["dialog.process.execute"]
    execute_shadow = dialog.execute_shadow
    assert isinstance(execute_shadow, QGraphicsDropShadowEffect)
    assert dialog.execute_button.graphicsEffect() is execute_shadow
    assert execute_shadow.blurRadius() == pytest.approx(float(theme.BUTTON_PRIMARY_SHADOW_BLUR))
    assert execute_shadow.offset().y() == pytest.approx(float(theme.BUTTON_PRIMARY_SHADOW_OFFSET_Y))
    assert (
        execute_shadow.color().getRgb()
        == dialogs._qcolor(theme.BUTTON_PRIMARY_SHADOW_COLOR).getRgb()
    )
    assert execute_shadow.isEnabled() is False
    assert dialog.progress_container.isHidden()
    assert dialog.result_container.isHidden()


def test_process_dialog_auto_manual_linkage_disables_but_retains_values(dialog):
    assert isinstance(dialog.brightness_subs.graphicsEffect(), QGraphicsOpacityEffect)
    assert dialog.brightness_subs.graphicsEffect().opacity() == pytest.approx(
        theme.CONTROL_DISABLED_OPACITY
    )
    dialog.brightness_check.setChecked(True)
    assert dialog.brightness_auto_radio.isEnabled()
    assert dialog.brightness_manual_radio.isEnabled()
    assert dialog.brightness_auto_radio.isChecked()
    assert not dialog.brightness_spin.isEnabled()
    assert dialog.brightness_subs.graphicsEffect() is None

    dialog.brightness_manual_radio.setChecked(True)
    assert dialog.brightness_spin.isEnabled()
    dialog.brightness_spin.lineEdit().setText("50")
    assert dialog.build_params().brightness == 50
    assert dialog.execute_button.isEnabled()
    assert dialog.execute_shadow.isEnabled()

    dialog.brightness_check.setChecked(False)
    assert dialog.execute_shadow.isEnabled() is False
    assert not dialog.brightness_auto_radio.isEnabled()
    assert not dialog.brightness_manual_radio.isEnabled()
    assert not dialog.brightness_spin.isEnabled()
    assert dialog.brightness_spin.lineEdit().text() == "50"
    assert dialog.build_params().brightness is None
    dialog.brightness_check.setChecked(True)
    assert dialog.brightness_manual_radio.isChecked()
    assert dialog.brightness_spin.isEnabled()
    assert dialog.brightness_spin.lineEdit().text() == "50"
    assert dialog.build_params().brightness == 50

    dialog.brightness_auto_radio.setChecked(True)
    assert not dialog.brightness_spin.isEnabled()
    assert dialog.build_params().brightness == "auto"
    dialog.brightness_manual_radio.setChecked(True)
    assert dialog.brightness_spin.lineEdit().text() == "50"
    assert dialog.build_params().brightness == 50

    dialog.rotate_check.setChecked(True)
    assert all(radio.isEnabled() for radio in dialog.rotate_radios.values())
    dialog.rotate_90_radio.setChecked(True)
    assert dialog.build_params().orient == "90"
    dialog.rotate_check.setChecked(False)
    assert all(not radio.isEnabled() for radio in dialog.rotate_radios.values())
    assert dialog.rotate_90_radio.isChecked()
    assert dialog.build_params().orient is None
    dialog.rotate_check.setChecked(True)
    assert dialog.rotate_90_radio.isChecked()
    assert dialog.build_params().orient == "90"

    dialog.dpi_check.setChecked(True)
    assert dialog.dpi_combo.isEnabled()
    dialog.dpi_chips[600].click()
    assert dialog.dpi_combo.currentText() == "600"
    assert dialog.build_params().dpi == 600
    dialog.dpi_check.setChecked(False)
    assert not dialog.dpi_combo.isEnabled()
    assert dialog.dpi_combo.currentText() == "600"
    assert dialog.build_params().dpi is None
    dialog.dpi_check.setChecked(True)
    assert dialog.dpi_combo.currentText() == "600"
    assert dialog.build_params().dpi == 600


def test_process_dialog_grayscale_and_bw_are_independent_with_note(dialog):
    assert dialog.grayscale_check.text() == strings.STRINGS["dialog.process.opt.grayscale"]
    assert dialog.bw_check.text() == strings.STRINGS["dialog.process.opt.bw"]
    assert dialog.bw_hint_label.text() == strings.STRINGS["dialog.process.opt.bw_hint"]
    dialog.bw_check.setChecked(True)
    assert dialog.grayscale_check.isEnabled()
    assert not dialog.grayscale_check.isChecked()
    assert dialog.build_params().grayscale is False
    assert dialog.build_params().bw is True
    dialog.grayscale_check.setChecked(True)
    assert dialog.build_params().grayscale is True
    assert dialog.build_params().bw is True
    dialog.bw_check.setChecked(False)
    assert dialog.grayscale_check.isChecked()
    assert dialog.build_params().grayscale is True
    assert dialog.build_params().bw is False


def test_process_dialog_dpi_presets_validation_and_chip_autocheck(dialog):
    # A preset chip fills the value and auto-checks the DPI group.
    dialog.dpi_chips[150].click()
    assert dialog.dpi_check.isChecked()
    assert dialog.dpi_combo.isEnabled()
    assert dialog.dpi_combo.currentText() == "150"
    assert dialog.build_params().dpi == 150
    assert dialog.error_label.isHidden()
    assert dialog.execute_button.isEnabled()

    dialog.dpi_combo.setEditText("9999")
    assert dialog._errors.get("dpi") == "dialog.process.error.dpi"
    assert dialog.error_label.isHidden() is False
    assert dialog.error_label.text() == strings.STRINGS["dialog.process.error.dpi"]
    assert dialog.dpi_combo.property("validationError") is True
    assert f"solid {theme.RED}" in dialog.dpi_combo.styleSheet()
    effect = dialog.dpi_combo.graphicsEffect()
    assert isinstance(effect, QGraphicsDropShadowEffect)
    assert effect.blurRadius() == pytest.approx(float(theme.CONTROL_GLOW_BLUR))
    assert effect.color().getRgb() == dialogs._qcolor(theme.ERROR_RING).getRgb()
    assert dialog.execute_button.isEnabled() is False

    dialog.dpi_combo.setEditText("100")
    assert dialog._errors == {}
    assert dialog.error_label.isHidden()
    assert dialog.dpi_combo.property("validationError") is False
    assert dialog.dpi_combo.graphicsEffect() is None
    assert dialog.execute_button.isEnabled()
    for invalid in ("0", "2401", "abc", ""):
        dialog.dpi_combo.setEditText(invalid)
        assert "dpi" in dialog._errors, invalid
        assert dialog.execute_button.isEnabled() is False
    dialog.dpi_combo.setEditText("450")
    assert dialog._errors == {}
    assert dialog.execute_button.isEnabled()
    assert dialog.build_params().dpi == 450
    for valid in ("1", "2400"):
        dialog.dpi_combo.setEditText(valid)
        assert dialog._errors == {}, valid
        assert dialog.build_params().dpi == int(valid)
    dialog.dpi_combo.setEditText("2400")
    # Raising focus/error style is also reflected on a second field test below.
    dialog.dpi_combo.setEditText("abc")
    assert dialog.dpi_combo.property("validationError") is True


def test_process_dialog_tone_validation_style_restore_and_no_op_hint(dialog):
    assert not dialog.no_op_label.isHidden()
    assert dialog.hint_label is dialog.no_op_label
    assert dialog.execute_button.isEnabled() is False
    assert strings.STRINGS["dialog.process.no_op_hint"] in dialog.no_op_label.text()

    dialog.brightness_check.setChecked(True)
    assert dialog.no_op_label.isHidden()
    dialog.brightness_manual_radio.setChecked(True)
    dialog.brightness_spin.lineEdit().setText("150")
    assert dialog._errors.get("brightness") == "dialog.process.error.brightness"
    assert dialog.error_label.isHidden() is False
    assert dialog.error_label.text() == strings.STRINGS["dialog.process.error.brightness"]
    assert dialog.brightness_spin.property("validationError") is True
    assert f"solid {theme.RED}" in dialog.brightness_spin.styleSheet()
    effect = dialog.brightness_spin.graphicsEffect()
    assert isinstance(effect, QGraphicsDropShadowEffect)
    assert effect.color().getRgb() == dialogs._qcolor(theme.ERROR_RING).getRgb()
    assert dialog.execute_button.isEnabled() is False

    dialog.contrast_check.setChecked(True)
    dialog.contrast_manual_radio.setChecked(True)
    dialog.contrast_spin.lineEdit().setText("-150")
    assert set(dialog._errors) == {"brightness", "contrast"}
    assert dialog.error_label.text() == (
        strings.STRINGS["dialog.process.error.brightness"]
        + "\n"
        + strings.STRINGS["dialog.process.error.contrast"]
    )
    assert dialog.contrast_spin.property("validationError") is True

    # Focus-out commits/restores the last valid brightness value (0).
    dialog.brightness_spin.editingFinished.emit()
    assert dialog.brightness_spin.lineEdit().text() == "0"
    assert "brightness" not in dialog._errors
    assert "contrast" in dialog._errors
    assert dialog.execute_button.isEnabled() is False
    dialog.contrast_spin.lineEdit().setText("-20")
    assert dialog._errors == {}
    assert dialog.error_label.isHidden()
    assert dialog.execute_button.isEnabled()
    assert dialog.build_params().brightness == 0
    assert dialog.build_params().contrast == -20

    dialog.contrast_check.setChecked(False)
    assert dialog.hint_label.isHidden()
    dialog.brightness_check.setChecked(False)
    assert dialog.hint_label.isHidden() is False
    assert dialog.execute_button.isEnabled() is False


def test_process_dialog_build_params_maps_nine_groups_and_emits_snapshot(dialog):
    emitted: list[ProcessParams] = []
    dialog.execute_requested.connect(emitted.append)

    dialog.perspective_check.setChecked(True)
    dialog.execute_button.click()
    assert emitted[-1] == ProcessParams(perspective=True)
    assert opts_from_params(emitted[-1]).perspective is True
    dialog.perspective_check.setChecked(False)

    for mode in ("auto", "90", "180", "270"):
        dialog.rotate_check.setChecked(True)
        dialog.rotate_radios[mode].setChecked(True)
        dialog.execute_button.click()
        assert emitted[-1].orient == mode
        assert opts_from_params(emitted[-1]).orient == mode
        dialog.rotate_check.setChecked(False)

    dialog.deskew_check.setChecked(True)
    dialog.execute_button.click()
    assert emitted[-1] == ProcessParams(deskew=True)
    assert opts_from_params(emitted[-1]).deskew is True
    dialog.deskew_check.setChecked(False)

    dialog.trim_check.setChecked(True)
    dialog.execute_button.click()
    assert emitted[-1] == ProcessParams(trim=True)
    assert opts_from_params(emitted[-1]).trim is True
    dialog.trim_check.setChecked(False)

    dialog.brightness_check.setChecked(True)
    dialog.execute_button.click()
    assert emitted[-1].brightness == "auto"
    assert opts_from_params(emitted[-1]).brightness == "auto"
    dialog.brightness_manual_radio.setChecked(True)
    dialog.brightness_spin.lineEdit().setText("35")
    dialog.execute_button.click()
    assert emitted[-1].brightness == 35
    assert opts_from_params(emitted[-1]).brightness == 35
    dialog.brightness_check.setChecked(False)

    dialog.contrast_check.setChecked(True)
    dialog.execute_button.click()
    assert emitted[-1].contrast == "auto"
    assert opts_from_params(emitted[-1]).contrast == "auto"
    dialog.contrast_manual_radio.setChecked(True)
    dialog.contrast_spin.lineEdit().setText("-40")
    dialog.execute_button.click()
    assert emitted[-1].contrast == -40
    assert opts_from_params(emitted[-1]).contrast == -40
    dialog.contrast_check.setChecked(False)

    dialog.grayscale_check.setChecked(True)
    dialog.execute_button.click()
    assert emitted[-1] == ProcessParams(grayscale=True)
    assert opts_from_params(emitted[-1]).grayscale is True
    dialog.grayscale_check.setChecked(False)

    dialog.bw_check.setChecked(True)
    dialog.execute_button.click()
    assert emitted[-1] == ProcessParams(bw=True)
    assert opts_from_params(emitted[-1]).bw is True
    dialog.bw_check.setChecked(False)

    dialog.dpi_chips[600].click()
    dialog.execute_button.click()
    assert emitted[-1] == ProcessParams(dpi=600)
    assert opts_from_params(emitted[-1]).dpi == 600
    dialog.dpi_check.setChecked(False)

    dialog.phone_check.setChecked(True)
    dialog.execute_button.click()
    assert emitted[-1] == ProcessParams(phone_optimize=True)
    assert opts_from_params(emitted[-1]).phone_optimize is True
    dialog.phone_check.setChecked(False)

    # All options at once map 1:1 onto core ConvertOptions.
    dialog.perspective_check.setChecked(True)
    dialog.rotate_check.setChecked(True)
    dialog.rotate_270_radio.setChecked(True)
    dialog.deskew_check.setChecked(True)
    dialog.trim_check.setChecked(True)
    dialog.brightness_check.setChecked(True)
    dialog.brightness_manual_radio.setChecked(True)
    dialog.brightness_spin.lineEdit().setText("25")
    dialog.contrast_check.setChecked(True)
    dialog.contrast_auto_radio.setChecked(True)
    dialog.grayscale_check.setChecked(True)
    dialog.bw_check.setChecked(True)
    dialog.dpi_chips[600].click()
    dialog.phone_check.setChecked(True)
    dialog.execute_button.click()
    combined = emitted[-1]
    assert combined == ProcessParams(
        perspective=True,
        orient="270",
        deskew=True,
        trim=True,
        brightness=25,
        contrast="auto",
        grayscale=True,
        bw=True,
        dpi=600,
        phone_optimize=True,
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
        opts.dpi,
        opts.phone_optimize,
    ) == (True, "270", True, True, 25, "auto", True, True, 600, True)

    # Emitted params are snapshots unaffected by later dialog edits.
    dialog.perspective_check.setChecked(False)
    assert combined.perspective is True
    assert emitted[-1] is combined


def test_process_dialog_running_state_summary_colors_and_scroll_limit(qtbot, dialog):
    dialog.show()
    qtbot.waitUntil(dialog.isVisible, timeout=3000)
    dialog.begin_run(2)
    assert dialog.is_running is True
    assert dialog.running is True
    assert not dialog.progress_container.isHidden()
    assert dialog.result_container.isHidden()
    assert dialog.progress_bar.minimum() == 0
    assert dialog.progress_bar.maximum() == 2
    assert dialog.progress_bar.value() == 0
    assert dialog.progress_label.text() == strings.get("dialog.process.progress", done=0, total=2)
    assert dialog.execute_button.isEnabled() is False
    assert dialog.execute_button.text() == strings.STRINGS["dialog.process.executing"]
    assert dialog.cancel_button.isEnabled() is False
    assert dialog.title_close_button.isEnabled() is False

    # Cancel/title close cannot dismiss the panel while a batch is running.
    dialog.reject()
    assert dialog.isVisible()
    dialog.close()
    assert dialog.isVisible()
    dialog.cancel_button.click()
    assert dialog.isVisible()
    assert dialog.is_running is True

    dialog.update_progress(1, 2)
    assert dialog.progress_bar.value() == 1
    assert dialog.progress_label.text() == strings.get("dialog.process.progress", done=1, total=2)

    dialog.finish_run(1, 1, 0, ["第 1 张 a.png:perspective:detail"])
    assert dialog.is_running is False
    assert dialog.progress_container.isHidden()
    assert not dialog.result_container.isHidden()
    assert dialog.summary_label.text() == format_process_summary(1, 1, 0)
    assert theme.ORANGE_TEXT in dialog.summary_label.styleSheet()
    assert not dialog.details_scroll.isHidden()
    assert dialog.details_label.text() == "第 1 张 a.png:perspective:detail"
    assert dialog.cancel_button.isEnabled()
    assert dialog.title_close_button.isEnabled()
    assert dialog.execute_button.text() == strings.STRINGS["dialog.process.execute"]
    assert dialog.execute_button.isEnabled() is False
    assert not dialog.hint_label.isHidden()

    dialog.finish_run(2, 0, 0)
    assert dialog.summary_label.text() == format_process_summary(2, 0, 0)
    assert theme.GREEN_TEXT in dialog.summary_label.styleSheet()
    assert dialog.details_scroll.isHidden()

    dialog.finish_run(0, 0, 1, ["第 1 张 bad.png:decode error"])
    assert dialog.summary_label.text() == format_process_summary(0, 0, 1)
    assert theme.RED_TEXT in dialog.summary_label.styleSheet()
    assert not dialog.details_scroll.isHidden()

    lines = [f"line {index}" for index in range(12)]
    dialog.finish_run(0, 0, 12, lines)
    assert dialog.details_label.text() == "\n".join(lines)
    line_height = dialog.details_label.fontMetrics().lineSpacing()
    assert dialog.details_scroll.height() == (
        theme.PROCESS_DETAIL_MAX_LINES * line_height + theme.SPACE_2
    )
    assert dialog.details_label.minimumHeight() == len(lines) * line_height + theme.SPACE_2
    assert not dialog.details_scroll.isHidden()

    dialog.begin_run(1)
    dialog.abort_run()
    assert dialog.is_running is False
    assert dialog.progress_container.isHidden()
    dialog.hide()


# --- panel entry, scope and state retention ----------------------------------


def test_process_menu_scope_and_panel_reopen_retains_state(qtbot, window, tmp_path):
    action = window.actions["menu.process.settings"]
    assert action.text() == strings.STRINGS["menu.process.settings"]
    assert action.isEnabled() is False
    action.trigger()
    assert window.process_dialog.isVisible() is False
    assert window.process_dialog.scope_label.text() == strings.get("dialog.process.scope.all", n=0)

    first = _write_image(tmp_path, "first.png")
    second = _write_image(tmp_path, "second.png")
    window.image_model.append_items([_item("uid-first", first), _item("uid-second", second)])
    qtbot.waitUntil(lambda: window.grid.item_count() == 2, timeout=3000)
    assert action.isEnabled() is True
    assert window.process_dialog.scope_label.text() == strings.get("dialog.process.scope.all", n=2)

    _select_rows(window, 1)
    qtbot.waitUntil(
        lambda: window.process_dialog.scope_label.text()
        == strings.get("dialog.process.scope.selected", n=1),
        timeout=2000,
    )
    _select_rows(window, 0, 1)
    qtbot.waitUntil(
        lambda: window.process_dialog.scope_label.text()
        == strings.get("dialog.process.scope.selected", n=2),
        timeout=2000,
    )
    window.grid.clear_selection()
    qtbot.waitUntil(
        lambda: window.process_dialog.scope_label.text()
        == strings.get("dialog.process.scope.all", n=2),
        timeout=2000,
    )
    _select_rows(window, 0)

    action.trigger()
    dialog = window.process_dialog
    qtbot.waitUntil(dialog.isVisible, timeout=3000)
    assert dialog.scope_label.text() == strings.get("dialog.process.scope.selected", n=1)
    expected_right = window.mapToGlobal(QPoint(window.width(), 0)).x()
    expected_top = window.toolbar.mapToGlobal(QPoint(0, window.toolbar.height())).y()
    assert dialog.x() == expected_right - theme.DIALOG_PROCESS_OFFSET_RIGHT - dialog.width()
    assert dialog.y() == expected_top + theme.DIALOG_PROCESS_OFFSET_TOP
    assert dialog.width() == 380

    dialog.perspective_check.setChecked(True)
    dialog.rotate_check.setChecked(True)
    dialog.rotate_180_radio.setChecked(True)
    dialog.brightness_check.setChecked(True)
    dialog.brightness_manual_radio.setChecked(True)
    dialog.brightness_spin.lineEdit().setText("25")
    dialog.dpi_chips[600].click()
    dialog.bw_check.setChecked(True)
    before = dialog.build_params()
    assert before == ProcessParams(
        perspective=True,
        orient="180",
        brightness=25,
        bw=True,
        dpi=600,
    )

    dialog.cancel_button.click()
    qtbot.waitUntil(lambda: not dialog.isVisible(), timeout=2000)
    action.trigger()
    qtbot.waitUntil(dialog.isVisible, timeout=3000)
    assert dialog.build_params() == before
    assert dialog.perspective_check.isChecked()
    assert dialog.rotate_180_radio.isChecked()
    assert dialog.brightness_manual_radio.isChecked()
    assert dialog.brightness_spin.lineEdit().text() == "25"
    assert dialog.dpi_combo.currentText() == "600"
    assert dialog.bw_check.isChecked()
    dialog.cancel_button.click()
    qtbot.waitUntil(lambda: not dialog.isVisible(), timeout=2000)


# --- background execution, progress and running state ------------------------


def test_process_runs_in_background_with_progress_and_blocks_cancel(
    qtbot, window, tmp_path, monkeypatch
):
    first = _write_image(tmp_path, "first.png", color=(200, 60, 40))
    second = _write_image(tmp_path, "second.png", color=(20, 120, 220))
    window.image_model.append_items([_item("uid-a", first), _item("uid-b", second)])
    qtbot.waitUntil(lambda: window.grid.item_count() == 2, timeout=3000)

    main_thread = threading.get_ident()
    entered = threading.Event()
    release = threading.Event()
    calls: list[tuple[int, Path, converter.ConvertOptions]] = []
    original_prepare = workers.prepare_page

    def blocking_prepare(src, opts):
        calls.append((threading.get_ident(), Path(src), opts))
        if len(calls) == 1:
            entered.set()
            release.wait(timeout=10)
        return original_prepare(src, opts)

    monkeypatch.setattr(workers, "prepare_page", blocking_prepare)

    dialog = window.process_dialog
    window.actions["menu.process.settings"].trigger()
    qtbot.waitUntil(dialog.isVisible, timeout=3000)
    dialog.grayscale_check.setChecked(True)
    dialog.execute_button.click()
    qtbot.waitUntil(entered.is_set, timeout=_TIMEOUT_MS)
    try:
        assert len(calls) == 1
        ident, src, opts = calls[0]
        assert ident != main_thread
        assert src == first
        assert opts.grayscale is True
        assert opts.perspective is False and opts.orient is None
        assert window.batch_pool.maxThreadCount() == workers.BATCH_POOL_MAX_THREADS == 1
        assert window.batch_pool.activeThreadCount() >= 1
        assert window._process_running is True
        assert len(window._active_process_tasks) == 1

        qtbot.waitUntil(
            lambda: dialog.progress_label.text()
            == strings.get("dialog.process.progress", done=0, total=2),
            timeout=2000,
        )
        assert window.status_bar.progress_label.text() == strings.get(
            "status.progress.process", done=0, total=2
        )
        assert not window.status_bar.progress_container.isHidden()
        assert window.status_bar.progress_bar.maximum() == 2
        assert not dialog.progress_container.isHidden()
        assert dialog.progress_bar.maximum() == 2
        assert dialog.progress_bar.value() == 0
        assert dialog.is_running is True
        assert dialog.execute_button.isEnabled() is False
        assert dialog.execute_button.text() == strings.STRINGS["dialog.process.executing"]
        assert dialog.cancel_button.isEnabled() is False
        assert dialog.title_close_button.isEnabled() is False

        assert window.grid.running_uids == {"uid-a", "uid-b"}
        running_item = window.image_model.item_for_uid("uid-a")
        assert running_item is not None
        assert (
            window.grid.delegate.badge_text(running_item) == strings.STRINGS["grid.badge.running"]
        )
        assert strings.STRINGS["grid.badge.running"] in window.grid.delegate.tooltip_for(
            running_item
        )

        # Cancel/title close and a second execute are forbidden while running.
        dialog.reject()
        assert dialog.isVisible()
        dialog.close()
        assert dialog.isVisible()
        dialog.cancel_button.click()
        dialog.title_close_button.click()
        assert dialog.isVisible()
        window._start_process(ProcessParams(grayscale=True))
        assert len(window._active_process_tasks) == 1
    finally:
        release.set()

    qtbot.waitUntil(lambda: len(calls) == 2, timeout=_TIMEOUT_MS)
    _wait_process_done(qtbot, window)
    qtbot.waitUntil(
        lambda: all(item.state_rev == 1 for item in window.image_model.items()),
        timeout=_TIMEOUT_MS,
    )
    assert all(call[0] != main_thread for call in calls)
    assert [call[1] for call in calls] == [first, second]
    assert all(call[2].grayscale is True for call in calls)

    for uid in ("uid-a", "uid-b"):
        item = window.image_model.item_for_uid(uid)
        assert item is not None
        assert item.status is ItemStatus.PROCESSED
        assert item.state_rev == 1
        assert item.params == ProcessParams(grayscale=True)
        assert item.degraded_steps == []
        assert item.error is None
        assert window.grid.delegate.badge_text(item) == strings.STRINGS["grid.badge.processed"]
        assert window.grid.delegate.tooltip_for(item) == item.display_name

    assert window.grid.running_uids == set()
    assert window.status_bar.progress_container.isHidden()
    assert dialog.progress_container.isHidden()
    assert dialog.is_running is False
    assert dialog.execute_button.isEnabled()
    assert dialog.execute_button.text() == strings.STRINGS["dialog.process.execute"]
    assert dialog.cancel_button.isEnabled() and dialog.title_close_button.isEnabled()

    summary = format_process_summary(2, 0, 0)
    assert not dialog.result_container.isHidden()
    assert dialog.summary_label.text() == summary
    assert theme.GREEN_TEXT in dialog.summary_label.styleSheet()
    assert dialog.details_scroll.isHidden()
    notice = window.notice_bar
    assert not notice.isHidden()
    assert notice.level == "success"
    assert notice.message_label.text() == summary
    assert QApplication.activeModalWidget() is None
    assert len(window._process_results) == 2
    assert window._active_process_tasks == []
    dialog.hide()


def test_process_selected_subset_in_model_order_refreshes_only_targets(
    qtbot, window, tmp_path, monkeypatch
):
    paths = [
        _write_image(tmp_path, f"img{index}.png", color=(40 * index + 20, 90, 140))
        for index in range(3)
    ]
    items = [_item(f"uid-{index}", paths[index]) for index in range(3)]
    window.image_model.append_items(items)
    qtbot.waitUntil(lambda: window.grid.item_count() == 3, timeout=3000)
    before = _snapshot_tree(tmp_path)

    main_thread = threading.get_ident()
    calls: list[tuple[int, Path, converter.ConvertOptions]] = []
    original_prepare = workers.prepare_page

    def spy_prepare(src, opts):
        calls.append((threading.get_ident(), Path(src), opts))
        return original_prepare(src, opts)

    monkeypatch.setattr(workers, "prepare_page", spy_prepare)

    _select_rows(window, 2, 0)
    qtbot.waitUntil(lambda: window.grid.selected_uids() == ["uid-0", "uid-2"], timeout=2000)
    dialog = window.process_dialog
    window.actions["menu.process.settings"].trigger()
    qtbot.waitUntil(dialog.isVisible, timeout=3000)
    assert dialog.scope_label.text() == strings.get("dialog.process.scope.selected", n=2)
    assert window.target_uids() == ["uid-0", "uid-2"]

    changed: list[tuple[int, int, list[object]]] = []

    def on_changed(top, bottom, roles=None):
        changed.append((top.row(), bottom.row(), list(roles or [])))

    window.image_model.dataChanged.connect(on_changed)
    zoom_before = window.grid.cell_width
    dialog.grayscale_check.setChecked(True)
    dialog.execute_button.click()
    _wait_process_done(qtbot, window)
    qtbot.waitUntil(
        lambda: window.image_model.item_for_uid("uid-0").state_rev == 1
        and window.image_model.item_for_uid("uid-2").state_rev == 1,
        timeout=_TIMEOUT_MS,
    )
    _wait_thumbnails_idle(qtbot, window)

    assert all(call[0] != main_thread for call in calls)
    assert [call[1] for call in calls] == [paths[0], paths[2]]
    assert all(call[2].grayscale is True for call in calls)
    assert len(calls) == 2  # processed thumbnails were reused, no second decode

    processed0 = window.image_model.item_for_uid("uid-0")
    processed2 = window.image_model.item_for_uid("uid-2")
    untouched = window.image_model.item_for_uid("uid-1")
    assert processed0 is not None and processed2 is not None and untouched is not None
    for item in (processed0, processed2):
        assert item.status is ItemStatus.PROCESSED
        assert item.state_rev == 1
        assert item.params == ProcessParams(grayscale=True)
        assert item.error is None
    assert untouched.status is ItemStatus.ORIGINAL
    assert untouched.state_rev == 0
    assert untouched.params is None
    assert untouched.degraded_steps == []
    assert untouched.error is None

    assert {row for row, _, _ in changed} == {0, 2}
    assert all(top == bottom for top, bottom, _ in changed)
    expected_roles = {
        int(Qt.ItemDataRole.DisplayRole),
        int(Qt.ItemDataRole.ToolTipRole),
        int(Qt.ItemDataRole.UserRole),
    }
    assert all({int(role) for role in roles} == expected_roles for _, _, roles in changed)

    assert window.grid.selected_uids() == ["uid-0", "uid-2"]
    assert [item.uid for item in window.image_model.items()] == [
        "uid-0",
        "uid-1",
        "uid-2",
    ]
    assert window.grid.cell_width == zoom_before
    assert window.status_bar.zoom_label.text() == strings.get("status.zoom", width=zoom_before)
    assert _snapshot_tree(tmp_path) == before

    dpr = dpr_bucket(float(window.grid.view.devicePixelRatioF()))
    for uid in ("uid-0", "uid-2"):
        key = ThumbnailManager.processed_key(uid, 1, dpr)
        pixmap = window.thumbnails.get(key)
        assert pixmap is not None and not pixmap.isNull(), key
        image = pixmap.toImage()
        color = image.pixelColor(image.width() // 2, image.height() // 2)
        assert color.red() == color.green() == color.blue()
    assert window.thumbnails.get(ThumbnailManager.processed_key("uid-1", 1, dpr)) is None
    dialog.hide()


# --- worker pixels, thumbnails and model transitions -------------------------


def test_process_task_forwards_ocr_options_to_orientation_detector(
    tmp_path, monkeypatch, make_document_page
):
    from imgconv.core.ocrops import OrientationGuess

    calls: list[tuple[str, object]] = []

    class _Engine:
        def detect_orientation(self, _img):
            return OrientationGuess(angle=0, confidence=1.0, boxes=1)

    def factory(ocr_lang, ocr_model_dir=None):
        calls.append((ocr_lang, ocr_model_dir))
        return _Engine()

    monkeypatch.setattr(scanops, "get_ocr_engine", factory)
    src = make_document_page(seed=9)
    model_dir = tmp_path / "models"
    target = ProcessTarget("uid-ocr", 0, src, src.name)
    task = ProcessTask(
        [target],
        ProcessParams(orient="auto"),
        dpr=1.0,
        max_edge=4000,
        ocr_lang="en",
        ocr_model_dir=model_dir,
    )
    items, batch = _run_task_sync(task)
    assert batch.total == 1 and batch.success == 1
    assert items[0].status is ItemStatus.PROCESSED
    assert calls == [("en", model_dir)]


def test_process_task_pixels_match_core_and_cli_for_same_options(
    qtbot, tmp_path, monkeypatch, make_document_page, make_transparent_png
):
    src = make_document_page(seed=3, width=240, height=320)
    cases = [
        ProcessParams(perspective=True),
        ProcessParams(orient="auto"),
        ProcessParams(orient="90"),
        ProcessParams(orient="180"),
        ProcessParams(orient="270"),
        ProcessParams(deskew=True),
        ProcessParams(trim=True),
        ProcessParams(brightness="auto"),
        ProcessParams(brightness=25),
        ProcessParams(contrast="auto"),
        ProcessParams(contrast=-30),
        ProcessParams(grayscale=True),
        ProcessParams(bw=True),
        ProcessParams(dpi=600),
        ProcessParams(phone_optimize=True),
        ProcessParams(phone_optimize=True, grayscale=True),
        ProcessParams(phone_optimize=True, bw=True),
        ProcessParams(phone_optimize=True, dpi=300),
        ProcessParams(
            perspective=True,
            orient="180",
            deskew=True,
            trim=True,
            brightness=15,
            contrast="auto",
            grayscale=True,
            bw=True,
            dpi=300,
            phone_optimize=True,
        ),
    ]
    seen_opts: list[converter.ConvertOptions] = []
    original_prepare = workers.prepare_page

    def spy_prepare(path, opts):
        seen_opts.append(opts)
        return original_prepare(path, opts)

    monkeypatch.setattr(workers, "prepare_page", spy_prepare)

    for index, params in enumerate(cases):
        target = ProcessTarget(
            uid=f"uid-{index}",
            state_rev=0,
            source_path=src,
            display_name=src.name,
        )
        task = ProcessTask([target], params, dpr=1.0, max_edge=4000)
        items, batch = _run_task_sync(task)
        assert seen_opts[-1] == opts_from_params(params), index
        assert len(items) == 1
        result = items[0]
        assert result.params == params
        assert result.uid == f"uid-{index}"
        assert result.base_state_rev == 0 and result.state_rev == 1
        expected_bytes, width, height = _expected_rgb_bytes(src, params)
        page, steps = converter.prepare_page(src, opts_from_params(params))
        page.close()
        degraded = tuple(
            f"{step.name}:{step.detail}" for step in steps if step.status == "detect-failed"
        )
        assert result.degraded_steps == degraded
        expected_status = ItemStatus.DEGRADED if degraded else ItemStatus.PROCESSED
        assert result.status is expected_status
        assert result.error is None
        assert batch.total == 1
        assert batch.success == (0 if degraded else 1)
        assert batch.degraded == (1 if degraded else 0)
        assert batch.failed == 0
        assert result.image is not None and not result.image.isNull()
        assert (result.image.width(), result.image.height()) == (width, height)
        assert _qimage_rgb_bytes(result.image) == expected_bytes

    # Transparency is composited onto white before conversion.
    transparent = make_transparent_png(size=(64, 64))
    target = ProcessTarget("uid-alpha", 0, transparent, transparent.name)
    task = ProcessTask([target], ProcessParams(), dpr=1.0, max_edge=4000)
    items, _batch = _run_task_sync(task)
    image = items[0].image
    assert image is not None and not image.isNull()
    expected_bytes, _, _ = _expected_rgb_bytes(transparent, ProcessParams())
    assert _qimage_rgb_bytes(image) == expected_bytes
    rgba = image.convertToFormat(QImage.Format.Format_RGB888)
    assert rgba.pixelColor(48, 32).getRgb()[:3] == (255, 255, 255)

    # CLI/core output saved through convert_one has identical pixels.
    cli_params = ProcessParams(orient="90", brightness=20, contrast=-10, grayscale=True)
    target = ProcessTarget("uid-cli", 0, src, src.name)
    task = ProcessTask([target], cli_params, dpr=1.0, max_edge=4000)
    items, _batch = _run_task_sync(task)
    cli_dst = tmp_path / "cli_output.png"
    record = converter.convert_one(src, cli_dst, "PNG", opts_from_params(cli_params))
    assert record.status == "success"
    with Image.open(cli_dst) as saved:
        expected_cli = saved.convert("RGB").tobytes()
    assert _qimage_rgb_bytes(items[0].image) == expected_cli


def test_process_task_scales_thumbnail_by_dpr_and_max_edge(tmp_path):
    path = _write_image(tmp_path, "large.png", size=(800, 600))
    target = ProcessTarget("uid-large", 0, path, path.name)
    task = ProcessTask([target], ProcessParams(grayscale=True), dpr=2.0, max_edge=100)
    items, batch = _run_task_sync(task)
    assert batch.success == 1
    result = items[0]
    assert result.dpr == 2.0
    image = result.image
    assert image is not None and not image.isNull()
    assert (image.width(), image.height()) == (200, 150)
    assert image.devicePixelRatio() == pytest.approx(2.0)
    assert ProcessTask([target], ProcessParams(grayscale=True)).max_edge == (THUMBNAIL_MAX_EDGE)
    assert THUMBNAIL_MAX_EDGE == 400


def test_process_task_cancel_event_and_failure_isolation(tmp_path):
    valid = _write_image(tmp_path, "valid.png")
    missing = tmp_path / "missing.png"
    cancel_task = ProcessTask(
        [
            ProcessTarget("uid-a", 0, valid, valid.name),
            ProcessTarget("uid-b", 0, valid, valid.name),
        ],
        ProcessParams(grayscale=True),
        cancel_event=threading.Event(),
    )
    cancel_task.cancel()
    assert cancel_task.cancelled is True
    items, batch = _run_task_sync(cancel_task)
    assert items == []
    assert batch.cancelled is True
    assert (batch.total, batch.success, batch.degraded, batch.failed) == (2, 0, 0, 0)

    previous = ProcessParams(grayscale=True, brightness=10)
    task = ProcessTask(
        [
            ProcessTarget("uid-bad", 2, missing, "missing.png", params=previous),
            ProcessTarget("uid-good", 0, valid, valid.name),
        ],
        ProcessParams(contrast=10),
        max_edge=4000,
    )
    items, batch = _run_task_sync(task)
    assert [item.uid for item in items] == ["uid-bad", "uid-good"]
    assert batch.total == 2
    assert (batch.success, batch.degraded, batch.failed) == (1, 0, 1)
    bad, good = items
    assert bad.status is ItemStatus.FAILED
    assert bad.base_state_rev == 2 and bad.state_rev == 3
    assert bad.params == previous
    assert bad.degraded_steps == ()
    assert bad.error
    assert bad.image is None
    assert good.status is ItemStatus.PROCESSED
    assert good.base_state_rev == 0 and good.state_rev == 1
    assert good.params == ProcessParams(contrast=10)
    assert good.error is None
    assert good.image is not None and not good.image.isNull()


def test_process_params_helpers_and_model_state_transitions():
    params = ProcessParams(perspective=True)
    assert params.any_enabled() is True
    assert ProcessParams().any_enabled() is False
    copy = params.copy()
    assert copy == params and copy is not params
    copy.perspective = False
    assert params.perspective is True

    model = ImageListModel()
    first = _item("uid-1", Path("a.png"))
    model.append_items([first])
    events: list[tuple[int, int, list[object]]] = []

    def on_changed(top, bottom, roles=None):
        events.append((top.row(), bottom.row(), list(roles or [])))

    model.dataChanged.connect(on_changed)
    p1 = ProcessParams(grayscale=True)
    assert (
        model.apply_process_result(
            "missing", base_state_rev=0, status=ItemStatus.PROCESSED, params=p1
        )
        is False
    )
    assert (
        model.apply_process_result(
            "uid-1", base_state_rev=5, status=ItemStatus.PROCESSED, params=p1
        )
        is False
    )
    assert (
        model.apply_process_result("uid-1", base_state_rev=0, status=ItemStatus.ORIGINAL, params=p1)
        is False
    )
    assert (
        model.apply_process_result(
            "uid-1", base_state_rev=0, status="bogus", params=p1  # type: ignore[arg-type]
        )
        is False
    )
    assert events == []
    assert first.state_rev == 0 and first.status is ItemStatus.ORIGINAL

    assert (
        model.apply_process_result(
            "uid-1", base_state_rev=0, status=ItemStatus.PROCESSED, params=p1
        )
        is True
    )
    assert first.status is ItemStatus.PROCESSED
    assert first.state_rev == 1
    assert first.params == p1 and first.params is not p1
    assert first.degraded_steps == [] and first.error is None
    assert len(events) == 1
    assert events[0][0] == events[0][1] == 0
    assert {int(role) for role in events[0][2]} == {
        int(Qt.ItemDataRole.DisplayRole),
        int(Qt.ItemDataRole.ToolTipRole),
        int(Qt.ItemDataRole.UserRole),
    }
    p1.grayscale = False
    assert first.params.grayscale is True

    p2 = ProcessParams(deskew=True)
    assert (
        model.apply_process_result(
            "uid-1",
            base_state_rev=1,
            status=ItemStatus.DEGRADED,
            params=p2,
            degraded_steps=["perspective:图像过小,未做页面检测"],
        )
        is True
    )
    assert first.status is ItemStatus.DEGRADED
    assert first.state_rev == 2
    assert first.params == p2
    assert first.degraded_steps == ["perspective:图像过小,未做页面检测"]
    assert first.error is None

    assert (
        model.apply_process_result(
            "uid-1",
            base_state_rev=2,
            status=ItemStatus.FAILED,
            params=ProcessParams(trim=True),
            error="decode failed",
        )
        is True
    )
    assert first.status is ItemStatus.FAILED
    assert first.state_rev == 3
    assert first.params == p2  # previous successful params preserved
    assert first.degraded_steps == []
    assert first.error == "decode failed"

    p3 = ProcessParams(trim=True)
    assert (
        model.apply_process_result(
            "uid-1", base_state_rev=3, status=ItemStatus.PROCESSED, params=p3
        )
        is True
    )
    assert first.status is ItemStatus.PROCESSED
    assert first.state_rev == 4
    assert first.params == p3
    assert first.error is None

    second = _item("uid-2", Path("b.png"))
    model.append_items([second])
    assert (
        model.apply_process_result("uid-2", base_state_rev=0, status=ItemStatus.FAILED, error="bad")
        is True
    )
    assert second.params is None
    assert second.status is ItemStatus.FAILED
    assert second.error == "bad"
    assert second.state_rev == 1


def test_stale_and_unknown_process_results_are_discarded(qtbot, window, tmp_path):
    path = _write_image(tmp_path, "stale.png")
    previous = ProcessParams(grayscale=True)
    item = _item(
        "uid-stale",
        path,
        params=previous,
        status=ItemStatus.PROCESSED,
        state_rev=1,
    )
    window.image_model.append_items([item])
    qtbot.waitUntil(lambda: window.grid.item_count() == 1, timeout=3000)
    events: list[tuple[int, int]] = []
    window.image_model.dataChanged.connect(
        lambda top, bottom, _roles=None: events.append((top.row(), bottom.row()))
    )
    dpr = dpr_bucket(float(window.grid.view.devicePixelRatioF()))
    stale_key = ThumbnailManager.processed_key("uid-stale", 1, dpr)
    assert window.thumbnails.get(stale_key) is None

    image = QImage(4, 4, QImage.Format.Format_RGB888)
    image.fill(Qt.GlobalColor.white)
    stale = ProcessResult(
        uid="uid-stale",
        base_state_rev=0,
        state_rev=1,
        index=1,
        display_name="stale.png",
        status=ItemStatus.PROCESSED,
        params=ProcessParams(bw=True),
        degraded_steps=(),
        error=None,
        image=image,
        dpr=1.0,
    )
    window._on_process_item_done("uid-stale", 1, stale)
    assert events == []
    assert item.status is ItemStatus.PROCESSED
    assert item.state_rev == 1
    assert item.params == previous
    assert window._process_results == []
    assert window.thumbnails.get(stale_key) is None

    mismatched = ProcessResult(
        uid="other-uid",
        base_state_rev=1,
        state_rev=2,
        index=1,
        display_name="stale.png",
        status=ItemStatus.PROCESSED,
        params=ProcessParams(bw=True),
        degraded_steps=(),
        error=None,
        image=image,
        dpr=1.0,
    )
    window._on_process_item_done("uid-stale", 2, mismatched)
    window._on_process_item_done("uid-stale", 2, object())
    window._on_process_item_done("missing-uid", 1, stale)
    assert events == []
    assert item.status is ItemStatus.PROCESSED
    assert item.state_rev == 1
    assert window._process_results == []


def test_process_degraded_updates_tooltip_panel_and_notice(qtbot, window, tmp_path):
    small = _write_image(tmp_path, "tiny.png", size=(16, 16), color=(180, 180, 180))
    item = _item("uid-degraded", small)
    window.image_model.append_items([item])
    qtbot.waitUntil(lambda: window.grid.item_count() == 1, timeout=3000)
    page, steps = converter.prepare_page(small, opts_from_params(ProcessParams(perspective=True)))
    page.close()
    expected_steps = [
        f"{step.name}:{step.detail}" for step in steps if step.status == "detect-failed"
    ]
    assert expected_steps and expected_steps[0].startswith("perspective:")

    dialog = window.process_dialog
    window.actions["menu.process.settings"].trigger()
    qtbot.waitUntil(dialog.isVisible, timeout=3000)
    dialog.perspective_check.setChecked(True)
    dialog.execute_button.click()
    _wait_process_done(qtbot, window)
    qtbot.waitUntil(lambda: item.state_rev == 1, timeout=_TIMEOUT_MS)
    _wait_thumbnails_idle(qtbot, window)

    assert item.status is ItemStatus.DEGRADED
    assert item.state_rev == 1
    assert item.params == ProcessParams(perspective=True)
    assert item.degraded_steps == expected_steps
    assert item.error is None
    expected_tooltip = (
        item.display_name
        + "\n"
        + strings.get("grid.tooltip.degraded", steps=", ".join(expected_steps))
    )
    assert window.grid.delegate.tooltip_for(item) == expected_tooltip
    assert window.grid.delegate.badge_text(item) == strings.STRINGS["grid.badge.degraded"]

    summary = format_process_summary(0, 1, 0)
    detail = format_process_degraded(1, item.display_name, ", ".join(expected_steps))
    assert dialog.summary_label.text() == summary
    assert theme.ORANGE_TEXT in dialog.summary_label.styleSheet()
    assert not dialog.result_container.isHidden()
    assert dialog.details_label.text() == detail
    assert not dialog.details_scroll.isHidden()
    notice = window.notice_bar
    assert notice.level == "warning"
    assert notice.message_label.text().splitlines() == [summary, detail]
    assert not notice.isHidden()
    assert QApplication.activeModalWidget() is None

    dpr = dpr_bucket(float(window.grid.view.devicePixelRatioF()))
    pixmap = window.thumbnails.get(ThumbnailManager.processed_key("uid-degraded", 1, dpr))
    assert pixmap is not None and not pixmap.isNull()
    dialog.hide()


def test_process_single_file_failure_is_isolated_and_preserves_params(
    qtbot, window, tmp_path, make_corrupt_image
):
    corrupt = make_corrupt_image()
    valid = _write_image(tmp_path, "valid.png", color=(30, 160, 90))
    previous = ProcessParams(grayscale=True, brightness=10)
    failing = _item(
        "uid-fail",
        corrupt,
        params=previous,
        status=ItemStatus.PROCESSED,
        state_rev=3,
    )
    good = _item("uid-ok", valid)
    window.image_model.append_items([failing, good])
    qtbot.waitUntil(lambda: window.grid.item_count() == 2, timeout=3000)

    dialog = window.process_dialog
    window.actions["menu.process.settings"].trigger()
    qtbot.waitUntil(dialog.isVisible, timeout=3000)
    dialog.grayscale_check.setChecked(True)
    dialog.execute_button.click()
    _wait_process_done(qtbot, window)
    qtbot.waitUntil(
        lambda: failing.state_rev == 4 and good.state_rev == 1,
        timeout=_TIMEOUT_MS,
    )
    _wait_thumbnails_idle(qtbot, window)

    assert failing.status is ItemStatus.FAILED
    assert failing.state_rev == 4
    assert failing.params == previous
    assert failing.degraded_steps == []
    assert failing.error
    assert good.status is ItemStatus.PROCESSED
    assert good.state_rev == 1
    assert good.params == ProcessParams(grayscale=True)
    assert good.degraded_steps == []
    assert good.error is None

    summary = format_process_summary(1, 0, 1)
    failed_line = format_process_failed(1, failing.display_name, failing.error)
    assert dialog.summary_label.text() == summary
    assert theme.RED_TEXT in dialog.summary_label.styleSheet()
    assert dialog.details_label.text() == failed_line
    assert not dialog.details_scroll.isHidden()
    notice = window.notice_bar
    assert notice.level == "error"
    assert notice.message_label.text().splitlines() == [summary, failed_line]
    assert not notice.isHidden()
    expected_tooltip = (
        failing.display_name + "\n" + strings.get("grid.tooltip.failed", reason=failing.error)
    )
    assert window.grid.delegate.tooltip_for(failing) == expected_tooltip
    assert window.grid.delegate.badge_text(failing) == strings.STRINGS["grid.badge.failed"]
    assert window.grid.delegate.badge_text(good) == strings.STRINGS["grid.badge.processed"]
    assert QApplication.activeModalWidget() is None
    assert window._process_results and len(window._process_results) == 2
    dialog.hide()


def test_process_finished_truncates_notice_to_ten_detail_lines(qtbot, window):
    results = tuple(
        ProcessResult(
            uid=f"uid-{index}",
            base_state_rev=0,
            state_rev=1,
            index=index + 1,
            display_name=f"bad{index}.png",
            status=ItemStatus.FAILED,
            params=None,
            degraded_steps=(),
            error="decode failed",
            image=None,
            dpr=1.0,
        )
        for index in range(11)
    )
    batch = ProcessBatchResult(total=11, success=0, degraded=0, failed=11, results=results)
    window._on_process_finished(batch)
    expected_lines = [
        format_process_failed(index + 1, f"bad{index}.png", "decode failed") for index in range(11)
    ]
    notice_lines = window.notice_bar.message_label.text().splitlines()
    assert notice_lines[0] == format_process_summary(0, 0, 11)
    assert notice_lines[1:11] == expected_lines[:10]
    assert notice_lines[-1] == strings.get("notice.more_failures", n=1)
    assert window.notice_bar.level == "error"
    dialog = window.process_dialog
    assert dialog.details_label.text().splitlines() == expected_lines
    line_height = dialog.details_label.fontMetrics().lineSpacing()
    assert dialog.details_scroll.height() == (
        theme.PROCESS_DETAIL_MAX_LINES * line_height + theme.SPACE_2
    )
    assert dialog.summary_label.text() == format_process_summary(0, 0, 11)
    assert theme.RED_TEXT in dialog.summary_label.styleSheet()
    assert dialog.is_running is False
