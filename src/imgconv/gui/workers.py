"""Background task skeleton (ARCHITECTURE.md §10.5; T-GUI-01/T-GUI-02).

T-GUI-01 fixed the pool concurrency limits, signal contract and task names;
T-GUI-02 implements :class:`ImportTask` as a ``QRunnable`` that performs the
whole FR-20 pre-check off the UI thread (``batch.scan_files`` expansion,
``guiops.inspect_import_paths`` validation and ``guiops.normalize_source_key``
canonical keys) and reports progress/result only through signals.  The
remaining task classes stay placeholders until their own tasks land.
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, Qt, Signal
from PySide6.QtGui import QImage

from imgconv.core import batch, converter, docxops, guiops
from imgconv.core.preprocess import ALPHA_MODES, flatten_alpha, normalize_color_mode
from imgconv.gui.models import ItemStatus, ProcessParams, opts_from_params

__all__ = [
    "BATCH_POOL_MAX_THREADS",
    "THUMB_POOL_MAX_THREADS",
    "ExportBatchResult",
    "ExportItemResult",
    "ExportResult",
    "ExportTarget",
    "ExportTask",
    "ImportResult",
    "ImportTask",
    "ProcessBatchResult",
    "ProcessResult",
    "ProcessTarget",
    "ProcessTask",
    "TaskSignals",
    "ThumbResult",
    "ThumbTask",
    "WordExportBatchResult",
    "WordExportResult",
    "WordExportTask",
    "export_docx_item",
    "export_merged_docx",
    "export_options_from_params",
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


def convert_one(src: Path, dst: Path, fmt: str, opts: converter.ConvertOptions):
    """Indirection for core ``convert_one`` (test spies may patch either)."""
    return converter.convert_one(src, dst, fmt, opts)


def export_merged_pdf(
    items: Sequence[tuple[Path, converter.ConvertOptions]],
    dst: Path,
    *,
    ocr: bool = False,
    ocr_lang: str = "ch",
    ocr_model_dir: Path | str | None = None,
):
    """Indirection for core ``export_merged_pdf`` (test spies may patch either).

    Plain merges keep the historical ``ocr=False`` call shape for adapter
    spies; OCR merges forward language and effective model directory too.
    """
    if ocr:
        return guiops.export_merged_pdf(
            items,
            dst,
            ocr=True,
            ocr_lang=ocr_lang,
            ocr_model_dir=None if ocr_model_dir is None else Path(ocr_model_dir),
        )
    return guiops.export_merged_pdf(items, dst, ocr=False)


def _word_export_item(src: Path, dst: Path, opts: converter.ConvertOptions):
    """Indirection for core ``docxops.export_docx_item`` (patchable)."""
    return docxops.export_docx_item(src, dst, opts)


def _word_merged_docx(items: Sequence[tuple[Path, converter.ConvertOptions]], dst: Path):
    """Indirection for core ``docxops.export_merged_docx`` (patchable)."""
    return docxops.export_merged_docx(items, dst)


#: Public aliases kept patchable for spy tests without defining a same-named
#: GUI implementation (NFR-12 static guard).
export_docx_item = _word_export_item
export_merged_docx = _word_merged_docx


def sanitize_filename(name: str) -> str:
    """Indirection for core ``batch.sanitize_filename``."""
    return batch.sanitize_filename(name)


def resolve_conflict(dst: Path, overwrite: bool = False) -> Path:
    """Indirection for core ``batch.resolve_conflict``."""
    return batch.resolve_conflict(dst, overwrite=overwrite)


class TaskSignals(QObject):
    """Cross-thread task signal bridge (QUEUED to the UI thread)."""

    progress = Signal(int, int, str)
    item_done = Signal(str, int, object)
    finished = Signal(object)
    failed = Signal(str)
    #: ``cache_key`` emitted when a ``ThumbTask`` actually begins rendering
    #: (lets the manager show the PDF page ``loading`` state; T-GUI-14).
    task_started = Signal(object)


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
                entries.extend(guiops.scan_gui_files(path, recursive=self.recursive))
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
            produced = guiops.inspect_import_paths(
                [entry], recursive=self.recursive, include_pdf=True
            )
            for candidate in produced:
                candidates.append(candidate)
                if candidate.status == "ok":
                    keys.append(guiops.normalize_source_key(candidate.src, candidate.pdf_page))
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


def _copy_params(params: ProcessParams | None) -> ProcessParams | None:
    """Copy a params snapshot so worker/result objects never alias GUI state."""
    if isinstance(params, ProcessParams):
        return params.copy()
    return params


def _coerce_process_target(target: object) -> ProcessTarget:
    if isinstance(target, ProcessTarget):
        return ProcessTarget(
            uid=target.uid,
            state_rev=target.state_rev,
            source_path=Path(target.source_path),
            display_name=target.display_name,
            params=_copy_params(target.params),
            pdf_page=target.pdf_page,
        )
    source_path = Path(getattr(target, "source_path"))
    display_name = getattr(target, "display_name", None)
    if display_name is None:
        display_name = source_path.name
    return ProcessTarget(
        uid=str(getattr(target, "uid")),
        state_rev=int(getattr(target, "state_rev", 0)),
        source_path=source_path,
        display_name=str(display_name),
        params=_copy_params(getattr(target, "params", None)),
        pdf_page=getattr(target, "pdf_page", None),
    )


@dataclass
class ProcessTarget:
    """Immutable snapshot of one process target taken on the GUI thread.

    ``pdf_page`` carries the zero-based PDF page index for PDF page items
    (FR-29, T-GUI-14); image items keep ``None``.
    """

    uid: str
    state_rev: int
    source_path: Path
    display_name: str
    params: ProcessParams | None = None
    pdf_page: int | None = None


@dataclass
class ProcessResult:
    """Outcome of one target processed by :class:`ProcessTask`.

    ``image`` is the worker-generated processed thumbnail (``QImage``) so the
    main thread can write it into the thumbnail cache without a second decode
    (ARCHITECTURE.md §10.6).  For ``FAILED`` items ``params`` preserves the
    target's previous successful params (or ``None``).
    """

    uid: str
    base_state_rev: int
    state_rev: int
    index: int
    display_name: str
    status: ItemStatus
    params: ProcessParams | None
    degraded_steps: tuple[str, ...]
    error: str | None
    image: QImage | None = None
    dpr: float = 1.0


@dataclass(frozen=True)
class ProcessBatchResult:
    """Batch-level counts and per-target results emitted by ``finished``."""

    total: int
    success: int
    degraded: int
    failed: int
    results: tuple[ProcessResult, ...]
    cancelled: bool = False


def _thumbnail_qimage_from_pil(
    image,
    *,
    background: tuple[int, int, int],
    dpr: float,
    max_edge: int,
) -> QImage:
    """Convert a prepared Pillow raster into a thread-safe thumbnail QImage."""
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
    ratio = max(0.25, float(dpr))
    physical_max = max(1, int(round(max(1, int(max_edge)) * ratio)))
    if max(width, height) > physical_max:
        qimage = qimage.scaled(
            physical_max,
            physical_max,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    qimage.setDevicePixelRatio(ratio)
    return qimage


class ProcessTask(QRunnable):
    """Background FR-23 image processing for one target snapshot.

    Runs on ``MainWindow.batch_pool`` (max one thread), starts every file
    from its source image and delegates the whole chain to core
    ``prepare_page(source_path, opts_from_params(params))`` -- no processing
    algorithm is re-implemented in the GUI and source files are never
    written.  Per-file exceptions are isolated into ``FAILED`` results and
    do not stop the batch.  The processed thumbnail is built in the worker
    and returned with ``item_done`` so the grid refresh needs no second
    decode.  Zero-argument construction stays valid for the T-GUI-01
    skeleton compatibility test.  ``ocr_lang`` / ``ocr_model_dir`` select
    the served OCR model directory for ``orient=auto`` (its det+cls ONNX
    orientation detector); defaults match core's ``--ocr-lang`` / cache.
    """

    def __init__(
        self,
        targets: Sequence[object] = (),
        params: ProcessParams | None = None,
        *,
        dpr: float = 1.0,
        max_edge: int | None = None,
        signals: TaskSignals | None = None,
        cancel_event: threading.Event | None = None,
        ocr_lang: str = "ch",
        ocr_model_dir: Path | str | None = None,
    ) -> None:
        super().__init__()
        self.setAutoDelete(False)
        if max_edge is None:
            from imgconv.gui.thumbnails import THUMBNAIL_MAX_EDGE

            max_edge = THUMBNAIL_MAX_EDGE
        self.targets = tuple(_coerce_process_target(target) for target in targets)
        self.params = _copy_params(params)
        self.dpr = max(0.25, float(dpr))
        self.max_edge = max(1, int(max_edge))
        self.signals = signals if signals is not None else TaskSignals()
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()
        self.ocr_lang = str(ocr_lang or "ch")
        self.ocr_model_dir = None if ocr_model_dir is None else Path(ocr_model_dir)

    def cancel(self) -> None:
        """Request cancellation at the next file boundary (window close)."""
        self.cancel_event.set()

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def run(self) -> None:
        """Execute the batch off the GUI thread; never raise to Qt."""
        try:
            self._run()
        except Exception as exc:
            self.signals.failed.emit(str(exc) or exc.__class__.__name__)

    def _run(self) -> None:
        targets = self.targets
        total = len(targets)
        if total == 0:
            self.signals.finished.emit(ProcessBatchResult(0, 0, 0, 0, (), False))
            return
        self.signals.progress.emit(0, total, "process")
        results: list[ProcessResult] = []
        success = degraded = failed = 0
        cancelled = False
        for index, target in enumerate(targets, start=1):
            if self.cancelled:
                cancelled = True
                break
            opts = replace(
                opts_from_params(self.params),
                ocr_lang=self.ocr_lang,
                ocr_model_dir=self.ocr_model_dir,
                pdf_page=target.pdf_page,
            )
            page = None
            try:
                page, steps = prepare_page(target.source_path, opts)
                degraded_steps = tuple(
                    f"{getattr(step, 'name', '')}:{getattr(step, 'detail', '')}"
                    for step in steps
                    if getattr(step, "status", None) == "detect-failed"
                )
                image = _thumbnail_qimage_from_pil(
                    page,
                    background=opts.bg,
                    dpr=self.dpr,
                    max_edge=self.max_edge,
                )
                page = None  # the helper closed the Pillow raster
                if degraded_steps:
                    status = ItemStatus.DEGRADED
                    degraded += 1
                else:
                    status = ItemStatus.PROCESSED
                    success += 1
                result = ProcessResult(
                    uid=target.uid,
                    base_state_rev=target.state_rev,
                    state_rev=target.state_rev + 1,
                    index=index,
                    display_name=target.display_name,
                    status=status,
                    params=_copy_params(self.params),
                    degraded_steps=degraded_steps,
                    error=None,
                    image=image,
                    dpr=self.dpr,
                )
            except Exception as exc:
                close = getattr(page, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
                reason = str(exc) or exc.__class__.__name__
                failed += 1
                result = ProcessResult(
                    uid=target.uid,
                    base_state_rev=target.state_rev,
                    state_rev=target.state_rev + 1,
                    index=index,
                    display_name=target.display_name,
                    status=ItemStatus.FAILED,
                    params=_copy_params(target.params),
                    degraded_steps=(),
                    error=reason,
                    image=None,
                    dpr=self.dpr,
                )
            results.append(result)
            self.signals.item_done.emit(target.uid, result.state_rev, result)
            self.signals.progress.emit(index, total, "process")
        self.signals.finished.emit(
            ProcessBatchResult(
                total=total,
                success=success,
                degraded=degraded,
                failed=failed,
                results=tuple(results),
                cancelled=cancelled,
            )
        )


@dataclass
class ExportTarget:
    """Immutable snapshot of one export target taken on the GUI thread.

    ``pdf_page`` carries the zero-based PDF page index for PDF page items
    (FR-29, T-GUI-14); image items keep ``None``.
    """

    uid: str
    state_rev: int
    source_path: Path
    display_name: str
    params: ProcessParams | None = None
    pdf_page: int | None = None


@dataclass(frozen=True)
class ExportItemResult:
    """Outcome of exporting one target (per-file or one merged page)."""

    uid: str
    state_rev: int
    index: int
    display_name: str
    status: str
    dst: Path | None
    reason: str = ""


@dataclass(frozen=True)
class ExportBatchResult:
    """Batch-level export counts, per-target outcomes and merged product."""

    mode: str
    fmt: str
    output_dir: Path | None
    total: int
    success: int
    failed: int
    results: tuple[ExportItemResult, ...]
    merged_dst: Path | None = None
    pages: int = 0
    cancelled: bool = False
    ocr: bool = False


#: Convenience alias for callers using the shorter result name.
ExportResult = ExportBatchResult


@dataclass(frozen=True)
class WordExportResult:
    """Batch-level Word export counts, per-target outcomes and warnings."""

    mode: str
    output_dir: Path | None
    total: int
    success: int
    failed: int
    results: tuple[ExportItemResult, ...]
    merged_dst: Path | None = None
    pages: int = 0
    cancelled: bool = False
    warnings: tuple[str, ...] = ()


#: Convenience alias for callers using the longer batch result name.
WordExportBatchResult = WordExportResult


_FORMAT_EXTENSIONS = {"jpeg": "jpg", "tif": "tiff"}


def _target_extension(fmt: str) -> str:
    value = str(fmt).strip().lower()
    return _FORMAT_EXTENSIONS.get(value, value)


def export_options_from_params(
    params: ProcessParams | None,
    *,
    ocr: bool = False,
    ocr_lang: str = "ch",
    ocr_model_dir: Path | str | None = None,
) -> converter.ConvertOptions:
    """Map *params* onto fixed GUI export options (ADR-34, FR-21/FR-22).

    Explicit format selection always re-encodes (``force=True``), existing
    targets are never overwritten, and the advanced CLI defaults are pinned:
    first frame, quality 85, lossless off, white background, SVG scale 1.0.
    Plain PDF exports keep ``ocr=False``; double-layer OCR PDF exports pass
    ``ocr=True`` together with the session language and effective model
    directory (``None`` = core default cache).
    """
    opts = opts_from_params(params)
    return replace(
        opts,
        force=True,
        overwrite=False,
        frames="first",
        quality=85,
        lossless=False,
        bg=(255, 255, 255),
        svg_scale=1.0,
        ocr=bool(ocr),
        ocr_lang=str(ocr_lang),
        ocr_model_dir=None if ocr_model_dir is None else Path(ocr_model_dir),
    )


def _coerce_export_target(target: object) -> ExportTarget:
    if isinstance(target, ExportTarget):
        return ExportTarget(
            uid=str(target.uid),
            state_rev=int(target.state_rev),
            source_path=Path(target.source_path),
            display_name=str(target.display_name),
            params=_copy_params(target.params),
            pdf_page=target.pdf_page,
        )
    source_path = Path(getattr(target, "source_path"))
    display_name = getattr(target, "display_name", None)
    if display_name is None:
        display_name = source_path.name
    return ExportTarget(
        uid=str(getattr(target, "uid")),
        state_rev=int(getattr(target, "state_rev", 0)),
        source_path=source_path,
        display_name=str(display_name),
        params=_copy_params(getattr(target, "params", None)),
        pdf_page=getattr(target, "pdf_page", None),
    )


class ExportTask(QRunnable):
    """Background format conversion / PDF export (FR-21, FR-22, AC-37, AC-38).

    The task runs on ``MainWindow.batch_pool`` (serial) from a GUI-thread
    snapshot; it never touches the model/widgets or source files and reports
    exclusively through :class:`TaskSignals`.  Per-file work calls core
    ``convert_one`` with the fixed GUI export options (``force=True``,
    ``overwrite=False``, frames ``first``, quality 85, lossless off, white
    background and SVG scale 1.0).  Plain PDF exports keep ``ocr=False``;
    double-layer OCR PDF exports set ``ocr=True`` with the session language and
    effective model directory and report progress phase ``ocr_pdf``.  Output
    names are flat ``sanitize_filename(stem) + "." + ext`` and every target
    goes through ``resolve_conflict(..., overwrite=False)`` immediately before
    encoding so same-name files in one batch receive ``_1``/``_2`` suffixes.
    Per-file failures are isolated and keep the core reason; a merged export
    calls core ``export_merged_pdf`` in snapshot order (plain calls keep the
    historical ``ocr=False`` shape).  Zero-argument construction stays valid
    for the T-GUI-01 skeleton compatibility test.
    """

    def __init__(
        self,
        targets: Sequence[object] = (),
        fmt: str = "png",
        output_dir: Path | str | None = None,
        *,
        mode: str = "files",
        ocr: bool = False,
        ocr_lang: str = "ch",
        ocr_model_dir: Path | str | None = None,
        signals: TaskSignals | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        super().__init__()
        self.setAutoDelete(False)
        if mode not in ("files", "merged"):
            raise ValueError(f"unsupported export mode: {mode!r}")
        self.targets = tuple(_coerce_export_target(target) for target in targets)
        self.fmt = str(fmt or "").strip().lower()
        self.output_dir = None if output_dir is None else Path(output_dir)
        self.mode = mode
        self.ocr = bool(ocr)
        self.ocr_lang = str(ocr_lang or "ch")
        self.ocr_model_dir = None if ocr_model_dir is None else Path(ocr_model_dir)
        self.signals = signals if signals is not None else TaskSignals()
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()

    @property
    def phase(self) -> str:
        """Status-bar progress phase: ``ocr_pdf`` for double-layer PDFs."""
        return "ocr_pdf" if self.ocr else "export"

    def cancel(self) -> None:
        """Request cancellation at the next file boundary (window close)."""
        self.cancel_event.set()

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def run(self) -> None:
        """Execute the export off the GUI thread; never raise to Qt."""
        try:
            self._run()
        except Exception as exc:
            self.signals.failed.emit(str(exc) or exc.__class__.__name__)

    def _run(self) -> None:
        targets = self.targets
        total = len(targets)
        if total == 0:
            self.signals.finished.emit(
                ExportBatchResult(
                    mode=self.mode,
                    fmt=self.fmt,
                    output_dir=self.output_dir,
                    total=0,
                    success=0,
                    failed=0,
                    results=(),
                    ocr=self.ocr,
                )
            )
            return
        if self.output_dir is None:
            raise ValueError("output_dir is required for an export task")
        if not self.fmt:
            raise ValueError("fmt is required for an export task")
        self.signals.progress.emit(0, total, self.phase)
        if self.mode == "merged":
            self._run_merged(targets, total)
        else:
            self._run_files(targets, total)

    def _run_files(self, targets: Sequence[ExportTarget], total: int) -> None:
        output_dir = self._output_dir()
        output_dir.mkdir(parents=True, exist_ok=True)
        ext = _target_extension(self.fmt)
        results: list[ExportItemResult] = []
        success = failed = 0
        cancelled = False
        for index, target in enumerate(targets, start=1):
            if self.cancelled:
                cancelled = True
                break
            dst: Path | None = None
            try:
                opts = replace(
                    export_options_from_params(
                        target.params,
                        ocr=self.ocr,
                        ocr_lang=self.ocr_lang,
                        ocr_model_dir=self.ocr_model_dir,
                    ),
                    pdf_page=target.pdf_page,
                )
                base_name = sanitize_filename(target.source_path.stem)
                dst = resolve_conflict(output_dir / f"{base_name}.{ext}", overwrite=False)
                record = convert_one(target.source_path, dst, self.fmt, opts)
                actual_dst: Path | None = Path(getattr(record, "dst", dst))
                status = str(getattr(record, "status", "failed"))
                if status == "success":
                    success += 1
                    reason = ""
                else:
                    failed += 1
                    reason = str(getattr(record, "reason", "") or "conversion failed")
            except Exception as exc:  # isolate this file and keep going
                failed += 1
                status = "failed"
                actual_dst = dst
                reason = str(exc) or exc.__class__.__name__
            item_result = ExportItemResult(
                uid=target.uid,
                state_rev=target.state_rev,
                index=index,
                display_name=target.display_name,
                status=status,
                dst=actual_dst,
                reason=reason,
            )
            results.append(item_result)
            self.signals.item_done.emit(target.uid, target.state_rev, item_result)
            self.signals.progress.emit(index, total, self.phase)
        self.signals.finished.emit(
            ExportBatchResult(
                mode="files",
                fmt=self.fmt,
                output_dir=output_dir,
                total=total,
                success=success,
                failed=failed,
                results=tuple(results),
                cancelled=cancelled,
                ocr=self.ocr,
            )
        )

    def _run_merged(self, targets: Sequence[ExportTarget], total: int) -> None:
        output_dir = self._output_dir()
        output_dir.mkdir(parents=True, exist_ok=True)
        if self.cancelled:
            self.signals.finished.emit(
                ExportBatchResult(
                    mode="merged",
                    fmt=self.fmt,
                    output_dir=output_dir,
                    total=total,
                    success=0,
                    failed=0,
                    results=(),
                    cancelled=True,
                    ocr=self.ocr,
                )
            )
            return
        if self.ocr:
            items = [
                (
                    target.source_path,
                    replace(
                        opts_from_params(target.params),
                        pdf_page=target.pdf_page,
                    ),
                )
                for target in targets
            ]
            merged = export_merged_pdf(
                items,
                output_dir / "合并文档.pdf",
                ocr=True,
                ocr_lang=self.ocr_lang,
                ocr_model_dir=self.ocr_model_dir,
            )
        else:
            items = [
                (
                    target.source_path,
                    replace(
                        export_options_from_params(target.params),
                        pdf_page=target.pdf_page,
                    ),
                )
                for target in targets
            ]
            merged = export_merged_pdf(items, output_dir / "合并文档.pdf", ocr=False)
        records = list(getattr(merged, "records", ()) or ())
        results: list[ExportItemResult] = []
        success = failed = 0
        merged_dst = getattr(merged, "dst", None)
        for offset, target in enumerate(targets):
            record = records[offset] if offset < len(records) else None
            if record is not None and str(getattr(record, "status", "")) == "success":
                status = "success"
                reason = ""
                success += 1
                if merged_dst is not None:
                    dst: Path | None = Path(merged_dst)
                else:
                    dst = Path(getattr(record, "dst", output_dir / "合并文档.pdf"))
            else:
                status = "failed"
                if record is None:
                    reason = "missing merge result"
                else:
                    reason = str(getattr(record, "reason", "") or "merge failed")
                failed += 1
                record_dst = None if record is None else getattr(record, "dst", None)
                dst = Path(record_dst) if record_dst is not None else None
            item_result = ExportItemResult(
                uid=target.uid,
                state_rev=target.state_rev,
                index=offset + 1,
                display_name=target.display_name,
                status=status,
                dst=dst,
                reason=reason,
            )
            results.append(item_result)
            self.signals.item_done.emit(target.uid, target.state_rev, item_result)
            self.signals.progress.emit(offset + 1, total, self.phase)
        self.signals.finished.emit(
            ExportBatchResult(
                mode="merged",
                fmt=self.fmt,
                output_dir=output_dir,
                total=total,
                success=success,
                failed=failed,
                results=tuple(results),
                merged_dst=None if merged_dst is None else Path(merged_dst),
                pages=int(getattr(merged, "pages", 0) or 0),
                ocr=self.ocr,
            )
        )

    def _output_dir(self) -> Path:
        assert self.output_dir is not None
        return self.output_dir


class WordExportTask(QRunnable):
    """Background editable Word export (FR-30/AC-46).

    Runs on ``MainWindow.batch_pool`` (serial) from a GUI-thread snapshot
    and reports exclusively through :class:`TaskSignals`.  Per-file mode
    calls core ``docxops.export_docx_item`` for each target with names
    ``sanitize_filename(stem) + ".docx"`` (conflict resolution happens in
    core, never overwriting); merged mode calls
    ``docxops.export_merged_docx`` once in snapshot order with
    ``合并文档.docx``.  Options carry the item's processing params, DPI,
    PDF page index and the session's effective OCR language/model directory.
    Per-file failures are isolated; merged write failures propagate through
    the task's ``failed`` signal.  Zero-argument construction stays valid.
    """

    def __init__(
        self,
        targets: Sequence[object] = (),
        output_dir: Path | str | None = None,
        *,
        mode: str = "files",
        ocr_lang: str = "ch",
        ocr_model_dir: Path | str | None = None,
        signals: TaskSignals | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        super().__init__()
        self.setAutoDelete(False)
        if mode not in ("files", "merged"):
            raise ValueError(f"unsupported Word export mode: {mode!r}")
        self.targets = tuple(_coerce_export_target(target) for target in targets)
        self.output_dir = None if output_dir is None else Path(output_dir)
        self.mode = mode
        self.ocr_lang = str(ocr_lang or "ch")
        self.ocr_model_dir = None if ocr_model_dir is None else Path(ocr_model_dir)
        self.signals = signals if signals is not None else TaskSignals()
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()

    @property
    def phase(self) -> str:
        """Status-bar progress phase: Word exports reuse ``export``."""
        return "export"

    def cancel(self) -> None:
        """Request cancellation at the next file boundary (window close)."""
        self.cancel_event.set()

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def run(self) -> None:
        """Execute the Word export off the GUI thread; never raise to Qt."""
        try:
            self._run()
        except Exception as exc:
            self.signals.failed.emit(str(exc) or exc.__class__.__name__)

    def _run(self) -> None:
        targets = self.targets
        total = len(targets)
        if total == 0:
            self.signals.finished.emit(
                WordExportResult(
                    mode=self.mode,
                    output_dir=self.output_dir,
                    total=0,
                    success=0,
                    failed=0,
                    results=(),
                )
            )
            return
        if self.output_dir is None:
            raise ValueError("output_dir is required for a Word export task")
        self.signals.progress.emit(0, total, self.phase)
        if self.mode == "merged":
            self._run_merged(targets, total)
        else:
            self._run_files(targets, total)

    def _options_for(self, target: ExportTarget) -> converter.ConvertOptions:
        return replace(
            opts_from_params(target.params),
            ocr_lang=self.ocr_lang,
            ocr_model_dir=self.ocr_model_dir,
            pdf_page=target.pdf_page,
        )

    def _run_files(self, targets: Sequence[ExportTarget], total: int) -> None:
        output_dir = self._output_dir()
        output_dir.mkdir(parents=True, exist_ok=True)
        results: list[ExportItemResult] = []
        warnings: list[str] = []
        success = failed = 0
        cancelled = False
        for index, target in enumerate(targets, start=1):
            if self.cancelled:
                cancelled = True
                break
            attempted = output_dir / f"{sanitize_filename(target.source_path.stem)}.docx"
            actual_dst: Path | None = attempted
            try:
                opts = self._options_for(target)
                result = export_docx_item(target.source_path, attempted, opts)
                result_dst = getattr(result, "dst", None)
                records = list(getattr(result, "records", ()) or ())
                record = records[0] if records else None
                record_status = "" if record is None else str(getattr(record, "status", ""))
                if result_dst is not None and (record is None or record_status == "success"):
                    status = "success"
                    success += 1
                    reason = ""
                    actual_dst = Path(result_dst)
                else:
                    status = "failed"
                    failed += 1
                    reason = (
                        str(getattr(record, "reason", "") or "export failed")
                        if record is not None
                        else "export failed"
                    )
                    record_dst = None if record is None else getattr(record, "dst", None)
                    if record_dst is not None:
                        actual_dst = Path(record_dst)
                    elif result_dst is not None:
                        actual_dst = Path(result_dst)
                    else:
                        actual_dst = attempted
                for warning in getattr(result, "warnings", ()) or ():
                    warnings.append(str(warning))
            except Exception as exc:  # isolate this file and keep going
                failed += 1
                status = "failed"
                actual_dst = attempted
                reason = str(exc) or exc.__class__.__name__
            item_result = ExportItemResult(
                uid=target.uid,
                state_rev=target.state_rev,
                index=index,
                display_name=target.display_name,
                status=status,
                dst=actual_dst,
                reason=reason,
            )
            results.append(item_result)
            self.signals.item_done.emit(target.uid, target.state_rev, item_result)
            self.signals.progress.emit(index, total, self.phase)
        self.signals.finished.emit(
            WordExportResult(
                mode="files",
                output_dir=output_dir,
                total=total,
                success=success,
                failed=failed,
                results=tuple(results),
                cancelled=cancelled,
                warnings=tuple(warnings),
            )
        )

    def _run_merged(self, targets: Sequence[ExportTarget], total: int) -> None:
        output_dir = self._output_dir()
        output_dir.mkdir(parents=True, exist_ok=True)
        if self.cancelled:
            self.signals.finished.emit(
                WordExportResult(
                    mode="merged",
                    output_dir=output_dir,
                    total=total,
                    success=0,
                    failed=0,
                    results=(),
                    cancelled=True,
                )
            )
            return
        items = [(target.source_path, self._options_for(target)) for target in targets]
        merged = export_merged_docx(items, output_dir / "合并文档.docx")
        records = list(getattr(merged, "records", ()) or ())
        warnings = [str(item) for item in (getattr(merged, "warnings", ()) or ())]
        results: list[ExportItemResult] = []
        success = failed = 0
        merged_dst = getattr(merged, "dst", None)
        for offset, target in enumerate(targets):
            record = records[offset] if offset < len(records) else None
            if record is not None and str(getattr(record, "status", "")) == "success":
                status = "success"
                reason = ""
                success += 1
                if merged_dst is not None:
                    dst: Path | None = Path(merged_dst)
                else:
                    record_dst = getattr(record, "dst", None)
                    dst = (
                        Path(record_dst) if record_dst is not None else output_dir / "合并文档.docx"
                    )
            else:
                status = "failed"
                if record is None:
                    reason = "missing merge result"
                else:
                    reason = str(getattr(record, "reason", "") or "merge failed")
                failed += 1
                record_dst = None if record is None else getattr(record, "dst", None)
                dst = Path(record_dst) if record_dst is not None else None
            item_result = ExportItemResult(
                uid=target.uid,
                state_rev=target.state_rev,
                index=offset + 1,
                display_name=target.display_name,
                status=status,
                dst=dst,
                reason=reason,
            )
            results.append(item_result)
            self.signals.item_done.emit(target.uid, target.state_rev, item_result)
            self.signals.progress.emit(offset + 1, total, self.phase)
        self.signals.finished.emit(
            WordExportResult(
                mode="merged",
                output_dir=output_dir,
                total=total,
                success=success,
                failed=failed,
                results=tuple(results),
                merged_dst=None if merged_dst is None else Path(merged_dst),
                pages=int(getattr(merged, "pages", 0) or 0),
                warnings=tuple(warnings),
            )
        )

    def _output_dir(self) -> Path:
        assert self.output_dir is not None
        return self.output_dir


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

    Original items decode via core ``decode_image(path, opts)``; processed
    items use core ``prepare_page(path, opts_from_params(params))`` so no
    Pillow decoding/preprocessing algorithm is re-implemented in the GUI layer
    (ARCHITECTURE.md §10.6, NFR-12).  PDF page items carry their zero-based
    ``pdf_page`` on the options so both paths rasterize that page through
    ``pdfimport.render_pdf_page`` (FR-29, T-GUI-14).  Transparency is
    composited onto white via core ``flatten_alpha`` and the result is scaled
    (long edge ≤ ``max_edge`` logical pixels, physical size by DPR) into a
    ``QImage``; the full-page Pillow raster is closed before returning.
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
        pdf_page: int | None = None,
    ) -> None:
        super().__init__()
        self.setAutoDelete(False)
        if item is not None:
            uid = str(getattr(item, "uid", uid))
            state_rev = int(getattr(item, "state_rev", state_rev))
            source_path = getattr(item, "source_path", source_path)
            params = getattr(item, "params", params)
            if pdf_page is None:
                pdf_page = getattr(item, "pdf_page", None)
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
        self.pdf_page = None if pdf_page is None else int(pdf_page)
        self.dpr = max(0.25, float(dpr))
        self.max_edge = max(1, int(max_edge))
        self.cache_key = cache_key
        self.signals = signals if signals is not None else TaskSignals()

    def run(self) -> None:
        """Generate the thumbnail off the GUI thread; never raise to Qt."""
        started = getattr(self.signals, "task_started", None)
        if started is not None:
            started.emit(self.cache_key)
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
            opts = replace(opts_from_params(self.params), pdf_page=self.pdf_page)
            page, _steps = prepare_page(path, opts)
            image = page
            background = opts.bg
        else:
            opts = replace(converter.ConvertOptions(), pdf_page=self.pdf_page)
            image = decode_image(path, opts)
            background = opts.bg
        qimage = _thumbnail_qimage_from_pil(
            image,
            background=background,
            dpr=self.dpr,
            max_edge=self.max_edge,
        )
        return ThumbResult(
            uid=self.uid,
            state_rev=self.state_rev,
            key=self.cache_key,
            dpr=self.dpr,
            image=qimage,
            error=None,
        )
