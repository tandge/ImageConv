"""ImageConv command-line entry point.

T-001 provides only ``--version`` and ``-h/--help``; the full argument
parsing is introduced by T-007.
"""

from __future__ import annotations

import argparse

from imgconv import __version__


def build_parser() -> argparse.ArgumentParser:
    """Build the argparse parser (T-001: only ``--version``)."""
    parser = argparse.ArgumentParser(
        prog="imgconv",
        description="ImageConv: image format converter (bmp/jpg/png/webp/tiff/gif).",
    )
    parser.add_argument("--version", action="store_true", help="show version and exit")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Returns the process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.version:
        print(__version__)
        return 0
    parser.print_help()
    return 0
