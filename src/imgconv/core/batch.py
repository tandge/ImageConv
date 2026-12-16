"""Batch scanning and structure-preserving orchestration (T-009, ARCHITECTURE section 3).

``run_batch`` walks the input path and turns every eligible file into a
``convert_one`` call, collecting the per-file ``FileRecord`` entries into a
``BatchReport``:

- input is a file -> single-element plan; a directory -> sorted, stable walk
  (recursive or top level only, driven by ``opts.recursive``);
- files whose extension is not one of the supported image extensions are
  counted as ``skipped`` (non-images / unsupported formats, AC-04);
- corrupt files that carry a supported extension intentionally reach
  ``convert_one`` and become ``failed`` (DecodeError), never ``skipped``
  (keeps AC-06 "失败文件路径与原因" semantics);
- a same-format source is ``skipped`` unless ``opts.force`` is set (the
  per-file equivalent of the single-file ``--force`` gate; GIF->GIF with
  ``--force`` keeps working, AC-10) -- except that ``--dpi`` lifts the
  skip (ADR-11 v1.5 exception, T-025/AC-23: an output-parameter
  difference);
- output names are sanitised component-wise (:func:`sanitize_filename`,
  ADR-06/NFR-04) and existing targets are disambiguated with ``_1``/``_2``
  suffixes unless ``opts.overwrite`` clears the way (:func:`resolve_conflict`).

Every per-file failure is isolated inside the loop (ADR-02, T-011): corrupt
files and unexpected exceptions alike become ``failed`` records and never
abort the batch (NFR-05).
"""

from __future__ import annotations

import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from imgconv.core.converter import (
    ConvertOptions,
    FileRecord,
    _iter_prepared_pages,
    convert_one,
    decode_image,
)
from imgconv.core.dpiops import resolve_src_dpi
from imgconv.core.errors import FileSystemError, ImageConvError, ParamError
from imgconv.core.loader import detect_format
from imgconv.core.ocrops import TextBox, get_ocr_engine
from imgconv.core.pdflayer import add_invisible_text_layer
from imgconv.core.pdfops import merge_pdf
from imgconv.core.report import BatchReport
from imgconv.core.saver import normalize_format

__all__ = [
    "SUPPORTED_EXTENSIONS",
    "build_output_path",
    "resolve_conflict",
    "run_batch",
    "sanitize_filename",
    "scan_files",
]

#: File extensions eligible for conversion, mapped to their canonical format
#: name (content still wins at detection time; the extension only decides
#: between "skipped" and "attempt conversion").
SUPPORTED_EXTENSIONS: dict[str, str] = {
    ".bmp": "BMP",
    ".gif": "GIF",
    ".heic": "HEIF",
    ".heif": "HEIF",
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".png": "PNG",
    ".svg": "SVG",
    ".tif": "TIFF",
    ".tiff": "TIFF",
    ".webp": "WEBP",
}

#: Windows-illegal filename characters plus control characters.  Every
#: occurrence -- and therefore every path separator, which destroys ``../``
#: traversal chains in the process -- is replaced by ``_`` (ADR-06, NFR-04).
_ILLEGAL_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')

#: Windows reserved device names, with or without extension, case-insensitive.
#: Such files cannot be created on Windows, so they get a ``_`` prefix.
_RESERVED_DEVICE_NAMES = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\..*)?$", re.IGNORECASE)


def sanitize_filename(name: str) -> str:
    """Neutralise one filename so it can never escape the output directory.

    Every path separator (``/`` and ``\\``) and illegal character becomes
    ``_``, which destroys ``../`` traversal chains in the process; the result
    is always a single, well-formed path component (ADR-06, NFR-04).  Windows
    reserved device names (``CON``, ``NUL``, ``COM1``...) get a ``_`` prefix
    so the encoder can actually create the file.  Degenerate inputs
    (``""``, ``"."``, ``".."``) become ``"unnamed"``.
    """
    cleaned = _ILLEGAL_NAME_CHARS.sub("_", str(name))
    if _RESERVED_DEVICE_NAMES.match(cleaned):
        cleaned = "_" + cleaned
    if cleaned in ("", ".", ".."):
        cleaned = "unnamed"
    return cleaned


