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

import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Protocol

from PySide6.QtCore import QEvent, QPoint, QRectF, QSignalBlocker, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QIntValidator,
    QPainter,
    QPainterPath,
    QPen,
    QValidator,
)
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

import imgconv
from imgconv.gui import icons, strings, theme
from imgconv.gui.models import ProcessParams, format_process_summary

__all__ = [
    "AboutDialog",
    "DialogProvider",
    "ImageProcessDialog",
    "NoticeBar",
    "QtDialogProvider",
]

_INTEGER_RE = re.compile(r"[+-]?\d+")
_TONE_MIN = -100
_TONE_MAX = 100
_DPI_MIN = 1
_DPI_MAX = 2400
_DPI_DEFAULT = 300
_DPI_PRESETS = (100, 150, 200, 300, 600)


def _qcolor(token: str) -> QColor:
    red, green, blue, alpha = theme.parse_color(token)
    return QColor(red, green, blue, alpha)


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


_SHADOW_RE = re.compile(
    r"(-?\d+(?:\.\d+)?)px\s+(-?\d+(?:\.\d+)?)px\s+(-?\d+(?:\.\d+)?)px\s+"
    r"(rgba?\([^)]+\)|#[0-9A-Fa-f]{6})"
)


def _shadow_from_css(css: str) -> tuple[float, float, float, QColor]:
    """Return ``(dx, dy, blur, color)`` for the first CSS box-shadow layer."""
    match = _SHADOW_RE.search(css)
    if match is None:
        return (
            0.0,
            0.0,
            float(theme.DIALOG_PROCESS_SHADOW_BLUR),
            _qcolor(theme.DIALOG_PROCESS_SHADOW_COLOR),
        )
    dx, dy, blur = (float(match.group(index)) for index in (1, 2, 3))
    return dx, dy, blur, _qcolor(match.group(4))


class _AboutIconLabel(QLabel):
    """96px application icon label with rounded clipping and empty placeholder."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("aboutIcon")
        self.setFixedSize(theme.DIALOG_ABOUT_ICON, theme.DIALOG_ABOUT_ICON)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)

    def paintEvent(self, event) -> None:  # noqa: N802
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        rect = QRectF(0.0, 0.0, float(self.width()), float(self.height()))
        radius = float(theme.DIALOG_ABOUT_ICON_RADIUS)
        path = QPainterPath()
        path.addRoundedRect(rect, radius, radius)
        painter.setClipPath(path)
        pixmap = self.pixmap()
        if pixmap is not None and not pixmap.isNull():
            painter.drawPixmap(self.rect(), pixmap)
        else:
            painter.fillPath(path, _qcolor(theme.FILL))
        painter.end()


class AboutDialog(QDialog):
    """Modal About dialog with app icon, version and verbatim copyright.

    Visual contract: UI-Spec v1.2 §3.5/§4.10; ARCHITECTURE.md §11.10 / ADR-36.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setObjectName("aboutDialog")
        self.setWindowTitle(strings.STRINGS["dialog.about.title"])
        self.setModal(True)
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAutoFillBackground(False)
        self._build_ui()
        self._fit_to_parent()

    # --- construction ------------------------------------------------------

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(theme.SPACE_6, theme.SPACE_6, theme.SPACE_6, theme.SPACE_6)
        outer.setSpacing(0)
        outer.addStretch(1)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        row.addStretch(1)

        self.card = QFrame(self)
        self.card.setObjectName("aboutCard")
        self.card.setFixedWidth(theme.DIALOG_ABOUT_WIDTH)
        self.card.setStyleSheet(
            f"QFrame#aboutCard {{ background-color: {theme.MENU_MATERIAL}; "
            f"border: {theme.CONTROL_BORDER_WIDTH}px solid {theme.SEP}; "
            f"border-radius: {theme.DIALOG_ABOUT_RADIUS}px; }}"
        )
        dx, dy, blur, color = _shadow_from_css(theme.SHADOW_3)
        self.card_shadow = QGraphicsDropShadowEffect(self.card)
        self.card_shadow.setBlurRadius(blur)
        self.card_shadow.setOffset(dx, dy)
        self.card_shadow.setColor(color)
        self.card.setGraphicsEffect(self.card_shadow)
        row.addWidget(self.card)
        row.addStretch(1)
        outer.addLayout(row)
        outer.addStretch(1)

        card_layout = QVBoxLayout(self.card)
        padding_top, padding_h, padding_bottom = theme.DIALOG_ABOUT_PADDING
        card_layout.setContentsMargins(padding_h, padding_top, padding_h, padding_bottom)
        card_layout.setSpacing(0)

        self.icon_label = _AboutIconLabel(self.card)
        pixmap = icons.about_pixmap(theme.DIALOG_ABOUT_ICON)
        if not pixmap.isNull():
            self.icon_label.setPixmap(pixmap)
        self.icon_shadow = QGraphicsDropShadowEffect(self.icon_label)
        self.icon_shadow.setBlurRadius(float(theme.DIALOG_ABOUT_ICON_RADIUS))
        self.icon_shadow.setOffset(0.0, float(theme.SPACE_2))
        self.icon_shadow.setColor(_qcolor(theme.DIALOG_PROCESS_SHADOW_COLOR))
        self.icon_label.setGraphicsEffect(self.icon_shadow)
        card_layout.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignHCenter)

        card_layout.addSpacing(theme.SPACE_3)
        self.name_label = QLabel(strings.STRINGS["app.name"], self.card)
        self.name_label.setObjectName("aboutName")
        self.name_label.setFont(_font(theme.FONT_ABOUT_NAME_SIZE, theme.FONT_ABOUT_NAME_WEIGHT))
        self.name_label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.name_label.setStyleSheet(f"color: {theme.LABEL};")
        card_layout.addWidget(self.name_label)

        card_layout.addSpacing(theme.SPACE_1)
        self.version_label = QLabel(
            strings.get("dialog.about.version", version=imgconv.__version__), self.card
        )
        self.version_label.setObjectName("aboutVersion")
        self.version_label.setFont(_font(theme.FONT_FOOTNOTE_SIZE, theme.FONT_FOOTNOTE_WEIGHT))
        self.version_label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.version_label.setStyleSheet(f"color: {theme.LABEL_2};")
        card_layout.addWidget(self.version_label)

        card_layout.addSpacing(theme.SPACE_3)
        self.desc_label = QLabel(strings.STRINGS["dialog.about.desc"], self.card)
        self.desc_label.setObjectName("aboutDesc")
        self.desc_label.setFont(_font(theme.FONT_BODY_SIZE, theme.FONT_BODY_WEIGHT))
        self.desc_label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.desc_label.setWordWrap(True)
        self.desc_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.desc_label.setStyleSheet(f"color: {theme.LABEL_2};")
        self.desc_label.setProperty("lineHeight", theme.LINE_HEIGHT_ABOUT_DESC)
        card_layout.addWidget(self.desc_label)

        card_layout.addSpacing(theme.SPACE_4)
        self.copyright_block = QFrame(self.card)
        self.copyright_block.setObjectName("aboutCopyrightBlock")
        self.copyright_block.setStyleSheet(
            f"QFrame#aboutCopyrightBlock {{ background-color: {theme.FILL}; "
            f"border: none; border-radius: {theme.RADIUS_MD}px; }}"
        )
        block_layout = QVBoxLayout(self.copyright_block)
        block_layout.setContentsMargins(theme.SPACE_3, theme.SPACE_3, theme.SPACE_3, theme.SPACE_3)
        block_layout.setSpacing(theme.SPACE_1)

        self.copyright_title_label = QLabel(
            strings.STRINGS["dialog.about.copyright_title"], self.copyright_block
        )
        self.copyright_title_label.setObjectName("aboutCopyrightTitle")
        self.copyright_title_label.setFont(
            _font(theme.FONT_HEADLINE_SIZE, theme.FONT_HEADLINE_WEIGHT)
        )
        self.copyright_title_label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.copyright_title_label.setStyleSheet(f"color: {theme.LABEL};")
        block_layout.addWidget(self.copyright_title_label)

        self.copyright_label = QLabel(imgconv.COPYRIGHT_NOTICE, self.copyright_block)
        self.copyright_label.setObjectName("aboutCopyright")
        self.copyright_label.setFont(_font(theme.FONT_CAPTION_SIZE, theme.FONT_CAPTION_WEIGHT))
        self.copyright_label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.copyright_label.setWordWrap(True)
        self.copyright_label.setTextFormat(Qt.TextFormat.PlainText)
        self.copyright_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.copyright_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self.copyright_label.setStyleSheet(f"color: {theme.LABEL_2}; background: transparent;")
        block_layout.addWidget(self.copyright_label)
        card_layout.addWidget(self.copyright_block)

        card_layout.addSpacing(theme.SPACE_5)
        self.close_button = QPushButton(strings.STRINGS["dialog.about.close"], self.card)
        self.close_button.setObjectName("aboutCloseButton")
        self.close_button.setFixedHeight(theme.BUTTON_HEIGHT)
        self.close_button.setMinimumWidth(theme.DIALOG_ABOUT_ICON)
        self.close_button.setFont(_font(theme.FONT_BODY_SIZE, theme.FONT_HEADLINE_WEIGHT))
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_button.setDefault(True)
        self.close_button.setAutoDefault(True)
        self.close_button.setStyleSheet(
            f"QPushButton#aboutCloseButton {{ background-color: {theme.ACCENT}; "
            f"color: {theme.LABEL_ON_ACCENT}; border: none; "
            f"border-radius: {theme.BUTTON_RADIUS}px; "
            f"padding: 0px {theme.SPACE_4}px; }}"
            f"QPushButton#aboutCloseButton:hover {{ background-color: {theme.ACCENT_HOVER}; }}"
            f"QPushButton#aboutCloseButton:pressed {{ "
            f"background-color: {theme.ACCENT_PRESSED}; }}"
        )
        self.close_button.clicked.connect(self.accept)
        card_layout.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignHCenter)

        self.about_icon = self.icon_label
        self.about_name = self.name_label
        self.about_version = self.version_label
        self.about_desc = self.desc_label
        self.about_copyright_title = self.copyright_title_label
        self.about_copyright = self.copyright_label
        self.about_close_button = self.close_button

    # --- geometry / lifecycle ---------------------------------------------

    def _fit_to_parent(self) -> None:
        parent = self.parentWidget()
        if parent is not None:
            window = parent.window()
            top_left = window.mapToGlobal(QPoint(0, 0))
            self.setGeometry(top_left.x(), top_left.y(), window.width(), window.height())
            self._update_card_width()
            return
        self.card.setFixedWidth(theme.DIALOG_ABOUT_WIDTH)
        layout = self.card.layout()
        if layout is not None:
            layout.activate()
        self.adjustSize()
        self._update_card_width()

    def _update_card_width(self) -> None:
        available = self.width() - 2 * theme.SPACE_6
        width = max(1, min(theme.DIALOG_ABOUT_WIDTH, available))
        if self.card.width() != width:
            self.card.setFixedWidth(width)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if hasattr(self, "card"):
            self._update_card_width()

    def _focus_close_button(self) -> None:
        if self.isVisible():
            self.close_button.setFocus(Qt.FocusReason.OtherFocusReason)

    def showEvent(self, event) -> None:  # noqa: N802
        self._fit_to_parent()
        super().showEvent(event)
        self.activateWindow()
        self.close_button.setFocus(Qt.FocusReason.OtherFocusReason)
        QTimer.singleShot(0, self._focus_close_button)

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if (
            event.type() == QEvent.Type.ActivationChange
            and self.isActiveWindow()
            and hasattr(self, "close_button")
        ):
            self.close_button.setFocus(Qt.FocusReason.OtherFocusReason)

    def paintEvent(self, event) -> None:  # noqa: N802
        del event
        painter = QPainter(self)
        painter.fillRect(self.rect(), _qcolor(theme.OVERLAY))
        painter.end()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if not self.card.geometry().contains(event.position().toPoint()):
            self.reject()
            event.accept()
            return
        super().mousePressEvent(event)


