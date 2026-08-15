"""Locate ffmpeg/ffprobe. Packaged builds use PATH only."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

_FFMPEG_NAMES = ("ffmpeg.exe", "ffmpeg")
_FFPROBE_NAMES = ("ffprobe.exe", "ffprobe")

_ffmpeg_cache: str | None | bool = False  # False = unset
_ffprobe_cache: str | None | bool = False


def _subprocess_kwargs() -> dict:
    """Hide console windows when spawning tools on Windows."""
    kwargs: dict = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        kwargs["startupinfo"] = startupinfo
    return kwargs


def _candidate_local_bin_dirs() -> list[Path]:
    """Unpackaged extra search dirs (PATH is tried first)."""
    dirs: list[Path] = []
    pkg = Path(__file__).resolve().parent
    dirs.append(pkg / "bin")
    if pkg.parent.name == "src":
        dirs.append(pkg.parent.parent / "bin")
    local_root = os.environ.get("LOCALAPPDATA", "").strip()
    if local_root:
        dirs.append(Path(local_root) / "triage" / "bin")
    return dirs


def _find_in_dirs(names: tuple[str, ...]) -> str | None:
    for directory in _candidate_local_bin_dirs():
        for name in names:
            candidate = directory / name
            if candidate.is_file():
                return str(candidate)
    return None


def refresh_ffmpeg_cache() -> None:
    """Clear cached tool paths (call after install / PATH change)."""
    global _ffmpeg_cache, _ffprobe_cache
    _ffmpeg_cache = False
    _ffprobe_cache = False


def resolve_ffmpeg() -> str | None:
    """Absolute path to ffmpeg, or None."""
    global _ffmpeg_cache
    if _ffmpeg_cache is not False:
        return _ffmpeg_cache  # type: ignore[return-value]
    path = shutil.which("ffmpeg")
    if not path and not getattr(sys, "frozen", False):
        path = _find_in_dirs(_FFMPEG_NAMES)
    _ffmpeg_cache = path
    return path


def resolve_ffprobe() -> str | None:
    """Absolute path to ffprobe, or None."""
    global _ffprobe_cache
    if _ffprobe_cache is not False:
        return _ffprobe_cache  # type: ignore[return-value]
    path = shutil.which("ffprobe")
    if not path and not getattr(sys, "frozen", False):
        path = _find_in_dirs(_FFPROBE_NAMES)
    _ffprobe_cache = path
    return path


def ffmpeg_available() -> bool:
    return resolve_ffmpeg() is not None


def winget_available() -> bool:
    return shutil.which("winget") is not None


def install_ffmpeg_via_winget() -> tuple[bool, str]:
    """Run winget to install Gyan.FFmpeg. Returns (ok, message)."""
    winget = shutil.which("winget")
    if not winget:
        return False, (
            "winget was not found.\n\n"
            "Install FFmpeg manually:\n"
            "  winget install --id Gyan.FFmpeg -e\n"
            "or download an essentials build and add it to PATH,\n"
            "then restart Triage."
        )
    try:
        proc = subprocess.run(
            [
                winget,
                "install",
                "--id",
                "Gyan.FFmpeg",
                "-e",
                "--accept-package-agreements",
                "--accept-source-agreements",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=600,
            **_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return False, "winget install timed out. Try running it in a terminal."
    except OSError as exc:
        return False, f"Could not start winget: {exc}"

    refresh_ffmpeg_cache()
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    tail = "\n".join(out.strip().splitlines()[-25:]) if out.strip() else ""
    if proc.returncode == 0 or ffmpeg_available():
        if ffmpeg_available():
            return True, f"FFmpeg is available:\n{resolve_ffmpeg()}"
        return True, (
            "winget reported success, but this process cannot see ffmpeg yet.\n"
            "Restart Triage so PATH updates take effect.\n\n"
            + tail
        )
    return False, (
        "winget could not install FFmpeg.\n\n"
        f"Exit code: {proc.returncode}\n\n"
        f"{tail}\n\n"
        "Try in a terminal:\n"
        "  winget install --id Gyan.FFmpeg -e\n"
        "Then restart Triage."
    )


def ffmpeg_missing_message() -> str:
    return (
        "FFmpeg was not found on PATH.\n\n"
        "Triage needs a system FFmpeg install for waveforms, crop selections, and Encode (DNxHR).\n\n"
        "Recommended (Windows):\n"
        "  winget install --id Gyan.FFmpeg -e\n\n"
        "Then restart Triage.\n\n"
        "Without FFmpeg you can still watch and rate clips (VLC required separately)."
    )


_vlc_cache: bool | None = None  # None = unset
_vlc_path_cache: str | None | bool = False  # False = unset


def refresh_vlc_cache() -> None:
    """Clear cached VLC availability / path (call after install)."""
    global _vlc_cache, _vlc_path_cache
    _vlc_cache = None
    _vlc_path_cache = False


def _vlc_install_candidates() -> list[Path]:
    """Common Windows VideoLAN install locations for diagnostics."""
    candidates: list[Path] = []
    for env_key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = os.environ.get(env_key, "").strip()
        if not root:
            continue
        base = Path(root) / "VideoLAN" / "VLC"
        candidates.append(base / "vlc.exe")
        candidates.append(base / "libvlc.dll")
    return candidates


def resolve_vlc() -> str | None:
    """Best-effort path to vlc.exe or libvlc.dll (diagnostics / About).

    Prefers PATH (``vlc``), then common VideoLAN install folders. Does not
    prove libVLC loads — use :func:`vlc_available` for that.
    """
    global _vlc_path_cache
    if _vlc_path_cache is not False:
        return _vlc_path_cache  # type: ignore[return-value]
    path = shutil.which("vlc")
    if path:
        _vlc_path_cache = path
        return path
    for candidate in _vlc_install_candidates():
        try:
            if candidate.is_file():
                _vlc_path_cache = str(candidate)
                return _vlc_path_cache
        except OSError:
            continue
    _vlc_path_cache = None
    return None


def vlc_python_available() -> bool:
    """True if the python-vlc bindings are installed.

    ``import vlc`` loads libvlc; a missing DLL is OSError, not ImportError.
    That still means the Python package is present.
    """
    try:
        import vlc  # noqa: F401
    except ImportError:
        return False
    except OSError:
        return True
    return True


def vlc_available() -> bool:
    """True when python-vlc can create a libVLC instance (VLC installed)."""
    global _vlc_cache
    if _vlc_cache is not None:
        return _vlc_cache
    try:
        import vlc
    except (ImportError, OSError):
        _vlc_cache = False
        return False
    try:
        instance = vlc.Instance("--quiet", "--no-video-title-show")
        if instance is None:
            _vlc_cache = False
            return False
        del instance
        _vlc_cache = True
        return True
    except Exception:  # noqa: BLE001
        _vlc_cache = False
        return False


def vlc_status_message() -> str:
    """Short explanation of why VLC is unavailable."""
    if not vlc_python_available():
        return "python-vlc is not installed."
    if not vlc_available():
        return "Could not start libVLC — install VLC media player, then restart Triage."
    return "VLC is available."


def install_vlc_via_winget() -> tuple[bool, str]:
    """Run winget to install VideoLAN.VLC. Returns (ok, message)."""
    winget = shutil.which("winget")
    if not winget:
        return False, (
            "winget was not found.\n\n"
            "Install VLC from https://www.videolan.org/\n"
            "or run:\n"
            "  winget install --id VideoLAN.VLC -e\n"
            "Then restart Triage."
        )
    try:
        proc = subprocess.run(
            [
                winget,
                "install",
                "--id",
                "VideoLAN.VLC",
                "-e",
                "--accept-package-agreements",
                "--accept-source-agreements",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=600,
            **_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return False, "winget install timed out. Try running it in a terminal."
    except OSError as exc:
        return False, f"Could not start winget: {exc}"

    refresh_vlc_cache()
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    tail = "\n".join(out.strip().splitlines()[-25:]) if out.strip() else ""
    if proc.returncode == 0 or vlc_available():
        if vlc_available():
            return True, "VLC / libVLC is available."
        return True, (
            "winget reported success, but this process cannot see libVLC yet.\n"
            "Restart Triage so PATH and DLL search updates take effect.\n\n"
            + tail
        )
    return False, (
        "winget could not install VLC.\n\n"
        f"Exit code: {proc.returncode}\n\n"
        f"{tail}\n\n"
        "Install from https://www.videolan.org/ or:\n"
        "  winget install --id VideoLAN.VLC -e\n"
        "Then restart Triage."
    )


def popen_hidden(cmd: list[str], **kwargs) -> subprocess.Popen:
    merged = {**_subprocess_kwargs(), **kwargs}
    return subprocess.Popen(cmd, **merged)


def run_hidden(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
    """subprocess.run with Windows console suppressed."""
    merged = {**_subprocess_kwargs(), **kwargs}
    return subprocess.run(cmd, **merged)


def kill_process(proc: subprocess.Popen) -> None:
    """Force-kill a process (and children on Windows when possible)."""
    if proc.poll() is not None:
        return
    if sys.platform == "win32" and proc.pid:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
                **_subprocess_kwargs(),
            )
            return
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        pass


class CancelledError(RuntimeError):
    """Raised when an ffmpeg job is cancelled mid-run."""


class FfmpegTimeoutError(RuntimeError):
    """Raised when an ffmpeg job exceeds the wall-clock timeout."""


FFMPEG_JOB_TIMEOUT_SEC = 0.0  # 0 = no timeout


def run_ffmpeg_cancellable(
    cmd: list[str],
    *,
    should_cancel: Callable[[], bool] | None = None,
    poll_interval: float = 0.2,
    timeout_sec: float = FFMPEG_JOB_TIMEOUT_SEC,
) -> subprocess.CompletedProcess[str]:
    """Run ffmpeg; kill on cancel or wall-clock timeout.

    ``should_cancel`` becoming true raises :class:`CancelledError`.
    Exceeding ``timeout_sec`` (when > 0) raises :class:`FfmpegTimeoutError`
    (not cancel). ``timeout_sec <= 0`` disables the wall-clock limit.

    stdout/stderr are drained on background threads so a chatty ffmpeg cannot
    fill the OS pipe buffers and deadlock (poll waits forever, ffmpeg blocked
    on write).
    """
    proc = popen_hidden(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    started = time.monotonic()
    chunks: dict[str, list[str]] = {"stdout": [], "stderr": []}

    def _drain(stream: object | None, key: str) -> None:
        try:
            if stream is None:
                return
            data = stream.read()  # type: ignore[attr-defined]
            if isinstance(data, str) and data:
                chunks[key].append(data)
        except Exception:  # noqa: BLE001 — best-effort drain
            pass

    t_out = threading.Thread(
        target=_drain, args=(proc.stdout, "stdout"), daemon=True
    )
    t_err = threading.Thread(
        target=_drain, args=(proc.stderr, "stderr"), daemon=True
    )
    t_out.start()
    t_err.start()
    try:
        while True:
            if should_cancel and should_cancel():
                kill_process(proc)
                raise CancelledError("Cancelled")
            if timeout_sec > 0 and (time.monotonic() - started) >= timeout_sec:
                kill_process(proc)
                raise FfmpegTimeoutError(
                    f"ffmpeg timed out after {timeout_sec:g} seconds"
                )
            ret = proc.poll()
            if ret is not None:
                t_out.join(timeout=5)
                t_err.join(timeout=5)
                stdout = "".join(chunks["stdout"])
                stderr = "".join(chunks["stderr"])
                return subprocess.CompletedProcess(cmd, ret, stdout, stderr)
            time.sleep(poll_interval)
    except (CancelledError, FfmpegTimeoutError):
        raise
    except Exception:
        kill_process(proc)
        raise
