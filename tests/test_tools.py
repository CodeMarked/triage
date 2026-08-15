"""Tool discovery and cancellable ffmpeg."""

from __future__ import annotations

import io
import subprocess
from unittest.mock import MagicMock, patch

import pytest

import triage.tools as tools
from triage.tools import CancelledError, FfmpegTimeoutError, run_ffmpeg_cancellable


@pytest.fixture(autouse=True)
def _clear_tool_caches():
    tools.refresh_ffmpeg_cache()
    tools.refresh_vlc_cache()
    yield
    tools.refresh_ffmpeg_cache()
    tools.refresh_vlc_cache()


class TestResolveTools:
    def test_resolve_ffmpeg_path_and_cache(self):
        with patch("triage.tools.shutil.which", return_value=r"C:\bin\ffmpeg.exe"):
            assert tools.resolve_ffmpeg() == r"C:\bin\ffmpeg.exe"
            with patch("triage.tools.shutil.which", return_value=None):
                assert tools.resolve_ffmpeg() == r"C:\bin\ffmpeg.exe"

    def test_resolve_ffmpeg_local_fallback(self, tmp_path, monkeypatch):
        monkeypatch.setattr(tools, "_candidate_local_bin_dirs", lambda: [tmp_path])
        monkeypatch.setattr(tools.sys, "frozen", False, raising=False)
        (tmp_path / "ffmpeg.exe").write_bytes(b"x")
        with patch("triage.tools.shutil.which", return_value=None):
            tools.refresh_ffmpeg_cache()
            assert tools.resolve_ffmpeg() is not None

    def test_resolve_ffmpeg_frozen_skips_local_fallback(self, tmp_path, monkeypatch):
        monkeypatch.setattr(tools, "_candidate_local_bin_dirs", lambda: [tmp_path])
        monkeypatch.setattr(tools.sys, "frozen", True, raising=False)
        (tmp_path / "ffmpeg.exe").write_bytes(b"x")
        with patch("triage.tools.shutil.which", return_value=None):
            tools.refresh_ffmpeg_cache()
            assert tools.resolve_ffmpeg() is None

    def test_unavailable_and_ffprobe(self):
        with (
            patch("triage.tools.shutil.which", return_value=None),
            patch("triage.tools._find_in_dirs", return_value=None),
        ):
            tools.refresh_ffmpeg_cache()
            assert tools.ffmpeg_available() is False
            assert tools.winget_available() is False
        with patch(
            "triage.tools.shutil.which",
            side_effect=lambda n: r"C:\ffprobe.exe" if n == "ffprobe" else None,
        ):
            tools.refresh_ffmpeg_cache()
            assert tools.resolve_ffprobe() == r"C:\ffprobe.exe"

    def test_resolve_vlc_path_which_and_cache(self):
        with patch("triage.tools.shutil.which", return_value=r"C:\VideoLAN\vlc.exe"):
            assert tools.resolve_vlc() == r"C:\VideoLAN\vlc.exe"
            with patch("triage.tools.shutil.which", return_value=None):
                assert tools.resolve_vlc() == r"C:\VideoLAN\vlc.exe"

    def test_resolve_vlc_common_install_fallback(self, tmp_path, monkeypatch):
        tools.refresh_vlc_cache()
        vlc_dir = tmp_path / "VideoLAN" / "VLC"
        vlc_dir.mkdir(parents=True)
        lib = vlc_dir / "libvlc.dll"
        lib.write_bytes(b"x")
        monkeypatch.setenv("ProgramFiles", str(tmp_path))
        monkeypatch.delenv("ProgramFiles(x86)", raising=False)
        monkeypatch.delenv("LOCALAPPDATA", raising=False)
        with patch("triage.tools.shutil.which", return_value=None):
            assert tools.resolve_vlc() == str(lib)

    def test_resolve_vlc_none(self, monkeypatch):
        tools.refresh_vlc_cache()
        monkeypatch.delenv("ProgramFiles", raising=False)
        monkeypatch.delenv("ProgramFiles(x86)", raising=False)
        monkeypatch.delenv("LOCALAPPDATA", raising=False)
        with patch("triage.tools.shutil.which", return_value=None):
            assert tools.resolve_vlc() is None