def _field_stylesheet(kind: str, object_name: str, *, border: str) -> str:
    """Return the QSS for one process-panel input field (UI-Spec §4.5)."""
    style = (
        f"{kind}#{object_name} {{"
        f" background-color: {theme.SURFACE}; color: {theme.LABEL};"
        f" border: {theme.CONTROL_BORDER_WIDTH}px solid {border};"
        f" border-radius: {theme.RADIUS_SM}px;"
        f" padding: 0px {theme.SPACE_2}px; }}"
        f"{kind}#{object_name}:disabled {{"
        f" background-color: {theme.FILL}; color: {theme.LABEL_DISABLED};"
        f" border: none; }}"
        f"{kind}#{object_name} QLineEdit {{"
        f" background: transparent; border: none; color: {theme.LABEL};"
        f" padding: 0px; }}"
        f"{kind}#{object_name} QLineEdit:disabled {{"
        f" color: {theme.LABEL_DISABLED}; }}"
    )
    if kind == "QComboBox":
        style += (
            f"QComboBox#{object_name}::drop-down {{"
            f" border: none; width: {theme.SPACE_4}px; }}"
            f"QComboBox#{object_name} QAbstractItemView {{"
            f" background-color: {theme.SURFACE}; color: {theme.LABEL};"
            f" border: 1px solid {theme.SEP};"
            f" selection-background-color: {theme.ACCENT};"
            f" selection-color: {theme.LABEL_ON_ACCENT}; }}"
        )
    return style


