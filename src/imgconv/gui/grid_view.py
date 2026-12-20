"""Grid canvas skeleton with empty state (ARCHITECTURE.md §11.5; T-GUI-01).

``GridView`` provides the canvas background, padding/gap constants and the
centred empty-state illustration/text used when the session list is empty.
The interactive ``QListView`` + delegate/zoom implementation lands in
T-GUI-03; ``set_items_count`` keeps the empty state in sync meanwhile.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from imgconv.gui import icons, strings, theme

__all__ = ["GridView"]


def _font(size: int, weight: int) -> QFont:
    font = QFont()
    font.setFamilies(list(theme.FONT_FAMILY_LIST))
    font.setPixelSize(size)
    font.setWeight(QFont.Weight(weight))
    return font


class GridView(QWidget):
    """Grid canvas skeleton: canvas colour, padding/gap constants, empty state."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("gridView")
        self.setStyleSheet(f"#gridView {{ background-color: {theme.CANVAS}; }}")
        self._cell_w = theme.CELL_DEFAULT
        self._items_count = 0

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

        self._layout.addStretch(1)
        self._layout.addWidget(self.empty_state, 0, Qt.AlignmentFlag.AlignCenter)
        self._layout.addStretch(1)

    @property
    def cell_width(self) -> int:
        """Current thumbnail cell width in logical pixels."""
        return self._cell_w

    def set_cell_width(self, width: int) -> None:
        """Clamp and store the cell width (delegate rendering lands T-GUI-03)."""
        self._cell_w = max(theme.CELL_MIN, min(theme.CELL_MAX, int(width)))

    def set_items_count(self, count: int) -> None:
        """Update the session row count and toggle the empty state."""
        self._items_count = max(0, int(count))
        self.empty_state.setVisible(self._items_count == 0)

    def item_count(self) -> int:
        """Return the row count last applied through :meth:`set_items_count`."""
        return self._items_count
