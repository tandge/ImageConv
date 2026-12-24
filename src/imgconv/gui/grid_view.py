"""Grid view, thumbnail delegate and multi-selection (ARCHITECTURE §10.7/§11.5).

``GridView`` keeps the T-GUI-01 canvas/empty-state surface and embeds a
``QListView`` in ``IconMode`` with the T-GUI-01 ``ImageListModel`` and a
custom :class:`ThumbnailDelegate` (ADR-26, no ``setItemWidget`` and no
``QGraphicsView``).  The delegate paints cards, rounded thumbnails, index
pills, elided filenames and status badges (including the transient
``处理中`` display state driven by the active-task uid set) using only theme
tokens and in-memory cached pixmaps — never disk I/O or decoding.

Responsive layout follows UI-Spec v1.2 §3.1::

    columns = max(1, (viewport_width - 40) // (cell_w + 16))
    cell_h = cell_w + 36
    gridSize = (cell_w + 16, cell_h + 16)
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import (
    QEvent,
    QItemSelectionModel,
    QModelIndex,
    QPoint,
    QPointF,
    QRectF,
    QSize,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QDrag,
    QFont,
    QFontMetrics,
    QHelpEvent,
    QIcon,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFrame,
    QLabel,
    QListView,
    QMenu,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from imgconv.gui import icons, strings, theme
from imgconv.gui.models import (
    ITEM_UIDS_MIME,
    ImageItem,
    ImageListModel,
    ItemStatus,
    tooltip_for_item,
)
from imgconv.gui.thumbnails import ThumbnailManager

__all__ = [
    "WHEEL_DELTA_STEP",
    "ZOOM_FACTOR",
    "DropTarget",
    "GridListView",
    "GridView",
    "ThumbnailDelegate",
    "apply_menu_style",
    "context_menu_icon",
    "menu_stylesheet",
]

#: Wheel-zoom factor applied once per full wheel notch (ADR-29, FR-25).
ZOOM_FACTOR = 1.1
#: Angle-delta units (1/8 degree) in one standard wheel notch.
WHEEL_DELTA_STEP = 120


@dataclass(frozen=True)
class DropTarget:
    """Resolved internal-drop insertion position for one viewport point.

    ``insert_row`` uses ``QAbstractItemModel`` drop-row semantics (insert
    before that row; ``rowCount`` appends).  ``indicator_row``/``below`` pick
    the target cell edge painted by the Delegate (UI-Spec §4.8).
    """

    insert_row: int
    indicator_row: int
    below: bool


_BADGE_TEXT_KEYS = {
    ItemStatus.ORIGINAL: "grid.badge.original",
    ItemStatus.PROCESSED: "grid.badge.processed",
    ItemStatus.DEGRADED: "grid.badge.degraded",
    ItemStatus.FAILED: "grid.badge.failed",
}
_BADGE_COLOR_TOKENS = {
    ItemStatus.ORIGINAL: (theme.BADGE_ORIGINAL_TEXT, theme.BADGE_ORIGINAL_BG),
    ItemStatus.PROCESSED: (theme.BADGE_PROCESSED_TEXT, theme.BADGE_PROCESSED_BG),
    ItemStatus.DEGRADED: (theme.BADGE_DEGRADED_TEXT, theme.BADGE_DEGRADED_BG),
    ItemStatus.FAILED: (theme.BADGE_FAILED_TEXT, theme.BADGE_FAILED_BG),
}
_RUNNING_COLOR_TOKENS = (theme.BADGE_RUNNING_TEXT, theme.BADGE_RUNNING_BG)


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


def menu_stylesheet() -> str:
    """QSS shared by toolbar and grid context menus (UI-Spec §3.3/§4.2)."""
    return (
        f"QMenu {{ background-color: {theme.MENU_MATERIAL}; "
        f"border: 1px solid {theme.SEP}; border-radius: {theme.MENU_RADIUS}px; "
        f"padding: {theme.MENU_PADDING}px; }}"
        f"QMenu::item {{ height: {theme.MENU_ITEM_HEIGHT}px; "
        f"padding: 0px {theme.MENU_ITEM_PADDING_H}px; "
        f"border-radius: {theme.MENU_ITEM_RADIUS}px; color: {theme.LABEL}; }}"
        f"QMenu::item:selected {{ background-color: {theme.ACCENT}; "
        f"color: {theme.LABEL_ON_ACCENT}; }}"
        f"QMenu::item:pressed {{ background-color: {theme.ACCENT_PRESSED}; "
        f"color: {theme.LABEL_ON_ACCENT}; }}"
        f"QMenu::item:disabled {{ color: {theme.LABEL_DISABLED}; "
        f"background-color: transparent; }}"
        f"QMenu::item:disabled:selected {{ color: {theme.LABEL_DISABLED}; "
        f"background-color: transparent; }}"
        f"QMenu::icon {{ width: {theme.ICON_SIZE_SM}px; "
        f"height: {theme.ICON_SIZE_SM}px; }}"
        f"QMenu::separator {{ height: 1px; background-color: {theme.SEP}; "
        f"margin: {theme.MENU_SEPARATOR_MARGIN_V}px "
        f"{theme.MENU_SEPARATOR_MARGIN_H}px; }}"
    )


def apply_menu_style(menu: QMenu, *, object_name: str = "appMenu") -> None:
    """Apply the UI-Spec §3.3 menu surface style to *menu*."""
    menu.setObjectName(object_name)
    menu.setMinimumWidth(theme.MENU_MIN_WIDTH)
    menu.setFont(_font(theme.FONT_BODY_SIZE, theme.FONT_BODY_WEIGHT))
    menu.setStyleSheet(menu_stylesheet())


def _context_icon_pixmap(kind: str, color: str) -> QPixmap:
    """Draw one 16px grid-context glyph (``remove``/``clear``) in *color*."""
    size = theme.ICON_SIZE_SM
    scale = 2
    pixmap = QPixmap(size * scale, size * scale)
    pixmap.fill(Qt.GlobalColor.transparent)
    pixmap.setDevicePixelRatio(float(scale))
    painter = QPainter(pixmap)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(_qcolor(color))
        pen.setWidthF(float(theme.ICON_STROKE))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if kind == "remove":
            # Trash can: lid, handle, body and two slats.
            painter.drawLine(QPointF(3.0, 4.5), QPointF(13.0, 4.5))
            painter.drawLine(QPointF(6.5, 4.5), QPointF(6.5, 3.0))
            painter.drawLine(QPointF(6.5, 3.0), QPointF(9.5, 3.0))
            painter.drawLine(QPointF(9.5, 3.0), QPointF(9.5, 4.5))
            painter.drawRoundedRect(QRectF(4.5, 4.5, 7.0, 8.5), 1.2, 1.2)
            painter.drawLine(QPointF(6.7, 6.8), QPointF(6.7, 10.7))
            painter.drawLine(QPointF(9.3, 6.8), QPointF(9.3, 10.7))
        else:
            # Clear list: three list rows plus a small cross.
            painter.drawLine(QPointF(3.0, 4.0), QPointF(10.0, 4.0))
            painter.drawLine(QPointF(3.0, 8.0), QPointF(8.0, 8.0))
            painter.drawLine(QPointF(3.0, 12.0), QPointF(10.0, 12.0))
            painter.drawLine(QPointF(10.5, 7.0), QPointF(13.5, 10.0))
            painter.drawLine(QPointF(13.5, 7.0), QPointF(10.5, 10.0))
    finally:
        painter.end()
    return pixmap


def context_menu_icon(kind: str) -> QIcon:
    """Return a theme-coloured QIcon with normal/active/disabled modes."""
    icon = QIcon()
    for mode, token in (
        (QIcon.Mode.Normal, theme.LABEL_2),
        (QIcon.Mode.Active, theme.LABEL_ON_ACCENT),
        (QIcon.Mode.Selected, theme.LABEL_ON_ACCENT),
        (QIcon.Mode.Disabled, theme.LABEL_DISABLED),
    ):
        icon.addPixmap(_context_icon_pixmap(kind, token), mode, QIcon.State.Off)
    return icon


def _status_of(item: ImageItem) -> ItemStatus:
    status = item.status
    if isinstance(status, ItemStatus):
        return status
    try:
        return ItemStatus(status)
    except ValueError:
        return ItemStatus.ORIGINAL


class ThumbnailDelegate(QStyledItemDelegate):
    """Card painter for one grid cell (§11.5 / UI-Spec §4.3/§4.4/§4.8)."""

    def __init__(
        self,
        manager: ThumbnailManager | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._manager = manager
        self._cell_w = theme.CELL_DEFAULT
        self._cell_h = theme.CELL_DEFAULT + theme.CELL_TEXT_BAND
        self._running: set[str] = set()
        self._hovered_row = -1
        self._drag_source_uids: set[str] = set()
        self._drop_indicator: tuple[int, bool] | None = None
        self._dpr = 1.0
        self._filename_font = _font(theme.FONT_FOOTNOTE_SIZE, theme.FONT_FILENAME_WEIGHT)
        self._badge_font = _font(
            theme.FONT_CAPTION_SIZE,
            theme.FONT_CAPTION_WEIGHT,
            theme.FONT_CAPTION_LETTER_SPACING,
        )
        self._index_font = _font(
            theme.FONT_CAPTION_SIZE,
            theme.FONT_CAPTION_WEIGHT,
            theme.FONT_CAPTION_LETTER_SPACING,
        )
        self._placeholder_font = _font(theme.FONT_FOOTNOTE_SIZE, theme.FONT_FOOTNOTE_WEIGHT)
        self._error_font = _font(theme.FONT_TITLE_SIZE, theme.FONT_TITLE_WEIGHT)
        self._filename_metrics = QFontMetrics(self._filename_font)
        self._badge_metrics = QFontMetrics(self._badge_font)
        self._index_metrics = QFontMetrics(self._index_font)
        self._color_cache: dict[str, QColor] = {}

    # --- configuration -----------------------------------------------------

    @property
    def manager(self) -> ThumbnailManager | None:
        return self._manager

    def set_manager(self, manager: ThumbnailManager | None) -> None:
        self._manager = manager

    @property
    def cell_width(self) -> int:
        return self._cell_w

    @property
    def cell_height(self) -> int:
        return self._cell_h

    def set_cell_size(self, cell_w: int, cell_h: int) -> None:
        self._cell_w = max(1, int(cell_w))
        self._cell_h = max(1, int(cell_h))

    @property
    def dpr(self) -> float:
        return self._dpr

    def set_dpr(self, dpr: float) -> None:
        self._dpr = max(0.25, float(dpr))

    @property
    def hovered_row(self) -> int:
        return self._hovered_row

    def set_hovered_row(self, row: int) -> None:
        self._hovered_row = int(row)

    # --- drag / drop visual state (UI-Spec §4.3/§4.8; T-GUI-05) ------------

    @property
    def drag_source_uids(self) -> set[str]:
        return set(self._drag_source_uids)

    def set_drag_source_uids(self, uids: Iterable[str]) -> None:
        self._drag_source_uids = {str(uid) for uid in uids}

    def is_drag_source(self, uid: str) -> bool:
        return str(uid) in self._drag_source_uids

    @property
    def drop_indicator(self) -> tuple[int, bool] | None:
        return self._drop_indicator

    def set_drop_indicator(self, row: int, below: bool) -> None:
        row = int(row)
        self._drop_indicator = (row, bool(below)) if row >= 0 else None

    def clear_drop_indicator(self) -> None:
        self._drop_indicator = None

    # --- transient running display state ----------------------------------

    @property
    def running_uids(self) -> set[str]:
        return set(self._running)

    def set_running_uids(self, uids: Iterable[str]) -> None:
        self._running = {str(uid) for uid in uids}

    def set_running(self, uid: str, running: bool = True) -> None:
        if running:
            self._running.add(str(uid))
        else:
            self._running.discard(str(uid))

    def clear_running(self) -> None:
        self._running.clear()

    def is_running(self, uid: str) -> bool:
        return str(uid) in self._running

    # --- badge / text mapping (testable contract) -------------------------

    def badge_text(self, item: ImageItem) -> str:
        if self.is_running(item.uid):
            return strings.STRINGS["grid.badge.running"]
        return strings.STRINGS[_BADGE_TEXT_KEYS[_status_of(item)]]

    def badge_colors(self, item: ImageItem) -> tuple[str, str]:
        """Return ``(text_token, background_token)`` for the item badge."""
        if self.is_running(item.uid):
            return _RUNNING_COLOR_TOKENS
        return _BADGE_COLOR_TOKENS[_status_of(item)]

    def badge_info(self, item: ImageItem) -> tuple[str, str, str, bool]:
        text = self.badge_text(item)
        foreground, background = self.badge_colors(item)
        return text, foreground, background, self.is_running(item.uid)

    def index_text(self, row: int) -> str:
        return strings.get("grid.index", index=int(row) + 1)

    def elided_filename(self, text: str, width: float | None = None) -> str:
        available = self._cell_w - 2 * theme.CELL_THUMB_PADDING if width is None else width
        return self._filename_metrics.elidedText(
            text, Qt.TextElideMode.ElideRight, int(max(0.0, available))
        )

    def tooltip_for(self, item: ImageItem) -> str:
        return tooltip_for_item(item, running=self.is_running(item.uid))

    def _color(self, token: str) -> QColor:
        color = self._color_cache.get(token)
        if color is None:
            color = _qcolor(token)
            self._color_cache[token] = color
        return color

    # --- QStyledItemDelegate painting -------------------------------------

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:  # noqa: N802
        return QSize(
            self._cell_w + theme.CELL_GAP,
            self._cell_h + theme.CELL_GAP,
        )

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex,
    ) -> None:
        item = index.data(Qt.ItemDataRole.UserRole)
        if not isinstance(item, ImageItem):
            return
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = self._hovered_row == index.row()
        drag_source = item.uid in self._drag_source_uids
        painter.save()
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            if drag_source:
                painter.setOpacity(float(theme.DRAG_SOURCE_OPACITY))
            cell = QRectF(option.rect)
            base = QRectF(cell.left(), cell.top(), self._cell_w, self._cell_h)
            if hovered:
                base = base.translated(0.0, -float(theme.CELL_HOVER_LIFT))
            self._paint_shadow(painter, base, hovered=hovered, selected=selected)
            ring = float(theme.CELL_SELECTED_RING_WIDTH)
            if selected:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(self._color(theme.ACCENT_TINT))
                painter.drawRoundedRect(base, theme.CELL_RADIUS, theme.CELL_RADIUS)
                card = base.adjusted(ring, ring, -ring, -ring)
            else:
                card = base
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._color(theme.SURFACE))
            painter.drawRoundedRect(card, theme.CELL_RADIUS, theme.CELL_RADIUS)
            if selected:
                painter.setBrush(self._color(theme.ACCENT_TINT))
                painter.drawRoundedRect(card, theme.CELL_RADIUS, theme.CELL_RADIUS)
            self._paint_card_border(painter, card, selected=selected, hovered=hovered)
            pad = float(theme.CELL_THUMB_PADDING)
            thumb_size = max(0.0, card.width() - 2.0 * pad)
            thumb = QRectF(card.left() + pad, card.top() + pad, thumb_size, thumb_size)
            self._paint_thumbnail(painter, thumb, item)
            self._paint_index(painter, thumb, index.row(), selected=selected)
            self._paint_text_band(painter, card, thumb, pad, item)
            painter.setOpacity(1.0)
            self._paint_drop_indicator(painter, base, index.row())
        finally:
            painter.restore()

    def _paint_drop_indicator(self, painter: QPainter, base: QRectF, row: int) -> None:
        """Paint the UI-Spec §4.8 insertion line for *row* when targeted."""
        indicator = self._drop_indicator
        if indicator is None or indicator[0] != row:
            return
        below = bool(indicator[1])
        offset = float(theme.DRAG_INDICATOR_OFFSET)
        line_w = float(theme.INDICATOR_WIDTH)
        glow_w = float(theme.DRAG_INDICATOR_GLOW_WIDTH)
        radius = float(theme.DRAG_INDICATOR_RADIUS)
        if below:
            center_y = base.bottom() + offset + line_w / 2.0
        else:
            center_y = base.top() - offset - line_w / 2.0
        left = base.left()
        width = max(0.0, base.width())
        if glow_w > 0.0 and width > 0.0:
            total = line_w + 2.0 * glow_w
            glow_rect = QRectF(left, center_y - total / 2.0, width, total)
            glow_radius = min(radius, total / 2.0)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._color(theme.DRAG_INDICATOR_GLOW_COLOR))
            painter.drawRoundedRect(glow_rect, glow_radius, glow_radius)
        if width > 0.0:
            core_rect = QRectF(left, center_y - line_w / 2.0, width, line_w)
            core_radius = min(radius, line_w / 2.0)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._color(theme.DRAG_INDICATOR_COLOR))
            painter.drawRoundedRect(core_rect, core_radius, core_radius)

    def _paint_shadow(
        self,
        painter: QPainter,
        rect: QRectF,
        *,
        hovered: bool,
        selected: bool,
    ) -> None:
        if hovered:
            base_color = QColor(self._color(theme.CELL_HOVER_BORDER))
            layers = 5
            offset = 2.0
        else:
            base_color = QColor(self._color(theme.CARD_SHADOW_1_COLOR))
            layers = 2
            offset = 1.0
        spread_step = 1.6 if hovered else 0.8
        for step in range(layers, 0, -1):
            layer = QColor(base_color)
            layer.setAlphaF(max(0.0, base_color.alphaF() / (step + 1.0)))
            grow = float(step) * spread_step
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(layer)
            painter.drawRoundedRect(
                rect.adjusted(-grow, -grow + offset, grow, grow + offset),
                theme.CELL_RADIUS + grow,
                theme.CELL_RADIUS + grow,
            )

    def _paint_card_border(
        self,
        painter: QPainter,
        card: QRectF,
        *,
        selected: bool,
        hovered: bool,
    ) -> None:
        if selected:
            token = theme.ACCENT
            width = float(theme.CELL_SELECTED_BORDER_WIDTH)
        elif hovered:
            token = theme.CELL_HOVER_BORDER
            width = 1.0
        else:
            token = theme.SEP
            width = float(theme.CELL_BORDER_WIDTH)
        pen = QPen(self._color(token), width)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        half = width / 2.0
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(
            card.adjusted(half, half, -half, -half),
            theme.CELL_RADIUS,
            theme.CELL_RADIUS,
        )

    def _paint_thumbnail(self, painter: QPainter, thumb: QRectF, item: ImageItem) -> None:
        clip = QPainterPath()
        clip.addRoundedRect(thumb, theme.THUMB_RADIUS, theme.THUMB_RADIUS)
        painter.save()
        try:
            painter.setClipPath(clip)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._color(theme.FILL))
            painter.drawRect(thumb)
            render_status = getattr(item, "render_status", "ready")
            if render_status in ("pending", "loading"):
                self._paint_thumbnail_placeholder(painter, thumb)
                return
            if render_status == "failed":
                self._paint_thumbnail_render_failed(painter, thumb)
                return
            pixmap = None
            if self._manager is not None:
                pixmap = self._manager.lookup(item, dpr=self._dpr)
            if pixmap is not None and not pixmap.isNull():
                ratio = max(0.25, float(pixmap.devicePixelRatio()) or 1.0)
                logical_w = pixmap.width() / ratio
                logical_h = pixmap.height() / ratio
                if logical_w > 0 and logical_h > 0 and thumb.width() > 0 and thumb.height() > 0:
                    scale = min(thumb.width() / logical_w, thumb.height() / logical_h)
                    draw_w = logical_w * scale
                    draw_h = logical_h * scale
                    target = QRectF(
                        thumb.left() + (thumb.width() - draw_w) / 2.0,
                        thumb.top() + (thumb.height() - draw_h) / 2.0,
                        draw_w,
                        draw_h,
                    )
                    painter.drawPixmap(target, pixmap, QRectF(pixmap.rect()))
            else:
                self._paint_thumbnail_placeholder(painter, thumb)
        finally:
            painter.restore()

    def _paint_thumbnail_placeholder(self, painter: QPainter, thumb: QRectF) -> None:
        painter.setPen(self._color(theme.LABEL_3))
        painter.setFont(self._placeholder_font)
        painter.drawText(thumb, Qt.AlignmentFlag.AlignCenter, "\u2026")

    def _paint_thumbnail_render_failed(self, painter: QPainter, thumb: QRectF) -> None:
        painter.setPen(self._color(theme.BADGE_FAILED_BG))
        painter.setFont(self._error_font)
        painter.drawText(thumb, Qt.AlignmentFlag.AlignCenter, "!")

    def _paint_index(
        self,
        painter: QPainter,
        thumb: QRectF,
        row: int,
        *,
        selected: bool,
    ) -> None:
        text = self.index_text(row)
        text_w = self._index_metrics.horizontalAdvance(text)
        pill = QRectF(
            thumb.left() + theme.SPACE_1,
            thumb.top() + theme.SPACE_1,
            float(text_w + 2 * theme.INDEX_BADGE_PADDING_H),
            float(theme.INDEX_BADGE_HEIGHT),
        )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._color(theme.ACCENT if selected else theme.OVERLAY))
        painter.drawRoundedRect(pill, theme.RADIUS_PILL, theme.RADIUS_PILL)
        painter.setFont(self._index_font)
        painter.setPen(self._color(theme.LABEL_ON_ACCENT))
        painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, text)

    def _paint_text_band(
        self,
        painter: QPainter,
        card: QRectF,
        thumb: QRectF,
        pad: float,
        item: ImageItem,
    ) -> None:
        band_top = thumb.bottom()
        band_h = max(0.0, card.bottom() - band_top)
        badge_text, fg_token, bg_token, running = self.badge_info(item)
        text_w = float(self._badge_metrics.horizontalAdvance(badge_text))
        ring_size = float(theme.BADGE_RING_SIZE) if running else 0.0
        extra = (ring_size + float(theme.SPACE_1)) if running else 0.0
        badge_w = float(theme.BADGE_PADDING_H) + extra + text_w + float(theme.BADGE_PADDING_H)
        badge_h = float(theme.BADGE_HEIGHT)
        badge = QRectF(
            card.right() - pad - badge_w,
            band_top + max(0.0, (band_h - badge_h) / 2.0),
            badge_w,
            badge_h,
        )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._color(bg_token))
        painter.drawRoundedRect(badge, theme.RADIUS_PILL, theme.RADIUS_PILL)
        if running:
            ring_rect = QRectF(
                badge.left() + float(theme.BADGE_PADDING_H),
                badge.top() + (badge_h - ring_size) / 2.0,
                ring_size,
                ring_size,
            )
            half = float(theme.BADGE_RING_WIDTH) / 2.0
            ring_rect = ring_rect.adjusted(half, half, -half, -half)
            painter.setPen(QPen(self._color(theme.SEP_STRONG), theme.BADGE_RING_WIDTH))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(ring_rect)
            arc_pen = QPen(self._color(theme.ACCENT), theme.BADGE_RING_WIDTH)
            arc_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(arc_pen)
            painter.drawArc(ring_rect, 90 * 16, -270 * 16)
        painter.setFont(self._badge_font)
        painter.setPen(self._color(fg_token))
        text_rect = QRectF(
            badge.left() + float(theme.BADGE_PADDING_H) + extra,
            badge.top(),
            text_w,
            badge_h,
        )
        painter.drawText(
            text_rect,
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            badge_text,
        )
        filename_left = card.left() + pad
        filename_width = max(0.0, badge.left() - float(theme.SPACE_2) - filename_left)
        filename_rect = QRectF(filename_left, band_top, filename_width, band_h)
        painter.setFont(self._filename_font)
        painter.setPen(self._color(theme.LABEL))
        elided = self.elided_filename(item.display_name, width=filename_width)
        painter.drawText(
            filename_rect,
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            elided,
        )

    def helpEvent(
        self,
        event: QHelpEvent,
        view: QAbstractItemView,
        option: QStyleOptionViewItem,
        index: QModelIndex,
    ) -> bool:  # noqa: N802
        if event is not None and event.type() == QEvent.Type.ToolTip and index.isValid():
            item = index.data(Qt.ItemDataRole.UserRole)
            if isinstance(item, ImageItem):
                QToolTip.showText(event.globalPos(), self.tooltip_for(item), view)
                return True
        return super().helpEvent(event, view, option, index)


class GridListView(QListView):
    """Icon-mode ``QListView`` with grid selection/hover/key handling."""

    selection_changed = Signal()
    hover_index_changed = Signal(int)
    #: Signed number of zoom notches requested by a wheel event.
    zoom_requested = Signal(int)
    viewport_resized = Signal()
    model_changed = Signal(object)
    #: Emitted when the drag source uid set or drop target changes.
    drag_state_changed = Signal()
    #: Emitted by the grid context menu / Delete key (FR-28, T-GUI-12).
    remove_selected_requested = Signal()
    clear_list_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._hovered_row = -1
        self._wheel_remainder = 0
        self._pressed_index = QModelIndex()
        self._drag_source_uids: set[str] = set()
        self._drop_target: DropTarget | None = None
        self._last_context_menu: QMenu | None = None
        self._right_press_global: QPoint | None = None
        self._suppressed_context: tuple[int, int, float] | None = None
        self.setObjectName("gridList")
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setMovement(QListView.Movement.Static)
        # ``setMovement(Static)`` resets Qt's drag state, so the InternalMove
        # configuration must be applied afterwards (FR-26 / ADR-30).
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        # ``setMovement(Static)`` also clears the viewport's accept-drops flag;
        # since the view's own flag is already set, later setAcceptDrops calls
        # are a no-op and the viewport would never register a native drop
        # target (breaking real mouse drags on Windows while synthetic tests
        # still pass). Re-enable it explicitly on the viewport.
        self.viewport().setAcceptDrops(True)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        # The Delegate paints the UI-Spec §4.8 insertion line itself; Qt's
        # default drop indicator is disabled to avoid double drawing.
        self.setDropIndicatorShown(False)
        self.setUniformItemSizes(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setViewportMargins(
            theme.GRID_PADDING,
            theme.GRID_PADDING,
            theme.GRID_PADDING,
            theme.GRID_PADDING,
        )
        radius = theme.SCROLLBAR_WIDTH // 2
        self.setStyleSheet(
            "QListView#gridList {"
            " background-color: transparent;"
            " border: none;"
            " outline: none;"
            " }"
            "QListView#gridList QScrollBar:vertical {"
            " background: transparent;"
            f" width: {theme.SCROLLBAR_WIDTH}px;"
            " margin: 0px;"
            " }"
            "QListView#gridList QScrollBar::handle:vertical {"
            f" background-color: {theme.SCROLLBAR};"
            f" border-radius: {radius}px;"
            f" min-height: {theme.SPACE_6}px;"
            " }"
            "QListView#gridList QScrollBar::add-line:vertical,"
            " QListView#gridList QScrollBar::sub-line:vertical {"
            " height: 0px;"
            " }"
            "QListView#gridList QScrollBar::add-page:vertical,"
            " QListView#gridList QScrollBar::sub-page:vertical {"
            " background: transparent;"
            " }"
        )

    def setModel(self, model) -> None:  # noqa: N802
        self._clear_drag_state()
        self._pressed_index = QModelIndex()
        previous = self.selectionModel()
        super().setModel(model)
        current = self.selectionModel()
        if previous is not None and previous is not current:
            try:
                previous.selectionChanged.disconnect(self._emit_selection_changed)
            except (RuntimeError, TypeError):
                pass
        if current is not None:
            current.selectionChanged.connect(self._emit_selection_changed)
        self._emit_selection_changed()
        self.model_changed.emit(model)

    def _emit_selection_changed(self, *args: Any) -> None:
        self.selection_changed.emit()

    @property
    def hovered_row(self) -> int:
        return self._hovered_row

    def select_all(self) -> None:
        if self.model() is not None and self.model().rowCount() > 0:
            self.selectAll()

    def clear_selection(self) -> None:
        selection = self.selectionModel()
        if selection is not None:
            selection.clearSelection()
            selection.clearCurrentIndex()

    # --- context menu / Delete (FR-28, ARCHITECTURE §11.9; T-GUI-12) -------

    @property
    def last_context_menu(self) -> QMenu | None:
        """The most recently built grid context menu (kept for inspection)."""
        return self._last_context_menu

    def _selection_nonempty(self) -> bool:
        selection = self.selectionModel()
        return selection is not None and selection.hasSelection()

    def _list_nonempty(self) -> bool:
        model = self.model()
        return model is not None and model.rowCount() > 0

    def _prepare_context_selection(self, pos: QPoint) -> None:
        """Right-click an unselected cell selects only it (FR-28, §11.9)."""
        selection = self.selectionModel()
        if selection is None or self.model() is None:
            return
        index = self.indexAt(pos)
        if not index.isValid() or selection.isSelected(index):
            return
        selection.setCurrentIndex(
            index,
            QItemSelectionModel.SelectionFlag.ClearAndSelect
            | QItemSelectionModel.SelectionFlag.Rows,
        )

    def build_context_menu(self, pos: QPoint | None = None) -> QMenu:
        """Build the two-item grid context menu with live enabled states."""
        if pos is not None:
            self._prepare_context_selection(pos)
        menu = QMenu(self)
        apply_menu_style(menu, object_name="gridContextMenu")
        remove_action = QAction(
            context_menu_icon("remove"),
            strings.STRINGS["menu.context.remove_selected"],
            menu,
        )
        remove_action.setObjectName("contextRemoveSelected")
        remove_action.setShortcut(QKeySequence(Qt.Key.Key_Delete))
        remove_action.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
        remove_action.setShortcutVisibleInContextMenu(True)
        remove_action.setEnabled(self._selection_nonempty())
        remove_action.triggered.connect(lambda *_args: self.remove_selected_requested.emit())
        menu.addAction(remove_action)
        menu.addSeparator()
        clear_action = QAction(
            context_menu_icon("clear"),
            strings.STRINGS["menu.context.clear_list"],
            menu,
        )
        clear_action.setObjectName("contextClearList")
        clear_action.setEnabled(self._list_nonempty())
        clear_action.triggered.connect(lambda *_args: self.clear_list_requested.emit())
        menu.addAction(clear_action)
        previous = self._last_context_menu
        self._last_context_menu = menu
        if previous is not None and previous is not menu:
            previous.deleteLater()
        return menu

    def show_context_menu(self, global_pos: QPoint) -> None:
        """Execute the grid context menu at *global_pos* (modal popup)."""
        menu = self.build_context_menu()
        menu.exec(global_pos)

    def _consume_suppressed_context(self, global_pos: QPoint) -> bool:
        suppressed = self._suppressed_context
        self._suppressed_context = None
        if suppressed is None:
            return False
        same_pos = (global_pos.x(), global_pos.y()) == suppressed[:2]
        return same_pos and (time.monotonic() - suppressed[2]) < 0.75

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        self._right_press_global = None
        global_pos = event.globalPos()
        if self._consume_suppressed_context(global_pos):
            event.accept()
            return
        self._prepare_context_selection(event.pos())
        self.show_context_menu(global_pos)
        event.accept()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.matches(QKeySequence.StandardKey.SelectAll):
            self.select_all()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Delete:
            if (
                self.hasFocus()
                and QApplication.activeModalWidget() is None
                and self._selection_nonempty()
            ):
                self.remove_selected_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.RightButton and self.selectionModel() is not None:
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            self._prepare_context_selection(event.position().toPoint())
            self._right_press_global = event.globalPosition().toPoint()
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton and self.selectionModel() is not None:
            self._right_press_global = None
            index = self.indexAt(event.position().toPoint())
            if not index.isValid():
                self._pressed_index = QModelIndex()
                self.clear_selection()
                self.viewport().update()
                event.accept()
                return
            self._pressed_index = index
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.RightButton and self._right_press_global is not None:
            global_pos = event.globalPosition().toPoint()
            self._right_press_global = None
            self._suppressed_context = (global_pos.x(), global_pos.y(), time.monotonic())
            self.show_context_menu(global_pos)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        index = self.indexAt(event.position().toPoint())
        row = index.row() if index.isValid() else -1
        if row != self._hovered_row:
            self._hovered_row = row
            self.hover_index_changed.emit(row)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        if self._hovered_row != -1:
            self._hovered_row = -1
            self.hover_index_changed.emit(-1)
        super().leaveEvent(event)

    def event(self, event) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.Wheel:
            self.handle_wheel_event(event)
            return True
        return super().event(event)

    def wheelEvent(self, event) -> None:  # noqa: N802
        """Use the wheel exclusively for whole-grid zoom (FR-25/ADR-29).

        The event is always accepted and never forwarded to the default
        scrolling implementation; vertical scrolling stays on the scrollbar.
        Fractional notches (``angleDelta`` units below 120, or ``pixelDelta``
        for high-precision wheels) are accumulated until a full notch is
        reached.  Multiple notches in one event are reported as one signal so
        the owning ``GridView`` performs a single re-layout.
        """
        self.handle_wheel_event(event)

    def handle_wheel_event(self, event) -> None:
        """Accumulate one wheel event and emit signed zoom notches."""
        delta = int(event.angleDelta().y())
        if delta == 0:
            delta = int(event.pixelDelta().y())
        if delta:
            self._wheel_remainder += delta
            steps = abs(self._wheel_remainder) // WHEEL_DELTA_STEP
            if self._wheel_remainder < 0:
                steps = -steps
            if steps:
                self._wheel_remainder -= steps * WHEEL_DELTA_STEP
                self.zoom_requested.emit(steps)
        event.accept()

    # --- internal drag reorder (FR-26 / ADR-30 / UI-Spec §4.8) ------------

    @property
    def pressed_index(self) -> QModelIndex:
        return self._pressed_index

    @property
    def drag_source_uids(self) -> set[str]:
        return set(self._drag_source_uids)

    @property
    def drop_target(self) -> DropTarget | None:
        return self._drop_target

    @property
    def is_dragging(self) -> bool:
        return bool(self._drag_source_uids)

    def _apply_delegate_drag_state(self) -> None:
        delegate = self.itemDelegate()
        if hasattr(delegate, "set_drag_source_uids"):
            delegate.set_drag_source_uids(self._drag_source_uids)
        if hasattr(delegate, "clear_drop_indicator"):
            if self._drop_target is None:
                delegate.clear_drop_indicator()
            else:
                delegate.set_drop_indicator(
                    self._drop_target.indicator_row, self._drop_target.below
                )

    def _set_drag_source_uids(self, uids: Iterable[str]) -> None:
        value = {str(uid) for uid in uids}
        if value != self._drag_source_uids:
            self._drag_source_uids = value
            self._apply_delegate_drag_state()
            self.drag_state_changed.emit()
            self.viewport().update()

    def _set_drop_target(self, target: DropTarget | None) -> None:
        if target != self._drop_target:
            self._drop_target = target
            self._apply_delegate_drag_state()
            self.drag_state_changed.emit()
            self.viewport().update()

    def _clear_drop_target(self) -> None:
        self._set_drop_target(None)

    def _clear_drag_state(self) -> None:
        if self._drag_source_uids or self._drop_target is not None:
            self._drag_source_uids = set()
            self._drop_target = None
            self._apply_delegate_drag_state()
            self.drag_state_changed.emit()
            self.viewport().update()

    def _card_rect(self, index: QModelIndex) -> QRectF:
        rect = self.visualRect(index)
        delegate = self.itemDelegate()
        cell_w = float(getattr(delegate, "cell_width", rect.width()) or rect.width())
        cell_h = float(getattr(delegate, "cell_height", rect.height()) or rect.height())
        return QRectF(
            rect.left(),
            rect.top(),
            min(float(rect.width()), cell_w),
            min(float(rect.height()), cell_h),
        )

    def drop_target_at(self, pos: QPoint | QPointF) -> DropTarget | None:
        """Resolve the insertion target for a viewport point (or ``None``).

        Hovering a cell's upper half inserts before it, the lower half inserts
        after it; blank space inside the viewport appends at the list end.
        Positions outside the viewport (or an empty model) are illegal.
        """
        model = self.model()
        if model is None or model.rowCount() <= 0:
            return None
        point = pos.toPoint() if isinstance(pos, QPointF) else QPoint(pos)
        if not self.viewport().rect().contains(point):
            return None
        count = model.rowCount()
        index = self.indexAt(point)
        if not index.isValid() or not 0 <= index.row() < count:
            return DropTarget(insert_row=count, indicator_row=count - 1, below=True)
        row = index.row()
        card = self._card_rect(index)
        below = float(point.y()) >= card.center().y()
        if below:
            return DropTarget(insert_row=row + 1, indicator_row=row, below=True)
        return DropTarget(insert_row=row, indicator_row=row, below=False)

    def _drag_mime(self, event) -> Any:
        mime = event.mimeData()
        model = self.model()
        if mime is None or model is None:
            return None
        if not mime.hasFormat(ITEM_UIDS_MIME):
            return None
        if not hasattr(model, "canDropMimeData"):
            return None
        if not model.canDropMimeData(mime, Qt.DropAction.MoveAction, 0, 0, QModelIndex()):
            return None
        return mime

    def _event_point(self, event) -> QPoint:
        return event.position().toPoint()

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        mime = self._drag_mime(event)
        if mime is None:
            self._clear_drag_state()
            event.ignore()
            return
        self._set_drag_source_uids(ImageListModel.decode_uids(mime))
        self._set_drop_target(self.drop_target_at(self._event_point(event)))
        event.setDropAction(Qt.DropAction.MoveAction)
        event.accept()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        mime = self._drag_mime(event)
        if mime is None:
            self._clear_drag_state()
            event.ignore()
            return
        if not self._drag_source_uids:
            self._set_drag_source_uids(ImageListModel.decode_uids(mime))
        self._set_drop_target(self.drop_target_at(self._event_point(event)))
        event.setDropAction(Qt.DropAction.MoveAction)
        event.accept()

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self._clear_drag_state()
        event.accept()

    def dropEvent(self, event) -> None:  # noqa: N802
        try:
            mime = self._drag_mime(event)
            model = self.model()
            target = self.drop_target_at(self._event_point(event)) if mime is not None else None
            if mime is None or model is None or target is None:
                event.ignore()
                return
            if not model.canDropMimeData(
                mime, Qt.DropAction.MoveAction, target.insert_row, 0, QModelIndex()
            ):
                event.ignore()
                return
            if not model.dropMimeData(
                mime, Qt.DropAction.MoveAction, target.insert_row, 0, QModelIndex()
            ):
                event.ignore()
                return
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
        finally:
            self._clear_drag_state()

    def startDrag(self, supportedActions) -> None:  # noqa: N802
        """Drag only the pressed item, even when other rows are selected."""
        model = self.model()
        if model is None or not hasattr(model, "mimeData"):
            return
        index = self._pressed_index
        if not index.isValid() or index.model() is not model:
            index = self.currentIndex()
        if not index.isValid() or index.model() is not model:
            return
        item = model.data(index, Qt.ItemDataRole.UserRole)
        uid = getattr(item, "uid", None)
        if uid is None:
            return
        mime = model.mimeData([index])
        if mime is None or not mime.hasFormat(ITEM_UIDS_MIME):
            return
        self._set_drag_source_uids({str(uid)})
        drag = QDrag(self)
        drag.setMimeData(mime)
        try:
            self._exec_drag(drag)
        finally:
            self._clear_drag_state()
            self.viewport().update()

    def _exec_drag(self, drag: QDrag) -> Any:
        return drag.exec(Qt.DropAction.MoveAction)

    def viewportEvent(self, event) -> bool:  # noqa: N802
        handled = super().viewportEvent(event)
        if event.type() == QEvent.Type.Resize:
            self.viewport_resized.emit()
        return handled


class GridView(QWidget):
    """Grid canvas: empty state + responsive thumbnail ``QListView``."""

    selection_changed = Signal()
    #: Emitted with the new logical cell width whenever zoom changes it.
    zoom_changed = Signal(int)
    #: Context-menu / Delete intents bubbled up to ``MainWindow`` (FR-28).
    remove_selected_requested = Signal()
    clear_list_requested = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        model: ImageListModel | None = None,
        thumbnails: ThumbnailManager | None = None,
        manager: ThumbnailManager | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("gridView")
        self.setStyleSheet(f"#gridView {{ background-color: {theme.CANVAS}; }}")
        self._cell_w = theme.CELL_DEFAULT
        self._items_count = 0
        self._columns = 1
        self._syncing_layout = False
        self._suppress_model_changed = False
        self._bound_model: ImageListModel | None = None
        self._manager = thumbnails or manager or ThumbnailManager(self)
        self._blank_right_press_global: QPoint | None = None
        self._blank_suppressed_context: tuple[int, int, float] | None = None
        self._empty_context_widgets: tuple[QWidget, ...] = ()

        self.delegate = ThumbnailDelegate(self._manager, self)
        self.thumbnail_delegate = self.delegate
        self.view = GridListView(self)
        self.list_view = self.view
        self.view.setItemDelegate(self.delegate)
        self.view.hide()
        self.view.selection_changed.connect(self._on_selection_changed)
        self.view.hover_index_changed.connect(self._on_hover_changed)
        self.view.viewport_resized.connect(self._on_viewport_resized)
        self.view.model_changed.connect(self._on_view_model_changed)
        self.view.zoom_requested.connect(self._on_zoom_requested)
        self.view.drag_state_changed.connect(self._on_drag_state_changed)
        self.view.remove_selected_requested.connect(self._on_view_remove_requested)
        self.view.clear_list_requested.connect(self._on_view_clear_requested)
        self.setFocusProxy(self.view)
        self._connect_manager(self._manager)

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(
            theme.GRID_PADDING,
            theme.GRID_PADDING,
            theme.GRID_PADDING,
            theme.GRID_PADDING,
        )
        self._layout.setSpacing(theme.CELL_GAP)

        self.empty_state = QWidget(self)
        self.empty_state.setObjectName("gridEmptyState")
        empty_layout = QVBoxLayout(self.empty_state)
        empty_layout.setContentsMargins(0, 0, 0, 0)
        empty_layout.setSpacing(theme.EMPTY_STATE_SPACING)
        empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.empty_icon_label = QLabel(self.empty_state)
        self.empty_icon_label.setObjectName("gridEmptyIcon")
        self.empty_icon_label.setPixmap(icons.empty_state_pixmap())
        self.empty_icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(self.empty_icon_label, 0, Qt.AlignmentFlag.AlignCenter)

        self.empty_title_label = QLabel(strings.STRINGS["grid.empty.title"], self.empty_state)
        self.empty_title_label.setObjectName("gridEmptyTitle")
        self.empty_title_label.setFont(_font(theme.FONT_LARGE_SIZE, theme.FONT_LARGE_WEIGHT))
        self.empty_title_label.setStyleSheet(f"color: {theme.LABEL};")
        self.empty_title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(self.empty_title_label, 0, Qt.AlignmentFlag.AlignCenter)

        self.empty_hint_label = QLabel(strings.STRINGS["grid.empty.hint"], self.empty_state)
        self.empty_hint_label.setObjectName("gridEmptyHint")
        self.empty_hint_label.setFont(_font(theme.FONT_BODY_SIZE, theme.FONT_BODY_WEIGHT))
        self.empty_hint_label.setStyleSheet(f"color: {theme.LABEL_2};")
        self.empty_hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(self.empty_hint_label, 0, Qt.AlignmentFlag.AlignCenter)
        self._empty_context_widgets = (
            self.empty_state,
            self.empty_icon_label,
            self.empty_title_label,
            self.empty_hint_label,
        )
        for widget in self._empty_context_widgets:
            widget.installEventFilter(self)

        self._layout.addStretch(1)
        self._layout.addWidget(self.empty_state, 0, Qt.AlignmentFlag.AlignCenter)
        self._layout.addStretch(1)

        self._update_view_geometry()
        self._update_layout()
        self.empty_state.raise_()
        if model is not None:
            self.set_model(model)

    # --- manager / model wiring -------------------------------------------

    def _connect_manager(self, manager: ThumbnailManager | None) -> None:
        if manager is None:
            return
        manager.thumbnail_changed.connect(self._on_thumbnail_changed)
        render_changed = getattr(manager, "render_status_changed", None)
        if render_changed is not None:
            render_changed.connect(self._on_render_status_changed)

    def _disconnect_manager(self, manager: ThumbnailManager | None) -> None:
        if manager is None:
            return
        try:
            manager.thumbnail_changed.disconnect(self._on_thumbnail_changed)
        except (RuntimeError, TypeError):
            pass
        render_changed = getattr(manager, "render_status_changed", None)
        if render_changed is not None:
            try:
                render_changed.disconnect(self._on_render_status_changed)
            except (RuntimeError, TypeError):
                pass

    @property
    def manager(self) -> ThumbnailManager:
        return self._manager

    @property
    def thumbnail_manager(self) -> ThumbnailManager:
        return self._manager

    @property
    def thumbnails(self) -> ThumbnailManager:
        return self._manager

    def set_manager(self, manager: ThumbnailManager) -> None:
        if manager is self._manager:
            return
        self._disconnect_manager(self._manager)
        self._manager = manager
        self._connect_manager(manager)
        self.delegate.set_manager(manager)
        self.refresh_thumbnails()

    set_thumbnails = set_manager
    set_thumbnail_manager = set_manager

    def _detach_model(self) -> None:
        if self._bound_model is not None:
            connections = [
                (self._bound_model.rowsInserted, self._on_rows_inserted),
                (self._bound_model.rowsRemoved, self._on_rows_removed),
                (self._bound_model.modelReset, self._on_model_reset),
                (self._bound_model.dataChanged, self._on_data_changed),
            ]
            order_changed = getattr(self._bound_model, "orderChanged", None)
            if order_changed is not None:
                connections.append((order_changed, self._on_order_changed))
            for signal, slot in connections:
                try:
                    signal.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass

    def _attach_model(self, model: ImageListModel | None) -> None:
        self._detach_model()
        self._bound_model = model
        if model is not None:
            model.rowsInserted.connect(self._on_rows_inserted)
            model.rowsRemoved.connect(self._on_rows_removed)
            model.modelReset.connect(self._on_model_reset)
            model.dataChanged.connect(self._on_data_changed)
            model.orderChanged.connect(self._on_order_changed)
        self._sync_from_model()

    def set_model(self, model: ImageListModel | None) -> None:
        if self.view.model() is not model:
            self._suppress_model_changed = True
            try:
                self.view.setModel(model)
            finally:
                self._suppress_model_changed = False
        self._attach_model(model)

    bind_model = set_model
    setModel = set_model  # noqa: N815

    def _on_view_model_changed(self, model: ImageListModel | None) -> None:
        if self._suppress_model_changed or model is self._bound_model:
            return
        self._attach_model(model)

    @property
    def model(self) -> ImageListModel | None:
        return self._bound_model

    def _sync_from_model(self) -> None:
        model = self._bound_model
        count = model.rowCount() if model is not None else 0
        self.set_items_count(count)

    def _on_rows_inserted(self, parent: QModelIndex, first: int, last: int) -> None:
        model = self._bound_model
        if model is None:
            return
        self.set_items_count(model.rowCount())
        items = model.items()
        for row in range(max(0, first), min(last, len(items) - 1) + 1):
            self._request_item(items[row])
        self._update_layout()

    def _on_rows_removed(self, parent: QModelIndex, first: int, last: int) -> None:
        model = self._bound_model
        if model is None:
            return
        self.set_items_count(model.rowCount())
        self._update_layout()

    def _on_model_reset(self) -> None:
        self._sync_from_model()
        self.refresh_thumbnails()
        self._update_layout()

    def _on_data_changed(
        self, top_left: QModelIndex, bottom_right: QModelIndex, roles=None
    ) -> None:
        model = self._bound_model
        if model is None:
            return
        items = model.items()
        if top_left.isValid() and bottom_right.isValid():
            start = max(0, top_left.row())
            end = min(bottom_right.row(), len(items) - 1)
            for row in range(start, end + 1):
                self._request_item(items[row])
        self.view.viewport().update()

    def _on_thumbnail_changed(self, uid: str, state_rev: int = 0) -> None:
        model = self._bound_model
        if model is None:
            return
        row = model.row_for_uid(uid)
        if row is None:
            return
        index = model.index(row, 0)
        self.view.update(index)
        self.view.viewport().update()

    def _on_render_status_changed(self, uid: str, state_rev: int = 0, *_args: object) -> None:
        """Repaint the PDF page cell on ``pending``/``loading``/``ready``/``failed``."""
        self._on_thumbnail_changed(uid, state_rev)

    def _on_selection_changed(self) -> None:
        self.selection_changed.emit()

    def _on_view_remove_requested(self) -> None:
        self.remove_selected_requested.emit()

    def _on_view_clear_requested(self) -> None:
        self.clear_list_requested.emit()

    def build_context_menu(self, pos: QPoint | None = None) -> QMenu:
        """Build the grid context menu (delegates to the inner list view)."""
        return self.view.build_context_menu(pos)

    @property
    def last_context_menu(self) -> QMenu | None:
        return self.view.last_context_menu

    def _consume_blank_suppressed_context(self, global_pos: QPoint) -> bool:
        suppressed = self._blank_suppressed_context
        self._blank_suppressed_context = None
        if suppressed is None:
            return False
        same_pos = (global_pos.x(), global_pos.y()) == suppressed[:2]
        return same_pos and (time.monotonic() - suppressed[2]) < 0.75

    def _show_blank_context_menu(self, global_pos: QPoint) -> None:
        self.view.show_context_menu(global_pos)

    def _open_blank_context_menu_on_release(self, global_pos: QPoint) -> None:
        self._blank_right_press_global = None
        self._blank_suppressed_context = (global_pos.x(), global_pos.y(), time.monotonic())
        self._show_blank_context_menu(global_pos)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched in self._empty_context_widgets:
            event_type = event.type()
            if (
                event_type == QEvent.Type.MouseButtonPress
                and event.button() == Qt.MouseButton.RightButton
            ):
                self.setFocus(Qt.FocusReason.MouseFocusReason)
                self._blank_right_press_global = event.globalPosition().toPoint()
                event.accept()
                return True
            if (
                event_type == QEvent.Type.MouseButtonRelease
                and event.button() == Qt.MouseButton.RightButton
                and self._blank_right_press_global is not None
            ):
                self._open_blank_context_menu_on_release(event.globalPosition().toPoint())
                event.accept()
                return True
            if event_type == QEvent.Type.ContextMenu:
                self._blank_right_press_global = None
                global_pos = event.globalPos()
                if not self._consume_blank_suppressed_context(global_pos):
                    self._show_blank_context_menu(global_pos)
                event.accept()
                return True
        return super().eventFilter(watched, event)

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        self._blank_right_press_global = None
        global_pos = event.globalPos()
        if not self._consume_blank_suppressed_context(global_pos):
            self._show_blank_context_menu(global_pos)
        event.accept()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.RightButton:
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            self._blank_right_press_global = event.globalPosition().toPoint()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if (
            event.button() == Qt.MouseButton.RightButton
            and self._blank_right_press_global is not None
        ):
            self._open_blank_context_menu_on_release(event.globalPosition().toPoint())
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _on_hover_changed(self, row: int) -> None:
        self.delegate.set_hovered_row(row)
        self.view.viewport().update()

    def _on_drag_state_changed(self) -> None:
        """Mirror the view's drag state into the Delegate (no model touch)."""
        self.delegate.set_drag_source_uids(self.view.drag_source_uids)
        target = self.view.drop_target
        if target is None:
            self.delegate.clear_drop_indicator()
        else:
            self.delegate.set_drop_indicator(target.indicator_row, target.below)
        self.view.viewport().update()

    def _on_order_changed(self) -> None:
        """Repaint after an in-memory reorder (no thumbnail re-request)."""
        self.view.viewport().update()

    def _on_viewport_resized(self) -> None:
        if self._syncing_layout:
            return
        if self._compute_columns() != self._columns:
            self._update_layout()

    # --- responsive layout ------------------------------------------------

    @property
    def cell_width(self) -> int:
        """Current thumbnail cell width in logical pixels."""
        return self._cell_w

    @property
    def cell_height(self) -> int:
        return self._cell_w + theme.CELL_TEXT_BAND

    @property
    def grid_size(self) -> QSize:
        return QSize(
            self._cell_w + theme.CELL_GAP,
            self.cell_height + theme.CELL_GAP,
        )

    def _compute_columns(self, width: int | None = None) -> int:
        viewport_width = self.view.width() if width is None else int(width)
        if viewport_width <= 0:
            viewport_width = max(0, self.width())
        available = viewport_width - 2 * theme.GRID_PADDING
        cell = self._cell_w + theme.CELL_GAP
        return max(1, available // cell)

    @property
    def columns(self) -> int:
        self._columns = self._compute_columns()
        return self._columns

    def column_count(self) -> int:
        return self.columns

    @property
    def viewport_width(self) -> int:
        width = self.view.width()
        return width if width > 0 else self.width()

    def _update_view_geometry(self) -> None:
        if self.view.geometry() != self.rect():
            self.view.setGeometry(self.rect())

    def _update_layout(self, force: bool = False) -> None:
        if self._syncing_layout:
            return
        self._syncing_layout = True
        try:
            self._update_view_geometry()
            columns = self._compute_columns()
            cell_h = self.cell_height
            dpr = float(self.devicePixelRatioF())
            self.delegate.set_cell_size(self._cell_w, cell_h)
            self.delegate.set_dpr(dpr)
            self._columns = columns
            grid = QSize(self._cell_w + theme.CELL_GAP, cell_h + theme.CELL_GAP)
            if force or self.view.gridSize() != grid:
                self.view.setGridSize(grid)
            self.view.doItemsLayout()
            self.view.viewport().update()
        finally:
            self._syncing_layout = False

    def set_cell_width(self, width: int) -> None:
        clamped = max(theme.CELL_MIN, min(theme.CELL_MAX, int(width)))
        if clamped == self._cell_w:
            return
        self._cell_w = clamped
        self.view.setUpdatesEnabled(False)
        try:
            self._update_layout()
        finally:
            self.view.setUpdatesEnabled(True)
        self.view.viewport().update()
        self.zoom_changed.emit(clamped)

    def _on_zoom_requested(self, steps: int) -> None:
        self.zoom_by_steps(steps)

    def zoom_by_steps(self, steps: int) -> int:
        """Apply signed wheel *steps* and return the resulting cell width.

        Each notch multiplies by :data:`ZOOM_FACTOR` (rounded) or divides by
        it, clamped to ``theme.CELL_MIN..theme.CELL_MAX``.  Multi-notch events
        are evaluated sequentially and trigger one layout update.
        """
        steps = int(steps)
        width = self._cell_w
        if steps > 0:
            for _ in range(steps):
                width = round(width * ZOOM_FACTOR)
                width = max(theme.CELL_MIN, min(theme.CELL_MAX, width))
        elif steps < 0:
            for _ in range(-steps):
                width = round(width / ZOOM_FACTOR)
                width = max(theme.CELL_MIN, min(theme.CELL_MAX, width))
        if width != self._cell_w:
            self.set_cell_width(width)
        return self._cell_w

    def zoom_in(self) -> int:
        return self.zoom_by_steps(1)

    def zoom_out(self) -> int:
        return self.zoom_by_steps(-1)

    def wheelEvent(self, event) -> None:  # noqa: N802
        """Route wheels over the empty-state / margins to the same zoom."""
        self.view.handle_wheel_event(event)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_view_geometry()
        self._update_layout()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._update_view_geometry()
        self._update_layout()

    def set_items_count(self, count: int) -> None:
        """Update the session row count and toggle the empty state."""
        self._items_count = max(0, int(count))
        empty = self._items_count == 0
        self.empty_state.setVisible(empty)
        if empty:
            self.view.hide()
            self.empty_state.raise_()
        else:
            self._update_view_geometry()
            self.view.show()
            self.view.raise_()
        self._layout.invalidate()

    def item_count(self) -> int:
        """Return the row count last applied through :meth:`set_items_count`."""
        return self._items_count

    # --- selection / target semantics (§10.7) -----------------------------

    @property
    def selection_model(self) -> QItemSelectionModel | None:
        return self.view.selectionModel()

    def selected_rows(self) -> list[int]:
        selection = self.view.selectionModel()
        if selection is None:
            return []
        return sorted({index.row() for index in selection.selectedIndexes()})

    def selected_items(self) -> list[ImageItem]:
        model = self._bound_model
        if model is None:
            return []
        items = model.items()
        return [items[row] for row in self.selected_rows() if 0 <= row < len(items)]

    def selected_uids(self) -> list[str]:
        return [item.uid for item in self.selected_items()]

    def selected_count(self) -> int:
        return len(self.selected_rows())

    def target_uids(self) -> list[str]:
        """Selected uids in model order; all uids when nothing is selected."""
        model = self._bound_model
        if model is None or model.rowCount() <= 0:
            return []
        selected = self.selected_uids()
        if selected:
            return selected
        return [item.uid for item in model.items()]

    def select_all(self) -> None:
        self.view.select_all()

    def clear_selection(self) -> None:
        self.view.clear_selection()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.matches(QKeySequence.StandardKey.SelectAll):
            self.select_all()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Delete:
            if (
                (self.hasFocus() or self.view.hasFocus())
                and QApplication.activeModalWidget() is None
                and self.selected_count() > 0
            ):
                self.remove_selected_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    # --- transient running display state ----------------------------------

    @property
    def running_uids(self) -> set[str]:
        return self.delegate.running_uids

    def set_running_uids(self, uids: Iterable[str]) -> None:
        self.delegate.set_running_uids(uids)
        self.view.viewport().update()

    def set_running(self, uid: str, running: bool = True) -> None:
        self.delegate.set_running(uid, running)
        self.view.viewport().update()

    def clear_running(self) -> None:
        self.delegate.clear_running()
        self.view.viewport().update()

    # --- thumbnail requests ------------------------------------------------

    def _request_item(self, item: ImageItem | None, *, force: bool = False) -> None:
        if item is None or self._manager is None:
            return
        try:
            dpr = float(self.view.devicePixelRatioF())
            self._manager.request(item, dpr=dpr, force=force)
        except Exception:
            # Thumbnail generation must never break list interaction.
            pass

    def refresh_thumbnails(self, *, force: bool = False) -> None:
        model = self._bound_model
        if model is None:
            return
        for item in model.items():
            self._request_item(item, force=force)

    def refresh_item(self, uid: str, *, force: bool = False) -> None:
        model = self._bound_model
        if model is None:
            return
        self._request_item(model.item_for_uid(uid), force=force)
