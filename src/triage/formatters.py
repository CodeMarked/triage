"""Pure display formatters shared by the main window and workers."""

from __future__ import annotations

from collections.abc import Sequence


def _kind_label(kind: str) -> str:
    """User-facing name for extract_kind (internal values stay av|audio)."""
    return "audio" if kind == "audio" else "video"


# Catalog stores skip; the deck button and filters say Ignore.
_STATUS_LABELS = {
    "unreviewed": "Unreviewed",
    "hero": "Hero",
    "keep": "Keep",
    "skip": "Ignore",
}


def _status_label(status: str) -> str:
    """User-facing name for a catalog status."""
    return _STATUS_LABELS.get(status, status)


def _fmt_size(n: int | None) -> str:
    if not n:
        return ""
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _fmt_duration(sec: float | None) -> str:
    if sec is None:
        return ""
    s = int(sec)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _fmt_clock(ms: int) -> str:
    s = max(0, int(ms) // 1000)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _fmt_res(w: int | None, h: int | None, fps: float | None) -> str:
    parts = []
    if w and h:
        parts.append(f"{w}x{h}")
    if fps:
        parts.append(f"{fps:.3g} fps")
    return " ".join(parts)


def _fmt_audio_tech(sample_rate: int | None, channels: int | None) -> str:
    parts: list[str] = []
    if sample_rate:
        if sample_rate >= 1000 and sample_rate % 1000 == 0:
            parts.append(f"{sample_rate // 1000} kHz")
        else:
            parts.append(f"{sample_rate} Hz")
    if channels:
        parts.append(f"{channels}ch")
    return " · ".join(parts)


_NOTE_ENTRY_SEP = "\x1e"  # ASCII Record Separator


def parse_note_entries(raw: str) -> list[str]:
    """Split catalog notes into entries. One note (no RS) stays a single item."""
    if not raw:
        return []
    if _NOTE_ENTRY_SEP not in raw:
        return [raw]
    return [part for part in raw.split(_NOTE_ENTRY_SEP) if part != ""]


def sanitize_note_entry(text: str) -> str:
    """Strip record separators and surrounding whitespace from composer text."""
    return text.replace(_NOTE_ENTRY_SEP, "").strip()


def join_note_entries(entries: Sequence[str]) -> str:
    """Encode note entries for media.notes. One entry stays a plain string."""
    parts = [sanitize_note_entry(e) for e in entries]
    return _NOTE_ENTRY_SEP.join(p for p in parts if p)


def format_notes_for_export(raw: str) -> str:
    """Human-readable notes for CSV/JSON/EDL (blank line between entries)."""
    return "\n\n".join(parse_note_entries(raw))
