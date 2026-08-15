"""Disk-backed thumbnail/poster cache for the filmstrip.

ffmpeg frame grabs and filesystem probes run on a private pool. The GUI thread
only receives a finished QImage. Cache lives under ``<catalog_dir>/cache/thumbs``.
Originals are read-only.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtGui import QImage

from triage.fsutil import path_is_file_quick
from triage.still_preview import load_image
from triage.tools import resolve_ffmpeg, run_hidden

POSTER_PX = 176  # larger than the 88px tile so HiDPI/resize does not re-render
POSTER_TIMEOUT_SEC = 8.0  # drop stalled ffmpeg rather than hold a pool slot
MAX_POSTER_THREADS = 3  # private pool; do not starve scan/peaks/crop
CACHE_CAP_BYTES = 200 * 1024 * 1024
_PRUNE_TARGET_RATIO = 0.8  # prune below cap so we are not pruning every launch
_TOUCH_INTERVAL_SEC = 24 * 3600  # LRU age via mtime; once a day is enough

KIND_IMAGE = "image"
KIND_POSTER = "poster"
KIND_PROBE = "probe"


def poster_cache_dir(catalog_dir: Path | str) -> Path:
    return Path(catalog_dir) / "cache" / "thumbs"


def cache_key(
    path: str | Path,
    file_size: int | None,
    date_modified: float | None,
    offset_ms: int | None = None,
) -> str:
    """Identity of one poster: path + stat + segment in-point.

    ``offset_ms`` keeps a virtual segment from colliding with its parent file,
    which shares the same path and stat.
    """
    size = "" if file_size is None else str(int(file_size))
    mtime = "" if date_modified is None else str(int(date_modified))  # whole seconds; copy jitter
    offset = "" if offset_ms is None else str(int(offset_ms))
    raw = f"{str(path).lower()}|{size}|{mtime}|{offset}"
    return hashlib.sha1(raw.encode("utf-8", "surrogatepass")).hexdigest()


def poster_seek_sec(
    duration_sec: float | None, in_ms: int | None = None
) -> float:
    """Pick a frame that is unlikely to be slate, fade-in, or black.

    Segments start at their in-point; whole files go a little way in.
    """
    if in_ms is not None:
        return max(0.0, in_ms / 1000.0)
    if not duration_sec or duration_sec <= 0:
        return 0.0
    if duration_sec <= 2.0:
        return 0.0
    return min(duration_sec * 0.1, 60.0)  # cap seek; no need to wander into a feature


def build_poster_args(
    ffmpeg_bin: str, src: Path | str, out: Path | str, seek_sec: float, size: int
) -> list[str]:
    """ffmpeg argv for one scaled, center-cropped JPEG frame.

    ``-ss`` before ``-i`` is an input seek (fast, keyframe-accurate) — exact
    framing does not matter for a thumbnail.
    """
    args = [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
    if seek_sec > 0:
        args += ["-ss", f"{seek_sec:.3f}"]
    args += [
        "-i",
        str(src),
        "-frames:v",
        "1",
        "-an",
        "-sn",
        "-dn",
        "-vf",
        (
            f"scale={size}:{size}:force_original_aspect_ratio=increase,"
            f"crop={size}:{size}"
        ),
        "-q:v",
        "4",
        "-f",
        "mjpeg",
        str(out),
    ]
    return args


def render_poster(
    src: Path,
    dest: Path,
    *,
    seek_sec: float,
    size: int = POSTER_PX,
    timeout_sec: float = POSTER_TIMEOUT_SEC,
    ffmpeg_bin: str | None = None,
) -> bool:
    """Grab one frame into ``dest``. Worker threads only — this blocks.

    Writes to a sibling temp file and renames, so a killed ffmpeg (timeout,
    app exit) can never leave a half-JPEG that later reads as a valid cache hit.
    """
    binary = ffmpeg_bin or resolve_ffmpeg()
    if not binary:
        return False
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    tmp = dest.with_name(f"{dest.stem}.{os.getpid()}.tmp.jpg")
    args = build_poster_args(binary, src, tmp, seek_sec, size)
    try:
        proc = run_hidden(
            args,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        ok = proc.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0
        if ok:
            os.replace(tmp, dest)
        return ok
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def prune_cache(
    cache_dir: Path, cap_bytes: int = CACHE_CAP_BYTES
) -> int:
    """Drop least-recently-used posters until the cache fits. Returns bytes freed.

    Worker threads only. Cache loss is always safe: the poster is regenerated.
    """
    try:
        entries = [
            (p, p.stat()) for p in cache_dir.glob("*.jpg") if p.is_file()
        ]
    except OSError:
        return 0
    total = sum(st.st_size for _, st in entries)
    if total <= cap_bytes:
        return 0
    target = int(cap_bytes * _PRUNE_TARGET_RATIO)
    entries.sort(key=lambda pair: pair[1].st_mtime)
    freed = 0
    for path, st in entries:
        if total - freed <= target:
            break
        try:
            path.unlink()
        except OSError:
            continue
        freed += st.st_size
    return freed


def _touch(path: Path) -> None:
    """Stamp last-use for the LRU, skipping churn on already-fresh entries."""
    try:
        if time.time() - path.stat().st_mtime < _TOUCH_INTERVAL_SEC:
            return
        os.utime(path, None)
    except OSError:
        pass


@dataclass(frozen=True)
class ThumbRequest:
    """One tile's worth of work, fully resolved on the GUI thread."""

    key: str
    path: str
    kind: str
    generation: int
    seek_sec: float = 0.0


