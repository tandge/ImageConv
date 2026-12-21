"""Session state models for the GUI (ARCHITECTURE.md §10.4; T-GUI-01 skeleton).

T-GUI-01 ships the data shapes and an empty ``ImageListModel`` so the shell
and menu-state logic can query ``rowCount()``.  T-GUI-02 adds the import
append API used by the background import task's main-thread result apply.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from PySide6.QtCore import QAbstractListModel, QModelIndex, QObject, Qt

from imgconv.core.converter import ConvertOptions
from imgconv.gui import strings

__all__ = [
    "ImageItem",
    "ImageListModel",
    "ItemStatus",
    "ProcessParams",
    "opts_from_params",
    "tooltip_for_item",
]


class ItemStatus(str, Enum):
    """Item processing state (ARCHITECTURE.md §10.4/§11.5)."""

    ORIGINAL = "original"
    PROCESSED = "processed"
    DEGRADED = "degraded"
    FAILED = "failed"


@dataclass
class ProcessParams:
    """The eight FR-15/23 processing switches (maps 1:1 to ConvertOptions)."""

    perspective: bool = False
    orient: str | None = None
    deskew: bool = False
    trim: bool = False
    brightness: int | str | None = None
    contrast: int | str | None = None
    grayscale: bool = False
    bw: bool = False
    dpi: int | None = None


def opts_from_params(params: ProcessParams | None) -> ConvertOptions:
    """Map GUI :class:`ProcessParams` onto core :class:`ConvertOptions` (FR-23).

    ``None`` (source view) yields default options so the thumbnail pipeline can
    call ``decode_image(path, ConvertOptions())``; the eight FR-15/23 switches
    map 1:1 to the same-named ``ConvertOptions`` fields (ARCHITECTURE §10.6).
    """
    if params is None:
        return ConvertOptions()
    return ConvertOptions(
        perspective=bool(params.perspective),
        orient=params.orient,
        deskew=bool(params.deskew),
        trim=bool(params.trim),
        brightness=params.brightness,
        contrast=params.contrast,
        grayscale=bool(params.grayscale),
        bw=bool(params.bw),
        dpi=params.dpi,
    )


def tooltip_for_item(item: ImageItem, *, running: bool = False) -> str:
    """Return the thumbnail/cell tooltip for *item* (ARCHITECTURE §11.5).

    Original/processed items expose the full filename (existing T-GUI-01/02
    contract); degraded/failed items add the status detail from ``strings``.
    The transient running state has no dedicated tooltip string yet, so the
    running badge label itself is reported (flagged to Primary Dev in the PR).
    """
    newline = chr(10)
    if running:
        return item.display_name + newline + strings.STRINGS["grid.badge.running"]
    if item.status is ItemStatus.DEGRADED:
        detail = strings.get("grid.tooltip.degraded", steps=", ".join(item.degraded_steps))
        return item.display_name + newline + detail
    if item.status is ItemStatus.FAILED:
        detail = strings.get("grid.tooltip.failed", reason=item.error or "")
        return item.display_name + newline + detail
    return item.display_name


@dataclass
class ImageItem:
    """One row of the session list (ARCHITECTURE.md §10.4)."""

    uid: str
    source_path: Path
    source_key: str
    display_name: str
    params: ProcessParams | None = None
    status: ItemStatus = ItemStatus.ORIGINAL
    degraded_steps: list[str] = field(default_factory=list)
    error: str | None = None
    state_rev: int = 0


class ImageListModel(QAbstractListModel):
    """Skeleton list model; T-GUI-03/04 fill it with session items."""

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._items: list[ImageItem] = []

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._items)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not 0 <= index.row() < len(self._items):
            return None
        item = self._items[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return item.display_name
        if role == Qt.ItemDataRole.ToolTipRole:
            return tooltip_for_item(item)
        if role == Qt.ItemDataRole.UserRole:
            return item
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid() or not 0 <= index.row() < len(self._items):
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

    def items(self) -> tuple[ImageItem, ...]:
        """Return a read-only snapshot of the current rows."""
        return tuple(self._items)

    def source_keys(self) -> set[str]:
        """Return the canonical source keys of every row currently listed."""
        return {item.source_key for item in self._items}

    def uids(self) -> list[str]:
        """Return every row uid in model order (snapshot)."""
        return [item.uid for item in self._items]

    def row_for_uid(self, uid: str) -> int | None:
        """Return the current row of *uid*, or ``None`` when not listed."""
        for row, item in enumerate(self._items):
            if item.uid == uid:
                return row
        return None

    def item_for_uid(self, uid: str) -> ImageItem | None:
        """Return the item whose uid is *uid*, or ``None``."""
        row = self.row_for_uid(uid)
        return None if row is None else self._items[row]

    def append_items(self, items: Sequence[ImageItem]) -> None:
        """Append *items* to the end in order, emitting ``rowsInserted``.

        Existing rows keep their order and state; an empty sequence is a
        no-op without any model signal.
        """
        if not items:
            return
        start = len(self._items)
        end = start + len(items) - 1
        self.beginInsertRows(QModelIndex(), start, end)
        try:
            self._items.extend(items)
        finally:
            self.endInsertRows()
