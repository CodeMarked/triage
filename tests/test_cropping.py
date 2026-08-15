"""Crop naming/paths and mocked ffmpeg crop_range."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from triage.cropping import (
    CropRange,
    crop_batch,
    crop_filename,
    crop_range,
    find_orphan_crop_files,
    path_is_under,
    planned_crop_paths,
    probe_output_duration_sec,
)
from triage.db import CroppedFileRecord
from triage.tools import CancelledError
from tests.helpers import add_source, make_item


def _parent(**kw):
    defaults = dict(
        id=42,
        filename="Interview.mp4",
        path=r"C:\media\Interview.mp4",
        audio_codec="aac",
    )
    defaults.update(kw)
    return make_item(**defaults)


class TestCropFilename:
    def test_av_mov_name(self):
        name = crop_filename(
            _parent(),
            CropRange(1000, 2500, "keep", "av"),
        )
        assert name == "Interview_p42_1000ms-2500ms.mov"

    @pytest.mark.parametrize("fmt,ext", [("wav", "wav"), ("m4a", "m4a"), (".WAV", "wav")])
    def test_audio_format(self, fmt, ext):
        name = crop_filename(
            _parent(),
            CropRange(0, 500, "hero", "audio"),
            audio_format=fmt,
        )
        assert name.endswith(f"_audio.{ext}")
        assert "_p42_" in name

    def test_planned_paths_are_flat(self, tmp_path: Path):
        dest = tmp_path / "selects"
        ranges = [
            CropRange(0, 1000, "keep", "av"),
            CropRange(0, 1000, "keep", "audio"),
        ]
        paths = planned_crop_paths(
            _parent(), ranges, dest_dir=dest, audio_format="m4a"
        )
        assert paths[0].parent == dest
        assert paths[1].parent == dest
        assert paths[1].suffix == ".m4a"


class TestOrphanCrops:
    def test_find_orphans(self, catalog, tmp_path: Path):
        tracked = tmp_path / "tracked.mov"
        orphan = tmp_path / "orphan.mov"
        tracked.write_bytes(b"x")
        orphan.write_bytes(b"y")
        parent = add_source(catalog, tmp_path / "p.mp4")
        (tmp_path / "p.mp4").write_bytes(b"x")
        catalog.add_cropped_file(
            parent.id,
            CroppedFileRecord(
                path=str(tracked.resolve()),
                filename=tracked.name,
                in_ms=0,
                out_ms=1000,
                status="keep",
                extract_kind="av",
            ),
        )
        found = find_orphan_crop_files(catalog, [tracked, orphan, tmp_path / "missing.mov"])
        assert found == [orphan]


class TestCropRangeMocked:
    def test_unknown_kind(self, tmp_path: Path):
        with pytest.raises(ValueError, match="extract_kind"):
            crop_range(
                _parent(),
                CropRange(0, 1000, "keep", "bogus"),
                tmp_path,
            )

    def test_no_ffmpeg(self, tmp_path: Path):
        with (
            patch("triage.cropping.resolve_ffmpeg", return_value=None),
            patch("triage.cropping.path_is_file_quick", return_value=True),
        ):
            with pytest.raises(RuntimeError, match="ffmpeg"):
                crop_range(
                    _parent(path=str(tmp_path / "a.mp4")),
                    CropRange(0, 1000, "keep", "av"),
                    tmp_path,
                )

    def test_missing_source(self, tmp_path: Path):
        with (
            patch("triage.cropping.resolve_ffmpeg", return_value="ffmpeg"),
            patch("triage.cropping.path_is_file_quick", return_value=False),
        ):
            with pytest.raises(FileNotFoundError):
                crop_range(
                    _parent(),
                    CropRange(0, 1000, "keep", "av"),
                    tmp_path,
                )

    def test_dest_must_not_equal_source(self, tmp_path: Path):
        src = tmp_path / "Interview.mp4"
        src.write_bytes(b"x")
        parent = _parent(path=str(src), id=42, filename="Interview.mp4")
        with (
            patch("triage.cropping.resolve_ffmpeg", return_value="ffmpeg"),
            patch("triage.cropping.path_is_file_quick", return_value=True),
            patch("triage.cropping.crop_filename", return_value=src.name),
        ):
            with pytest.raises(ValueError, match="must not overwrite the source"):
                crop_range(
                    parent,
                    CropRange(0, 1000, "keep", "av"),
                    tmp_path,
                )

    def test_path_is_under(self, tmp_path: Path):
        root = tmp_path / "cropped"
        nested = root / "a" / "b.mov"
        nested.parent.mkdir(parents=True)
        nested.write_bytes(b"x")
        assert path_is_under(nested, [root])
        assert path_is_under(root, [root])
        assert not path_is_under(tmp_path / "other.mov", [root])

    def test_av_stream_copy_happy(self, tmp_path: Path):
        src = tmp_path / "src.mp4"
        src.write_bytes(b"x")
        parent = _parent(path=str(src), id=7, filename="src.mp4")

        def fake_run(cmd, should_cancel=None, timeout_sec=0.0):
            assert "-c" in cmd and "copy" in cmd
            assert "-ss" in cmd and cmd[cmd.index("-ss") + 1] == "1.000"
            Path(cmd[-1]).write_bytes(b"cropped")
            return MagicMock(returncode=0, stderr="", stdout="")

        with (
            patch("triage.cropping.resolve_ffmpeg", return_value="ffmpeg"),
            patch("triage.cropping.path_is_file_quick", return_value=True),
            patch("triage.cropping.run_ffmpeg_cancellable", side_effect=fake_run),
            patch("triage.cropping.preserve_timestamps"),
        ):
            out = crop_range(
                parent,
                CropRange(1000, 4000, "hero", "av"),
                tmp_path / "cropped",
            )
        assert out.path.is_file()
        assert out.container == "mov"
        assert out.duration_sec == 3.0
        assert out.filename.endswith(".mov")

    def test_av_uses_probed_duration(self, tmp_path: Path):
        src = tmp_path / "src.mp4"
        src.write_bytes(b"x")
        parent = _parent(path=str(src), id=7, filename="src.mp4")

        def fake_run(cmd, should_cancel=None, timeout_sec=0.0):
            Path(cmd[-1]).write_bytes(b"cropped")
            return MagicMock(returncode=0, stderr="", stdout="")

        with (
            patch("triage.cropping.resolve_ffmpeg", return_value="ffmpeg"),
            patch("triage.cropping.path_is_file_quick", return_value=True),
            patch("triage.cropping.run_ffmpeg_cancellable", side_effect=fake_run),
            patch("triage.cropping.preserve_timestamps"),
            patch(
                "triage.cropping.probe_output_duration_sec",
                return_value=3.8,
            ),
        ):
            out = crop_range(
                parent,
                CropRange(1000, 4000, "hero", "av"),
                tmp_path / "cropped",
            )
        assert out.duration_sec == 3.8

    def test_probe_output_duration_parses_json(self, tmp_path: Path):
        media = tmp_path / "out.mov"
        media.write_bytes(b"x")

        def fake_hidden(cmd, **kwargs):
            return MagicMock(returncode=0, stdout='{"format": {"duration": "2.5"}}')

        with (
            patch("triage.cropping.resolve_ffprobe", return_value="ffprobe"),
            patch("triage.cropping.run_hidden", side_effect=fake_hidden),
        ):
            assert probe_output_duration_sec(media) == 2.5

    def test_wav_pcm_command(self, tmp_path: Path):
        src = tmp_path / "src.mp4"
        src.write_bytes(b"x")
        parent = _parent(path=str(src))
        seen = {}

        def fake_run(cmd, should_cancel=None, timeout_sec=0.0):
            seen["cmd"] = cmd
            Path(cmd[-1]).write_bytes(b"wav")
            return MagicMock(returncode=0, stderr="", stdout="")

        with (
            patch("triage.cropping.resolve_ffmpeg", return_value="ffmpeg"),
            patch("triage.cropping.path_is_file_quick", return_value=True),
            patch("triage.cropping.run_ffmpeg_cancellable", side_effect=fake_run),
            patch("triage.cropping.preserve_timestamps"),
        ):
            out = crop_range(
                parent,
                CropRange(0, 1000, "keep", "audio"),
                tmp_path / "audio",
                audio_format="wav",
            )
        assert "pcm_s16le" in seen["cmd"]
        assert "-vn" in seen["cmd"]
        assert out.audio_codec == "pcm_s16le"
        assert out.container == "wav"

    def test_m4a_falls_back_to_aac(self, tmp_path: Path):
        src = tmp_path / "src.mp4"
        src.write_bytes(b"x")
        parent = _parent(path=str(src), audio_codec="aac")
        calls = []

        def fake_run(cmd, should_cancel=None, timeout_sec=0.0):
            calls.append(cmd)
            if "copy" in cmd:
                raise RuntimeError("copy failed")
            Path(cmd[-1]).write_bytes(b"m4a")
            return MagicMock(returncode=0, stderr="", stdout="")

        with (
            patch("triage.cropping.resolve_ffmpeg", return_value="ffmpeg"),
            patch("triage.cropping.path_is_file_quick", return_value=True),
            patch("triage.cropping.run_ffmpeg_cancellable", side_effect=fake_run),
            patch("triage.cropping.preserve_timestamps"),
        ):
            out = crop_range(
                parent,
                CropRange(0, 1000, "keep", "audio"),
                tmp_path / "audio",
                audio_format="m4a",
            )
        assert len(calls) == 2
        assert "aac" in calls[1]
        assert out.audio_codec == "aac"

    def test_exists_without_overwrite(self, tmp_path: Path):
        src = tmp_path / "src.mp4"
        src.write_bytes(b"x")
        parent = _parent(path=str(src), id=1, filename="src.mp4")
        dest_dir = tmp_path / "cropped"
        dest_dir.mkdir()
        name = crop_filename(parent, CropRange(0, 1000, "keep", "av"))
        (dest_dir / name).write_bytes(b"old")
        with (
            patch("triage.cropping.resolve_ffmpeg", return_value="ffmpeg"),
            patch("triage.cropping.path_is_file_quick", return_value=True),
        ):
            with pytest.raises(FileExistsError):
                crop_range(parent, CropRange(0, 1000, "keep", "av"), dest_dir)

    def test_cancel_propagates(self, tmp_path: Path):
        src = tmp_path / "src.mp4"
        src.write_bytes(b"x")
        parent = _parent(path=str(src))

        def fake_run(cmd, should_cancel=None, timeout_sec=0.0):
            raise CancelledError("Cancelled")

        with (
            patch("triage.cropping.resolve_ffmpeg", return_value="ffmpeg"),
            patch("triage.cropping.path_is_file_quick", return_value=True),
            patch("triage.cropping.run_ffmpeg_cancellable", side_effect=fake_run),
        ):
            with pytest.raises(CancelledError):
                crop_range(
                    parent,
                    CropRange(0, 1000, "keep", "av"),
                    tmp_path / "cropped",
                )

    def test_batch_aggregates(self, tmp_path: Path):
        src = tmp_path / "src.mp4"
        src.write_bytes(b"x")
        parent = _parent(path=str(src), id=3, filename="src.mp4")

        def fake_run(cmd, should_cancel=None, timeout_sec=0.0):
            Path(cmd[-1]).write_bytes(b"ok")
            return MagicMock(returncode=0, stderr="", stdout="")

        with (
            patch("triage.cropping.resolve_ffmpeg", return_value="ffmpeg"),
            patch("triage.cropping.path_is_file_quick", return_value=True),
            patch("triage.cropping.run_ffmpeg_cancellable", side_effect=fake_run),
            patch("triage.cropping.preserve_timestamps"),
        ):
            files, result = crop_batch(
                parent,
                [
                    CropRange(0, 1000, "keep", "av"),
                    CropRange(0, 1000, "keep", "bogus"),
                ],
                dest_dir=tmp_path / "cropped",
            )
        assert len(files) == 1
        assert result.ok == 1
        assert result.failed == 1
