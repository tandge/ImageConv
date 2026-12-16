"""ImageConv command-line entry point (T-007 single file, T-009 batch wiring).

Implements the PRD 4.2 argument surface and both flows (ARCHITECTURE.md
sections 3/5/6/9):

- exit codes (ARCHITECTURE.md section 6): 0 all success or all skipped,
  2 parameter/usage errors, 3 the (single) file failed, the input path is
  missing, or every file in the batch failed; the batch codes come from
  :func:`aggregate_batch_exit_code` (T-011);
- single-file: same-format conversion requires ``--force`` (enforced in the
  CLI layer, per T-005); batch: same-format files are skipped per file
  unless ``--force`` (decided inside ``run_batch`` via ``opts.force``);
- directory input runs the batch pipeline (T-009); ``--frames all`` (T-013)
  exports every frame of an animated source (multi-frame GIF / multi-page
  TIFF) as ``<原名>_frameNNN.<ext>``; static images convert normally;
- ``--pdf-merge`` (T-021, FR-12): with ``-f pdf`` and directory input the
  batch produces one merged multi-page PDF (pages in filename order, ADR-17)
  instead of per-file documents; the summary line and ``--report`` state the
  merged path and page count.  ``--pdf-merge`` with any other format is a
  parameter error (exit 2); on single-file input it is accepted and behaves
  as a plain single-page conversion (a merge of one); ``-q``/``--lossless``
  are accepted and ignored for PDF output (PRD 4.2);
- ``--report <path>`` (T-012, FR-07) writes the batch JSON report (UTF-8,
  ``ensure_ascii=False``, indent 2); without it only the console summary
  (:meth:`BatchReport.summary`) is printed.  A report write failure is
  handled as a FileSystemError (exit 3), never a crash;
- the eight FR-15 scan switches (T-024: ``--perspective`` / ``--orient`` /
  ``--deskew`` / ``--trim`` / ``--brightness`` / ``--contrast`` /
  ``--grayscale`` / ``--bw``) opt into the scanops pipeline in ADR-19
  order; ``--orient`` takes an enum, ``--brightness``/``--contrast`` take
  ``auto`` or a -100..100 integer (out of range is a parameter error,
  exit 2; bare flags mean ``auto``).  All of them are accepted and ignored
  for SVG byte passthrough and apply per file/frame/page in every flow.
- ``--dpi`` / ``--src-dpi`` (T-025, FR-14/ADR-18): positive integers in
  1..2400 (out of range is a parameter error, exit 2).  ``--dpi``
  resamples every file/frame/page to the target DPI (LANCZOS, target
  pixels = source x target/source) and writes the DPI metadata where the
  target format carries it (PNG/JPG/WEBP/TIFF save params, PDF page
  resolution, SVG embedded PNG; BMP/GIF resample pixels only); the source
  DPI comes from ``--src-dpi`` > source metadata > platform fallback
  (Windows/Linux 96, macOS 72), and a fallback is reported in the JSON
  (``src_dpi_default``) instead of silently assumed.  ``--dpi`` also lifts
  the same-format default skip (ADR-11 v1.5 exception, AC-23); for the
  SVG byte passthrough it is accepted and ignored like every other
  parameter.
- ``--ocr`` / ``--ocr-lang`` / ``--ocr-model-dir`` (T-028, FR-16/ADR-22):
  ``-f pdf --ocr`` recognises the final raster after scan + flatten + DPI
  resample and appends an invisible ``3 Tr`` text layer (works with
  ``--pdf-merge`` via cached PNG snapshots); ``--ocr`` with any other
  target or an unknown ``--ocr-lang`` is a parameter error (exit 2);
  ``--ocr-lang`` / ``--ocr-model-dir`` without ``--ocr`` are accepted and
  ignored.  Empty recognition succeeds with ``ocr_status="ocr-empty"``.
- FR-17 / ADR-23 (T-029): after parameter/constraint validation and before
  dispatching either flow, ``convert`` prints :data:`COPYRIGHT_NOTICE` once
  to stderr (stdout summaries and ``--report`` JSON stay machine-clean);
  ``--version`` prints the version line plus the notice to stdout, and
  ``--help`` renders it verbatim as the parser epilog (stdout).
- stdout/stderr are reconfigured to UTF-8 at entry, before
  :func:`build_parser` (ARCHITECTURE.md section 9, Windows console).

The CLI layer only composes core building blocks (ADR-01): argument parsing
and exit-code mapping live here, all conversion work happens in core.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from imgconv import COPYRIGHT_NOTICE, __version__
from imgconv.core.batch import run_batch
from imgconv.core.converter import ConvertOptions, convert_one
from imgconv.core.errors import FileSystemError, ImageConvError
from imgconv.core.loader import detect_format
from imgconv.core.report import BatchReport
from imgconv.core.saver import normalize_format

__all__ = ["CLI_FORMATS", "aggregate_batch_exit_code", "build_parser", "main"]

#: Exit codes (ARCHITECTURE.md section 6): 0 all-success/all-skipped,
#: 1 partial failure, 2 parameter errors, 3 all-failed or fatal (e.g. the
#: input path does not exist).  Batch runs pick 0/1/3 via
#: :func:`aggregate_batch_exit_code`.
EXIT_SUCCESS = 0
EXIT_PARTIAL_FAILURE = 1
EXIT_PARAM_ERROR = 2
EXIT_FILE_FAILED = 3

#: Target formats accepted on the command line (PRD 4.2, lowercase CLI
#: spellings; ``jpg`` is normalised to JPEG by the saver, ``svg`` wraps
#: into an ADR-16 container and ``pdf`` goes through pdfops (T-021)).
CLI_FORMATS: tuple[str, ...] = ("bmp", "png", "jpg", "webp", "tiff", "gif", "svg", "pdf")

_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _quality(value: str) -> int:
    """argparse type for ``--quality``: integer in 1..100 (TASKS.md T-007)."""
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"quality must be an integer, got {value!r}") from None
    if not 1 <= number <= 100:
        raise argparse.ArgumentTypeError(f"quality must be in 1..100, got {number}")
    return number


def _hex_color(value: str) -> tuple[int, int, int]:
    """argparse type for ``--bg``: 6 hex digits (``FFFFFF``/``#FFFFFF``)."""
    text = value.removeprefix("#")
    if len(text) != 6 or any(char not in _HEX_DIGITS for char in text):
        raise argparse.ArgumentTypeError(
            f"invalid background colour {value!r}: expected 6 hex digits, e.g. FFFFFF"
        )
    number = int(text, 16)
    return (number >> 16, (number >> 8) & 0xFF, number & 0xFF)


def _svg_scale(value: str) -> float:
    """argparse type for ``--svg-scale``: positive float (TASKS.md T-020)."""
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"svg-scale must be a number, got {value!r}") from None
    if number <= 0:
        raise argparse.ArgumentTypeError(f"svg-scale must be positive, got {number}")
    return number


