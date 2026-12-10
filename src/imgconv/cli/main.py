"""ImageConv command-line entry point (T-007).

Implements the PRD 4.2 argument surface belonging to this task and the
single-file conversion flow (ARCHITECTURE.md sections 5/6/9):

- exit codes: 0 all success, 2 parameter/usage errors, 3 the (single) file
  failed or the input path is missing; code 1 (partial failure) belongs to
  the M2 batch aggregation (T-011) and is never produced here;
- same-format conversion requires ``--force`` (enforced in the CLI layer,
  not in core, per T-005);
- directory input (M2 batch, T-009) and ``--frames all`` (P1, T-013) are
  deferred and rejected with exit code 2;
- stdout/stderr are reconfigured to UTF-8 at entry (ARCHITECTURE.md
  section 9, Windows console).

The CLI layer only composes core building blocks (ADR-01): argument parsing
and exit-code mapping live here, all conversion work happens in core.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from imgconv import __version__
from imgconv.core.converter import ConvertOptions, convert_one
from imgconv.core.loader import detect_format
from imgconv.core.saver import normalize_format

__all__ = ["CLI_FORMATS", "build_parser", "main"]

#: Exit codes (ARCHITECTURE.md section 6).  ``EXIT_PARTIAL_FAILURE`` is part
#: of the mapping but unreachable in this task: partial-failure aggregation
#: is batch logic delivered by T-011.
EXIT_SUCCESS = 0
EXIT_PARTIAL_FAILURE = 1
EXIT_PARAM_ERROR = 2
EXIT_FILE_FAILED = 3

#: Target formats accepted on the command line (PRD 4.2, lowercase CLI
#: spellings; ``jpg`` is normalised to JPEG by the saver).
CLI_FORMATS: tuple[str, ...] = ("bmp", "png", "jpg", "webp", "tiff", "gif")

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


def build_parser() -> argparse.ArgumentParser:
    """Build the imgconv argument parser (PRD 4.2 parameter table)."""
    parser = argparse.ArgumentParser(
        prog="imgconv",
        description="ImageConv: image format converter (bmp/jpg/png/webp/tiff/gif).",
    )
    parser.add_argument("--version", action="store_true", help="show version and exit")
    parser.add_argument("-i", "--input", help="输入图片文件路径(必填;目录批量输入将于 M2 支持)")
    parser.add_argument("-o", "--output", help="输出目录(必填;输出文件名为 <源文件名>.<格式>)")
    parser.add_argument(
        "-f", "--format", choices=CLI_FORMATS, help="目标格式(必填): bmp/png/jpg/webp/tiff/gif"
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
        "--frames",
        choices=("first", "all"),
        default="first",
        help="多帧输入处理:first=仅首帧;all=逐帧导出(P1,暂不支持)",
    )
    return parser


def _reconfigure_stdio() -> None:
    """Force UTF-8 console output (ARCHITECTURE.md section 9, Windows console)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, OSError, ValueError):
            pass  # replaced/closed streams (e.g. pytest capture) keep their defaults


def main(argv: list[str] | None = None) -> int:
    """CLI entry point; returns the process exit code (0/2/3 in this task).

    ``argparse`` exits (``--help`` success path, usage errors) are translated
    into the return value so tests can call ``main(argv)`` directly
    (ARCHITECTURE.md section 8).  Conversion failures never raise:
    ``convert_one`` turns every ``ImageConvError`` into a failed
    ``FileRecord``.
    """
    _reconfigure_stdio()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if args.version:
            print(__version__)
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
        if args.frames == "all":
            print("错误:--frames all 暂不支持,该能力按计划在 P1 交付", file=sys.stderr)
            return EXIT_PARAM_ERROR
        src = Path(args.input)
        if src.is_dir():
            print(f"批量功能将于 M2 交付:目录输入 {src} 暂不接受,请传入单个文件", file=sys.stderr)
            return EXIT_PARAM_ERROR
        fmt = normalize_format(args.format)
        detected = detect_format(src)  # content wins over extension; None on failure
        if detected is not None and detected == fmt and not args.force:
            print(f"错误:{src} 已是 {fmt} 格式;同格式重编码需加 --force", file=sys.stderr)
            return EXIT_PARAM_ERROR
        dst = Path(args.output) / f"{src.stem}.{args.format.lower()}"
        if dst.exists() and not args.overwrite:
            print(f"错误:输出文件 {dst} 已存在;覆盖写入需加 --overwrite", file=sys.stderr)
            return EXIT_PARAM_ERROR
        opts = ConvertOptions(
            quality=args.quality,
            lossless=args.lossless,
            bg=args.bg,
            overwrite=args.overwrite,
            frames=args.frames,
        )
        record = convert_one(src, dst, fmt, opts)
    except SystemExit as exc:  # argparse: --help success path / usage errors
        code = exc.code
        return code if isinstance(code, int) else 0
    if record.status != "success":
        print(f"错误:{record.reason}", file=sys.stderr)
        return EXIT_FILE_FAILED
    print(f"已转换:{record.src} -> {record.dst}({record.out_size} 字节)")
    return EXIT_SUCCESS


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
