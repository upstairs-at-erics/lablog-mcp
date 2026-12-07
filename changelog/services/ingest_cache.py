"""
Short-lived process cache for the ingest hot path.

Slug lookups and the retention singleton are read on every webhook call. Each worker keeps them for
`TTL_SECONDS` so a burst doesn't hit SQLite per request. Saving or deleting a log space or the retention
row drops the cache in this worker immediately; the other workers notice within the TTL. An unknown slug
is cached as a miss for the same interval, so a scan of bad URLs doesn't become a scan of SQLite.
"""

import threading
import time

from changelog.models import LogRetentionSetting, LogSpace

TTL_SECONDS = 5.0

_lock = threading.Lock()
_spaces = {}
_space_generation = 0
_retention = None  # (generation, expires_at, setting)
_retention_generation = 0


class CachedSpace:
    """The slug row fields ingest needs. Not a model instance, so it can't be saved by accident."""

    __slots__ = ("pk", "slug", "is_active")

    def __init__(self, pk, slug, is_active):
        self.pk = pk
        self.slug = slug
        self.is_active = bool(is_active)


def clear():
    """Drop both caches. Tests call this so one test's entries can't satisfy the next."""
    global _retention, _space_generation, _retention_generation
    with _lock:
        _spaces.clear()
        _space_generation += 1
        _retention = None
        _retention_generation += 1


def invalidate_spaces():
    global _space_generation
    with _lock:
        _spaces.clear()
        _space_generation += 1


def invalidate_retention():
    global _retention, _retention_generation
    with _lock:
        _retention = None
        _retention_generation += 1


def get_space(slug):
    """The cached space, or None when this slug has no row. Misses are cached too."""
    now = time.monotonic()
    with _lock:
        hit = _spaces.get(slug)
        if hit is not None and hit[0] > now:
            return hit[1]
        generation = _space_generation
    row = LogSpace.objects.filter(slug=slug).values_list("pk", "is_active").first()
    space = None if row is None else CachedSpace(row[0], slug, row[1])
    with _lock:
        if _space_generation == generation:
            _spaces[slug] = (time.monotonic() + TTL_SECONDS, space)
    return space


def get_retention():
    """The singleton retention row, cached. Creates it (pk=1) the first time, like `load()`."""
    global _retention
    now = time.monotonic()
    with _lock:
        if _retention is not None and _retention[1] > now:
            return _retention[2]
        generation = _retention_generation
    setting = LogRetentionSetting.load()
    with _lock:
        if _retention_generation == generation:
            _retention = (generation, time.monotonic() + TTL_SECONDS, setting)
    return setting
