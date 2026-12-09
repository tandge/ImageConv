"""Image loading: real-format detection and safe decoding."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, UnidentifiedImageError
from PIL.Image import DecompressionBombError

from imgconv.core.errors import DecodeError, FileSystemError, UnsupportedFormatError

__all__ = ["SUPPORTED_FORMATS", "detect_format", "load_image"]

#: Pillow format names accepted by ImageConv.
SUPPORTED_FORMATS: frozenset[str] = frozenset({"BMP", "GIF", "JPEG", "PNG", "TIFF", "WEBP"})


def detect_format(path: Path) -> str | None:
    """Return the real image format of *path*, or ``None``.

    The content wins over the file extension: a PNG stored as ``.jpg`` is
    reported as ``"PNG"``.  The returned value is Pillow's canonical format
    name (one of :data:`SUPPORTED_FORMATS`).  ``None`` means the content
    could not be identified or is not one of the supported formats.
    """
    path = Path(path)
    try:
        with Image.open(path) as img:
            fmt = img.format
    except (UnidentifiedImageError, DecompressionBombError, OSError, ValueError):
        return None
    if not fmt:
        return None
    fmt = fmt.upper()
    return fmt if fmt in SUPPORTED_FORMATS else None


def load_image(path: Path) -> Image.Image:
    """Open and fully load the image at *path*.

    Multi-frame sources (animated GIF, multi-page TIFF) are opened normally
    and their first frame is loaded; iterating the remaining frames is out of
    scope here (the caller may re-open ``img.filename`` for that).

    Raises:
        UnsupportedFormatError: The content is an image format ImageConv does
            not support.
        DecodeError: The content cannot be identified or decoded, or the
            image triggers Pillow's decompression-bomb protection.
        FileSystemError: The path does not exist or cannot be read.
    """
    path = Path(path)
    try:
        with Image.open(path) as img:
            fmt = (img.format or "").upper()
            if fmt not in SUPPORTED_FORMATS:
                raise UnsupportedFormatError(
                    path, f"unsupported image format: {img.format or 'unknown'}"
                )
            img.load()
            return img
    except UnidentifiedImageError as exc:
        raise DecodeError(path, f"cannot identify image content: {exc}") from exc
    except DecompressionBombError as exc:
        raise DecodeError(path, f"decompression bomb protection triggered: {exc}") from exc
    except (FileNotFoundError, IsADirectoryError, PermissionError) as exc:
        raise FileSystemError(path, f"cannot read file: {exc}") from exc
    except OSError as exc:
        raise DecodeError(path, f"failed to decode image: {exc}") from exc
    except ValueError as exc:
        raise DecodeError(path, f"invalid image data: {exc}") from exc
