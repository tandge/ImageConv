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

from PySide6.QtCore import QObject, QRunnable, Qt, Signal
from PySide6.QtGui import QImage

from imgconv.core import batch, converter, guiops
from imgconv.core.preprocess import ALPHA_MODES, flatten_alpha, normalize_color_mode
from imgconv.gui.models import ProcessParams, opts_from_params

__all__ = [
    "BATCH_POOL_MAX_THREADS",
    "THUMB_POOL_MAX_THREADS",
    "ExportTask",
    "ImportResult",
    "ImportTask",
    "ProcessTask",
    "TaskSignals",
    "ThumbResult",
    "ThumbTask",
]

#: Serial batch pool: deterministic order, bounded memory, OCR reuse.
BATCH_POOL_MAX_THREADS = 1
#: Thumbnail pool: at most two concurrent decodes.
THUMB_POOL_MAX_THREADS = 2


def decode_image(src: Path, opts: converter.ConvertOptions):
    """Indirection for core ``decode_image`` (test spies may patch either)."""
    return converter.decode_image(src, opts)


def prepare_page(src: Path, opts: converter.ConvertOptions):
    """Indirection for core ``prepare_page`` (test spies may patch either)."""
    return converter.prepare_page(src, opts)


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


@dataclass(frozen=True)
class ThumbResult:
    """Thread-safe thumbnail result passed from ``ThumbTask`` to the GUI thread.

    ``image`` is a :class:`QImage` (never a ``QPixmap``) generated off the GUI
    thread; the manager converts it to a ``QPixmap`` in the main thread and
    writes the LRU cache (ARCHITECTURE.md §10.6).
    """

    uid: str
    state_rev: int
    key: tuple[object, object, object] | None
    dpr: float
    image: QImage | None = None
    error: str | None = None


class ThumbTask(QRunnable):
    """Background thumbnail generator for one ``(uid, state_rev, dpr)`` key.

    Original items decode via core ``decode_image(path, ConvertOptions())``;
    processed items use core ``prepare_page(path, opts_from_params(params))``
    so no Pillow decoding/preprocessing algorithm is re-implemented in the
    GUI layer (ARCHITECTURE.md §10.6, NFR-12).  Transparency is composited
    onto white via core ``flatten_alpha`` and the result is scaled (long edge
    ≤ ``max_edge`` logical pixels, physical size by DPR) into a ``QImage``.
    """

    def __init__(
        self,
        uid: str = "",
        state_rev: int = 0,
        source_path: Path | str | None = None,
        params: ProcessParams | None = None,
        *,
        processed: bool | None = None,
        dpr: float = 1.0,
        max_edge: int | None = None,
        cache_key: tuple[object, object, object] | None = None,
        signals: TaskSignals | None = None,
        item: object | None = None,
    ) -> None:
        super().__init__()
        self.setAutoDelete(False)
        if item is not None:
            uid = str(getattr(item, "uid", uid))
            state_rev = int(getattr(item, "state_rev", state_rev))
            source_path = getattr(item, "source_path", source_path)
            params = getattr(item, "params", params)
            if processed is None:
                status = getattr(item, "status", None)
                status_value = getattr(status, "value", status)
                processed = not (params is None and status_value in ("original", None))
        if max_edge is None:
            from imgconv.gui.thumbnails import THUMBNAIL_MAX_EDGE

            max_edge = THUMBNAIL_MAX_EDGE
        self.uid = str(uid)
        self.state_rev = int(state_rev)
        self.source_path = None if source_path is None else Path(source_path)
        self.params = params
        self.processed = bool(params is not None) if processed is None else bool(processed)
        self.dpr = max(0.25, float(dpr))
        self.max_edge = max(1, int(max_edge))
        self.cache_key = cache_key
        self.signals = signals if signals is not None else TaskSignals()

    def run(self) -> None:
        """Generate the thumbnail off the GUI thread; never raise to Qt."""
        try:
            result = self._generate()
        except Exception as exc:  # corrupt/missing source must not crash the app
            message = str(exc) or exc.__class__.__name__
            result = ThumbResult(
                uid=self.uid,
                state_rev=self.state_rev,
                key=self.cache_key,
                dpr=self.dpr,
                image=None,
                error=message,
            )
            self.signals.item_done.emit(self.uid, self.state_rev, result)
            self.signals.finished.emit(result)
            self.signals.failed.emit(message)
            return
        self.signals.item_done.emit(self.uid, self.state_rev, result)
        self.signals.finished.emit(result)

    def _generate(self) -> ThumbResult:
        if self.source_path is None:
            raise ValueError("source_path is required for a thumbnail task")
        path = self.source_path
        if self.processed:
            opts = opts_from_params(self.params)
            page, _steps = prepare_page(path, opts)
            image = page
            background = opts.bg
        else:
            opts = converter.ConvertOptions()
            image = decode_image(path, opts)
            background = opts.bg
        try:
            image = normalize_color_mode(image)
            if image.mode in ALPHA_MODES:
                image = flatten_alpha(image, background)
            if image.mode != "RGB":
                image = image.convert("RGB")
            width, height = image.size
            raw = image.tobytes("raw", "RGB")
        finally:
            close = getattr(image, "close", None)
            if callable(close):
                close()
        qimage = QImage(raw, width, height, width * 3, QImage.Format.Format_RGB888).copy()
        physical_max = max(1, int(round(self.max_edge * self.dpr)))
        if max(width, height) > physical_max:
            qimage = qimage.scaled(
                physical_max,
                physical_max,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        qimage.setDevicePixelRatio(self.dpr)
        return ThumbResult(
            uid=self.uid,
            state_rev=self.state_rev,
            key=self.cache_key,
            dpr=self.dpr,
            image=qimage,
            error=None,
        )
