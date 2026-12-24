"""Main window shell (ARCHITECTURE.md §11.2/§11.3; T-GUI-01).

The shell lays out the 64px translucent toolbar (five ``QToolButton`` big
buttons with non-empty ``InstantPopup`` menus), the grid canvas with its
empty state, the non-modal :class:`NoticeBar` slot above the status bar and
the 32px status bar with its five fields.  Native title bar, 1280×800
default size and 960×600 minimum size follow UI-Spec v1.2.

All five business big buttons stay enabled; when the session list is empty
the four execution groups are disabled inside their menus, while import and
OCR configuration actions remain available (PRD FR-19 / §11.3).  A permanent
always-enabled About button sits at the right edge of the toolbar and opens
the modal :class:`AboutDialog` (ARCHITECTURE.md §11.10; T-GUI-13).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Sequence
from pathlib import Path

from PySide6.QtCore import QPointF, QSize, Qt, QThreadPool
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QBrush,
    QColor,
    QFont,
    QIcon,
    QPainter,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QProgressBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from imgconv.core.guiops import ImportCandidate
from imgconv.gui import icons, strings, theme
from imgconv.gui.dialogs import (
    AboutDialog,
    DialogProvider,
    ImageProcessDialog,
    NoticeBar,
    QtDialogProvider,
)
from imgconv.gui.grid_view import GridView, apply_menu_style
from imgconv.gui.models import (
    ImageItem,
    ImageListModel,
    ItemStatus,
    ProcessParams,
    format_process_degraded,
    format_process_failed,
    format_process_summary,
)
from imgconv.gui.thumbnails import ThumbnailManager, dpr_bucket
from imgconv.gui.workers import (
    BATCH_POOL_MAX_THREADS,
    ExportBatchResult,
    ExportTarget,
    ExportTask,
    ImportResult,
    ImportTask,
    ProcessBatchResult,
    ProcessResult,
    ProcessTarget,
    ProcessTask,
    TaskSignals,
    WordExportResult,
    WordExportTask,
)

__all__ = ["MainWindow", "StatusBar"]

_MODEL_SOURCE_KEYS = {
    "cache": "status.ocr.cache",
    "custom": "status.ocr.custom",
    "env": "status.ocr.env",
}
_OCR_LANGS = ("ch", "en")
_OCR_MODEL_DIR_ENV = "IMGCONV_OCR_MODEL_DIR"
_CONVERT_FORMAT_KEYS = (
    "menu.convert.bmp",
    "menu.convert.png",
    "menu.convert.jpg",
    "menu.convert.webp",
    "menu.convert.tiff",
    "menu.convert.gif",
    "menu.convert.svg",
)
_EXECUTION_ACTION_KEYS = (
    *_CONVERT_FORMAT_KEYS,
    "menu.convert.pdf_single",
    "menu.convert.pdf_merge",
    "menu.ocr.merge",
    "menu.ocr.single",
    "menu.ocr.word_merge",
    "menu.ocr.word_single",
    "menu.process.settings",
    "menu.restore.selected",
    "menu.restore.all",
)
_ALWAYS_ENABLED_ACTION_KEYS = (
    "menu.import.file",
    "menu.import.dir",
    "menu.convert.pdf",
    "menu.ocr.word",
    "menu.ocr.lang.ch",
    "menu.ocr.lang.en",
    "menu.ocr.model_dir",
)
_IMPORT_DETAIL_LIMIT = 10
_PROCESS_DETAIL_LIMIT = 10
_EXPORT_DETAIL_LIMIT = 10


def _font(size: int, weight: int, letter_spacing: float = 0.0) -> QFont:
    font = QFont()
    font.setFamilies(list(theme.FONT_FAMILY_LIST))
    font.setPixelSize(size)
    font.setWeight(QFont.Weight(weight))
    if letter_spacing:
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, letter_spacing)
    return font


def _qcolor(token: str) -> QColor:
    red, green, blue, alpha = theme.parse_color(token)
    return QColor(red, green, blue, alpha)


def _about_icon(color_token: str, size: int = theme.ABOUT_ICON_SIZE) -> QIcon:
    """Return the self-drawn ⓘ line icon at *size* logical pixels."""
    scale = 2
    physical = max(1, int(size)) * scale
    pixmap = QPixmap(physical, physical)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.scale(float(scale), float(scale))
    color = _qcolor(color_token)
    pen = QPen(color)
    pen.setWidthF(theme.ICON_STROKE)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    center = float(size) / 2.0
    radius = float(size) / 2.0 - theme.ICON_STROKE / 2.0 - 0.7
    painter.drawEllipse(QPointF(center, center), radius, radius)
    painter.drawLine(
        QPointF(center, center - radius * 0.16),
        QPointF(center, center + radius * 0.56),
    )
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QBrush(color))
    painter.drawEllipse(QPointF(center, center - radius * 0.48), 0.85, 0.85)
    painter.end()
    pixmap.setDevicePixelRatio(float(scale))
    return QIcon(pixmap)


def _close_icon(color_token: str, size: int = theme.ABOUT_ICON_SIZE) -> QIcon:
    """Return the self-drawn ✕ line icon at *size* logical pixels."""
    scale = 2
    physical = max(1, int(size)) * scale
    pixmap = QPixmap(physical, physical)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.scale(float(scale), float(scale))
    pen = QPen(_qcolor(color_token))
    pen.setWidthF(theme.ICON_STROKE)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    inset = float(size) * 0.27
    opposite = float(size) - inset
    painter.drawLine(QPointF(inset, inset), QPointF(opposite, opposite))
    painter.drawLine(QPointF(opposite, inset), QPointF(inset, opposite))
    painter.end()
    pixmap.setDevicePixelRatio(float(scale))
    return QIcon(pixmap)


class _CloseButton(QToolButton):
    """Toolbar exit control (X) at the far right; closes the main window."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._hovered = False
        self.setObjectName("closeButton")
        tooltip = strings.STRINGS["toolbar.close.tooltip"]
        self.setToolTip(tooltip)
        self.setAccessibleName(tooltip)
        self.setAccessibleDescription(strings.STRINGS["toolbar.close"])
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self._icon_default = _close_icon(theme.LABEL_2)
        self._icon_hover = _close_icon(theme.ACCENT)
        self.setIcon(self._icon_default)
        self.setIconSize(QSize(theme.ABOUT_ICON_SIZE, theme.ABOUT_ICON_SIZE))
        self.setFixedSize(theme.ABOUT_BUTTON_HEIGHT, theme.ABOUT_BUTTON_HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setEnabled(True)
        self.setProperty("hovered", False)
        self.setProperty("focused", False)
        self.setStyleSheet(self._stylesheet())
        self.pressed.connect(self._update_shadow)
        self.released.connect(self._update_shadow)

    def _stylesheet(self) -> str:
        return (
            f"QToolButton#closeButton {{"
            f" background-color: {theme.ABOUT_BUTTON_BG};"
            f" color: {theme.LABEL};"
            f" border: {theme.CONTROL_BORDER_WIDTH}px solid {theme.SEP};"
            f" border-radius: {theme.RADIUS_PILL}px;"
            f" padding: 0px;"
            f" }}"
            f"QToolButton#closeButton:hover {{"
            f" background-color: {theme.SURFACE};"
            f" border-color: {theme.SEP_STRONG};"
            f" }}"
            f"QToolButton#closeButton:pressed {{"
            f" background-color: {theme.FILL};"
            f" border-color: {theme.SEP};"
            f" }}"
            f"QToolButton#closeButton:focus {{"
            f" border: {theme.CONTROL_BORDER_WIDTH}px solid {theme.ACCENT};"
            f" }}"
        )

    def _update_shadow(self) -> None:
        effect = self.graphicsEffect()
        if self.hasFocus():
            if not isinstance(effect, QGraphicsDropShadowEffect):
                effect = QGraphicsDropShadowEffect(self)
                self.setGraphicsEffect(effect)
            effect.setBlurRadius(float(theme.CONTROL_GLOW_BLUR))
            effect.setOffset(0.0, 0.0)
            effect.setColor(_qcolor(theme.ACCENT_TINT))
            return
        if self._hovered and not self.isDown():
            if not isinstance(effect, QGraphicsDropShadowEffect):
                effect = QGraphicsDropShadowEffect(self)
                self.setGraphicsEffect(effect)
            effect.setBlurRadius(float(theme.BUTTON_PRIMARY_SHADOW_BLUR))
            effect.setOffset(0.0, float(theme.BUTTON_PRIMARY_SHADOW_OFFSET_Y))
            effect.setColor(_qcolor(theme.CARD_SHADOW_1_COLOR))
            return
        if effect is not None:
            self.setGraphicsEffect(None)

    def _set_hovered(self, hovered: bool) -> None:
        if self._hovered == hovered:
            return
        self._hovered = hovered
        self.setProperty("hovered", hovered)
        self.setIcon(self._icon_hover if hovered else self._icon_default)
        self._update_shadow()

    def enterEvent(self, event) -> None:  # noqa: N802
        self._set_hovered(True)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._set_hovered(False)
        super().leaveEvent(event)

    def focusInEvent(self, event) -> None:  # noqa: N802
        super().focusInEvent(event)
        self.setProperty("focused", True)
        self._update_shadow()

    def focusOutEvent(self, event) -> None:  # noqa: N802
        super().focusOutEvent(event)
        self.setProperty("focused", False)
        self._update_shadow()


class _AboutButton(QToolButton):
    """Always-enabled About pill at the toolbar's right edge (§4.9/§11.10)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._hovered = False
        self.setObjectName("aboutButton")
        tooltip = strings.STRINGS["toolbar.about.tooltip"]
        self.setText(strings.STRINGS["toolbar.about"])
        self.setToolTip(tooltip)
        self.setAccessibleName(tooltip)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._icon_default = _about_icon(theme.LABEL_2)
        self._icon_hover = _about_icon(theme.ACCENT)
        self.setIcon(self._icon_default)
        self.setIconSize(QSize(theme.ABOUT_ICON_SIZE, theme.ABOUT_ICON_SIZE))
        self.setFixedHeight(theme.ABOUT_BUTTON_HEIGHT)
        self.setFont(_font(theme.FONT_FOOTNOTE_SIZE, theme.FONT_HEADLINE_WEIGHT))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setEnabled(True)
        self.setProperty("hovered", False)
        self.setProperty("focused", False)
        self.setStyleSheet(self._stylesheet())
        self.pressed.connect(self._update_shadow)
        self.released.connect(self._update_shadow)

    def _stylesheet(self) -> str:
        return (
            f"QToolButton#aboutButton {{"
            f" background-color: {theme.ABOUT_BUTTON_BG};"
            f" color: {theme.LABEL};"
            f" border: {theme.CONTROL_BORDER_WIDTH}px solid {theme.SEP};"
            f" border-radius: {theme.RADIUS_PILL}px;"
            f" padding-left: {theme.ABOUT_BUTTON_PADDING_V}px;"
            f" padding-right: {theme.ABOUT_BUTTON_PADDING_H}px;"
            f" }}"
            f"QToolButton#aboutButton:hover {{"
            f" background-color: {theme.SURFACE};"
            f" border-color: {theme.SEP_STRONG};"
            f" }}"
            f"QToolButton#aboutButton:pressed {{"
            f" background-color: {theme.FILL};"
            f" border-color: {theme.SEP};"
            f" }}"
            f"QToolButton#aboutButton:focus {{"
            f" border: {theme.CONTROL_BORDER_WIDTH}px solid {theme.ACCENT};"
            f" }}"
        )

    def _update_shadow(self) -> None:
        effect = self.graphicsEffect()
        if self.hasFocus():
            if not isinstance(effect, QGraphicsDropShadowEffect):
                effect = QGraphicsDropShadowEffect(self)
                self.setGraphicsEffect(effect)
            effect.setBlurRadius(float(theme.CONTROL_GLOW_BLUR))
            effect.setOffset(0.0, 0.0)
            effect.setColor(_qcolor(theme.ACCENT_TINT))
            return
        if self._hovered and not self.isDown():
            if not isinstance(effect, QGraphicsDropShadowEffect):
                effect = QGraphicsDropShadowEffect(self)
                self.setGraphicsEffect(effect)
            effect.setBlurRadius(float(theme.BUTTON_PRIMARY_SHADOW_BLUR))
            effect.setOffset(0.0, float(theme.BUTTON_PRIMARY_SHADOW_OFFSET_Y))
            effect.setColor(_qcolor(theme.CARD_SHADOW_1_COLOR))
            return
        if effect is not None:
            self.setGraphicsEffect(None)

    def _set_hovered(self, hovered: bool) -> None:
        if self._hovered == hovered:
            return
        self._hovered = hovered
        self.setProperty("hovered", hovered)
        self.setIcon(self._icon_hover if hovered else self._icon_default)
        self._update_shadow()

    def enterEvent(self, event) -> None:  # noqa: N802
        self._set_hovered(True)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._set_hovered(False)
        super().leaveEvent(event)

    def focusInEvent(self, event) -> None:  # noqa: N802
        super().focusInEvent(event)
        self.setProperty("focused", True)
        self._update_shadow()

    def focusOutEvent(self, event) -> None:  # noqa: N802
        super().focusOutEvent(event)
        self.setProperty("focused", False)
        self._update_shadow()


class StatusBar(QWidget):
    """32px translucent status bar with five fields and a hidden progress area."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("statusBar")
        self.setFixedHeight(theme.STATUSBAR_HEIGHT)
        self.setStyleSheet(
            f"#statusBar {{ background-color: {theme.SURFACE_TRANSLUCENT}; "
            f"border-top: 1px solid {theme.SEP}; }}"
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(theme.STATUSBAR_PADDING_H, 0, theme.STATUSBAR_PADDING_H, 0)
        layout.setSpacing(theme.STATUS_FIELD_SPACING)

        self._separators: list[QFrame] = []
        self.total_label = self._make_label("statusTotal")
        self.selected_label = self._make_label("statusSelected")
        self.zoom_label = self._make_label("statusZoom")
        self.ocr_lang_label = self._make_label("statusOcrLang")
        self.model_label = self._make_label("statusModel")

        for index, label in enumerate(
            (
                self.total_label,
                self.selected_label,
                self.zoom_label,
                self.ocr_lang_label,
                self.model_label,
            )
        ):
            if index:
                separator = self._make_separator()
                self._separators.append(separator)
                layout.addWidget(separator)
            layout.addWidget(label)

        layout.addStretch(1)

        self.progress_container = QWidget(self)
        self.progress_container.setObjectName("statusProgress")
        progress_layout = QHBoxLayout(self.progress_container)
        progress_layout.setContentsMargins(0, 0, 0, 0)
        progress_layout.setSpacing(theme.NOTICE_SPACING)
        self.progress_bar = QProgressBar(self.progress_container)
        self.progress_bar.setObjectName("statusProgressBar")
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedSize(theme.PROGRESS_BAR_WIDTH, theme.PROGRESS_BAR_HEIGHT)
        bar_radius = theme.PROGRESS_BAR_HEIGHT // 2
        self.progress_bar.setStyleSheet(
            f"QProgressBar {{ background-color: {theme.FILL}; border: none; "
            f"border-radius: {bar_radius}px; }}"
            f"QProgressBar::chunk {{ background-color: {theme.ACCENT}; "
            f"border-radius: {bar_radius}px; }}"
        )
        progress_layout.addWidget(self.progress_bar)
        self.progress_label = self._make_label("statusProgressLabel")
        progress_layout.addWidget(self.progress_label)
        self.progress_container.setVisible(False)
        layout.addWidget(self.progress_container)

        self.set_total(0)
        self.set_selected(0)
        self.set_zoom(theme.CELL_DEFAULT)
        self.set_ocr_lang("ch")
        self.set_model_source("cache")

    def _make_label(self, object_name: str) -> QLabel:
        label = QLabel(self)
        label.setObjectName(object_name)
        label.setFont(_font(theme.FONT_FOOTNOTE_SIZE, theme.FONT_FOOTNOTE_WEIGHT))
        label.setStyleSheet(f"color: {theme.LABEL_2};")
        return label

    def _make_separator(self) -> QFrame:
        separator = QFrame(self)
        separator.setObjectName("statusSeparator")
        separator.setFixedSize(1, theme.SPACE_4 - 2)
        separator.setStyleSheet(f"background-color: {theme.SEP}; border: none;")
        return separator

    def set_total(self, total: int) -> None:
        self.total_label.setText(strings.get("status.total", total=total))

    def set_selected(self, selected: int) -> None:
        self.selected_label.setText(strings.get("status.selected", selected=selected))

    def set_zoom(self, width: int) -> None:
        self.zoom_label.setText(strings.get("status.zoom", width=width))

    def set_ocr_lang(self, lang: str | Sequence[str]) -> None:
        langs = (lang,) if isinstance(lang, str) else tuple(lang)
        if not langs or any(item not in _OCR_LANGS for item in langs):
            raise ValueError(f"unsupported OCR language: {lang!r}")
        self.ocr_lang_label.setText(strings.ocr_lang_status(langs))

    def set_model_source(self, source: str) -> None:
        try:
            key = _MODEL_SOURCE_KEYS[source]
        except KeyError:
            raise ValueError(f"unsupported OCR model source: {source!r}") from None
        self.model_label.setText(strings.STRINGS[key])

    def set_progress(self, phase: str, done: int, total: int) -> None:
        """Show the progress area for *phase* with ``done`` of ``total`` items."""
        self.progress_label.setText(strings.get(f"status.progress.{phase}", done=done, total=total))
        upper = max(1, int(total))
        self.progress_bar.setRange(0, upper)
        self.progress_bar.setValue(max(0, min(int(done), upper)))
        self.progress_container.setVisible(True)

    def clear_progress(self) -> None:
        """Hide the progress area (hidden widgets take no layout space)."""
        self.progress_container.setVisible(False)


class MainWindow(QMainWindow):
    """Main window skeleton for 冰宁扫描助手 (T-GUI-01)."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        dialog_provider: DialogProvider | None = None,
        notice_auto_hide_ms: int | None = None,
        thumbnails: ThumbnailManager | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(strings.STRINGS["window.title"])
        # Keep the OS-native close button even on window managers that honor
        # explicit hints; the in-toolbar X button below is an additional path.
        self.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, True)
        self.resize(*theme.WINDOW_DEFAULT)
        self.setMinimumSize(QSize(*theme.WINDOW_MIN))

        self.image_model = ImageListModel(self)
        self.dialog_provider: DialogProvider = (
            dialog_provider if dialog_provider is not None else QtDialogProvider(self)
        )
        self.ocr_lang = "ch"
        self.ocr_langs: tuple[str, ...] = ("ch",)
        self.ocr_model_dir: Path | None = None
        env_model_dir = os.environ.get(_OCR_MODEL_DIR_ENV, "").strip()
        self.ocr_env_model_dir: Path | None = Path(env_model_dir) if env_model_dir else None
        self.actions: dict[str, QAction] = {}
        self.menus: dict[str, QMenu] = {}
        self.buttons: dict[str, QToolButton] = {}
        self.tool_buttons: list[QToolButton] = []
        self.about_dialog: AboutDialog | None = None
        self.batch_pool = QThreadPool(self)
        self.batch_pool.setMaxThreadCount(BATCH_POOL_MAX_THREADS)
        self.import_signals = TaskSignals(self)
        self.import_signals.progress.connect(self._on_import_progress)
        self.import_signals.finished.connect(self._on_import_finished)
        self.import_signals.failed.connect(self._on_import_failed)
        self._active_import_tasks: list[ImportTask] = []
        self.process_signals = TaskSignals(self)
        self.process_signals.progress.connect(self._on_process_progress)
        self.process_signals.item_done.connect(self._on_process_item_done)
        self.process_signals.finished.connect(self._on_process_finished)
        self.process_signals.failed.connect(self._on_process_failed)
        self._active_process_tasks: list[ProcessTask] = []
        self._process_running = False
        self._process_results: list[ProcessResult] = []
        self._process_discarded = False
        self.export_signals = TaskSignals(self)
        self.export_signals.progress.connect(self._on_export_progress)
        self.export_signals.finished.connect(self._on_export_finished)
        self.export_signals.failed.connect(self._on_export_failed)
        self._active_export_tasks: list[ExportTask] = []
        self.word_signals = TaskSignals(self)
        self.word_signals.progress.connect(self._on_word_export_progress)
        self.word_signals.finished.connect(self._on_word_export_finished)
        self.word_signals.failed.connect(self._on_word_export_failed)
        self._active_word_tasks = self._active_export_tasks
        self.thumbnails = thumbnails if thumbnails is not None else ThumbnailManager(self)
        self.thumbnail_manager = self.thumbnails
        self.thumb_pool = self.thumbnails.thumb_pool

        central = QWidget(self)
        central.setObjectName("centralWidget")
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.toolbar = self._build_toolbar(central)
        layout.addWidget(self.toolbar)

        self.grid = GridView(
            central,
            model=self.image_model,
            thumbnails=self.thumbnails,
        )
        self.grid.selection_changed.connect(self._on_selection_changed)
        self.grid.remove_selected_requested.connect(self._on_remove_selected_requested)
        self.grid.clear_list_requested.connect(self._on_clear_list_requested)
        layout.addWidget(self.grid, 1)

        self.notice_bar = NoticeBar(central, auto_hide_ms=notice_auto_hide_ms)
        layout.addWidget(self.notice_bar)

        self.status_bar = StatusBar(central)
        layout.addWidget(self.status_bar)
        self.status_bar.set_model_source(self._ocr_model_source())
        self.grid.zoom_changed.connect(self._on_zoom_changed)
        self.status_bar.set_zoom(self.grid.cell_width)

        self.setCentralWidget(central)

        self.process_dialog = ImageProcessDialog(self)
        self.image_process_dialog = self.process_dialog
        self.process_dialog.execute_requested.connect(self._on_process_execute_requested)

        self.image_model.rowsInserted.connect(self._on_model_changed)
        self.image_model.rowsRemoved.connect(self._on_model_changed)
        self.image_model.modelReset.connect(self._on_model_changed)
        self.image_model.orderChanged.connect(self._on_order_changed)
        self._on_model_changed()

    # --- toolbar and menus -------------------------------------------------

    def _style_menu(self, menu: QMenu) -> None:
        apply_menu_style(menu)

    def _add_action(self, menu: QMenu, key: str) -> QAction:
        action = QAction(strings.STRINGS[key], menu)
        menu.addAction(action)
        self.actions[key] = action
        return action

    def _create_button(
        self, parent: QWidget, key: str, text_key: str, icon_name: str, menu: QMenu
    ) -> QToolButton:
        button = QToolButton(parent)
        button.setObjectName("toolbarButton")
        button.setText(strings.STRINGS[text_key])
        button.setIcon(icons.big_button_icon(icon_name))
        button.setIconSize(QSize(theme.BIGBUTTON_ICON_SIZE, theme.BIGBUTTON_ICON_SIZE))
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        button.setMenu(menu)
        button.setFixedHeight(theme.BIGBUTTON_HEIGHT)
        button.setFont(_font(theme.FONT_HEADLINE_SIZE, theme.FONT_HEADLINE_WEIGHT))
        button.setStyleSheet(
            f"QToolButton#toolbarButton {{ border: none; "
            f"border-radius: {theme.TOOLBAR_BUTTON_RADIUS}px; "
            f"padding: {theme.TOOLBAR_BUTTON_PADDING_V}px "
            f"{theme.TOOLBAR_BUTTON_PADDING_H}px; color: {theme.LABEL}; "
            f"background-color: transparent; }}"
            f"QToolButton#toolbarButton:hover {{ "
            f"background-color: {theme.TOOLBAR_BUTTON_HOVER}; }}"
            f"QToolButton#toolbarButton:pressed, QToolButton#toolbarButton:open {{ "
            f"background-color: {theme.ACCENT_TINT}; }}"
        )
        self.buttons[key] = button
        self.tool_buttons.append(button)
        self.menus[key] = menu
        return button

    def _build_toolbar(self, parent: QWidget) -> QWidget:
        toolbar = QWidget(parent)
        toolbar.setObjectName("toolbar")
        toolbar.setFixedHeight(theme.TOOLBAR_HEIGHT)
        toolbar.setStyleSheet(
            f"#toolbar {{ background-color: {theme.SURFACE_TRANSLUCENT}; "
            f"border-bottom: 1px solid {theme.SEP}; }}"
        )
        layout = QHBoxLayout(toolbar)
        layout.setContentsMargins(theme.TOOLBAR_PADDING_H, 0, theme.TOOLBAR_PADDING_H, 0)
        layout.setSpacing(theme.BIGBUTTON_SPACING)
        layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        specs = (
            ("import", "toolbar.import", "import", self._build_import_menu),
            ("convert", "toolbar.convert", "convert", self._build_convert_menu),
            ("ocr_pdf", "toolbar.ocr_pdf", "ocr_pdf", self._build_ocr_menu),
            ("process", "toolbar.process", "process", self._build_process_menu),
            ("restore", "toolbar.restore", "restore", self._build_restore_menu),
        )
        for key, text_key, icon_name, builder in specs:
            menu = builder(toolbar)
            button = self._create_button(toolbar, key, text_key, icon_name, menu)
            setattr(self, f"{key}_button", button)
            layout.addWidget(button)
        layout.addStretch(1)
        self.aboutButton = _AboutButton(toolbar)
        self.about_button = self.aboutButton
        self.aboutButton.clicked.connect(self._on_about_clicked)
        layout.addWidget(self.aboutButton)
        layout.addSpacing(theme.SPACE_2)
        self.closeButton = _CloseButton(toolbar)
        self.close_button = self.closeButton
        self.closeButton.clicked.connect(self._on_close_clicked)
        layout.addWidget(self.closeButton)
        return toolbar

    def _close_open_popups(self) -> None:
        """Close any open toolbar dropdown or grid context menu first."""
        for _ in range(8):
            popup = QApplication.activePopupWidget()
            if popup is None:
                break
            popup.close()
        context_menu = self.grid.last_context_menu
        if context_menu is not None and context_menu.isVisible():
            context_menu.close()
        for menu in list(self.findChildren(QMenu)):
            if menu.isVisible():
                menu.close()

    def _on_close_clicked(self) -> None:
        """Exit the GUI application through the standard window close path."""
        self._close_open_popups()
        self.close()

    def _on_about_clicked(self) -> None:
        self._close_open_popups()
        dialog = AboutDialog(self)
        self.about_dialog = dialog
        try:
            dialog.exec()
        finally:
            self.activateWindow()
            self.aboutButton.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def _build_import_menu(self, parent: QWidget) -> QMenu:
        menu = QMenu(strings.STRINGS["toolbar.import"], parent)
        self._style_menu(menu)
        self._add_action(menu, "menu.import.file").triggered.connect(self._on_import_file_triggered)
        self._add_action(menu, "menu.import.dir").triggered.connect(self._on_import_dir_triggered)
        self.import_menu = menu
        return menu

    def _build_convert_menu(self, parent: QWidget) -> QMenu:
        menu = QMenu(strings.STRINGS["toolbar.convert"], parent)
        self._style_menu(menu)
        for key in _CONVERT_FORMAT_KEYS:
            action = self._add_action(menu, key)
            fmt = key.rsplit(".", 1)[-1]
            action.triggered.connect(
                lambda *_args, _fmt=fmt: self._on_export_format_triggered(_fmt)
            )
        pdf_menu = QMenu(strings.STRINGS["menu.convert.pdf"], menu)
        self._style_menu(pdf_menu)
        pdf_single = self._add_action(pdf_menu, "menu.convert.pdf_single")
        pdf_single.triggered.connect(lambda *_args: self._on_export_format_triggered("pdf"))
        pdf_merge = self._add_action(pdf_menu, "menu.convert.pdf_merge")
        pdf_merge.triggered.connect(self._on_export_merge_triggered)
        pdf_action = menu.addMenu(pdf_menu)
        pdf_action.setText(strings.STRINGS["menu.convert.pdf"])
        self.actions["menu.convert.pdf"] = pdf_action
        self.pdf_menu = pdf_menu
        self.pdf_action = pdf_action
        self.convert_menu = menu
        return menu

    def _build_ocr_menu(self, parent: QWidget) -> QMenu:
        menu = QMenu(strings.STRINGS["toolbar.ocr_pdf"], parent)
        self._style_menu(menu)
        merge = self._add_action(menu, "menu.ocr.merge")
        single = self._add_action(menu, "menu.ocr.single")
        merge.triggered.connect(self._on_ocr_merge_triggered)
        single.triggered.connect(self._on_ocr_single_triggered)
        word_menu = QMenu(strings.STRINGS["menu.ocr.word"], menu)
        self._style_menu(word_menu)
        word_merge = self._add_action(word_menu, "menu.ocr.word_merge")
        word_merge.triggered.connect(self._on_ocr_word_merge_triggered)
        word_single = self._add_action(word_menu, "menu.ocr.word_single")
        word_single.triggered.connect(self._on_ocr_word_single_triggered)
        word_action = menu.addMenu(word_menu)
        word_action.setText(strings.STRINGS["menu.ocr.word"])
        self.actions["menu.ocr.word"] = word_action
        self.word_menu = word_menu
        self.word_action = word_action
        menu.addSeparator()
        self.ocr_lang_group = QActionGroup(self)
        # OCR languages are multi-select (Issue #69): checkboxes are independent
        # so Chinese and English can be active together for mixed documents.
        self.ocr_lang_group.setExclusive(False)
        lang_ch = self._add_action(menu, "menu.ocr.lang.ch")
        lang_en = self._add_action(menu, "menu.ocr.lang.en")
        for action, lang in ((lang_ch, "ch"), (lang_en, "en")):
            action.setCheckable(True)
            self.ocr_lang_group.addAction(action)
            action.triggered.connect(
                lambda checked, _lang=lang: self._on_ocr_lang_toggled(_lang, bool(checked))
            )
        lang_ch.setChecked(True)
        model_dir = self._add_action(menu, "menu.ocr.model_dir")
        model_reset = self._add_action(menu, "menu.ocr.model_reset")
        model_dir.triggered.connect(self._on_model_dir_triggered)
        model_reset.triggered.connect(self._on_model_reset_triggered)
        self.ocr_menu = menu
        return menu

    def _build_process_menu(self, parent: QWidget) -> QMenu:
        menu = QMenu(strings.STRINGS["toolbar.process"], parent)
        self._style_menu(menu)
        action = self._add_action(menu, "menu.process.settings")
        action.triggered.connect(self._on_process_settings_triggered)
        self.process_menu = menu
        return menu

    def _build_restore_menu(self, parent: QWidget) -> QMenu:
        menu = QMenu(strings.STRINGS["toolbar.restore"], parent)
        self._style_menu(menu)
        selected = self._add_action(menu, "menu.restore.selected")
        selected.triggered.connect(self._on_restore_selected_triggered)
        all_action = self._add_action(menu, "menu.restore.all")
        all_action.triggered.connect(self._on_restore_all_triggered)
        self.restore_menu = menu
        return menu

    # --- session config handlers (FR-22; T-GUI-09) -------------------------

    def effective_ocr_model_dir(self) -> Path | None:
        """OCR model directory priority: explicit selection > env > default cache."""
        if self.ocr_model_dir is not None:
            return self.ocr_model_dir
        return self.ocr_env_model_dir

    def _ocr_model_source(self) -> str:
        if self.ocr_model_dir is not None:
            return "custom"
        if self.ocr_env_model_dir is not None:
            return "env"
        return "cache"

    def _on_ocr_lang_toggled(self, lang: str, checked: bool) -> None:
        """Update the selected OCR languages after a menu check/uncheck."""
        if lang not in _OCR_LANGS:
            raise ValueError(f"unsupported OCR language: {lang!r}")
        selected = set(self.ocr_langs)
        if checked:
            selected.add(lang)
        else:
            selected.discard(lang)
            if not selected:
                # Multi-select still requires at least one active language.
                self.actions[f"menu.ocr.lang.{lang}"].setChecked(True)
                return
        self._set_ocr_langs(selected)

    def _set_ocr_lang(self, lang: str | Sequence[str]) -> None:
        self._set_ocr_langs(lang)

    def _set_ocr_langs(self, langs: str | Sequence[str]) -> None:
        requested = {langs} if isinstance(langs, str) else set(langs)
        unknown = requested - set(_OCR_LANGS)
        if unknown:
            bad = sorted(unknown, key=str)[0]
            raise ValueError(f"unsupported OCR language: {bad!r}")
        selected = tuple(lang for lang in _OCR_LANGS if lang in requested)
        if not selected:
            raise ValueError("at least one OCR language must be selected")
        self.ocr_langs = selected
        for lang in _OCR_LANGS:
            action = self.actions[f"menu.ocr.lang.{lang}"]
            want_checked = lang in requested
            if action.isChecked() != want_checked:
                action.setChecked(want_checked)
        # The ch PP-OCRv4 recognizer covers mixed Chinese/English text, so it
        # is the effective engine whenever Chinese is part of the selection.
        self.ocr_lang = "ch" if "ch" in selected else "en"
        self.status_bar.set_ocr_lang(selected)

    def _on_model_dir_triggered(self, *_args: object) -> None:
        selected = self.dialog_provider.pick_model_directory(self)
        if selected is None:
            return
        self.ocr_model_dir = Path(selected)
        self.status_bar.set_model_source(self._ocr_model_source())
        self._update_action_states()

    def _on_model_reset_triggered(self, *_args: object) -> None:
        self.ocr_model_dir = None
        self.status_bar.set_model_source(self._ocr_model_source())
        self._update_action_states()

    # --- import flow (FR-20, AC-36) ----------------------------------------

    def _on_import_file_triggered(self, *_args: object) -> None:
        paths = self.dialog_provider.pick_files(self)
        if not paths:
            return
        self._start_import([Path(path) for path in paths])

    def _on_import_dir_triggered(self, *_args: object) -> None:
        selected = self.dialog_provider.pick_directory(self)
        if selected is None:
            return
        self._start_import([Path(selected)])

    def _start_import(self, paths: list[Path]) -> None:
        task = ImportTask(paths, recursive=True, signals=self.import_signals)
        self._active_import_tasks.append(task)
        self.batch_pool.start(task)

    def _release_import_task(self) -> None:
        if self._active_import_tasks:
            self._active_import_tasks.pop(0)

    def _on_import_progress(self, done: int, total: int, _phase: str) -> None:
        self.status_bar.set_progress("import", done, total)

    def _on_import_finished(self, result: object) -> None:
        self._release_import_task()
        self.status_bar.clear_progress()
        if not isinstance(result, ImportResult):
            return
        self._apply_import_result(result)

    def _on_import_failed(self, message: str) -> None:
        self._release_import_task()
        self.status_bar.clear_progress()
        self.notice_bar.show_notice(strings.STRINGS["import.none"] + "\n" + message, "error")

    def _apply_import_result(self, result: ImportResult) -> None:
        if result.empty_directory:
            self.notice_bar.show_notice(strings.STRINGS["import.empty_dir"], "warning")
            return
        existing_keys = self.image_model.source_keys()
        seen_keys = set(existing_keys)
        new_items: list[ImageItem] = []
        added = duplicate = unsupported = failed = 0
        failed_details: list[str] = []
        duplicate_details: list[str] = []
        for candidate, source_key in zip(result.candidates, result.source_keys):
            if candidate.status == "ok":
                assert source_key is not None  # computed off the UI thread
                if source_key in seen_keys:
                    duplicate += 1
                    duplicate_details.append(
                        strings.get("import.duplicate_line", name=Path(candidate.src).name)
                    )
                    continue
                seen_keys.add(source_key)
                is_pdf_page = candidate.pdf_page is not None
                base_name = Path(candidate.src).name
                display_name = (
                    strings.get(
                        "grid.name.pdf_page",
                        name=base_name,
                        page=int(candidate.pdf_page) + 1,
                    )
                    if is_pdf_page
                    else base_name
                )
                new_items.append(
                    ImageItem(
                        uid=uuid.uuid4().hex,
                        source_path=Path(candidate.src),
                        source_key=source_key,
                        display_name=display_name,
                        params=None,
                        status=ItemStatus.ORIGINAL,
                        degraded_steps=[],
                        error=None,
                        state_rev=0,
                        pdf_page=int(candidate.pdf_page) if is_pdf_page else None,
                        pdf_page_count=(
                            int(candidate.pdf_page_count)
                            if is_pdf_page and candidate.pdf_page_count is not None
                            else None
                        ),
                        render_status="pending" if is_pdf_page else "ready",
                        render_error=None,
                    )
                )
                added += 1
            elif candidate.status == "skipped":
                unsupported += 1
            else:
                failed += 1
                failed_details.append(self._failed_detail(candidate))
        if new_items:
            self.image_model.append_items(new_items)
        summary = strings.get(
            "import.done",
            added=added,
            duplicate=duplicate,
            unsupported=unsupported,
            failed=failed,
        )
        failure_lines = failed_details[:_IMPORT_DETAIL_LIMIT]
        if failed > _IMPORT_DETAIL_LIMIT:
            failure_lines.append(
                strings.get("notice.more_failures", n=failed - _IMPORT_DETAIL_LIMIT)
            )
        if added > 0:
            lines = [summary, *failure_lines]
            lines.extend(duplicate_details[:_IMPORT_DETAIL_LIMIT])
            self.notice_bar.show_notice("\n".join(lines), "success")
        elif result.candidates:
            lines = [strings.STRINGS["import.none"], summary, *failure_lines]
            self.notice_bar.show_notice("\n".join(lines), "warning")
        else:
            self.notice_bar.show_notice(strings.STRINGS["import.none"], "warning")

    @staticmethod
    def _failed_detail(candidate: ImportCandidate) -> str:
        return strings.get(
            "import.failed_line",
            name=Path(candidate.src).name,
            reason=candidate.reason,
        )

    # --- process flow (FR-23, AC-39) ---------------------------------------

    def _on_process_settings_triggered(self, *_args: object) -> None:
        if self.is_list_empty():
            return
        self._update_process_scope()
        self.process_dialog.reposition()
        self.process_dialog.show()
        self.process_dialog.raise_()
        self.process_dialog.activateWindow()

    def _update_process_scope(self) -> None:
        self.process_dialog.update_scope(self.grid.selected_count(), self.image_model.rowCount())

    def _on_process_execute_requested(self, params: object) -> None:
        if not isinstance(params, ProcessParams):
            return
        self._start_process(params)

    def _start_process(self, params: ProcessParams) -> None:
        if self._process_running:
            return
        uids = self.target_uids()
        if not uids:
            return
        targets: list[ProcessTarget] = []
        for uid in uids:
            item = self.image_model.item_for_uid(uid)
            if item is None:
                continue
            previous = item.params
            targets.append(
                ProcessTarget(
                    uid=item.uid,
                    state_rev=item.state_rev,
                    source_path=item.source_path,
                    display_name=item.display_name,
                    params=previous.copy() if isinstance(previous, ProcessParams) else previous,
                    pdf_page=item.pdf_page,
                )
            )
        if not targets:
            return
        params_snapshot = params.copy() if isinstance(params, ProcessParams) else ProcessParams()
        self._process_running = True
        self._process_results = []
        self._process_discarded = False
        self.grid.set_running_uids([target.uid for target in targets])
        self.process_dialog.begin_run(len(targets))
        self.status_bar.set_progress("process", 0, len(targets))
        dpr = dpr_bucket(float(self.grid.view.devicePixelRatioF()))
        task = ProcessTask(
            targets,
            params_snapshot.copy(),
            dpr=dpr,
            max_edge=self.thumbnails.max_edge,
            signals=self.process_signals,
            ocr_lang=self.ocr_lang,
            ocr_model_dir=self.effective_ocr_model_dir(),
        )
        self._active_process_tasks.append(task)
        self.batch_pool.start(task)

    def _on_process_progress(self, done: int, total: int, _phase: str) -> None:
        self.process_dialog.update_progress(done, total)
        self.status_bar.set_progress("process", done, total)

    def _on_process_item_done(self, uid: str, state_rev: int, payload: object) -> None:
        if not isinstance(payload, ProcessResult):
            return
        if payload.uid != uid or payload.state_rev != int(state_rev):
            return
        item = self.image_model.item_for_uid(uid)
        if item is None:
            self._process_discarded = True
            return
        if item.state_rev != payload.base_state_rev:
            self._process_discarded = True
            self.grid.set_running(uid, False)
            return
        if payload.status in (ItemStatus.PROCESSED, ItemStatus.DEGRADED):
            if payload.image is not None and not payload.image.isNull():
                self.thumbnails.store_processed(uid, payload.state_rev, payload.image, payload.dpr)
        applied = self.image_model.apply_process_result(
            uid,
            base_state_rev=payload.base_state_rev,
            status=payload.status,
            params=payload.params,
            degraded_steps=payload.degraded_steps,
            error=payload.error,
        )
        self.grid.set_running(uid, False)
        if applied:
            self._process_results.append(payload)

    def _on_process_finished(self, result: object) -> None:
        if self._active_process_tasks:
            self._active_process_tasks.pop(0)
        self._process_running = False
        self.grid.clear_running()
        self.status_bar.clear_progress()
        discarded_any = self._process_discarded
        self._process_discarded = False
        if not isinstance(result, ProcessBatchResult):
            self.process_dialog.abort_run()
            return
        if discarded_any:
            # A restore advanced state_rev while the batch was running, so
            # some/all results were discarded as stale (FR-24).  Report only
            # what actually applied; if nothing applied keep the restore
            # notice instead of overwriting it with a stale batch summary.
            entries = tuple(self._process_results)
            if not entries:
                self.process_dialog.abort_run()
                return
            success = sum(1 for entry in entries if entry.status is ItemStatus.PROCESSED)
            degraded = sum(1 for entry in entries if entry.status is ItemStatus.DEGRADED)
            failed = sum(1 for entry in entries if entry.status is ItemStatus.FAILED)
        else:
            entries = result.results
            success = result.success
            degraded = result.degraded
            failed = result.failed
        degraded_lines = [
            format_process_degraded(
                entry.index, entry.display_name, ", ".join(entry.degraded_steps)
            )
            for entry in entries
            if entry.status is ItemStatus.DEGRADED
        ]
        failed_lines = [
            format_process_failed(entry.index, entry.display_name, entry.error or "")
            for entry in entries
            if entry.status is ItemStatus.FAILED
        ]
        detail_lines = degraded_lines + failed_lines
        self.process_dialog.finish_run(success, degraded, failed, detail_lines)
        summary = format_process_summary(success, degraded, failed)
        if failed > 0:
            level = "error"
        elif degraded > 0:
            level = "warning"
        else:
            level = "success"
        notice_lines = [summary, *detail_lines[:_PROCESS_DETAIL_LIMIT]]
        shown_failures = min(
            len(failed_lines),
            max(0, _PROCESS_DETAIL_LIMIT - len(degraded_lines[:_PROCESS_DETAIL_LIMIT])),
        )
        omitted_failures = failed - shown_failures
        if omitted_failures > 0:
            notice_lines.append(strings.get("notice.more_failures", n=omitted_failures))
        self.notice_bar.show_notice("\n".join(notice_lines), level)

    def _on_process_failed(self, message: str) -> None:
        if self._active_process_tasks:
            self._active_process_tasks.pop(0)
        self._process_running = False
        self.grid.clear_running()
        self.status_bar.clear_progress()
        self.process_dialog.abort_run()
        self.notice_bar.show_notice(message, "error")

    # --- restore to source flow (FR-24, AC-40) -----------------------------

    def _on_restore_selected_triggered(self, *_args: object) -> None:
        selected = self.grid.selected_uids()
        if selected:
            self._restore_uids(selected, all_mode=False)
        else:
            self._restore_uids(self.image_model.uids(), all_mode=True)

    def _on_restore_all_triggered(self, *_args: object) -> None:
        self._restore_uids(self.image_model.uids(), all_mode=True)

    def _restore_uids(self, uids: list[str], *, all_mode: bool) -> int:
        """Immediately restore *uids* to source (no confirmation dialog)."""
        targets = self.image_model.restorable_uids(uids)
        if not targets:
            self.notice_bar.show_notice(strings.STRINGS["restore.none"], "info")
            return 0
        for uid in targets:
            self.thumbnails.restore_source(uid)
            self.grid.set_running(uid, False)
        restored = self.image_model.restore_uids(targets)
        if restored <= 0:
            self.notice_bar.show_notice(strings.STRINGS["restore.none"], "info")
            return 0
        if all_mode:
            text = strings.STRINGS["restore.all_done"]
        else:
            text = strings.get("restore.selected_done", n=restored)
        self.notice_bar.show_notice(text, "success")
        return restored

    # --- remove / clear flow (FR-28, AC-44; ARCHITECTURE §10.11) -----------

    def _on_remove_selected_requested(self, *_args: object) -> None:
        self.remove_selected()

    def _on_clear_list_requested(self, *_args: object) -> None:
        self.clear_list()

    def remove_selected(self) -> int:
        """Remove the selected rows from the session list (FR-28)."""
        uids = self.grid.selected_uids()
        if not uids:
            return 0
        return self._remove_session_items(uids, clear_all=False)

    def clear_list(self) -> int:
        """Remove every row from the session list (FR-28)."""
        if self.is_list_empty():
            return 0
        return self._remove_session_items(self.image_model.uids(), clear_all=True)

    def _remove_session_items(self, uids: list[str], *, clear_all: bool) -> int:
        known = set(self.image_model.uids())
        targets = [uid for uid in uids if uid in known]
        if not targets:
            return 0
        removed_set = set(targets)
        for uid in targets:
            self.thumbnails.clear_uid(uid)
            self.grid.set_running(uid, False)
        if clear_all:
            removed = self.image_model.clear_list()
        else:
            removed = self.image_model.remove_uids(targets)
        if removed <= 0:
            return 0
        self.grid.clear_selection()
        if clear_all:
            self.grid.clear_running()
        if self._process_results:
            kept = [entry for entry in self._process_results if entry.uid not in removed_set]
            if len(kept) != len(self._process_results):
                self._process_results = kept
                self._process_discarded = True
        self._on_model_changed()
        if clear_all:
            text = strings.STRINGS["clear.done"]
        else:
            text = strings.get("remove.done", n=removed)
        self.notice_bar.show_notice(text, "info")
        return removed

    # --- export flow (FR-21/FR-22, AC-37/AC-38; ARCHITECTURE §10.9) -------

    def _on_export_format_triggered(self, fmt: str, *_args: object) -> None:
        self._run_export(fmt, merged=False)

    def _on_export_merge_triggered(self, *_args: object) -> None:
        self._run_export("pdf", merged=True)

    def _on_ocr_merge_triggered(self, *_args: object) -> None:
        self._run_export("pdf", merged=True, ocr=True)

    def _on_ocr_single_triggered(self, *_args: object) -> None:
        self._run_export("pdf", merged=False, ocr=True)

    def _on_ocr_word_merge_triggered(self, *_args: object) -> None:
        self._run_word_export(merged=True)

    def _on_ocr_word_single_triggered(self, *_args: object) -> None:
        self._run_word_export(merged=False)

    def _export_target_snapshot(self) -> list[ExportTarget]:
        """Snapshot targets in model order (selected subset or all rows)."""
        targets: list[ExportTarget] = []
        for uid in self.target_uids():
            item = self.image_model.item_for_uid(uid)
            if item is None:
                continue
            params = item.params
            targets.append(
                ExportTarget(
                    uid=item.uid,
                    state_rev=item.state_rev,
                    source_path=item.source_path,
                    display_name=item.display_name,
                    params=params.copy() if isinstance(params, ProcessParams) else params,
                    pdf_page=item.pdf_page,
                )
            )
        return targets

    def _run_export(self, fmt: str, *, merged: bool, ocr: bool = False) -> None:
        if self.is_list_empty():
            return
        targets = self._export_target_snapshot()
        if not targets:
            return
        ocr_lang = self.ocr_lang
        ocr_model_dir = self.effective_ocr_model_dir()
        selected = self.dialog_provider.pick_output_directory(self)
        if selected is None:
            return
        self._start_export(
            targets,
            fmt,
            Path(selected),
            merged=merged,
            ocr=ocr,
            ocr_lang=ocr_lang,
            ocr_model_dir=ocr_model_dir,
        )

    def _start_export(
        self,
        targets: list[ExportTarget],
        fmt: str,
        output_dir: Path,
        *,
        merged: bool = False,
        ocr: bool = False,
        ocr_lang: str = "ch",
        ocr_model_dir: Path | None = None,
    ) -> None:
        if not targets:
            return
        phase = "ocr_pdf" if ocr else "export"
        self.status_bar.set_progress(phase, 0, len(targets))
        task = ExportTask(
            targets,
            fmt,
            output_dir,
            mode="merged" if merged else "files",
            ocr=ocr,
            ocr_lang=ocr_lang,
            ocr_model_dir=ocr_model_dir,
            signals=self.export_signals,
        )
        self._active_export_tasks.append(task)
        self.batch_pool.start(task)

    def _on_export_progress(self, done: int, total: int, phase: str) -> None:
        self.status_bar.set_progress(phase or "export", done, total)

    def _export_failure_lines(self, result: ExportBatchResult) -> list[str]:
        failed_entries = [entry for entry in result.results if entry.status != "success"]
        lines = [
            strings.get(
                "export.failed_line",
                name=entry.display_name or "unknown",
                reason=entry.reason,
            )
            for entry in failed_entries[:_EXPORT_DETAIL_LIMIT]
        ]
        shown = min(len(failed_entries), _EXPORT_DETAIL_LIMIT)
        omitted = max(0, result.failed - shown)
        if omitted > 0:
            lines.append(strings.get("notice.more_failures", n=omitted))
        return lines

    def _on_export_finished(self, result: object) -> None:
        if self._active_export_tasks:
            self._active_export_tasks.pop(0)
        self.status_bar.clear_progress()
        if not isinstance(result, ExportBatchResult):
            return
        failure_lines = self._export_failure_lines(result)
        if result.mode == "merged":
            self._finish_merged_export(result, failure_lines)
            return
        summary_key = "export.ocr_single_done" if result.ocr else "export.done"
        summary = strings.get(
            summary_key,
            success=result.success,
            failed=result.failed,
            output_dir="" if result.output_dir is None else str(result.output_dir),
        )
        if result.failed == 0 and result.success > 0:
            level = "success"
        elif result.success > 0:
            level = "warning"
        else:
            level = "error"
        self.notice_bar.show_notice("\n".join([summary, *failure_lines]), level)

    def _finish_merged_export(self, result: ExportBatchResult, failure_lines: list[str]) -> None:
        if result.merged_dst is None or result.pages <= 0:
            reason = next(
                (
                    entry.reason
                    for entry in result.results
                    if entry.status != "success" and entry.reason
                ),
                "no valid pages",
            )
            text = strings.get("export.failed_global", reason=reason)
            self.notice_bar.show_notice("\n".join([text, *failure_lines]), "error")
            return
        summary_key = "export.ocr_merge_done" if result.ocr else "export.pdf_merge_done"
        summary = strings.get(
            summary_key,
            path=str(result.merged_dst),
            pages=result.pages,
        )
        level = "success" if result.failed == 0 else "warning"
        self.notice_bar.show_notice("\n".join([summary, *failure_lines]), level)

    def _on_export_failed(self, message: str) -> None:
        if self._active_export_tasks:
            self._active_export_tasks.pop(0)
        self.status_bar.clear_progress()
        reason = message or "export failed"
        self.notice_bar.show_notice(strings.get("export.failed_global", reason=reason), "error")

    # --- editable Word export flow (FR-30/AC-46; ARCHITECTURE §11.12) ------

    def _run_word_export(self, *, merged: bool) -> None:
        if self.is_list_empty():
            return
        targets = self._export_target_snapshot()
        if not targets:
            return
        ocr_lang = self.ocr_lang
        ocr_model_dir = self.effective_ocr_model_dir()
        selected = self.dialog_provider.pick_output_directory(self)
        if selected is None:
            return
        self._start_word_export(
            targets,
            Path(selected),
            merged=merged,
            ocr_lang=ocr_lang,
            ocr_model_dir=ocr_model_dir,
        )

    def _start_word_export(
        self,
        targets: list[ExportTarget],
        output_dir: Path,
        *,
        merged: bool = False,
        ocr_lang: str = "ch",
        ocr_model_dir: Path | None = None,
    ) -> None:
        if not targets:
            return
        self.status_bar.set_progress("export", 0, len(targets))
        task = WordExportTask(
            targets,
            output_dir,
            mode="merged" if merged else "files",
            ocr_lang=ocr_lang,
            ocr_model_dir=ocr_model_dir,
            signals=self.word_signals,
        )
        self._active_export_tasks.append(task)
        self.batch_pool.start(task)

    def _on_word_export_progress(self, done: int, total: int, phase: str) -> None:
        self.status_bar.set_progress(phase or "export", done, total)

    def _on_word_export_finished(self, result: object) -> None:
        if self._active_export_tasks:
            self._active_export_tasks.pop(0)
        self.status_bar.clear_progress()
        if not isinstance(result, WordExportResult):
            return
        failure_lines = self._export_failure_lines(result)
        if result.mode == "merged":
            self._finish_word_merged_export(result, failure_lines)
            return
        summary = strings.get(
            "export.word_single_done",
            success=result.success,
            failed=result.failed,
            output_dir="" if result.output_dir is None else str(result.output_dir),
        )
        warning_line = strings.STRINGS["word.table_fallback"] if result.warnings else ""
        lines = [summary, *failure_lines]
        if warning_line:
            lines.append(warning_line)
        if result.failed == 0 and result.success > 0 and not result.warnings:
            level = "success"
        elif result.success > 0:
            level = "warning"
        else:
            level = "error"
        self.notice_bar.show_notice("\n".join(lines), level)

    def _finish_word_merged_export(
        self, result: WordExportResult, failure_lines: list[str]
    ) -> None:
        warning_line = strings.STRINGS["word.table_fallback"] if result.warnings else ""
        if result.merged_dst is None or result.pages <= 0:
            reason = next(
                (
                    entry.reason
                    for entry in result.results
                    if entry.status != "success" and entry.reason
                ),
                "no valid pages",
            )
            text = strings.get("export.failed_global", reason=reason)
            lines = [text, *failure_lines]
            if warning_line:
                lines.append(warning_line)
            self.notice_bar.show_notice("\n".join(lines), "error")
            return
        summary = strings.get(
            "export.word_merge_done",
            path=str(result.merged_dst),
            pages=result.pages,
        )
        lines = [summary, *failure_lines]
        if warning_line:
            lines.append(warning_line)
        level = "warning" if (result.failed > 0 or result.warnings) else "success"
        self.notice_bar.show_notice("\n".join(lines), level)

    def _on_word_export_failed(self, message: str) -> None:
        if self._active_export_tasks:
            self._active_export_tasks.pop(0)
        self.status_bar.clear_progress()
        reason = message or "export failed"
        self.notice_bar.show_notice(strings.get("export.failed_global", reason=reason), "error")

    # --- menu enable-state rules (FR-19 / §11.3) ---------------------------

    def _on_model_changed(self, *_args: object) -> None:
        count = self.image_model.rowCount()
        self.grid.set_items_count(count)
        self.status_bar.set_total(count)
        self.status_bar.set_selected(self.grid.selected_count())
        self._update_process_scope()
        self._update_action_states()

    def _on_selection_changed(self) -> None:
        self.status_bar.set_selected(self.grid.selected_count())
        self._update_process_scope()

    def _on_order_changed(self) -> None:
        """Keep status-bar totals in sync after an in-memory reorder."""
        self.status_bar.set_total(self.image_model.rowCount())
        self.status_bar.set_selected(self.grid.selected_count())

    def _on_zoom_changed(self, width: int) -> None:
        self.status_bar.set_zoom(width)

    def target_uids(self) -> list[str]:
        """Selected uids in model order; all uids when nothing is selected."""
        return self.grid.target_uids()

    def selected_uids(self) -> list[str]:
        return self.grid.selected_uids()

    def set_running_uids(self, uids: list[str] | set[str] | tuple[str, ...]) -> None:
        self.grid.set_running_uids(uids)

    def set_item_running(self, uid: str, running: bool = True) -> None:
        self.grid.set_running(uid, running)

    def clear_running(self) -> None:
        self.grid.clear_running()

    def is_list_empty(self) -> bool:
        """Return ``True`` while the session list has no rows."""
        return self.image_model.rowCount() == 0

    def _apply_list_state(self, has_items: bool) -> None:
        enabled = bool(has_items)
        for key in _EXECUTION_ACTION_KEYS:
            self.actions[key].setEnabled(enabled)
        for key in _ALWAYS_ENABLED_ACTION_KEYS:
            self.actions[key].setEnabled(True)
        self.actions["menu.ocr.model_reset"].setEnabled(self.ocr_model_dir is not None)
        for button in self.tool_buttons:
            button.setEnabled(True)
        self.aboutButton.setEnabled(True)

    def _update_action_states(self) -> None:
        self._apply_list_state(not self.is_list_empty())

    # --- window lifecycle --------------------------------------------------

    def moveEvent(self, event) -> None:  # noqa: N802
        super().moveEvent(event)
        dialog = getattr(self, "process_dialog", None)
        if dialog is not None and dialog.isVisible():
            dialog.reposition()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        dialog = getattr(self, "process_dialog", None)
        if dialog is not None and dialog.isVisible():
            dialog.reposition()

    def closeEvent(self, event) -> None:  # noqa: N802
        process_tasks = list(self._active_process_tasks)
        export_tasks = list(self._active_export_tasks)
        if process_tasks or export_tasks:
            for task in process_tasks:
                task.cancel()
            for task in export_tasks:
                task.cancel()
            self.batch_pool.clear()
            self.batch_pool.waitForDone(2000)
            self._active_process_tasks.clear()
            self._active_export_tasks.clear()
        if self._process_running:
            self._process_running = False
            self.process_dialog.abort_run()
            self.grid.clear_running()
            self.status_bar.clear_progress()
        elif export_tasks:
            self.status_bar.clear_progress()
        super().closeEvent(event)