class _CheckBox(QCheckBox):
    """Theme-painted 16px checkbox (UI-Spec v1.2 §4.6)."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setFont(_font(theme.FONT_BODY_SIZE, theme.FONT_FILENAME_WEIGHT))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def sizeHint(self) -> QSize:  # noqa: N802
        return self._preferred_size()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self._preferred_size()

    def _preferred_size(self) -> QSize:
        metrics = QFontMetrics(self.font())
        text_width = metrics.horizontalAdvance(self.text()) if self.text() else 0
        width = theme.CHECKBOX_SIZE + (theme.SPACE_2 + text_width if text_width else 0)
        height = max(theme.CHECKBOX_SIZE, metrics.height())
        return QSize(width, height)

    def _indicator_rect(self) -> QRectF:
        return QRectF(
            0.0,
            (self.height() - theme.CHECKBOX_SIZE) / 2.0,
            float(theme.CHECKBOX_SIZE),
            float(theme.CHECKBOX_SIZE),
        )

    def _paint_focus_ring(self, painter: QPainter, box: QRectF) -> None:
        if not self.hasFocus():
            return
        pen = QPen(_qcolor(theme.ACCENT_OUTLINE))
        pen.setWidthF(float(theme.CONTROL_FOCUS_RING_WIDTH))
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        half = float(theme.CONTROL_FOCUS_RING_WIDTH) / 2.0
        radius = float(theme.CHECKBOX_RADIUS) + half
        painter.drawRoundedRect(box.adjusted(-half, -half, half, half), radius, radius)

    def _paint_label(self, painter: QPainter, box: QRectF) -> None:
        if not self.text():
            return
        painter.setFont(self.font())
        token = theme.LABEL if self.isEnabled() else theme.LABEL_DISABLED
        painter.setPen(_qcolor(token))
        left = box.right() + float(theme.SPACE_2)
        text_rect = QRectF(left, 0.0, max(0.0, self.width() - left), float(self.height()))
        flags = int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        painter.drawText(text_rect, flags, self.text())

    def paintEvent(self, event) -> None:  # noqa: N802
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        box = self._indicator_rect()
        self._paint_focus_ring(painter, box)
        enabled = self.isEnabled()
        accent = _qcolor(theme.ACCENT if enabled else theme.LABEL_DISABLED)
        if self.isChecked():
            fill = accent
            border = accent
        else:
            fill = _qcolor(theme.SURFACE)
            border = _qcolor(theme.SEP_STRONG if enabled else theme.SEP)
        pen = QPen(border)
        pen.setWidthF(float(theme.CHECKBOX_BORDER_WIDTH))
        painter.setPen(pen)
        painter.setBrush(fill)
        half = float(theme.CHECKBOX_BORDER_WIDTH) / 2.0
        painter.drawRoundedRect(
            box.adjusted(half, half, -half, -half),
            float(theme.CHECKBOX_RADIUS),
            float(theme.CHECKBOX_RADIUS),
        )
        if self.isChecked():
            check_pen = QPen(_qcolor(theme.LABEL_ON_ACCENT))
            check_pen.setWidthF(float(theme.CHECKBOX_CHECK_WIDTH))
            check_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            check_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(check_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            path = QPainterPath()
            path.moveTo(box.x() + box.width() * 0.22, box.y() + box.height() * 0.52)
            path.lineTo(box.x() + box.width() * 0.42, box.y() + box.height() * 0.72)
            path.lineTo(box.x() + box.width() * 0.78, box.y() + box.height() * 0.28)
            painter.drawPath(path)
        self._paint_label(painter, box)
        painter.end()


class _RadioButton(QRadioButton):
    """Theme-painted circular radio button (UI-Spec v1.2 §4.6)."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setFont(_font(theme.FONT_FOOTNOTE_SIZE, theme.FONT_FOOTNOTE_WEIGHT))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def sizeHint(self) -> QSize:  # noqa: N802
        return self._preferred_size()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self._preferred_size()

    def _preferred_size(self) -> QSize:
        metrics = QFontMetrics(self.font())
        text_width = metrics.horizontalAdvance(self.text()) if self.text() else 0
        width = theme.CHECKBOX_SIZE + (theme.SPACE_2 + text_width if text_width else 0)
        height = max(theme.CHECKBOX_SIZE, metrics.height())
        return QSize(width, height)

    def _indicator_rect(self) -> QRectF:
        return QRectF(
            0.0,
            (self.height() - theme.CHECKBOX_SIZE) / 2.0,
            float(theme.CHECKBOX_SIZE),
            float(theme.CHECKBOX_SIZE),
        )

    def _paint_focus_ring(self, painter: QPainter, box: QRectF) -> None:
        if not self.hasFocus():
            return
        pen = QPen(_qcolor(theme.ACCENT_OUTLINE))
        pen.setWidthF(float(theme.CONTROL_FOCUS_RING_WIDTH))
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        half = float(theme.CONTROL_FOCUS_RING_WIDTH) / 2.0
        painter.drawEllipse(box.adjusted(-half, -half, half, half))

    def _paint_label(self, painter: QPainter, box: QRectF) -> None:
        if not self.text():
            return
        painter.setFont(self.font())
        token = theme.LABEL if self.isEnabled() else theme.LABEL_DISABLED
        painter.setPen(_qcolor(token))
        left = box.right() + float(theme.SPACE_2)
        text_rect = QRectF(left, 0.0, max(0.0, self.width() - left), float(self.height()))
        flags = int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        painter.drawText(text_rect, flags, self.text())

    def paintEvent(self, event) -> None:  # noqa: N802
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        box = self._indicator_rect()
        self._paint_focus_ring(painter, box)
        enabled = self.isEnabled()
        accent = _qcolor(theme.ACCENT if enabled else theme.LABEL_DISABLED)
        if self.isChecked():
            fill = accent
            border = accent
        else:
            fill = _qcolor(theme.SURFACE)
            border = _qcolor(theme.SEP_STRONG if enabled else theme.SEP)
        pen = QPen(border)
        pen.setWidthF(float(theme.CHECKBOX_BORDER_WIDTH))
        painter.setPen(pen)
        painter.setBrush(fill)
        half = float(theme.CHECKBOX_BORDER_WIDTH) / 2.0
        painter.drawEllipse(box.adjusted(half, half, -half, -half))
        if self.isChecked():
            dot = float(theme.RADIO_DOT_SIZE)
            center = box.center()
            dot_rect = QRectF(center.x() - dot / 2.0, center.y() - dot / 2.0, dot, dot)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(_qcolor(theme.LABEL_ON_ACCENT))
            painter.drawEllipse(dot_rect)
        self._paint_label(painter, box)
        painter.end()


