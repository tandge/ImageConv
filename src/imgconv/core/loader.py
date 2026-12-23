"""Image loading: real-format detection and safe decoding."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, UnidentifiedImageError
from PIL.Image import DecompressionBombError

from imgconv.core.errors import DecodeError, FileSystemError, UnsupportedFormatError
from imgconv.core.svgops import looks_like_svg

__all__ = ["SUPPORTED_FORMATS", "detect_format", "load_image", "register_heif_opener_once"]

#: Formats accepted by ImageConv.  All but SVG are Pillow format names: HEIF
#: is what the pillow-heif plugin reports for .heic/.heif files (ADR-14), and
#: SVG never reaches Pillow at all -- it is content-sniffed (ADR-15).
SUPPORTED_FORMATS: frozenset[str] = frozenset(
    {"BMP", "GIF", "HEIF", "JPEG", "PNG", "SVG", "TIFF", "WEBP"}
)

#: Pillow format names that are aliases of a supported format.  MPO (Multi-
#: Picture Object) is what phones and WeChat save for a "multi-picture JPEG":
#: the primary frame is a regular JPEG and the remaining frames are auxiliary
#: previews/depth maps.  ImageConv treats it as JPEG so such photos import and
#: convert like any other JPEG (Issue #71).
_FORMAT_ALIASES: dict[str, str] = {"MPO": "JPEG"}

#: Registration state of the pillow-heif plugin (ADR-14 idempotence guard).
_heif_registered = False


def _canonical_format(fmt: str | None) -> str:
    """Return the canonical supported format name for a Pillow format."""
    upper = (fmt or "").upper()
    return _FORMAT_ALIASES.get(upper, upper)


def register_heif_opener_once() -> None:
    """Register pillow-heif's Pillow plugin exactly once (ADR-14).

    The import is lazy and the registration idempotent: repeated calls are
    no-ops after the first success.  Without the dependency installed the
    function returns silently, so HEIC files fail later as :class:`DecodeError`
    (FR-08: the file becomes ``failed``, the process never crashes at import).
    """
    global _heif_registered
    if _heif_registered:
        return
    try:
        import pillow_heif
    except ImportError:
        return
    pillow_heif.register_heif_opener()
    _heif_registered = True


def detect_format(path: Path) -> str | None:
    """Return the real image format of *path*, or ``None``.

    The content wins over the file extension: a PNG stored as ``.jpg`` is
    reported as ``"PNG"``.  The returned value is the canonical format name
    (one of :data:`SUPPORTED_FORMATS`) -- Pillow's own name for bitmaps, or
    ``"SVG"`` for content that sniffs as SVG markup (Pillow cannot identify
    SVG, ADR-15).  ``None`` means the content could not be identified or is
    not one of the supported formats.
    """
    path = Path(path)
    register_heif_opener_once()  # ADR-14: HEIC/HEIF needs the pillow-heif plugin
    try:
        with Image.open(path) as img:
            fmt = img.format
    except (UnidentifiedImageError, DecompressionBombError, OSError, ValueError):
        # Pillow cannot identify SVG (ADR-15): a content sniff decides, so
        # SVG markup wins over the file extension just like bitmap formats.
        return "SVG" if looks_like_svg(path) else None
    if not fmt:
        return None
    fmt = _canonical_format(fmt)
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
    register_heif_opener_once()  # ADR-14: HEIC/HEIF needs the pillow-heif plugin
    try:
        with Image.open(path) as img:
            fmt = _canonical_format(img.format)
            if fmt not in SUPPORTED_FORMATS:
                raise UnsupportedFormatError(
                    path, f"unsupported image format: {img.format or 'unknown'}"
                )
            img.load()
            # Expose the canonical format (e.g. MPO -> JPEG) so downstream
            # format checks see the same name detect_format reported.
            img.format = fmt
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
