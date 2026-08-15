"""Scanner extension predicates, filters, partition, rate parse."""

from __future__ import annotations

from pathlib import Path

import pytest

from triage.scanner import (
    AUDIO_EXTENSIONS,
    CAPTION_EXTENSIONS,
    DNG_EXTENSIONS,
    IMAGE_EXTENSIONS,
    MEDIA_EXTENSIONS,
    VIDEO_EXTENSIONS,
    _parse_rate,
    is_audio_extension,
    is_caption_extension,
    is_dng_extension,
    is_image_extension,
    collect_drop_paths,
    is_media_extension,
    is_video_extension,
    iter_media_files,
    iter_video_files,
    media_file_dialog_filter,
    partition_scan_inputs,
    video_file_dialog_filter,
)


class TestExtensionPredicates:
    def test_allowlists_and_casefold(self):
        assert MEDIA_EXTENSIONS == (
            VIDEO_EXTENSIONS
            | AUDIO_EXTENSIONS
            | IMAGE_EXTENSIONS
            | DNG_EXTENSIONS
            | CAPTION_EXTENSIONS
        )
        for ext in VIDEO_EXTENSIONS:
            assert is_video_extension(Path(f"a{ext}"))
            assert is_video_extension(Path(f"a{ext.upper()}"))
            assert is_media_extension(Path(f"clip{ext}"))
        for ext in AUDIO_EXTENSIONS:
            assert is_audio_extension(Path(f"a{ext}"))
            assert not is_video_extension(Path(f"a{ext}"))
        for ext in IMAGE_EXTENSIONS | DNG_EXTENSIONS:
            assert is_image_extension(Path(f"a{ext}"))
            assert is_dng_extension(Path(f"a{ext}")) is (ext in DNG_EXTENSIONS)
        for ext in CAPTION_EXTENSIONS:
            assert is_caption_extension(Path(f"a{ext}"))
        for name in ("a.txt", "a.doc", "noext", "a.MP4.bak"):
            assert not is_media_extension(Path(name))


class TestDialogFilters:
    def test_filter_contains_all_categories(self):
        f = media_file_dialog_filter()
        assert f == video_file_dialog_filter()
        for label in ("Media", "Camera video", "Audio", "Images", "Captions"):
            assert label in f
        assert "*.mp4" in f and "*.srt" in f and "*.dng" in f


class TestParseRate:
    @pytest.mark.parametrize(
        "rate,expected",
        [
            (None, None),
            ("0/0", None),
            ("24/1", 24.0),
            ("30000/1001", pytest.approx(29.97002997)),
            ("25", 25.0),
            ("1/0", None),
            ("bad/1", None),
        ],
    )
    def test_rate_cases(self, rate, expected):
        result = _parse_rate(rate)
        if expected is None:
            assert result is None
        else:
            assert result == expected


class TestPartitionAndIter:
    def test_partition_and_iter(self, tmp_path: Path):
        media_dir = tmp_path / "media"
        media_dir.mkdir()
        (media_dir / "clip.mp4").write_bytes(b"x")
        (media_dir / "readme.txt").write_bytes(b"x")
        (tmp_path / "notes.docx").write_bytes(b"x")
        (tmp_path / "b.wav").write_bytes(b"x")
        (tmp_path / "c.jpg").write_bytes(b"x")

        media, unsupported = partition_scan_inputs(
            [media_dir, tmp_path / "notes.docx"]
        )
        assert [p.name for p in media] == ["clip.mp4"]
        assert [p.name for p in unsupported] == ["notes.docx"]

        f = tmp_path / "a.mov"
        f.write_bytes(b"x")
        paths = list(iter_media_files([f, f, tmp_path / "gone.mp4", tmp_path]))
        names = {p.name for p in paths}
        assert "a.mov" in names and "clip.mp4" in names
        assert {p.name for p in iter_video_files([tmp_path])} >= {"a.mov", "clip.mp4"}
        assert "b.wav" not in {p.name for p in iter_video_files([tmp_path])}

    def test_walk_is_case_insensitive_sorted_per_dir(self, tmp_path: Path):
        root = tmp_path / "lib"
        (root / "b").mkdir(parents=True)
        (root / "a").mkdir(parents=True)
        (root / "b" / "z.mp4").write_bytes(b"x")
        (root / "b" / "a.mp4").write_bytes(b"x")
        (root / "a" / "m.wav").write_bytes(b"x")
        names = [p.name for p in iter_media_files([root])]
        assert names == ["m.wav", "a.mp4", "z.mp4"]


class TestCollectDropPaths:
    def test_keeps_mixed_files_and_folders(self, tmp_path: Path):
        folder = tmp_path / "card"
        folder.mkdir()
        clip = tmp_path / "interview.mp4"
        clip.write_bytes(b"x")
        still = tmp_path / "still.jpg"
        still.write_bytes(b"x")
        notes = tmp_path / "notes.txt"
        notes.write_bytes(b"x")
        kept = collect_drop_paths([folder, clip, notes, still])
        assert kept == [folder, clip, still]

    def test_skips_non_media_files(self, tmp_path: Path):
        junk = tmp_path / "readme.docx"
        junk.write_bytes(b"x")
        assert collect_drop_paths([junk]) == []

    def test_skips_non_local_before_collect(self, tmp_path: Path):
        local = tmp_path / "a.wav"
        local.write_bytes(b"x")
        candidates = [(False, Path("/remote/clip.mp4")), (True, local)]
        raw = [path for is_local, path in candidates if is_local]
        assert collect_drop_paths(raw) == [local]