class TestInstallAndVlc:
    def test_install_ffmpeg_branches(self):
        with patch("triage.tools.shutil.which", return_value=None):
            ok, msg = tools.install_ffmpeg_via_winget()
            assert not ok and "winget" in msg.lower()

        proc = MagicMock(returncode=0, stdout="ok", stderr="")
        with (
            patch("triage.tools.shutil.which", return_value="winget"),
            patch("triage.tools.subprocess.run", return_value=proc),
            patch("triage.tools.ffmpeg_available", return_value=True),
            patch("triage.tools.resolve_ffmpeg", return_value=r"C:\ffmpeg.exe"),
        ):
            ok, _ = tools.install_ffmpeg_via_winget()
            assert ok

        with (
            patch("triage.tools.shutil.which", return_value="winget"),
            patch(
                "triage.tools.subprocess.run",
                side_effect=subprocess.TimeoutExpired("winget", 1),
            ),
        ):
            ok, msg = tools.install_ffmpeg_via_winget()
            assert not ok and "timed out" in msg

    def test_vlc_unavailable_paths(self):
        with patch("triage.tools.vlc_python_available", return_value=False):
            assert "python-vlc" in tools.vlc_status_message()
        with patch("triage.tools.shutil.which", return_value=None):
            ok, _ = tools.install_vlc_via_winget()
            assert not ok

    def test_vlc_import_oserror_missing_libvlc(self, monkeypatch):
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "vlc":
                raise OSError("Could not find module 'libvlc.dll'")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)
        tools.refresh_vlc_cache()
        assert tools.vlc_python_available() is True
        assert tools.vlc_available() is False
        assert "libVLC" in tools.vlc_status_message()


class TestRunFfmpegCancellable:
    def test_success_and_cancel(self):
        proc = MagicMock()
        proc.poll.side_effect = [None, 0]
        proc.stdout = io.StringIO("out")
        proc.stderr = io.StringIO("err")
        with (
            patch("triage.tools.popen_hidden", return_value=proc),
            patch("triage.tools.time.sleep"),
        ):
            result = run_ffmpeg_cancellable(["ffmpeg", "-version"], poll_interval=0)
        assert result.returncode == 0
        assert result.stdout == "out"
        assert result.stderr == "err"

        proc2 = MagicMock()
        proc2.poll.return_value = None
        proc2.stdout = io.StringIO("")
        proc2.stderr = io.StringIO("")
        with (
            patch("triage.tools.popen_hidden", return_value=proc2),
            patch("triage.tools.kill_process") as kill,
            patch("triage.tools.time.sleep"),
        ):
            with pytest.raises(CancelledError):
                run_ffmpeg_cancellable(
                    ["ffmpeg"], should_cancel=lambda: True, poll_interval=0
                )
            kill.assert_called_once_with(proc2)

    def test_timeout_kills_and_raises(self):
        proc = MagicMock()
        proc.poll.return_value = None
        proc.stdout = io.StringIO("")
        proc.stderr = io.StringIO("")
        monotonic = iter([100.0, 100.0, 200.0])  # start, still inside, then past timeout
        with (
            patch("triage.tools.popen_hidden", return_value=proc),
            patch("triage.tools.kill_process") as kill,
            patch("triage.tools.time.sleep"),
            patch("triage.tools.time.monotonic", side_effect=lambda: next(monotonic)),
        ):
            with pytest.raises(FfmpegTimeoutError, match="timed out after 60"):
                run_ffmpeg_cancellable(["ffmpeg"], poll_interval=0, timeout_sec=60)
            kill.assert_called_once_with(proc)

    def test_cancel_wins_before_timeout(self):
        proc = MagicMock()
        proc.poll.return_value = None
        proc.stdout = io.StringIO("")
        proc.stderr = io.StringIO("")
        with (
            patch("triage.tools.popen_hidden", return_value=proc),
            patch("triage.tools.kill_process") as kill,
            patch("triage.tools.time.sleep"),
            patch("triage.tools.time.monotonic", return_value=0.0),
        ):
            with pytest.raises(CancelledError):
                run_ffmpeg_cancellable(
                    ["ffmpeg"],
                    should_cancel=lambda: True,
                    poll_interval=0,
                    timeout_sec=3600,
                )
            kill.assert_called_once_with(proc)
