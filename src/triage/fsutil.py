"""Filesystem helpers that avoid hanging the UI on offline/network drives."""

from __future__ import annotations

import threading
import time
from pathlib import Path

_cache: dict[str, tuple[bool, float]] = {}  # path → (available, monotonic_ts)
_root_cache: dict[str, tuple[bool, float]] = {}  # volume → (reachable, monotonic_ts)
_CACHE_TTL_SEC = 30.0
_DEFAULT_TIMEOUT_SEC = 0.25


def clear_availability_cache() -> None:
    _cache.clear()
    _root_cache.clear()


def invalidate_availability(*paths: str | Path) -> None:
    """Drop cached probes for paths that may have just appeared or vanished."""
    for path in paths:
        p = Path(path)
        _cache.pop(str(path), None)
        _cache.pop(str(p), None)
        _root_cache.pop(_root_key(p), None)


def _root_key(path: Path) -> str:
    return path.anchor or str(path)


def _probe_is_file(path: str, timeout: float) -> bool:
    result: list[bool | None] = [None]

    def probe() -> None:
        try:
            result[0] = Path(path).is_file()
        except OSError:
            result[0] = False

    thread = threading.Thread(target=probe, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive() or result[0] is None:
        return False
    return bool(result[0])


def _probe_exists(path: str, timeout: float) -> bool:
    result: list[bool | None] = [None]

    def probe() -> None:
        try:
            result[0] = Path(path).exists()
        except OSError:
            result[0] = False

    thread = threading.Thread(target=probe, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive() or result[0] is None:
        return False
    return bool(result[0])


def path_is_file_quick(
    path: str | Path,
    *,
    timeout: float = _DEFAULT_TIMEOUT_SEC,
    use_cache: bool = True,
) -> bool:
    """Return whether path is a file, without blocking longer than timeout.

    Hung network/SSD checks are treated as offline. A daemon thread may keep
    waiting on the OS call; we just stop waiting for it.
    """
    key = str(path)
    now = time.monotonic()
    if use_cache and key in _cache:
        available, checked = _cache[key]
        if now - checked < _CACHE_TTL_SEC:
            return available

    p = Path(key)
    root = _root_key(p)
    if use_cache and root in _root_cache:
        reachable, checked = _root_cache[root]
        if now - checked < _CACHE_TTL_SEC and not reachable:
            _cache[key] = (False, now)
            return False

    if use_cache and (root not in _root_cache or now - _root_cache[root][1] >= _CACHE_TTL_SEC):
        reachable = _probe_exists(root, timeout)
        _root_cache[root] = (reachable, now)
        if not reachable:
            _cache[key] = (False, now)
            return False

    available = _probe_is_file(key, timeout)
    if use_cache:
        _cache[key] = (available, now)
    return available


def path_volume_reachable_quick(
    path: str | Path,
    *,
    timeout: float = _DEFAULT_TIMEOUT_SEC,
    use_cache: bool = True,
) -> bool:
    """Whether the volume/root for path responds, without hanging.

    Used to tell an unplugged drive from a deleted folder on a live volume.
    """
    p = Path(path)
    root = _root_key(p)
    now = time.monotonic()
    if use_cache and root in _root_cache:
        reachable, checked = _root_cache[root]
        if now - checked < _CACHE_TTL_SEC:
            return reachable
    reachable = _probe_exists(root, timeout)
    if use_cache:
        _root_cache[root] = (reachable, now)
    return reachable
