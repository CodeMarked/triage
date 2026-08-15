"""Mocked ffprobe probe_media + scan_into_catalog edge cases."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from triage.scanner import _image_probe_sane, probe_media, scan_into_catalog


class TestImageProbeSane:
    def test_sane_and_not(self):
        assert _image_probe_sane({"width": 100, "height": 50})
        assert not _image_probe_sane({"width": 0, "height": 50})
        assert not _image_probe_sane({"width": None, "height": 50})
        assert not _image_probe_sane({})


class TestProbeMedia:
    def test_caption_without_ffprobe(self, tmp_path: Path):
        p = tmp_path / "a.srt"
        p.write_text(
            "1\n00:00:00,000 --> 00:00:02,500\nHi\n",
            encoding="utf-8",
        )
        info = probe_media(p)
        assert info["media_kind"] == "caption"
        assert info["role"] == "sidecar"
        assert info["duration_sec"] == 2.5
        assert info["has_audio"] is False

    def test_image_defaults_without_ffprobe(self, tmp_path: Path):
        p = tmp_path / "a.jpg"
        p.write_bytes(b"x")
        with patch("triage.scanner._ffprobe_bin", return_value=None):
            info = probe_media(p)
        assert info["media_kind"] == "image"
        assert info["has_audio"] is False

    def test_audio_defaults_without_ffprobe(self, tmp_path: Path):
        p = tmp_path / "a.wav"
        p.write_bytes(b"x")
        with patch("triage.scanner._ffprobe_bin", return_value=None):
            info = probe_media(p)
        assert info["media_kind"] == "audio"
        assert info["has_audio"] is True

    def test_video_probe_streams(self, tmp_path: Path):
        p = tmp_path / "a.mp4"
        p.write_bytes(b"x")
        payload = {
            "format": {"duration": "12.5", "format_name": "mov,mp4"},
            "streams": [
                {
                    "codec_type": "video",
                    "width": 1920,
                    "height": 1080,
                    "codec_name": "h264",
                    "avg_frame_rate": "24/1",
                    "disposition": {},
                },
                {
                    "codec_type": "audio",
                    "codec_name": "aac",
                    "sample_rate": "48000",
                    "channels": 2,
                },
            ],
        }
        proc = MagicMock(returncode=0, stdout=json.dumps(payload))
        with (
            patch("triage.scanner._ffprobe_bin", return_value="ffprobe"),
            patch("triage.scanner.run_hidden", return_value=proc),
        ):
            info = probe_media(p)
        assert info["media_kind"] == "video"
        assert info["duration_sec"] == 12.5
        assert info["width"] == 1920
        assert info["fps"] == 24.0
        assert info["has_audio"] is True
        assert info["audio_channels"] == 2

    def test_attached_pic_ignored_for_video(self, tmp_path: Path):
        p = tmp_path / "song.mp3"
        p.write_bytes(b"x")
        payload = {
            "format": {"duration": "3"},
            "streams": [
                {
                    "codec_type": "video",
                    "width": 600,
                    "height": 600,
                    "codec_name": "mjpeg",
                    "disposition": {"attached_pic": 1},
                },
                {
                    "codec_type": "audio",
                    "codec_name": "mp3",
                    "sample_rate": "44100",
                    "channels": 2,
                },
            ],
        }
        proc = MagicMock(returncode=0, stdout=json.dumps(payload))
        with (
            patch("triage.scanner._ffprobe_bin", return_value="ffprobe"),
            patch("triage.scanner.run_hidden", return_value=proc),
        ):
            info = probe_media(p)
        assert info["media_kind"] == "audio"
        assert info["width"] is None

    def test_ffprobe_failure_falls_back(self, tmp_path: Path):
        p = tmp_path / "a.mp4"
        p.write_bytes(b"x")
        proc = MagicMock(returncode=1, stdout="")
        with (
            patch("triage.scanner._ffprobe_bin", return_value="ffprobe"),
            patch("triage.scanner.run_hidden", return_value=proc),
        ):
            info = probe_media(p)
        assert info["media_kind"] == "video"
        assert info["duration_sec"] is None


class TestScanIntoCatalog:
    def test_scan_adds_and_links(self, catalog, tmp_path: Path):
        v = tmp_path / "talk.mp4"
        c = tmp_path / "talk.srt"
        v.write_bytes(b"x")
        c.write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n", encoding="utf-8")
        with patch("triage.scanner.probe_media", side_effect=lambda p: {
            "file_size": 1,
            "date_created": 1.0,
            "date_modified": 1.0,
            "duration_sec": 10.0 if p.suffix == ".mp4" else 1.0,
            "width": 1920 if p.suffix == ".mp4" else None,
            "height": 1080 if p.suffix == ".mp4" else None,
            "fps": 24.0 if p.suffix == ".mp4" else None,
            "video_codec": "h264" if p.suffix == ".mp4" else None,
            "audio_codec": "aac" if p.suffix == ".mp4" else None,
            "sample_rate": None,
            "audio_channels": None,
            "container": p.suffix.lstrip("."),
            "has_audio": True if p.suffix == ".mp4" else False,
            "media_kind": "video" if p.suffix == ".mp4" else "caption",
            "role": "source" if p.suffix == ".mp4" else "sidecar",
        }):
            result = scan_into_catalog(catalog, [tmp_path])
        assert result.added == 2
        caps = [i for i in catalog.list_media() if i.media_kind == "caption"]
        assert caps and caps[0].linked_media_id is not None

    def test_dng_skipped_without_dims(self, catalog, tmp_path: Path):
        dng = tmp_path / "raw.dng"
        dng.write_bytes(b"x")
        with patch(
            "triage.scanner.probe_media",
            return_value={
                "file_size": 1,
                "date_created": 1.0,
                "date_modified": 1.0,
                "duration_sec": None,
                "width": None,
                "height": None,
                "fps": None,
                "video_codec": None,
                "audio_codec": None,
                "sample_rate": None,
                "audio_channels": None,
                "container": "dng",
                "has_audio": False,
                "media_kind": "image",
            },
        ):
            result = scan_into_catalog(catalog, [dng])
        assert result.skipped == 1
        assert result.added == 0

    def test_unsupported_counted(self, catalog, tmp_path: Path):
        bad = tmp_path / "notes.txt"
        bad.write_text("x", encoding="utf-8")
        result = scan_into_catalog(catalog, [bad])
        assert result.unsupported == 1
        assert "notes.txt" in result.unsupported_names

    def test_cancel_stops(self, catalog, tmp_path: Path):
        (tmp_path / "a.mp4").write_bytes(b"x")
        (tmp_path / "b.mp4").write_bytes(b"x")
        result = scan_into_catalog(
            catalog, [tmp_path], should_cancel=lambda: True
        )
        assert result.added == 0

    def test_unchanged_skips_probe(self, catalog, tmp_path: Path):
        clip = tmp_path / "same.mp4"
        clip.write_bytes(b"abc")
        meta = {
            "file_size": clip.stat().st_size,
            "date_created": clip.stat().st_ctime,
            "date_modified": clip.stat().st_mtime,
            "duration_sec": 1.0,
            "width": 64,
            "height": 36,
            "fps": 24.0,
            "video_codec": "h264",
            "audio_codec": "aac",
            "sample_rate": None,
            "audio_channels": None,
            "container": "mp4",
            "has_audio": True,
            "media_kind": "video",
            "role": "source",
        }
        with patch("triage.scanner.probe_media", return_value=meta) as probe:
            first = scan_into_catalog(catalog, [clip])
            assert first.added == 1
            assert probe.call_count == 1
            second = scan_into_catalog(catalog, [clip])
            assert second.unchanged == 1
            assert second.added == 0
            assert second.updated == 0
            assert probe.call_count == 1
