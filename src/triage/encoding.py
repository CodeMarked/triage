"""ffmpeg DNxHR encode for Resolve handoff. Originals are never modified."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from triage.capabilities import media_capabilities
from triage.db import DEFAULT_ENCODE_PROFILE_BY_STATUS, MediaItem
from triage.fsutil import invalidate_availability, path_is_file_quick
from triage.tools import (
    CancelledError,
    ffmpeg_available,
    resolve_ffmpeg,
    resolve_ffprobe,
    run_ffmpeg_cancellable,
    run_hidden,
)

DNXHR_PROFILES = {
    "lb": "dnxhr_lb",
    "sq": "dnxhr_sq",
    "hq": "dnxhr_hq",
    "hqx": "dnxhr_hqx",
}

DNXHR_PIX_FMT = {
    "lb": "yuv422p",
    "sq": "yuv422p",
    "hq": "yuv422p",
    "hqx": "yuv422p10le",
}

# Built-in hero/keep defaults when a project has no encode.profile.* meta.
DEFAULT_PROFILE_BY_STATUS = dict(DEFAULT_ENCODE_PROFILE_BY_STATUS)

# Mbps at 1080p30. DNxHR is intra-frame, so bytes scale with pixels and fps.
_DNXHR_MBPS_1080P = {
    "lb": 36.0,
    "sq": 145.0,
    "hq": 220.0,
    "hqx": 440.0,
}
_REF_PIXELS = 1920 * 1080
_REF_FPS = 30.0
# Clamp nonsense probe fps (0.001 / 10000) out of the estimate.
_FPS_SCALE_MIN = 0.25
_FPS_SCALE_MAX = 4.0
_MUX_PAD = 1.10

_PROFILE_PROBE_TOKENS = {
    "lb": ("LB", "DNXHR_LB"),
    "sq": ("SQ", "DNXHR_SQ"),
    "hq": ("HQ", "DNXHR_HQ"),
    "hqx": ("HQX", "DNXHR_HQX"),
}


@dataclass
class EncodeResult:
    ok: int = 0
    failed: int = 0
    skipped: int = 0
    existing: int = 0  # skip-existing hits left on disk (not an encode)
    errors: list[str] | None = None
    written: list[tuple[int, Path]] | None = None  # (crop id, path), including skip-existing

    def __post_init__(self) -> None:
        if self.errors is None:
            self.errors = []
        if self.written is None:
            self.written = []


def profile_key_for_status(
    status: str,
    profiles: Mapping[str, str] | None = None,
) -> str:
    """Return lb|sq|hq|hqx for a hero/keep (or other) status."""
    if profiles is not None and status in profiles:
        key = str(profiles[status]).strip().lower()
        if key in DNXHR_PROFILES:
            return key
    return DEFAULT_PROFILE_BY_STATUS.get(status, "hq")


def resolve_profile(
    status: str,
    profiles: Mapping[str, str] | None = None,
) -> tuple[str, str, str]:
    """Return (profile_key, ffmpeg_profile, pix_fmt)."""
    key = profile_key_for_status(status, profiles)
    return key, DNXHR_PROFILES[key], DNXHR_PIX_FMT[key]


def output_filename(item: MediaItem) -> str:
    """Basename for a Resolve DNxHR file (same stem as the crop; status is the folder)."""
    return f"{Path(item.filename).stem}.mov"


def encode_output_dir(
    encode_root: Path,
    status: str,
    profiles: Mapping[str, str] | None = None,
) -> Path:
    """export/dnxhr/hero (status folder; profile chooses codec, not a subfolder)."""
    _ = profiles
    return Path(encode_root) / status


def encode_output_path(
    encode_root: Path,
    item: MediaItem,
    profiles: Mapping[str, str] | None = None,
) -> Path:
    return encode_output_dir(encode_root, item.status, profiles) / output_filename(
        item
    )


def planned_encode_paths(
    items: list[MediaItem],
    encode_root: Path,
    profiles: Mapping[str, str] | None = None,
) -> list[Path]:
    """Final destinations encode_batch would write for video segments."""
    paths: list[Path] = []
    for item in items:
        if not media_capabilities(item).encode_dnxhr:
            continue
        if item.status not in DEFAULT_PROFILE_BY_STATUS:
            continue
        paths.append(encode_output_path(encode_root, item, profiles))
    return paths


def count_by_encode_status(items: Sequence[MediaItem]) -> dict[str, int]:
    """Counts of encodable hero/keep items."""
    counts = {"hero": 0, "keep": 0}
    for item in items:
        if not media_capabilities(item).encode_dnxhr:
            continue
        if item.status in counts:
            counts[item.status] += 1
    return counts


def disk_free_bytes(path: Path | str) -> int | None:
    """Free bytes on the volume containing path, or None if unavailable."""
    try:
        target = Path(path)
        probe = target if target.exists() else target.parent
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        if not probe.exists():
            return None
        return int(shutil.disk_usage(probe).free)
    except OSError:
        return None


def fps_scale(item: MediaItem, parent: MediaItem | None = None) -> float:
    """Frame-rate multiplier against the 30 fps reference bitrate table."""
    fps = item.fps or (parent.fps if parent else None)
    if not fps or fps <= 0:
        return 1.0
    return max(_FPS_SCALE_MIN, min(_FPS_SCALE_MAX, fps / _REF_FPS))


def estimate_encode_bytes(
    items: Sequence[MediaItem],
    *,
    parents: dict[int, MediaItem] | None = None,
    profiles: Mapping[str, str] | None = None,
) -> int:
    """Rough DNxHR output size for video segments (bytes), including ~10% mux pad.

    Scales the reference 1080p30 bitrate by pixel count and frame rate; an
    fps-blind estimate under-reports 60p by half and over-reports 24p.
    """
    parents = parents or {}
    total = 0.0
    for item in items:
        if not media_capabilities(item).encode_dnxhr:
            continue
        dur = item.segment_duration_sec
        if dur is None or dur <= 0:
            continue
        key, _, _ = resolve_profile(item.status, profiles)
        mbps = _DNXHR_MBPS_1080P.get(key, _DNXHR_MBPS_1080P["hq"])
        parent = parents.get(item.parent_id) if item.parent_id else None
        width = item.width or (parent.width if parent else None) or 1920
        height = item.height or (parent.height if parent else None) or 1080
        scale = max(0.25, (width * height) / _REF_PIXELS)
        rate = fps_scale(item, parent)
        audio_mbps = 0.0 if item.has_audio == 0 else 1.5
        if item.has_audio is None and parent is not None and parent.has_audio == 0:
            audio_mbps = 0.0
        total += (mbps * scale * rate + audio_mbps) * 1_000_000 / 8.0 * dur
    return int(total * _MUX_PAD)


def preserve_timestamps(src: Path, dest: Path, item: MediaItem) -> None:
    """Stamp output with source shoot times so folders sort chronologically."""
    atime = item.date_created
    mtime = item.date_modified
    try:
        st = src.stat()
        if atime is None:
            atime = getattr(st, "st_ctime", st.st_mtime)
        if mtime is None:
            mtime = st.st_mtime
    except OSError:
        pass
    if atime is None and mtime is None:
        return
    if mtime is None:
        mtime = atime
    if atime is None:
        atime = mtime
    assert atime is not None and mtime is not None
    os.utime(dest, (atime, mtime))


def verify_dnxhr_output(path: Path, profile_key: str) -> None:
    """Raise if the file does not look like the expected DNxHR profile."""
    if not path.is_file() or path.stat().st_size <= 0:
        raise RuntimeError(f"Output missing or empty: {path.name}")

    probe = resolve_ffprobe()
    if not probe:
        raise RuntimeError("ffprobe not found — cannot verify DNxHR output")

    cmd = [
        probe,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=codec_name,profile,pix_fmt",
        "-of",
        "json",
        str(path),
    ]
    try:
        proc = run_hidden(
            cmd, capture_output=True, text=True, timeout=60, check=False
        )
    except OSError as exc:
        raise RuntimeError(f"ffprobe failed: {exc}") from exc
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "ffprobe failed").strip()
        raise RuntimeError(err.splitlines()[-1] if err else "ffprobe failed")

    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError("ffprobe returned invalid JSON") from exc

    streams = data.get("streams") or []
    if not streams:
        raise RuntimeError("No video stream in output")
    stream = streams[0]
    codec = str(stream.get("codec_name") or "").lower()
    profile = str(stream.get("profile") or "")
    pix_fmt = str(stream.get("pix_fmt") or "").lower()

    if codec not in ("dnxhd", "dnxhr"):
        raise RuntimeError(f"Expected DNxHR (dnxhd), got codec={codec!r}")

    tokens = _PROFILE_PROBE_TOKENS.get(profile_key, ())
    profile_u = profile.upper().replace(" ", "_")
    if profile and tokens:
        if profile_key == "hqx":
            ok = "HQX" in profile_u
        elif profile_key == "hq":
            ok = ("HQ" in profile_u) and ("HQX" not in profile_u)
        else:
            ok = any(t in profile_u for t in tokens)
        if not ok:
            raise RuntimeError(
                f"Expected DNxHR {profile_key.upper()}, got profile={profile!r}"
            )

    expected_pix = DNXHR_PIX_FMT.get(profile_key)
    if expected_pix and pix_fmt and pix_fmt != expected_pix:
        if profile_key == "hqx" and "10" not in pix_fmt:
            raise RuntimeError(f"Expected 10-bit pix_fmt for HQX, got {pix_fmt!r}")
        if profile_key != "hqx" and "10" in pix_fmt:
            raise RuntimeError(f"Unexpected 10-bit pix_fmt for {profile_key}: {pix_fmt!r}")


def encode_segment(
    item: MediaItem,
    encode_root: Path,
    *,
    parent: MediaItem | None = None,
    ffmpeg_bin: str | None = None,
    should_cancel: Callable[[], bool] | None = None,
    overwrite: bool = False,
    timeout_sec: float = 0.0,
    profiles: Mapping[str, str] | None = None,
) -> Path:
    if not item.is_segment:
        raise ValueError(f"Item {item.id} is not a segment")
    if not media_capabilities(item).encode_dnxhr:
        raise ValueError(f"Item {item.id} is not encodable (skip encode)")
    if item.status not in DEFAULT_PROFILE_BY_STATUS:
        raise ValueError(f"Item {item.id} status {item.status!r} is not hero/keep")

    bin_path = ffmpeg_bin or resolve_ffmpeg()
    if not bin_path:
        raise RuntimeError("ffmpeg not found on PATH")

    src = Path(item.path)
    if not path_is_file_quick(src):
        raise FileNotFoundError(f"Source missing: {src}")

    key, profile, pix_fmt = resolve_profile(item.status, profiles)
    dest = encode_output_path(encode_root, item, profiles)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and not overwrite:
        raise FileExistsError(f"Already exists: {dest}")

    materialized = item.is_cropped_file(parent)
    tmp = dest.with_name(dest.name + ".partial")
    if tmp.exists():
        tmp.unlink()

    # Virtual window: -ss/-to before -i (input seek). Safe — this path re-encodes.
    cmd = [bin_path, "-y"]
    if not materialized:
        if item.in_ms is None or item.out_ms is None:
            raise ValueError(f"Item {item.id} is not a timed segment")
        in_s = item.in_ms / 1000.0
        out_s = item.out_ms / 1000.0
        cmd.extend(["-ss", f"{in_s:.3f}", "-to", f"{out_s:.3f}"])
    cmd.extend(["-i", str(src)])

    has_audio = item.has_audio
    if has_audio is None and parent is not None:
        has_audio = parent.has_audio

    cmd.extend(
        [
            "-c:v",
            "dnxhd",
            "-profile:v",
            profile,
            "-pix_fmt",
            pix_fmt,
        ]
    )
    if has_audio == 0:
        cmd.append("-an")
    else:
        cmd.extend(["-c:a", "pcm_s24le"])
    cmd.extend(["-f", "mov", str(tmp)])  # .partial suffix is not a known muxer

    try:
        proc = run_ffmpeg_cancellable(
            cmd, should_cancel=should_cancel, timeout_sec=timeout_sec
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "ffmpeg failed").strip()
            tail = "\n".join(err.splitlines()[-20:])
            raise RuntimeError(tail)
        if dest.exists():
            dest.unlink()
        tmp.replace(dest)
        invalidate_availability(dest)
    except CancelledError:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise

    stamp_src = (
        Path(parent.path)
        if parent and path_is_file_quick(parent.path)
        else src
    )
    preserve_timestamps(stamp_src, dest, parent or item)
    verify_dnxhr_output(dest, key)
    return dest


def encode_batch(
    items: list[MediaItem],
    encode_root: Path,
    *,
    parents: dict[int, MediaItem] | None = None,
    progress: Callable[[int, int, MediaItem], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    overwrite: bool = False,
    skip_existing: bool = False,
    timeout_sec: float = 0.0,
    on_written: Callable[[int, Path], None] | None = None,
    profiles: Mapping[str, str] | None = None,
) -> EncodeResult:
    """Encode a batch of crops to DNxHR.

    ``skip_existing`` makes a re-run incremental: destinations already on disk
    are left alone and reported through ``existing``/``written`` so the caller
    can record their receipts instead of re-encoding them.
    """
    result = EncodeResult()
    total = len(items)
    parents = parents or {}
    for i, item in enumerate(items, start=1):
        if should_cancel and should_cancel():
            break
        # Report i-1 while this file runs so the bar is not full on the last encode.
        if progress:
            progress(i - 1, total, item)
        if not item.is_segment:
            result.skipped += 1
            result.errors.append(f"{item.filename}: not a segment (skipped)")
            if progress:
                progress(i, total, item)
            continue
        if not media_capabilities(item).encode_dnxhr:
            result.skipped += 1
            result.errors.append(f"{item.display_name}: not encodable (skipped)")
            if progress:
                progress(i, total, item)
            continue
        if item.status not in DEFAULT_PROFILE_BY_STATUS:
            result.skipped += 1
            result.errors.append(f"{item.display_name}: status not hero/keep (skipped)")
            if progress:
                progress(i, total, item)
            continue
        # Skip-existing may have cached a miss before this write.
        online = path_is_file_quick(item.path, use_cache=False)
        if not online:
            result.skipped += 1
            result.errors.append(f"{item.display_name}: source missing")
            if progress:
                progress(i, total, item)
            continue
        parent = parents.get(item.parent_id) if item.parent_id else None
        if skip_existing and not overwrite:
            dest = encode_output_path(encode_root, item, profiles)
            if path_is_file_quick(dest):
                result.existing += 1
                result.written.append((item.id, dest))
                if on_written is not None:
                    on_written(item.id, dest)
                if progress:
                    progress(i, total, item)
                continue
        try:
            dest = encode_segment(
                item,
                encode_root,
                parent=parent,
                should_cancel=should_cancel,
                overwrite=overwrite,
                timeout_sec=timeout_sec,
                profiles=profiles,
            )
            result.ok += 1
            result.written.append((item.id, dest))
            if on_written is not None:
                on_written(item.id, dest)
        except CancelledError:
            break
        except Exception as exc:  # noqa: BLE001
            result.failed += 1
            result.errors.append(f"{item.display_name}: {exc}")
        if progress:
            progress(i, total, item)
    return result
