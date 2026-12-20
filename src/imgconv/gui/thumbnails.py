"""Thumbnail pipeline skeleton (ARCHITECTURE.md §10.6; T-GUI-01).

The bounded LRU cache and background ``ThumbTask`` wiring are delivered by
later tasks (T-GUI-03/T-GUI-04).  T-GUI-01 defines only the sizing/cache
constants and a placeholder manager so the module layout matches §10.1.
"""

from __future__ import annotations

__all__ = [
    "THUMBNAIL_CACHE_MAX_BYTES",
    "THUMBNAIL_CACHE_MAX_ITEMS",
    "THUMBNAIL_MAX_EDGE",
    "ThumbnailManager",
]

#: Logical longest edge of a generated thumbnail (ARCHITECTURE.md §10.6).
THUMBNAIL_MAX_EDGE = 400
#: LRU bound: at most 256 entries ...
THUMBNAIL_CACHE_MAX_ITEMS = 256
#: ... or 64 MB of estimated QPixmap bytes, whichever hits first.
THUMBNAIL_CACHE_MAX_BYTES = 64 * 1024 * 1024


class ThumbnailManager:
    """Placeholder for the future thumbnail request/cache manager."""
