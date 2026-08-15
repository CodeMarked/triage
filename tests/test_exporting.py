"""Export CSV/JSON/EDL/stills and timecode math."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from triage.db import CroppedFileRecord
from triage.formatters import join_note_entries
from triage.exporting import (
    RESOLVE_METADATA_CSV,
    _frames_to_tc,
    _fps_or_default,
    _ms_to_frame,
    copy_select_items,
    encode_match_filename,
    estimate_crop_bytes,
    estimate_selects_bytes,
    export_csv,
    export_edl,
    export_json,
    export_resolve_metadata_csv,
    export_select_paths,
    planned_copy_paths,
    still_select_items,
    whole_select_items,
)
from tests.helpers import add_source, make_item


class TestTimecodeMath:
    @pytest.mark.parametrize(
        "item_fps,expected",
        [(24.0, 24.0), (29.97, 29.97), (0, 24.0), (None, 24.0), (-1, 24.0)],
    )
    def test_fps_or_default(self, item_fps, expected):
        item = make_item(fps=item_fps)
        assert _fps_or_default(item) == expected

    @pytest.mark.parametrize(
        "ms,fps,frame",
        [
            (None, 24, None),
            (0, 24, 0),
            (1000, 24, 24),
            (500, 24, 12),
            (-100, 24, 0),
            (1001, 24, 24),  # round
        ],
    )
    def test_ms_to_frame(self, ms, fps, frame):
        assert _ms_to_frame(ms, fps) == frame

    @pytest.mark.parametrize(
        "frames,fps,tc",
        [
            (0, 24, "00:00:00:00"),
            (24, 24, "00:00:01:00"),
            (23, 24, "00:00:00:23"),
            (24 * 60, 24, "00:01:00:00"),
            (24 * 3600, 24, "01:00:00:00"),
            (-5, 24, "00:00:00:00"),
        ],
    )
    def test_frames_to_tc(self, frames, fps, tc):
        assert _frames_to_tc(frames, fps) == tc


class TestExportMeta:
    def test_csv_and_json_empty(self, catalog, tmp_path: Path):
        n = export_csv(catalog, tmp_path / "out.csv")
        assert n == 0
        assert (tmp_path / "out.csv").read_text(encoding="utf-8") == ""
        n = export_json(catalog, tmp_path / "out.json")
        assert n == 0
        assert json.loads((tmp_path / "out.json").read_text(encoding="utf-8")) == []

    def test_csv_json_row_aliases(self, catalog, tmp_path: Path):
        f = tmp_path / "clip.mp4"
        f.write_bytes(b"x")
        item = add_source(catalog, f)
        catalog.set_status(item.id, "hero")
        catalog.set_notes(item.id, "good take")
        with patch("triage.exporting.path_is_file_quick", return_value=True):
            assert export_csv(catalog, tmp_path / "a.csv") == 1
            assert export_json(catalog, tmp_path / "a.json") == 1
        with (tmp_path / "a.csv").open(encoding="utf-8", newline="") as fh:
            row = next(csv.DictReader(fh))
        assert row["File Name"] == "clip.mp4"
        assert row["Keywords"] == "hero"
        assert row["Comments"] == "good take"
        payload = json.loads((tmp_path / "a.json").read_text(encoding="utf-8"))
        assert payload[0]["status"] == "hero"

    def test_csv_joins_note_entries(self, catalog, tmp_path: Path):
        f = tmp_path / "clip.mp4"
        f.write_bytes(b"x")
        item = add_source(catalog, f)
        catalog.set_notes(item.id, join_note_entries(["first", "second\nwrap"]))
        with patch("triage.exporting.path_is_file_quick", return_value=True):
            assert export_csv(catalog, tmp_path / "a.csv") == 1
        with (tmp_path / "a.csv").open(encoding="utf-8", newline="") as fh:
            row = next(csv.DictReader(fh))
        assert row["Comments"] == "first\n\nsecond\nwrap"
        assert "\x1e" not in row["Comments"]


class TestResolveMetadataCsv:
    def test_file_name_is_dnxhr_mov(self, tmp_path: Path):
        crop = make_item(
            filename="clip_h1.mp4",
            status="hero",
            role="cropped",
            parent_id=9,
            notes="crop note",
            in_ms=0,
            out_ms=1000,
        )
        parent = make_item(id=9, filename="clip.mp4", notes="whole note")
        dest = tmp_path / "dnxhr" / RESOLVE_METADATA_CSV
        n = export_resolve_metadata_csv(
            [crop],
            dest,
            parents={9: parent},
            file_name_for=encode_match_filename,
        )
        assert n == 1
        with dest.open(encoding="utf-8", newline="") as fh:
            row = next(csv.DictReader(fh))
        assert row["File Name"] == "clip_h1.mov"
        assert row["Keywords"] == "hero"
        assert row["Comments"] == "crop note"
        assert row["Description"] == "crop note"
        assert row["Source Comments"] == "whole note"

    def test_empty_notes_still_emits_row(self, tmp_path: Path):
        crop = make_item(
            filename="keep_a.mov",
            status="keep",
            role="cropped",
            parent_id=1,
            notes="",
        )
        dest = tmp_path / RESOLVE_METADATA_CSV
        export_resolve_metadata_csv(
            [crop], dest, file_name_for=encode_match_filename
        )
        with dest.open(encoding="utf-8", newline="") as fh:
            row = next(csv.DictReader(fh))
        assert row["File Name"] == "keep_a.mov"
        assert row["Keywords"] == "keep"
        assert row["Comments"] == ""
        assert row["Source Comments"] == ""

    def test_rewrites_existing(self, tmp_path: Path):
        dest = tmp_path / RESOLVE_METADATA_CSV
        first = make_item(filename="a.mp4", notes="old")
        export_resolve_metadata_csv([first], dest)
        second = make_item(filename="a.mp4", notes="new")
        export_resolve_metadata_csv([second], dest)
        with dest.open(encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        assert len(rows) == 1
        assert rows[0]["Comments"] == "new"


class TestExportEdl:
    def test_edl_skips_audio_and_zero_dur(self, catalog, tmp_path: Path):
        f = tmp_path / "p.mp4"
        f.write_bytes(b"x")
        parent = add_source(catalog, f, fps=24.0)
        catalog.add_cropped_file(
            parent.id,
            CroppedFileRecord(
                path=str(tmp_path / "hero.mov"),
                filename="LongNameClip.mov",
                in_ms=0,
                out_ms=2000,
                status="hero",
                extract_kind="av",
                fps=24.0,
            ),
        )
        catalog.add_cropped_file(
            parent.id,
            CroppedFileRecord(
                path=str(tmp_path / "aud.wav"),
                filename="aud.wav",
                in_ms=0,
                out_ms=2000,
                status="keep",
                extract_kind="audio",
            ),
        )
        catalog.add_cropped_file(
            parent.id,
            CroppedFileRecord(
                path=str(tmp_path / "zero.mov"),
                filename="zero.mov",
                in_ms=100,
                out_ms=100,
                status="keep",
                extract_kind="av",
                fps=24.0,
            ),
        )
        n = export_edl(catalog, tmp_path / "out.edl", title="TEST")
        text = (tmp_path / "out.edl").read_text(encoding="utf-8")
        assert n == 1
        assert "TITLE: TEST" in text
        assert "FCM: NON-DROP FRAME" in text
        assert "LONGNAME" in text  # reel truncated upper stem
        assert "aud.wav" not in text

    def test_edl_empty(self, catalog, tmp_path: Path):
        assert export_edl(catalog, tmp_path / "e.edl") == 0
        text = (tmp_path / "e.edl").read_text(encoding="utf-8")
        assert "TITLE:" in text


class TestSelectPaths:
    def test_export_select_paths(self, catalog, tmp_path: Path):
        f = tmp_path / "a.mp4"
        f.write_bytes(b"x")
        item = add_source(catalog, f)
        catalog.set_status(item.id, "hero")
        n = export_select_paths(catalog, tmp_path / "sel.txt")
        assert n == 1
        assert "a.mp4" in (tmp_path / "sel.txt").read_text(encoding="utf-8")


class TestSelectsBagCopy:
    def test_stills_and_wholes_lists(self, catalog, tmp_path: Path):
        img = tmp_path / "shot.jpg"
        img.write_bytes(b"img")
        still = add_source(catalog, img, media_kind="image", has_audio=False, width=100, height=100)
        catalog.set_status(still.id, "hero")
        vid = add_source(catalog, tmp_path / "cam.mp4")
        catalog.set_status(vid.id, "keep")
        skipped = add_source(catalog, tmp_path / "nope.mp4")
        catalog.set_status(skipped.id, "skip")
        assert [i.id for i in still_select_items(catalog)] == [still.id]
        assert [i.id for i in whole_select_items(catalog)] == [vid.id]

    def test_copy_collision_and_offline(self, catalog, tmp_path: Path):
        dest = tmp_path / "selects"
        img = tmp_path / "media" / "shot.jpg"
        img.parent.mkdir(exist_ok=True)
        img.write_bytes(b"img1")
        item = add_source(
            catalog, img, media_kind="image", has_audio=False, width=100, height=100
        )
        catalog.set_status(item.id, "hero")
        fresh = catalog.get(item.id)
        planned = planned_copy_paths([fresh], dest)
        assert planned == [dest / "shot.jpg"]

        dest.mkdir(parents=True)
        (dest / "shot.jpg").write_bytes(b"other")
        with patch("triage.exporting.path_is_file_quick", return_value=True):
            result = copy_select_items([fresh], dest)
        assert result.copied == 1
        assert (dest / f"shot_{item.id}.jpg").is_file()

        gone = add_source(
            catalog, tmp_path / "gone.jpg", media_kind="image", has_audio=False
        )
        catalog.set_status(gone.id, "keep")
        missing = catalog.get(gone.id)
        with patch("triage.exporting.path_is_file_quick", return_value=False):
            result = copy_select_items([missing], dest)
        assert result.skipped == 1
        assert result.copied == 0


class TestSelectsEstimates:
    def test_crop_bytes_proportional(self):
        parent = make_item(file_size=1_000_000, duration_sec=10.0)
        half = estimate_crop_bytes(parent, 0, 5000, extract_kind="av")
        assert 500_000 < half < 600_000  # includes keyframe pad

    def test_wav_uses_pcm(self):
        parent = make_item(sample_rate=48000, audio_channels=2)
        n = estimate_crop_bytes(
            parent, 0, 1000, extract_kind="audio", audio_format="wav"
        )
        assert n == 48000 * 2 * 2

    def test_skip_existing_subtracts(self, tmp_path: Path):
        dest = tmp_path / "selects"
        dest.mkdir()
        item = make_item(
            id=3,
            path=str(tmp_path / "cam.mp4"),
            filename="cam.mp4",
            file_size=8_000_000,
            status="keep",
        )
        (dest / "cam.mp4").write_bytes(b"x")
        with patch("triage.exporting.path_is_file_quick", return_value=True):
            n = estimate_selects_bytes(
                stills=[],
                wholes=[item],
                crop_jobs=[],
                dest_dir=dest,
                skip_existing=True,
            )
        assert n == 0
        n2 = estimate_selects_bytes(
            stills=[],
            wholes=[item],
            crop_jobs=[],
            dest_dir=dest,
            skip_existing=False,
        )
        assert n2 == 8_000_000
