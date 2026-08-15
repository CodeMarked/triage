"""Catalog state transitions, CRUD, validation, remapping."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from triage.db import (
    APPLICATION_ID,
    SCHEMA_VERSION,
    Catalog,
    CatalogError,
    CropSelection,
    CroppedFileRecord,
    ProjectPaths,
    default_project_paths,
    ensure_project_layout,
    normalize_audio_crop_format,
)
from tests.helpers import add_source


class TestNormalizeAudioCropFormat:
    @pytest.mark.parametrize(
        "value,expected",
        [
            (None, "wav"),
            ("", "wav"),
            ("  ", "wav"),
            ("wav", "wav"),
            ("WAV", "wav"),
            (".wav", "wav"),
            ("m4a", "m4a"),
            (".M4A", "m4a"),
            ("mp3", "wav"),
            ("flac", "wav"),
        ],
    )
    def test_normalize(self, value, expected):
        assert normalize_audio_crop_format(value) == expected


class TestProjectLayout:
    def test_default_paths_and_ensure(self, tmp_path: Path):
        paths = default_project_paths(tmp_path)
        assert paths.media == tmp_path / "media"
        assert paths.selects == tmp_path / "export" / "selects"
        assert paths.encode == tmp_path / "export" / "dnxhr"
        assert paths.is_complete()
        db = ensure_project_layout(tmp_path)
        assert db == tmp_path / "triage.db"
        assert (tmp_path / "export").is_dir()
        for d in (paths.media, paths.selects, paths.encode):
            assert d.is_dir()
        readme = tmp_path / "README.txt"
        assert readme.is_file()
        text = readme.read_text(encoding="utf-8")
        assert "format version 1" in text
        assert "linked media" in text
        assert "Back up catalog" in text
        assert "export/selects/" in text
        assert "export/dnxhr/" in text
        readme.write_text("custom\n", encoding="utf-8")
        ensure_project_layout(tmp_path)
        assert readme.read_text(encoding="utf-8") == "custom\n"
        cat = Catalog(db)
        assert cat.paths_complete()
        assert cat.get_paths() == paths
        cat.close()


class TestCatalogIdentity:
    def test_new_catalog_claims_application_id(self, catalog: Catalog):
        assert catalog._application_id() == APPLICATION_ID
        assert catalog.get_meta("schema_version") == str(SCHEMA_VERSION)
        assert SCHEMA_VERSION == 1
        assert "stem" not in catalog._column_names("media")  # SQL prefilter only

    def test_foreign_sqlite_rejected(self, tmp_path: Path):
        foreign = tmp_path / "other.db"
        conn = sqlite3.connect(foreign)
        conn.execute("CREATE TABLE unrelated(id INTEGER)")
        conn.execute("PRAGMA application_id = 12345")
        conn.commit()
        conn.close()
        with pytest.raises(CatalogError, match="Not a Triage"):
            Catalog(foreign)

    def test_unmarked_sqlite_with_tables_rejected(self, tmp_path: Path):
        path = tmp_path / "unmarked.db"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute(
            "CREATE TABLE media(id INTEGER PRIMARY KEY, path TEXT, "
            "filename TEXT, status TEXT, notes TEXT, created_at TEXT, updated_at TEXT)"
        )
        conn.commit()
        conn.close()
        with pytest.raises(CatalogError, match="Not a Triage"):
            Catalog(path)

    def test_foreign_application_id_rejected(self, tmp_path: Path):
        path = tmp_path / "foreign.db"
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA application_id = 0x50435443")
        conn.commit()
        conn.close()
        with pytest.raises(CatalogError, match="Not a Triage"):
            Catalog(path)

    def test_wrong_schema_version_refused(self, tmp_path: Path):
        ensure_project_layout(tmp_path)
        cat = Catalog(tmp_path / "triage.db")
        cat.set_meta("schema_version", "999")
        cat.close()
        with pytest.raises(CatalogError, match="does not match this app"):
            Catalog(tmp_path / "triage.db")

    def test_healthy_catalog_passes_integrity_check(self, catalog: Catalog):
        assert catalog._application_id() == APPLICATION_ID
        row = catalog._conn.execute("PRAGMA integrity_check").fetchone()
        assert row is not None and str(row[0]).lower() == "ok"


class TestPathsAndMeta:
    def test_paths_roundtrip(self, catalog: Catalog, project_root: Path):
        assert catalog.paths_complete()
        paths = catalog.get_paths()
        assert paths is not None
        assert paths.selects == project_root / "export" / "selects"
        assert paths.encode == project_root / "export" / "dnxhr"

    def test_incomplete_paths(self, tmp_path: Path):
        cat = Catalog(tmp_path / "empty.db")
        assert cat.get_paths() is None
        assert not cat.paths_complete()
        cat.close()

    def test_audio_crop_format_meta(self, catalog: Catalog):
        assert catalog.get_audio_crop_format() == "wav"
        catalog.set_audio_crop_format("m4a")
        assert catalog.get_audio_crop_format() == "m4a"
        catalog.set_audio_crop_format("bogus")
        assert catalog.get_audio_crop_format() == "wav"

    def test_encode_profile_meta(self, catalog: Catalog):
        assert catalog.get_encode_profiles() == {"hero": "hqx", "keep": "hq"}
        catalog.set_encode_profiles(hero="sq", keep="lb")
        assert catalog.get_encode_profiles() == {"hero": "sq", "keep": "lb"}
        catalog.set_encode_profiles(hero="nope", keep="hqx")
        assert catalog.get_encode_profiles() == {"hero": "hqx", "keep": "hqx"}


class TestAddOrUpdateFile:
    def test_insert_and_update_preserves_status(
        self, catalog: Catalog, tmp_path: Path
    ):
        f = tmp_path / "clip.mp4"
        f.write_bytes(b"x")
        mid, inserted = catalog.add_or_update_file(f, media_kind="video", has_audio=True)
        assert inserted
        catalog.set_status(mid, "hero")
        catalog.set_notes(mid, "note")
        mid2, inserted2 = catalog.add_or_update_file(
            f, media_kind="video", duration_sec=90.0, has_audio=True
        )
        assert mid2 == mid and not inserted2
        item = catalog.get(mid)
        assert item is not None
        assert item.status == "hero"
        assert item.notes == "note"
        assert item.duration_sec == 90.0

    def test_invalid_kind_and_role(self, catalog: Catalog, tmp_path: Path):
        f = tmp_path / "x.mp4"
        f.write_bytes(b"x")
        with pytest.raises(ValueError, match="media_kind"):
            catalog.add_or_update_file(f, media_kind="bogus")
        with pytest.raises(ValueError, match="role"):
            catalog.add_or_update_file(f, media_kind="video", role="bogus")

    def test_caption_defaults_to_sidecar(self, catalog: Catalog, tmp_path: Path):
        f = tmp_path / "clip.srt"
        f.write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n", encoding="utf-8")
        mid, _ = catalog.add_or_update_file(f, media_kind="caption")
        item = catalog.get(mid)
        assert item is not None
        assert item.role == "sidecar"
        assert item.media_kind == "caption"

    def test_source_unchanged(self, catalog: Catalog, tmp_path: Path):
        f = tmp_path / "clip.mp4"
        f.write_bytes(b"xyz")
        catalog.add_or_update_file(
            f,
            media_kind="video",
            file_size=f.stat().st_size,
            date_modified=f.stat().st_mtime,
            has_audio=True,
        )
        assert catalog.source_unchanged(f) is True
        f.write_bytes(b"xyzz")
        assert catalog.source_unchanged(f) is False

    def test_audio_clears_video_dims_on_refresh(
        self, catalog: Catalog, tmp_path: Path
    ):
        f = tmp_path / "a.wav"
        f.write_bytes(b"x")
        mid, _ = catalog.add_or_update_file(
            f, media_kind="video", width=1920, height=1080, fps=24.0
        )
        catalog.add_or_update_file(f, media_kind="audio", has_audio=True)
        item = catalog.get(mid)
        assert item is not None
        assert item.media_kind == "audio"
        assert item.width is None and item.height is None and item.fps is None

    def test_image_clears_audio_fields(self, catalog: Catalog, tmp_path: Path):
        f = tmp_path / "still.jpg"
        f.write_bytes(b"x")
        mid, _ = catalog.add_or_update_file(
            f,
            media_kind="image",
            width=100,
            height=100,
            has_audio=False,
        )
        item = catalog.get(mid)
        assert item is not None
        assert item.has_audio == 0
        assert item.duration_sec is None


class TestStatusAndNotes:
    def test_valid_and_invalid_status(self, catalog: Catalog, tmp_path: Path):
        item = add_source(catalog, tmp_path / "a.mp4")
        (tmp_path / "a.mp4").write_bytes(b"x")
        for status in ("unreviewed", "hero", "keep", "skip"):
            catalog.set_status(item.id, status)
            assert catalog.get(item.id).status == status
        with pytest.raises(ValueError, match="status"):
            catalog.set_status(item.id, "favorite")

    def test_set_status_many_rates_every_id(self, catalog: Catalog, tmp_path: Path):
        items = [add_source(catalog, tmp_path / f"{n}.mp4") for n in range(3)]
        assert catalog.set_status_many([i.id for i in items], "keep") == 3
        assert all(catalog.get(i.id).status == "keep" for i in items)

    def test_set_status_many_is_idempotent_on_duplicates(
        self, catalog: Catalog, tmp_path: Path
    ):
        item = add_source(catalog, tmp_path / "a.mp4")
        assert catalog.set_status_many([item.id, item.id, item.id], "hero") == 1
        assert catalog.get(item.id).status == "hero"

    @pytest.mark.parametrize("ids", [[], [999_999]])
    def test_set_status_many_tolerates_empty_and_unknown(
        self, catalog: Catalog, ids: list[int]
    ):
        assert catalog.set_status_many(ids, "skip") == 0

    def test_set_status_many_rejects_bad_status_before_writing(
        self, catalog: Catalog, tmp_path: Path
    ):
        item = add_source(catalog, tmp_path / "a.mp4")
        with pytest.raises(ValueError, match="status"):
            catalog.set_status_many([item.id], "favorite")
        assert catalog.get(item.id).status == "unreviewed"

    def test_set_status_many_leaves_unselected_rows_alone(
        self, catalog: Catalog, tmp_path: Path
    ):
        rated = add_source(catalog, tmp_path / "a.mp4")
        other = add_source(catalog, tmp_path / "b.mp4")
        catalog.set_status_many([rated.id], "skip")
        assert catalog.get(other.id).status == "unreviewed"

    def test_reset_triage(self, catalog: Catalog, tmp_path: Path):
        a = add_source(catalog, tmp_path / "a.mp4")
        b = add_source(catalog, tmp_path / "b.mp4")
        (tmp_path / "a.mp4").write_bytes(b"x")
        (tmp_path / "b.mp4").write_bytes(b"x")
        catalog.set_status(a.id, "hero")
        catalog.set_status(b.id, "skip")
        from triage.db import CropSelection

        catalog.set_crop_selections(
            a.id,
            [CropSelection(0, 1000, status="keep", extract_kind="av", sort_order=0)],
        )
        result = catalog.reset_triage()
        assert result["statuses"] == 2
        assert result["drafts"] == 1
        assert catalog.get(a.id).status == "unreviewed"
        assert catalog.get(b.id).status == "unreviewed"
        assert catalog.get_crop_selections(a.id) == []
        again = catalog.reset_triage()
        assert again["statuses"] == 0
        assert again["drafts"] == 0

    def test_backup_to_while_open(self, catalog: Catalog, tmp_path: Path):
        add_source(catalog, tmp_path / "a.mp4")
        catalog.set_status(catalog.list_media()[0].id, "hero")
        dest = catalog.backup_to()
        assert dest.is_file()
        assert dest.parent == catalog.db_path.parent / "backups"
        assert dest.name.startswith(tmp_path.name)
        backup = Catalog(dest)
        try:
            items = backup.list_media()
            assert len(items) == 1
            assert items[0].status == "hero"
        finally:
            backup.close()


class TestLinking:
    def test_auto_link_unambiguous(
        self, catalog: Catalog, tmp_path: Path
    ):
        v = tmp_path / "interview.mp4"
        c = tmp_path / "interview.srt"
        v.write_bytes(b"x")
        c.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello search term\n", encoding="utf-8")
        vid = add_source(catalog, v)
        cap_id, _ = catalog.add_or_update_file(c, media_kind="caption")
        linked = catalog.auto_link_caption(cap_id)
        assert linked == vid.id
        assert catalog.captions_for(vid.id)[0].id == cap_id

    def test_auto_link_ambiguous_leaves_unlinked(
        self, catalog: Catalog, tmp_path: Path
    ):
        d1 = tmp_path / "a"
        d2 = tmp_path / "b"
        d1.mkdir()
        d2.mkdir()
        (d1 / "same.mp4").write_bytes(b"x")
        (d2 / "same.mp4").write_bytes(b"x")
        (tmp_path / "same.srt").write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nHi\n", encoding="utf-8"
        )
        add_source(catalog, d1 / "same.mp4")
        add_source(catalog, d2 / "same.mp4")
        cap_id, _ = catalog.add_or_update_file(tmp_path / "same.srt", media_kind="caption")
        assert catalog.auto_link_caption(cap_id) is None
        assert catalog.get(cap_id).linked_media_id is None

    def test_auto_link_already_linked_unchanged(
        self, catalog: Catalog, tmp_path: Path
    ):
        a = tmp_path / "a"
        b = tmp_path / "b"
        a.mkdir()
        b.mkdir()
        (a / "clip.mp4").write_bytes(b"x")
        (b / "clip.mp4").write_bytes(b"y")
        (a / "clip.srt").write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nHi\n", encoding="utf-8"
        )
        vid_a = add_source(catalog, a / "clip.mp4")
        add_source(catalog, b / "clip.mp4")
        cap_id, _ = catalog.add_or_update_file(a / "clip.srt", media_kind="caption")
        catalog.set_linked_media_id(cap_id, vid_a.id)

        # Competing same-stem source must not re-link or clear.
        assert catalog.auto_link_caption(cap_id) == vid_a.id
        assert catalog.get(cap_id).linked_media_id == vid_a.id

    def test_prefer_same_dir_when_ambiguous(
        self, catalog: Catalog, tmp_path: Path
    ):
        d1 = tmp_path / "cam"
        d2 = tmp_path / "other"
        d1.mkdir()
        d2.mkdir()
        (d1 / "take.mp4").write_bytes(b"x")
        (d2 / "take.mp4").write_bytes(b"x")
        (d1 / "take.srt").write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nHi\n", encoding="utf-8"
        )
        add_source(catalog, d1 / "take.mp4")
        add_source(catalog, d2 / "take.mp4")
        cap_id, _ = catalog.add_or_update_file(d1 / "take.srt", media_kind="caption")
        linked = catalog.auto_link_caption(cap_id)
        assert linked is not None
        assert Path(catalog.get(linked).path).parent == d1.resolve()

    def test_find_link_candidates_multi_dot_stem(
        self, catalog: Catalog, tmp_path: Path
    ):
        multi = add_source(catalog, tmp_path / "interview.final.mp4")
        add_source(catalog, tmp_path / "interview.mp4")
        add_source(catalog, tmp_path / "interview.final.take2.mp4")

        hits = catalog.find_link_candidates(stem="interview.final")
        assert {h.id for h in hits} == {multi.id}

        # Shorter stem must not match multi-dot filename via LIKE prefix alone.
        short = catalog.find_link_candidates(stem="interview")
        assert {h.filename for h in short} == {"interview.mp4"}

    def test_find_link_candidates_case_and_prefer_dir(
        self, catalog: Catalog, tmp_path: Path
    ):
        d1 = tmp_path / "A"
        d2 = tmp_path / "B"
        d1.mkdir()
        d2.mkdir()
        (d1 / "Clip.MOV").write_bytes(b"x")
        (d2 / "clip.mp4").write_bytes(b"y")
        a = add_source(catalog, d1 / "Clip.MOV")
        b = add_source(catalog, d2 / "clip.mp4")

        all_hits = catalog.find_link_candidates(stem="CLIP")
        assert {h.id for h in all_hits} == {a.id, b.id}

        preferred = catalog.find_link_candidates(stem="clip", prefer_dir=d1)
        assert [h.id for h in preferred] == [a.id]

    def test_find_link_candidates_escapes_like_wildcards(
        self, catalog: Catalog, tmp_path: Path
    ):
        special = add_source(catalog, tmp_path / "clip_100%_done.mp4")
        add_source(catalog, tmp_path / "clip_100X_done.mp4")
        add_source(catalog, tmp_path / "clip_100_done.mp4")

        hits = catalog.find_link_candidates(stem="clip_100%_done")
        assert {h.id for h in hits} == {special.id}

    def test_self_link_rejected(self, catalog: Catalog, tmp_path: Path):
        item = add_source(catalog, tmp_path / "x.mp4")
        (tmp_path / "x.mp4").write_bytes(b"x")
        with pytest.raises(ValueError, match="itself"):
            catalog.set_linked_media_id(item.id, item.id)

    def test_link_missing_target(self, catalog: Catalog, tmp_path: Path):
        item = add_source(catalog, tmp_path / "x.mp4")
        (tmp_path / "x.mp4").write_bytes(b"x")
        with pytest.raises(ValueError, match="not found"):
            catalog.set_linked_media_id(item.id, 99999)

    def test_search_skips_caption_body_matches_filename(
        self, catalog: Catalog, tmp_path: Path
    ):
        v = tmp_path / "doc.mp4"
        c = tmp_path / "doc.srt"
        v.write_bytes(b"x")
        c.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nUniquePhraseXYZ\n",
            encoding="utf-8",
        )
        vid = add_source(catalog, v)
        cap_id, _ = catalog.add_or_update_file(c, media_kind="caption")
        catalog.set_linked_media_id(cap_id, vid.id)

        assert catalog.list_media(search="UniquePhraseXYZ") == []

        name_hits = catalog.list_media(search="doc.srt")
        assert {h.id for h in name_hits} == {cap_id}

    def test_search_escapes_like_wildcards(self, catalog: Catalog, tmp_path: Path):
        special = tmp_path / "clip_100%_done.mp4"
        other = tmp_path / "normal.mp4"
        special.write_bytes(b"x")
        other.write_bytes(b"y")
        sid = add_source(catalog, special).id
        oid = add_source(catalog, other).id

        # Bare % is literal — matches the special name only, not every row.
        pct_hits = catalog.list_media(search="%")
        assert {h.id for h in pct_hits} == {sid}
        assert oid not in {h.id for h in pct_hits}

        hits = catalog.list_media(search="100%")
        assert {h.id for h in hits} == {sid}

        hits_us = catalog.list_media(search="clip_100")
        assert {h.id for h in hits_us} == {sid}
        assert oid not in {h.id for h in hits_us}


class TestCroppedFileRecords:
    def _parent(self, catalog: Catalog, tmp_path: Path):
        f = tmp_path / "parent.mp4"
        f.write_bytes(b"x")
        return add_source(catalog, f, has_audio=True)

    def test_add_crop_keeps_parent_rating_and_swaps_range(
        self, catalog: Catalog, tmp_path: Path
    ):
        parent = self._parent(catalog, tmp_path)
        crop_path = tmp_path / "cropped" / "out.mov"
        crop_path.parent.mkdir(exist_ok=True)
        crop_path.write_bytes(b"y")
        cid = catalog.add_cropped_file(
            parent.id,
            CroppedFileRecord(
                path=str(crop_path),
                filename=crop_path.name,
                in_ms=5000,
                out_ms=1000,  # inverted → swapped
                status="hero",
                extract_kind="av",
            ),
        )
        parent2 = catalog.get(parent.id)
        crop = catalog.get(cid)
        # Cropping never rewrites the user's rating; processed is derived.
        assert parent2.status == "unreviewed"
        assert parent2.is_processed and parent2.crop_child_count == 1
        assert crop is not None
        assert crop.in_ms == 1000 and crop.out_ms == 5000
        assert crop.role == "cropped" and crop.is_segment
        assert crop.segment_duration_sec == 4.0

    def test_replace_same_range(self, catalog: Catalog, tmp_path: Path):
        parent = self._parent(catalog, tmp_path)
        crop = CroppedFileRecord(
            path=str(tmp_path / "a.mov"),
            filename="a.mov",
            in_ms=0,
            out_ms=1000,
            status="keep",
            extract_kind="av",
        )
        id1 = catalog.add_cropped_file(parent.id, crop)
        crop2 = CroppedFileRecord(
            path=str(tmp_path / "b.mov"),
            filename="b.mov",
            in_ms=0,
            out_ms=1000,
            status="hero",
            extract_kind="av",
        )
        id2 = catalog.add_cropped_file(parent.id, crop2)
        children = catalog.children_of(parent.id)
        assert len(children) == 1
        assert children[0].id == id2
        assert children[0].filename == "b.mov"
        assert children[0].status == "hero"
        # SQLite may reuse the deleted rowid; only one child must remain.
        assert id1 == id2 or catalog.get(id1) is None

    def test_cannot_crop_a_segment(self, catalog: Catalog, tmp_path: Path):
        parent = self._parent(catalog, tmp_path)
        cid = catalog.add_cropped_file(
            parent.id,
            CroppedFileRecord(
                path=str(tmp_path / "c.mov"),
                filename="c.mov",
                in_ms=0,
                out_ms=1000,
                status="keep",
                extract_kind="av",
            ),
        )
        with pytest.raises(ValueError, match="Cannot crop a segment"):
            catalog.add_cropped_file(
                cid,
                CroppedFileRecord(
                    path=str(tmp_path / "d.mov"),
                    filename="d.mov",
                    in_ms=0,
                    out_ms=500,
                    status="keep",
                    extract_kind="av",
                ),
            )

    def test_invalid_status_and_kind(self, catalog: Catalog, tmp_path: Path):
        parent = self._parent(catalog, tmp_path)
        with pytest.raises(ValueError, match="status"):
            catalog.add_cropped_file(
                parent.id,
                CroppedFileRecord(
                    path="x",
                    filename="x",
                    in_ms=0,
                    out_ms=1,
                    status="skip",
                    extract_kind="av",
                ),
            )
        with pytest.raises(ValueError, match="extract_kind"):
            catalog.add_cropped_file(
                parent.id,
                CroppedFileRecord(
                    path="x",
                    filename="x",
                    in_ms=0,
                    out_ms=1,
                    status="keep",
                    extract_kind="bogus",
                ),
            )

    def test_audio_crop_kind(self, catalog: Catalog, tmp_path: Path):
        parent = self._parent(catalog, tmp_path)
        cid = catalog.add_cropped_file(
            parent.id,
            CroppedFileRecord(
                path=str(tmp_path / "a.wav"),
                filename="a.wav",
                in_ms=0,
                out_ms=2000,
                status="keep",
                extract_kind="audio",
            ),
        )
        crop = catalog.get(cid)
        assert crop.media_kind == "audio"
        assert crop.width is None


class TestCropSelections:
    """Drafts shorter than 100ms are dropped; 100ms is kept."""

    def test_skips_ranges_under_100ms(self, catalog: Catalog, tmp_path: Path):
        f = tmp_path / "p.mp4"
        f.write_bytes(b"x")
        parent = add_source(catalog, f)
        catalog.set_crop_selections(
            parent.id,
            [
                CropSelection(0, 99, "keep", "av"),
                CropSelection(0, 100, "hero", "av"),
                CropSelection(200, 150, "keep", "audio"),  # 50ms after swap
                CropSelection(1000, 2000, "keep", "audio"),
            ],
        )
        drafts = catalog.get_crop_selections(parent.id)
        assert len(drafts) == 2
        assert drafts[0].in_ms == 0 and drafts[0].out_ms == 100
        assert drafts[1].extract_kind == "audio"

    def test_draft_on_segment_rejected(self, catalog: Catalog, tmp_path: Path):
        f = tmp_path / "p.mp4"
        f.write_bytes(b"x")
        parent = add_source(catalog, f)
        cid = catalog.add_cropped_file(
            parent.id,
            CroppedFileRecord(
                path=str(tmp_path / "c.mov"),
                filename="c.mov",
                in_ms=0,
                out_ms=1000,
                status="keep",
                extract_kind="av",
            ),
        )
        with pytest.raises(ValueError, match="source"):
            catalog.set_crop_selections(cid, [CropSelection(0, 500, "keep", "av")])

    def test_clear_drafts(self, catalog: Catalog, tmp_path: Path):
        f = tmp_path / "p.mp4"
        f.write_bytes(b"x")
        parent = add_source(catalog, f)
        catalog.set_crop_selections(parent.id, [CropSelection(0, 500, "keep", "av")])
        catalog.clear_crop_selections(parent.id)
        assert catalog.get_crop_selections(parent.id) == []

    def test_skip_parent_leaves_drafts(self, catalog: Catalog, tmp_path: Path):
        f = tmp_path / "p.mp4"
        f.write_bytes(b"x")
        parent = add_source(catalog, f)
        catalog.set_crop_selections(parent.id, [CropSelection(0, 500, "keep", "av")])
        catalog.set_status(parent.id, "skip")
        assert catalog.get(parent.id).status == "skip"
        assert len(catalog.get_crop_selections(parent.id)) == 1


class TestPeaksCache:
    def test_upsert_get_invalidate(self, catalog: Catalog):
        catalog.upsert_peaks(
            "/a.mp4", file_size=10, date_modified=1.0, bin_count=2, peaks=b"\x00\x01\x02\x03"
        )
        assert catalog.get_peaks("/a.mp4", 10, 1.0) == (2, b"\x00\x01\x02\x03")
        assert catalog.get_peaks("/a.mp4", 11, 1.0) is None  # size mismatch
        assert catalog.get_peaks("/a.mp4", 10, 2.0) is None  # mtime mismatch
        catalog.delete_peaks("/a.mp4")
        assert catalog.get_peaks("/a.mp4", 10, 1.0) is None


class TestRemapAndDelete:
    def test_remap_prefix(self, catalog: Catalog, tmp_path: Path, project_paths: ProjectPaths):
        old = tmp_path / "oldmedia"
        new = tmp_path / "newmedia"
        old.mkdir()
        f = old / "clip.mp4"
        f.write_bytes(b"x")
        item = add_source(catalog, f)
        catalog.upsert_peaks(
            str(f.resolve()),
            file_size=1,
            date_modified=1.0,
            bin_count=1,
            peaks=b"\x00\x00",
        )
        n = catalog.remap_path_prefix(str(old), str(new))
        assert n == 1
        updated = catalog.get(item.id)
        assert str(new) in updated.path.replace("/", "\\") or str(new) in updated.path
        assert catalog.count_paths_with_prefix(str(new)) == 1

    def test_remap_same_prefix_noop(self, catalog: Catalog, tmp_path: Path):
        assert catalog.remap_path_prefix(str(tmp_path), str(tmp_path)) == 0

    def test_remap_collision_refused(
        self, catalog: Catalog, tmp_path: Path
    ):
        old = tmp_path / "drive_a"
        other = tmp_path / "drive_b"
        old.mkdir()
        other.mkdir()
        a = old / "clip.mp4"
        b = other / "clip.mp4"
        a.write_bytes(b"x")
        b.write_bytes(b"y")
        add_source(catalog, a)
        add_source(catalog, b)
        with pytest.raises(ValueError, match="duplicate source paths"):
            catalog.remap_path_prefix(str(old), str(other))
        assert catalog.count_paths_with_prefix(str(old)) == 1
        assert catalog.count_paths_with_prefix(str(other)) == 1

    def test_remap_requires_both_prefixes(self, catalog: Catalog):
        with pytest.raises(ValueError, match="required"):
            catalog.remap_path_prefix("/", r"D:\media")
        with pytest.raises(ValueError, match="required"):
            catalog.remap_path_prefix(r"D:\media", "/")

    def test_delete_cascades_children_and_peaks(
        self, catalog: Catalog, tmp_path: Path
    ):
        f = tmp_path / "p.mp4"
        f.write_bytes(b"x")
        parent = add_source(catalog, f)
        crop_path = str(tmp_path / "c.mov")
        catalog.add_cropped_file(
            parent.id,
            CroppedFileRecord(
                path=crop_path,
                filename="c.mov",
                in_ms=0,
                out_ms=1000,
                status="keep",
                extract_kind="av",
            ),
        )
        catalog.upsert_peaks(
            str(f.resolve()),
            file_size=1,
            date_modified=1.0,
            bin_count=1,
            peaks=b"\x00\x00",
        )
        catalog.delete_media([parent.id])
        assert catalog.get(parent.id) is None
        assert catalog.children_of(parent.id) == []
        assert catalog.get_peaks(str(f.resolve()), 1, 1.0) is None


class TestCountsAndSegments:
    def test_counts_and_encode_filter(self, catalog: Catalog, tmp_path: Path):
        f = tmp_path / "p.mp4"
        f.write_bytes(b"x")
        parent = add_source(catalog, f)
        catalog.add_cropped_file(
            parent.id,
            CroppedFileRecord(
                path=str(tmp_path / "av.mov"),
                filename="av.mov",
                in_ms=0,
                out_ms=1000,
                status="hero",
                extract_kind="av",
            ),
        )
        catalog.add_cropped_file(
            parent.id,
            CroppedFileRecord(
                path=str(tmp_path / "au.wav"),
                filename="au.wav",
                in_ms=0,
                out_ms=2000,
                status="keep",
                extract_kind="audio",
            ),
        )
        counts = catalog.counts_by_status()
        assert counts["sources"]["skip"] == 0
        assert counts["sources"]["unreviewed"] == 1
        assert counts["processed"]["sources"] == 1
        assert counts["crops"]["hero"] == 1
        assert counts["crops"]["keep"] == 1
        av_only = catalog.segments_for_encode()
        assert len(av_only) == 1 and av_only[0].extract_kind == "av"
        both = catalog.segments_for_encode(include_audio=True)
        assert len(both) == 2

    def test_paths_for_statuses_annotates_segments(
        self, catalog: Catalog, tmp_path: Path
    ):
        f = tmp_path / "p.mp4"
        f.write_bytes(b"x")
        parent = add_source(catalog, f)
        catalog.set_status(parent.id, "hero")
        catalog.add_cropped_file(
            parent.id,
            CroppedFileRecord(
                path=str(tmp_path / "c.mov"),
                filename="c.mov",
                in_ms=100,
                out_ms=200,
                status="hero",
                extract_kind="av",
            ),
        )
        # Parent keeps its hero rating through the crop; segments get annotated.
        lines = catalog.paths_for_statuses(("hero",))
        assert any("# 100-200 hero av" in ln for ln in lines)


class TestProcessedState:
    """Processed is derived from crop children; skip stays a user-only reject."""

    def _cropped_source(self, catalog: Catalog, tmp_path: Path, name: str):
        f = tmp_path / name
        f.write_bytes(b"x")
        parent = add_source(catalog, f)
        catalog.add_cropped_file(
            parent.id,
            CroppedFileRecord(
                path=str(tmp_path / f"{name}.crop.mov"),
                filename=f"{name}.crop.mov",
                in_ms=0,
                out_ms=1000,
                status="hero",
                extract_kind="av",
            ),
        )
        return parent

    def test_hide_processed_excludes_only_cropped_sources(
        self, catalog: Catalog, tmp_path: Path
    ):
        cropped = self._cropped_source(catalog, tmp_path, "a.mp4")
        plain_file = tmp_path / "b.mp4"
        plain_file.write_bytes(b"x")
        plain = add_source(catalog, plain_file)

        ids = {i.id for i in catalog.list_media(hide_processed=True)}
        assert plain.id in ids
        assert cropped.id not in ids
        # The crop child itself is not a processed source and stays listed.
        crops = [i for i in catalog.list_media(hide_processed=True) if i.is_segment]
        assert len(crops) == 1

    def test_processed_only_lists_cropped_sources(
        self, catalog: Catalog, tmp_path: Path
    ):
        cropped = self._cropped_source(catalog, tmp_path, "a.mp4")
        plain_file = tmp_path / "b.mp4"
        plain_file.write_bytes(b"x")
        add_source(catalog, plain_file)

        items = catalog.list_media(processed_only=True)
        assert [i.id for i in items] == [cropped.id]
        assert items[0].is_processed and items[0].crop_child_count == 1

    def test_skip_filter_holds_no_processed_sources(
        self, catalog: Catalog, tmp_path: Path
    ):
        self._cropped_source(catalog, tmp_path, "a.mp4")
        reject_file = tmp_path / "b.mp4"
        reject_file.write_bytes(b"x")
        reject = add_source(catalog, reject_file)
        catalog.set_status(reject.id, "skip")

        skipped = catalog.list_media(statuses=["skip"], hide_processed=True)
        assert [i.id for i in skipped] == [reject.id]

    def test_hide_skip_and_hide_processed_are_independent(
        self, catalog: Catalog, tmp_path: Path
    ):
        cropped = self._cropped_source(catalog, tmp_path, "a.mp4")
        catalog.set_status(cropped.id, "keep")
        reject_file = tmp_path / "b.mp4"
        reject_file.write_bytes(b"x")
        reject = add_source(catalog, reject_file)
        catalog.set_status(reject.id, "skip")

        funnel = {
            i.id
            for i in catalog.list_media(hide_skip=True, hide_processed=True)
            if i.is_source
        }
        assert funnel == set()
        assert cropped.id in {
            i.id for i in catalog.list_media(hide_skip=True) if i.is_source
        }
        assert reject.id in {
            i.id for i in catalog.list_media(hide_processed=True) if i.is_source
        }

    def test_hide_skip_keeps_ignored_sources_with_drafts(
        self, catalog: Catalog, tmp_path: Path
    ):
        plain = tmp_path / "plain.mp4"
        plain.write_bytes(b"x")
        plain_item = add_source(catalog, plain)
        catalog.set_status(plain_item.id, "skip")

        with_draft = tmp_path / "draft.mp4"
        with_draft.write_bytes(b"x")
        draft_item = add_source(catalog, with_draft)
        catalog.set_crop_selections(
            draft_item.id,
            [
                CropSelection(0, 1000, "keep", "av"),
                CropSelection(2000, 3000, "hero", "av"),
            ],
        )
        catalog.set_status(draft_item.id, "skip")

        visible = {i.id: i for i in catalog.list_media(hide_skip=True)}
        assert plain_item.id not in visible
        assert draft_item.id in visible
        kept = visible[draft_item.id]
        assert kept.draft_keep and kept.draft_hero and kept.has_draft_crops

    def test_draft_accents_clear_when_selections_cleared(
        self, catalog: Catalog, tmp_path: Path
    ):
        f = tmp_path / "clip.mp4"
        f.write_bytes(b"x")
        item = add_source(catalog, f)
        catalog.set_crop_selections(item.id, [CropSelection(0, 500, "keep", "av")])
        loaded = catalog.get(item.id)
        assert loaded is not None and loaded.draft_keep and not loaded.draft_hero
        catalog.clear_crop_selections(item.id)
        cleared = catalog.get(item.id)
        assert cleared is not None
        assert not cleared.has_draft_crops
        assert catalog.list_media(hide_skip=True)  # still visible while unreviewed
        catalog.set_status(item.id, "skip")
        assert item.id not in {i.id for i in catalog.list_media(hide_skip=True)}


class TestMediaItemProperties:
    def test_display_name_and_materialized(self):
        from tests.helpers import make_item

        src = make_item()
        assert src.is_source and not src.is_segment
        assert src.display_name == "clip.mp4"

        seg = make_item(
            role="cropped",
            parent_id=1,
            in_ms=1000,
            out_ms=5000,
            extract_kind="av",
            path=r"C:\crop\out.mov",
            filename="out.mov",
        )
        assert seg.is_segment
        assert "video" in seg.display_name
        assert seg.is_cropped_file(src)
        assert seg.segment_duration_sec == 4.0

        audio_seg = make_item(
            role="cropped",
            parent_id=1,
            in_ms=0,
            out_ms=1000,
            extract_kind="audio",
            filename="a.wav",
        )
        assert "audio" in audio_seg.display_name


class TestConcurrentCatalog:
    """Two Catalogs on one path (UI + worker style) under WAL."""

    def test_second_connection_sees_committed_writes(self, tmp_path: Path):
        ensure_project_layout(tmp_path)
        db_path = tmp_path / "triage.db"
        writer = Catalog(db_path)
        reader = Catalog(db_path)
        try:
            item = add_source(writer, tmp_path / "media" / "a.mp4")
            # New read transaction on reader should see the commit.
            got = reader.get(item.id)
            assert got is not None
            assert got.filename == "a.mp4"
            listed = reader.list_media()
            assert any(m.id == item.id for m in listed)
        finally:
            reader.close()
            writer.close()

    def test_writer_busy_reader_still_reads(self, tmp_path: Path):
        ensure_project_layout(tmp_path)
        db_path = tmp_path / "triage.db"
        setup = Catalog(db_path)
        existing = add_source(setup, tmp_path / "media" / "seed.mp4")
        setup.close()

        writer = Catalog(db_path)
        reader = Catalog(db_path)
        try:
            writer._conn.execute("BEGIN IMMEDIATE")
            writer._conn.execute(
                "UPDATE media SET notes = ? WHERE id = ?",
                ("held", existing.id),
            )
            # Uncommitted write; reader should still see prior committed row.
            got = reader.get(existing.id)
            assert got is not None
            assert got.notes == ""
            writer._conn.commit()
            got2 = reader.get(existing.id)
            assert got2 is not None
            assert got2.notes == "held"
        finally:
            try:
                writer._conn.rollback()
            except sqlite3.Error:
                pass
            reader.close()
            writer.close()

    def test_close_reopen_sees_worker_style_writes(self, tmp_path: Path):
        """UI Catalog close + reopen (MainWindow._reopen_ui_catalog pattern)."""
        ensure_project_layout(tmp_path)
        db_path = tmp_path / "triage.db"
        ui = Catalog(db_path)
        try:
            seed = add_source(ui, tmp_path / "media" / "seed.mp4")
            assert ui.get(seed.id) is not None

            worker = Catalog(db_path)
            try:
                worker.set_status(seed.id, "hero")
                worker.set_notes(seed.id, "from-worker")
            finally:
                worker.close()

            ui.close()
            ui = Catalog(db_path)
            got = ui.get(seed.id)
            assert got is not None
            assert got.status == "hero"
            assert got.notes == "from-worker"
        finally:
            ui.close()


class TestResolveReceipts:
    def test_receipt_upsert_and_hidden_from_list(
        self, catalog: Catalog, project_root: Path
    ):
        parent = add_source(catalog, project_root / "media" / "cam.mp4")
        crop_path = project_root / "export" / "cropped" / "cam_crop.mov"
        crop_path.parent.mkdir(parents=True, exist_ok=True)
        crop_path.write_bytes(b"crop")
        cid = catalog.add_cropped_file(
            parent.id,
            CroppedFileRecord(
                path=str(crop_path),
                filename=crop_path.name,
                in_ms=0,
                out_ms=5_000,
                status="hero",
                extract_kind="av",
                file_size=4,
            ),
        )
        dest1 = project_root / "export" / "dnxhr" / "hero" / "cam_crop.mov"
        dest1.parent.mkdir(parents=True, exist_ok=True)
        dest1.write_bytes(b"dnx1")
        rid1 = catalog.add_resolve_receipt(cid, dest1, status="hero")
        receipts = catalog.resolve_receipts_for(cid)
        assert len(receipts) == 1
        assert receipts[0].id == rid1
        assert receipts[0].media_kind == "attachment"
        assert receipts[0].role == "proxy"
        assert not receipts[0].is_segment

        listed = catalog.list_media()
        assert all(i.media_kind != "attachment" for i in listed)
        assert cid in {i.id for i in listed}

        only_att = catalog.list_media(media_kinds=["attachment"])
        assert {i.id for i in only_att} == {rid1}

        dest2 = project_root / "export" / "dnxhr" / "hero" / "cam_crop_v2.mov"
        dest2.write_bytes(b"dnx2")
        catalog.add_resolve_receipt(cid, dest2, status="hero")
        receipts2 = catalog.resolve_receipts_for(cid)
        assert len(receipts2) == 1
        assert receipts2[0].path.lower().endswith("cam_crop_v2.mov")
        assert catalog.list_media(media_kinds=["attachment"])[0].id == receipts2[0].id

    def test_children_of_excludes_receipts(
        self, catalog: Catalog, project_root: Path
    ):
        parent = add_source(catalog, project_root / "media" / "cam2.mp4")
        crop_path = project_root / "export" / "cropped" / "cam2_crop.mov"
        crop_path.parent.mkdir(parents=True, exist_ok=True)
        crop_path.write_bytes(b"c")
        cid = catalog.add_cropped_file(
            parent.id,
            CroppedFileRecord(
                path=str(crop_path),
                filename=crop_path.name,
                in_ms=0,
                out_ms=1_000,
                status="keep",
                extract_kind="av",
                file_size=1,
            ),
        )
        dest = project_root / "export" / "out.mov"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"r")
        catalog.add_resolve_receipt(cid, dest, status="keep")
        kids = catalog.children_of(parent.id)
        assert [k.id for k in kids] == [cid]
        assert catalog.children_of(cid) == []


class TestFunnelCounts:
    def test_crop_selections_total(self, catalog: Catalog, tmp_path: Path):
        assert catalog.crop_selections_total() == 0
        a = add_source(catalog, tmp_path / "a.mp4")
        b = add_source(catalog, tmp_path / "b.mp4")
        catalog.set_crop_selections(
            a.id,
            [
                CropSelection(0, 1000, "keep", "av"),
                CropSelection(2000, 4000, "hero", "av"),
            ],
        )
        catalog.set_crop_selections(b.id, [CropSelection(500, 1500, "keep", "audio")])
        assert catalog.crop_selections_total() == 3
        counts = catalog.counts_by_status()
        assert counts["crop_selections_total"] == 3

    def test_crops_without_receipts(self, catalog: Catalog, project_root: Path):
        assert catalog.crops_without_receipts() == []
        assert catalog.crops_without_receipts_count() == 0
        parent = add_source(catalog, project_root / "media" / "cam.mp4")
        crop_path = project_root / "export" / "cropped" / "cam_crop.mov"
        crop_path.parent.mkdir(parents=True, exist_ok=True)
        crop_path.write_bytes(b"crop")
        cid = catalog.add_cropped_file(
            parent.id,
            CroppedFileRecord(
                path=str(crop_path),
                filename=crop_path.name,
                in_ms=0,
                out_ms=5_000,
                status="hero",
                extract_kind="av",
                file_size=4,
            ),
        )
        unsent = catalog.crops_without_receipts()
        assert [c.id for c in unsent] == [cid]
        assert catalog.crops_without_receipts_count() == 1
        assert not catalog.has_receipt(cid)
        dest = project_root / "export" / "hero" / "cam_crop.mov"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"dnx")
        catalog.add_resolve_receipt(cid, dest, status="hero")
        assert catalog.crops_without_receipts() == []
        assert catalog.crops_without_receipts_count() == 0
        assert catalog.has_receipt(cid)
        assert catalog.has_receipt(cid, dest)
        assert not catalog.has_receipt(cid, dest.with_name("other.mov"))
        counts = catalog.counts_by_status()
        assert counts["crops_without_receipts"] == 0
        crop = catalog.get(cid)
        assert crop is not None
        assert crop.has_receipt

    def test_list_all_crop_selections(self, catalog: Catalog, tmp_path: Path):
        assert catalog.list_all_crop_selections() == {}
        early = add_source(
            catalog, tmp_path / "early.mp4", date_created=1_000.0, date_modified=1_000.0
        )
        late = add_source(
            catalog, tmp_path / "late.mp4", date_created=2_000.0, date_modified=2_000.0
        )
        catalog.set_crop_selections(
            late.id,
            [CropSelection(0, 1000, "keep", "av")],
        )
        catalog.set_crop_selections(
            early.id,
            [
                CropSelection(100, 1100, "hero", "av"),
                CropSelection(2000, 3000, "keep", "audio"),
            ],
        )
        grouped = catalog.list_all_crop_selections()
        assert list(grouped.keys()) == [early.id, late.id]
        assert [(d.in_ms, d.extract_kind) for d in grouped[early.id]] == [
            (100, "av"),
            (2000, "audio"),
        ]
        assert len(grouped[late.id]) == 1

    def test_funnel_unreviewed_count(self, catalog: Catalog, tmp_path: Path):
        plain = add_source(catalog, tmp_path / "plain.mp4")
        assert catalog.funnel_unreviewed_count() == 1
        catalog.set_status(plain.id, "hero")
        assert catalog.funnel_unreviewed_count() == 0
        cropped = add_source(catalog, tmp_path / "cropped.mp4")
        catalog.add_cropped_file(
            cropped.id,
            CroppedFileRecord(
                path=str(tmp_path / "c.mov"),
                filename="c.mov",
                in_ms=0,
                out_ms=1000,
                status="hero",
                extract_kind="av",
            ),
        )
        assert catalog.funnel_unreviewed_count() == 0
        assert catalog.get(cropped.id).status == "unreviewed"


class TestListMediaOrdering:
    def test_order_by_name(self, catalog: Catalog, tmp_path: Path):
        zebra = add_source(catalog, tmp_path / "zebra.mp4")
        alpha = add_source(catalog, tmp_path / "alpha.mp4")
        assert [i.id for i in catalog.list_media(order_by="name_asc")] == [
            alpha.id,
            zebra.id,
        ]
        assert [i.id for i in catalog.list_media(order_by="name_desc")] == [
            zebra.id,
            alpha.id,
        ]

    def test_order_by_date(self, catalog: Catalog, tmp_path: Path):
        early = add_source(
            catalog, tmp_path / "early.mp4", date_created=1_000.0, date_modified=1_000.0
        )
        late = add_source(
            catalog, tmp_path / "late.mp4", date_created=2_000.0, date_modified=2_000.0
        )
        assert [i.id for i in catalog.list_media(order_by="date_asc")] == [
            early.id,
            late.id,
        ]
        assert [i.id for i in catalog.list_media(order_by="date_desc")] == [
            late.id,
            early.id,
        ]

    def test_order_by_date_prefers_modified(self, catalog: Catalog, tmp_path: Path):
        # Creation timestamps inverted vs shoot (mtime) — sort must follow mtime.
        early = add_source(
            catalog,
            tmp_path / "early.mp4",
            date_created=9_000.0,
            date_modified=1_000.0,
        )
        late = add_source(
            catalog,
            tmp_path / "late.mp4",
            date_created=8_000.0,
            date_modified=2_000.0,
        )
        assert [i.id for i in catalog.list_media(order_by="date_asc")] == [
            early.id,
            late.id,
        ]
        assert [i.id for i in catalog.list_media(order_by="date_desc")] == [
            late.id,
            early.id,
        ]

    def test_order_by_duration(self, catalog: Catalog, tmp_path: Path):
        short = add_source(catalog, tmp_path / "short.mp4", duration_sec=10.0)
        long = add_source(catalog, tmp_path / "long.mp4", duration_sec=120.0)
        assert [i.id for i in catalog.list_media(order_by="duration_asc")] == [
            short.id,
            long.id,
        ]
        assert [i.id for i in catalog.list_media(order_by="duration_desc")] == [
            long.id,
            short.id,
        ]

    def test_order_by_status(self, catalog: Catalog, tmp_path: Path):
        plain = add_source(catalog, tmp_path / "plain.mp4")
        hero = add_source(catalog, tmp_path / "hero.mp4")
        skip = add_source(catalog, tmp_path / "skip.mp4")
        catalog.set_status(hero.id, "hero")
        catalog.set_status(skip.id, "skip")
        ids = [i.id for i in catalog.list_media(order_by="status_asc")]
        assert ids.index(plain.id) < ids.index(hero.id) < ids.index(skip.id)
        ids_desc = [i.id for i in catalog.list_media(order_by="status_desc")]
        assert ids_desc.index(skip.id) < ids_desc.index(hero.id)

    def test_unknown_order_falls_back_to_default(self, catalog: Catalog, tmp_path: Path):
        early = add_source(
            catalog, tmp_path / "early.mp4", date_created=1_000.0, date_modified=1_000.0
        )
        late = add_source(
            catalog, tmp_path / "late.mp4", date_created=2_000.0, date_modified=2_000.0
        )
        assert [i.id for i in catalog.list_media(order_by="not_a_real_key")] == [
            early.id,
            late.id,
        ]
