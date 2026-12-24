"""Thumbnail request, LRU cache and background pipeline (ARCHITECTURE.md §10.6).

``ThumbnailManager`` accepts thumbnail requests from the grid/delegate layer,
deduplicates in-flight work per ``(uid, state_token, dpr_bucket)``, runs
:class:`~imgconv.gui.workers.ThumbTask` on a dedicated bounded ``QThreadPool``
(at most two concurrent decodes) and writes results into a bounded LRU cache
of ``QPixmap`` thumbnails.  The worker returns a thread-safe ``QImage``; the
main thread converts it to ``QPixmap`` and refreshes the view (Qt widgets and
pixmaps are never touched off the GUI thread).

Cache keys match §10.6: source view ``(uid, "source", dpr_bucket)`` and
processed view ``(uid, state_rev, dpr_bucket)``.  The cache is bounded by both
entry count and estimated byte size (``width * height * 4 * dpr**2``); both
limits are injectable for tests.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable
from typing import Any

from PySide6.QtCore import QObject, QThreadPool, Signal
from PySide6.QtGui import QPixmap

from imgconv.gui.models import ItemStatus, opts_from_params
from imgconv.gui.workers import (
    THUMB_POOL_MAX_THREADS,
    TaskSignals,
    ThumbResult,
    ThumbTask,
)

__all__ = [
    "THUMBNAIL_CACHE_MAX_BYTES",
    "THUMBNAIL_CACHE_MAX_ITEMS",
    "THUMBNAIL_MAX_EDGE",
    "ThumbnailManager",
    "dpr_bucket",
    "opts_from_params",
]

#: Logical longest edge of a generated thumbnail (ARCHITECTURE.md §10.6).
THUMBNAIL_MAX_EDGE = 400
#: LRU bound: at most 256 entries ...
THUMBNAIL_CACHE_MAX_ITEMS = 256
#: ... or 64 MB of estimated QPixmap bytes, whichever hits first.
THUMBNAIL_CACHE_MAX_BYTES = 64 * 1024 * 1024

SOURCE_TOKEN = "source"
CacheKey = tuple[object, object, object]


def dpr_bucket(dpr: float) -> float:
    """Quantise a device pixel ratio to a stable cache bucket (>= 1.0)."""
    value = float(dpr)
    if value <= 0:
        return 1.0
    return max(1.0, round(value * 4.0) / 4.0)


class ThumbnailManager(QObject):
    """Bounded thumbnail cache and background ``thumb_pool`` dispatcher."""

    #: ``uid, state_rev, QPixmap`` (main thread).
    thumbnail_ready = Signal(str, int, object)
    #: ``uid, state_rev, error message`` (main thread).
    thumbnail_failed = Signal(str, int, str)
    #: ``uid, state_rev`` on both success and failure (paint refresh hint).
    thumbnail_changed = Signal(str, int)
    #: ``uid, state_rev, render_status, render_error`` for PDF page items
    #: (T-GUI-14, FR-29): pending -> loading -> ready/failed.
    render_status_changed = Signal(str, int, str, str)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        max_items: int = THUMBNAIL_CACHE_MAX_ITEMS,
        max_bytes: int = THUMBNAIL_CACHE_MAX_BYTES,
        max_edge: int = THUMBNAIL_MAX_EDGE,
        max_threads: int = THUMB_POOL_MAX_THREADS,
        pool: QThreadPool | None = None,
    ) -> None:
        super().__init__(parent)
        self._max_items = max(0, int(max_items))
        self._max_bytes = max(0, int(max_bytes))
        self._max_edge = max(1, int(max_edge))
        self.thumb_pool = pool if pool is not None else QThreadPool(self)
        threads = max(1, min(int(max_threads), THUMB_POOL_MAX_THREADS))
        self.thumb_pool.setMaxThreadCount(threads)
        self._cache: OrderedDict[CacheKey, QPixmap] = OrderedDict()
        self._cache_bytes = 0
        self._pending: dict[CacheKey, ThumbTask] = {}
        self._failed: dict[CacheKey, str] = {}
        #: uid -> (state token: "source" | state_rev int, state_rev)
        self._latest: dict[str, tuple[object, int]] = {}
        #: uid -> PDF page item tracked for render_status updates (FR-29).
        self._items: dict[str, Any] = {}
        self._signals = TaskSignals(self)
        self._signals.finished.connect(self._on_task_finished)
        task_started = getattr(self._signals, "task_started", None)
        if task_started is not None:
            task_started.connect(self._on_task_started)

    # --- configuration / introspection ------------------------------------

    @property
    def pool(self) -> QThreadPool:
        """Alias for the dedicated thumbnail thread pool."""
        return self.thumb_pool

    @property
    def cache(self) -> OrderedDict[CacheKey, QPixmap]:
        """Live LRU mapping (least-recently-used first)."""
        return self._cache

    @property
    def cache_size(self) -> int:
        return len(self._cache)

    @property
    def cache_bytes(self) -> int:
        return self._cache_bytes

    @property
    def max_items(self) -> int:
        return self._max_items

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def max_edge(self) -> int:
        return self._max_edge

    @property
    def pending_keys(self) -> set[CacheKey]:
        return set(self._pending)

    @property
    def failed_keys(self) -> set[CacheKey]:
        return set(self._failed)

    def pending_count(self) -> int:
        return len(self._pending)

    def cache_count(self) -> int:
        return len(self._cache)

    def is_pending(self, item_or_key: Any, dpr: float | None = None) -> bool:
        key = self._as_key(item_or_key, dpr)
        return key in self._pending

    def is_failed(self, item_or_key: Any, dpr: float | None = None) -> bool:
        key = self._as_key(item_or_key, dpr)
        return key in self._failed

    # --- cache keys --------------------------------------------------------

    @staticmethod
    def dpr_bucket(dpr: float) -> float:
        return dpr_bucket(dpr)

    @staticmethod
    def is_source_item(item: Any) -> bool:
        """True when *item* renders the untouched source (original view)."""
        params = getattr(item, "params", None)
        status = getattr(item, "status", ItemStatus.ORIGINAL)
        status_value = getattr(status, "value", status)
        return params is None and status_value == ItemStatus.ORIGINAL.value

    @staticmethod
    def source_key(uid: str, dpr: float = 1.0) -> CacheKey:
        return (str(uid), SOURCE_TOKEN, dpr_bucket(dpr))

    @staticmethod
    def processed_key(uid: str, state_rev: int, dpr: float = 1.0) -> CacheKey:
        return (str(uid), int(state_rev), dpr_bucket(dpr))

    def key_for(self, item: Any, dpr: float | None = None) -> CacheKey:
        bucket = dpr_bucket(1.0 if dpr is None else dpr)
        uid = str(getattr(item, "uid"))
        if self.is_source_item(item):
            return (uid, SOURCE_TOKEN, bucket)
        return (uid, int(getattr(item, "state_rev", 0)), bucket)

    def _as_key(self, item_or_key: Any, dpr: float | None = None) -> CacheKey:
        if isinstance(item_or_key, tuple):
            return item_or_key
        return self.key_for(item_or_key, dpr)

    # --- cache reads -------------------------------------------------------

    def get(self, item_or_key: Any, dpr: float | None = None) -> QPixmap | None:
        """Return the cached pixmap for *item_or_key* (LRU hit refresh)."""
        key = self._as_key(item_or_key, dpr)
        pixmap = self._cache.get(key)
        if pixmap is not None:
            self._cache.move_to_end(key)
        return pixmap

    def lookup(self, item_or_key: Any, dpr: float | None = None) -> QPixmap | None:
        return self.get(item_or_key, dpr)

    def pixmap_for(self, item_or_key: Any, dpr: float | None = None) -> QPixmap | None:
        """Cache-only lookup used by the Delegate ``paint`` (never decodes)."""
        return self.get(item_or_key, dpr)

    cache_get = get
    lookup_pixmap = get

    # --- PDF render status (T-GUI-14, FR-29) -------------------------------

    @staticmethod
    def _is_pdf_page_item(item: Any) -> bool:
        return getattr(item, "pdf_page", None) is not None

    def _remember_pdf_item(self, item: Any) -> None:
        if self._is_pdf_page_item(item):
            self._items[str(getattr(item, "uid"))] = item

    def _set_render_status(self, uid: str, status: str, error: str = "") -> None:
        """Update a PDF page item's render lifecycle and notify the grid.

        Only items carrying ``pdf_page`` are mutated; regular image items
        keep their default ``ready`` state.  Emits
        :attr:`render_status_changed` only when the status or error changes.
        """
        item = self._items.get(str(uid))
        if item is None or not self._is_pdf_page_item(item):
            return
        new_error = (error or "") if status == "failed" else None
        if (
            getattr(item, "render_status", "ready") == status
            and getattr(item, "render_error", None) == new_error
        ):
            return
        item.render_status = status
        item.render_error = new_error
        state_rev = int(getattr(item, "state_rev", 0))
        self.render_status_changed.emit(str(uid), state_rev, status, new_error or "")

    def _on_task_started(self, key: object) -> None:
        """Mark a queued PDF page source render as ``loading`` (main thread)."""
        if not isinstance(key, tuple) or len(key) != 3:
            return
        if self._pending.get(key) is None:
            return
        uid = str(key[0])
        latest = self._latest.get(uid)
        if latest is None or latest[0] != key[1]:
            return
        if key[1] == SOURCE_TOKEN:
            self._set_render_status(uid, "loading")

    # --- requests ----------------------------------------------------------

    def request(
        self,
        item: Any,
        dpr: float | None = None,
        *,
        force: bool = False,
    ) -> QPixmap | None:
        """Return a cached pixmap or enqueue one background decode.

        A cache hit refreshes the LRU position and returns immediately.  A
        duplicate in-flight/queued request for the same cache key is ignored
        (dedup).  Changing ``state_rev``/restoring invalidates stale processed
        entries for the uid while keeping the source key for instant restore.
        PDF page items additionally follow ``pending -> loading -> ready/failed``
        through :attr:`render_status_changed` (T-GUI-14, FR-29).
        """
        uid = str(getattr(item, "uid"))
        bucket = dpr_bucket(1.0 if dpr is None else dpr)
        if self.is_source_item(item):
            token: object = SOURCE_TOKEN
            key: CacheKey = (uid, SOURCE_TOKEN, bucket)
        else:
            token = int(getattr(item, "state_rev", 0))
            key = (uid, token, bucket)
        state_rev = int(getattr(item, "state_rev", 0))
        self._remember_pdf_item(item)

        previous = self._latest.get(uid)
        if previous is None or previous[0] != token:
            self._prune_uid_tokens(uid, keep_token=token)
        self._latest[uid] = (token, state_rev)

        pixmap = self.get(key)
        if pixmap is not None:
            self._set_render_status(uid, "ready")
            return pixmap
        if key in self._pending:
            return None
        if force:
            self._failed.pop(key, None)
        elif key in self._failed:
            if key[1] == SOURCE_TOKEN:
                self._set_render_status(uid, "failed", self._failed[key])
            return None

        if key[1] == SOURCE_TOKEN:
            self._set_render_status(uid, "pending")
        processed = not self.is_source_item(item)
        task = ThumbTask(
            uid=uid,
            state_rev=state_rev,
            source_path=getattr(item, "source_path"),
            params=getattr(item, "params", None),
            processed=processed,
            dpr=bucket,
            max_edge=self._max_edge,
            cache_key=key,
            signals=self._signals,
            item=item,
        )
        self._pending[key] = task
        self.thumb_pool.start(task)
        return None

    request_thumbnail = request
    request_item = request

    def request_all(self, items: Iterable[Any], dpr: float | None = None) -> None:
        for item in items:
            self.request(item, dpr)

    def store_processed(
        self, uid: str, state_rev: int, image: Any, dpr: float = 1.0
    ) -> QPixmap | None:
        """Write a worker-generated processed thumbnail into the cache.

        ``ProcessTask`` returns the processed thumbnail ``QImage`` together
        with ``item_done`` so the main thread can cache it under
        ``(uid, state_rev, dpr_bucket)`` before applying the model result;
        the grid's immediate refresh then hits the cache and never triggers
        a second decode (ARCHITECTURE.md §10.6).  Must be called on the GUI
        thread (creates a ``QPixmap``).
        """
        uid = str(uid)
        state_rev = int(state_rev)
        bucket = dpr_bucket(dpr)
        key = (uid, state_rev, bucket)
        if image is None:
            return None
        if isinstance(image, QPixmap):
            pixmap = QPixmap(image)
        else:
            is_null = getattr(image, "isNull", None)
            if callable(is_null) and is_null():
                return None
            pixmap = QPixmap.fromImage(image)
        if pixmap.isNull():
            return None
        pixmap.setDevicePixelRatio(bucket)
        token: object = state_rev
        self._prune_uid_tokens(uid, keep_token=token)
        self._latest[uid] = (token, state_rev)
        self._pending.pop(key, None)
        self._failed.pop(key, None)
        self._put_cache(key, pixmap)
        self.thumbnail_ready.emit(uid, state_rev, pixmap)
        self.thumbnail_changed.emit(uid, state_rev)
        return pixmap

    # --- result handling (main thread) ------------------------------------

    @staticmethod
    def estimate_bytes(pixmap: QPixmap) -> int:
        """Estimate ``QPixmap`` logical bytes as ``w*h*4*dpr^2`` (§10.6)."""
        dpr = float(pixmap.devicePixelRatio() or 1.0)
        return max(1, int(round(pixmap.width() * pixmap.height() * 4.0 * dpr * dpr)))

    def _remove_cache_key(self, key: CacheKey) -> None:
        pixmap = self._cache.pop(key, None)
        if pixmap is not None:
            self._cache_bytes = max(0, self._cache_bytes - self.estimate_bytes(pixmap))

    def _put_cache(self, key: CacheKey, pixmap: QPixmap) -> None:
        if self._max_items <= 0 or self._max_bytes <= 0:
            return
        self._remove_cache_key(key)
        self._cache[key] = pixmap
        self._cache.move_to_end(key)
        self._cache_bytes += self.estimate_bytes(pixmap)
        while self._cache and (
            len(self._cache) > self._max_items or self._cache_bytes > self._max_bytes
        ):
            old_key = next(iter(self._cache))
            self._remove_cache_key(old_key)

    def _on_task_finished(self, result: object) -> None:
        """Slot invoked on the GUI thread when a ``ThumbTask`` completes."""
        if not isinstance(result, ThumbResult) or result.key is None:
            return
        key = result.key
        task = self._pending.pop(key, None)
        if task is None:
            return  # cleared uid or stale request
        uid = result.uid
        latest = self._latest.get(uid)
        error = result.error
        if error is None and (result.image is None or result.image.isNull()):
            error = "empty thumbnail image"
        if latest is None or latest[0] != key[1]:
            # Stale state_rev / removed item: never cache the stale result,
            # but a source PDF page render still settles its render_status.
            if key[1] == SOURCE_TOKEN:
                if error is not None:
                    self._set_render_status(uid, "failed", error)
                else:
                    self._set_render_status(uid, "ready")
            return
        if error is not None:
            self._failed[key] = error
            self.thumbnail_failed.emit(uid, result.state_rev, error)
            self.thumbnail_changed.emit(uid, result.state_rev)
            if key[1] == SOURCE_TOKEN:
                self._set_render_status(uid, "failed", error)
            return
        assert result.image is not None
        pixmap = QPixmap.fromImage(result.image)
        if pixmap.isNull():
            message = "could not create thumbnail pixmap"
            self._failed[key] = message
            self.thumbnail_failed.emit(uid, result.state_rev, message)
            self.thumbnail_changed.emit(uid, result.state_rev)
            if key[1] == SOURCE_TOKEN:
                self._set_render_status(uid, "failed", message)
            return
        pixmap.setDevicePixelRatio(result.dpr)
        self._failed.pop(key, None)
        self._put_cache(key, pixmap)
        self.thumbnail_ready.emit(uid, result.state_rev, pixmap)
        self.thumbnail_changed.emit(uid, result.state_rev)
        self._set_render_status(uid, "ready")

    # --- invalidation / cleanup -------------------------------------------

    def _prune_uid_tokens(self, uid: str, *, keep_token: object) -> None:
        def stale(key: CacheKey) -> bool:
            if key[0] != uid:
                return False
            token = key[1]
            if token == keep_token:
                return False
            if token == SOURCE_TOKEN and keep_token != SOURCE_TOKEN:
                return False  # keep source cache for instant restore
            return True

        for key in [k for k in self._cache if stale(k)]:
            self._remove_cache_key(key)
        for key in [k for k in self._pending if stale(k)]:
            self._pending.pop(key, None)
        for key in [k for k in self._failed if stale(k)]:
            self._failed.pop(key, None)

    def invalidate_processed(self, uid: str, *, keep_state_rev: int | None = None) -> int:
        """Drop processed-state keys for *uid* (optionally keeping one revision)."""
        removed = 0
        keep_token: object = SOURCE_TOKEN if keep_state_rev is None else int(keep_state_rev)

        def stale(key: CacheKey) -> bool:
            if key[0] != uid or key[1] == SOURCE_TOKEN:
                return False
            return key[1] != keep_token

        for key in [k for k in self._cache if stale(k)]:
            self._remove_cache_key(key)
            removed += 1
        for key in [k for k in self._pending if stale(k)]:
            self._pending.pop(key, None)
            removed += 1
        for key in [k for k in self._failed if stale(k)]:
            self._failed.pop(key, None)
        return removed

    def restore_source(self, uid: str) -> int:
        """Drop processed thumbnail state for *uid* while keeping source cache.

        Called before a restored item is re-requested (FR-24): processed
        cache entries, in-flight processed requests and their failure records
        are removed, and any processed ``_latest`` marker is cleared so stale
        worker results cannot win.  Source keys are preserved so the next
        ``request`` for the restored item returns the cached source pixmap
        immediately (or queues an asynchronous source rebuild on a miss).
        """
        uid = str(uid)
        removed = self.invalidate_processed(uid)
        latest = self._latest.get(uid)
        if latest is not None and latest[0] != SOURCE_TOKEN:
            self._latest.pop(uid, None)
        return removed

    def clear_uid(self, uid: str) -> int:
        """Remove every cache/dedup/failed entry for *uid* (T-GUI-12 cleanup)."""
        uid = str(uid)
        removed = 0
        for key in [k for k in self._cache if k[0] == uid]:
            self._remove_cache_key(key)
            removed += 1
        for key in [k for k in self._pending if k[0] == uid]:
            self._pending.pop(key, None)
            removed += 1
        for key in [k for k in self._failed if k[0] == uid]:
            self._failed.pop(key, None)
        self._latest.pop(uid, None)
        self._items.pop(uid, None)
        return removed

    invalidate_uid = clear_uid
    remove_uid = clear_uid
    cleanup_uid = clear_uid

    def clear(self) -> None:
        """Drop every cached thumbnail and pending/dedup record."""
        self._cache.clear()
        self._cache_bytes = 0
        self._pending.clear()
        self._failed.clear()
        self._latest.clear()
        self._items.clear()

    def shutdown(self, timeout_ms: int = 1000) -> bool:
        """Clear pending bookkeeping and wait briefly for the thumb pool."""
        self.clear()
        self.thumb_pool.clear()
        return bool(self.thumb_pool.waitForDone(int(timeout_ms)))
