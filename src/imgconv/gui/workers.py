"""Background task skeleton (ARCHITECTURE.md §10.5; T-GUI-01/T-GUI-02).

T-GUI-01 fixed the pool concurrency limits, signal contract and task names;
T-GUI-02 implements :class:`ImportTask` as a ``QRunnable`` that performs the
whole FR-20 pre-check off the UI thread (``batch.scan_files`` expansion,
``guiops.inspect_import_paths`` validation and ``guiops.normalize_source_key``
canonical keys) and reports progress/result only through signals.  The
remaining task classes stay placeholders until their own tasks land.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, Signal

from imgconv.core import batch, guiops

__all__ = [
    "BATCH_POOL_MAX_THREADS",
    "THUMB_POOL_MAX_THREADS",
    "ExportTask",
    "ImportResult",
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


@dataclass(frozen=True)
class ImportResult:
    """Outcome of one background import pre-check (FR-20).

    ``candidates`` and ``source_keys`` are parallel sequences: every ``ok``
    candidate carries its pre-computed ``guiops.normalize_source_key`` value,
    while skipped/failed candidates carry ``None``.  ``empty_directory`` is
    true when the selected input produced no files at all (empty directory).
    """

    candidates: tuple[guiops.ImportCandidate, ...]
    source_keys: tuple[str | None, ...]
    empty_directory: bool = False


class ImportTask(QRunnable):
    """Background FR-20 import pre-check (files/directories, ordered).

    The task is serialised through ``MainWindow.batch_pool`` (max one
    thread), never touches the model/widgets and reports only through
    :class:`TaskSignals`.  Zero-argument construction remains valid for the
    T-GUI-01 skeleton compatibility test.
    """

    def __init__(
        self,
        paths: Sequence[Path | str] = (),
        recursive: bool = True,
        signals: TaskSignals | None = None,
    ) -> None:
        super().__init__()
        self.setAutoDelete(False)
        self.paths = tuple(Path(path) for path in paths)
        self.recursive = bool(recursive)
        self.signals = signals if signals is not None else TaskSignals()

    def run(self) -> None:
        """Execute the pre-check in a pool thread; never raise to Qt."""
        try:
            self._run()
        except Exception as exc:  # unexpected failures go to the GUI as a notice
            self.signals.failed.emit(str(exc))

    def _run(self) -> None:
        entries: list[Path] = []
        for path in self.paths:
            if path.is_dir():
                entries.extend(batch.scan_files(path, recursive=self.recursive))
            else:
                entries.append(path)
        total = len(entries)
        if total == 0:
            self.signals.finished.emit(
                ImportResult(
                    candidates=(),
                    source_keys=(),
                    empty_directory=bool(self.paths),
                )
            )
            return
        self.signals.progress.emit(0, total, "import")
        candidates: list[guiops.ImportCandidate] = []
        keys: list[str | None] = []
        for index, entry in enumerate(entries, start=1):
            produced = guiops.inspect_import_paths([entry], recursive=self.recursive)
            for candidate in produced:
                candidates.append(candidate)
                if candidate.status == "ok":
                    keys.append(guiops.normalize_source_key(candidate.src))
                else:
                    keys.append(None)
            self.signals.progress.emit(index, total, "import")
        self.signals.finished.emit(
            ImportResult(
                candidates=tuple(candidates),
                source_keys=tuple(keys),
                empty_directory=False,
            )
        )


class ProcessTask:
    """Placeholder for the T-GUI-04 image process task."""


class ExportTask:
    """Placeholder for the T-GUI-05/06 export task."""


class ThumbTask:
    """Placeholder for the T-GUI-03 thumbnail task."""
