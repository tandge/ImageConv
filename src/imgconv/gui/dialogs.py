"""Dialog provider and NoticeBar (ARCHITECTURE.md §10.1/§11.6; T-GUI-01).

``DialogProvider`` isolates system file/directory pickers behind an
injectable interface so tests and later tasks can substitute fakes; the
default :class:`QtDialogProvider` wraps ``QFileDialog`` with the exact
strings from :mod:`imgconv.gui.strings`.  :class:`NoticeBar` is the
non-modal notification pill shown above the status bar: only the newest
message is visible, ``info``/``success`` auto-hide after 6 s (configurable
for tests), ``warning``/``error`` persist until dismissed or replaced, and
no modal ``QMessageBox`` is ever used for file-level errors.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from imgconv.gui import strings, theme

__all__ = ["DialogProvider", "NoticeBar", "QtDialogProvider"]


class DialogProvider(Protocol):
    """Injectable picker interface used by the main window."""

    def pick_files(self, parent: QWidget | None = None) -> list[Path]:
        """Return chosen image files (empty list when cancelled)."""

    def pick_directory(self, parent: QWidget | None = None) -> Path | None:
        """Return a chosen input directory, or ``None`` when cancelled."""

    def pick_output_directory(self, parent: QWidget | None = None) -> Path | None:
        """Return a chosen export directory, or ``None`` when cancelled."""

    def pick_model_directory(self, parent: QWidget | None = None) -> Path | None:
        """Return a chosen OCR model directory, or ``None`` when cancelled."""


class QtDialogProvider:
    """Default provider backed by the native ``QFileDialog`` static calls."""

    def __init__(self, parent: QWidget | None = None) -> None:
        self._parent = parent

    def _resolve_parent(self, parent: QWidget | None) -> QWidget | None:
        return parent if parent is not None else self._parent

    def pick_files(self, parent: QWidget | None = None) -> list[Path]:
        files, _ = QFileDialog.getOpenFileNames(
            self._resolve_parent(parent),
            strings.STRINGS["dialog.file.title"],
            "",
            strings.STRINGS["dialog.file.filter"],
        )
        return [Path(path) for path in files]

    def _pick_dir(self, parent: QWidget | None, title_key: str) -> Path | None:
        selected = QFileDialog.getExistingDirectory(
            self._resolve_parent(parent), strings.STRINGS[title_key]
        )
        return Path(selected) if selected else None

    def pick_directory(self, parent: QWidget | None = None) -> Path | None:
        return self._pick_dir(parent, "dialog.dir.title")

    def pick_output_directory(self, parent: QWidget | None = None) -> Path | None:
        return self._pick_dir(parent, "dialog.output.title")

    def pick_model_directory(self, parent: QWidget | None = None) -> Path | None:
        return self._pick_dir(parent, "dialog.model_dir.title")


def _font(size: int, weight: int) -> QFont:
    font = QFont()
    font.setFamilies(list(theme.FONT_FAMILY_LIST))
    font.setPixelSize(size)
    font.setWeight(QFont.Weight(weight))
    return font


class NoticeBar(QWidget):
    """Non-modal notification pill shown above the status bar (UI-Spec §4.7)."""

    LEVELS = ("info", "success", "warning", "error")
    _GLYPHS = {"info": "i", "success": "✓", "warning": "!", "error": "✕"}
    _COLORS = {
        "info": theme.ACCENT,
        "success": theme.GREEN,
        "warning": theme.ORANGE,
        "error": theme.RED,
    }
    _TINTS = {
        "info": theme.NOTICE_TINT_INFO,
        "success": theme.NOTICE_TINT_SUCCESS,
        "warning": theme.NOTICE_TINT_WARNING,
        "error": theme.NOTICE_TINT_ERROR,
    }

    def __init__(self, parent: QWidget | None = None, *, auto_hide_ms: int | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("noticeBar")
        self._auto_hide_ms = (
            theme.NOTICE_AUTO_HIDE_MS if auto_hide_ms is None else int(auto_hide_ms)
        )
        self._level = "info"

        outer = QVBoxLayout(self)
        outer.setContentsMargins(
            theme.NOTICE_MARGIN_H, 0, theme.NOTICE_MARGIN_H, theme.NOTICE_MARGIN_BOTTOM
        )
        outer.setSpacing(0)

        self.frame = QFrame(self)
        self.frame.setObjectName("noticeFrame")
        frame_layout = QHBoxLayout(self.frame)
        frame_layout.setContentsMargins(
            theme.NOTICE_PADDING_H,
            theme.NOTICE_PADDING_V,
            theme.NOTICE_PADDING_H,
            theme.NOTICE_PADDING_V,
        )
        frame_layout.setSpacing(theme.NOTICE_SPACING)

        self.icon_label = QLabel(self.frame)
        self.icon_label.setObjectName("noticeIcon")
        self.icon_label.setFixedSize(theme.NOTICE_ICON_SIZE, theme.NOTICE_ICON_SIZE)
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon_label.setFont(_font(theme.FONT_CAPTION_SIZE, theme.FONT_CAPTION_WEIGHT))
        frame_layout.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignTop)

        self.message_label = QLabel(self.frame)
        self.message_label.setObjectName("noticeMessage")
        self.message_label.setWordWrap(True)
        self.message_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.message_label.setFont(_font(theme.FONT_BODY_SIZE, theme.FONT_BODY_WEIGHT))
        self.message_label.setStyleSheet(f"color: {theme.LABEL};")
        frame_layout.addWidget(self.message_label, 1)

        self.close_button = QToolButton(self.frame)
        self.close_button.setObjectName("noticeCloseButton")
        self.close_button.setText("✕")
        self.close_button.setFixedSize(theme.NOTICE_CLOSE_SIZE, theme.NOTICE_CLOSE_SIZE)
        self.close_button.setAutoRaise(True)
        self.close_button.setToolTip(strings.STRINGS["notice.close"])
        self.close_button.setAccessibleName(strings.STRINGS["notice.close"])
        self.close_button.clicked.connect(self.dismiss)
        frame_layout.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignTop)

        outer.addWidget(self.frame)

        self.auto_hide_timer = QTimer(self)
        self.auto_hide_timer.setSingleShot(True)
        self.auto_hide_timer.timeout.connect(self.dismiss)
        self.hide()

    @property
    def level(self) -> str:
        """Level of the message currently displayed."""
        return self._level

    def show_notice(self, text: str, level: str = "info") -> None:
        """Show *text* at *level*, replacing any previous notification."""
        if level not in self.LEVELS:
            raise ValueError(f"unknown notice level: {level!r}")
        self._level = level
        self.message_label.setText(text)
        self.icon_label.setText(self._GLYPHS[level])
        color = self._COLORS[level]
        tint = self._TINTS[level]
        radius = theme.NOTICE_ICON_SIZE // 2
        self.icon_label.setStyleSheet(
            f"background-color: {color}; color: {theme.LABEL_ON_ACCENT}; "
            f"border-radius: {radius}px;"
        )
        close_radius = theme.NOTICE_CLOSE_SIZE // 2
        self.close_button.setStyleSheet(
            f"QToolButton {{ border: none; border-radius: {close_radius}px; "
            f"color: {theme.LABEL_2}; }}"
            f"QToolButton:hover {{ background-color: {theme.FILL}; }}"
            f"QToolButton:pressed {{ background-color: {theme.FILL_STRONG}; }}"
        )
        self.frame.setStyleSheet(
            f"QFrame#noticeFrame {{ background-color: {tint}; "
            f"border: 1px solid {theme.SEP}; "
            f"border-radius: {theme.NOTICE_RADIUS}px; }}"
        )
        self.show()
        self.raise_()
        if level in ("info", "success") and self._auto_hide_ms > 0:
            self.auto_hide_timer.start(self._auto_hide_ms)
        else:
            self.auto_hide_timer.stop()

    def dismiss(self) -> None:
        """Hide the current notification and cancel its auto-hide timer."""
        self.auto_hide_timer.stop()
        self.hide()
