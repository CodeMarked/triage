"""Export catalog data for spreadsheets, selects bag, and Resolve handoff."""

from __future__ import annotations

import csv
import json
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from triage.capabilities import media_capabilities
from triage.cropping import crop_filename
from triage.db import Catalog, MediaItem
from triage.encoding import output_filename
from triage.formatters import format_notes_for_export
from triage.fsutil import path_is_file_quick

RESOLVE_METADATA_CSV = "triage_resolve.csv"
_RESOLVE_CSV_FIELDS = (
    "File Name",
    "Keywords",
    "Comments",
    "Description",
    "Source Comments",
    "Start TC",
    "End TC",
)


def _fps_or_default(item: MediaItem) -> float:
    if item.fps is not None and item.fps > 0:
        return float(item.fps)
    return 24.0


def _ms_to_frame(ms: int | None, fps: float) -> int | None:
    if ms is None:
        return None
    return int(round(max(0, int(ms)) / 1000.0 * fps))


def _frames_to_tc(frames: int, fps: float) -> str:
    """Non-drop timecode HH:MM:SS:FF from a frame count."""
    fps_i = max(1, int(round(fps)))
    total = max(0, int(frames))
    ff = total % fps_i
    total //= fps_i
    ss = total % 60
    total //= 60
    mm = total % 60
    hh = total // 60
    return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def _timing_fields(item: MediaItem) -> dict:
    fps = _fps_or_default(item)
    start_f = _ms_to_frame(item.in_ms, fps)
    end_f = _ms_to_frame(item.out_ms, fps)
    return {
        "fps_used": fps,
        "start_frame": start_f,
        "end_frame": end_f,
        "start_tc": _frames_to_tc(start_f, fps) if start_f is not None else "",
        "end_tc": _frames_to_tc(end_f, fps) if end_f is not None else "",
    }


def _row(item: MediaItem) -> dict:
    timing = _timing_fields(item)
    notes = format_notes_for_export(item.notes)
    return {
        "id": item.id,
        "filename": item.filename,
        "path": item.path,
        "file_size": item.file_size,
        "date_created": item.date_created,
        "date_modified": item.date_modified,
        "duration_sec": item.duration_sec,
        "width": item.width,
        "height": item.height,
        "fps": item.fps,
        "video_codec": item.video_codec,
        "audio_codec": item.audio_codec,
        "sample_rate": item.sample_rate,
        "audio_channels": item.audio_channels,
        "container": item.container,
        "has_audio": item.has_audio,
        "media_kind": item.media_kind,
        "role": item.role,
        "status": item.status,
        "notes": notes,
        "parent_id": item.parent_id,
        "in_ms": item.in_ms,
        "out_ms": item.out_ms,
        "extract_kind": item.extract_kind,
        "linked_media_id": item.linked_media_id,
        "original_id": item.original_id,
        "sync_offset_ms": item.sync_offset_ms,
        "captured_at": item.captured_at,
        "source_start_tc": item.start_tc,
        "reel_name": item.reel_name,
        "rotation": item.rotation,
        "available": path_is_file_quick(item.path),
        "created_at": item.created_at,
        "updated_at": item.updated_at,
        **timing,
        "File Name": item.filename,  # Resolve aliases (match by filename after import)
        "Keywords": item.status,
        "Comments": notes,
        "Description": notes,
        "Start TC": timing["start_tc"],
        "End TC": timing["end_tc"],
    }


def resolve_metadata_row(
    item: MediaItem,
    *,
    parent: MediaItem | None = None,
    file_name: str | None = None,
) -> dict[str, str]:
    """One Resolve Media Storage row. ``File Name`` must match the imported file."""
    timing = _timing_fields(item)
    notes = format_notes_for_export(item.notes)
    source = format_notes_for_export(parent.notes) if parent is not None else ""
    return {
        "File Name": file_name if file_name is not None else item.filename,
        "Keywords": item.status,
        "Comments": notes,
        "Description": notes,
        "Source Comments": source,
        "Start TC": timing["start_tc"] or "",
        "End TC": timing["end_tc"] or "",
    }


