"""Session state models for the GUI (ARCHITECTURE.md §10.4; T-GUI-01 skeleton).

T-GUI-01 ships the data shapes and an empty ``ImageListModel`` so the shell
and menu-state logic can query ``rowCount()``.  T-GUI-02 adds the import
append API used by the background import task's main-thread result apply.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, Literal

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
    "format_process_degraded",
    "format_process_failed",
    "format_process_summary",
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
    """The FR-15/23/31 processing switches (maps 1:1 to ConvertOptions).

    ``phone_optimize`` (T-GUI-19, FR-31/ADR-41) enables the phone-photo
    optimisation sub-pipeline; it is the ninth processing-panel group and
    is only exposed by the GUI (the CLI never sets it).
    """

    perspective: bool = False
    orient: str | None = None
    deskew: bool = False
    trim: bool = False
    brightness: int | str | None = None
    contrast: int | str | None = None
    grayscale: bool = False
    bw: bool = False
    phone_optimize: bool = False
    dpi: int | None = None

    def copy(self) -> ProcessParams:
        """Return an independent copy of this parameter snapshot."""
        return replace(self)

    def any_enabled(self) -> bool:
        """True when at least one of the FR-23/FR-31 switches is enabled."""
        return bool(
            self.perspective
            or self.orient is not None
            or self.deskew
            or self.trim
            or self.brightness is not None
            or self.contrast is not None
            or self.grayscale
            or self.bw
            or self.phone_optimize
            or self.dpi is not None
        )


def format_process_summary(success: int, degraded: int, failed: int) -> str:
    """Return the panel/NoticeBar summary copy (``dialog.process.summary``)."""
    return strings.get(
        "dialog.process.summary",
        success=int(success),
        degraded=int(degraded),
        failed=int(failed),
    )


def format_process_degraded(index: int, name: str, detail: str) -> str:
    """Return one degraded detail line (``dialog.process.degraded_detail``)."""
    return strings.get(
        "dialog.process.degraded_detail",
        index=int(index),
        name=name,
        detail=detail,
    )


def format_process_failed(index: int, name: str, reason: str) -> str:
    """Return one failed detail line (``dialog.process.failed_detail``)."""
    return strings.get(
        "dialog.process.failed_detail",
        index=int(index),
        name=name,
        reason=reason,
    )


def opts_from_params(params: ProcessParams | None) -> ConvertOptions:
    """Map GUI :class:`ProcessParams` onto core :class:`ConvertOptions` (FR-23).

    ``None`` (source view) yields default options so the thumbnail pipeline can
    call ``decode_image(path, ConvertOptions())``; the FR-15/23/31 switches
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
        phone_optimize=bool(params.phone_optimize),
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
    lines = [item.display_name]
    if item.status is ItemStatus.DEGRADED:
        lines.append(strings.get("grid.tooltip.degraded", steps=", ".join(item.degraded_steps)))
    elif item.status is ItemStatus.FAILED:
        lines.append(strings.get("grid.tooltip.failed", reason=item.error or ""))
    if getattr(item, "render_status", "ready") == "failed":
        lines.append(strings.get("grid.tooltip.render_failed", reason=item.render_error or ""))
    return newline.join(lines)


