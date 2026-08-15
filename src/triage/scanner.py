"""Discover camera video, audio, still, and caption files and collect lightweight metadata."""

from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Iterable
from typing import Callable, Iterator

from triage.captions import cues_duration_sec, parse_caption_file
from triage.db import Catalog
from triage.tools import resolve_ffprobe, run_hidden

# Lowercase; matched via Path.suffix.lower().
VIDEO_EXTENSIONS = frozenset(
    {
        ".mp4",
        ".mov",
        ".mkv",
        ".avi",
        ".mxf",
        ".mts",
        ".m2ts",
        ".webm",
    }
)

AUDIO_EXTENSIONS = frozenset(
    {
        ".wav",
        ".aif",
        ".aiff",
        ".flac",
        ".mp3",
        ".m4a",
        ".caf",
        ".ogg",
    }
)

IMAGE_EXTENSIONS = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".png",
        ".heic",
        ".tif",
        ".tiff",
    }
)

DNG_EXTENSIONS = frozenset({".dng"})  # probed separately; skipped without dims

CAPTION_EXTENSIONS = frozenset({".srt", ".vtt"})

MEDIA_EXTENSIONS = (
    VIDEO_EXTENSIONS
    | AUDIO_EXTENSIONS
    | IMAGE_EXTENSIONS
    | DNG_EXTENSIONS
    | CAPTION_EXTENSIONS
)

_PROBE_WORKERS = 4
_SCAN_COMMIT_EVERY = 50


