"""Issue #67 tests: main window exit control and native close button."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QSize, Qt
from PySide6.QtWidgets import QApplication, QToolButton

from imgconv.gui import strings, theme
from imgconv.gui.main_window import MainWindow
from imgconv.gui.models import ImageItem

_TIMEOUT_MS = 5000


def _make_window(qtbot) -> MainWindow:
    window = MainWindow()
    qtbot.addWidget(window)
    window.resize(1000, 700)
    window.show()
    qtbot.waitUntil(window.isVisible, timeout=_TIMEOUT_MS)
    window.activateWindow()
    return window


def test_main_window_keeps_os_close_hint_and_has_close_button(qtbot):
    window = _make_window(qtbot)
    assert not (window.windowFlags() & Qt.WindowType.FramelessWindowHint)
    assert window.windowFlags() & Qt.WindowType.WindowCloseButtonHint
    assert QApplication.quitOnLastWindowClosed() is True

    button = window.closeButton
    assert isinstance(button, QToolButton)
    assert button is window.close_button
    assert button.objectName() == "closeButton"
    assert button.parentWidget() is window.toolbar
    tooltip = strings.STRINGS["toolbar.close.tooltip"]
    assert tooltip == "关闭应用"
    assert button.toolTip() == tooltip
    assert button.accessibleName() == tooltip
    assert button.accessibleDescription() == strings.STRINGS["toolbar.close"] == "关闭"
    assert button.menu() is None
    assert button.popupMode() != QToolButton.ToolButtonPopupMode.InstantPopup
    assert button.iconSize() == QSize(theme.ABOUT_ICON_SIZE, theme.ABOUT_ICON_SIZE)
    assert not button.icon().isNull()
    assert button.size() == QSize(theme.ABOUT_BUTTON_HEIGHT, theme.ABOUT_BUTTON_HEIGHT)
    assert button.focusPolicy() == Qt.FocusPolicy.StrongFocus
    assert button.isEnabled()

    qss = button.styleSheet()
    assert f"background-color: {theme.ABOUT_BUTTON_BG};" in qss
    assert f"border: {theme.CONTROL_BORDER_WIDTH}px solid {theme.SEP};" in qss
    assert f"border-radius: {theme.RADIUS_PILL}px;" in qss
    assert f"background-color: {theme.SURFACE};" in qss
    assert f"border-color: {theme.SEP_STRONG};" in qss
    assert f"background-color: {theme.FILL};" in qss
    assert f"solid {theme.ACCENT};" in qss

    assert len(window.tool_buttons) == 5
    assert button not in window.tool_buttons
    assert button not in window.buttons.values()
    assert window.aboutButton.isEnabled()

    # The exit control stays available regardless of list state.
    window.image_model.append_items(
        [
            ImageItem(
                uid="u1",
                source_path=Path("image.png"),
                source_key="key-u1",
                display_name="image.png",
            )
        ]
    )
    assert button.isEnabled()


def test_close_button_closes_window_through_close_event(qtbot):
    window = _make_window(qtbot)
    seen: list[bool] = []

    class _CloseFilter(QObject):
        def eventFilter(self, watched, event) -> bool:  # noqa: N802
            if event.type() == QEvent.Type.Close:
                seen.append(True)
            return False

    event_filter = _CloseFilter()
    window.installEventFilter(event_filter)
    qtbot.mouseClick(window.closeButton, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=_TIMEOUT_MS)
    assert seen
