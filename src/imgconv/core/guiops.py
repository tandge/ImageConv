"""GUI-facing core operations (T-GUI-00, ARCHITECTURE.md section 4 / section 10).

Pure core helpers for the desktop UI, with no toolkit imports and no CLI
behaviour changes:

- :func:`normalize_source_key` -- canonical de-duplication key (FR-20).
- :func:`inspect_import_paths` -- ordered import pre-check for files and
  directories (FR-20): unsupported extensions are ``skipped``, decode
  failures are ``failed`` (isolated per path, FR-08), and each decoded image
  is released immediately.
- :func:`export_merged_pdf` -- merge selected items into one PDF strictly in
  list order (FR-21/FR-22): one page per item (first frame), per-item FR-15
  scan switches and FR-14 DPI, conflict resolution with ``_1``/``_2``
  suffixes (never overwrite), two-pass streaming with at most one page image
  resident at a time (NFR-02), and an optional OCR pass that caches lossless
  PNG snapshots plus ``TextBox`` records in a temporary directory.

Existing CLI flows are untouched; the merge paths reuse ``prepare_page`` and
``merge_pdf_pages`` so the GUI produces the same page pixels as the CLI.
"""

from __future__ import annotations

import os
import tempfile
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from PIL import Image

from imgconv.core import pdfimport
from imgconv.core.batch import SUPPORTED_EXTENSIONS, resolve_conflict, scan_files
from imgconv.core.converter import (
    ConvertOptions,
    FileRecord,
    decode_image,
    prepare_page,
)
from imgconv.core.dpiops import resolve_src_dpi
from imgconv.core.errors import ImageConvError, OcrError
from imgconv.core.ocrops import TextBox, get_ocr_engine
from imgconv.core.pdflayer import add_invisible_text_layer
from imgconv.core.pdfops import merge_pdf_pages
from imgconv.core.scanops import ScanStep

__all__ = [
    "ImportCandidate",
    "MergedPdfResult",
    "export_merged_pdf",
    "inspect_import_paths",
    "normalize_source_key",
    "scan_gui_files",
]

#: GUI import extensions: the CLI image whitelist plus ``.pdf`` (FR-29).
_GUI_EXTENSIONS = frozenset(SUPPORTED_EXTENSIONS) | {".pdf"}

#: Default page resolution when an item's ``ConvertOptions.dpi`` is ``None``:
#: one PDF point equals one pixel (ADR-17, matching ``pdfops``).
_DEFAULT_RESOLUTION = 72.0


@dataclass
class ImportCandidate:
    """One import candidate returned by :func:`inspect_import_paths` (FR-20).

    PDF page items (FR-29, T-GUI-14) carry a zero-based ``pdf_page`` and the
    owning document's total ``pdf_page_count``; image items leave both
    ``None``.
    """

    src: Path
    status: Literal["ok", "skipped", "failed"]
    reason: str = ""
    pdf_page: int | None = None
    pdf_page_count: int | None = None


@dataclass
class MergedPdfResult:
    """Outcome of :func:`export_merged_pdf` (FR-21/FR-22).

    ``dst`` is the merged PDF that actually landed on disk (``None`` when no
    page succeeded); ``pages`` is the merged page count (``0`` without a
    deliverable); ``records`` matches the input items in order and length.
    """

    dst: Path | None
    pages: int
    records: list[FileRecord]


@dataclass
class _MergedPageSnapshot:
    """Lossless PNG page snapshot plus OCR text boxes cached on disk."""

    png_path: Path
    size_px: tuple[int, int]
    boxes: list[TextBox]
    resolution: float


def _elapsed_ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


def _page_options(opts: ConvertOptions) -> ConvertOptions:
    """Return *opts* with batch-only frame/OCR switches neutralised.

    ``export_merged_pdf`` contributes exactly one page per item (first frame)
    and controls OCR through its own ``ocr`` argument, so ``opts.frames`` and
    ``opts.ocr*`` are ignored by contract.
    """
    if (
        opts.frames == "first"
        and not opts.ocr
        and opts.ocr_lang == "ch"
        and opts.ocr_model_dir is None
    ):
        return opts
    return replace(opts, frames="first", ocr=False, ocr_lang="ch", ocr_model_dir=None)


def _resolution_for(opts: ConvertOptions) -> float:
    """Page resolution for one item: its own ``--dpi`` or the 72 dpi default."""
    return float(opts.dpi) if opts.dpi is not None else _DEFAULT_RESOLUTION