class _ThumbSignals(QObject):
    # generation, key, QImage | None, available
    done = Signal(int, str, object, bool)


class _ThumbJob(QRunnable):
    """Probe → cache read → render → cache write, all off the GUI thread."""

    def __init__(
        self,
        request: ThumbRequest,
        cache_dir: Path | None,
        signals: _ThumbSignals,
    ) -> None:
        super().__init__()
        self.request = request
        self.cache_dir = cache_dir
        self.signals = signals
        self.setAutoDelete(True)

    def run(self) -> None:
        req = self.request
        image: QImage | None = None
        available = True
        try:
            available = path_is_file_quick(req.path)
            # Offline: badge only. Never touch ffmpeg, even if a stale poster is cached.
            if not available:
                self.signals.done.emit(req.generation, req.key, None, False)
                return
            if req.kind == KIND_PROBE:
                self.signals.done.emit(req.generation, req.key, None, True)
                return
            cached = self._cache_path()
            if cached is not None and cached.is_file():
                hit = QImage(str(cached))  # not load_image: truncated cache must re-render
                if not hit.isNull():
                    _touch(cached)
                    self.signals.done.emit(req.generation, req.key, hit, True)
                    return
            image = self._produce(cached)
        except Exception:  # noqa: BLE001
            image = None
        self.signals.done.emit(req.generation, req.key, image, available)

    def _cache_path(self) -> Path | None:
        if self.cache_dir is None or self.request.kind == KIND_PROBE:
            return None
        return self.cache_dir / f"{self.request.key}.jpg"

    def _produce(self, cached: Path | None) -> QImage | None:
        req = self.request
        src = Path(req.path)
        if req.kind == KIND_POSTER:
            if cached is None or not render_poster(
                src, cached, seek_sec=req.seek_sec
            ):
                return None
            rendered = QImage(str(cached))
            return None if rendered.isNull() else rendered
        image = load_image(src)
        if image is None or image.isNull():
            return None
        scaled = _square(image, POSTER_PX)
        if scaled is not None and cached is not None:
            _save_jpeg(scaled, cached)
        return scaled


def _square(image: QImage | None, size: int) -> QImage | None:
    """Scale + center-crop to ``size``×``size``. Safe on a worker thread."""
    if image is None or image.isNull():
        return None
    scaled = image.scaled(
        size, size, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation
    )
    if scaled.isNull():
        return None
    x = max(0, (scaled.width() - size) // 2)
    y = max(0, (scaled.height() - size) // 2)
    return scaled.copy(x, y, size, size)


def _save_jpeg(image: QImage, dest: Path) -> None:
    """Atomic cache write; a failure just means a re-decode next launch."""
    tmp = dest.with_name(f"{dest.stem}.{os.getpid()}.tmp.jpg")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not image.save(str(tmp), "JPEG", 88):
            return
        os.replace(tmp, dest)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


class _PruneJob(QRunnable):
    def __init__(self, cache_dir: Path) -> None:
        super().__init__()
        self.cache_dir = cache_dir
        self.setAutoDelete(True)

    def run(self) -> None:
        try:
            prune_cache(self.cache_dir)
        except Exception:  # noqa: BLE001
            pass


class ThumbnailService(QObject):
    """Async tile images on a private pool, with a disk cache per catalog.

    Callers bump :meth:`new_generation` whenever the tile list is rebuilt and
    ignore results carrying a stale generation, so a fast scroll or filter
    change cannot repaint tiles that no longer exist.
    """

    # generation, key, QImage | None, available
    ready = Signal(int, str, object, bool)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(MAX_POSTER_THREADS)
        self._cache_dir: Path | None = None
        self._generation = 0
        self._inflight: set[str] = set()
        self._signals = _ThumbSignals(self)
        self._signals.done.connect(self._on_done)

    @property
    def generation(self) -> int:
        return self._generation

    def new_generation(self) -> int:
        """Invalidate outstanding results and return the new token."""
        self._generation += 1
        self._inflight.clear()
        return self._generation

    def set_cache_dir(self, catalog_dir: Path | str | None) -> None:
        """Point the disk cache at a catalog folder (None disables it)."""
        self._cache_dir = (
            None if catalog_dir is None else poster_cache_dir(catalog_dir)
        )
        self.new_generation()
        if self._cache_dir is not None:
            self._pool.start(_PruneJob(self._cache_dir))

    def request(self, requests: Iterable[ThumbRequest]) -> int:
        """Enqueue tile work, skipping keys already in flight. Returns count."""
        started = 0
        for req in requests:
            if req.generation != self._generation:
                continue
            if req.key in self._inflight:
                continue
            self._inflight.add(req.key)
            self._pool.start(_ThumbJob(req, self._cache_dir, self._signals))
            started += 1
        return started

    def shutdown(self, msec: int = 3000) -> None:
        self.new_generation()
        self._pool.clear()
        self._pool.waitForDone(msec)

    def _on_done(
        self, generation: int, key: str, image: object, available: bool
    ) -> None:
        self._inflight.discard(key)
        if generation != self._generation:
            return
        self.ready.emit(generation, key, image, available)
