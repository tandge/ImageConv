"""Background task skeleton (ARCHITECTURE.md §10.5; T-GUI-01).

Runnable tasks, pools and result routing are implemented by later tasks;
T-GUI-01 fixes the pool concurrency limits, signal contract and task names
so the module layout matches §10.1/§10.5.
"""

from __future__ import annotations

from PySide6.QtCore import QObject, Signal

__all__ = [
    "BATCH_POOL_MAX_THREADS",
    "THUMB_POOL_MAX_THREADS",
    "ExportTask",
    "ImportTask",
    "ProcessTask",
    "TaskSignals",
    "ThumbTask",
]

#: Serial batch pool: deterministic order, bounded memory, OCR reuse.
BATCH_POOL_MAX_THREADS = 1
#: Thumbnail pool: at most two concurrent decodes.
THUMB_POOL_MAX_THREADS = 2


class TaskSignals(QObject):
    """Cross-thread task signal bridge (QUEUED to the UI thread)."""

    progress = Signal(int, int, str)
    item_done = Signal(str, int, object)
    finished = Signal(object)
    failed = Signal(str)


class ImportTask:
    """Placeholder for the T-GUI-02 import task."""


class ProcessTask:
    """Placeholder for the T-GUI-04 image process task."""


class ExportTask:
    """Placeholder for the T-GUI-05/06 export task."""


class ThumbTask:
    """Placeholder for the T-GUI-03 thumbnail task."""