def _validate_source(src: Path, opts: ConvertOptions) -> int | None:
    """Decode *src* once; return the fallback source DPI when ``opts.dpi`` is set.

    Used by the validation pass: a decode error isolates the item as
    ``failed`` while keeping no image resident.  With ``opts.dpi`` the
    source-DPI fallback (ADR-18) is reported instead of being silent.
    """
    probe = decode_image(src, opts)
    try:
        if opts.dpi is None:
            return None
        src_dpi, is_default = resolve_src_dpi(probe, opts.src_dpi)
        return src_dpi if is_default else None
    finally:
        probe.close()


def normalize_source_key(path: Path, pdf_page: int | None = None) -> str:
    """Return the canonical de-duplication key for *path* (FR-20).

    Image items (``pdf_page=None``) keep the v1.12 key; PDF page items
    append ``#page=<index>`` so pages of one document stay distinct
    (T-GUI-14, FR-29).
    """

    base = os.path.normcase(os.path.realpath(path))
    if pdf_page is None:
        return base
    return f"{base}#page={pdf_page}"


def scan_gui_files(input_path: Path, recursive: bool = True) -> list[Path]:
    """Collect GUI-importable files under *input_path* (FR-29, T-GUI-14).

    Like :func:`imgconv.core.batch.scan_files`, but the whitelist is
    ``SUPPORTED_EXTENSIONS`` plus ``.pdf`` (case-insensitive) and the sort
    key is the path string.  ``batch.scan_files`` and
    ``SUPPORTED_EXTENSIONS`` are intentionally left unchanged (CLI stability).
    """

    input_path = Path(input_path)
    if input_path.is_file():
        return [input_path]
    if not input_path.is_dir():
        return []
    pattern = "**/*" if recursive else "*"
    return sorted(
        (
            p
            for p in input_path.glob(pattern)
            if p.is_file() and p.suffix.lower() in _GUI_EXTENSIONS
        ),
        key=str,
    )


def _inspect_file(src: Path) -> ImportCandidate:
    """Inspect one file candidate: extension gate, then decode verification."""
    if src.suffix.lower() not in SUPPORTED_EXTENSIONS:
        return ImportCandidate(
            src=src,
            status="skipped",
            reason=f"unsupported format: {src.suffix or '(no extension)'}",
        )
    try:
        img = decode_image(src, ConvertOptions())
        try:
            img.load()
        finally:
            img.close()
    except (ImageConvError, OSError) as exc:
        return ImportCandidate(src=src, status="failed", reason=str(exc))
    return ImportCandidate(src=src, status="ok")


def _inspect_pdf(src: Path) -> list[ImportCandidate]:
    """Probe a PDF's page count and expand it into ordered page candidates.

    Only the page count is probed -- no page is rendered and the source is
    never modified (FR-29).  A corrupt/encrypted/zero-page PDF becomes one
    ``failed`` candidate with the reason, isolated from other paths.
    """

    try:
        count = pdfimport.probe_pdf(src)
    except (ImageConvError, OSError) as exc:
        return [ImportCandidate(src=src, status="failed", reason=str(exc))]
    return [
        ImportCandidate(src=src, status="ok", pdf_page=page_index, pdf_page_count=count)
        for page_index in range(count)
    ]


def _inspect_entry(src: Path, *, include_pdf: bool) -> list[ImportCandidate]:
    if include_pdf and src.suffix.lower() == ".pdf":
        return _inspect_pdf(src)
    return [_inspect_file(src)]


