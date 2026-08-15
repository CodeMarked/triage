"""Pure display formatters + CLI startup path resolution."""

from __future__ import annotations

from pathlib import Path

from triage.dialogs import resolve_startup
from triage.formatters import (
    _fmt_audio_tech,
    _fmt_clock,
    _fmt_duration,
    _fmt_res,
    _fmt_size,
    _kind_label,
    _status_label,
    format_notes_for_export,
    join_note_entries,
    parse_note_entries,
    sanitize_note_entry,
)


class TestFormatters:
    def test_labels_and_sizes(self):
        assert _kind_label("audio") == "audio"
        assert _kind_label("av") == "video"
        assert _status_label("skip") == "Ignore"
        assert _status_label("hero") == "Hero"
        assert _status_label("keep") == "Keep"
        assert _status_label("unreviewed") == "Unreviewed"
        assert _fmt_size(None) == "" and _fmt_size(0) == ""
        assert _fmt_size(500) == "500 B"
        assert _fmt_size(2048) == "2.0 KB"
        assert _fmt_size(1_048_576) == "1.0 MB"

    def test_clock_duration_res_audio(self):
        assert _fmt_duration(None) == ""
        assert _fmt_duration(65) == "1:05"
        assert _fmt_duration(3661) == "1:01:01"
        assert _fmt_clock(0) == "0:00"
        assert _fmt_clock(-1) == "0:00"
        assert _fmt_clock(65_000) == "1:05"
        assert _fmt_res(1920, 1080, 24.0) == "1920x1080 24 fps"
        assert _fmt_res(None, None, 29.97) == "30 fps"  # :.3g
        assert _fmt_audio_tech(48000, 2) == "48 kHz · 2ch"
        assert _fmt_audio_tech(44100, None) == "44100 Hz"


class TestNoteEntries:
    def test_one_note_keeps_internal_newlines(self):
        note = "line one\nline two\n\nparagraph"
        assert parse_note_entries(note) == [note]
        assert join_note_entries([note]) == note
        assert format_notes_for_export(note) == note

    def test_empty_and_roundtrip(self):
        assert parse_note_entries("") == []
        assert join_note_entries([]) == ""
        assert format_notes_for_export("") == ""
        encoded = join_note_entries(["first", "second\nwith wrap"])
        assert parse_note_entries(encoded) == ["first", "second\nwith wrap"]
        assert format_notes_for_export(encoded) == "first\n\nsecond\nwith wrap"

    def test_sanitize_strips_separator_and_whitespace(self):
        assert sanitize_note_entry("  hi\x1ethere  ") == "hithere"
        assert sanitize_note_entry("   ") == ""
        assert join_note_entries(["", "keep", "\x1e"]) == "keep"


class TestResolveStartup:
    def test_cli_path(self, tmp_path: Path):
        from triage.db import ensure_project_layout

        db = ensure_project_layout(tmp_path / "proj")
        result = resolve_startup(["triage", str(db)])
        assert result is not None
        assert result.path == db
        assert result.created_new is False
