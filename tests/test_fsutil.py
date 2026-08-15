"""Filesystem quick probe + cache."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

import triage.fsutil as fsutil


@pytest.fixture(autouse=True)
def _clear_fs_cache():
    fsutil.clear_availability_cache()
    yield
    fsutil.clear_availability_cache()


class TestPathIsFileQuick:
    def test_probe_and_cache(self, tmp_path: Path):
        f = tmp_path / "a.bin"
        f.write_bytes(b"x")
        assert fsutil.path_is_file_quick(f, use_cache=False) is True
        assert fsutil.path_is_file_quick(tmp_path / "nope", use_cache=False) is False
        assert fsutil.path_is_file_quick(tmp_path, use_cache=False) is False

        assert fsutil.path_is_file_quick(f, use_cache=True) is True
        with patch.object(
            fsutil, "_probe_is_file", side_effect=AssertionError("should not probe")
        ):
            assert fsutil.path_is_file_quick(f, use_cache=True) is True

        root = fsutil._root_key(f)
        fsutil._cache.clear()
        fsutil._root_cache[root] = (False, fsutil.time.monotonic())
        assert fsutil.path_is_file_quick(f, use_cache=True) is False

        fsutil.clear_availability_cache()
        assert fsutil._cache == {} and fsutil._root_cache == {}

    def test_invalidate_drops_volume_cache(self, tmp_path: Path):
        f = tmp_path / "a.bin"
        f.write_bytes(b"x")
        assert fsutil.path_volume_reachable_quick(f, use_cache=True) is True
        root = fsutil._root_key(f)
        fsutil._root_cache[root] = (False, fsutil.time.monotonic())
        fsutil.invalidate_availability(f)
        assert root not in fsutil._root_cache
        assert fsutil.path_volume_reachable_quick(f, use_cache=True) is True

    def test_negative_cache_invalidated_after_create(self, tmp_path: Path):
        f = tmp_path / "later.bin"
        assert fsutil.path_is_file_quick(f, use_cache=True) is False
        f.write_bytes(b"x")
        assert fsutil.path_is_file_quick(f, use_cache=True) is False  # stale miss
        fsutil.invalidate_availability(f)
        assert fsutil.path_is_file_quick(f, use_cache=True) is True
        assert fsutil.path_is_file_quick(f, use_cache=False) is True


class TestPathVolumeReachableQuick:
    def test_live_volume(self, tmp_path: Path):
        f = tmp_path / "a.bin"
        assert fsutil.path_volume_reachable_quick(f, use_cache=False) is True

    def test_cached_unreachable(self, tmp_path: Path):
        f = tmp_path / "a.bin"
        root = fsutil._root_key(f)
        fsutil._root_cache[root] = (False, fsutil.time.monotonic())
        assert fsutil.path_volume_reachable_quick(f, use_cache=True) is False
