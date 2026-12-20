"""ImageConv desktop GUI package (T-GUI-01 skeleton).

The GUI is a thin presentation layer over :mod:`imgconv.core`; CLI and core
must never import PySide6 (ARCHITECTURE.md section 10.3).  This package
initializer intentionally imports no Qt modules so that ``import imgconv.gui``
stays cheap and free of side effects.
"""
