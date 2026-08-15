"""ffmpeg stream-copy crops. Originals are never modified."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from triage.db import (
    DEFAULT_AUDIO_CROP_FORMAT,
    EXTRACT_KINDS,
    Catalog,
    MediaItem,
    normalize_audio_crop_format,
)
from triage.encoding import EncodeResult, preserve_timestamps
from triage.fsutil import invalidate_availability, path_is_file_quick
from triage.tools import (
    CancelledError,
    ffmpeg_available,
    resolve_ffmpeg,
    resolve_ffprobe,
    run_ffmpeg_cancellable,
    run_hidden,
)

_LOG = logging.getLogger("triage")


def path_is_under(path: Path, roots: Sequence[Path]) -> bool:
    """True when ``path`` resolves inside one of ``roots`` (inclusive)."""
    try:
        resolved = path.resolve()
    except OSError:
        return False
    for root in roots:
        try:
            root_r = root.resolve()
        except OSError:
            continue
        if resolved == root_r:
            return True
        try:
            resolved.relative_to(root_r)
            return True
        except ValueError:
            continue
    return False


@dataclass
class CropRange:
    in_ms: int
    out_ms: int
    status: str
    extract_kind: str  # av | audio


@dataclass
class CroppedFile:
    path: Path
    in_ms: int
    out_ms: int
    status: str
    extract_kind: str
    filename: str
    file_size: int | None
    duration_sec: float
    container: str | None = None
    audio_codec: str | None = None


def crop_filename(
    parent: MediaItem,
    spec: CropRange,
    *,
    audio_format: str = DEFAULT_AUDIO_CROP_FORMAT,
) -> str:
    """Name for a new crop file (originals are never renamed).

    Includes parent catalog id so two sources with the same stem do not collide.
    Status is stored in the catalog, not the filename.
    """
    stem = Path(parent.filename).stem
    pid = parent.id
    if spec.extract_kind == "audio":
        ext = normalize_audio_crop_format(audio_format)
        return f"{stem}_p{pid}_{spec.in_ms}ms-{spec.out_ms}ms_audio.{ext}"
    return f"{stem}_p{pid}_{spec.in_ms}ms-{spec.out_ms}ms.mov"


def planned_crop_paths(
    parent: MediaItem,
    ranges: Sequence[CropRange],
    *,
    dest_dir: Path,
    audio_format: str = DEFAULT_AUDIO_CROP_FORMAT,
) -> list[Path]:
    """Final destinations that crop_batch would write (flat in dest_dir)."""
    return [
        dest_dir / crop_filename(parent, spec, audio_format=audio_format)
        for spec in ranges
    ]


def projected_crop_items(
    parent: MediaItem,
    ranges: Sequence[CropRange],
    *,
    audio_format: str = DEFAULT_AUDIO_CROP_FORMAT,
) -> list[MediaItem]:
    """Catalog rows these ranges would become, for pre-run counts and estimates.

    Unsaved stand-ins (``id=0``) — enough for ``count_by_encode_status`` and
    ``estimate_encode_bytes`` to describe a handoff before any ffmpeg runs.
    """
    items: list[MediaItem] = []
    for spec in ranges:
        is_av = spec.extract_kind == "av"
        items.append(
            MediaItem(
                id=0,
                path=parent.path,
                filename=crop_filename(parent, spec, audio_format=audio_format),
                file_size=None,
                date_created=parent.date_created,
                date_modified=parent.date_modified,
                duration_sec=max(0.0, (spec.out_ms - spec.in_ms) / 1000.0),
                width=parent.width if is_av else None,
                height=parent.height if is_av else None,
                fps=parent.fps if is_av else None,
                video_codec=parent.video_codec if is_av else None,
                audio_codec=parent.audio_codec,
                has_audio=1 if not is_av else parent.has_audio,
                status=spec.status,
                notes="",
                created_at="",
                updated_at="",
                media_kind="video" if is_av else "audio",
                role="cropped",
                parent_id=parent.id,
                in_ms=spec.in_ms,
                out_ms=spec.out_ms,
                extract_kind=spec.extract_kind,
                sample_rate=parent.sample_rate,
                audio_channels=parent.audio_channels,
                container=parent.container,
            )
        )
    return items


def find_orphan_crop_files(
    catalog: Catalog,
    candidates: Sequence[Path],
) -> list[Path]:
    """Return existing files among candidates that have no media row."""
    orphans: list[Path] = []
    for raw in candidates:
        path = Path(raw)
        if not path.is_file():
            continue
        try:
            key = str(path.resolve())
        except OSError:
            key = str(path)
        if not catalog.has_media_path(key) and not catalog.has_media_path(str(path)):
            orphans.append(path)
    return orphans


def probe_output_duration_sec(path: Path, ffprobe_bin: str | None = None) -> float | None:
    """Best-effort duration of a crop output file via ffprobe."""
    probe = ffprobe_bin or resolve_ffprobe()
    if not probe:
        return None
    cmd = [
        probe,
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        str(path),
    ]
    try:
        proc = run_hidden(cmd, capture_output=True, text=True, timeout=60, check=False)
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "{}")
        raw = (data.get("format") or {}).get("duration")
        if raw is None:
            return None
        dur = float(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if dur <= 0 or dur != dur:
        return None
    return dur


def crop_range(
    parent: MediaItem,
    spec: CropRange,
    dest_dir: Path,
    *,
    ffmpeg_bin: str | None = None,
    overwrite: bool = False,
    should_cancel: Callable[[], bool] | None = None,
    audio_format: str = DEFAULT_AUDIO_CROP_FORMAT,
    timeout_sec: float = 0.0,
) -> CroppedFile:
    if spec.extract_kind not in EXTRACT_KINDS:
        raise ValueError(f"Unknown extract_kind: {spec.extract_kind}")
    bin_path = ffmpeg_bin or resolve_ffmpeg()
    if not bin_path:
        raise RuntimeError("ffmpeg not found on PATH")

    src = Path(parent.path)
    if not path_is_file_quick(src):
        raise FileNotFoundError(f"Source missing: {src}")

    dest_dir.mkdir(parents=True, exist_ok=True)
    fmt = normalize_audio_crop_format(audio_format)
    dest = dest_dir / crop_filename(parent, spec, audio_format=fmt)
    try:
        same_file = dest.resolve() == src.resolve()
    except OSError:
        same_file = dest == src
    if same_file:
        raise ValueError(
            f"Crop destination must not overwrite the source file:\n{src}"
        )
    if dest.exists() and not overwrite:
        raise FileExistsError(f"Already exists: {dest.name}")

    in_s = spec.in_ms / 1000.0
    out_s = spec.out_ms / 1000.0
    tmp = dest.with_name(dest.name + ".partial")
    if tmp.exists():
        tmp.unlink()

    out_container: str | None
    out_audio_codec: str | None

    def _with_format(base: list[str], mux_fmt: str) -> list[str]:
        # .partial is not a known muxer.
        return [*base, "-f", mux_fmt, str(tmp)]

    if spec.extract_kind == "audio":
        out_container = fmt
        if fmt == "wav":
            cmd = _with_format(
                [
                    bin_path,
                    "-y",
                    "-ss",
                    f"{in_s:.3f}",
                    "-to",
                    f"{out_s:.3f}",
                    "-i",
                    str(src),
                    "-vn",
                    "-c:a",
                    "pcm_s16le",
                ],
                "wav",
            )
            aac_cmd = None
            out_audio_codec = "pcm_s16le"
        else:
            cmd = _with_format(  # m4a: copy, else AAC. Muxer name is ipod.
                [
                    bin_path,
                    "-y",
                    "-ss",
                    f"{in_s:.3f}",
                    "-to",
                    f"{out_s:.3f}",
                    "-i",
                    str(src),
                    "-vn",
                    "-c:a",
                    "copy",
                ],
                "ipod",
            )
            aac_cmd = _with_format(
                [
                    bin_path,
                    "-y",
                    "-ss",
                    f"{in_s:.3f}",
                    "-to",
                    f"{out_s:.3f}",
                    "-i",
                    str(src),
                    "-vn",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                ],
                "ipod",
            )
            out_audio_codec = parent.audio_codec
    else:
        out_container = "mov"
        out_audio_codec = parent.audio_codec
        cmd = _with_format(  # stream copy; -ss before -i is keyframe-aligned
            [
                bin_path,
                "-y",
                "-ss",
                f"{in_s:.3f}",
                "-to",
                f"{out_s:.3f}",
                "-i",
                str(src),
                "-c",
                "copy",
                "-avoid_negative_ts",
                "make_zero",
            ],
            "mov",
        )
        aac_cmd = None

    used_aac_fallback = False

    def _run(cmd_list: list[str]) -> None:
        proc = run_ffmpeg_cancellable(
            cmd_list, should_cancel=should_cancel, timeout_sec=timeout_sec
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "ffmpeg failed").strip()
            tail = "\n".join(err.splitlines()[-20:])
            raise RuntimeError(tail)
        if dest.exists():
            dest.unlink()
        tmp.replace(dest)
        invalidate_availability(dest)  # drop cached miss from skip-existing probe

    try:
        try:
            _run(cmd)
        except CancelledError:
            raise
        except Exception:
            if aac_cmd is None:
                raise
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
            _run(aac_cmd)
            used_aac_fallback = True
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

    if used_aac_fallback:
        out_audio_codec = "aac"

    preserve_timestamps(src, dest, parent)
    size = dest.stat().st_size if dest.is_file() else None
    marked_sec = max(0.0, (spec.out_ms - spec.in_ms) / 1000.0)
    probed_sec = probe_output_duration_sec(dest)
    if probed_sec is not None:
        duration_sec = probed_sec
        if abs(probed_sec - marked_sec) > 0.25:
            _LOG.info(
                "Crop %s marked %.3fs → file %.3fs (keyframe-aligned)",
                dest.name,
                marked_sec,
                probed_sec,
            )
    else:
        duration_sec = marked_sec
        _LOG.warning(
            "Could not probe crop duration for %s; using marked span %.3fs",
            dest.name,
            marked_sec,
        )
    return CroppedFile(
        path=dest,
        in_ms=spec.in_ms,
        out_ms=spec.out_ms,
        status=spec.status,
        extract_kind=spec.extract_kind,
        filename=dest.name,
        file_size=size,
        duration_sec=duration_sec,
        container=out_container,
        audio_codec=out_audio_codec,
    )


def crop_batch(
    parent: MediaItem,
    ranges: Sequence[CropRange],
    *,
    dest_dir: Path,
    overwrite: bool = False,
    progress: Callable[[int, int, CropRange], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    audio_format: str = DEFAULT_AUDIO_CROP_FORMAT,
    timeout_sec: float = 0.0,
) -> tuple[list[CroppedFile], EncodeResult]:
    """Stream-copy ranges into dest_dir (video and audio, flat)."""
    result = EncodeResult()
    out: list[CroppedFile] = []
    total = len(ranges)
    fmt = normalize_audio_crop_format(audio_format)
    for i, spec in enumerate(ranges, start=1):
        if should_cancel and should_cancel():
            break
        if progress:
            progress(i, total, spec)
        try:
            out.append(
                crop_range(
                    parent,
                    spec,
                    dest_dir,
                    overwrite=overwrite,
                    should_cancel=should_cancel,
                    audio_format=fmt,
                    timeout_sec=timeout_sec,
                )
            )
            result.ok += 1
        except CancelledError:
            break
        except Exception as exc:  # noqa: BLE001
            result.failed += 1
            result.errors.append(
                f"{parent.filename} {_fmt(spec.in_ms)}–{_fmt(spec.out_ms)}: {exc}"
            )
    return out, result


def _fmt(ms: int) -> str:
    s = max(0, int(ms) // 1000)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


__all__ = [
    "EXTRACT_KINDS",
    "CropRange",
    "CroppedFile",
    "crop_batch",
    "crop_filename",
    "crop_range",
    "ffmpeg_available",
    "find_orphan_crop_files",
    "planned_crop_paths",
    "probe_output_duration_sec",
    "projected_crop_items",
]