@dataclass
class ImageItem:
    """One row of the session list (ARCHITECTURE.md §10.4).

    PDF page items (T-GUI-14, FR-29) additionally carry their zero-based
    ``pdf_page``/``pdf_page_count`` and the thumbnail render lifecycle
    ``render_status`` (``pending`` -> ``loading`` -> ``ready``/``failed``,
    with ``render_error`` set on failure).  Image items keep the defaults
    (``pdf_page=None``, ``render_status="ready"``).
    """

    uid: str
    source_path: Path
    source_key: str
    display_name: str
    params: ProcessParams | None = None
    status: ItemStatus = ItemStatus.ORIGINAL
    degraded_steps: list[str] = field(default_factory=list)
    error: str | None = None
    state_rev: int = 0
    pdf_page: int | None = None
    pdf_page_count: int | None = None
    render_status: Literal["pending", "loading", "ready", "failed"] = "ready"
    render_error: str | None = None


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

    # --- removal / clear (ARCHITECTURE.md §10.11; FR-28 / T-GUI-12) --------

    @staticmethod
    def _contiguous_ranges(rows: Sequence[int]) -> list[tuple[int, int]]:
        """Group sorted row indexes into inclusive contiguous ranges."""
        ranges: list[tuple[int, int]] = []
        for row in rows:
            if ranges and row == ranges[-1][1] + 1:
                ranges[-1] = (ranges[-1][0], row)
            else:
                ranges.append((row, row))
        return ranges

    def remove_uids(self, uids: Iterable[str]) -> int:
        """Remove the listed rows from the in-memory session list (FR-28).

        Only matching row objects are dropped; unknown or duplicate uids are
        ignored.  Contiguous row ranges are removed with ``beginRemoveRows`` /
        ``endRemoveRows`` (never ``beginResetModel``), so remaining items keep
        their relative order, object identity and processing state
        (``params``/``status``/``state_rev``/``degraded_steps``/``error``).
        Disk source files are never touched.  Returns the number of removed
        rows; a call that matches nothing is a signal-free no-op.
        """
        targets = {str(uid) for uid in uids}
        if not targets:
            return 0
        rows: list[int] = []
        seen: set[str] = set()
        for row, item in enumerate(self._items):
            if item.uid in targets and item.uid not in seen:
                seen.add(item.uid)
                rows.append(row)
        if not rows:
            return 0
        removed = 0
        for start, end in reversed(self._contiguous_ranges(rows)):
            self.beginRemoveRows(QModelIndex(), start, end)
            try:
                del self._items[start : end + 1]
                removed += end - start + 1
            finally:
                self.endRemoveRows()
        return removed

    def clear_list(self) -> int:
        """Remove every row from the in-memory session list (FR-28).

        Emits a single contiguous ``rowsRemoved`` span and never uses
        ``beginResetModel``; the disk source files are untouched.  Returns the
        number of removed rows (0 with no signal when already empty).
        """
        count = len(self._items)
        if count <= 0:
            return 0
        self.beginRemoveRows(QModelIndex(), 0, count - 1)
        try:
            self._items.clear()
        finally:
            self.endRemoveRows()
        return count

    # --- process result transitions (ARCHITECTURE.md §10.4; T-GUI-06) ------

    _PROCESS_CHANGED_ROLES = (
        Qt.ItemDataRole.DisplayRole,
        Qt.ItemDataRole.ToolTipRole,
        Qt.ItemDataRole.UserRole,
    )

    def apply_process_result(
        self,
        uid: str,
        *,
        base_state_rev: int,
        status: ItemStatus,
        params: ProcessParams | None = None,
        degraded_steps: Sequence[str] = (),
        error: str | None = None,
    ) -> bool:
        """Apply one background process result to the matching row.

        The row must still exist with ``state_rev == base_state_rev``; stale
        or unknown results are discarded without touching the model or
        emitting ``dataChanged``.  ``PROCESSED``/``DEGRADED`` replace the
        item's params and clear any previous error; ``FAILED`` preserves the
        item's previously successful params (or ``None``) and records
        *error*.  Every applied result increments ``state_rev`` and emits
        ``dataChanged`` for that single row only.
        """
        row = self.row_for_uid(uid)
        if row is None:
            return False
        try:
            new_status = ItemStatus(status)
        except ValueError:
            return False
        if new_status is ItemStatus.ORIGINAL:
            return False
        item = self._items[row]
        if item.state_rev != int(base_state_rev):
            return False
        if new_status in (ItemStatus.PROCESSED, ItemStatus.DEGRADED):
            if params is not None:
                item.params = (
                    params.copy() if isinstance(params, ProcessParams) else replace(params)
                )
            if new_status is ItemStatus.DEGRADED:
                item.degraded_steps = [str(step) for step in degraded_steps]
            else:
                item.degraded_steps = []
            item.error = None
        else:  # FAILED: keep the previous successful params (or None)
            item.degraded_steps = []
            item.error = "" if error is None else str(error)
        item.status = new_status
        item.state_rev = item.state_rev + 1
        index = self.index(row, 0)
        self.dataChanged.emit(index, index, list(self._PROCESS_CHANGED_ROLES))
        return True

    # --- restore to source transitions (ARCHITECTURE.md §10.4; T-GUI-07) ---

    @staticmethod
    def _needs_restore(item: ImageItem) -> bool:
        """True when *item* carries any processing state to clear (FR-24)."""
        return (
            item.params is not None
            or item.status is not ItemStatus.ORIGINAL
            or bool(item.degraded_steps)
            or bool(item.error)
        )

    def restorable_uids(self, uids: Iterable[str]) -> list[str]:
        """Return the uids among *uids* that have processing state, in model order."""
        targets = {str(uid) for uid in uids}
        if not targets:
            return []
        return [
            item.uid for item in self._items if item.uid in targets and self._needs_restore(item)
        ]

    def restore_uids(self, uids: Iterable[str]) -> int:
        """Reset the listed rows back to the untouched source view (FR-24).

        Targets are processed in model order.  Rows already in the clean
        original state are skipped without incrementing ``state_rev`` or
        emitting signals.  Restored rows clear ``params``/``degraded_steps``/
        ``error``, set ``status`` to ``ORIGINAL``, increment ``state_rev``
        (invalidating stale processed thumbnails/background results) and emit
        ``dataChanged`` for that single row only -- row count, order and
        selection are never touched (single-level restore, no undo stack).
        Returns the number of rows actually restored.
        """
        targets = {str(uid) for uid in uids}
        if not targets:
            return 0
        restored = 0
        for row, item in enumerate(self._items):
            if item.uid not in targets or not self._needs_restore(item):
                continue
            item.params = None
            item.status = ItemStatus.ORIGINAL
            item.degraded_steps = []
            item.error = None
            item.state_rev = item.state_rev + 1
            index = self.index(row, 0)
            self.dataChanged.emit(index, index, list(self._PROCESS_CHANGED_ROLES))
            restored += 1
        return restored