def _tone_value(value: str) -> int | str:
    """argparse type for ``--brightness``/``--contrast`` (T-024, FR-15).

    ``auto`` (case-insensitive) passes through as the string ``"auto"``;
    anything else must be an integer in -100..100 (PRD 4.2, ARCHITECTURE
    section 6 -- out of range is a parameter error, exit 2).  ``0`` is the
    documented "confirmed no adjustment" value.
    """
    if value.strip().lower() == "auto":
        return "auto"
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"must be 'auto' or an integer in -100..100, got {value!r}"
        ) from None
    if not -100 <= number <= 100:
        raise argparse.ArgumentTypeError(f"must be in -100..100, got {number}")
    return number


def _dpi_value(value: str) -> int:
    """argparse type for ``--dpi``/``--src-dpi`` (T-025, FR-14, ADR-18).

    Both flags share the same domain: a positive integer in 1..2400 (PRD
    4.2 v1.5, ARCHITECTURE section 6 -- out of range is a parameter error,
    exit 2).
    """
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"dpi must be an integer, got {value!r}") from None
    if not 1 <= number <= 2400:
        raise argparse.ArgumentTypeError(f"dpi must be in 1..2400, got {number}")
    return number


def build_parser() -> argparse.ArgumentParser:
    """Build the imgconv argument parser (PRD 4.2 parameter table)."""
    parser = argparse.ArgumentParser(
        prog="imgconv",
        description="ImageConv: image format converter (bmp/jpg/png/webp/tiff/gif/svg/pdf).",
        epilog=COPYRIGHT_NOTICE,
        # FR-17 / AC-32 (T-029): keep the epilog verbatim on one line instead
        # of letting the default 80-column formatter wrap the notice.
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="store_true", help="show version and exit")
    parser.add_argument("-i", "--input", help="输入图片文件或目录(必填;目录走批量模式)")
    parser.add_argument("-o", "--output", help="输出目录(必填;输出文件名为 <源文件名>.<格式>)")
    parser.add_argument(
        "-f",
        "--format",
        choices=CLI_FORMATS,
        help="目标格式(必填): bmp/png/jpg/webp/tiff/gif/svg/pdf",
    )
    parser.add_argument(
        "-q",
        "--quality",
        type=_quality,
        default=85,
        metavar="1-100",
        help="JPG/WEBP 有损压缩质量,默认 85",
    )
    parser.add_argument(
        "--lossless", action="store_true", help="WEBP 无损模式(启用后忽略 --quality)"
    )
    parser.add_argument(
        "--bg",
        type=_hex_color,
        default=(255, 255, 255),
        metavar="HEX",
        help="透明合成背景色,6 位十六进制如 FFFFFF,默认 FFFFFF",
    )
    parser.add_argument("--force", action="store_true", help="同格式也强制重编码")
    parser.add_argument("--overwrite", action="store_true", help="覆盖已存在的输出文件")
    parser.add_argument(
        "--report",
        metavar="PATH",
        help="将批量报告(JSON)写入指定路径;未指定时仅输出控制台汇总",
    )
    parser.add_argument(
        "--frames",
        choices=("first", "all"),
        default="first",
        help="多帧输入处理:first=仅首帧;all=逐帧导出为 <原名>_frameNNN.<ext>",
    )
    parser.add_argument(
        "--svg-scale",
        type=_svg_scale,
        default=1.0,
        metavar="FLOAT",
        help="SVG 栅格化缩放倍数(仅对 SVG 输入生效),正数,默认 1.0",
    )
    parser.add_argument(
        "--pdf-merge",
        action="store_true",
        help="将本次任务全部成功图片按文件名排序合并为单个多页 PDF(仅 -f pdf 时有效)",
    )
    parser.add_argument(
        "--ocr",
        action="store_true",
        help="输出原图+不可见可搜索文字层的双层 PDF(仅 -f pdf 时有效,FR-16)",
    )
    parser.add_argument(
        "--ocr-lang",
        choices=("ch", "en"),
        default="ch",
        help="OCR 识别语言:ch=中英文(默认),en=英文;未加 --ocr 时接受但不生效",
    )
    parser.add_argument(
        "--ocr-model-dir",
        type=Path,
        default=None,
        metavar="PATH",
        help="本地离线 OCR 模型目录(det.onnx/cls.onnx/rec.onnx/dict.txt);缺省用用户缓存",
    )
    parser.add_argument(
        "--dpi",
        type=_dpi_value,
        default=None,
        metavar="1-2400",
        help="输出 DPI(1-2400):目标像素=源×目标÷源(LANCZOS 重采样)并按格式写入 DPI 元数据;"
        "指定后同格式不再默认跳过",
    )
    parser.add_argument(
        "--src-dpi",
        type=_dpi_value,
        default=None,
        metavar="1-2400",
        help="源 DPI 覆盖(1-2400);未指定时取源元数据,无元数据按平台兜底(Win/Linux 96、macOS 72)",
    )
    parser.add_argument(
        "--perspective",
        action="store_true",
        help="扫描矫正:透视校正(检测文档四角并拉正;检测失败则跳过该项)",
    )
    parser.add_argument(
        "--orient",
        choices=("auto", "90", "180", "270"),
        metavar="MODE",
        help="扫描矫正:方向自动检测(auto)或固定旋转 90/180/270 度",
    )
    parser.add_argument(
        "--deskew",
        action="store_true",
        help="扫描矫正:倾斜纠偏(检测倾斜角并回正,限 ±20 度,超限跳过该项)",
    )
    parser.add_argument(
        "--trim",
        action="store_true",
        help="扫描矫正:裁除四周暗边(按暗像素占比逐行/列裁剪)",
    )
    parser.add_argument(
        "--brightness",
        nargs="?",
        const="auto",
        default=None,
        type=_tone_value,
        metavar="auto|-100..100",
        help="扫描矫正:亮度,auto=检测到偏暗/偏亮才保守校正,或手动 -100..100(0=不调整)",
    )
    parser.add_argument(
        "--contrast",
        nargs="?",
        const="auto",
        default=None,
        type=_tone_value,
        metavar="auto|-100..100",
        help="扫描矫正:对比度,auto=检测到低对比才保守校正,或手动 -100..100(0=不调整)",
    )
    parser.add_argument(
        "--grayscale",
        action="store_true",
        help="扫描矫正:输出 8-bit 灰度图",
    )
    parser.add_argument(
        "--bw",
        action="store_true",
        help="扫描矫正:输出 1-bit 黑白图(Otsu 阈值;与 --grayscale 同用时优先)",
    )
    parser.add_argument(
        "-r",
        "--recursive",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="递归处理子目录(默认开启);--no-recursive 仅处理第一层(批量模式)",
    )
    return parser