class _RangeSpinBox(QSpinBox):
    """Spin box that keeps out-of-range typed integers for dialog validation."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.before_focus_out: Callable[[], None] | None = None

    def validate(self, text: str, pos: int) -> tuple[QValidator.State, str, int]:
        if text in ("", "+", "-"):
            return QValidator.State.Intermediate, text, pos
        if _INTEGER_RE.fullmatch(text):
            return QValidator.State.Acceptable, text, pos
        return QValidator.State.Invalid, text, pos

    def valueFromText(self, text: str) -> int:  # noqa: N802
        raw = text.strip()
        if _INTEGER_RE.fullmatch(raw):
            value = int(raw)
            if self.minimum() <= value <= self.maximum():
                return value
        return self.value()

    def focusOutEvent(self, event) -> None:  # noqa: N802
        callback = self.before_focus_out
        if callback is not None:
            callback()
        super().focusOutEvent(event)


class ImageProcessDialog(QDialog):
    """Non-modal FR-23 image processing panel (UI-Spec §3.2/§4.5-§4.7; §11.4)."""

    execute_requested = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setObjectName("processDialog")
        self.setWindowTitle(strings.STRINGS["dialog.process.title"])
        self.setModal(False)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._running = False
        self._selected_count = 0
        self._total_count = 0
        self._errors: dict[str, str] = {}
        self._last_valid = {"brightness": 0, "contrast": 0, "dpi": _DPI_DEFAULT}
        self._field_focus = {"brightness": False, "contrast": False, "dpi": False}
        self._watched_fields: dict[object, str] = {}
        self._progress_total = 1
        self._build_ui()
        self._wire_events()
        self._sync_group_states()
        self._revalidate()
        self.update_scope(0, 0)
        self._fit_height()

    # --- construction ------------------------------------------------------

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.panel = QFrame(self)
        self.panel.setObjectName("processPanel")
        self.panel.setFixedWidth(theme.DIALOG_PROCESS_WIDTH)
        self.panel.setStyleSheet(
            f"QFrame#processPanel {{ background-color: {theme.MENU_MATERIAL}; "
            f"border: 1px solid {theme.SEP}; "
            f"border-radius: {theme.DIALOG_PROCESS_RADIUS}px; }}"
        )
        shadow = QGraphicsDropShadowEffect(self.panel)
        shadow.setBlurRadius(float(theme.DIALOG_PROCESS_SHADOW_BLUR))
        shadow.setOffset(0.0, float(theme.DIALOG_PROCESS_SHADOW_OFFSET_Y))
        shadow.setColor(_qcolor(theme.DIALOG_PROCESS_SHADOW_COLOR))
        self.panel.setGraphicsEffect(shadow)
        self.panel_shadow = shadow
        outer.addWidget(self.panel)
        panel_layout = QVBoxLayout(self.panel)
        panel_layout.setContentsMargins(0, 0, 0, 0)
        panel_layout.setSpacing(0)
        panel_layout.addWidget(self._build_header())
        panel_layout.addWidget(self._make_separator(self.panel))
        panel_layout.addWidget(self._build_scope())
        panel_layout.addWidget(self._make_separator(self.panel))
        self.body = QWidget(self.panel)
        self.body.setObjectName("processBody")
        body_layout = QVBoxLayout(self.body)
        body_layout.setContentsMargins(theme.SPACE_4, theme.SPACE_2, theme.SPACE_4, theme.SPACE_2)
        body_layout.setSpacing(theme.SPACE_1)
        self._build_groups(body_layout)
        panel_layout.addWidget(self.body)
        panel_layout.addWidget(self._build_hint())
        self.progress_container = self._build_progress()
        panel_layout.addWidget(self.progress_container)
        self.result_container = self._build_result()
        panel_layout.addWidget(self.result_container)
        panel_layout.addWidget(self._build_footer())

    def _make_separator(self, parent: QWidget) -> QFrame:
        separator = QFrame(parent)
        separator.setObjectName("processSeparator")
        separator.setFixedHeight(1)
        separator.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        separator.setStyleSheet(f"background-color: {theme.SEP}; border: none;")
        return separator

    def _build_header(self) -> QWidget:
        header = QWidget(self.panel)
        header.setObjectName("processHeader")
        layout = QHBoxLayout(header)
        layout.setContentsMargins(theme.SPACE_4, theme.SPACE_3, theme.SPACE_3, theme.SPACE_3)
        layout.setSpacing(theme.SPACE_2)
        self.title_label = QLabel(strings.STRINGS["dialog.process.title"], header)
        self.title_label.setObjectName("processTitle")
        self.title_label.setFont(_font(theme.FONT_TITLE_SIZE, theme.FONT_TITLE_WEIGHT))
        self.title_label.setStyleSheet(f"color: {theme.LABEL};")
        layout.addWidget(self.title_label)
        layout.addStretch(1)
        self.title_close_button = QToolButton(header)
        self.title_close_button.setObjectName("processTitleClose")
        self.title_close_button.setText("✕")
        self.title_close_button.setFixedSize(theme.NOTICE_CLOSE_SIZE, theme.NOTICE_CLOSE_SIZE)
        self.title_close_button.setAutoRaise(True)
        self.title_close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.title_close_button.setToolTip(strings.STRINGS["notice.close"])
        self.title_close_button.setAccessibleName(strings.STRINGS["notice.close"])
        radius = theme.NOTICE_CLOSE_SIZE // 2
        self.title_close_button.setStyleSheet(
            f"QToolButton#processTitleClose {{ border: none; "
            f"border-radius: {radius}px; color: {theme.LABEL_2}; }}"
            f"QToolButton#processTitleClose:hover {{ background-color: {theme.FILL}; }}"
            f"QToolButton#processTitleClose:pressed {{ "
            f"background-color: {theme.FILL_STRONG}; }}"
            f"QToolButton#processTitleClose:disabled {{ "
            f"color: {theme.LABEL_DISABLED}; background-color: transparent; }}"
        )
        layout.addWidget(self.title_close_button, 0, Qt.AlignmentFlag.AlignTop)
        self.close_button = self.title_close_button
        return header

    def _build_scope(self) -> QWidget:
        scope = QWidget(self.panel)
        layout = QHBoxLayout(scope)
        layout.setContentsMargins(theme.SPACE_4, theme.SPACE_2, theme.SPACE_4, theme.SPACE_2)
        self.scope_label = QLabel(scope)
        self.scope_label.setObjectName("processScopeLabel")
        self.scope_label.setFont(_font(theme.FONT_FOOTNOTE_SIZE, theme.FONT_FOOTNOTE_WEIGHT))
        self.scope_label.setStyleSheet(f"color: {theme.LABEL_2};")
        layout.addWidget(self.scope_label)
        return scope

    def _new_group(self) -> tuple[QWidget, QVBoxLayout]:
        group = QWidget(self.body)
        layout = QVBoxLayout(group)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(theme.SPACE_1)
        return group, layout

    def _new_subs(
        self, parent: QWidget, *, vertical: bool = False
    ) -> tuple[QWidget, QVBoxLayout | QHBoxLayout]:
        subs = QWidget(parent)
        if vertical:
            layout: QVBoxLayout | QHBoxLayout = QVBoxLayout(subs)
            layout.setSpacing(theme.SPACE_1)
        else:
            layout = QHBoxLayout(subs)
            layout.setSpacing(theme.SPACE_2)
            layout.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        layout.setContentsMargins(theme.SPACE_6, 0, 0, 0)
        return subs, layout

    def _build_groups(self, body_layout: QVBoxLayout) -> None:
        builders = (
            self._build_perspective_group,
            self._build_rotate_group,
            self._build_deskew_group,
            self._build_trim_group,
            self._build_brightness_group,
            self._build_contrast_group,
            self._build_color_group,
            self._build_dpi_group,
            self._build_phone_group,
        )
        for index, builder in enumerate(builders):
            body_layout.addWidget(builder())
            if index < len(builders) - 1:
                body_layout.addWidget(self._make_separator(self.body))

    def _build_perspective_group(self) -> QWidget:
        group, layout = self._new_group()
        self.perspective_check = _CheckBox(strings.STRINGS["dialog.process.opt.perspective"], group)
        self.perspective_check.setObjectName("processPerspectiveCheck")
        layout.addWidget(self.perspective_check)
        return group

    def _build_rotate_group(self) -> QWidget:
        group, layout = self._new_group()
        self.rotate_check = _CheckBox(strings.STRINGS["dialog.process.opt.rotate"], group)
        self.rotate_check.setObjectName("processRotateCheck")
        layout.addWidget(self.rotate_check)
        self.rotate_subs, subs_layout = self._new_subs(group)
        self.rotate_group = QButtonGroup(self.rotate_subs)
        self.rotate_group.setExclusive(True)
        self.rotate_radios: dict[str, _RadioButton] = {}
        for value, key in (
            ("auto", "dialog.process.opt.rotate.auto"),
            ("90", "dialog.process.opt.rotate.90"),
            ("180", "dialog.process.opt.rotate.180"),
            ("270", "dialog.process.opt.rotate.270"),
        ):
            radio = _RadioButton(strings.STRINGS[key], self.rotate_subs)
            radio.setObjectName(f"processRotate{value}Radio")
            self.rotate_group.addButton(radio)
            self.rotate_radios[value] = radio
            subs_layout.addWidget(radio)
        self.rotate_auto_radio = self.rotate_radios["auto"]
        self.rotate_90_radio = self.rotate_radios["90"]
        self.rotate_180_radio = self.rotate_radios["180"]
        self.rotate_270_radio = self.rotate_radios["270"]
        self.rotate_auto_radio.setChecked(True)
        layout.addWidget(self.rotate_subs)
        return group

    def _build_deskew_group(self) -> QWidget:
        group, layout = self._new_group()
        self.deskew_check = _CheckBox(strings.STRINGS["dialog.process.opt.deskew"], group)
        self.deskew_check.setObjectName("processDeskewCheck")
        layout.addWidget(self.deskew_check)
        return group

    def _build_trim_group(self) -> QWidget:
        group, layout = self._new_group()
        self.trim_check = _CheckBox(strings.STRINGS["dialog.process.opt.trim"], group)
        self.trim_check.setObjectName("processTrimCheck")
        layout.addWidget(self.trim_check)
        return group

    def _build_tone_controls(
        self, group: QWidget, layout: QVBoxLayout, *, prefix: str, check_key: str
    ) -> tuple[_CheckBox, _RadioButton, _RadioButton, _RangeSpinBox, QButtonGroup, QWidget]:
        check = _CheckBox(strings.STRINGS[check_key], group)
        check.setObjectName(f"process{prefix}Check")
        layout.addWidget(check)
        subs, subs_layout = self._new_subs(group)
        auto_radio = _RadioButton(strings.STRINGS["dialog.process.opt.auto"], subs)
        auto_radio.setObjectName(f"process{prefix}AutoRadio")
        manual_radio = _RadioButton(strings.STRINGS["dialog.process.opt.manual"], subs)
        manual_radio.setObjectName(f"process{prefix}ManualRadio")
        modes = QButtonGroup(subs)
        modes.setExclusive(True)
        modes.addButton(auto_radio)
        modes.addButton(manual_radio)
        auto_radio.setChecked(True)
        spin = _RangeSpinBox(subs)
        spin.setObjectName(f"process{prefix}Spin")
        spin.setRange(_TONE_MIN, _TONE_MAX)
        spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        spin.setFixedSize(theme.PROCESS_INPUT_WIDTH, theme.CONTROL_HEIGHT)
        spin.setValue(0)
        spin.setFont(_font(theme.FONT_BODY_SIZE, theme.FONT_BODY_WEIGHT))
        line_edit = spin.lineEdit()
        line_edit.setFont(_font(theme.FONT_BODY_SIZE, theme.FONT_BODY_WEIGHT))
        line_edit.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        line_edit.setText("0")
        subs_layout.addWidget(auto_radio)
        subs_layout.addWidget(manual_radio)
        subs_layout.addWidget(spin)
        layout.addWidget(subs)
        return check, auto_radio, manual_radio, spin, modes, subs

    def _build_brightness_group(self) -> QWidget:
        group, layout = self._new_group()
        (
            self.brightness_check,
            self.brightness_auto_radio,
            self.brightness_manual_radio,
            self.brightness_spin,
            self.brightness_mode_group,
            self.brightness_subs,
        ) = self._build_tone_controls(
            group,
            layout,
            prefix="Brightness",
            check_key="dialog.process.opt.brightness",
        )
        return group

    def _build_contrast_group(self) -> QWidget:
        group, layout = self._new_group()
        (
            self.contrast_check,
            self.contrast_auto_radio,
            self.contrast_manual_radio,
            self.contrast_spin,
            self.contrast_mode_group,
            self.contrast_subs,
        ) = self._build_tone_controls(
            group,
            layout,
            prefix="Contrast",
            check_key="dialog.process.opt.contrast",
        )
        return group

    def _build_color_group(self) -> QWidget:
        group, layout = self._new_group()
        row = QWidget(group)
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(theme.SPACE_3)
        self.grayscale_check = _CheckBox(strings.STRINGS["dialog.process.opt.grayscale"], row)
        self.grayscale_check.setObjectName("processGrayscaleCheck")
        self.bw_check = _CheckBox(strings.STRINGS["dialog.process.opt.bw"], row)
        self.bw_check.setObjectName("processBwCheck")
        self.bw_hint_label = QLabel(strings.STRINGS["dialog.process.opt.bw_hint"], row)
        self.bw_hint_label.setObjectName("processBwHint")
        self.bw_hint_label.setFont(_font(theme.FONT_FOOTNOTE_SIZE, theme.FONT_FOOTNOTE_WEIGHT))
        self.bw_hint_label.setStyleSheet(f"color: {theme.LABEL_2};")
        row_layout.addWidget(self.grayscale_check)
        row_layout.addWidget(self.bw_check)
        row_layout.addWidget(self.bw_hint_label)
        row_layout.addStretch(1)
        layout.addWidget(row)
        return group

    def _build_dpi_group(self) -> QWidget:
        group, layout = self._new_group()
        top = QWidget(group)
        top_layout = QHBoxLayout(top)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.setSpacing(theme.SPACE_2)
        self.dpi_check = _CheckBox(strings.STRINGS["dialog.process.opt.dpi"], top)
        self.dpi_check.setObjectName("processDpiCheck")
        self.dpi_combo = QComboBox(top)
        self.dpi_combo.setObjectName("processDpiCombo")
        self.dpi_combo.setEditable(True)
        self.dpi_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.dpi_combo.addItems([str(preset) for preset in _DPI_PRESETS])
        self.dpi_combo.setCurrentIndex(_DPI_PRESETS.index(_DPI_DEFAULT))
        self.dpi_combo.setEditText(str(_DPI_DEFAULT))
        self.dpi_combo.setFont(_font(theme.FONT_BODY_SIZE, theme.FONT_BODY_WEIGHT))
        combo_edit = self.dpi_combo.lineEdit()
        if combo_edit is not None:
            combo_edit.setFont(_font(theme.FONT_BODY_SIZE, theme.FONT_BODY_WEIGHT))
            combo_edit.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.dpi_combo.setValidator(QIntValidator(_DPI_MIN, _DPI_MAX, self.dpi_combo))
        self.dpi_combo.setFixedSize(theme.PROCESS_INPUT_WIDTH, theme.CONTROL_HEIGHT)
        top_layout.addWidget(self.dpi_check)
        top_layout.addWidget(self.dpi_combo)
        top_layout.addStretch(1)
        layout.addWidget(top)
        self.dpi_subs, subs_layout = self._new_subs(group, vertical=True)
        self.dpi_hint_label = QLabel(strings.STRINGS["dialog.process.opt.dpi_hint"], self.dpi_subs)
        self.dpi_hint_label.setObjectName("processDpiHint")
        self.dpi_hint_label.setFont(_font(theme.FONT_FOOTNOTE_SIZE, theme.FONT_FOOTNOTE_WEIGHT))
        self.dpi_hint_label.setStyleSheet(f"color: {theme.LABEL_2};")
        subs_layout.addWidget(self.dpi_hint_label)
        chips_row = QWidget(self.dpi_subs)
        chips_layout = QHBoxLayout(chips_row)
        chips_layout.setContentsMargins(0, 0, 0, 0)
        chips_layout.setSpacing(theme.SPACE_1)
        self.dpi_common_label = QLabel(strings.STRINGS["dialog.process.opt.dpi_common"], chips_row)
        self.dpi_common_label.setObjectName("processDpiCommonLabel")
        self.dpi_common_label.setFont(_font(theme.FONT_FOOTNOTE_SIZE, theme.FONT_FOOTNOTE_WEIGHT))
        self.dpi_common_label.setStyleSheet(f"color: {theme.LABEL_2};")
        chips_layout.addWidget(self.dpi_common_label)
        chip_style = (
            f"QPushButton#processChip {{ background-color: {theme.SURFACE}; "
            f"color: {theme.LABEL}; border: 1px solid {theme.SEP}; "
            f"border-radius: {theme.RADIUS_PILL}px; "
            f"padding: 0px {theme.CHIP_PADDING_H}px; }}"
            f"QPushButton#processChip:hover {{ border-color: {theme.ACCENT}; "
            f"color: {theme.ACCENT}; background-color: {theme.ACCENT_TINT}; }}"
            f"QPushButton#processChip:pressed {{ border-color: {theme.ACCENT}; "
            f"color: {theme.LABEL_ON_ACCENT}; background-color: {theme.ACCENT}; }}"
        )
        self.dpi_chips: dict[int, QPushButton] = {}
        for preset in _DPI_PRESETS:
            chip = QPushButton(str(preset), chips_row)
            chip.setObjectName("processChip")
            chip.setFixedHeight(theme.CHIP_HEIGHT)
            chip.setFont(_font(theme.FONT_FOOTNOTE_SIZE, theme.FONT_FILENAME_WEIGHT))
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            chip.setStyleSheet(chip_style)
            metrics = QFontMetrics(chip.font())
            chip.setMinimumWidth(
                metrics.horizontalAdvance(str(preset))
                + 2 * theme.CHIP_PADDING_H
                + 2 * theme.CONTROL_BORDER_WIDTH
            )
            chip.clicked.connect(
                lambda _checked=False, value=preset: self._on_dpi_chip_clicked(value)
            )
            self.dpi_chips[preset] = chip
            chips_layout.addWidget(chip)
        chips_layout.addStretch(1)
        subs_layout.addWidget(chips_row)
        layout.addWidget(self.dpi_subs)
        return group

    def _build_phone_group(self) -> QWidget:
        group, layout = self._new_group()
        self.phone_check = _CheckBox(strings.STRINGS["dialog.process.opt.phone"], group)
        self.phone_check.setObjectName("processPhoneCheck")
        layout.addWidget(self.phone_check)
        return group

    def _build_hint(self) -> QWidget:
        container = QWidget(self.panel)
        container.setObjectName("processHint")
        layout = QVBoxLayout(container)
        layout.setContentsMargins(theme.SPACE_4, 0, theme.SPACE_4, theme.SPACE_2)
        layout.setSpacing(theme.SPACE_1)
        self.error_label = QLabel(container)
        self.error_label.setObjectName("processErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setFont(_font(theme.FONT_FOOTNOTE_SIZE, theme.FONT_FOOTNOTE_WEIGHT))
        self.error_label.setStyleSheet(f"color: {theme.RED_TEXT};")
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)
        self.no_op_label = QLabel(strings.STRINGS["dialog.process.no_op_hint"], container)
        self.no_op_label.setObjectName("processNoOpLabel")
        self.no_op_label.setFont(_font(theme.FONT_FOOTNOTE_SIZE, theme.FONT_FOOTNOTE_WEIGHT))
        self.no_op_label.setStyleSheet(f"color: {theme.LABEL_2};")
        layout.addWidget(self.no_op_label)
        self.hint_label = self.no_op_label
        return container

    def _build_progress(self) -> QWidget:
        container = QWidget(self.panel)
        container.setObjectName("processProgress")
        layout = QVBoxLayout(container)
        layout.setContentsMargins(theme.SPACE_4, 0, theme.SPACE_4, theme.SPACE_2)
        layout.setSpacing(theme.SPACE_1)
        self.progress_bar = QProgressBar(container)
        self.progress_bar.setObjectName("processProgressBar")
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(theme.PROGRESS_PANEL_HEIGHT)
        radius = theme.PROGRESS_PANEL_HEIGHT // 2
        self.progress_bar.setStyleSheet(
            f"QProgressBar {{ background-color: {theme.FILL}; border: none; "
            f"border-radius: {radius}px; }}"
            f"QProgressBar::chunk {{ background-color: {theme.ACCENT}; "
            f"border-radius: {radius}px; }}"
        )
        layout.addWidget(self.progress_bar)
        self.progress_label = QLabel(container)
        self.progress_label.setObjectName("processProgressLabel")
        self.progress_label.setFont(_font(theme.FONT_FOOTNOTE_SIZE, theme.FONT_FOOTNOTE_WEIGHT))
        self.progress_label.setStyleSheet(f"color: {theme.LABEL_2};")
        layout.addWidget(self.progress_label)
        container.setVisible(False)
        return container

    def _build_result(self) -> QWidget:
        container = QWidget(self.panel)
        container.setObjectName("processResult")
        layout = QVBoxLayout(container)
        layout.setContentsMargins(theme.SPACE_4, 0, theme.SPACE_4, theme.SPACE_2)
        layout.setSpacing(theme.SPACE_1)
        self.summary_label = QLabel(container)
        self.summary_label.setObjectName("processSummaryLabel")
        self.summary_label.setFont(_font(theme.FONT_BODY_SIZE, theme.FONT_FILENAME_WEIGHT))
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)
        self.details_scroll = QScrollArea(container)
        self.details_scroll.setObjectName("processDetailsScroll")
        self.details_scroll.setWidgetResizable(True)
        self.details_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.details_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.details_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.details_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.details_label = QLabel(self.details_scroll)
        self.details_label.setObjectName("processDetailsLabel")
        self.details_label.setWordWrap(True)
        self.details_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.details_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.details_label.setFont(_font(theme.FONT_FOOTNOTE_SIZE, theme.FONT_FOOTNOTE_WEIGHT))
        self.details_label.setStyleSheet(f"background: transparent; color: {theme.LABEL_2};")
        self.details_scroll.viewport().setStyleSheet("background: transparent;")
        self.details_scroll.setWidget(self.details_label)
        layout.addWidget(self.details_scroll)
        container.setVisible(False)
        return container

    def _build_footer(self) -> QWidget:
        footer = QWidget(self.panel)
        footer.setObjectName("processFooter")
        layout = QHBoxLayout(footer)
        layout.setContentsMargins(theme.SPACE_4, theme.SPACE_2, theme.SPACE_4, theme.SPACE_4)
        layout.setSpacing(theme.SPACE_2)
        layout.addStretch(1)
        self.cancel_button = QPushButton(strings.STRINGS["dialog.process.close"], footer)
        self.cancel_button.setObjectName("processCancelButton")
        self.cancel_button.setFixedHeight(theme.BUTTON_HEIGHT)
        self.cancel_button.setFont(_font(theme.FONT_BODY_SIZE, theme.FONT_BODY_WEIGHT))
        self.cancel_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_button.setAutoDefault(False)
        self.cancel_button.setDefault(False)
        self.cancel_button.setStyleSheet(
            f"QPushButton#processCancelButton {{ background-color: {theme.SURFACE}; "
            f"color: {theme.LABEL}; border: 1px solid {theme.SEP_STRONG}; "
            f"border-radius: {theme.BUTTON_RADIUS}px; "
            f"padding: 0px {theme.SPACE_4}px; }}"
            f"QPushButton#processCancelButton:hover {{ "
            f"background-color: {theme.FILL}; }}"
            f"QPushButton#processCancelButton:pressed {{ "
            f"background-color: {theme.FILL_STRONG}; }}"
            f"QPushButton#processCancelButton:disabled {{ "
            f"background-color: {theme.FILL}; color: {theme.LABEL_DISABLED}; "
            f"border: none; }}"
        )
        layout.addWidget(self.cancel_button)
        self.execute_button = QPushButton(strings.STRINGS["dialog.process.execute"], footer)
        self.execute_button.setObjectName("processExecuteButton")
        self.execute_button.setFixedHeight(theme.BUTTON_HEIGHT)
        self.execute_button.setFont(_font(theme.FONT_BODY_SIZE, theme.FONT_HEADLINE_WEIGHT))
        self.execute_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.execute_button.setAutoDefault(False)
        self.execute_button.setDefault(False)
        self.execute_button.setStyleSheet(
            f"QPushButton#processExecuteButton {{ background-color: {theme.ACCENT}; "
            f"color: {theme.LABEL_ON_ACCENT}; border: none; "
            f"border-radius: {theme.BUTTON_RADIUS}px; "
            f"padding: 0px {theme.SPACE_4}px; }}"
            f"QPushButton#processExecuteButton:hover {{ "
            f"background-color: {theme.ACCENT_HOVER}; }}"
            f"QPushButton#processExecuteButton:pressed {{ "
            f"background-color: {theme.ACCENT_PRESSED}; }}"
            f"QPushButton#processExecuteButton:disabled {{ "
            f"background-color: {theme.FILL}; color: {theme.LABEL_DISABLED}; }}"
        )
        self.execute_shadow = QGraphicsDropShadowEffect(self.execute_button)
        self.execute_shadow.setBlurRadius(float(theme.BUTTON_PRIMARY_SHADOW_BLUR))
        self.execute_shadow.setOffset(0.0, float(theme.BUTTON_PRIMARY_SHADOW_OFFSET_Y))
        self.execute_shadow.setColor(_qcolor(theme.BUTTON_PRIMARY_SHADOW_COLOR))
        self.execute_shadow.setEnabled(False)
        self.execute_button.setGraphicsEffect(self.execute_shadow)
        layout.addWidget(self.execute_button)
        return footer

    # --- wiring / state ----------------------------------------------------

    def _wire_events(self) -> None:
        self.title_close_button.clicked.connect(self.reject)
        self.cancel_button.clicked.connect(self.reject)
        self.execute_button.clicked.connect(self._on_execute_clicked)
        for checkbox in (
            self.perspective_check,
            self.rotate_check,
            self.deskew_check,
            self.trim_check,
            self.brightness_check,
            self.contrast_check,
            self.grayscale_check,
            self.bw_check,
            self.dpi_check,
            self.phone_check,
        ):
            checkbox.toggled.connect(self._on_option_toggled)
        for radio in (
            *self.rotate_radios.values(),
            self.brightness_auto_radio,
            self.brightness_manual_radio,
            self.contrast_auto_radio,
            self.contrast_manual_radio,
        ):
            radio.toggled.connect(self._on_option_toggled)
        self.brightness_spin.lineEdit().textChanged.connect(self._on_brightness_edited)
        self.brightness_spin.before_focus_out = self._on_brightness_focus_lost
        self.brightness_spin.editingFinished.connect(self._on_brightness_focus_lost)
        self.contrast_spin.lineEdit().textChanged.connect(self._on_contrast_edited)
        self.contrast_spin.before_focus_out = self._on_contrast_focus_lost
        self.contrast_spin.editingFinished.connect(self._on_contrast_focus_lost)
        self.dpi_combo.editTextChanged.connect(self._on_dpi_edited)
        dpi_edit = self.dpi_combo.lineEdit()
        if dpi_edit is not None:
            dpi_edit.returnPressed.connect(self._on_dpi_commit)
            dpi_edit.editingFinished.connect(self._on_dpi_commit)
        for field, widget in (
            ("brightness", self.brightness_spin),
            ("contrast", self.contrast_spin),
            ("dpi", self.dpi_combo),
        ):
            targets: list[object] = [widget]
            line_edit = widget.lineEdit()
            if line_edit is not None:
                targets.append(line_edit)
            for target in targets:
                target.installEventFilter(self)
                self._watched_fields[target] = field

    def eventFilter(self, watched, event) -> bool:
        field = self._watched_fields.get(watched)
        if field is not None:
            if event.type() == QEvent.Type.FocusIn:
                self._field_focus[field] = True
                self._refresh_field_ui(field)
            elif event.type() == QEvent.Type.FocusOut:
                widget = self._field_widget(field)
                line_edit = widget.lineEdit()
                if watched is widget and line_edit is not None and line_edit.hasFocus():
                    return super().eventFilter(watched, event)
                self._field_focus[field] = False
                self._on_field_commit(field)
            return super().eventFilter(watched, event)
        return super().eventFilter(watched, event)

    def _on_option_toggled(self, _checked: bool = False) -> None:
        self._sync_group_states()
        self._revalidate()

    def _set_container_dimmed(self, container: QWidget, dimmed: bool) -> None:
        effect = container.graphicsEffect()
        if not dimmed:
            if isinstance(effect, QGraphicsOpacityEffect):
                container.setGraphicsEffect(None)
            return
        if not isinstance(effect, QGraphicsOpacityEffect):
            effect = QGraphicsOpacityEffect(container)
            container.setGraphicsEffect(effect)
        effect.setOpacity(float(theme.CONTROL_DISABLED_OPACITY))

    def _sync_group_states(self) -> None:
        rotate_active = self.rotate_check.isChecked()
        for radio in self.rotate_radios.values():
            radio.setEnabled(rotate_active)
        self._set_container_dimmed(self.rotate_subs, not rotate_active)

        for prefix, check, auto_radio, manual_radio, spin, subs in (
            (
                "brightness",
                self.brightness_check,
                self.brightness_auto_radio,
                self.brightness_manual_radio,
                self.brightness_spin,
                self.brightness_subs,
            ),
            (
                "contrast",
                self.contrast_check,
                self.contrast_auto_radio,
                self.contrast_manual_radio,
                self.contrast_spin,
                self.contrast_subs,
            ),
        ):
            active = check.isChecked()
            auto_radio.setEnabled(active)
            manual_radio.setEnabled(active)
            manual_active = active and manual_radio.isChecked()
            spin.setEnabled(manual_active)
            self._set_container_dimmed(subs, not active)
            if not manual_active:
                self._restore_field_if_invalid(prefix)

        dpi_active = self.dpi_check.isChecked()
        self.dpi_combo.setEnabled(dpi_active)
        for chip in self.dpi_chips.values():
            chip.setEnabled(True)
        self._set_container_dimmed(self.dpi_subs, not dpi_active)
        if not dpi_active:
            self._restore_field_if_invalid("dpi")

    # --- field helpers -----------------------------------------------------

    def _field_widget(self, field: str) -> QSpinBox | QComboBox:
        if field == "brightness":
            return self.brightness_spin
        if field == "contrast":
            return self.contrast_spin
        return self.dpi_combo

    def _field_text(self, field: str) -> str:
        line_edit = self._field_widget(field).lineEdit()
        return "" if line_edit is None else line_edit.text()

    def _field_active(self, field: str) -> bool:
        if field == "brightness":
            return self.brightness_check.isChecked() and self.brightness_manual_radio.isChecked()
        if field == "contrast":
            return self.contrast_check.isChecked() and self.contrast_manual_radio.isChecked()
        return self.dpi_check.isChecked()

    def _parse_field(self, field: str) -> int | None:
        raw = self._field_text(field).strip()
        if not _INTEGER_RE.fullmatch(raw):
            return None
        value = int(raw)
        if field == "dpi":
            return value if _DPI_MIN <= value <= _DPI_MAX else None
        return value if _TONE_MIN <= value <= _TONE_MAX else None

    def _field_value(self, field: str) -> int:
        value = self._parse_field(field)
        if value is None:
            return int(self._last_valid[field])
        return int(value)

    def _set_field_text(self, field: str, value: int | str) -> None:
        text = str(value)
        widget = self._field_widget(field)
        if field == "dpi":
            combo = self.dpi_combo
            with QSignalBlocker(combo):
                index = combo.findText(text)
                if index >= 0:
                    combo.setCurrentIndex(index)
                combo.setEditText(text)
            return
        spin = widget
        line_edit = spin.lineEdit()
        with QSignalBlocker(spin), QSignalBlocker(line_edit):
            line_edit.setText(text)

    def _restore_field_if_invalid(self, field: str) -> None:
        if self._parse_field(field) is None:
            self._set_field_text(field, self._last_valid[field])

    def _on_field_edited(self, field: str) -> None:
        if not self._field_active(field):
            return
        self._revalidate()

    def _on_field_commit(self, field: str) -> None:
        value = self._parse_field(field)
        if value is None:
            self._set_field_text(field, self._last_valid[field])
        else:
            self._last_valid[field] = value
            raw = self._field_text(field).strip()
            if raw != str(value):
                self._set_field_text(field, value)
        self._revalidate()

    def _on_field_focus_lost(self, field: str) -> None:
        self._field_focus[field] = False
        self._on_field_commit(field)

    def _on_brightness_edited(self, _text: str = "") -> None:
        self._on_field_edited("brightness")

    def _on_brightness_focus_lost(self) -> None:
        self._on_field_focus_lost("brightness")

    def _on_contrast_edited(self, _text: str = "") -> None:
        self._on_field_edited("contrast")

    def _on_contrast_focus_lost(self) -> None:
        self._on_field_focus_lost("contrast")

    def _on_dpi_edited(self, _text: str = "") -> None:
        self._on_field_edited("dpi")

    def _on_dpi_commit(self) -> None:
        self._on_field_commit("dpi")

    def _on_dpi_chip_clicked(self, value: int) -> None:
        preset = int(value)
        self._last_valid["dpi"] = preset
        self._set_field_text("dpi", preset)
        if not self.dpi_check.isChecked():
            self.dpi_check.setChecked(True)
        else:
            self._sync_group_states()
            self._revalidate()

    # --- validation / styling ---------------------------------------------

    def _any_checked(self) -> bool:
        return any(
            checkbox.isChecked()
            for checkbox in (
                self.perspective_check,
                self.rotate_check,
                self.deskew_check,
                self.trim_check,
                self.brightness_check,
                self.contrast_check,
                self.grayscale_check,
                self.bw_check,
                self.dpi_check,
                self.phone_check,
            )
        )

    def _set_glow(self, widget: QWidget, token: str | None) -> None:
        if token is None:
            if widget.graphicsEffect() is not None:
                widget.setGraphicsEffect(None)
            return
        effect = widget.graphicsEffect()
        if not isinstance(effect, QGraphicsDropShadowEffect):
            effect = QGraphicsDropShadowEffect(widget)
            widget.setGraphicsEffect(effect)
        effect.setBlurRadius(float(theme.CONTROL_GLOW_BLUR))
        effect.setOffset(0.0, 0.0)
        effect.setColor(_qcolor(token))

    def _refresh_field_ui(self, field: str) -> None:
        widget = self._field_widget(field)
        error = field in self._errors
        enabled = widget.isEnabled()
        focused = bool(self._field_focus.get(field)) and enabled
        if not enabled:
            border_token = theme.SEP_STRONG
            glow_token: str | None = None
        elif error:
            border_token = theme.RED
            glow_token = theme.ERROR_RING
        elif focused:
            border_token = theme.ACCENT
            glow_token = theme.ACCENT_TINT
        else:
            border_token = theme.SEP_STRONG
            glow_token = None
        kind = "QComboBox" if field == "dpi" else "QSpinBox"
        widget.setStyleSheet(_field_stylesheet(kind, widget.objectName(), border=border_token))
        widget.setProperty("validationError", bool(error))
        widget.setProperty("fieldFocused", bool(focused))
        self._set_glow(widget, glow_token)

    def _revalidate(self) -> None:
        errors: dict[str, str] = {}
        for field, key in (
            ("brightness", "dialog.process.error.brightness"),
            ("contrast", "dialog.process.error.contrast"),
            ("dpi", "dialog.process.error.dpi"),
        ):
            if not self._field_active(field):
                continue
            value = self._parse_field(field)
            if value is None:
                errors[field] = key
            else:
                self._last_valid[field] = value
        self._errors = errors
        self._refresh_validation_ui()

    def _refresh_validation_ui(self) -> None:
        messages = [strings.STRINGS[key] for key in self._errors.values()]
        self.error_label.setText("\n".join(messages))
        self.error_label.setVisible(bool(messages))
        any_checked = self._any_checked()
        self.no_op_label.setVisible(not any_checked and not messages)
        for field in ("brightness", "contrast", "dpi"):
            self._refresh_field_ui(field)
        if self._running:
            self.execute_button.setText(strings.STRINGS["dialog.process.executing"])
            self.execute_button.setEnabled(False)
        else:
            self.execute_button.setText(strings.STRINGS["dialog.process.execute"])
            self.execute_button.setEnabled(bool(any_checked and not messages))
        self.execute_shadow.setEnabled(self.execute_button.isEnabled())
        self.cancel_button.setEnabled(not self._running)
        self.title_close_button.setEnabled(not self._running)
        if self.layout() is not None:
            self._fit_height()

    # --- parameters / execution -------------------------------------------

    def build_params(self) -> ProcessParams:
        orient: str | None = None
        if self.rotate_check.isChecked():
            for value, radio in self.rotate_radios.items():
                if radio.isChecked():
                    orient = value
                    break
        brightness: int | str | None = None
        if self.brightness_check.isChecked():
            if self.brightness_auto_radio.isChecked():
                brightness = "auto"
            else:
                brightness = self._field_value("brightness")
        contrast: int | str | None = None
        if self.contrast_check.isChecked():
            if self.contrast_auto_radio.isChecked():
                contrast = "auto"
            else:
                contrast = self._field_value("contrast")
        dpi: int | None = None
        if self.dpi_check.isChecked():
            dpi = self._field_value("dpi")
        return ProcessParams(
            perspective=self.perspective_check.isChecked(),
            orient=orient,
            deskew=self.deskew_check.isChecked(),
            trim=self.trim_check.isChecked(),
            brightness=brightness,
            contrast=contrast,
            grayscale=self.grayscale_check.isChecked(),
            bw=self.bw_check.isChecked(),
            phone_optimize=self.phone_check.isChecked(),
            dpi=dpi,
        )

    def current_params(self) -> ProcessParams:
        return self.build_params()

    def _on_execute_clicked(self, *_args: object) -> None:
        if self._running:
            return
        self._revalidate()
        if self._errors or not self._any_checked():
            return
        self.execute_requested.emit(self.build_params().copy())

    def update_scope(self, selected_count: int, total_count: int) -> None:
        self._selected_count = max(0, int(selected_count))
        self._total_count = max(0, int(total_count))
        if self._selected_count > 0:
            text = strings.get("dialog.process.scope.selected", n=self._selected_count)
        else:
            text = strings.get("dialog.process.scope.all", n=self._total_count)
        self.scope_label.setText(text)

    # --- running / results -------------------------------------------------

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def running(self) -> bool:
        return self._running

    def begin_run(self, total: int) -> None:
        total = max(1, int(total))
        self._running = True
        self._progress_total = total
        self.result_container.setVisible(False)
        self.details_label.clear()
        self.details_label.setMinimumHeight(0)
        self.details_scroll.setVisible(False)
        self.summary_label.clear()
        self.progress_bar.setRange(0, total)
        self.progress_bar.setValue(0)
        self.progress_label.setText(strings.get("dialog.process.progress", done=0, total=total))
        self.progress_container.setVisible(True)
        self._refresh_validation_ui()

    def update_progress(self, done: int, total: int) -> None:
        total = max(1, int(total))
        done = max(0, min(int(done), total))
        self._progress_total = total
        self.progress_bar.setRange(0, total)
        self.progress_bar.setValue(done)
        self.progress_label.setText(strings.get("dialog.process.progress", done=done, total=total))

    def finish_run(
        self,
        success: int,
        degraded: int,
        failed: int,
        detail_lines: Sequence[str] = (),
    ) -> None:
        self._running = False
        self.progress_container.setVisible(False)
        self.summary_label.setText(format_process_summary(success, degraded, failed))
        if int(failed) > 0:
            color_token = theme.RED_TEXT
        elif int(degraded) > 0:
            color_token = theme.ORANGE_TEXT
        else:
            color_token = theme.GREEN_TEXT
        self.summary_label.setStyleSheet(f"color: {color_token};")
        lines = [str(line) for line in detail_lines if str(line)]
        if lines:
            self.details_label.setText("\n".join(lines))
            metrics = QFontMetrics(self.details_label.font())
            line_height = max(1, metrics.lineSpacing())
            visible_lines = min(len(lines), theme.PROCESS_DETAIL_MAX_LINES)
            self.details_label.setMinimumHeight(len(lines) * line_height + theme.SPACE_2)
            self.details_scroll.setFixedHeight(visible_lines * line_height + theme.SPACE_2)
            self.details_scroll.setVisible(True)
        else:
            self.details_label.clear()
            self.details_label.setMinimumHeight(0)
            self.details_scroll.setVisible(False)
        self.result_container.setVisible(True)
        self._refresh_validation_ui()

    def abort_run(self) -> None:
        self._running = False
        self.progress_container.setVisible(False)
        self._refresh_validation_ui()

    # --- geometry / window lifecycle --------------------------------------

    def _fit_height(self) -> None:
        width = theme.DIALOG_PROCESS_WIDTH
        layout = self.layout()
        height = 1
        if layout is not None:
            layout.activate()
            height = max(height, layout.sizeHint().height())
        panel_layout = self.panel.layout()
        if panel_layout is not None:
            panel_layout.activate()
            height = max(height, panel_layout.sizeHint().height())
            hfw = panel_layout.totalHeightForWidth(width)
            if hfw > height:
                height = hfw
        self.setFixedSize(width, height)

    def reposition(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        toolbar = getattr(parent, "toolbar", None)
        if toolbar is not None:
            anchor = toolbar.mapToGlobal(QPoint(0, toolbar.height()))
            top = anchor.y() + theme.DIALOG_PROCESS_OFFSET_TOP
        else:
            anchor = parent.mapToGlobal(QPoint(0, 0))
            top = anchor.y() + theme.TOOLBAR_HEIGHT + theme.DIALOG_PROCESS_OFFSET_TOP
        right = parent.mapToGlobal(QPoint(parent.width(), 0)).x()
        left = right - theme.DIALOG_PROCESS_OFFSET_RIGHT - self.width()
        self.move(left, top)

    def showEvent(self, event) -> None:  # noqa: N802
        self._fit_height()
        self.reposition()
        super().showEvent(event)

    def reject(self) -> None:
        if self._running:
            return
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._running:
            event.ignore()
            return
        super().closeEvent(event)