def is_video_extension(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXTENSIONS


def is_audio_extension(path: Path) -> bool:
    return path.suffix.lower() in AUDIO_EXTENSIONS


def is_image_extension(path: Path) -> bool:
    """True for still allowlist including conditional DNG."""
    return path.suffix.lower() in IMAGE_EXTENSIONS | DNG_EXTENSIONS


def is_dng_extension(path: Path) -> bool:
    return path.suffix.lower() in DNG_EXTENSIONS


def is_caption_extension(path: Path) -> bool:
    return path.suffix.lower() in CAPTION_EXTENSIONS


def is_media_extension(path: Path) -> bool:
    return path.suffix.lower() in MEDIA_EXTENSIONS


def collect_drop_paths(paths: Iterable[Path]) -> list[Path]:
    """Keep directories and allowlisted media files; skip anything else.

    Explorer can mix files and folders in one drag. The native Open/Folder
    pickers cannot — this is the mixed-selection path.
    """
    kept: list[Path] = []
    for raw in paths:
        path = raw.expanduser()
        try:
            if path.is_dir() or (path.is_file() and is_media_extension(path)):
                kept.append(path)
        except OSError:
            continue
    return kept


def media_file_dialog_filter() -> str:
    """Qt QFileDialog filter for allowlisted media (no All files)."""
    video = " ".join(f"*{ext}" for ext in sorted(VIDEO_EXTENSIONS))
    audio = " ".join(f"*{ext}" for ext in sorted(AUDIO_EXTENSIONS))
    images = " ".join(
        f"*{ext}" for ext in sorted(IMAGE_EXTENSIONS | DNG_EXTENSIONS)
    )
    captions = " ".join(f"*{ext}" for ext in sorted(CAPTION_EXTENSIONS))
    all_media = " ".join(f"*{ext}" for ext in sorted(MEDIA_EXTENSIONS))
    return (
        f"Media ({all_media});;"
        f"Camera video ({video});;"
        f"Audio ({audio});;"
        f"Images ({images});;"
        f"Captions ({captions})"
    )


def video_file_dialog_filter() -> str:
    """Same string as media_file_dialog_filter()."""
    return media_file_dialog_filter()


@dataclass
class ScanResult:
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped: int = 0
    unsupported: int = 0
    unsupported_names: list[str] = field(default_factory=list)


def _iter_media_under_dir(root: Path) -> Iterator[Path]:
    """Yield allowlisted media under *root* with per-directory sorted order.

    Resolves *root* once; joins children without per-file ``resolve()``.
    """
    try:
        root_resolved = root.resolve()
    except OSError:
        return
    if not root_resolved.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(root_resolved):
        dirnames.sort(key=lambda s: s.lower())
        filenames.sort(key=lambda s: s.lower())
        base = Path(dirpath)
        for name in filenames:
            child = base / name
            if is_media_extension(child):
                yield child


def iter_media_files(paths: list[Path]) -> Iterator[Path]:
    """Yield allowlisted media files under *paths* (files and directory trees)."""
    seen: set[Path] = set()
    for raw in paths:
        p = raw.expanduser()
        if not p.exists():
            continue
        if p.is_file():
            if is_media_extension(p):
                try:
                    resolved = p.resolve()
                except OSError:
                    continue
                if resolved not in seen:
                    seen.add(resolved)
                    yield resolved
            continue
        if p.is_dir():
            for child in _iter_media_under_dir(p):
                if child not in seen:
                    seen.add(child)
                    yield child


def iter_video_files(paths: list[Path]) -> Iterator[Path]:
    """Yield allowlisted video files only."""
    for path in iter_media_files(paths):
        if is_video_extension(path):
            yield path


def partition_scan_inputs(
    paths: list[Path],
) -> tuple[list[Path], list[Path]]:
    """Split inputs into allowlisted media vs unsupported *explicit file* picks.

    Directory trees only contribute matching media (other files in the folder
    are not counted as unsupported). Explicit file selections that are not on
    the allowlist are returned separately so the UI can report them.
    """
    media: list[Path] = []
    unsupported: list[Path] = []
    seen: set[Path] = set()
    for raw in paths:
        p = raw.expanduser()
        if not p.exists():
            continue
        if p.is_file():
            if is_media_extension(p):
                try:
                    resolved = p.resolve()
                except OSError:
                    continue
                if resolved not in seen:
                    seen.add(resolved)
                    media.append(resolved)
            else:
                unsupported.append(p)
            continue
        if p.is_dir():
            for child in _iter_media_under_dir(p):
                if child not in seen:
                    seen.add(child)
                    media.append(child)
    return media, unsupported


def _ffprobe_bin() -> str | None:
    return resolve_ffprobe()


def _image_probe_sane(info: dict) -> bool:
    """True when a still has usable width/height (required for DNG ingest)."""
    w, h = info.get("width"), info.get("height")
    try:
        return int(w) > 0 and int(h) > 0
    except (TypeError, ValueError):
        return False


def probe_media(path: Path) -> dict:
    """Return technical fields using ffprobe when available; else filesystem only."""
    stat = path.stat()
    suffix = path.suffix.lstrip(".").lower() or None
    audio_ext = is_audio_extension(path)
    image_ext = is_image_extension(path)
    caption_ext = is_caption_extension(path)
    if caption_ext:
        cues = parse_caption_file(path)
        return {
            "file_size": stat.st_size,
            "date_created": getattr(stat, "st_ctime", None),
            "date_modified": stat.st_mtime,
            "duration_sec": cues_duration_sec(cues),
            "width": None,
            "height": None,
            "fps": None,
            "video_codec": None,
            "audio_codec": None,
            "sample_rate": None,
            "audio_channels": None,
            "container": suffix,
            "has_audio": False,
            "media_kind": "caption",
            "role": "sidecar",
        }
    if image_ext:
        default_kind = "image"
        default_has_audio: bool | None = False
    elif audio_ext:
        default_kind = "audio"
        default_has_audio = True
    else:
        default_kind = "video"
        default_has_audio = None
    info: dict = {
        "file_size": stat.st_size,
        "date_created": getattr(stat, "st_ctime", None),
        "date_modified": stat.st_mtime,
        "duration_sec": None,
        "width": None,
        "height": None,
        "fps": None,
        "video_codec": None,
        "audio_codec": None,
        "sample_rate": None,
        "audio_channels": None,
        "container": suffix,
        "has_audio": default_has_audio,
        "media_kind": default_kind,
    }

    ffprobe = _ffprobe_bin()
    if not ffprobe:
        return info

    try:
        proc = run_hidden(
            [
                ffprobe,
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return info
        data = json.loads(proc.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return info

    fmt = data.get("format") or {}
    if fmt.get("duration") and not image_ext:
        try:
            info["duration_sec"] = float(fmt["duration"])
        except (TypeError, ValueError):
            pass
    if not info["container"] and fmt.get("format_name"):  # fall back to first format_name token
        raw = str(fmt["format_name"]).split(",")[0].strip().lower()
        info["container"] = raw or None

    has_video = False
    has_audio = False
    for stream in data.get("streams") or []:
        ctype = stream.get("codec_type")
        if ctype == "video":
            disposition = stream.get("disposition") or {}
            if disposition.get("attached_pic") and not image_ext:
                continue  # cover art, not camera video
            has_video = True
            if info["width"] is None:
                info["width"] = stream.get("width")
                info["height"] = stream.get("height")
                info["video_codec"] = stream.get("codec_name")
                if not image_ext:
                    rate = stream.get("avg_frame_rate") or stream.get("r_frame_rate")
                    info["fps"] = _parse_rate(rate)
        elif ctype == "audio":
            has_audio = True
            if info["audio_codec"] is None:
                info["audio_codec"] = stream.get("codec_name")
                try:
                    sr = stream.get("sample_rate")
                    info["sample_rate"] = int(sr) if sr is not None else None
                except (TypeError, ValueError):
                    info["sample_rate"] = None
                try:
                    ch = stream.get("channels")
                    info["audio_channels"] = int(ch) if ch is not None else None
                except (TypeError, ValueError):
                    info["audio_channels"] = None

    if image_ext:
        info["media_kind"] = "image"
        info["has_audio"] = False
        info["duration_sec"] = None
        info["fps"] = None
        info["audio_codec"] = None
        info["sample_rate"] = None
        info["audio_channels"] = None
        return info

    info["has_audio"] = has_audio
    if audio_ext or (has_audio and not has_video):  # keep audio even with cover art
        info["media_kind"] = "audio"
        info["width"] = None
        info["height"] = None
        info["fps"] = None
        info["video_codec"] = None
        if not has_audio and audio_ext:
            info["has_audio"] = True  # keep peaks/pin until a better probe exists
    elif has_video:
        info["media_kind"] = "video"
    return info


def _parse_rate(rate: str | None) -> float | None:
    if not rate or rate == "0/0":
        return None
    if "/" in rate:
        num, den = rate.split("/", 1)
        try:
            n, d = float(num), float(den)
            return n / d if d else None
        except ValueError:
            return None
    try:
        return float(rate)
    except ValueError:
        return None


ProgressCb = Callable[[int, int, Path], None]


def scan_into_catalog(
    catalog: Catalog,
    paths: list[Path],
    *,
    progress: ProgressCb | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> ScanResult:
    files, unsupported_paths = partition_scan_inputs(paths)
    total = len(files)
    result = ScanResult(
        unsupported=len(unsupported_paths),
        unsupported_names=[p.name for p in unsupported_paths[:20]],
    )

    to_probe: list[Path] = []
    for path in files:
        if should_cancel and should_cancel():
            break
        try:
            if catalog.source_unchanged(path):
                result.unchanged += 1
                continue
            to_probe.append(path)
        except OSError:
            result.skipped += 1

    if should_cancel and should_cancel():
        catalog.link_unlinked_captions()
        return result

    probe_meta: dict[Path, dict | BaseException] = {}
    if to_probe:
        workers = min(_PROBE_WORKERS, len(to_probe))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {pool.submit(probe_media, p): p for p in to_probe}
            for fut in concurrent.futures.as_completed(future_map):
                if should_cancel and should_cancel():
                    for pending in future_map:
                        pending.cancel()
                    break
                path = future_map[fut]
                try:
                    probe_meta[path] = fut.result()
                except BaseException as exc:  # noqa: BLE001
                    probe_meta[path] = exc

    pending_writes = 0
    try:
        for i, path in enumerate(files, start=1):
            if should_cancel and should_cancel():
                break
            if progress:
                progress(i, total, path)
            if path not in to_probe:
                continue
            if path not in probe_meta:
                continue  # cancelled before this probe finished
            meta_or_exc = probe_meta[path]
            if isinstance(meta_or_exc, BaseException):
                result.skipped += 1
                continue
            meta = meta_or_exc
            try:
                if is_dng_extension(path) and not _image_probe_sane(meta):
                    result.skipped += 1
                    continue
                _media_id, inserted = catalog.add_or_update_file(
                    path, commit=False, **meta
                )
                if inserted:
                    result.added += 1
                else:
                    result.updated += 1
                pending_writes += 1
                if pending_writes >= _SCAN_COMMIT_EVERY:
                    catalog.commit()
                    pending_writes = 0
            except OSError:
                result.skipped += 1

        if pending_writes:
            catalog.commit()
    except Exception:
        if pending_writes:
            catalog.commit()
        raise

    catalog.link_unlinked_captions()  # after A/V rows exist; order-independent
    return result
