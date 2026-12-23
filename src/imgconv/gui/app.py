"""Desktop GUI entry point (ARCHITECTURE.md §10.3/§11.1; T-GUI-01).

``imgconv-gui`` maps to :func:`main`.  High-DPI rounding policy is set
before the ``QApplication`` is constructed; Qt receives only the program
name while :mod:`argparse` parses our own flags.  ``--smoke-test`` shows the
main window, asserts that the installed application icon is non-null and
closes it on the next event-loop turn, returning 0.

Right after construction the application icon is installed from the PNG
resource family via :func:`imgconv.gui.icons.load_app_icon` (T-GUI-13);
the packaged smoke test relies on that icon resource being present.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication

from imgconv.gui import icons, strings
from imgconv.gui.main_window import MainWindow

__all__ = ["configure_high_dpi", "main"]


def configure_high_dpi() -> None:
    """Use fractional/PassThrough scaling (must run before ``QApplication``)."""
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="imgconv-gui",
        description=strings.STRINGS["app.name"],
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help="show the main window, close it immediately and exit with code 0",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the desktop application; return the Qt event-loop exit code."""
    args = _parse_args(argv)
    configure_high_dpi()
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        app = existing
    else:
        app = QApplication([sys.argv[0]])
    app.setWindowIcon(icons.load_app_icon())
    app.setApplicationName(strings.STRINGS["app.name"])
    if args.smoke_test and app.windowIcon().isNull():
        raise RuntimeError("smoke test failed: QApplication.windowIcon() is null")
    window = MainWindow()
    window.show()
    if args.smoke_test:
        QTimer.singleShot(0, window.close)
    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(main())