def resolve_conflict(dst: Path, overwrite: bool) -> Path:
    """Return a writable target for *dst* (T-010).

    With *overwrite* the target is returned unchanged (the caller replaces
    whatever is already there).  Otherwise an existing target gets
    ``_1``/``_2``... appended to its stem -- the extension is kept -- until a
    free name is found.
    """
    dst = Path(dst)
    if overwrite or not dst.exists():
        return dst
    stem, suffix = dst.stem, dst.suffix
    counter = 1
    while True:
        candidate = dst.with_name(f"{stem}_{counter}{suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


def scan_files(input_path: Path, recursive: bool = True) -> list[Path]:
    """Collect the files to convert under *input_path*.

    A file input yields a single-element list; a directory yields its files
    sorted for a stable order (recursive walk, or top level only when
    *recursive* is false).  A non-existent path yields an empty list --
    :func:`run_batch` turns that into a ``FileSystemError``.
    """
    input_path = Path(input_path)
    if input_path.is_file():
        return [input_path]
    if not input_path.is_dir():
        return []
    pattern = "**/*" if recursive else "*"
    return sorted((p for p in input_path.glob(pattern) if p.is_file()), key=str)


def build_output_path(src: Path, input_root: Path, output_dir: Path, fmt: str) -> Path:
    """Map *src* (inside *input_root*) onto *output_dir*, keeping structure.

    The path of *src* relative to *input_root* is appended to *output_dir*
    with every component passed through :func:`sanitize_filename` (ADR-06:
    the result can never leave *output_dir*), and the extension is replaced
    with *fmt* (lower-case CLI spelling, e.g. ``jpg`` -> ``.jpg``).  Raises
    ``ValueError`` when *src* is not below *input_root* (a programming
    error, never user input).
    """
    rel = Path(src).relative_to(Path(input_root))
    dst = Path(output_dir).joinpath(*(sanitize_filename(part) for part in rel.parts))
    return dst.with_suffix("." + fmt.lower())


def _process_file(
    src: Path,
    input_root: Path,
    output_dir: Path,
    fmt: str,
    target: str,
    opts: ConvertOptions,
) -> FileRecord:
    """Run the per-file batch steps for *src* with full error isolation (ADR-02).

    Extension eligibility and the content-based same-format check decide
    between ``skipped`` and an attempted conversion; any exception escaping
    those steps or :func:`convert_one` -- ``ImageConvError`` or an entirely
    unexpected one -- becomes a ``failed`` :class:`FileRecord` so the batch
    loop is never interrupted (NFR-05).  Only :func:`build_output_path` runs
    outside the guard: its ``ValueError`` signals a programming error
    (*src* outside *input_root*), not a per-file failure.
    """
    dst = build_output_path(src, input_root, output_dir, fmt)
    try:
        if src.suffix.lower() not in SUPPORTED_EXTENSIONS:
            return FileRecord(
                src=src,
                dst=dst,
                status="skipped",
                reason=f"not an image or unsupported format: {src.suffix or '(no extension)'}",
            )
        detected = detect_format(src)  # content wins over extension
        if detected is not None and detected == target and not opts.force and opts.dpi is None:
            # ADR-11 v1.5 exception (T-025, AC-23): --dpi counts as an
            # output-parameter difference, so a same-format file with --dpi
            # is converted instead of skipped.
            return FileRecord(
                src=src,
                dst=dst,
                status="skipped",
                reason=f"already {target}; re-encoding requires --force",
            )
        dst = resolve_conflict(dst, opts.overwrite)
        return convert_one(src, dst, fmt, opts)
    except ImageConvError as exc:
        return FileRecord(
            src=src,
            dst=dst,
            status="failed",
            reason=str(exc),
            ocr_status="failed" if opts.ocr else None,
        )
    except Exception as exc:  # ADR-02: unexpected errors are isolated per file too
        return FileRecord(
            src=src,
            dst=dst,
            status="failed",
            reason=f"unexpected error while processing {src}: {exc!r}",
            ocr_status="failed" if opts.ocr else None,
        )


def _merge_output_path(input_path: Path, output_dir: Path, opts: ConvertOptions) -> Path:
    """Merged PDF destination: ``<output_dir>/<input name>.pdf`` (T-021).

    The directory input's name becomes the document name ("photos" ->
    ``photos.pdf``); a file input keeps the source stem, matching the
    single-file naming convention.  The stem is sanitised (ADR-06) and an
    existing target is disambiguated with ``_1``/``_2`` suffixes unless
    ``opts.overwrite`` clears it (T-010).
    """
    stem = input_path.stem if input_path.is_file() else input_path.name
    dst = Path(output_dir) / (sanitize_filename(stem) + ".pdf")
    return resolve_conflict(dst, opts.overwrite)


def _run_merge(
    input_path: Path,
    output_dir: Path,
    opts: ConvertOptions,
) -> BatchReport:
    """``-f pdf --pdf-merge`` flow (T-021, ADR-17 / PRD FR-12, AC-17).

    Two passes keep both error isolation (FR-08) and the NFR-02 memory
    bound honest:

    1. validation -- every scanned file goes through the same eligibility
       and same-format gates as the normal flow, then a full decode
       (``decode_image``) decides ``success`` / ``failed``; no image is
       kept resident.  Non-eligible files are ``skipped``.  With ``--dpi``
       (T-025) the source DPI is resolved here once per file so a platform
       fallback lands on the success record (``src_dpi_default``).
    2. merge -- the successful sources, in scan order (``scan_files``
       sorts by path, i.e. filename string order, never directory
       enumeration order), stream through the steps-carrying internal page
       generator (:func:`_iter_prepared_pages`, T-024; T-025: each page is
       resampled to the target DPI) into :func:`merge_pdf` one page at a
       time, so each source keeps its first page's scan step records; the
       document is written at the ``--dpi`` target resolution (page
       physical size = pixels / DPI, ADR-18).

    Output is a single merged PDF; no per-file PDFs are written.  Success
    records point at the merged document (``out_size`` = its size after the
    merge); ``report.pdf_merge`` carries path + page count for the summary
    and JSON views (PRD FR-12).  An empty successful set leaves the report
    as-is (no output file, ``pdf_merge`` stays ``None``).  A failure inside
    :func:`merge_pdf` itself is fatal and propagates: the deliverable did
    not land (same rule as a failed ``--report`` write, section 6).
    """
    report = BatchReport()
    input_root = input_path if input_path.is_dir() else input_path.parent
    merged_dst = _merge_output_path(input_path, output_dir, opts)
    if opts.ocr:
        return _run_ocr_merge(input_path, input_root, output_dir, merged_dst, opts, report)
    eligible: list[Path] = []  # decode-validated sources, scan order = filename sort
    for src in scan_files(input_path, opts.recursive):
        started = time.perf_counter()
        if src.suffix.lower() not in SUPPORTED_EXTENSIONS:
            report.records.append(
                FileRecord(
                    src=src,
                    dst=build_output_path(src, input_root, output_dir, "pdf"),
                    status="skipped",
                    reason=f"not an image or unsupported format: {src.suffix or '(no extension)'}",
                )
            )
            continue
        src_dpi_default: int | None = None
        try:  # full decode decides success; the image is dropped right after
            img = decode_image(src, opts)
            if opts.dpi is not None:  # ADR-18: resolve once, report fallbacks
                _src_dpi, is_default = resolve_src_dpi(img, opts.src_dpi)
                if is_default:
                    src_dpi_default = _src_dpi
        except ImageConvError as exc:
            report.records.append(
                FileRecord(
                    src=src,
                    dst=merged_dst,
                    status="failed",
                    reason=str(exc),
                    duration_ms=round((time.perf_counter() - started) * 1000),
                )
            )
            continue
        eligible.append(src)
        report.records.append(
            FileRecord(
                src=src,
                dst=merged_dst,
                status="success",
                duration_ms=round((time.perf_counter() - started) * 1000),
                src_dpi_default=src_dpi_default,
            )
        )
    if not eligible:
        return report

    pages = 0
    # T-024: the FR-15 step records of each source's *first* page are kept
    # for its success record (FileRecord.steps); later pages of the same
    # source are not tracked separately -- the merge record is per file.
    first_page_steps: dict[int, list] = {}

    def counting_pages():
        nonlocal pages
        for index, src in enumerate(eligible):
            for page, steps in _iter_prepared_pages(src, opts):
                if index not in first_page_steps and steps:
                    first_page_steps[index] = steps
                pages += 1
                yield page

    merge_pdf(counting_pages(), merged_dst, dpi=float(opts.dpi) if opts.dpi else 72.0)
    report.pdf_merge = (merged_dst, pages)
    merged_size = merged_dst.stat().st_size
    success_records = [record for record in report.records if record.status == "success"]
    for index, record in enumerate(success_records):
        record.out_size = merged_size
        record.steps = first_page_steps.get(index) or None
    return report


@dataclass
class _MergePageSnapshot:
    """One final raster + OCR result cached on disk for ``--ocr --pdf-merge``."""

    png_path: Path
    size_px: tuple[int, int]
    boxes: list[TextBox]


def _run_ocr_merge(
    input_path: Path,
    input_root: Path,
    output_dir: Path,
    merged_dst: Path,
    opts: ConvertOptions,
    report: BatchReport,
) -> BatchReport:
    """Two-pass ``--ocr --pdf-merge`` flow (T-028, FR-16 / ADR-22).

    Pass 1 runs decode -> EXIF -> colour -> FR-15 scan -> flatten -> FR-14
    DPI resample per page (``_iter_prepared_pages``), runs OCR once on that
    final raster, and caches a lossless PNG snapshot plus its ``TextBox``
    list in a ``TemporaryDirectory`` (cleaned up on exit).  Decode/OCR
    failures discard the file's partial snapshots and become ``failed``
    records without aborting the batch (FR-08).

    Pass 2 re-opens the snapshots one at a time in filename order into
    :func:`merge_pdf`, then appends each page's invisible text layer with
    ``page_index`` -- no second OCR inference and at most one page image
    resident in memory (NFR-02).  Merge/text-layer failures are fatal
    (deliverable not landed, ARCHITECTURE section 6).
    """
    dpi = float(opts.dpi) if opts.dpi is not None else 72.0
    engine = get_ocr_engine(opts.ocr_lang, opts.ocr_model_dir)
    with tempfile.TemporaryDirectory(prefix="imgconv_ocr_merge_") as tmp_dir:
        cache_dir = Path(tmp_dir)
        cached_pages: list[_MergePageSnapshot] = []
        success_indices: list[int] = []
        for src in scan_files(input_path, opts.recursive):
            started = time.perf_counter()
            if src.suffix.lower() not in SUPPORTED_EXTENSIONS:
                report.records.append(
                    FileRecord(
                        src=src,
                        dst=build_output_path(src, input_root, output_dir, "pdf"),
                        status="skipped",
                        reason=(
                            f"not an image or unsupported format: "
                            f"{src.suffix or '(no extension)'}"
                        ),
                    )
                )
                continue
            src_dpi_default: int | None = None
            file_pages: list[_MergePageSnapshot] = []
            first_steps: list | None = None
            try:
                if opts.dpi is not None:  # ADR-18: resolve once, report fallbacks
                    probe = decode_image(src, opts)
                    _src_dpi, is_default = resolve_src_dpi(probe, opts.src_dpi)
                    probe.close()
                    if is_default:
                        src_dpi_default = _src_dpi
                for page, steps in _iter_prepared_pages(src, opts):
                    boxes = engine.recognize(page)
                    snapshot = cache_dir / f"page_{len(cached_pages) + len(file_pages):06d}.png"
                    page.save(snapshot, format="PNG")
                    file_pages.append(
                        _MergePageSnapshot(
                            png_path=snapshot,
                            size_px=(page.width, page.height),
                            boxes=boxes,
                        )
                    )
                    if len(file_pages) == 1:
                        first_steps = steps or None
            except ImageConvError as exc:
                for item in file_pages:
                    item.png_path.unlink(missing_ok=True)
                report.records.append(
                    FileRecord(
                        src=src,
                        dst=merged_dst,
                        status="failed",
                        reason=str(exc),
                        duration_ms=round((time.perf_counter() - started) * 1000),
                        ocr_status="failed",
                    )
                )
                continue
            cached_pages.extend(file_pages)
            success_indices.append(len(report.records))
            ocr_chars = sum(len(box.text) for item in file_pages for box in item.boxes)
            report.records.append(
                FileRecord(
                    src=src,
                    dst=merged_dst,
                    status="success",
                    duration_ms=round((time.perf_counter() - started) * 1000),
                    steps=first_steps,
                    src_dpi_default=src_dpi_default,
                    ocr_status="applied" if ocr_chars else "ocr-empty",
                    ocr_chars=ocr_chars,
                )
            )
        if not cached_pages:
            return report

        def snapshot_pages():
            for item in cached_pages:
                with Image.open(item.png_path) as snap:
                    snap.load()
                    rgb = snap.convert("RGB")
                yield rgb

        merge_pdf(snapshot_pages(), merged_dst, dpi=dpi)
        for page_index, item in enumerate(cached_pages):
            width_px, height_px = item.size_px
            page_size_pt = (width_px * 72.0 / dpi, height_px * 72.0 / dpi)
            add_invisible_text_layer(
                merged_dst, page_size_pt, item.boxes, item.size_px, page_index=page_index
            )
        report.pdf_merge = (merged_dst, len(cached_pages))
        merged_size = merged_dst.stat().st_size
        for record_index in success_indices:
            report.records[record_index].out_size = merged_size
        return report


def run_batch(input_path: Path, output_dir: Path, fmt: str, opts: ConvertOptions) -> BatchReport:
    """Batch-convert every eligible file below *input_path* (ARCHITECTURE section 3).

    Per file: extension eligibility -> content-based same-format check ->
    conflict resolution (:func:`resolve_conflict`: ``_1``/``_2`` suffixes, or
    direct overwrite with ``opts.overwrite``) -> :func:`convert_one`, each
    step isolated by :func:`_process_file` (ADR-02/NFR-05: single-file
    failures never abort the batch).  The input path must exist
    (``FileSystemError`` otherwise; for a file input its parent is the
    structure root).  *fmt* keeps the CLI spelling so output extensions come
    out as ``.jpg`` (the canonical name is derived only for content
    comparison).  The returned :class:`BatchReport` carries every
    ``FileRecord``; exit-code aggregation is the CLI layer's concern
    (:func:`imgconv.cli.main.aggregate_batch_exit_code`, T-011).

    With ``opts.pdf_merge`` and a PDF target (T-021) the flow switches to
    :func:`_run_merge`: one merged multi-page PDF instead of per-file
    documents, pages in filename order (ADR-17).  ``pdf_merge`` with any
    other target format raises ``ParamError`` (the CLI rejects it as a
    usage error, exit 2, before dispatching; the core guard covers direct
    callers).  ``opts.ocr`` with any non-PDF target likewise raises
    ``ParamError`` (T-028 core guard; the CLI exits 2 before dispatch).
    """
    input_path = Path(input_path)
    if not input_path.exists():
        raise FileSystemError(input_path, "input path does not exist")
    target = normalize_format(fmt)  # canonical name, for content comparison only
    if opts.pdf_merge and target != "PDF":
        raise ParamError(input_path, "--pdf-merge requires -f pdf")
    if opts.ocr and target != "PDF":
        raise ParamError(input_path, "--ocr requires -f pdf")
    if opts.pdf_merge:
        return _run_merge(input_path, Path(output_dir), opts)
    input_root = input_path if input_path.is_dir() else input_path.parent
    report = BatchReport()
    for src in scan_files(input_path, opts.recursive):
        report.records.append(_process_file(src, input_root, output_dir, fmt, target, opts))
    return report
