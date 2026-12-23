"""T-GUI-13 tests: About button, About dialog and application icon.

All tests run offscreen (pytest-qt) without pixel snapshots, blur or motion
assertions.  They cover FR-19/FR-17/AC-35 and ARCHITECTURE.md §11.10: the
always-enabled toolbar About button, the modal About dialog with its exact
strings/copyright, its three close paths and focus return, state/background
task preservation, the window icon and graceful resource fallback.
"""

from __future__ import annotations

import ast
import logging
import threading
from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import QItemSelectionModel, QPoint, QRunnable, QSize, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QPushButton, QToolButton

import imgconv
from imgconv.gui import app as app_module
from imgconv.gui import icons, strings, theme
from imgconv.gui.dialogs import AboutDialog
from imgconv.gui.main_window import MainWindow
from imgconv.gui.models import ImageItem

ROOT = Path(__file__).resolve().parents[1]
_TIMEOUT_MS = 5000

_EXECUTION_ACTION_KEYS = (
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
_ALWAYS_ENABLED_ACTION_KEYS = (
    "menu.import.file",
    "menu.import.dir",
    "menu.convert.pdf",
    "menu.ocr.lang.ch",
    "menu.ocr.lang.en",
    "menu.ocr.model_dir",
)
_BUSINESS_BUTTON_KEYS = ("import", "convert", "ocr_pdf", "process", "restore")


class FakeDialogProvider:
    def __init__(self, *, model_directory: Path | None = None) -> None:
        self.model_directory = model_directory

    def pick_files(self, parent=None):
        return []

    def pick_directory(self, parent=None):
        return None

    def pick_output_directory(self, parent=None):
        return None

    def pick_model_directory(self, parent=None):
        return self.model_directory


class _BlockingRunnable(QRunnable):
    """A ``batch_pool`` task that stays in flight until released."""

    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()
        self.cancel_calls = 0

    def run(self) -> None:
        self.started.set()
        self.release.wait(5.0)

    def cancel(self) -> None:
        self.cancel_calls += 1


def _write_image(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    Image.new("RGB", (60, 40), (120, 80, 40)).save(path)
    return path


def _item(uid: str, path: Path) -> ImageItem:
    return ImageItem(uid=uid, source_path=path, source_key=f"key-{uid}", display_name=path.name)


def _make_window(qtbot, provider: FakeDialogProvider | None = None) -> MainWindow:
    window = MainWindow(dialog_provider=provider or FakeDialogProvider())
    qtbot.addWidget(window)
    window.resize(1000, 700)
    window.show()
    qtbot.waitUntil(window.isVisible, timeout=_TIMEOUT_MS)
    window.activateWindow()
    qtbot.waitUntil(lambda: window.isActiveWindow(), timeout=_TIMEOUT_MS)
    return window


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


def _open_about_and(qtbot, window: MainWindow, handler) -> AboutDialog:
    """Click the About button and run *handler* inside the modal dialog."""
    seen: dict[str, object] = {"ticks": 0, "focus_ticks": 0}

    def poll() -> None:
        dialog = QApplication.activeModalWidget()
        if isinstance(dialog, AboutDialog):
            seen["dialog"] = dialog
            if not dialog.close_button.hasFocus() and int(seen["focus_ticks"]) < 100:
                seen["focus_ticks"] = int(seen["focus_ticks"]) + 1
                QTimer.singleShot(10, poll)
                return
            try:
                handler(dialog)
            except Exception as exc:  # pragma: no cover - re-raised after click returns
                seen["error"] = exc
                dialog.reject()
            return
        ticks = int(seen["ticks"]) + 1
        seen["ticks"] = ticks
        if ticks > 300:
            seen["error"] = AssertionError("AboutDialog did not become the active modal widget")
            return
        QTimer.singleShot(10, poll)

    QTimer.singleShot(10, poll)
    window.aboutButton.click()
    error = seen.get("error")
    if error is not None:
        raise error
    dialog = seen.get("dialog")
    assert isinstance(dialog, AboutDialog)
    return dialog


# --- icons and application icon ----------------------------------------------


def test_icons_resources_dir_load_app_icon_and_about_pixmap(qapp):
    assert icons.resources_dir() == ROOT / "resources"
    for name in ("load_app_icon", "resources_dir", "about_pixmap"):
        assert name in icons.__all__

    icon = icons.load_app_icon()
    assert not icon.isNull()
    sizes = set(icon.availableSizes())
    for side in (16, 32, 48, 64, 128, 256):
        assert QSize(side, side) in sizes

    pixmap = icons.about_pixmap(theme.DIALOG_ABOUT_ICON)
    assert not pixmap.isNull()
    assert pixmap.width() == theme.DIALOG_ABOUT_ICON == 96
    assert pixmap.height() == theme.DIALOG_ABOUT_ICON == 96
    assert pixmap.devicePixelRatio() == 1.0
    independent = pixmap.deviceIndependentSize()
    assert independent.width() == 96 and independent.height() == 96


def test_icons_resources_dir_prefers_packaged_layout(tmp_path, monkeypatch):
    packaged = tmp_path / "dist" / "imgconv-gui"
    (packaged / "resources" / "png").mkdir(parents=True)
    monkeypatch.setattr(icons.sys, "executable", str(packaged / "imgconv-gui.exe"))
    monkeypatch.setattr(icons.sys, "argv", [str(packaged / "imgconv-gui.exe")])
    assert icons.resources_dir() == (packaged / "resources")

    monkeypatch.setattr(icons.sys, "executable", str(tmp_path / "elsewhere" / "python"))
    monkeypatch.setattr(icons.sys, "argv", [str(tmp_path / "elsewhere" / "script.py")])
    assert icons.resources_dir() == ROOT / "resources"


def test_missing_resources_fall_back_without_raising(qapp, monkeypatch, caplog):
    monkeypatch.setattr(icons, "resources_dir", lambda: None)
    monkeypatch.setattr(icons, "_resource_warning_emitted", False)
    with caplog.at_level(logging.WARNING, logger="imgconv.gui.icons"):
        first = icons.load_app_icon()
        second = icons.load_app_icon()
        pixmap = icons.about_pixmap(96)
    assert first.isNull()
    assert second.isNull()
    assert pixmap.isNull()
    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert len(warnings) == 1


def test_app_main_installs_non_null_window_icon(qapp):
    assert app_module.main(["--smoke-test"]) == 0
    app = QApplication.instance()
    assert app is not None
    assert not app.windowIcon().isNull()


def test_app_main_smoke_test_fails_when_window_icon_is_null(qapp, monkeypatch):
    from PySide6.QtGui import QIcon

    monkeypatch.setattr(app_module.icons, "load_app_icon", lambda: QIcon())
    with pytest.raises(RuntimeError, match="windowIcon"):
        app_module.main(["--smoke-test"])


def test_gui_modules_do_not_import_qtsvg():
    for name in ("app.py", "dialogs.py", "icons.py", "main_window.py", "strings.py", "theme.py"):
        path = ROOT / "src" / "imgconv" / "gui" / name
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert "QtSvg" not in (node.module or ""), name
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    assert "QtSvg" not in alias.name, name


# --- About button and unchanged business toolbar rules ------------------------


def test_about_button_properties_and_business_buttons_unchanged(qtbot):
    window = _make_window(qtbot)
    button = window.aboutButton
    assert isinstance(button, QToolButton)
    assert button is window.about_button
    assert button.objectName() == "aboutButton"
    assert button.text() == strings.STRINGS["toolbar.about"] == "关于"
    tooltip = strings.STRINGS["toolbar.about.tooltip"]
    assert tooltip == "关于冰宁扫描助手"
    assert button.toolTip() == tooltip
    assert button.accessibleName() == tooltip
    assert button.menu() is None
    assert button.popupMode() != QToolButton.ToolButtonPopupMode.InstantPopup
    assert button.iconSize() == QSize(theme.ABOUT_ICON_SIZE, theme.ABOUT_ICON_SIZE)
    assert not button.icon().isNull()
    assert button.height() == theme.ABOUT_BUTTON_HEIGHT == 30
    assert button.font().pixelSize() == theme.FONT_FOOTNOTE_SIZE == 12
    assert button.font().weight() == 600
    assert button.focusPolicy() == Qt.FocusPolicy.StrongFocus
    qss = button.styleSheet()
    assert f"background-color: {theme.ABOUT_BUTTON_BG};" in qss
    assert f"border: {theme.CONTROL_BORDER_WIDTH}px solid {theme.SEP};" in qss
    assert f"border-radius: {theme.RADIUS_PILL}px;" in qss
    assert f"background-color: {theme.SURFACE};" in qss
    assert f"border-color: {theme.SEP_STRONG};" in qss
    assert f"background-color: {theme.FILL};" in qss
    assert f"solid {theme.ACCENT};" in qss

    # Exactly the five business big buttons; About is separate and menu-less.
    assert list(window.buttons) == list(_BUSINESS_BUTTON_KEYS)
    assert len(window.buttons) == 5
    assert len(window.tool_buttons) == 5
    assert button not in window.tool_buttons
    assert button not in window.buttons.values()
    assert all(item.menu() is not None for item in window.tool_buttons)

    # Empty list: business buttons stay enabled, execution actions grey out.
    assert window.is_list_empty()
    assert button.isEnabled()
    for key in _BUSINESS_BUTTON_KEYS:
        assert window.buttons[key].isEnabled()
    for key in _EXECUTION_ACTION_KEYS:
        assert window.actions[key].isEnabled() is False
    for key in _ALWAYS_ENABLED_ACTION_KEYS:
        assert window.actions[key].isEnabled() is True

    # Non-empty list: About stays enabled and execution actions become usable.
    path = ROOT / "resources" / "png" / "icon_16x16.png"
    window.image_model.append_items([_item("u0", path)])
    qtbot.waitUntil(lambda: window.grid.item_count() == 1, timeout=_TIMEOUT_MS)
    qtbot.waitUntil(lambda: not window.thumbnails.pending_keys, timeout=_TIMEOUT_MS)
    assert button.isEnabled()
    assert len(window.buttons) == 5
    assert len(window.tool_buttons) == 5
    for key in _EXECUTION_ACTION_KEYS:
        assert window.actions[key].isEnabled() is True
    for key in _ALWAYS_ENABLED_ACTION_KEYS:
        assert window.actions[key].isEnabled() is True


# --- About dialog contents and visual contract --------------------------------


def test_about_dialog_content_and_style(qtbot):
    window = _make_window(qtbot)

    def inspect(dialog: AboutDialog) -> None:
        assert dialog.objectName() == "aboutDialog"
        assert dialog.windowTitle() == strings.STRINGS["dialog.about.title"] == "关于"
        assert dialog.parentWidget() is window
        assert dialog.isModal()
        assert dialog.windowModality() == Qt.WindowModality.ApplicationModal
        assert dialog.card.width() == theme.DIALOG_ABOUT_WIDTH == 400
        card_qss = dialog.card.styleSheet()
        assert f"background-color: {theme.MENU_MATERIAL};" in card_qss
        assert f"border-radius: {theme.RADIUS_DIALOG}px;" in card_qss
        assert theme.DIALOG_ABOUT_RADIUS == 18
        assert theme.DIALOG_ABOUT_PADDING == (28, 28, 22)

        icon = dialog.findChild(QLabel, "aboutIcon")
        assert icon is dialog.icon_label
        assert icon.width() == theme.DIALOG_ABOUT_ICON == 96
        assert icon.height() == theme.DIALOG_ABOUT_ICON == 96
        pixmap = icon.pixmap()
        assert pixmap is not None and not pixmap.isNull()
        assert pixmap.width() == 96 and pixmap.height() == 96

        name = dialog.findChild(QLabel, "aboutName")
        assert name is dialog.name_label
        assert name.text() == strings.STRINGS["app.name"] == "冰宁扫描助手"
        assert name.font().pixelSize() == theme.FONT_ABOUT_NAME_SIZE == 20
        assert name.font().weight() == theme.FONT_ABOUT_NAME_WEIGHT == 700

        version = dialog.findChild(QLabel, "aboutVersion")
        assert version is dialog.version_label
        assert imgconv.__version__ in version.text()
        assert version.text() == strings.get("dialog.about.version", version=imgconv.__version__)
        assert version.font().pixelSize() == theme.FONT_FOOTNOTE_SIZE == 12

        desc = dialog.findChild(QLabel, "aboutDesc")
        assert desc is dialog.desc_label
        assert desc.text() == strings.STRINGS["dialog.about.desc"]
        assert desc.wordWrap() is True
        assert desc.font().pixelSize() == theme.FONT_BODY_SIZE == 13
        assert desc.property("lineHeight") == theme.LINE_HEIGHT_ABOUT_DESC == 1.6

        title = dialog.findChild(QLabel, "aboutCopyrightTitle")
        assert title is dialog.copyright_title_label
        assert title.text() == strings.STRINGS["dialog.about.copyright_title"] == "版权声明"
        assert title.font().pixelSize() == theme.FONT_HEADLINE_SIZE == 13
        assert title.font().weight() == theme.FONT_HEADLINE_WEIGHT == 600

        copyright_label = dialog.findChild(QLabel, "aboutCopyright")
        assert copyright_label is dialog.copyright_label
        assert copyright_label.text() == imgconv.COPYRIGHT_NOTICE
        assert copyright_label.textFormat() == Qt.TextFormat.PlainText
        assert copyright_label.wordWrap() is True
        flags = copyright_label.textInteractionFlags()
        assert flags & Qt.TextInteractionFlag.TextSelectableByMouse
        assert copyright_label.font().pixelSize() == theme.FONT_CAPTION_SIZE == 11
        assert copyright_label.font().weight() == theme.FONT_CAPTION_WEIGHT == 600
        block_qss = dialog.copyright_block.styleSheet()
        assert f"background-color: {theme.FILL};" in block_qss
        assert f"border-radius: {theme.RADIUS_MD}px;" in block_qss

        close = dialog.findChild(QPushButton, "aboutCloseButton")
        assert close is dialog.close_button
        assert close.text() == strings.STRINGS["dialog.about.close"] == "关闭"
        assert close.isDefault()
        assert close.minimumWidth() >= 96
        assert close.height() == theme.BUTTON_HEIGHT == 32
        assert close.font().pixelSize() == theme.FONT_BODY_SIZE == 13
        assert close.font().weight() == 600
        close_qss = close.styleSheet()
        assert f"background-color: {theme.ACCENT};" in close_qss
        assert f"color: {theme.LABEL_ON_ACCENT};" in close_qss
        assert f"border-radius: {theme.BUTTON_RADIUS}px;" in close_qss

        assert QApplication.activeModalWidget() is dialog
        assert QApplication.focusWidget() is close
        assert close.hasFocus()
        close.click()

    dialog = _open_about_and(qtbot, window, inspect)
    assert dialog.result() == QDialog.DialogCode.Accepted


def test_about_dialog_handles_missing_resources(qtbot, monkeypatch):
    monkeypatch.setattr(icons, "resources_dir", lambda: None)
    monkeypatch.setattr(icons, "_resource_warning_emitted", False)
    window = _make_window(qtbot)

    def inspect(dialog: AboutDialog) -> None:
        pixmap = dialog.icon_label.pixmap()
        assert pixmap is None or pixmap.isNull()
        assert dialog.icon_label.width() == 96
        assert dialog.name_label.text() == strings.STRINGS["app.name"]
        assert dialog.copyright_label.text() == imgconv.COPYRIGHT_NOTICE
        dialog.close_button.click()

    dialog = _open_about_and(qtbot, window, inspect)
    assert dialog.result() == QDialog.DialogCode.Accepted
    qtbot.waitUntil(lambda: window.aboutButton.hasFocus(), timeout=_TIMEOUT_MS)


# --- close paths, overlay click and focus return ------------------------------


@pytest.mark.parametrize("close_path", ["close_button", "escape", "overlay"])
def test_about_three_close_paths_and_focus_return(qtbot, close_path):
    window = _make_window(qtbot)

    def inspect(dialog: AboutDialog) -> None:
        assert QApplication.activeModalWidget() is dialog
        assert QApplication.focusWidget() is dialog.close_button
        if close_path == "close_button":
            dialog.close_button.click()
        elif close_path == "escape":
            QTest.keyClick(dialog, Qt.Key.Key_Escape)
        else:
            blank = QPoint(theme.SPACE_1, theme.SPACE_1)
            assert not dialog.card.geometry().contains(blank)
            QTest.mouseClick(dialog, Qt.MouseButton.LeftButton, pos=blank)

    dialog = _open_about_and(qtbot, window, inspect)
    expected = (
        QDialog.DialogCode.Accepted if close_path == "close_button" else QDialog.DialogCode.Rejected
    )
    assert dialog.result() == expected
    qtbot.waitUntil(lambda: QApplication.activeModalWidget() is None, timeout=_TIMEOUT_MS)
    qtbot.waitUntil(lambda: window.aboutButton.hasFocus(), timeout=_TIMEOUT_MS)
    assert QApplication.focusWidget() is window.aboutButton


def test_click_inside_about_card_does_not_close(qtbot):
    window = _make_window(qtbot)

    def inspect(dialog: AboutDialog) -> None:
        center = dialog.card.geometry().center()
        assert dialog.card.geometry().contains(center)
        QTest.mouseClick(dialog, Qt.MouseButton.LeftButton, pos=center)
        assert dialog.isVisible()
        assert QApplication.activeModalWidget() is dialog
        dialog.close_button.click()

    dialog = _open_about_and(qtbot, window, inspect)
    assert dialog.result() == QDialog.DialogCode.Accepted


def test_about_button_closes_open_menus_before_opening_dialog(qtbot):
    window = _make_window(qtbot)
    menu = window.menus["import"]
    menu.popup(window.mapToGlobal(QPoint(theme.SPACE_1, theme.SPACE_1)))
    qtbot.waitUntil(menu.isVisible, timeout=_TIMEOUT_MS)

    observed: dict[str, bool] = {}

    def inspect(dialog: AboutDialog) -> None:
        observed["menu_visible"] = menu.isVisible()
        observed["modal_is_dialog"] = QApplication.activeModalWidget() is dialog
        dialog.close_button.click()

    dialog = _open_about_and(qtbot, window, inspect)
    assert observed == {"menu_visible": False, "modal_is_dialog": True}
    assert dialog.result() == QDialog.DialogCode.Accepted


def test_about_button_closes_open_context_menu_before_opening_dialog(qtbot):
    window = _make_window(qtbot)
    menu = window.grid.build_context_menu()
    assert window.grid.last_context_menu is menu
    menu.popup(window.mapToGlobal(QPoint(theme.SPACE_1, theme.SPACE_1)))
    qtbot.waitUntil(menu.isVisible, timeout=_TIMEOUT_MS)

    observed: dict[str, bool] = {}

    def inspect(dialog: AboutDialog) -> None:
        observed["menu_visible"] = menu.isVisible()
        dialog.close_button.click()

    _open_about_and(qtbot, window, inspect)
    assert observed == {"menu_visible": False}


# --- state preservation and background task safety ----------------------------


def test_about_open_close_preserves_session_and_background_task(qtbot, tmp_path):
    sources = tmp_path / "sources"
    paths = [_write_image(sources, f"img{index}.png") for index in range(3)]
    model_dir = tmp_path / "models"
    model_dir.mkdir()
    provider = FakeDialogProvider(model_directory=model_dir)
    window = _make_window(qtbot, provider)
    window.image_model.append_items([_item(f"u{index}", path) for index, path in enumerate(paths)])
    qtbot.waitUntil(lambda: window.grid.item_count() == 3, timeout=_TIMEOUT_MS)
    qtbot.waitUntil(lambda: not window.thumbnails.pending_keys, timeout=_TIMEOUT_MS)

    _select_rows(window, 1)
    zoom_width = window.grid.zoom_in()
    assert zoom_width != theme.CELL_DEFAULT
    dialog = window.process_dialog
    window.actions["menu.process.settings"].trigger()
    qtbot.waitUntil(dialog.isVisible, timeout=_TIMEOUT_MS)
    dialog.perspective_check.setChecked(True)
    dialog.grayscale_check.setChecked(True)
    dialog.brightness_check.setChecked(True)
    dialog.brightness_manual_radio.setChecked(True)
    dialog.brightness_spin.lineEdit().setText("25")
    params_before = dialog.build_params()

    window._set_ocr_lang("en")
    window.actions["menu.ocr.model_dir"].trigger()
    assert window.ocr_lang == "en"
    assert window.ocr_langs == ("en",)
    assert window.ocr_model_dir == model_dir
    window.grid.set_running_uids({"u1"})

    before = {
        "uids": window.image_model.uids(),
        "selected": window.grid.selected_uids(),
        "zoom": window.grid.cell_width,
        "zoom_label": window.status_bar.zoom_label.text(),
        "params": params_before,
        "process_visible": dialog.isVisible(),
        "process_scope": dialog.scope_label.text(),
        "ocr_lang": window.ocr_lang,
        "ocr_lang_checked": window.actions["menu.ocr.lang.en"].isChecked(),
        "ocr_lang_label": window.status_bar.ocr_lang_label.text(),
        "model_dir": window.ocr_model_dir,
        "effective_model_dir": window.effective_ocr_model_dir(),
        "model_label": window.status_bar.model_label.text(),
        "model_reset_enabled": window.actions["menu.ocr.model_reset"].isEnabled(),
        "running_uids": set(window.grid.running_uids),
        "notice_hidden": window.notice_bar.isHidden(),
    }

    task = _BlockingRunnable()
    window.batch_pool.start(task)
    try:
        assert task.started.wait(3.0)
        assert window.batch_pool.activeThreadCount() >= 1

        def inspect(about: AboutDialog) -> None:
            assert not task.release.is_set()
            assert window.batch_pool.activeThreadCount() >= 1
            about.close_button.click()

        about = _open_about_and(qtbot, window, inspect)
        assert about.result() == QDialog.DialogCode.Accepted

        assert not task.release.is_set()
        assert task.cancel_calls == 0
        assert window.batch_pool.activeThreadCount() >= 1
    finally:
        task.release.set()
        window.batch_pool.waitForDone(3000)

    after = {
        "uids": window.image_model.uids(),
        "selected": window.grid.selected_uids(),
        "zoom": window.grid.cell_width,
        "zoom_label": window.status_bar.zoom_label.text(),
        "params": dialog.build_params(),
        "process_visible": dialog.isVisible(),
        "process_scope": dialog.scope_label.text(),
        "ocr_lang": window.ocr_lang,
        "ocr_lang_checked": window.actions["menu.ocr.lang.en"].isChecked(),
        "ocr_lang_label": window.status_bar.ocr_lang_label.text(),
        "model_dir": window.ocr_model_dir,
        "effective_model_dir": window.effective_ocr_model_dir(),
        "model_label": window.status_bar.model_label.text(),
        "model_reset_enabled": window.actions["menu.ocr.model_reset"].isEnabled(),
        "running_uids": set(window.grid.running_uids),
        "notice_hidden": window.notice_bar.isHidden(),
    }
    assert after == before
    assert window.aboutButton.isEnabled()
    assert window.status_bar.total_label.text() == strings.get("status.total", total=3)
    assert window.status_bar.selected_label.text() == strings.get("status.selected", selected=1)
    qtbot.waitUntil(lambda: window.aboutButton.hasFocus(), timeout=_TIMEOUT_MS)


def test_about_dialog_title_and_strings_use_single_sources():
    assert strings.STRINGS["dialog.about.title"] == "关于"
    assert strings.STRINGS["dialog.about.version"] == "版本 {version} · ImageConv 桌面端"
    assert strings.STRINGS["dialog.about.copyright_title"] == "版权声明"
    assert strings.STRINGS["dialog.about.close"] == "关闭"
    assert "Copyright" not in strings.STRINGS["dialog.about.desc"]
    for key, value in strings.STRINGS.items():
        if key.startswith("dialog.about"):
            assert "Bingning Technology" not in value
    assert "冰宁科技" in imgconv.COPYRIGHT_NOTICE