def _reconfigure_stdio() -> None:
    """Force UTF-8 console output (ARCHITECTURE.md section 9, Windows console)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, OSError, ValueError):
            pass  # replaced/closed streams (e.g. pytest capture) keep their defaults


def aggregate_batch_exit_code(report: BatchReport) -> int:
    """Map one batch report onto the process exit code (ARCHITECTURE.md section 6).

    Pure function so the aggregation rule is directly testable (T-011):
    0 when nothing failed (all success, all skipped, or an empty plan),
    3 when every file failed, 1 for anything in between (partial failure).
    Fatal conditions outside the report -- the input path not existing --
    are handled by the caller returning ``EXIT_FILE_FAILED`` directly;
    parameter errors (exit 2) never reach this function.
    """
    if report.failed_count == 0:
        return EXIT_SUCCESS
    if report.failed_count == report.total:
        return EXIT_FILE_FAILED
    return EXIT_PARTIAL_FAILURE


def _write_report(report: BatchReport, report_path: str) -> int:
    """Write *report* as the JSON document to *report_path* (T-012, FR-07).

    The text is UTF-8 with ``ensure_ascii=False`` (Chinese filenames stay
    readable).  Write failures surface as FileSystemError on stderr and
    ``EXIT_FILE_FAILED`` instead of crashing; the exit-code aggregation of
    the batch itself is the caller's business.
    """
    try:
        Path(report_path).write_text(report.to_json(), encoding="utf-8")
    except OSError as exc:
        error = FileSystemError(report_path, f"cannot write report file: {exc}")
        print(f"错误:{error}", file=sys.stderr)
        return EXIT_FILE_FAILED
    return EXIT_SUCCESS


def _run_batch_flow(
    src: Path,
    out_dir: Path,
    fmt_spelling: str,
    opts: ConvertOptions,
    report_path: str | None,
) -> int:
    """Directory input: run the batch pipeline, report, map the exit code.

    The console output is exactly :meth:`BatchReport.summary` (counts line
    plus one line per failed file, T-012); with ``--report`` the JSON
    document is written afterwards (T-012).  The exit code comes from
    :func:`aggregate_batch_exit_code` (T-011): 0 when nothing failed, 1
    partial failure, 3 when every file failed.  Output names are sanitised
    (ADR-06/NFR-04); existing targets get ``_1``/``_2`` suffixes unless
    ``--overwrite`` resolves them (T-010).
    """
    try:
        report = run_batch(src, out_dir, fmt_spelling, opts)
    except ImageConvError as exc:
        print(f"错误:{exc}", file=sys.stderr)
        return EXIT_FILE_FAILED
    print(report.summary())
    if report_path is not None and _write_report(report, report_path) != EXIT_SUCCESS:
        return EXIT_FILE_FAILED
    return aggregate_batch_exit_code(report)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point; returns the process exit code (0/1/2/3).

    ``argparse`` exits (``--help`` success path, usage errors) are translated
    into the return value so tests can call ``main(argv)`` directly
    (ARCHITECTURE.md section 8).  Conversion failures never raise:
    ``convert_one`` turns every ``ImageConvError`` into a failed
    ``FileRecord``.  ``--report`` (T-012) writes the JSON report for both
    flows (a single file yields a one-record report).
    """
    # FR-17 (T-029): UTF-8 stdio must be configured before build_parser() so
    # Chinese help/copyright text never garbles on the Windows console.
    _reconfigure_stdio()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if args.version:
            print(__version__)
            print(COPYRIGHT_NOTICE)
            return EXIT_SUCCESS
        missing = [
            flag
            for flag, value in (
                ("-i/--input", args.input),
                ("-o/--output", args.output),
                ("-f/--format", args.format),
            )
            if value is None
        ]
        if missing:
            parser.error("the following arguments are required: " + ", ".join(missing))
        if args.pdf_merge and args.format != "pdf":
            # PRD 4.2 parameter constraint (ARCHITECTURE section 6): usage
            # error, exit 2 -- validated before either flow is dispatched.
            parser.error("--pdf-merge requires -f pdf")
        if args.ocr and args.format != "pdf":
            # FR-16 / AC-31 (T-028): same pre-dispatch usage-error rule.
            parser.error("--ocr requires -f pdf")
        # FR-17 / ADR-23 (T-029): print once to stderr after parameter and
        # format-constraint validation, before either flow is dispatched.
        print(COPYRIGHT_NOTICE, file=sys.stderr)
        src = Path(args.input)
        opts = ConvertOptions(
            quality=args.quality,
            lossless=args.lossless,
            bg=args.bg,
            recursive=args.recursive,
            force=args.force,
            overwrite=args.overwrite,
            frames=args.frames,
            svg_scale=args.svg_scale,
            pdf_merge=args.pdf_merge,
            dpi=args.dpi,
            src_dpi=args.src_dpi,
            perspective=args.perspective,
            orient=args.orient,
            deskew=args.deskew,
            trim=args.trim,
            brightness=args.brightness,
            contrast=args.contrast,
            grayscale=args.grayscale,
            bw=args.bw,
            ocr=args.ocr,
            ocr_lang=args.ocr_lang,
            ocr_model_dir=args.ocr_model_dir,
        )
        if src.is_dir():
            return _run_batch_flow(src, Path(args.output), args.format, opts, args.report)
        fmt = normalize_format(args.format)
        detected = detect_format(src)  # content wins over extension; None on failure
        if detected is not None and detected == fmt and not args.force and args.dpi is None:
            # ADR-11 v1.5 exception (T-025, AC-23): --dpi counts as an
            # output-parameter difference, so the same-format gate opens.
            print(f"错误:{src} 已是 {fmt} 格式;同格式重编码需加 --force", file=sys.stderr)
            return EXIT_PARAM_ERROR
        dst = Path(args.output) / f"{src.stem}.{args.format.lower()}"
        if dst.exists() and not args.overwrite:
            print(f"错误:输出文件 {dst} 已存在;覆盖写入需加 --overwrite", file=sys.stderr)
            return EXIT_PARAM_ERROR
        record = convert_one(src, dst, fmt, opts)
    except SystemExit as exc:  # argparse: --help success path / usage errors
        code = exc.code
        return code if isinstance(code, int) else 0
    if args.report is not None:
        single_report = BatchReport(records=[record])
        if _write_report(single_report, args.report) != EXIT_SUCCESS:
            return EXIT_FILE_FAILED
    if record.status != "success":
        print(f"错误:{record.reason}", file=sys.stderr)
        return EXIT_FILE_FAILED
    print(f"已转换:{record.src} -> {record.dst}({record.out_size} 字节)")
    return EXIT_SUCCESS


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
