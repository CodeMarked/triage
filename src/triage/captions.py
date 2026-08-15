"""Parse SRT/VTT caption sidecars into timed cues (local, no external deps)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Cue:
    start_ms: int
    end_ms: int
    text: str
    index: int = 0


_TIME_TOKEN = re.compile(
    r"(?:(\d{1,2}):)?(\d{1,2}):(\d{1,2})[.,](\d{1,3})"
)
_ARROW = re.compile(r"\s*-->\s*")
_TAG = re.compile(r"<[^>]+>")
_NOTE_OR_STYLE = re.compile(r"^(NOTE|STYLE|REGION)\b", re.IGNORECASE)


def parse_timestamp(token: str) -> int | None:
    """Parse HH:MM:SS,mmm / MM:SS.mmm (comma or dot) → milliseconds."""
    m = _TIME_TOKEN.fullmatch(token.strip())
    if not m:
        return None
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2))
    seconds = int(m.group(3))
    frac = m.group(4)
    ms = int((frac + "000")[:3])  # pad/truncate to milliseconds
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + ms


def _clean_cue_text(lines: list[str]) -> str:
    parts: list[str] = []
    for line in lines:
        cleaned = _TAG.sub("", line).replace("\ufeff", "").strip()
        if cleaned:
            parts.append(cleaned)
    return "\n".join(parts)


def _parse_blocks(text: str) -> list[Cue]:
    """Shared block parser for SRT and VTT cue bodies."""
    body = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    if body.upper().startswith("WEBVTT"):
        first_nl = body.find("\n")
        body = body[first_nl + 1 :] if first_nl >= 0 else ""

    cues: list[Cue] = []
    blocks = re.split(r"\n\s*\n+", body.strip())
    for block in blocks:
        lines = [ln.strip() for ln in block.split("\n") if ln.strip() != ""]
        if not lines:
            continue
        if _NOTE_OR_STYLE.match(lines[0]):
            continue

        timing_idx = 0
        if "-->" not in lines[0] and len(lines) > 1 and "-->" in lines[1]:
            timing_idx = 1  # cue id (SRT index / VTT id)
        if "-->" not in lines[timing_idx]:
            continue

        parts = _ARROW.split(lines[timing_idx], maxsplit=1)
        if len(parts) != 2:
            continue
        start_tok = parts[0].strip().split()[0] if parts[0].strip() else ""
        end_raw = parts[1].strip().split()[0] if parts[1].strip() else ""  # drop VTT settings
        start_ms = parse_timestamp(start_tok)
        end_ms = parse_timestamp(end_raw)
        if start_ms is None or end_ms is None:
            continue
        if end_ms < start_ms:
            start_ms, end_ms = end_ms, start_ms
        text_lines = lines[timing_idx + 1 :]
        cue_text = _clean_cue_text(text_lines)
        if not cue_text:
            continue
        cues.append(
            Cue(
                start_ms=start_ms,
                end_ms=end_ms,
                text=cue_text,
                index=len(cues),
            )
        )
    return cues


def parse_caption_file(path: Path | str) -> list[Cue]:
    """Load and parse an .srt or .vtt file. Returns [] on missing/unreadable."""
    p = Path(path)
    try:
        raw = p.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        try:
            raw = p.read_text(encoding="latin-1")
        except OSError:
            return []
    return _parse_blocks(raw)


def cues_duration_sec(cues: list[Cue]) -> float | None:
    if not cues:
        return None
    return max(c.end_ms for c in cues) / 1000.0


def cues_search_blob(cues: list[Cue]) -> str:
    """Lowercased concatenation of cue texts for substring search."""
    return "\n".join(c.text for c in cues).lower()


def caption_file_contains(path: Path | str, query: str) -> bool:
    """True when *query* appears in any cue text (case-insensitive)."""
    q = (query or "").strip().lower()
    if not q:
        return False
    return q in cues_search_blob(parse_caption_file(path))


def format_cue_clock(ms: int) -> str:
    s = max(0, int(ms) // 1000)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"
