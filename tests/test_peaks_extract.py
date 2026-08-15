"""extract_peaks with mocked ffmpeg/ffprobe."""

from __future__ import annotations

import array
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from triage.peaks import (
    _probe_duration_sec,
    extract_peaks,
    pack_peaks_from_samples,
    unpack_peaks,
)


def _proc_with_pcm(pcm: bytes) -> MagicMock:
    proc = MagicMock()
    proc.stdout = MagicMock()
    proc.stderr = MagicMock()
    chunks = iter([pcm])  # then empty forever (avoid StopIteration flake)

    def _read(_n=0):
        try:
            return next(chunks)
        except StopIteration:
            return b""

    proc.stdout.read.side_effect = _read
    proc.poll.return_value = 0
    proc.wait.return_value = 0
    proc.stderr.read.return_value = b""
    return proc


class TestProbeDuration:
    def test_no_ffprobe(self, tmp_path: Path):
        with patch("triage.peaks.resolve_ffprobe", return_value=None):
            assert _probe_duration_sec(tmp_path / "a.mp4") is None

    def test_parses_json(self, tmp_path: Path):
        proc = MagicMock(returncode=0, stdout='{"format":{"duration":"12.5"}}')
        with (
            patch("triage.peaks.resolve_ffprobe", return_value="ffprobe"),
            patch("triage.peaks.run_hidden", return_value=proc),
        ):
            assert _probe_duration_sec(tmp_path / "a.mp4") == 12.5

    def test_rejects_non_positive(self, tmp_path: Path):
        proc = MagicMock(returncode=0, stdout='{"format":{"duration":"0"}}')
        with (
            patch("triage.peaks.resolve_ffprobe", return_value="ffprobe"),
            patch("triage.peaks.run_hidden", return_value=proc),
        ):
            assert _probe_duration_sec(tmp_path / "a.mp4") is None


class TestExtractPeaks:
    def test_bin_count_validation(self, tmp_path: Path):
        f = tmp_path / "a.mp4"
        f.write_bytes(b"x")
        with pytest.raises(ValueError, match="bin_count"):
            extract_peaks(f, bin_count=0)

    def test_missing_source(self, tmp_path: Path):
        with pytest.raises(FileNotFoundError):
            extract_peaks(tmp_path / "gone.mp4")

    def test_missing_ffmpeg(self, tmp_path: Path):
        f = tmp_path / "a.mp4"
        f.write_bytes(b"x")
        with patch("triage.peaks.resolve_ffmpeg", return_value=None):
            with pytest.raises(RuntimeError, match="ffmpeg"):
                extract_peaks(f)

    def test_cancel_during_stream(self, tmp_path: Path):
        f = tmp_path / "a.mp4"
        f.write_bytes(b"x")
        proc = MagicMock()
        proc.stdout = MagicMock()
        proc.stderr = MagicMock()
        proc.stdout.read.return_value = b""
        proc.poll.return_value = None
        proc.wait.return_value = -1
        proc.stderr.read.return_value = b""
        with (
            patch("triage.peaks.resolve_ffmpeg", return_value="ffmpeg"),
            patch("triage.peaks.popen_hidden", return_value=proc),
            patch("triage.peaks.kill_process"),
        ):
            with pytest.raises(RuntimeError, match="cancelled"):
                extract_peaks(f, duration_sec=1.0, should_cancel=lambda: True)

    def test_pcm_pipe_to_bins_with_duration(self, tmp_path: Path):
        f = tmp_path / "a.mp4"
        f.write_bytes(b"x")
        pcm = array.array("h", [0, 0, 0, 0]).tobytes()
        with (
            patch("triage.peaks.resolve_ffmpeg", return_value="ffmpeg"),
            patch("triage.peaks.popen_hidden", return_value=_proc_with_pcm(pcm)),
            patch("triage.peaks.kill_process"),
        ):
            blob = extract_peaks(f, bin_count=4, duration_sec=4 / 8000)
        mins, maxs = unpack_peaks(blob)
        assert len(mins) == 4
        assert mins == [0, 0, 0, 0]

    def test_ffmpeg_fail_no_samples(self, tmp_path: Path):
        f = tmp_path / "a.mp4"
        f.write_bytes(b"x")
        proc = MagicMock()
        proc.stdout = MagicMock()
        proc.stderr = MagicMock()
        proc.stdout.read.return_value = b""
        proc.poll.return_value = 1
        proc.wait.return_value = 1
        proc.stderr.read.return_value = b"boom\n"
        with (
            patch("triage.peaks.resolve_ffmpeg", return_value="ffmpeg"),
            patch("triage.peaks.popen_hidden", return_value=proc),
            patch("triage.peaks.kill_process"),
        ):
            with pytest.raises(RuntimeError, match="boom"):
                extract_peaks(f, bin_count=2, duration_sec=1.0)

    def test_probes_duration_when_omitted(self, tmp_path: Path):
        f = tmp_path / "a.mp4"
        f.write_bytes(b"x")
        pcm = array.array("h", [0, 100, -100, 0]).tobytes()
        with (
            patch("triage.peaks.resolve_ffmpeg", return_value="ffmpeg"),
            patch("triage.peaks._probe_duration_sec", return_value=4 / 8000),
            patch("triage.peaks.popen_hidden", return_value=_proc_with_pcm(pcm)),
            patch("triage.peaks.kill_process"),
        ):
            blob = extract_peaks(f, bin_count=4)
        assert len(unpack_peaks(blob)[0]) == 4

    def test_count_pass_when_probe_fails(self, tmp_path: Path):
        f = tmp_path / "a.mp4"
        f.write_bytes(b"x")
        pcm = array.array("h", [50, 50, 50, 50]).tobytes()
        with (
            patch("triage.peaks.resolve_ffmpeg", return_value="ffmpeg"),
            patch("triage.peaks._probe_duration_sec", return_value=None),
            patch(
                "triage.peaks.popen_hidden",
                side_effect=[_proc_with_pcm(pcm), _proc_with_pcm(pcm)],
            ),
            patch("triage.peaks.kill_process"),
        ):
            blob = extract_peaks(f, bin_count=4)
        mins, maxs = unpack_peaks(blob)
        assert len(mins) == 4
        assert maxs[0] >= mins[0]


assert pack_peaks_from_samples
