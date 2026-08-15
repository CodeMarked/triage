"""Filmstrip tile decisions: which rows need ffmpeg, and what each tile says.

Pure logic only — no widgets, so these run without a display.
"""

from __future__ import annotations

import pytest

from triage import filmstrip
from triage.filmstrip import _job_kind, _kind_badge, _tile_spec
from triage.thumbs import KIND_IMAGE, KIND_POSTER, KIND_PROBE
from tests.helpers import make_item


@pytest.fixture
def with_ffmpeg(monkeypatch):
    monkeypatch.setattr(filmstrip, "ffmpeg_available", lambda: True)


@pytest.fixture
def without_ffmpeg(monkeypatch):
    monkeypatch.setattr(filmstrip, "ffmpeg_available", lambda: False)


class TestJobKind:
    @pytest.mark.parametrize(
        "kwargs,expected",
        [
            ({"media_kind": "video"}, KIND_POSTER),
            ({"media_kind": "image"}, KIND_IMAGE),
            ({"media_kind": "audio"}, KIND_PROBE),
            ({"media_kind": "caption"}, KIND_PROBE),
        ],
    )
    def test_source_kinds(self, with_ffmpeg, kwargs, expected):
        assert _job_kind(make_item(**kwargs)) == expected

    def test_av_segment_gets_a_poster(self, with_ffmpeg):
        item = make_item(
            parent_id=1, in_ms=0, out_ms=5000, extract_kind="av", role="cropped"
        )
        assert _job_kind(item) == KIND_POSTER

    def test_audio_segment_does_not(self, with_ffmpeg):
        item = make_item(
            parent_id=1, in_ms=0, out_ms=5000, extract_kind="audio", role="cropped"
        )
        assert _job_kind(item) == KIND_PROBE

    def test_without_ffmpeg_video_falls_back_to_a_probe(self, without_ffmpeg):
        assert _job_kind(make_item(media_kind="video")) == KIND_PROBE

    def test_without_ffmpeg_images_still_decode(self, without_ffmpeg):
        assert _job_kind(make_item(media_kind="image")) == KIND_IMAGE


class TestKindBadge:
    @pytest.mark.parametrize(
        "kind,expected",
        [
            ("video", "VID"),
            ("audio", "AUD"),
            ("image", "IMG"),
            ("caption", "CAP"),
        ],
    )
    def test_source_badges(self, kind, expected):
        assert _kind_badge(make_item(media_kind=kind)) == expected

    @pytest.mark.parametrize(
        "extract_kind,expected", [("av", "VIDEO"), ("audio", "AUDIO")]
    )
    def test_segment_badges(self, extract_kind, expected):
        item = make_item(
            parent_id=1, in_ms=0, out_ms=1000, extract_kind=extract_kind
        )
        assert _kind_badge(item) == expected


class TestTileSpec:
    def test_duration_comes_from_the_clip(self):
        spec = _tile_spec(make_item(duration_sec=125.0), offline=False)
        assert spec.duration == "2:05"

    def test_segment_shows_its_own_length_not_the_source(self):
        item = make_item(duration_sec=3600.0, in_ms=1_000, out_ms=31_000)
        assert _tile_spec(item, offline=False).duration == "0:30"

    def test_unknown_duration_is_blank_not_zero(self):
        assert _tile_spec(make_item(duration_sec=None), offline=False).duration == ""

    def test_offline_flag_is_carried_through(self):
        assert _tile_spec(make_item(), offline=True).offline is True

    def test_spec_is_hashable_so_placeholders_can_be_memoised(self):
        a = _tile_spec(make_item(), offline=False)
        b = _tile_spec(make_item(), offline=False)
        assert a == b
        assert len({a, b}) == 1

    def test_status_change_is_a_different_placeholder(self):
        plain = _tile_spec(make_item(status="unreviewed"), offline=False)
        skipped = _tile_spec(make_item(status="skip"), offline=False)
        assert plain != skipped

    def test_draft_accents_change_the_placeholder(self):
        plain_skip = _tile_spec(make_item(status="skip"), offline=False)
        with_keep = _tile_spec(
            make_item(status="skip", draft_keep=True), offline=False
        )
        with_both = _tile_spec(
            make_item(status="skip", draft_keep=True, draft_hero=True),
            offline=False,
        )
        assert plain_skip.draft_accents == frozenset()
        assert with_keep.draft_accents == frozenset({"keep"})
        assert with_both.draft_accents == frozenset({"keep", "hero"})
        assert plain_skip != with_keep != with_both


