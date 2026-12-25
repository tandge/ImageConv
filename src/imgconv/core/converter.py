"""Single-file conversion pipeline (ARCHITECTURE.md section 3).

``convert_one`` chains the core building blocks::

    loader.load_image -> preprocess (EXIF / colour / alpha) -> saver.save_image

GIF targets additionally go through ``gifops`` (quantisation, transparency,
frame extraction); GIF-to-GIF re-encodes every frame via ``save_all``.
SVG targets (T-022, ADR-16) go through ``svgops`` instead: bitmaps are
wrapped into a container embedding a lossless PNG, while an SVG source
takes the byte-level ``--force`` passthrough (NFR-09).

T-024 (FR-15, ADR-19) inserts the scanops pipeline between colour
normalisation and the transparency strategy: six fixed opt-in steps
(perspective -> orientation -> deskew -> trim -> tone -> grayscale/bw)
with graceful degradation, alpha-preserving geometry and per-file
``FileRecord.steps`` records; the transparency strategy moved after it
(v1.9 section 3 step 5) so geometric corrections operate on the alpha
channel instead of a pre-flattened image.

T-025 (FR-14, ADR-18) appends the DPI step: with ``--dpi`` the source DPI
is resolved once per file (``dpiops.resolve_src_dpi``: ``--src-dpi`` >
metadata > platform fallback, fallback recorded in
``FileRecord.src_dpi_default``), and :func:`dpiops.resample_to_dpi` runs
as the *last* interpolation -- after the transparency strategy, before
GIF quantisation (section 3 step 6; the palette is derived from the final
pixels).  Target DPI metadata rides the save params (PNG/JPEG/WEBP/TIFF),
``resolution`` (PDF) or the embedded PNG (SVG).  ``--dpi`` also lifts the
same-format default skip (ADR-11 v1.5 exception, AC-23): the batch/CLI
guards treat it as an output-parameter difference.

With ``opts.frames == "all"`` (T-013) an animated source -- multi-frame GIF,
multi-page TIFF -- is instead exported frame by frame as
``<dst stem>_frame001.<ext>`` (3-digit counter from 001); frames come from
``gifops.extract_frames`` (ADR-08 filename re-open contract), never from a
second frame-walking implementation.  Static sources convert normally,
identical to ``frames="first"``.

Any ``ImageConvError`` raised along the way is converted into a ``FileRecord``
with ``status="failed"``; conversion errors never propagate to the caller
(NFR-05 batch error isolation is built on top of this guarantee).

Note: ARCHITECTURE.md section 4 lists the data structures under report.py,
while TASKS.md T-005 requires them defined here; converter.py wins until
Primary Dev reconciles the docs (see T-005 delivery notes).
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from PIL import Image

from imgconv.core import pdfimport
from imgconv.core.dpiops import resample_to_dpi, resolve_src_dpi
from imgconv.core.errors import DecodeError, ImageConvError, ParamError
from imgconv.core.gifops import (
    apply_gif_transparency,
    extract_first_frame,
    extract_frames,
    is_animated,
    quantize_to_palette,
    save_gif,
)
from imgconv.core.loader import detect_format, load_image
from imgconv.core.ocrops import get_ocr_engine
from imgconv.core.pdflayer import add_invisible_text_layer
from imgconv.core.preprocess import (
    ALPHA_MODES,
    apply_exif_orientation,
    flatten_alpha,
    normalize_color_mode,
)
from imgconv.core.saver import normalize_format, save_image
from imgconv.core.scanops import ScanStep, apply_scan_pipeline, scan_enabled
from imgconv.core.svgops import passthrough_svg, rasterize_svg

__all__ = [
    "ConvertOptions",
    "FileRecord",
    "FLATTEN_TARGETS",
    "convert_one",
    "decode_image",
    "iter_pdf_pages",
    "prepare_page",
]

#: Target formats that cannot carry an alpha channel; transparency is
#: flattened onto ``opts.bg`` before saving (ARCHITECTURE.md section 3).
#: PNG/WEBP/TIFF keep alpha; GIF maps alpha to a transparency index instead
#: (see :func:`_to_single_gif_frame`); PDF pages are always RGB (T-021,
#: ADR-17: PDF cannot carry transparency, PRD FR-03 background compositing).
FLATTEN_TARGETS: frozenset[str] = frozenset({"JPEG", "BMP", "PDF"})


@dataclass
class ConvertOptions:
    """Conversion options (ARCHITECTURE.md section 4).

    ``recursive``/``force``/``overwrite``/``frames`` are batch/CLI concerns
    kept here so the CLI layer fills a single options object: same-format
    conversion without ``force`` is rejected by the single-file CLI path
    (T-007) and skipped per file inside ``run_batch`` (T-009).
    ``pdf_merge`` (T-021) switches the PDF batch flow to one merged
    multi-page document; it is meaningless for any other target format.
    The eight FR-15 scan switches (T-024, v1.9) feed the scanops pipeline;
    ``orient`` keeps the CLI spelling (``"auto"/"90"/"180"/"270"``) and
    ``brightness``/``contrast`` keep ``"auto"`` or a manual ``-100..100``
    integer exactly as the parser validated them.  ``dpi``/``src_dpi``
    (T-025, v1.9) are the FR-14 target/source DPI: positive integers in
    1..2400 as the CLI validated them; ``dpi`` is ``None`` (no DPI step)
    unless explicitly set, and ``src_dpi`` overrides the source's metadata.
    ``ocr`` / ``ocr_lang`` / ``ocr_model_dir`` (T-028, FR-16/ADR-22) add an
    invisible text layer to PDF output only (``--ocr`` with any other target
    raises :class:`ParamError`).
    ``pdf_page`` (T-GUI-14, FR-29/AC-45) selects a zero-based page of a PDF
    source to rasterize via :func:`imgconv.core.pdfimport.render_pdf_page`;
    the CLI never sets it (``None`` keeps the existing image decode path).
    ``phone_optimize`` (T-GUI-19, FR-31/ADR-41) enables the phone-photo
    optimisation sub-pipeline inside ``apply_scan_pipeline``; it is set by
    the GUI only and the CLI never sets it (FR-15 parameters and the 64
    switch combinations stay unchanged).
    """

    quality: int = 85
    lossless: bool = False
    bg: tuple[int, int, int] = (255, 255, 255)
    recursive: bool = True
    force: bool = False
    overwrite: bool = False
    frames: Literal["first", "all"] = "first"
    svg_scale: float = 1.0
    pdf_merge: bool = False
    dpi: int | None = None
    src_dpi: int | None = None
    perspective: bool = False
    orient: str | None = None
    deskew: bool = False
    trim: bool = False
    brightness: int | str | None = None
    contrast: int | str | None = None
    grayscale: bool = False
    bw: bool = False
    phone_optimize: bool = False
    ocr: bool = False
    ocr_lang: str = "ch"
    ocr_model_dir: Path | None = None
    pdf_page: int | None = None


@dataclass
class FileRecord:
    """Outcome of converting a single file (ARCHITECTURE.md section 4).

    ``out_size`` is the byte size of the written file (0 when nothing was
    written); ``duration_ms`` covers the whole pipeline including failures.
    ``steps`` (T-024, FR-15) carries the scan-pipeline step records when
    any FR-15 switch is enabled (``None`` otherwise); with
    ``--frames all`` it describes frame 001, the record's ``dst``.
    ``src_dpi_default`` (T-025, FR-14) holds the platform fallback DPI when
    ``--dpi`` ran and the source's DPI came from the fallback instead of
    metadata or ``--src-dpi`` -- the report states the assumed value
    instead of silently baking it in (ADR-18; ``None`` otherwise).
    ``ocr_status`` / ``ocr_chars`` (T-028, FR-16) record the OCR outcome
    (``"applied"`` / ``"ocr-empty"`` / ``"failed"`` and the recognised
    character count; ``None`` / ``0`` when ``--ocr`` was not enabled).
    """

    src: Path
    dst: Path
    status: Literal["success", "failed", "skipped"]
    reason: str = ""
    duration_ms: int = 0
    out_size: int = 0
    steps: list[ScanStep] | None = None
    src_dpi_default: int | None = None
    ocr_status: Literal["applied", "ocr-empty", "failed"] | None = None
    ocr_chars: int = 0


def _elapsed_ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


#: Formats whose encoder writes DPI metadata from the save params (T-025,
#: ARCHITECTURE v1.9 "DPI 元数据写入"): PNG (``pHYs``), JPEG (JFIF density),
#: TIFF (``XResolution``/``YResolution``); WEBP is passed the pair too (the
#: container has no standard DPI field -- Pillow accepts and ignores it,
#: T-025 delivery note).  BMP/GIF have no DPI field: the pair is never added
#: for them, the pixel resample alone happens (AC-22).
_DPI_METADATA_TARGETS = frozenset({"JPEG", "PNG", "TIFF", "WEBP"})


def _save_params(fmt: str, opts: ConvertOptions) -> dict[str, Any]:
    """Translate ConvertOptions into encoder params for *fmt*.

    ``quality`` applies to the lossy encoders (JPEG/WEBP); ``lossless``
    switches WEBP to lossless output (PRD 4.2: the two are mutually
    exclusive).  PNG/TIFF/BMP are lossless formats and take no quality.
    With ``--dpi`` (T-025, FR-14) the target DPI rides the save params:
    a ``dpi`` pair for the metadata-capable formats, ``resolution`` for
    PDF (page physical size = pixels / dpi) and ``dpi`` for SVG (carried
    by the embedded PNG, ADR-18).
    """
    params: dict[str, Any] = {}
    if fmt == "JPEG":
        params["quality"] = opts.quality
    elif fmt == "WEBP":
        if opts.lossless:
            params["lossless"] = True
        else:
            params["quality"] = opts.quality
    if opts.dpi is not None:
        if fmt in _DPI_METADATA_TARGETS:
            params["dpi"] = (opts.dpi, opts.dpi)
        elif fmt == "PDF":
            params["resolution"] = float(opts.dpi)
        elif fmt == "SVG":
            params["dpi"] = int(opts.dpi)
    return params


def decode_image(src: Path, opts: ConvertOptions) -> Image.Image:
    """Decode *src*, routing PDF pages and SVG markup to their rasterizers.

    With ``opts.pdf_page`` set (T-GUI-14, FR-29/AC-45) the zero-based PDF
    page is rendered by :func:`imgconv.core.pdfimport.render_pdf_page` (RGB,
    white background, ``info["dpi"]`` = effective DPI); the CLI never sets
    ``opts.pdf_page``.  Otherwise the single decode entry shared by
    ``convert_one`` and :func:`iter_pdf_pages` so both flows see identical
    behaviour: Pillow first; a ``DecodeError`` is re-checked against the
    content sniff and rasterised as SVG (``opts.svg_scale``) when the file
    sniffs as SVG, otherwise the error propagates.  ``opts.svg_scale``
    therefore only ever reaches SVG input (PRD 4.2: accepted and ignored
    otherwise).
    """
    if opts.pdf_page is not None:
        return pdfimport.render_pdf_page(Path(src), opts.pdf_page)
    try:
        return load_image(src)
    except DecodeError:
        if detect_format(src) == "SVG":
            return rasterize_svg(src, scale=opts.svg_scale)
        raise


def _prepare_rgb_page(img: Image.Image, opts: ConvertOptions) -> tuple[Image.Image, list[ScanStep]]:
    """EXIF orientation -> colour normalisation -> scan pipeline -> flatten.

    The chain every PDF page runs (T-021); the scan pipeline (T-024,
    section 3 step 4) sits between colour normalisation and the alpha
    flattening so geometric corrections see the alpha channel (FR-15).
    """
    img = apply_exif_orientation(img)
    img = normalize_color_mode(img)
    img, steps = apply_scan_pipeline(img, opts)
    if img.mode in ALPHA_MODES:
        img = flatten_alpha(img, opts.bg)
    return img, steps


def _iter_prepared_pages(
    src: Path, opts: ConvertOptions
) -> Iterator[tuple[Image.Image, list[ScanStep]]]:
    """Yield ``(page, steps)`` for *src* (internal; ``iter_pdf_pages`` drops steps).

    One page per image; an animated source contributes its first frame
    unless ``opts.frames == "all"``, in which case every frame becomes a
    page in frame order.  Decoding is lazy so the ``--pdf-merge`` flow
    validates without images resident and re-decodes page by page (NFR-02).
    With ``--dpi`` (T-025) each page is resampled to the target DPI after
    the transparency strategy (section 3 step 6, pixels / target-DPI page
    physical size in the merged document, ADR-18); the source DPI is
    resolved once per source file.
    """
    img = decode_image(src, opts)
    src_dpi = resolve_src_dpi(img, opts.src_dpi)[0] if opts.dpi is not None else None

    def _finish(page: Image.Image, steps: list[ScanStep]) -> tuple[Image.Image, list[ScanStep]]:
        return _apply_dpi_step(page, opts, src_dpi), steps

    if opts.frames == "all" and is_animated(img):
        for frame in extract_frames(img):
            yield _finish(*_prepare_rgb_page(frame, opts))
        return
    if is_animated(img):
        img = extract_first_frame(img)
    yield _finish(*_prepare_rgb_page(img, opts))


def iter_pdf_pages(src: Path, opts: ConvertOptions) -> Iterator[Image.Image]:
    """Decode *src* and yield its PDF pages as prepared RGB images (T-021).

    Section 4 contract wrapper around :func:`_iter_prepared_pages` (T-024):
    the scan pipeline runs per page before flattening, the step records
    are dropped here -- the merge flow keeps them via the internal
    generator so ``FileRecord.steps`` can report them per source file.
    """
    for page, _steps in _iter_prepared_pages(src, opts):
        yield page


def prepare_page(src: Path, opts: ConvertOptions) -> tuple[Image.Image, list[ScanStep]]:
    """Return the final raster and step records for *src*'s first frame (T-GUI-00).

    Section 4 GUI contract (v1.12): the complete preprocessing chain for a
    single source's first frame -- ``decode_image`` -> EXIF orientation ->
    colour normalisation -> ``apply_scan_pipeline`` (the FR-15 switches of
    *opts*) -> alpha compositing onto ``opts.bg`` -> ``resolve_src_dpi`` /
    ``resample_to_dpi`` when ``opts.dpi`` is set (``opts.src_dpi`` passed
    through).  Reuses :func:`_iter_prepared_pages` (no second preprocessing
    chain), so the returned pixels and step records are identical to the
    CLI's single-page PDF/merged page for the same source and options.

    ``opts.frames`` is ignored: only the first frame of an animated source
    is returned even when it is ``"all"``.  No GIF quantisation, no file
    writes and no OCR are performed; the caller may close the returned image
    when done (NFR-02).
    """
    page_opts = opts if opts.frames == "first" else replace(opts, frames="first")
    pages = _iter_prepared_pages(Path(src), page_opts)
    try:
        return next(pages)
    finally:
        pages.close()


def _to_single_gif_frame(img: Image.Image) -> Image.Image:
    """Prepare one frame for a GIF target: quantise + transparency mapping.

    Alpha-bearing images are quantised to 255 colours plus a transparency
    index (alpha below 128 becomes transparent, TASKS.md T-003); opaque
    images get the full 256-colour adaptive palette (ADR-03).
    """
    if img.mode in ALPHA_MODES:
        return apply_gif_transparency(img)
    return quantize_to_palette(img)


def _apply_dpi_step(img: Image.Image, opts: ConvertOptions, src_dpi: int | None) -> Image.Image:
    """Section 3 step 6 (T-025, ADR-18): resample to the target DPI.

    A no-op pass-through when ``--dpi`` is not set.  *src_dpi* is the
    caller's pre-resolved source DPI (:func:`resolve_src_dpi`); a ``None``
    value falls back to resolving it from *img* so direct callers cannot
    accidentally skip the step.
    """
    if opts.dpi is None:
        return img
    if src_dpi is None:
        src_dpi = resolve_src_dpi(img, opts.src_dpi)[0]
    return resample_to_dpi(img, src_dpi, opts.dpi)


def _run_pdf_ocr(
    img: Image.Image, dst: Path, opts: ConvertOptions
) -> tuple[Literal["applied", "ocr-empty"], int]:
    """Section 3 step 7 (T-028, FR-16/ADR-22): OCR the final raster + overlay.

    *img* is the exact post-scan, post-alpha-flattening, post-DPI-resample
    raster embedded into the Pillow PDF page, so the recognised pixel
    coordinates map 1:1 onto the image layer.  An empty result writes a
    valid empty text layer and reports ``"ocr-empty"`` (never a failure).
    """
    engine = get_ocr_engine(opts.ocr_lang, opts.ocr_model_dir)
    boxes = engine.recognize(img)
    dpi = float(opts.dpi) if opts.dpi is not None else 72.0
    page_size_pt = (img.width * 72.0 / dpi, img.height * 72.0 / dpi)
    add_invisible_text_layer(dst, page_size_pt, boxes, (img.width, img.height))
    return ("applied" if boxes else "ocr-empty"), sum(len(box.text) for box in boxes)


def _save_single_frame(
    img: Image.Image, dst: Path, fmt: str, opts: ConvertOptions, src_dpi: int | None = None
) -> tuple[list[ScanStep] | None, Literal["applied", "ocr-empty"] | None, int]:
    """Run the shared single-frame pipeline for one image (T-013 refactor).

    EXIF orientation -> colour normalisation -> scan pipeline (T-024,
    section 3 step 4: geometry keeps alpha) -> transparency strategy (step
    5: flatten for JPEG/BMP/PDF, kept alpha otherwise) -> DPI resample
    (step 6, T-025: the last interpolation) -> GIF quantisation / save ->
    invisible OCR text layer for PDF (step 7, T-028: ``--ocr`` only).
    For a GIF target the DPI step runs *before* the colour strategy: the
    alpha binarisation and the palette derivation both see the final
    pixels (``基于最终像素派生调色板``, ADR-18).  Used by the classic
    first-frame path and by every exported frame of ``--frames all``, so
    both modes share exactly one preprocessing chain.  *src_dpi* is the
    caller's pre-resolved source DPI (``--frames all`` frames share the
    source file's value).  Returns ``(steps, ocr_status, ocr_chars)`` --
    the FR-15 step records (``None`` when no FR-15 switch is enabled) and
    the FR-16 OCR outcome (``None`` / ``0`` without ``--ocr``).
    """
    img = apply_exif_orientation(img)
    img = normalize_color_mode(img)
    img, steps = apply_scan_pipeline(img, opts)
    if fmt == "GIF":
        img = _apply_dpi_step(img, opts, src_dpi)
        img = _to_single_gif_frame(img)
    else:
        if fmt in FLATTEN_TARGETS and img.mode in ALPHA_MODES:
            img = flatten_alpha(img, opts.bg)
        img = _apply_dpi_step(img, opts, src_dpi)
    save_image(img, dst, fmt, _save_params(fmt, opts))
    ocr_status: Literal["applied", "ocr-empty"] | None = None
    ocr_chars = 0
    if opts.ocr and fmt == "PDF":
        ocr_status, ocr_chars = _run_pdf_ocr(img, dst, opts)
    return steps or None, ocr_status, ocr_chars


def _export_all_frames(
    img: Image.Image,
    src: Path,
    dst: Path,
    fmt: str,
    opts: ConvertOptions,
    started: float,
    src_dpi: int | None = None,
) -> FileRecord:
    """Export every frame of an animated source as ``<stem>_frameNNN.<ext>`` (T-013).

    Frames come from :func:`imgconv.core.gifops.extract_frames` (ARCHITECTURE
    v1.1 contract: independent loaded copies; the closed-file image is
    re-opened once via ``img.filename``, within the ADR-08 budget) -- no
    second frame-walking implementation exists.  ``<stem>`` follows the
    (conflict-resolved) target stem, so a ``_1`` disambiguation suffix from
    T-010 carries over to the whole frame group.  The record's ``dst`` points
    at frame 001 and ``out_size`` sums every written frame.  The FR-15 scan
    pipeline (T-024) runs per frame (``--frames all`` 逐帧); ``steps``
    describes frame 001, matching the record's ``dst``.  The DPI step
    (T-025) also applies per frame, every frame sharing the source file's
    resolved *src_dpi*; with ``--ocr -f pdf`` (T-028) each exported frame
    PDF gets its own invisible text layer (frame 001's outcome is reported).
    """
    frames = extract_frames(img)
    first_dst = dst.with_name(f"{dst.stem}_frame001{dst.suffix}")
    total_size = 0
    first_steps: list[ScanStep] | None = None
    ocr_status: Literal["applied", "ocr-empty"] | None = None
    ocr_chars = 0
    for index, frame in enumerate(frames, start=1):
        frame_dst = dst.with_name(f"{dst.stem}_frame{index:03d}{dst.suffix}")
        steps, frame_ocr_status, frame_ocr_chars = _save_single_frame(
            frame, frame_dst, fmt, opts, src_dpi
        )
        if index == 1:
            first_steps = steps
            ocr_status = frame_ocr_status
            ocr_chars = frame_ocr_chars
        total_size += frame_dst.stat().st_size
    return FileRecord(
        src=src,
        dst=first_dst,
        status="success",
        duration_ms=_elapsed_ms(started),
        out_size=total_size,
        steps=first_steps,
        ocr_status=ocr_status,
        ocr_chars=ocr_chars,
    )


def convert_one(src: Path, dst: Path, fmt: str, opts: ConvertOptions) -> FileRecord:
    """Convert the single image at *src* to *fmt* and write it to *dst*.

    Pipeline (ARCHITECTURE.md section 3): safe decode -> EXIF orientation ->
    colour normalisation -> scan pipeline (T-024, FR-15; geometry keeps
    alpha) -> transparency strategy per target (step 5, after the scan
    pipeline) -> DPI resample (step 6, T-025, FR-14: last interpolation,
    ``--dpi`` only) -> parameter-table save.

    - Transparency is flattened onto ``opts.bg`` for alpha-less targets
      (JPEG/BMP/PDF); PNG/WEBP/TIFF keep their alpha channel.  PDF pages are
      single-page RGB documents (T-021, ADR-17).
    - GIF targets: an animated source contributes its first frame unless the
      source is a GIF too; colour data is adaptively quantised and alpha is
      mapped to a transparency index (threshold 128).  GIF -> GIF re-encodes
      every frame via ``save_all`` (ADR-04/NFR-07, no silent frame loss).
    - ``--dpi`` (T-025, FR-14): the source DPI is resolved once per file
      (:func:`resolve_src_dpi` -- ``--src-dpi`` > metadata > platform
      fallback) and :func:`resample_to_dpi` runs as the final step before
      quantisation/save; target DPI metadata rides the save params
      (PNG/JPEG/WEBP/TIFF), the PDF ``resolution`` or the SVG container's
      embedded PNG.  A fallback source is reported through
      ``FileRecord.src_dpi_default`` (never silent, ADR-18).  With
      ``--frames all`` every frame resamples (same source DPI); SVG input
      counts as metadata-less.
    - Same-format conversions run directly here; ``--force`` enforcement
      belongs to the CLI layer (T-007) -- except that ``--dpi`` lifts the
      same-format skip entirely (ADR-11 v1.5 exception, AC-23: the batch and
      CLI guards decide, not this function).
    - *fmt* accepts CLI spellings (``"jpg"``) via the saver's alias map.
    - SVG input (T-020, ADR-15): when Pillow cannot decode the source and the
      content sniffs as SVG, :func:`imgconv.core.svgops.rasterize_svg` takes
      over (RGBA, intrinsic size * ``opts.svg_scale``, width 1024 default).
      Non-SVG decode failures keep raising (decode routing shared with
      :func:`iter_pdf_pages` via :func:`decode_image`).
    - SVG output (T-022, ADR-16): every bitmap input becomes an SVG
      container embedding a lossless PNG
      (:func:`imgconv.core.svgops.save_svg_container`); an SVG source with
      an SVG target takes the byte-level passthrough
      (:func:`imgconv.core.svgops.passthrough_svg`, NFR-09) instead.
      ``--force`` gating happens in the CLI/batch layers like every
      same-format conversion; ``quality``/``lossless``/``bg``/``svg_scale``
      cannot participate in a byte copy -- and neither can ``--dpi``
      (accepted and ignored there, like the FR-15 switches).
    - ``opts.frames == "all"`` (T-013): an animated source (multi-frame GIF,
      multi-page TIFF) is exported frame by frame as ``<stem>_frameNNN.<ext>``
      via :func:`_export_all_frames`; a static source converts normally,
      identical to ``frames="first"``.
    - ``opts.ocr`` (T-028, FR-16/ADR-22): valid only for PDF targets (any
      other target raises ``ParamError`` as the core usage-error guard).
      After the scan pipeline, alpha flattening and DPI resample, the final
      raster is recognised once via the shared ``OcrEngine`` and an
      invisible ``3 Tr`` text layer is incrementally appended to the PDF;
      empty recognition succeeds with ``ocr_status="ocr-empty"`` while
      model/inference errors (``OcrError``) become a failed ``FileRecord``.
      Without ``--ocr`` the PDF path is byte-identical to the FR-12 baseline.

    Never raises for conversion errors: any ``ImageConvError`` becomes
    ``FileRecord(status="failed")`` with ``str(exc)`` as the reason (except
    the ``ParamError`` usage guard above).
    """
    started = time.perf_counter()
    src = Path(src)
    dst = Path(dst)
    fmt = normalize_format(fmt)
    if opts.ocr and fmt != "PDF":
        raise ParamError(dst, "--ocr requires -f pdf")
    steps: list[ScanStep] | None = None
    ocr_status: Literal["applied", "ocr-empty"] | None = None
    ocr_chars = 0
    src_dpi: int | None = None
    src_dpi_default: int | None = None
    try:
        if fmt == "SVG" and detect_format(src) == "SVG":
            # SVG -> SVG (T-022, ADR-16/NFR-09): byte-level passthrough, no
            # rasterise-and-repack.  Only --force reaches this branch -- the
            # CLI (T-007) and batch (T-009) same-format guards reject/skip
            # un-forced attempts first (v1.9: --dpi lifts the skip, but the
            # byte copy cannot resample; a DPI-motivated SVG->SVG rerun
            # needs no --force and lands here as a faithful byte copy).
            # A byte copy has no parameters: svg_scale/quality/lossless/bg/
            # scan switches/--dpi cannot participate (accepted and ignored).
            passthrough_svg(src, dst)
        else:
            img = decode_image(src, opts)  # SVG fallback routed inside (ADR-15)
            animated = is_animated(img)  # closed-file safe (re-opens when needed)
            if opts.dpi is not None:
                # Resolve once per file (ADR-18 three-level judgement);
                # every frame/page of this source shares the value.
                src_dpi, is_default = resolve_src_dpi(img, opts.src_dpi)
                if is_default:
                    src_dpi_default = src_dpi
            if opts.frames == "all" and animated:
                return _export_all_frames(img, src, dst, fmt, opts, started, src_dpi)
            if (
                fmt == "GIF"
                and (img.format or "").upper() == "GIF"
                and not (scan_enabled(opts) or opts.dpi is not None)
            ):
                # GIF -> GIF: faithful re-encode, every frame preserved.
                # Any pixel-changing switch (FR-15 or --dpi) leaves this
                # path: resampling P-mode frames needs the RGB detour of
                # the per-frame branch below.
                save_gif(extract_frames(img), dst, save_all=True)
            else:
                if fmt == "GIF" and (img.format or "").upper() == "GIF":
                    # GIF -> GIF with pixel-changing switches active (T-024
                    # FR-15 / T-025 --dpi): each frame runs the scan
                    # pipeline and the DPI resample, then the standard GIF
                    # colour strategy (alpha binarisation + quantisation on
                    # the final pixels) -- the frames stay multi-frame via
                    # save_all (ADR-04).
                    first_steps = None
                    prepared: list[Image.Image] = []
                    for index, frame in enumerate(extract_frames(img), start=1):
                        frame = apply_exif_orientation(frame)
                        frame = normalize_color_mode(frame)
                        frame, frame_steps = apply_scan_pipeline(frame, opts)
                        frame = _apply_dpi_step(frame, opts, src_dpi)
                        if index == 1:
                            first_steps = frame_steps or None
                        prepared.append(_to_single_gif_frame(frame))
                    save_gif(prepared, dst, save_all=True)
                    steps = first_steps
                else:
                    if animated:
                        img = extract_first_frame(img)
                    steps, ocr_status, ocr_chars = _save_single_frame(img, dst, fmt, opts, src_dpi)
    except ImageConvError as exc:
        return FileRecord(
            src=src,
            dst=dst,
            status="failed",
            reason=str(exc),
            duration_ms=_elapsed_ms(started),
            ocr_status="failed" if opts.ocr else None,
        )
    return FileRecord(
        src=src,
        dst=dst,
        status="success",
        duration_ms=_elapsed_ms(started),
        out_size=dst.stat().st_size,
        steps=steps,
        src_dpi_default=src_dpi_default,
        ocr_status=ocr_status,
        ocr_chars=ocr_chars,
    )
