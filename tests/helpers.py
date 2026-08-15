"""Shared test helpers (importable; conftest wires fixtures)."""

from __future__ import annotations

from pathlib import Path

from triage.db import Catalog, MediaItem


def make_item(**overrides) -> MediaItem:
    """Minimal MediaItem for pure-logic tests (encoding/capabilities/export)."""
    base = dict(
        id=1,
        path=r"C:\media\clip.mp4",
        filename="clip.mp4",
        file_size=1_000_000,
        date_created=1_700_000_000.0,
        date_modified=1_700_000_000.0,
        duration_sec=60.0,
        width=1920,
        height=1080,
        fps=24.0,
        video_codec="h264",
        audio_codec="aac",
        has_audio=1,
        status="unreviewed",
        notes="",
        created_at="2024-01-01T00:00:00+00:00",
        updated_at="2024-01-01T00:00:00+00:00",
        media_kind="video",
        role="source",
        parent_id=None,
        in_ms=None,
        out_ms=None,
        extract_kind=None,
    )
    base.update(overrides)
    return MediaItem(**base)


def add_source(
    catalog: Catalog,
    path: Path,
    *,
    media_kind: str = "video",
    has_audio: bool | None = True,
    **meta,
) -> MediaItem:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
    mid, _ = catalog.add_or_update_file(
        path,
        media_kind=media_kind,
        has_audio=has_audio,
        duration_sec=meta.pop("duration_sec", 60.0),
        width=meta.pop("width", 1920 if media_kind == "video" else None),
        height=meta.pop("height", 1080 if media_kind == "video" else None),
        fps=meta.pop("fps", 24.0 if media_kind == "video" else None),
        **meta,
    )
    item = catalog.get(mid)
    assert item is not None
    return item