class TestBarStyling:
    def test_skip_reads_differently_from_unreviewed(self):
        heights = filmstrip._BAR_HEIGHTS
        assert heights["skip"] > filmstrip._BAR_DEFAULT_HEIGHT > heights["unreviewed"]
        assert (
            filmstrip._STATUS_COLORS["skip"] != filmstrip._STATUS_COLORS["unreviewed"]
        )

    def test_chips_clear_the_tallest_bar(self):
        assert filmstrip._BAR_MAX_HEIGHT == max(
            *filmstrip._BAR_HEIGHTS.values(), filmstrip._BAR_DEFAULT_HEIGHT
        )

    def test_barber_pole_paints_without_error(self):
        pytest.importorskip("PySide6")
        from PySide6.QtGui import QImage, QPainter
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        if app is None:
            QApplication([])

        image = QImage(88, 88, QImage.Format_ARGB32)
        image.fill(0)
        painter = QPainter(image)
        filmstrip._paint_status_bar(
            painter, "skip", frozenset({"keep", "hero"})
        )
        painter.end()
        # Sanity: at least one non-transparent pixel in the bar region.
        assert any(
            image.pixelColor(x, 85).alpha() > 0 for x in range(0, 88, 4)
        )


class TestEmptyHint:
    @pytest.fixture
    def qapp(self):
        pytest.importorskip("PySide6")
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        if app is None:
            app = QApplication([])
        return app

    def test_catalog_empty_with_no_items_shows_hint(self, qapp):
        from triage.filmstrip import MediaFilmstrip

        strip = MediaFilmstrip()
        strip.set_catalog_empty(True)
        assert strip.is_empty_hint_visible()
        strip.shutdown()

    def test_items_win_over_catalog_empty_flag(self, qapp):
        from triage.filmstrip import MediaFilmstrip

        strip = MediaFilmstrip()
        strip.set_catalog_empty(True)
        strip.set_items([make_item()], 0)
        assert not strip.is_empty_hint_visible()
        strip.shutdown()

    def test_not_empty_with_no_items_shows_list(self, qapp):
        from triage.filmstrip import MediaFilmstrip

        strip = MediaFilmstrip()
        strip.set_catalog_empty(False)
        assert not strip.is_empty_hint_visible()
        strip.shutdown()


class TestPlaylistSelection:
    @pytest.fixture
    def qapp(self):
        pytest.importorskip("PySide6")
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        if app is None:
            app = QApplication([])
        return app

    def test_set_current_index_keeps_multi_selection(self, qapp):
        from triage.filmstrip import MediaFilmstrip

        strip = MediaFilmstrip()
        strip.set_items([make_item(id=i) for i in range(1, 5)], 0)
        for row in (0, 1, 2):
            strip.list.item(row).setSelected(True)
        strip.set_current_index(2)
        assert strip.selected_rows() == [0, 1, 2]
        assert strip.list.currentRow() == 2
        strip.shutdown()

    def test_set_current_index_selects_single_row(self, qapp):
        from triage.filmstrip import MediaFilmstrip

        strip = MediaFilmstrip()
        strip.set_items([make_item(id=i) for i in range(1, 5)], 0)
        strip.set_current_index(2)
        assert strip.selected_rows() == [2]
        assert strip.list.currentRow() == 2
        strip.shutdown()

    def test_select_all(self, qapp):
        from triage.filmstrip import MediaFilmstrip

        strip = MediaFilmstrip()
        strip.set_items([make_item(id=i) for i in range(1, 4)], 0)
        strip.select_all()
        assert strip.selected_rows() == [0, 1, 2]
        strip.shutdown()

    def test_rubber_band_and_extended_mode(self, qapp):
        from PySide6.QtWidgets import QAbstractItemView
        from triage.filmstrip import MediaFilmstrip

        strip = MediaFilmstrip()
        assert strip.list.selectionMode() == QAbstractItemView.ExtendedSelection
        assert strip.list.isSelectionRectVisible()
        assert not strip.list.dragEnabled()
        strip.shutdown()
