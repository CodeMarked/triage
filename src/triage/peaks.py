"""Static waveform peak extraction via ffmpeg PCM pipe."""

from __future__ import annotations

import array
import json
import struct
import subprocess
from collections.abc import Callable
from pathlib import Path

from triage.tools import (
    kill_process,
    popen_hidden,
    resolve_ffmpeg,
    resolve_ffprobe,
    run_hidden,
)

BIN_COUNT = 2048
_SAMPLE_RATE = 8000
_CHUNK_BYTES = 64 * 1024  # multiple of 2 (int16)


def _probe_duration_sec(path: Path, ffprobe_bin: str | None = None) -> float | None:
    """Best-effort duration via ffprobe; None when unavailable."""
    probe = ffprobe_bin or resolve_ffprobe()
    if not probe:
        return None
    cmd = [
        probe,
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        str(path),
    ]
    try:
        proc = run_hidden(cmd, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "{}")
        raw = (data.get("format") or {}).get("duration")
        if raw is None:
            return None
        dur = float(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if dur <= 0 or dur != dur:  # NaN
        return None
    return dur


def _pcm_cmd(ffmpeg_bin: str, src: Path) -> list[str]:
    return [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-vn",
        "-i",
        str(src),
        "-ac",
        "1",
        "-ar",
        str(_SAMPLE_RATE),
        "-f",
        "s16le",
        "-acodec",
        "pcm_s16le",
        "pipe:1",
    ]


def _count_pcm_samples(
    src: Path,
    ffmpeg_bin: str,
    *,
    should_cancel: Callable[[], bool] | None = None,
) -> int:
    """Decode once and count int16 samples without retaining PCM."""
    proc = popen_hidden(
        _pcm_cmd(ffmpeg_bin, src),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None
    assert proc.stderr is not None
    total_bytes = 0
    try:
        while True:
            if should_cancel and should_cancel():
                kill_process(proc)
                raise RuntimeError("Peak extraction cancelled")
            chunk = proc.stdout.read(_CHUNK_BYTES)
            if not chunk:
                break
            total_bytes += len(chunk)
    finally:
        if proc.poll() is None:
            kill_process(proc)
        try:
            stderr = proc.stderr.read() if proc.stderr else b""
        except OSError:
            stderr = b""
        try:
            code = proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            code = -1

    if should_cancel and should_cancel():
        raise RuntimeError("Peak extraction cancelled")

    samples = total_bytes // 2
    if samples == 0 and code != 0:
        err = (stderr or b"ffmpeg failed").decode("utf-8", errors="replace").strip()
        tail = "\n".join(err.splitlines()[-20:])
        raise RuntimeError(tail or "ffmpeg failed")
    return samples


def extract_peaks(
    path: Path | str,
    *,
    ffmpeg_bin: str | None = None,
    bin_count: int = BIN_COUNT,
    duration_sec: float | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> bytes:
    """Decode audio to mono PCM and return packed min/max peak bins.

    Always streams into fixed bins (never buffers the full PCM). When
    ``duration_sec`` is missing, duration is probed via ffprobe; if that
    fails, a count-only ffmpeg pass establishes the sample count first.
    """
    if bin_count < 1:
        raise ValueError("bin_count must be >= 1")
    src = Path(path)
    if not src.is_file():
        raise FileNotFoundError(f"Source missing: {src}")

    bin_path = ffmpeg_bin or resolve_ffmpeg()
    if not bin_path:
        raise RuntimeError("ffmpeg not found on PATH")

    dur = duration_sec if duration_sec is not None and duration_sec > 0 else None
    if dur is None:
        dur = _probe_duration_sec(src)

    if dur is not None and dur > 0:
        expected = max(1, int(dur * _SAMPLE_RATE))
    else:
        expected = _count_pcm_samples(src, bin_path, should_cancel=should_cancel)
        if expected < 1:
            return struct.pack(f"<{2 * bin_count}b", *([0] * (2 * bin_count)))

    return _extract_peaks_stream(
        src,
        bin_path,
        bin_count=bin_count,
        expected=expected,
        should_cancel=should_cancel,
    )


def _accumulate_bins(
    samples: array.array,
    *,
    start_index: int,
    total: int,
    bin_count: int,
    mins: list[int],
    maxs: list[int],
) -> int:
    """Fold *samples* into bins using ``(i * bin_count) // total``.

    Samples are treated as global indices ``start_index .. start_index+len-1``.
    Contiguous runs belonging to the same bin use ``min()``/``max()`` on slices.
    Returns the next global sample index.
    """
    n = len(samples)
    if n == 0 or total < 1 or bin_count < 1:
        return start_index
    i = 0
    while i < n:
        global_i = start_index + i
        b = (global_i * bin_count) // total
        if b >= bin_count:
            b = bin_count - 1
        if b >= bin_count - 1:
            end_local = n
        else:
            end_global = ((b + 1) * total + bin_count - 1) // bin_count  # ceil start of bin b+1
            end_local = min(n, max(i + 1, end_global - start_index))
        chunk = samples[i:end_local]
        if chunk:
            lo = min(chunk)
            hi = max(chunk)
            if lo < mins[b]:
                mins[b] = lo
            if hi > maxs[b]:
                maxs[b] = hi
        i = end_local
    return start_index + n


def _extract_peaks_stream(
    src: Path,
    ffmpeg_bin: str,
    *,
    bin_count: int,
    expected: int,
    should_cancel: Callable[[], bool] | None = None,
) -> bytes:
    proc = popen_hidden(
        _pcm_cmd(ffmpeg_bin, src),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None
    assert proc.stderr is not None

    mins = [32767] * bin_count
    maxs = [-32768] * bin_count
    sample_i = 0
    leftover = b""

    try:
        while True:
            if should_cancel and should_cancel():
                kill_process(proc)
                raise RuntimeError("Peak extraction cancelled")
            chunk = proc.stdout.read(_CHUNK_BYTES)
            if not chunk:
                break
            data = leftover + chunk
            if len(data) % 2:
                leftover = data[-1:]
                data = data[:-1]
            else:
                leftover = b""
            buf = array.array("h")
            buf.frombytes(data)
            sample_i = _accumulate_bins(
                buf,
                start_index=sample_i,
                total=expected,
                bin_count=bin_count,
                mins=mins,
                maxs=maxs,
            )
    finally:
        if proc.poll() is None:
            kill_process(proc)
        try:
            stderr = proc.stderr.read() if proc.stderr else b""
        except OSError:
            stderr = b""
        try:
            code = proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            code = -1

    if should_cancel and should_cancel():
        raise RuntimeError("Peak extraction cancelled")

    if code != 0 and sample_i == 0:
        err = (stderr or b"ffmpeg failed").decode("utf-8", errors="replace").strip()
        tail = "\n".join(err.splitlines()[-20:])
        raise RuntimeError(tail or "ffmpeg failed")

    return _pack_minmax(mins, maxs)


def pack_peaks_from_samples(samples: array.array, bin_count: int) -> bytes:
    """Fold int16 samples into interleaved int8 min/max bins."""
    n = len(samples)
    if n == 0:
        return struct.pack(f"<{2 * bin_count}b", *([0] * (2 * bin_count)))

    mins = [32767] * bin_count
    maxs = [-32768] * bin_count
    _accumulate_bins(
        samples,
        start_index=0,
        total=n,
        bin_count=bin_count,
        mins=mins,
        maxs=maxs,
    )
    return _pack_minmax(mins, maxs)


def _pack_minmax(mins: list[int], maxs: list[int]) -> bytes:
    out: list[int] = []
    for lo, hi in zip(mins, maxs, strict=True):
        if lo > hi:
            out.extend((0, 0))
            continue
        out.append(max(-128, min(127, (lo * 127) // 32767)))
        out.append(max(-128, min(127, (hi * 127) // 32767)))
    return struct.pack(f"<{2 * len(mins)}b", *out)


def unpack_peaks(blob: bytes) -> tuple[list[int], list[int]]:
    """Return (mins, maxs) int8 lists from packed peaks blob."""
    if len(blob) % 2:
        raise ValueError("peaks blob length must be even")
    vals = struct.unpack(f"<{len(blob)}b", blob)
    mins = list(vals[0::2])
    maxs = list(vals[1::2])
    return mins, maxs


def slice_peaks(blob: bytes, start_frac: float, end_frac: float) -> bytes:
    """Return a new packed peaks blob covering [start_frac, end_frac)."""
    mins, maxs = unpack_peaks(blob)
    n = len(mins)
    if n == 0:
        return blob
    a = max(0.0, min(1.0, start_frac))
    b = max(0.0, min(1.0, end_frac))
    if b <= a:
        return struct.pack(f"<{2 * n}b", *([0] * (2 * n)))
    i0 = int(a * n)
    i1 = max(i0 + 1, int(b * n))
    i1 = min(n, i1)
    window_mins = mins[i0:i1]
    window_maxs = maxs[i0:i1]
    out: list[int] = []
    w = len(window_mins)
    for i in range(n):
        j = (i * w) // n
        out.extend((window_mins[j], window_maxs[j]))
    return struct.pack(f"<{2 * n}b", *out)
