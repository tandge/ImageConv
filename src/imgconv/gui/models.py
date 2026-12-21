"""Session state models for the GUI (ARCHITECTURE.md §10.4; T-GUI-01 skeleton).

T-GUI-01 ships the data shapes and an empty ``ImageListModel`` so the shell
and menu-state logic can query ``rowCount()``.  T-GUI-02 adds the import
append API used by the background import task's main-thread result apply.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QAbstractListModel,
    QByteArray,
    QMimeData,
    QModelIndex,
    QObject,
    Qt,
    Signal,
)

from imgconv.core.converter import ConvertOptions
from imgconv.gui import strings

__all__ = [
    "ITEM_UIDS_MIME",
    "ImageItem",
    "ImageListModel",
    "ItemStatus",
    "ProcessParams",
    "opts_from_params",
    "tooltip_for_item",
]


#: Internal drag MIME carrying only the dragged item uids (ADR-30, FR-26).
ITEM_UIDS_MIME = "application/x-imgconv-item-uids"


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
    """Session item list with internal drag-reorder support (ADR-30, FR-26)."""

    #: Emitted after a drop reordered the in-memory list (``rowsMoved`` fired).
    orderChanged = Signal()  # noqa: N815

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
        if not index.isValid():
            # Root/invalid index accepts drops between cells (Qt InternalMove).
            return Qt.ItemFlag.ItemIsDropEnabled
        if index.column() != 0 or not 0 <= index.row() < len(self._items):
            return Qt.ItemFlag.NoItemFlags
        return (
            Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsDragEnabled
        )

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

    # --- drag / drop reorder contract (ADR-30, FR-26) ----------------------

    def supportedDropActions(self) -> Qt.DropAction:  # noqa: N802
        """Reorder is an in-memory move; copy/link are never supported."""
        return Qt.DropAction.MoveAction

    def supportedDragActions(self) -> Qt.DropAction:  # noqa: N802
        return Qt.DropAction.MoveAction

    def mimeTypes(self) -> list[str]:
        return [ITEM_UIDS_MIME]

    def mimeData(self, indexes: Sequence[QModelIndex]) -> QMimeData | None:  # noqa: N802
        """Serialise only the dragged uids (never image data; §11.8)."""
        rows: list[int] = []
        for index in indexes:
            if index is not None and index.isValid() and 0 <= index.row() < len(self._items):
                row = int(index.row())
                if row not in rows:
                    rows.append(row)
        if not rows:
            return None
        rows.sort()
        mime = QMimeData()
        mime.setData(ITEM_UIDS_MIME, self.encode_uids([self._items[r].uid for r in rows]))
        return mime

    @staticmethod
    def encode_uids(uids: Sequence[str]) -> QByteArray:
        payload = json.dumps([str(uid) for uid in uids]).encode("utf-8")
        return QByteArray(payload)

    @staticmethod
    def decode_uids(data: QMimeData | None) -> list[str]:
        """Return the uid list carried by *data* (empty when not internal)."""
        if data is None or not data.hasFormat(ITEM_UIDS_MIME):
            return []
        raw = bytes(data.data(ITEM_UIDS_MIME)).decode("utf-8", errors="replace").strip()
        if not raw:
            return []
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = raw.splitlines()
        if not isinstance(payload, list):
            return []
        uids: list[str] = []
        for value in payload:
            if isinstance(value, str) and value and value not in uids:
                uids.append(value)
        return uids

    def _is_legal_drop_row(self, row: int) -> bool:
        return row == -1 or 0 <= row <= len(self._items)

    def _can_drop_internal(self, data: QMimeData | None) -> bool:
        if data is None or not data.hasFormat(ITEM_UIDS_MIME):
            return False
        if data.hasUrls() or data.hasText():
            return False
        uids = self.decode_uids(data)
        if not uids:
            return False
        known = {item.uid for item in self._items}
        return all(uid in known for uid in uids)

    def canDropMimeData(  # noqa: N802
        self,
        data: QMimeData | None,
        action: Qt.DropAction,
        row: int,
        column: int,
        parent: QModelIndex,
    ) -> bool:
        """Accept only this model's MIME at legal insertion rows (FR-26)."""
        if action != Qt.DropAction.MoveAction:
            return False
        if parent is not None and parent.isValid():
            return False
        if not self._is_legal_drop_row(int(row)):
            return False
        return self._can_drop_internal(data)

    def _move_row(self, src: int, dest: int) -> bool:
        """Move row *src* to final index *dest* via ``beginMoveRows`` (O(n))."""
        if src == dest:
            return False
        if dest < src:
            destination_child = dest
        else:
            destination_child = dest + 1
        if not self.beginMoveRows(QModelIndex(), src, src, QModelIndex(), destination_child):
            return False
        item = self._items.pop(src)
        self._items.insert(dest, item)
        self.endMoveRows()
        return True

    def _drop_row_for(self, row: int) -> int:
        if row == -1 or row >= len(self._items):
            return len(self._items)
        return int(row)

    def dropMimeData(  # noqa: N802
        self,
        data: QMimeData | None,
        action: Qt.DropAction,
        row: int,
        column: int,
        parent: QModelIndex,
    ) -> bool:
        """Reorder whole :class:`ImageItem` objects in memory (FR-26/AC-42).

        Single-item moves perform one O(n) slice move guarded by
        ``beginMoveRows``/``endMoveRows`` (never ``beginResetModel``).  Multi-
        item payloads (optional enhancement) preserve relative order via
        sequential moves.  The disk source files and the item fields are never
        touched.  A drop that does not change the order is a signal-free
        no-op that still reports success.
        """
        if not self.canDropMimeData(data, action, row, column, parent):
            return False
        assert data is not None
        uids = self.decode_uids(data)
        if not self._items or not uids:
            return False
        drop_row = self._drop_row_for(int(row))
        source_rows: list[int] = []
        for uid in uids:
            current = self.row_for_uid(uid)
            if current is not None and current not in source_rows:
                source_rows.append(current)
        source_rows.sort()
        if not source_rows:
            return False
        before = [item.uid for item in self._items]
        if len(source_rows) == 1:
            src = source_rows[0]
            dest = drop_row - 1 if src < drop_row else drop_row
            dest = max(0, min(len(self._items) - 1, dest))
            if dest == src:
                return True
            if not self._move_row(src, dest):
                return False
            self.orderChanged.emit()
            return True
        # Optional multi-item enhancement: keep the dragged block's relative
        # order and insert the block at the drop position among remaining rows.
        source_set = set(source_rows)
        moved = [self._items[r] for r in source_rows]
        remaining = [item for i, item in enumerate(self._items) if i not in source_set]
        before_count = sum(1 for r in source_rows if r < drop_row)
        insert_at = max(0, min(len(remaining), drop_row - before_count))
        target_order = remaining[:insert_at] + moved + remaining[insert_at:]
        if [item.uid for item in target_order] == before:
            return True
        for target_pos, target_item in enumerate(target_order):
            if self._items[target_pos] is target_item:
                continue
            current = self.row_for_uid(target_item.uid)
            if current is None:
                return False
            if not self._move_row(current, target_pos):
                return False
        self.orderChanged.emit()
        return True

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
