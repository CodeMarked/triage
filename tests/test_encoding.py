"""Encoding path planning, profile maps, size estimates."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from triage.encoding import (
    DEFAULT_PROFILE_BY_STATUS,
    DNXHR_PIX_FMT,
    DNXHR_PROFILES,
    EncodeResult,
    count_by_encode_status,
    disk_free_bytes,
    encode_batch,
    encode_segment,
    estimate_encode_bytes,
    fps_scale,
    output_filename,
    planned_encode_paths,
    profile_key_for_status,
    encode_output_dir,
    encode_output_path,
    resolve_profile,
    verify_dnxhr_output,
)
from triage.tools import CancelledError
from tests.helpers import make_item


def _av_crop(**kw):
    defaults = dict(
        id=10,
        role="cropped",
        parent_id=1,
        extract_kind="av",
        status="hero",
        in_ms=0,
        out_ms=10_000,
        filename="clip_p1_0ms-10000ms.mov",
        path=r"C:\crop\clip.mov",
        media_kind="video",
        has_audio=1,
        width=1920,
        height=1080,
    )
    defaults.update(kw)
    return make_item(**defaults)


class TestProfiles:
    @pytest.mark.parametrize(
        "status,key",
        [
            ("hero", "hqx"),
            ("keep", "hq"),
            ("skip", "hq"),
            ("unreviewed", "hq"),
            ("", "hq"),
        ],
    )
    def test_profile_key_for_status(self, status, key):
        assert profile_key_for_status(status) == key

    def test_profile_overrides(self):
        profiles = {"hero": "sq", "keep": "lb"}
        assert profile_key_for_status("hero", profiles) == "sq"
        assert profile_key_for_status("keep", profiles) == "lb"
        assert profile_key_for_status("hero", {"hero": "nope"}) == "hqx"

    def test_resolve_profile_tuple(self):
        key, ff, pix = resolve_profile("hero")
        assert key == "hqx"
        assert ff == DNXHR_PROFILES["hqx"]
        assert pix == DNXHR_PIX_FMT["hqx"] == "yuv422p10le"
        _, _, pix_hq = resolve_profile("keep")
        assert pix_hq == "yuv422p"


class TestOutputPaths:
    def test_filename_and_dirs(self, tmp_path: Path):
        item = _av_crop(filename="My Clip.mov")
        assert output_filename(item) == "My Clip.mov"
        d = encode_output_dir(tmp_path, "hero")
        assert d == tmp_path / "hero"
        assert encode_output_path(tmp_path, item) == d / "My Clip.mov"

    def test_dirs_are_status_only(self, tmp_path: Path):
        profiles = {"hero": "lb", "keep": "sq"}
        assert encode_output_dir(tmp_path, "hero", profiles) == tmp_path / "hero"
        item = _av_crop(status="keep")
        assert encode_output_path(tmp_path, item, profiles) == (
            tmp_path / "keep" / "clip_p1_0ms-10000ms.mov"
        )

    def test_planned_skips_non_encodable(self, tmp_path: Path):
        items = [
            _av_crop(status="hero"),
            _av_crop(id=11, extract_kind="audio", status="keep", media_kind="audio"),
            make_item(id=12, role="source", status="hero"),
            _av_crop(id=13, status="skip"),
        ]
        paths = planned_encode_paths(items, tmp_path)
        assert len(paths) == 1
        assert "hero" in str(paths[0])

    def test_count_by_encode_status(self):
        items = [
            _av_crop(status="hero"),
            _av_crop(id=2, status="hero"),
            _av_crop(id=3, status="keep"),
            _av_crop(id=4, extract_kind="audio", status="hero"),
        ]
        assert count_by_encode_status(items) == {"hero": 2, "keep": 1}


class TestEstimateEncodeBytes:
    def test_zero_for_non_encodable_or_zero_dur(self):
        assert estimate_encode_bytes([make_item()]) == 0
        assert estimate_encode_bytes([_av_crop(in_ms=0, out_ms=0)]) == 0

    def test_profiles_change_estimate(self):
        item = _av_crop(has_audio=0)
        hqx = estimate_encode_bytes([item])
        lb = estimate_encode_bytes([item], profiles={"hero": "lb"})
        assert 0 < lb < hqx

    def test_scales_with_resolution_floor(self):
        full = estimate_encode_bytes([_av_crop(width=1920, height=1080, out_ms=10_000)])
        tiny = estimate_encode_bytes([_av_crop(width=1, height=1, out_ms=10_000)])
        huge = estimate_encode_bytes([_av_crop(width=3840, height=2160, out_ms=10_000)])
        assert tiny < full < huge
        assert tiny > 0  # 0.25 floor: tiny fps still counts

    def test_no_audio_reduces_estimate(self):
        with_a = estimate_encode_bytes([_av_crop(has_audio=1)])
        without = estimate_encode_bytes([_av_crop(has_audio=0)])
        assert without < with_a

    def test_inherits_parent_no_audio(self):
        parent = make_item(id=1, has_audio=0)
        child = _av_crop(has_audio=None, parent_id=1)
        with_parent = estimate_encode_bytes([child], parents={1: parent})
        without = estimate_encode_bytes([_av_crop(has_audio=None)])
        assert with_parent < without

    def test_scales_with_frame_rate(self):
        """DNxHR is intra-frame: 60p costs about twice what 30p costs."""
        p30 = estimate_encode_bytes([_av_crop(fps=30.0, has_audio=0)])
        p60 = estimate_encode_bytes([_av_crop(fps=60.0, has_audio=0)])
        p24 = estimate_encode_bytes([_av_crop(fps=24.0, has_audio=0)])
        assert p24 < p30 < p60
        assert p60 == pytest.approx(p30 * 2, rel=0.01)
        assert p24 == pytest.approx(p30 * 0.8, rel=0.01)

    def test_frame_rate_falls_back_to_parent_then_reference(self):
        parent = make_item(id=1, fps=60.0)
        child = _av_crop(fps=None, parent_id=1, has_audio=0)
        inherited = estimate_encode_bytes([child], parents={1: parent})
        unknown = estimate_encode_bytes([_av_crop(fps=None, has_audio=0)])
        assert inherited > unknown
        assert unknown == estimate_encode_bytes([_av_crop(fps=30.0, has_audio=0)])

    @pytest.mark.parametrize("fps", [0.0, -5.0, 0.001, 10_000.0])
    def test_absurd_frame_rates_are_clamped(self, fps):
        """A bad probe must not turn into a bad estimate."""
        value = estimate_encode_bytes([_av_crop(fps=fps, has_audio=0)])
        floor = estimate_encode_bytes([_av_crop(fps=7.5, has_audio=0)])
        ceiling = estimate_encode_bytes([_av_crop(fps=120.0, has_audio=0)])
        assert floor <= value <= ceiling

    def test_fps_scale_bounds(self):
        assert fps_scale(_av_crop(fps=30.0)) == pytest.approx(1.0)
        assert fps_scale(_av_crop(fps=0.001)) == pytest.approx(0.25)
        assert fps_scale(_av_crop(fps=9999.0)) == pytest.approx(4.0)
        assert fps_scale(_av_crop(fps=None)) == 1.0


class TestDiskFree:
    def test_disk_free(self, tmp_path: Path):
        assert disk_free_bytes(tmp_path) is not None
        assert disk_free_bytes(tmp_path / "no" / "such" / "dir") is not None


class TestVerifyDnxhr:
    def test_missing_or_empty(self, tmp_path: Path):
        with pytest.raises(RuntimeError, match="missing or empty"):
            verify_dnxhr_output(tmp_path / "gone.mov", "hq")
        empty = tmp_path / "empty.mov"
        empty.write_bytes(b"")
        with pytest.raises(RuntimeError, match="missing or empty"):
            verify_dnxhr_output(empty, "hq")

    def test_probe_accept_and_reject(self, tmp_path: Path):
        p = tmp_path / "a.mov"
        p.write_bytes(b"data")
        with patch("triage.encoding.resolve_ffprobe", return_value=None):
            with pytest.raises(RuntimeError, match="ffprobe"):
                verify_dnxhr_output(p, "hq")

        good = {
            "streams": [
                {"codec_name": "dnxhd", "profile": "DNXHR HQX", "pix_fmt": "yuv422p10le"}
            ]
        }
        bad_codec = {
            "streams": [{"codec_name": "h264", "profile": "HQ", "pix_fmt": "yuv422p"}]
        }
        hq_vs_hqx = {
            "streams": [
                {"codec_name": "dnxhd", "profile": "DNXHR HQX", "pix_fmt": "yuv422p"}
            ]
        }
        with patch("triage.encoding.resolve_ffprobe", return_value="ffprobe"):
            with patch(
                "triage.encoding.run_hidden",
                return_value=MagicMock(returncode=0, stdout=json.dumps(good), stderr=""),
            ):
                verify_dnxhr_output(p, "hqx")
            with patch(
                "triage.encoding.run_hidden",
                return_value=MagicMock(
                    returncode=0, stdout=json.dumps(bad_codec), stderr=""
                ),
            ):
                with pytest.raises(RuntimeError, match="Expected DNxHR"):
                    verify_dnxhr_output(p, "hq")
            with patch(
                "triage.encoding.run_hidden",
                return_value=MagicMock(
                    returncode=0, stdout=json.dumps(hq_vs_hqx), stderr=""
                ),
            ):
                with pytest.raises(RuntimeError, match="Expected DNxHR HQ"):
                    verify_dnxhr_output(p, "hq")


class TestEncodeSegmentMocked:
    def test_validation_rejects(self, tmp_path: Path):
        with pytest.raises(ValueError, match="not a segment"):
            encode_segment(make_item(), tmp_path)
        with pytest.raises(ValueError, match="not encodable"):
            encode_segment(_av_crop(extract_kind="audio", media_kind="audio"), tmp_path)
        with pytest.raises(ValueError, match="hero/keep"):
            encode_segment(_av_crop(status="skip"), tmp_path)
        with pytest.raises(ValueError, match="not encodable"):
            encode_segment(
                _av_crop(extract_kind=None, role="cropped", parent_id=1, status="hero"),
                tmp_path,
            )

    def test_missing_ffmpeg(self, tmp_path: Path):
        src = tmp_path / "src.mov"
        src.write_bytes(b"x")
        item = _av_crop(path=str(src))
        with (
            patch("triage.encoding.path_is_file_quick", return_value=True),
            patch("triage.encoding.resolve_ffmpeg", return_value=None),
        ):
            with pytest.raises(RuntimeError, match="ffmpeg"):
                encode_segment(item, tmp_path / "encode")

    def test_file_exists_without_overwrite(self, tmp_path: Path):
        src = tmp_path / "src.mov"
        src.write_bytes(b"x")
        item = _av_crop(path=str(src), filename="out.mov", status="keep")
        dest = encode_output_path(tmp_path / "encode", item)
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"existing")
        with (
            patch("triage.encoding.path_is_file_quick", return_value=True),
            patch("triage.encoding.resolve_ffmpeg", return_value="ffmpeg"),
        ):
            with pytest.raises(FileExistsError):
                encode_segment(item, tmp_path / "encode", overwrite=False)

    def test_happy_path_materialized(self, tmp_path: Path):
        src = tmp_path / "src.mov"
        src.write_bytes(b"x")
        item = _av_crop(path=str(src), filename="out.mov", status="keep")
        resolve_root = tmp_path / "encode"

        def fake_run(cmd, should_cancel=None, timeout_sec=0.0):
            out = Path(cmd[-1])  # .partial output
            out.write_bytes(b"encoded")
            return MagicMock(returncode=0, stderr="", stdout="")

        with (
            patch("triage.encoding.path_is_file_quick", return_value=True),
            patch("triage.encoding.resolve_ffmpeg", return_value="ffmpeg"),
            patch("triage.encoding.run_ffmpeg_cancellable", side_effect=fake_run),
            patch("triage.encoding.verify_dnxhr_output"),
            patch("triage.encoding.preserve_timestamps"),
        ):
            dest = encode_segment(item, resolve_root, overwrite=True)
        assert dest.is_file()
        assert dest.suffix == ".mov"

    def test_virtual_segment_seeks_before_input(self, tmp_path: Path):
        src = tmp_path / "source.mov"
        src.write_bytes(b"x")
        parent = make_item(
            id=1,
            path=str(src),
            filename="source.mov",
            role="source",
            media_kind="video",
            duration_sec=120.0,
        )
        item = _av_crop(  # virtual window: seek into source
            path=str(src),
            filename="source.mov",
            status="keep",
            in_ms=60_000,
            out_ms=70_000,
        )
        item.is_cropped_file = lambda parent=None: False  # type: ignore[method-assign]
        captured: list[list[str]] = []

        def fake_run(cmd, should_cancel=None, timeout_sec=0.0):
            captured.append(list(cmd))
            Path(cmd[-1]).write_bytes(b"encoded")
            return MagicMock(returncode=0, stderr="", stdout="")

        with (
            patch("triage.encoding.path_is_file_quick", return_value=True),
            patch("triage.encoding.resolve_ffmpeg", return_value="ffmpeg"),
            patch("triage.encoding.run_ffmpeg_cancellable", side_effect=fake_run),
            patch("triage.encoding.verify_dnxhr_output"),
            patch("triage.encoding.preserve_timestamps"),
        ):
            encode_segment(
                item, tmp_path / "encode", parent=parent, overwrite=True
            )

        assert len(captured) == 1
        cmd = captured[0]
        ss_i = cmd.index("-ss")
        to_i = cmd.index("-to")
        in_i = cmd.index("-i")
        assert ss_i < to_i < in_i
        assert cmd[ss_i + 1] == "60.000"
        assert cmd[to_i + 1] == "70.000"

    def test_batch_skips_counts_and_cancel(self, tmp_path: Path):
        src = tmp_path / "src.mov"
        src.write_bytes(b"x")
        good = _av_crop(id=1, path=str(src), filename="a.mov", status="hero")
        bad = make_item(id=2, filename="b.mp4")

        def fake_run(cmd, should_cancel=None, timeout_sec=0.0):
            Path(cmd[-1]).write_bytes(b"ok")
            return MagicMock(returncode=0, stderr="", stdout="")

        with (
            patch("triage.encoding.path_is_file_quick", return_value=True),
            patch("triage.encoding.resolve_ffmpeg", return_value="ffmpeg"),
            patch("triage.encoding.run_ffmpeg_cancellable", side_effect=fake_run),
            patch("triage.encoding.verify_dnxhr_output"),
            patch("triage.encoding.preserve_timestamps"),
        ):
            result = encode_batch([good, bad], tmp_path / "encode", overwrite=True)
        assert result.ok == 1 and result.skipped == 1
        assert len(result.written) == 1
        assert result.written[0][0] == good.id
        assert result.written[0][1].is_file()

        with patch("triage.encoding.path_is_file_quick", return_value=True):
            cancelled = encode_batch(
                [good, good],
                tmp_path / "encode",
                should_cancel=lambda: True,
            )
        assert cancelled.ok == 0

    def test_batch_on_written_callback(self, tmp_path: Path):
        src = tmp_path / "src.mov"
        src.write_bytes(b"x")
        good = _av_crop(id=1, path=str(src), filename="a.mov", status="hero")
        seen: list[tuple[int, Path]] = []

        def fake_run(cmd, should_cancel=None, timeout_sec=0.0):
            Path(cmd[-1]).write_bytes(b"ok")
            return MagicMock(returncode=0, stderr="", stdout="")

        with (
            patch("triage.encoding.path_is_file_quick", return_value=True),
            patch("triage.encoding.resolve_ffmpeg", return_value="ffmpeg"),
            patch("triage.encoding.run_ffmpeg_cancellable", side_effect=fake_run),
            patch("triage.encoding.verify_dnxhr_output"),
            patch("triage.encoding.preserve_timestamps"),
        ):
            result = encode_batch(
                [good],
                tmp_path / "encode",
                overwrite=True,
                on_written=lambda cid, dest: seen.append((cid, dest)),
            )
        assert result.ok == 1
        assert seen == [(good.id, result.written[0][1])]


class TestBatchSkipExisting:
    """Incremental re-runs: what is already on disk is recorded, not re-encoded."""

    def _crop_with_existing_dest(self, tmp_path: Path):
        src = tmp_path / "src.mov"
        src.write_bytes(b"x")
        item = _av_crop(id=7, path=str(src), filename="a.mov", status="hero")
        dest = encode_output_path(tmp_path / "encode", item)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"already encoded")
        return item, dest

    def test_existing_destination_is_adopted_not_re_encoded(self, tmp_path: Path):
        item, dest = self._crop_with_existing_dest(tmp_path)
        seen: list[tuple[int, Path]] = []
        with patch("triage.encoding.run_ffmpeg_cancellable") as run:
            result = encode_batch(
                [item],
                tmp_path / "encode",
                skip_existing=True,
                on_written=lambda cid, d: seen.append((cid, d)),
            )
        run.assert_not_called()
        assert result.existing == 1
        assert result.ok == 0 and result.failed == 0
        assert not result.errors
        assert result.written == [(item.id, dest)]  # caller still records the receipt
        assert seen == [(item.id, dest)]
        assert dest.read_bytes() == b"already encoded"

    def test_overwrite_wins_over_skip_existing(self, tmp_path: Path):
        item, dest = self._crop_with_existing_dest(tmp_path)

        def fake_run(cmd, should_cancel=None, timeout_sec=0.0):
            Path(cmd[-1]).write_bytes(b"fresh")
            return MagicMock(returncode=0, stderr="", stdout="")

        with (
            patch("triage.encoding.resolve_ffmpeg", return_value="ffmpeg"),
            patch("triage.encoding.run_ffmpeg_cancellable", side_effect=fake_run),
            patch("triage.encoding.verify_dnxhr_output"),
            patch("triage.encoding.preserve_timestamps"),
        ):
            result = encode_batch(
                [item],
                tmp_path / "encode",
                overwrite=True,
                skip_existing=True,
            )
        assert result.ok == 1 and result.existing == 0
        assert dest.read_bytes() == b"fresh"

    def test_without_skip_existing_a_collision_still_fails(self, tmp_path: Path):
        item, _ = self._crop_with_existing_dest(tmp_path)
        with patch("triage.encoding.resolve_ffmpeg", return_value="ffmpeg"):
            result = encode_batch([item], tmp_path / "encode")
        assert result.failed == 1 and result.existing == 0
