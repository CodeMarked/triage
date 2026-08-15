"""Poster cache keys, seek choice, ffmpeg argv, atomic render, LRU prune."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from triage import thumbs
from triage.thumbs import (
    CACHE_CAP_BYTES,
    POSTER_PX,
    build_poster_args,
    cache_key,
    poster_cache_dir,
    poster_seek_sec,
    prune_cache,
    render_poster,
)


class TestCacheLocation:
    def test_cache_lives_under_the_catalog_dir(self, tmp_path: Path):
        got = poster_cache_dir(tmp_path)
        assert got == tmp_path / "cache" / "thumbs"
        assert tmp_path in got.parents

    def test_nothing_is_created_on_lookup(self, tmp_path: Path):
        poster_cache_dir(tmp_path)
        assert not (tmp_path / "cache").exists()


class TestCacheKey:
    def test_stable_for_identical_inputs(self):
        a = cache_key(r"C:\media\clip.mp4", 1024, 1_700_000_000.0)
        b = cache_key(r"C:\media\clip.mp4", 1024, 1_700_000_000.0)
        assert a == b
        assert len(a) == 40

    @pytest.mark.parametrize(
        "args",
        [
            (r"C:\media\other.mp4", 1024, 1_700_000_000.0, None),
            (r"C:\media\clip.mp4", 2048, 1_700_000_000.0, None),
            (r"C:\media\clip.mp4", 1024, 1_700_000_001.0, None),
            (r"C:\media\clip.mp4", 1024, 1_700_000_000.0, 5000),
        ],
    )
    def test_any_identity_change_is_a_new_key(self, args):
        base = cache_key(r"C:\media\clip.mp4", 1024, 1_700_000_000.0)
        assert cache_key(*args) != base

    def test_segments_do_not_collide_with_each_other(self):
        first = cache_key(r"C:\media\clip.mp4", 1024, 1.0, 0)
        second = cache_key(r"C:\media\clip.mp4", 1024, 1.0, 12_000)
        assert first != second

    def test_windows_path_case_is_the_same_file(self):
        lower = cache_key(r"c:\media\clip.mp4", 1024, 1.0)
        upper = cache_key(r"C:\Media\Clip.mp4", 1024, 1.0)
        assert lower == upper

    def test_sub_second_mtime_wobble_keeps_the_poster(self):
        assert cache_key("a.mp4", 1, 100.2) == cache_key("a.mp4", 1, 100.9)

    def test_missing_stat_is_tolerated(self):
        assert cache_key("a.mp4", None, None) != cache_key("b.mp4", None, None)


class TestPosterSeek:
    @pytest.mark.parametrize(
        "duration,expected",
        [
            (None, 0.0),
            (0.0, 0.0),
            (-5.0, 0.0),
            (2.0, 0.0),  # boundary: too short to skip into
            (2.5, 0.25),
            (100.0, 10.0),
            (600.0, 60.0),  # boundary: cap reached
            (36_000.0, 60.0),  # never wander minutes in
        ],
    )
    def test_whole_file_seek(self, duration, expected):
        assert poster_seek_sec(duration) == pytest.approx(expected)

    def test_segment_in_point_wins_over_duration(self):
        assert poster_seek_sec(600.0, 90_000) == pytest.approx(90.0)

    def test_segment_at_zero_is_not_treated_as_missing(self):
        assert poster_seek_sec(600.0, 0) == 0.0


class TestPosterArgs:
    def _args(self, seek: float = 3.0) -> list[str]:
        return build_poster_args("ffmpeg", "in.mp4", "out.jpg", seek, POSTER_PX)

    def test_seek_precedes_input_for_fast_keyframe_seek(self):
        args = self._args()
        assert args.index("-ss") < args.index("-i")

    def test_zero_seek_omits_the_flag(self):
        assert "-ss" not in self._args(0.0)

    def test_single_frame_only(self):
        args = self._args()
        assert args[args.index("-frames:v") + 1] == "1"

    def test_scales_and_crops_to_a_square(self):
        args = self._args()
        vf = args[args.index("-vf") + 1]
        assert f"scale={POSTER_PX}:{POSTER_PX}" in vf
        assert f"crop={POSTER_PX}:{POSTER_PX}" in vf

    def test_writes_a_jpeg_to_the_last_argument(self):
        args = self._args()
        assert args[args.index("-f") + 1] == "mjpeg"
        assert args[-1] == "out.jpg"

    def test_source_is_only_ever_an_input(self):
        args = self._args()
        assert args.count("in.mp4") == 1
        assert args[args.index("in.mp4") - 1] == "-i"


def _fake_ffmpeg(returncode: int = 0, payload: bytes = b"\xff\xd8jpeg"):
    """Stand-in for run_hidden that writes the output file ffmpeg would."""
    calls: list[list[str]] = []

    def run(args, **_kwargs):
        calls.append(list(args))
        if returncode == 0:
            Path(args[-1]).write_bytes(payload)
        return subprocess.CompletedProcess(args, returncode, "", "")

    run.calls = calls
    return run


class TestRenderPoster:
    def test_writes_the_destination_and_leaves_no_temp(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setattr(thumbs, "run_hidden", _fake_ffmpeg())
        dest = tmp_path / "cache" / "thumbs" / "abc.jpg"
        assert render_poster(
            tmp_path / "in.mp4", dest, seek_sec=1.0, ffmpeg_bin="ffmpeg"
        )
        assert dest.is_file()
        assert list(dest.parent.glob("*.tmp.jpg")) == []

    def test_renders_to_a_temp_path_then_renames(
        self, tmp_path: Path, monkeypatch
    ):
        fake = _fake_ffmpeg()
        monkeypatch.setattr(thumbs, "run_hidden", fake)
        dest = tmp_path / "abc.jpg"
        render_poster(tmp_path / "in.mp4", dest, seek_sec=0.0, ffmpeg_bin="ffmpeg")
        # Never write the live cache name: a killed ffmpeg would look like a hit.
        assert fake.calls[0][-1] != str(dest)
        assert fake.calls[0][-1].endswith(".tmp.jpg")

    def test_failed_exit_leaves_no_cache_entry(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(thumbs, "run_hidden", _fake_ffmpeg(returncode=1))
        dest = tmp_path / "abc.jpg"
        assert not render_poster(
            tmp_path / "in.mp4", dest, seek_sec=0.0, ffmpeg_bin="ffmpeg"
        )
        assert not dest.exists()

    def test_empty_output_is_rejected(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(thumbs, "run_hidden", _fake_ffmpeg(payload=b""))
        dest = tmp_path / "abc.jpg"
        assert not render_poster(
            tmp_path / "in.mp4", dest, seek_sec=0.0, ffmpeg_bin="ffmpeg"
        )
        assert not dest.exists()

    def test_timeout_is_swallowed_and_cleans_up(self, tmp_path: Path, monkeypatch):
        def timeout(args, **_kwargs):
            Path(args[-1]).write_bytes(b"partial")
            raise subprocess.TimeoutExpired(args, 8.0)

        monkeypatch.setattr(thumbs, "run_hidden", timeout)
        dest = tmp_path / "abc.jpg"
        assert not render_poster(
            tmp_path / "in.mp4", dest, seek_sec=0.0, ffmpeg_bin="ffmpeg"
        )
        assert not dest.exists()
        assert list(tmp_path.glob("*.tmp.jpg")) == []

    def test_a_timeout_is_actually_requested(self, tmp_path: Path, monkeypatch):
        seen: dict = {}

        def run(args, **kwargs):
            seen.update(kwargs)
            Path(args[-1]).write_bytes(b"x")
            return subprocess.CompletedProcess(args, 0, "", "")

        monkeypatch.setattr(thumbs, "run_hidden", run)
        render_poster(
            tmp_path / "in.mp4",
            tmp_path / "abc.jpg",
            seek_sec=0.0,
            ffmpeg_bin="ffmpeg",
            timeout_sec=8.0,
        )
        assert seen["timeout"] == 8.0

    def test_no_ffmpeg_means_no_subprocess(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(thumbs, "resolve_ffmpeg", lambda: None)
        monkeypatch.setattr(
            thumbs,
            "run_hidden",
            lambda *a, **k: pytest.fail("ffmpeg must not be spawned"),
        )
        assert not render_poster(
            tmp_path / "in.mp4", tmp_path / "abc.jpg", seek_sec=0.0
        )

    def test_source_file_is_untouched(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(thumbs, "run_hidden", _fake_ffmpeg())
        src = tmp_path / "in.mp4"
        src.write_bytes(b"original bytes")
        before = src.stat()
        render_poster(
            src, tmp_path / "c" / "abc.jpg", seek_sec=2.0, ffmpeg_bin="ffmpeg"
        )
        assert src.read_bytes() == b"original bytes"
        assert src.stat().st_mtime == before.st_mtime


def _seed_cache(root: Path, count: int, size: int) -> list[Path]:
    """Cache entries aged oldest-first, one hour apart."""
    root.mkdir(parents=True, exist_ok=True)
    now = time.time()
    made = []
    for i in range(count):
        path = root / f"{i:040x}.jpg"
        path.write_bytes(b"\x00" * size)
        os.utime(path, (now - (count - i) * 3600, now - (count - i) * 3600))
        made.append(path)
    return made


class TestPrune:
    def test_under_the_cap_nothing_is_touched(self, tmp_path: Path):
        files = _seed_cache(tmp_path, 5, 1024)
        assert prune_cache(tmp_path, cap_bytes=CACHE_CAP_BYTES) == 0
        assert all(f.is_file() for f in files)

    def test_at_the_cap_exactly_nothing_is_touched(self, tmp_path: Path):
        files = _seed_cache(tmp_path, 4, 1000)
        assert prune_cache(tmp_path, cap_bytes=4000) == 0
        assert all(f.is_file() for f in files)

    def test_over_the_cap_drops_least_recently_used_first(self, tmp_path: Path):
        files = _seed_cache(tmp_path, 10, 1000)
        freed = prune_cache(tmp_path, cap_bytes=5000)
        assert freed > 0
        survivors = sorted(p.name for p in tmp_path.glob("*.jpg"))
        assert files[-1].name in survivors
        assert files[0].name not in survivors

    def test_prunes_below_the_cap_not_merely_to_it(self, tmp_path: Path):
        _seed_cache(tmp_path, 20, 1000)
        prune_cache(tmp_path, cap_bytes=10_000)
        total = sum(p.stat().st_size for p in tmp_path.glob("*.jpg"))
        assert total <= 8000

    def test_missing_dir_is_not_an_error(self, tmp_path: Path):
        assert prune_cache(tmp_path / "nope", cap_bytes=10) == 0

    def test_non_cache_files_are_left_alone(self, tmp_path: Path):
        _seed_cache(tmp_path, 10, 1000)
        keeper = tmp_path / "notes.txt"
        keeper.write_text("not a poster")
        prune_cache(tmp_path, cap_bytes=1000)
        assert keeper.is_file()


class TestThumbJobOffline:
    """Worker must probe before cache/ffmpeg so offline never spawns ffmpeg."""

    def test_offline_skips_cache_and_ffmpeg(self, tmp_path: Path, monkeypatch):
        from PySide6.QtCore import QCoreApplication

        from triage.thumbs import KIND_POSTER, ThumbRequest, _ThumbJob, _ThumbSignals

        if QCoreApplication.instance() is None:
            QCoreApplication([])

        cache = tmp_path / "cache" / "thumbs"
        cache.mkdir(parents=True)
        stale = cache / ("a" * 40 + ".jpg")
        stale.write_bytes(b"\xff\xd8stale")

        monkeypatch.setattr(thumbs, "path_is_file_quick", lambda *_a, **_k: False)
        monkeypatch.setattr(
            thumbs,
            "render_poster",
            lambda *a, **k: pytest.fail("offline must not call ffmpeg"),
        )

        seen: list[tuple] = []
        signals = _ThumbSignals()
        signals.done.connect(
            lambda gen, key, image, available: seen.append(
                (gen, key, image, available)
            )
        )
        job = _ThumbJob(
            ThumbRequest(
                key=stale.stem,
                path=str(tmp_path / "missing.mp4"),
                kind=KIND_POSTER,
                generation=1,
                seek_sec=1.0,
            ),
            cache,
            signals,
        )
        job.run()
        assert seen == [(1, stale.stem, None, False)]
