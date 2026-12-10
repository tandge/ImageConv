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
- output names are sanitised component-wise (:func:`sanitize_filename`,
  ADR-06/NFR-04) and existing targets are disambiguated with ``_1``/``_2``
  suffixes unless ``opts.overwrite`` clears the way (:func:`resolve_conflict`).

Single-file errors never abort the batch (NFR-05 error isolation).
"""

from __future__ import annotations

import re
from pathlib import Path

from imgconv.core.converter import ConvertOptions, FileRecord, convert_one
from imgconv.core.errors import FileSystemError
from imgconv.core.loader import detect_format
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
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".png": "PNG",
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


def run_batch(input_path: Path, output_dir: Path, fmt: str, opts: ConvertOptions) -> BatchReport:
    """Batch-convert every eligible file below *input_path* (ARCHITECTURE section 3).

    Per file: extension eligibility -> content-based same-format check ->
    conflict resolution (:func:`resolve_conflict`: ``_1``/``_2`` suffixes, or
    direct overwrite with ``opts.overwrite``) -> :func:`convert_one`.  The
    input path must exist (``FileSystemError`` otherwise; for a file input
    its parent is the structure root).  *fmt* keeps the CLI spelling so
    output extensions come out as ``.jpg`` (the canonical name is derived
    only for content comparison).  The returned :class:`BatchReport` carries
    every ``FileRecord``; exit-code aggregation (partial=1 / all-failed=3) is
    the CLI's concern (final logic in T-011).
    """
    input_path = Path(input_path)
    if not input_path.exists():
        raise FileSystemError(input_path, "input path does not exist")
    input_root = input_path if input_path.is_dir() else input_path.parent
    target = normalize_format(fmt)  # canonical name, for content comparison only
    report = BatchReport()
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
        dst = resolve_conflict(dst, opts.overwrite)
        report.records.append(convert_one(src, dst, fmt, opts))
    return report