def inspect_import_paths(
    paths: Sequence[Path], *, recursive: bool = True, include_pdf: bool = False
) -> list[ImportCandidate]:
    """Pre-check import paths in caller order (FR-20, FR-29).

    With ``include_pdf=False`` (default) behaviour is identical to v1.12:
    file inputs keep their selection order; directory inputs are expanded
    via :func:`imgconv.core.batch.scan_files` (path-string sorted, recursive
    unless *recursive* is false; an empty directory yields no candidates).
    A non-existent path becomes ``failed`` with a reason stating that the
    path does not exist.  Unsupported extensions become ``skipped`` with a
    reason starting ``"unsupported format: "``; supported extensions are
    verified by decoding (``decode_image`` + ``img.load()``), with
    ``ImageConvError``/``OSError`` mapped to ``failed`` (``str(exc)``) and
    each decoded image released immediately.  Source files are never
    modified.

    With ``include_pdf=True`` (GUI M8, T-GUI-14): directory inputs expand
    via :func:`scan_gui_files` (images + PDF, path-string sorted); PDF file
    entries are probed with :func:`imgconv.core.pdfimport.probe_pdf` only
    and become consecutive ``ok`` page candidates (``pdf_page`` 0..N-1,
    ``pdf_page_count`` N); an unreadable/corrupt/encrypted/zero-page PDF is
    one ``failed`` candidate.  Image entries behave exactly as above.
    """
    candidates: list[ImportCandidate] = []
    for raw_path in paths:
        path = Path(raw_path)
        if path.is_file():
            candidates.extend(_inspect_entry(path, include_pdf=include_pdf))
        elif path.is_dir():
            scanner = scan_gui_files if include_pdf else scan_files
            for src in scanner(path, recursive=recursive):
                candidates.extend(_inspect_entry(src, include_pdf=include_pdf))
        else:
            candidates.append(
                ImportCandidate(src=path, status="failed", reason="path does not exist")
            )
    return candidates


def _export_plain(items: Sequence[tuple[Path, ConvertOptions]], target: Path) -> MergedPdfResult:
    """Two-pass non-OCR merge: validate by decoding, then stream pages."""
    records: list[FileRecord] = []
    eligible: list[tuple[int, Path, ConvertOptions]] = []
    for raw_src, opts in items:
        src = Path(raw_src)
        page_opts = _page_options(opts)
        started = time.perf_counter()
        try:
            src_dpi_default = _validate_source(src, page_opts)
        except ImageConvError as exc:
            records.append(
                FileRecord(
                    src=src,
                    dst=target,
                    status="failed",
                    reason=str(exc),
                    duration_ms=_elapsed_ms(started),
                )
            )
            continue
        eligible.append((len(records), src, page_opts))
        records.append(
            FileRecord(
                src=src,
                dst=target,
                status="success",
                duration_ms=_elapsed_ms(started),
                src_dpi_default=src_dpi_default,
            )
        )
    if not eligible:
        return MergedPdfResult(dst=None, pages=0, records=records)
    first_page_steps: dict[int, list[ScanStep] | None] = {}

    def page_stream() -> Iterator[tuple[Image.Image, float]]:
        for record_index, src, page_opts in eligible:
            page, steps = prepare_page(src, page_opts)
            first_page_steps[record_index] = steps or None
            try:
                yield page, _resolution_for(page_opts)
            finally:
                page.close()

    merge_pdf_pages(page_stream(), target)
    merged_size = target.stat().st_size
    for record_index, _src, _opts in eligible:
        record = records[record_index]
        record.out_size = merged_size
        record.steps = first_page_steps.get(record_index)
    return MergedPdfResult(dst=target, pages=len(eligible), records=records)


