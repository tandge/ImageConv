"""GIF-specific frame handling and palette quantisation (ARCHITECTURE.md section 4).

ADR-03: quantisation uses Pillow's native ``Image.quantize`` (adaptive
palette), no extra dependencies.  ADR-04/NFR-07: GIF-to-GIF re-encoding
keeps every frame via ``save_all``; frames are never silently dropped.

Note on file handles: ``loader.load_image`` closes the backing file after
decoding (ARCHITECTURE.md section 9), so frame navigation on the returned
image is impossible.  The helpers below transparently re-open
``img.filename`` when they need multi-frame access (T-002's documented
contract) and close what they opened.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from imgconv.core.errors import DecodeError, EncodeError, FileSystemError

__all__ = [
    "apply_gif_transparency",
    "extract_first_frame",
    "extract_frames",
    "is_animated",
    "quantize_to_palette",
    "save_gif",
]

#: Palette index reserved as the transparent colour.  The adaptive palette
#: gets 255 entries (0-254) so this slot always stays free.  On save Pillow
#: may compact the palette and remap the index; consumers must read it back
#: from ``info["transparency"]`` instead of assuming 255.
TRANSPARENCY_INDEX = 255

#: Pillow reports HEIC/HEIF containers as format ``"HEIF"`` (pillow-heif
#: plugin, ADR-14) and phone/WeChat multi-picture JPEGs as ``"MPO"`` (loader
#: aliases MPO to JPEG, Issue #71).  Both are always treated as single-image
#: sources: even a multi-image container (iPhone Live Photo / burst, MPO
#: auxiliary preview/depth frames) decodes to its primary image only, so
#: ``--frames all`` has no effect on them.
_SINGLE_IMAGE_FORMATS = frozenset({"HEIF", "MPO"})


def _is_single_image_container(img: Image.Image) -> bool:
    """Return True when *img* is a multi-image container treated as one image."""
    return (getattr(img, "format", "") or "").upper() in _SINGLE_IMAGE_FORMATS


def _acquire(img: Image.Image) -> tuple[Image.Image, bool]:
    """Return ``(handle, owned)`` with an open file for frame navigation.

    Images whose backing file is still open (e.g. from ``Image.open``) are
    used as-is (``owned=False``).  Closed-file images (first frames returned
    by :func:`imgconv.core.loader.load_image`) are re-opened from their
    recorded ``filename``; the caller must close the handle it receives with
    ``owned=True``.

    Raises:
        DecodeError: The source file cannot be re-opened.
    """
    if getattr(img, "fp", None) is not None:
        return img, False
    filename = getattr(img, "filename", "")
    if not filename:
        return img, False  # in-memory image: single frame, no navigation
    try:
        return Image.open(filename), True
    except (OSError, ValueError) as exc:
        raise DecodeError(filename, f"cannot re-open multi-frame source: {exc}") from exc


def is_animated(img: Image.Image) -> bool:
    """Return True when *img* carries more than one frame.

    Safe on images whose backing file has been closed: the file is re-opened
    briefly to count the frames.  In-memory images without frame support are
    reported as single-frame.  HEIC/HEIF and MPO (multi-picture JPEG)
    sources are pinned to single-frame (decode takes the primary image only,
    ``--frames`` ineffective) even though Pillow itself reports multi-image
    containers as animated.

    Raises:
        DecodeError: The source file cannot be re-opened.
    """
    if getattr(img, "fp", None) is not None:
        if _is_single_image_container(img):
            return False  # primary image only: auxiliary frames are ignored
        return bool(getattr(img, "is_animated", False))
    filename = getattr(img, "filename", "")
    if not filename:
        return False
    try:
        with Image.open(filename) as probe:
            if _is_single_image_container(probe):
                return False  # primary image only: auxiliary frames are ignored
            return bool(getattr(probe, "is_animated", False))
    except (OSError, ValueError) as exc:
        raise DecodeError(filename, f"cannot re-open multi-frame source: {exc}") from exc


def extract_first_frame(img: Image.Image) -> Image.Image:
    """Return the first frame of *img* as a standalone image.

    Closed-file sources are re-opened briefly (see :func:`_acquire`).
    Pillow composites frames to the full canvas size, so the copy always has
    the logical screen dimensions.  Single-frame images come back as a plain
    copy.
    """
    handle, owned = _acquire(img)
    try:
        if getattr(handle, "is_animated", False):
            handle.seek(0)
        return handle.copy()
    finally:
        if owned:
            handle.close()


def extract_frames(img: Image.Image) -> list[Image.Image]:
    """Return every frame of *img* as standalone images, in order.

    Each copy carries its own ``info`` (e.g. ``duration`` and, for P frames,
    ``transparency``) so re-encoding through :func:`save_gif` keeps timing
    and transparency.
    """
    handle, owned = _acquire(img)
    try:
        count = getattr(handle, "n_frames", 1)
        frames: list[Image.Image] = []
        for index in range(count):
            if count > 1 or owned:
                handle.seek(index)
            frames.append(handle.copy())
        return frames
    finally:
        if owned:
            handle.close()


def quantize_to_palette(img: Image.Image) -> Image.Image:
    """Adaptively quantise *img* to P mode with at most 256 colours (ADR-03).

    P-mode input passes through unchanged (already a <=256-colour palette).
    Everything else is converted to RGB first, so this helper is for opaque
    images; alpha-bearing input must go through :func:`apply_gif_transparency`
    instead of losing its alpha here.
    """
    if img.mode == "P":
        return img
    return img.convert("RGB").quantize(colors=256)


def apply_gif_transparency(img: Image.Image, threshold: int = 128) -> Image.Image:
    """Turn *img*'s alpha into a GIF transparency mask (P mode + index).

    The colour data is adaptively quantised to 255 palette entries and index
    255 is reserved as the transparent colour; every pixel whose alpha is
    below *threshold* is mapped to it.  The result is a P-mode image with
    ``info["transparency"]`` set, ready for GIF saving.

    Args:
        img: Input image (any mode with alpha: RGBA/LA/PA, or P carrying
            ``info["transparency"]``).
        threshold: Cut-off in ``[0, 255]``; alpha >= threshold stays opaque.
    """
    rgba = img.convert("RGBA")
    alpha = rgba.getchannel("A")
    quantized = rgba.convert("RGB").quantize(colors=TRANSPARENCY_INDEX)
    transparent = alpha.point(lambda value: 255 if value < threshold else 0)
    quantized.paste(TRANSPARENCY_INDEX, transparent)
    quantized.info["transparency"] = TRANSPARENCY_INDEX
    return quantized


def save_gif(img: Image.Image | list[Image.Image], dst: Path, save_all: bool = False) -> None:
    """Save a single frame or a frame sequence as GIF at *dst*.

    With ``save_all=True`` every frame of the sequence is written (ADR-04).
    Per-frame ``info`` (``duration``, ``transparency``, ``loop``) travels
    with the frame copies, so timing and transparency survive re-encoding.

    Args:
        img: One image, or a frame sequence; with ``save_all=False`` only the
            first frame is written.
        dst: Destination path; missing parent directories are created.
        save_all: Write all frames instead of just the first one.

    Raises:
        FileSystemError: The parent directory of *dst* cannot be created.
        EncodeError: Pillow fails to encode or write the file.
    """
    dst = Path(dst)
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise FileSystemError(dst, f"cannot create output directory: {exc}") from exc

    frames = [img] if isinstance(img, Image.Image) else list(img)
    if not frames:
        raise EncodeError(dst, "no frames to save")
    head = frames[0]
    try:
        if save_all and len(frames) > 1:
            head.save(dst, format="GIF", save_all=True, append_images=frames[1:])
        else:
            head.save(dst, format="GIF")
    except (OSError, ValueError) as exc:
        raise EncodeError(dst, f"failed to save GIF: {exc}") from exc
