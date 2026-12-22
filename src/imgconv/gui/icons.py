"""Project-original line icons and application-icon loading for the GUI.

The five toolbar big buttons use a 28×28 system-blue gradient rounded block
(radius 8px) with a white 1.7px round-capped line glyph.  Glyphs are drawn
with ``QPainter`` paths; no third-party icon pack, icon font or
``PySide6.QtSvg`` is used.  :func:`load_app_icon` and :func:`about_pixmap`
load the PNG icon family from ``resources/png`` (UI-Spec v1.2 §5.1; T-GUI-13).
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)

from imgconv.gui import theme

__all__ = [
    "about_pixmap",
    "big_button_icon",
    "draw_line_icon",
    "empty_state_pixmap",
    "load_app_icon",
    "resources_dir",
]

_LOGGER = logging.getLogger(__name__)
_APP_ICON_FILES = (
    "icon_16x16.png",
    "icon_32x32.png",
    "icon_48x48.png",
    "icon_64x64.png",
    "icon_128x128.png",
    "icon_256x256.png",
)
_ABOUT_ICON_SOURCE = "icon_256x256.png"
_resource_warning_emitted = False


def _qcolor(token: str) -> QColor:
    red, green, blue, alpha = theme.parse_color(token)
    return QColor(red, green, blue, alpha)


def _pen(color: QColor, width: float) -> QPen:
    pen = QPen(color)
    pen.setWidthF(width)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    return pen


def _draw_glyph(painter: QPainter, name: str, color: QColor, stroke: float) -> None:
    """Draw a 16×16-unit line glyph in the current painter transform."""
    painter.setPen(_pen(color, stroke))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    path = QPainterPath()
    if name == "import":
        path.moveTo(3.0, 9.0)
        path.lineTo(3.0, 13.0)
        path.lineTo(13.0, 13.0)
        path.lineTo(13.0, 9.0)
        path.moveTo(8.0, 2.5)
        path.lineTo(8.0, 10.0)
        path.moveTo(5.0, 7.0)
        path.lineTo(8.0, 10.0)
        path.lineTo(11.0, 7.0)
        painter.drawPath(path)
    elif name == "convert":
        path.moveTo(2.5, 5.5)
        path.lineTo(13.5, 5.5)
        path.moveTo(11.0, 3.0)
        path.lineTo(13.5, 5.5)
        path.lineTo(11.0, 8.0)
        path.moveTo(13.5, 10.5)
        path.lineTo(2.5, 10.5)
        path.moveTo(5.0, 8.0)
        path.lineTo(2.5, 10.5)
        path.lineTo(5.0, 13.0)
        painter.drawPath(path)
    elif name == "ocr_pdf":
        path.moveTo(4.0, 2.0)
        path.lineTo(9.0, 2.0)
        path.lineTo(12.0, 5.0)
        path.lineTo(12.0, 14.0)
        path.lineTo(4.0, 14.0)
        path.closeSubpath()
        path.moveTo(9.0, 2.0)
        path.lineTo(9.0, 5.0)
        path.lineTo(12.0, 5.0)
        path.moveTo(6.0, 8.0)
        path.lineTo(10.0, 8.0)
        path.moveTo(6.0, 11.0)
        path.lineTo(10.0, 11.0)
        painter.drawPath(path)
    elif name == "process":
        path.moveTo(2.5, 4.0)
        path.lineTo(13.5, 4.0)
        path.moveTo(2.5, 8.0)
        path.lineTo(13.5, 8.0)
        path.moveTo(2.5, 12.0)
        path.lineTo(13.5, 12.0)
        painter.drawPath(path)
        painter.setBrush(QBrush(color))
        for cx, cy in ((5.5, 4.0), (10.5, 8.0), (7.0, 12.0)):
            painter.drawEllipse(QPointF(cx, cy), 1.4, 1.4)
        painter.setBrush(Qt.BrushStyle.NoBrush)
    elif name == "restore":
        painter.drawArc(QRectF(3.0, 3.0, 10.0, 10.0), 55 * 16, 280 * 16)
        path.moveTo(8.0, 3.0)
        path.lineTo(10.9, 3.9)
        path.lineTo(10.0, 6.8)
        painter.drawPath(path)
    else:
        raise ValueError(f"unknown icon glyph: {name!r}")


_GLYPH_NAMES = frozenset(("import", "convert", "ocr_pdf", "process", "restore"))


def _check_glyph(name: str) -> None:
    if name not in _GLYPH_NAMES:
        raise ValueError(f"unknown icon glyph: {name!r}")


def draw_line_icon(
    painter: QPainter,
    name: str,
    rect: QRectF,
    color: str,
    stroke: float = theme.ICON_STROKE,
) -> None:
    """Draw glyph *name* inside *rect* using the theme colour token *color*."""
    _check_glyph(name)
    scale = min(rect.width(), rect.height()) / 20.0
    offset_x = rect.x() + (rect.width() - 16.0 * scale) / 2.0
    offset_y = rect.y() + (rect.height() - 16.0 * scale) / 2.0
    painter.save()
    painter.translate(offset_x, offset_y)
    painter.scale(scale, scale)
    _draw_glyph(painter, name, _qcolor(color), stroke / scale)
    painter.restore()


def big_button_icon(name: str, size: int = theme.BIGBUTTON_ICON_SIZE) -> QIcon:
    """Return the gradient-block icon for toolbar button *name*."""
    _check_glyph(name)
    ratio = 2
    pixmap = QPixmap(size * ratio, size * ratio)
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    rect = QRectF(0.0, 0.0, float(size), float(size))
    gradient = QLinearGradient(QPointF(0.0, 0.0), QPointF(0.0, float(size)))
    gradient.setColorAt(0.0, _qcolor(theme.ACCENT_GRADIENT_START))
    gradient.setColorAt(1.0, _qcolor(theme.ACCENT_GRADIENT_END))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QBrush(gradient))
    painter.drawRoundedRect(rect, theme.BIGBUTTON_ICON_RADIUS, theme.BIGBUTTON_ICON_RADIUS)
    draw_line_icon(painter, name, rect, theme.LABEL_ON_ACCENT, theme.ICON_STROKE)
    painter.end()
    return QIcon(pixmap)


def empty_state_pixmap(size: int = theme.EMPTY_ICON_SIZE) -> QPixmap:
    """Return the soft-blue 96px document illustration for the empty grid."""
    ratio = 2
    pixmap = QPixmap(size * ratio, size * ratio)
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    backdrop = QRectF(size * 0.08, size * 0.08, size * 0.84, size * 0.84)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(_qcolor(theme.EMPTY_ICON_FILL))
    painter.drawEllipse(backdrop)
    line = _qcolor(theme.EMPTY_ICON_LINE)
    stroke = max(theme.ICON_STROKE, size / 48.0)
    left, right = size * 0.31, size * 0.69
    top, bottom, fold = size * 0.22, size * 0.78, size * 0.11
    doc = QPainterPath()
    doc.moveTo(left, top)
    doc.lineTo(right - fold, top)
    doc.lineTo(right, top + fold)
    doc.lineTo(right, bottom)
    doc.lineTo(left, bottom)
    doc.closeSubpath()
    painter.setPen(_pen(line, stroke))
    painter.setBrush(_qcolor(theme.EMPTY_ICON_PAPER))
    painter.drawPath(doc)
    fold_path = QPainterPath()
    fold_path.moveTo(right - fold, top)
    fold_path.lineTo(right - fold, top + fold)
    fold_path.lineTo(right, top + fold)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawPath(fold_path)
    text_path = QPainterPath()
    for index in range(3):
        y = top + size * (0.24 + index * 0.12)
        text_path.moveTo(left + size * 0.07, y)
        text_path.lineTo(right - size * 0.07, y)
    painter.drawPath(text_path)
    painter.end()
    return pixmap


def _has_png_dir(resources: Path) -> bool:
    try:
        return (resources / "png").is_dir()
    except OSError:
        return False


def resources_dir() -> Path | None:
    """Return the runtime ``resources/`` directory, or ``None`` when absent.

    Packaged runs look next to the executable / ``sys.argv[0]`` first
    (onedir layout ``dist/imgconv-gui/resources``); source runs search
    upwards from this module for the repository root ``resources/``.
    Every candidate must contain a ``png/`` directory.
    """
    candidates: list[Path] = []
    executable = getattr(sys, "executable", "")
    if executable:
        try:
            candidates.append(Path(executable).resolve().parent / "resources")
        except OSError:
            pass
    argv0 = sys.argv[0] if sys.argv else ""
    if argv0:
        try:
            candidates.append(Path(argv0).resolve().parent / "resources")
        except OSError:
            pass
    for candidate in candidates:
        if _has_png_dir(candidate):
            return candidate
    try:
        start = Path(__file__).resolve().parent
    except OSError:
        return None
    for base in (start, *start.parents):
        candidate = base / "resources"
        if _has_png_dir(candidate):
            return candidate
    return None


def _warn_resources_once(message: str) -> None:
    global _resource_warning_emitted
    if _resource_warning_emitted:
        return
    _resource_warning_emitted = True
    _LOGGER.warning(message)


def _load_png(path: Path) -> QPixmap:
    try:
        return QPixmap(str(path))
    except Exception:  # noqa: BLE001 - missing/broken resources must never crash startup
        return QPixmap()


def load_app_icon() -> QIcon:
    """Build the multi-size application icon from ``resources/png``.

    Returns an empty :class:`QIcon` when the resources are missing or no PNG
    can be read; a single warning is logged and startup is never blocked.
    """
    directory = resources_dir()
    if directory is None:
        _warn_resources_once("Application icon resources are missing; using an empty icon.")
        return QIcon()
    png_dir = directory / "png"
    icon = QIcon()
    added = 0
    for name in _APP_ICON_FILES:
        pixmap = _load_png(png_dir / name)
        if not pixmap.isNull():
            icon.addPixmap(pixmap)
            added += 1
    if added == 0:
        _warn_resources_once("Application icon PNG files could not be loaded; using an empty icon.")
        return QIcon()
    return icon


def about_pixmap(size: int = theme.DIALOG_ABOUT_ICON) -> QPixmap:
    """Return the 256px icon smoothly scaled to *size* logical pixels.

    Returns an empty :class:`QPixmap` when the icon resource is missing.
    """
    directory = resources_dir()
    if directory is None:
        _warn_resources_once("Application icon resources are missing; using an empty icon.")
        return QPixmap()
    source = _load_png(directory / "png" / _ABOUT_ICON_SOURCE)
    if source.isNull():
        _warn_resources_once("Application icon PNG files could not be loaded; using an empty icon.")
        return QPixmap()
    target = max(1, int(size))
    scaled = source.scaled(
        target,
        target,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    scaled.setDevicePixelRatio(1.0)
    return scaled