def _export_with_ocr(
    items: Sequence[tuple[Path, ConvertOptions]],
    target: Path,
    ocr_lang: str,
    ocr_model_dir: Path | None,
) -> MergedPdfResult:
    """Two-pass OCR merge: recognise + snapshot pass, then merge + text layer."""
    records: list[FileRecord] = []
    try:
        engine = get_ocr_engine(ocr_lang, ocr_model_dir)
    except OcrError as exc:
        for raw_src, _opts in items:
            records.append(
                FileRecord(
                    src=Path(raw_src),
                    dst=target,
                    status="failed",
                    reason=str(exc),
                    ocr_status="failed",
                )
            )
        return MergedPdfResult(dst=None, pages=0, records=records)

    with tempfile.TemporaryDirectory(prefix="imgconv_gui_ocr_merge_") as tmp_dir:
        cache_dir = Path(tmp_dir)
        snapshots: list[_MergedPageSnapshot] = []
        success_indices: list[int] = []
        for raw_src, opts in items:
            src = Path(raw_src)
            page_opts = _page_options(opts)
            started = time.perf_counter()
            src_dpi_default: int | None = None
            snapshot_path: Path | None = None
            try:
                if page_opts.dpi is not None:
                    src_dpi_default = _validate_source(src, page_opts)
                raster, steps = prepare_page(src, page_opts)
                try:
                    boxes = engine.recognize(raster)
                    snapshot_path = cache_dir / f"page_{len(snapshots):06d}.png"
                    raster.save(snapshot_path, format="PNG")
                    size_px = (raster.width, raster.height)
                finally:
                    raster.close()
            except ImageConvError as exc:
                if snapshot_path is not None:
                    snapshot_path.unlink(missing_ok=True)
                records.append(
                    FileRecord(
                        src=src,
                        dst=target,
                        status="failed",
                        reason=str(exc),
                        duration_ms=_elapsed_ms(started),
                        ocr_status="failed",
                    )
                )
                continue
            ocr_chars = sum(len(box.text) for box in boxes)
            success_indices.append(len(records))
            snapshots.append(
                _MergedPageSnapshot(
                    png_path=snapshot_path,
                    size_px=size_px,
                    boxes=boxes,
                    resolution=_resolution_for(page_opts),
                )
            )
            records.append(
                FileRecord(
                    src=src,
                    dst=target,
                    status="success",
                    duration_ms=_elapsed_ms(started),
                    steps=steps or None,
                    src_dpi_default=src_dpi_default,
                    ocr_status="applied" if ocr_chars else "ocr-empty",
                    ocr_chars=ocr_chars,
                )
            )
        if not snapshots:
            return MergedPdfResult(dst=None, pages=0, records=records)

        def snapshot_pages() -> Iterator[tuple[Image.Image, float]]:
            for item in snapshots:
                with Image.open(item.png_path) as snap:
                    snap.load()
                    rgb = snap.convert("RGB")
                yield rgb, item.resolution

        merge_pdf_pages(snapshot_pages(), target)
        for page_index, item in enumerate(snapshots):
            width_px, height_px = item.size_px
            page_size_pt = (
                width_px * 72.0 / item.resolution,
                height_px * 72.0 / item.resolution,
            )
            add_invisible_text_layer(
                target, page_size_pt, item.boxes, item.size_px, page_index=page_index
            )
        merged_size = target.stat().st_size
        for record_index in success_indices:
            records[record_index].out_size = merged_size
        return MergedPdfResult(dst=target, pages=len(snapshots), records=records)


def export_merged_pdf(
    items: Sequence[tuple[Path, ConvertOptions]],
    dst: Path,
    *,
    ocr: bool = False,
    ocr_lang: str = "ch",
    ocr_model_dir: Path | None = None,
) -> MergedPdfResult:
    """Merge *items* into one PDF at *dst* in strict items order (FR-21/FR-22).

    Each ``(src, opts)`` item contributes exactly one page (its first frame);
    only the FR-15 scan switches and FR-14 DPI fields of *opts* take effect
    (``opts.frames`` and ``opts.ocr*`` are ignored).  *dst* is passed through
    :func:`resolve_conflict` with ``overwrite=False`` so an existing target
    gains a ``_1``/``_2`` suffix and is never overwritten; the returned
    ``dst`` is the actual written path.

    Without *ocr* the flow is a two-pass merge: a decode validation pass marks
    per-item failures (isolated, keeping no image resident and recording
    platform DPI fallbacks in ``src_dpi_default``), then successful items
    stream ``prepare_page`` pages into :func:`merge_pdf_pages`.  No
    successful page means no file is written (``dst=None``, ``pages=0``);
    merge/encode/file-write failures are fatal and propagate.

    With *ocr* one shared engine is acquired via
    ``get_ocr_engine(ocr_lang, ocr_model_dir)``; engine initialisation
    ``OcrError`` turns every item into a failed record without raising.  Pass
    1 runs ``prepare_page`` -> ``engine.recognize`` per item and caches a
    lossless PNG snapshot plus its text boxes in a temporary directory
    (cleaned up on exit); a single-item ``ImageConvError`` (including OCR
    inference errors) fails only that item.  Pass 2 rebuilds the snapshots in
    items order, merges them with each page's own resolution, and appends the
    per-page invisible text layer.  Empty recognition still succeeds with
    ``ocr_status="ocr-empty"``; merge/text-layer failures are fatal.

    The returned ``records`` list matches *items* in order and length: success
    records carry ``dst`` (the merged product), ``out_size``, the item's
    ``steps`` and ``src_dpi_default``/OCR fields; failed records keep
    ``str(exc)`` as ``reason`` and point ``dst`` at the merged target path.
    """
    if not items:
        return MergedPdfResult(dst=None, pages=0, records=[])
    target = resolve_conflict(Path(dst), overwrite=False)
    if ocr:
        return _export_with_ocr(items, target, ocr_lang, ocr_model_dir)
    return _export_plain(items, target)