def export_resolve_metadata_csv(
    items: Sequence[MediaItem],
    dest: Path,
    *,
    parents: Mapping[int, MediaItem] | None = None,
    file_name_for: Callable[[MediaItem], str] | None = None,
) -> int:
    """Write a Resolve-match CSV for a handoff bag. Overwrites ``dest``."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for item in items:
        parent = None
        if parents is not None and item.parent_id is not None:
            parent = parents.get(item.parent_id)
        name = file_name_for(item) if file_name_for is not None else item.filename
        rows.append(resolve_metadata_row(item, parent=parent, file_name=name))
    with dest.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(_RESOLVE_CSV_FIELDS))
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def encode_match_filename(item: MediaItem) -> str:
    """Basename Resolve sees after Encode (DNxHR)."""
    return output_filename(item)


def export_csv(catalog: Catalog, dest: Path) -> int:
    items = [
        i for i in catalog.all_for_export() if media_capabilities(i).export_meta
    ]
    if not items:
        dest.write_text("", encoding="utf-8")
        return 0
    rows = [_row(i) for i in items]
    fieldnames = list(rows[0].keys())
    with dest.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def export_json(catalog: Catalog, dest: Path) -> int:
    items = [
        i for i in catalog.all_for_export() if media_capabilities(i).export_meta
    ]
    payload = [_row(i) for i in items]
    dest.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return len(payload)


def export_select_paths(
    catalog: Catalog,
    dest: Path,
    statuses: tuple[str, ...] = ("hero", "keep"),
) -> int:
    paths = catalog.paths_for_statuses(statuses)
    dest.write_text("\n".join(paths) + ("\n" if paths else ""), encoding="utf-8")
    return len(paths)


def export_edl(
    catalog: Catalog,
    dest: Path,
    *,
    statuses: tuple[str, ...] = ("hero", "keep"),
    title: str = "TRIAGE",
) -> int:
    """Write a CMX3600-style EDL for hero/keep video crops (audio-only skipped)."""
    items = [
        i
        for i in catalog.list_media(statuses=list(statuses), segments_only=True)
        if media_capabilities(i).edl and i.in_ms is not None and i.out_ms is not None
    ]
    lines = [f"TITLE: {title}", "FCM: NON-DROP FRAME", ""]
    rec_frames = 0
    event = 0
    for item in items:
        fps = _fps_or_default(item)
        src_in = _ms_to_frame(item.in_ms, fps) or 0
        src_out = _ms_to_frame(item.out_ms, fps) or src_in
        if src_out <= src_in:
            continue
        dur = src_out - src_in
        rec_in = rec_frames
        rec_out = rec_frames + dur
        rec_frames = rec_out
        event += 1
        reel = Path(item.filename).stem.upper().replace(" ", "")[:8] or "AX"
        # CMX: event  reel  track  transition  sourceIN sourceOUT recordIN recordOUT
        lines.append(
            f"{event:03d}  {reel:<8} V     C        "
            f"{_frames_to_tc(src_in, fps)} {_frames_to_tc(src_out, fps)} "
            f"{_frames_to_tc(rec_in, fps)} {_frames_to_tc(rec_out, fps)}"
        )
        lines.append(f"* FROM CLIP NAME: {item.filename}")
        lines.append(f"* SOURCE FILE: {item.path}")
        export_notes = format_notes_for_export(item.notes).strip()
        if export_notes:
            flat = " ".join(export_notes.split())
            lines.append(f"* COMMENT: {flat[:200]}")
        lines.append("")
    dest.write_text("\n".join(lines).rstrip() + ("\n" if lines else ""), encoding="utf-8")
    return event


_CROP_SIZE_PAD = 1.05  # keyframe pullback on stream-copy crops
_STATUSES = ("hero", "keep")


@dataclass
class CopyResult:
    copied: int = 0
    existing: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)


def still_select_items(
    catalog: Catalog,
    *,
    statuses: tuple[str, ...] = _STATUSES,
) -> list[MediaItem]:
    """Hero/keep image sources (copied into the selects bag)."""
    return [
        i
        for i in catalog.list_media(statuses=list(statuses), media_kinds=["image"])
        if i.is_source and i.status in statuses
    ]


def whole_select_items(
    catalog: Catalog,
    *,
    statuses: tuple[str, ...] = _STATUSES,
) -> list[MediaItem]:
    """Hero/keep video/audio sources (whole-file copies into the selects bag)."""
    return [
        i
        for i in catalog.list_media(
            statuses=list(statuses), media_kinds=["video", "audio"]
        )
        if i.is_source and i.status in statuses
    ]


def copy_dest_path(item: MediaItem, dest_dir: Path) -> Path:
    """Basename in dest_dir; stem_{id} when that name is already a different file."""
    dest = Path(dest_dir) / item.filename
    src = Path(item.path)
    try:
        if dest.exists() and dest.resolve() != src.resolve():
            dest = (
                Path(dest_dir)
                / f"{Path(item.filename).stem}_{item.id}{Path(item.filename).suffix}"
            )
    except OSError:
        dest = (
            Path(dest_dir)
            / f"{Path(item.filename).stem}_{item.id}{Path(item.filename).suffix}"
        )
    return dest


def planned_copy_paths(items: list[MediaItem], dest_dir: Path) -> list[Path]:
    """Destinations copy_select_items would write."""
    return [copy_dest_path(item, dest_dir) for item in items]


def copy_select_item(
    item: MediaItem,
    dest_dir: Path,
    *,
    overwrite: bool = False,
) -> str:
    """Copy one source into dest_dir. Returns copied|existing|skipped.

    Originals are never modified. ``existing`` means skip-existing hit an
    already-present dest (including when dest is the source itself).
    """
    src = Path(item.path)
    if not path_is_file_quick(src):
        raise FileNotFoundError(f"{item.filename}: missing file")
    root = Path(dest_dir)
    root.mkdir(parents=True, exist_ok=True)
    dest = copy_dest_path(item, root)
    try:
        same = dest.exists() and dest.resolve() == src.resolve()
    except OSError:
        same = False
    if same:
        return "existing"
    if dest.exists() and not overwrite:
        return "existing"
    shutil.copy2(src, dest)
    return "copied"


def copy_select_items(
    items: Sequence[MediaItem],
    dest_dir: Path,
    *,
    overwrite: bool = False,
) -> CopyResult:
    """Copy stills or whole selects into dest_dir. Originals untouched."""
    result = CopyResult()
    for item in items:
        try:
            outcome = copy_select_item(item, dest_dir, overwrite=overwrite)
        except FileNotFoundError as exc:
            result.skipped += 1
            result.errors.append(str(exc))
            continue
        except OSError as exc:
            result.skipped += 1
            result.errors.append(f"{item.filename}: {exc}")
            continue
        if outcome == "copied":
            result.copied += 1
        else:
            result.existing += 1
    return result


def estimate_copy_bytes(item: MediaItem) -> int:
    return int(item.file_size or 0)


def estimate_crop_bytes(
    parent: MediaItem,
    in_ms: int,
    out_ms: int,
    *,
    extract_kind: str,
    audio_format: str = "wav",
) -> int:
    """Rough output size for one crop range."""
    range_sec = max(0.0, (int(out_ms) - int(in_ms)) / 1000.0)
    if extract_kind == "audio" and audio_format == "wav":
        rate = parent.sample_rate or 48000
        chans = parent.audio_channels or 2
        return int(range_sec * rate * chans * 2)
    src_dur = parent.duration_sec or 0.0
    size = parent.file_size or 0
    if src_dur <= 0 or size <= 0:
        return 0
    return int(size * (range_sec / src_dur) * _CROP_SIZE_PAD)


def _path_exists_quick(path: Path) -> bool:
    return path_is_file_quick(path)


def estimate_selects_bytes(
    *,
    stills: Sequence[MediaItem],
    wholes: Sequence[MediaItem],
    crop_jobs: Sequence[tuple[MediaItem, Sequence]],
    dest_dir: Path,
    audio_format: str = "wav",
    skip_existing: bool = True,
) -> int:
    """Bytes the selects bag would newly write (skip-existing subtracts dest hits)."""
    total = 0
    for item in (*stills, *wholes):
        dest = copy_dest_path(item, dest_dir)
        if skip_existing and _path_exists_quick(dest):
            continue
        total += estimate_copy_bytes(item)
    for parent, drafts in crop_jobs:
        for spec in drafts:
            extract = getattr(spec, "extract_kind", "av")
            in_ms = int(getattr(spec, "in_ms"))
            out_ms = int(getattr(spec, "out_ms"))
            dest = dest_dir / crop_filename(
                parent, spec, audio_format=audio_format
            )
            if skip_existing and _path_exists_quick(dest):
                continue
            total += estimate_crop_bytes(
                parent,
                in_ms,
                out_ms,
                extract_kind=extract,
                audio_format=audio_format,
            )
    return total
