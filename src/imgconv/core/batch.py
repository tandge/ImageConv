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
  ``--force`` keeps working, AC-10);
- two sources resolving to the same output path: the first converts, later
  ones are recorded as ``failed`` until T-010 adds ``_1``/``_2`` disambiguation.

Single-file errors never abort the batch (NFR-05 error isolation).
"""

from __future__ import annotations

from pathlib import Path

from imgconv.core.converter import ConvertOptions, FileRecord, convert_one
from imgconv.core.errors import FileSystemError
from imgconv.core.loader import detect_format
from imgconv.core.report import BatchReport
from imgconv.core.saver import normalize_format

__all__ = ["SUPPORTED_EXTENSIONS", "build_output_path", "run_batch", "scan_files"]

#: File extensions eligible for conversion, mapped to their canonical format
#: name (content still wins at detection time; the extension only decides
#: between "skipped" and "attempt conversion").
SUPPORTED_EXTENSIONS: dict[str, str] = {
    ".bmp": "BMP",
    ".gif": "GIF",
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".png": "PNG",
    ".tif": "TIFF",
    ".tiff": "TIFF",
    ".webp": "WEBP",
}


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
    and the extension is replaced with *fmt* (lower-case CLI spelling, e.g.
    ``jpg`` -> ``.jpg``).  Raises ``ValueError`` when *src* is not below
    *input_root* (a programming error, never user input).
    """
    rel = Path(src).relative_to(Path(input_root))
    return Path(output_dir) / rel.with_suffix("." + fmt.lower())


def run_batch(input_path: Path, output_dir: Path, fmt: str, opts: ConvertOptions) -> BatchReport:
    """Batch-convert every eligible file below *input_path* (ARCHITECTURE section 3).

    Per file: extension eligibility -> content-based same-format check ->
    naming-conflict guard -> :func:`convert_one`.  The input path must exist
    (``FileSystemError`` otherwise; for a file input its parent is the
    structure root).  *fmt* keeps the CLI spelling so output extensions come
    out as ``.jpg`` (the canonical name is derived only for content
    comparison).  The returned :class:`BatchReport` carries every
    ``FileRecord``; exit-code aggregation (partial=1 / all-failed=3) is the
    CLI's concern (final logic in T-011).
    """
    input_path = Path(input_path)
    if not input_path.exists():
        raise FileSystemError(input_path, "input path does not exist")
    input_root = input_path if input_path.is_dir() else input_path.parent
    target = normalize_format(fmt)  # canonical name, for content comparison only
    report = BatchReport()
    planned: set[Path] = set()
    for src in scan_files(input_path, opts.recursive):
        dst = build_output_path(src, input_root, output_dir, fmt)
        if src.suffix.lower() not in SUPPORTED_EXTENSIONS:
            report.records.append(
                FileRecord(
                    src=src,
                    dst=dst,
                    status="skipped",
                    reason=f"not an image or unsupported format: {src.suffix or '(no extension)'}",
                )
            )
            continue
        detected = detect_format(src)  # content wins over extension
        if detected is not None and detected == target and not opts.force:
            report.records.append(
                FileRecord(
                    src=src,
                    dst=dst,
                    status="skipped",
                    reason=f"already {target}; re-encoding requires --force",
                )
            )
            continue
        if dst in planned:
            report.records.append(
                FileRecord(
                    src=src,
                    dst=dst,
                    status="failed",
                    reason=f"output path conflict: {dst} is already produced by another file",
                )
            )
            continue
        planned.add(dst)
        report.records.append(convert_one(src, dst, fmt, opts))
    return report
