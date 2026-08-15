"""SRT/VTT caption parsing."""

from __future__ import annotations

from pathlib import Path

import pytest

from triage.captions import (
    Cue,
    caption_file_contains,
    cues_duration_sec,
    cues_search_blob,
    format_cue_clock,
    parse_caption_file,
    parse_timestamp,
)


class TestParseTimestamp:
    """HH:MM:SS / MM:SS, comma or dot; frac pad/truncate. Invalid → None."""

    @pytest.mark.parametrize(
        "token,expected_ms",
        [
            ("00:00:00,000", 0),
            ("00:00:01,000", 1000),
            ("00:01:00.000", 60_000),
            ("01:00:00,000", 3_600_000),
            ("1:02:03,004", 3_723_004),
            ("02:03,456", 123_456),  # MM:SS.mmm
            ("00:00:00.1", 100),  # pad frac
            ("00:00:00.12", 120),
            ("00:00:00.123", 123),
            ("  00:00:01,500  ", 1500),
            ("59:59.999", 3_599_999),
        ],
    )
    def test_valid_timestamps(self, token, expected_ms):
        assert parse_timestamp(token) == expected_ms

    @pytest.mark.parametrize(
        "token",
        [
            "",
            "abc",
            "1:2",
            "00:00",
            "00:00:00",
            "-->",
            "1:00:00:00,000",
            "00:00:00.1234",  # >3 fractional digits — fullmatch fails
            "not-a-time",
        ],
    )
    def test_invalid_timestamps(self, token):
        assert parse_timestamp(token) is None


class TestParseSrt:
    def test_basic_srt(self, tmp_path: Path):
        p = tmp_path / "a.srt"
        p.write_text(
            "1\n00:00:01,000 --> 00:00:02,500\nHello world\n\n"
            "2\n00:00:03,000 --> 00:00:04,000\nLine two\n",
            encoding="utf-8",
        )
        cues = parse_caption_file(p)
        assert len(cues) == 2
        assert cues[0] == Cue(1000, 2500, "Hello world", 0)
        assert cues[1].text == "Line two"
        assert cues[1].index == 1

    def test_inverted_times_swapped(self, tmp_path: Path):
        p = tmp_path / "inv.srt"
        p.write_text(
            "1\n00:00:05,000 --> 00:00:02,000\nBackwards\n",
            encoding="utf-8",
        )
        cues = parse_caption_file(p)
        assert cues[0].start_ms == 2000
        assert cues[0].end_ms == 5000

    def test_html_tags_stripped(self, tmp_path: Path):
        p = tmp_path / "tags.srt"
        p.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\n<b>Bold</b> and <i>italic</i>\n",
            encoding="utf-8",
        )
        assert parse_caption_file(p)[0].text == "Bold and italic"

    def test_empty_cue_text_skipped(self, tmp_path: Path):
        p = tmp_path / "empty.srt"
        p.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\n\n\n"
            "2\n00:00:01,000 --> 00:00:02,000\nKeep\n",
            encoding="utf-8",
        )
        cues = parse_caption_file(p)
        assert len(cues) == 1
        assert cues[0].text == "Keep"

    def test_multiline_cue(self, tmp_path: Path):
        p = tmp_path / "multi.srt"
        p.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nFirst\nSecond\n",
            encoding="utf-8",
        )
        assert parse_caption_file(p)[0].text == "First\nSecond"

    def test_bom_stripped(self, tmp_path: Path):
        p = tmp_path / "bom.srt"
        p.write_bytes(
            b"\xef\xbb\xbf1\n00:00:00,000 --> 00:00:01,000\nHi\n"
        )
        assert parse_caption_file(p)[0].text == "Hi"

    def test_missing_file_returns_empty(self, tmp_path: Path):
        assert parse_caption_file(tmp_path / "nope.srt") == []

    def test_latin1_fallback(self, tmp_path: Path):
        p = tmp_path / "latin.srt"
        content = "1\n00:00:00,000 --> 00:00:01,000\nCaf\xe9\n"  # high latin-1 so utf-8-sig fails
        p.write_bytes(content.encode("latin-1"))
        cues = parse_caption_file(p)
        assert len(cues) == 1
        assert "Caf" in cues[0].text


class TestParseVtt:
    def test_webvtt_header_and_settings(self, tmp_path: Path):
        p = tmp_path / "a.vtt"
        p.write_text(
            "WEBVTT\n\n"
            "NOTE this is a note\n\n"
            "00:00:01.000 --> 00:00:02.000 align:start position:0%\n"
            "Hello VTT\n\n"
            "cue-id\n00:00:03.000 --> 00:00:04.000\n"
            "Second\n",
            encoding="utf-8",
        )
        cues = parse_caption_file(p)
        assert len(cues) == 2
        assert cues[0].text == "Hello VTT"
        assert cues[1].text == "Second"

    def test_style_and_region_skipped(self, tmp_path: Path):
        p = tmp_path / "style.vtt"
        p.write_text(
            "WEBVTT\n\n"
            "STYLE\n::cue { color: white; }\n\n"
            "REGION\nid:fred width:40%\n\n"
            "00:00:00.000 --> 00:00:01.000\nOk\n",
            encoding="utf-8",
        )
        cues = parse_caption_file(p)
        assert len(cues) == 1
        assert cues[0].text == "Ok"

    def test_webvtt_only_header(self, tmp_path: Path):
        p = tmp_path / "empty.vtt"
        p.write_text("WEBVTT\n", encoding="utf-8")
        assert parse_caption_file(p) == []


class TestCueHelpers:
    def test_cues_duration_sec(self):
        cues = [Cue(0, 1500, "a"), Cue(1000, 3500, "b")]
        assert cues_duration_sec(cues) == 3.5
        assert cues_duration_sec([]) is None

    def test_search_blob_and_contains(self, tmp_path: Path):
        p = tmp_path / "s.srt"
        p.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nHello World\n",
            encoding="utf-8",
        )
        assert cues_search_blob(parse_caption_file(p)) == "hello world"
        assert caption_file_contains(p, "HELLO")
        assert caption_file_contains(p, "world")
        assert not caption_file_contains(p, "xyz")
        assert not caption_file_contains(p, "")
        assert not caption_file_contains(p, "   ")
        assert not caption_file_contains(p, None)  # type: ignore[arg-type]


class TestFormatCueClock:
    def test_clock_formats(self):
        assert format_cue_clock(0) == "0:00"
        assert format_cue_clock(-1000) == "0:00"
        assert format_cue_clock(60_000) == "1:00"
        assert format_cue_clock(3_600_000) == "1:00:00"
