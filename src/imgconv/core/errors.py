"""ImageConv exception hierarchy (ARCHITECTURE.md section 6).

Exit-code / handling mapping consumed by the CLI layer:

- ``ParamError`` -> exit code 2
- ``UnsupportedFormatError`` -> the file is skipped
- ``DecodeError`` / ``EncodeError`` / ``OcrError`` -> the file is marked failed
- ``FileSystemError`` -> the file is marked failed

Every error carries the offending file path (when applicable) and a
human-readable reason.
"""

from __future__ import annotations

from pathlib import Path

__all__ = [
    "ImageConvError",
    "ParamError",
    "UnsupportedFormatError",
    "DecodeError",
    "EncodeError",
    "FileSystemError",
    "OcrError",
]


class ImageConvError(Exception):
    """Base class for all ImageConv errors.

    Attributes:
        path: Offending file path, or ``None`` when not file related.
        reason: Human-readable description of what went wrong.
    """

    def __init__(self, path: Path | str | None = None, reason: str = "") -> None:
        self.path = Path(path) if path is not None else None
        self.reason = reason
        super().__init__(self._build_message())

    def _build_message(self) -> str:
        """Render ``"<path>: <reason>"``, omitting missing parts."""
        if self.path is None:
            return self.reason
        if not self.reason:
            return str(self.path)
        return f"{self.path}: {self.reason}"


class ParamError(ImageConvError):
    """Invalid command-line parameter (exit code 2)."""


class UnsupportedFormatError(ImageConvError):
    """The image format is not supported by ImageConv (the file is skipped)."""


class DecodeError(ImageConvError):
    """The image cannot be identified or decoded (the file is marked failed)."""


class EncodeError(ImageConvError):
    """The image cannot be encoded or saved (the file is marked failed)."""


class FileSystemError(ImageConvError):
    """The file cannot be read or written (the file is marked failed)."""


class OcrError(ImageConvError):
    """OCR model missing/corrupt, download failed, or inference error (FR-16).

    Mapped to per-file ``failed`` by the CLI/batch layer (ARCHITECTURE.md
    section 6, ADR-21): an OCR failure never aborts the rest of a batch.
    """
