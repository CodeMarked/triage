"""Home screen path helpers and dialog construction."""

from __future__ import annotations

from pathlib import Path

import pytest

from triage.db import ensure_project_layout
from triage.dialogs import (
    HomeRecentEntry,
    add_recent_catalog_path,
    catalog_missing_kind,
    catalog_path_from_user_choice,
    get_last_catalog_path_raw,
    get_recent_catalog_paths,
    get_recent_catalog_paths_raw,
    home_recent_entries,
    known_catalog_paths,
    plan_create_catalog,
    project_display_name,
    project_folder_path,
    project_location_label,
    recent_catalog_label,
    recent_catalog_missing_hint,
    remove_recent_catalog_path,
    resolve_startup,
    set_last_catalog_path,
)


class TestProjectDisplay:
    def test_triage_db_uses_folder_name(self, tmp_path: Path):
        db = tmp_path / "MyDoc" / "triage.db"
        assert project_folder_path(db) == tmp_path / "MyDoc"
        assert project_display_name(db) == "MyDoc"

    def test_other_db_uses_stem(self, tmp_path: Path):
        assert project_display_name(tmp_path / "backup.db") == "backup"

    def test_location_is_parent_slash_project(self, tmp_path: Path):
        db = tmp_path / "Documents" / "MyDoc" / "triage.db"
        assert project_location_label(db) == "Documents/MyDoc"


class TestCatalogPathFromChoice:
    def test_db_file(self, tmp_path: Path):
        db = ensure_project_layout(tmp_path / "proj")
        assert catalog_path_from_user_choice(db) == db

    def test_project_folder(self, tmp_path: Path):
        db = ensure_project_layout(tmp_path / "proj")
        assert catalog_path_from_user_choice(tmp_path / "proj") == db

    def test_walk_up_from_export(self, tmp_path: Path):
        db = ensure_project_layout(tmp_path / "proj")
        export = tmp_path / "proj" / "export"
        assert catalog_path_from_user_choice(export) == db

    def test_walk_up_disabled(self, tmp_path: Path):
        ensure_project_layout(tmp_path / "proj")
        export = tmp_path / "proj" / "export"
        assert catalog_path_from_user_choice(export, walk_up=False) is None

    def test_missing_folder(self, tmp_path: Path):
        empty = tmp_path / "empty"
        empty.mkdir()
        assert catalog_path_from_user_choice(empty) is None

    def test_non_db_file_rejected(self, tmp_path: Path):
        other = tmp_path / "notes.txt"
        other.write_text("x", encoding="utf-8")
        assert catalog_path_from_user_choice(other) is None


class TestHomeRecentEntries:
    def test_last_first_then_other_recents(self, monkeypatch, tmp_path: Path):
        last = tmp_path / "Last" / "triage.db"
        other = tmp_path / "Other" / "triage.db"
        monkeypatch.setattr(
            "triage.dialogs.get_last_catalog_path_raw", lambda: last
        )
        monkeypatch.setattr(
            "triage.dialogs.get_recent_catalog_paths_raw",
            lambda: [last, other],
        )
        monkeypatch.setattr("triage.dialogs.path_is_file_quick", lambda p, **k: True)
        entries = home_recent_entries()
        assert entries == [
            HomeRecentEntry(path=last, missing=False, drive_offline=False),
            HomeRecentEntry(path=other, missing=False, drive_offline=False),
        ]

    def test_missing_last_is_flagged(self, monkeypatch, tmp_path: Path):
        last = tmp_path / "Offline" / "triage.db"
        monkeypatch.setattr(
            "triage.dialogs.get_last_catalog_path_raw", lambda: last
        )
        monkeypatch.setattr(
            "triage.dialogs.get_recent_catalog_paths_raw", lambda: []
        )
        monkeypatch.setattr("triage.dialogs.path_is_file_quick", lambda p, **k: False)
        monkeypatch.setattr(
            "triage.dialogs.path_volume_reachable_quick", lambda p, **k: False
        )
        entries = home_recent_entries()
        assert entries == [
            HomeRecentEntry(path=last, missing=True, drive_offline=True)
        ]

    def test_missing_recent_stays_listed(self, monkeypatch, tmp_path: Path):
        gone = tmp_path / "Gone" / "triage.db"
        monkeypatch.setattr(
            "triage.dialogs.get_last_catalog_path_raw", lambda: None
        )
        monkeypatch.setattr(
            "triage.dialogs.get_recent_catalog_paths_raw", lambda: [gone]
        )
        monkeypatch.setattr("triage.dialogs.path_is_file_quick", lambda p, **k: False)
        monkeypatch.setattr(
            "triage.dialogs.path_volume_reachable_quick", lambda p, **k: True
        )
        entries = home_recent_entries()
        assert entries == [
            HomeRecentEntry(path=gone, missing=True, drive_offline=False)
        ]

    def test_empty_when_no_history(self, monkeypatch):
        monkeypatch.setattr(
            "triage.dialogs.get_last_catalog_path_raw", lambda: None
        )
        monkeypatch.setattr(
            "triage.dialogs.get_recent_catalog_paths_raw", lambda: []
        )
        assert home_recent_entries() == []


class TestRecentCatalogLabel:
    def test_online_is_name_only(self, tmp_path: Path):
        db = tmp_path / "MyDoc" / "triage.db"
        assert recent_catalog_label(db, missing=False) == "MyDoc"

    def test_deleted_and_offline_tags(self, tmp_path: Path):
        db = tmp_path / "MyDoc" / "triage.db"
        assert recent_catalog_label(db, missing=True) == "MyDoc  ·  not on disk"
        assert (
            recent_catalog_label(db, missing=True, drive_offline=True)
            == "MyDoc  ·  drive offline"
        )

    def test_hints(self):
        assert "reconnect" in recent_catalog_missing_hint(drive_offline=True).lower()
        assert "disk" in recent_catalog_missing_hint(drive_offline=False).lower()

    def test_missing_kind_deleted_file(self, tmp_path: Path):
        gone = tmp_path / "Gone" / "triage.db"
        assert catalog_missing_kind(gone, use_cache=False) == "not_on_disk"


@pytest.fixture
def isolated_settings(tmp_path: Path, monkeypatch):
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QSettings

    ini = tmp_path / "recents.ini"

    def _settings():
        return QSettings(str(ini), QSettings.IniFormat)

    monkeypatch.setattr("triage.dialogs._settings", _settings)
    return ini


class TestCreateCatalogPlan:
    def test_new_when_nothing_there(self, tmp_path: Path):
        plan = plan_create_catalog(tmp_path, "MyDoc", known=[])
        assert plan.kind == "new"
        assert plan.db_path == tmp_path / "MyDoc" / "triage.db"
        assert plan.leftovers == ()

    def test_open_existing_db(self, tmp_path: Path):
        db = ensure_project_layout(tmp_path / "MyDoc")
        plan = plan_create_catalog(tmp_path, "MyDoc", known=[])
        assert plan.kind == "open_existing"
        assert plan.db_path == db

    def test_missing_recent_same_path(self, tmp_path: Path):
        db = tmp_path / "MyDoc" / "triage.db"
        plan = plan_create_catalog(tmp_path, "MyDoc", known=[db])
        assert plan.kind == "recreate_missing_recent"
        assert plan.db_path == db

    def test_same_name_different_folder_is_new(self, tmp_path: Path):
        other = tmp_path / "Other" / "MyDoc" / "triage.db"
        plan = plan_create_catalog(tmp_path / "Docs", "MyDoc", known=[other])
        assert plan.kind == "new"

    def test_folder_exists_without_db(self, tmp_path: Path):
        root = tmp_path / "MyDoc"
        root.mkdir()
        (root / "export").mkdir()
        plan = plan_create_catalog(tmp_path, "MyDoc", known=[])
        assert plan.kind == "folder_exists"
        assert "export" in plan.leftovers

    def test_missing_recent_wins_over_leftover_folder(self, tmp_path: Path):
        root = tmp_path / "MyDoc"
        root.mkdir()
        (root / "media").mkdir()
        db = root / "triage.db"
        plan = plan_create_catalog(tmp_path, "MyDoc", known=[db])
        assert plan.kind == "recreate_missing_recent"
        assert "media" in plan.leftovers

    def test_not_a_folder(self, tmp_path: Path):
        blocked = tmp_path / "MyDoc"
        blocked.write_text("x", encoding="utf-8")
        plan = plan_create_catalog(tmp_path, "MyDoc", known=[])
        assert plan.kind == "not_a_folder"

    def test_known_catalog_paths_includes_last_and_recents(
        self, isolated_settings, tmp_path: Path
    ):
        last = tmp_path / "Last" / "triage.db"
        other = tmp_path / "Other" / "triage.db"
        add_recent_catalog_path(other)
        set_last_catalog_path(last)
        known = known_catalog_paths()
        assert known[0] == last
        assert other in known


class TestRecentCatalogPersistence:
    def test_add_keeps_offline_recents(self, isolated_settings, tmp_path: Path):
        live = tmp_path / "Live" / "triage.db"
        live.parent.mkdir()
        live.write_bytes(b"x")
        gone = tmp_path / "Gone" / "triage.db"
        add_recent_catalog_path(gone)
        add_recent_catalog_path(live)
        raw = get_recent_catalog_paths_raw()
        assert raw[0] == live
        assert gone in raw
        assert gone not in get_recent_catalog_paths()

    def test_remove_forgets_and_clears_last(self, isolated_settings, tmp_path: Path):
        gone = tmp_path / "Gone" / "triage.db"
        other = tmp_path / "Other" / "triage.db"
        add_recent_catalog_path(other)
        add_recent_catalog_path(gone)
        set_last_catalog_path(gone)
        remove_recent_catalog_path(gone)
        assert gone not in get_recent_catalog_paths_raw()
        assert other in get_recent_catalog_paths_raw()
        assert get_last_catalog_path_raw() is None


class TestResolveStartupFolder:
    def test_cli_project_folder(self, tmp_path: Path):
        root = tmp_path / "proj"
        db = ensure_project_layout(root)
        result = resolve_startup(["triage", str(root)])
        assert result is not None
        assert result.path == db
        assert result.created_new is False


class TestStartupDialog:
    @pytest.fixture
    def qapp(self):
        pytest.importorskip("PySide6")
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        if app is None:
            app = QApplication([])
        return app

    def test_first_run_defaults_to_new_catalog(self, qapp, monkeypatch):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QLabel, QListWidget, QPushButton

        from triage.dialogs import StartupDialog

        monkeypatch.setattr("triage.dialogs.home_recent_entries", lambda: [])
        dlg = StartupDialog()
        new_btn = dlg.findChild(QPushButton, "homeNew")
        open_btn = dlg.findChild(QPushButton, "homeOpen")
        recents = dlg.findChild(QListWidget, "homeRecents")
        blurb = dlg.findChild(QLabel, "homeBlurb")
        assert new_btn is not None and new_btn.isDefault()
        assert new_btn.text() == "New catalog"
        assert open_btn is not None
        assert open_btn.text() == "Open catalog…"
        assert blurb is not None
        assert "catalog" in blurb.text().lower()
        assert recents is not None
        assert recents.count() == 1
        assert recents.item(0).text() == "None yet"
        assert not (recents.item(0).flags() & Qt.ItemIsEnabled)

    def test_recents_select_last_and_not_default_new(
        self, qapp, monkeypatch, tmp_path: Path
    ):
        from PySide6.QtWidgets import QLabel, QListWidget, QPushButton

        from triage.dialogs import StartupDialog

        db = tmp_path / "MyDoc" / "triage.db"
        monkeypatch.setattr(
            "triage.dialogs.home_recent_entries",
            lambda: [HomeRecentEntry(path=db, missing=False)],
        )
        dlg = StartupDialog()
        new_btn = dlg.findChild(QPushButton, "homeNew")
        recents = dlg.findChild(QListWidget, "homeRecents")
        loc = dlg.findChild(QLabel, "homeLoc")
        assert new_btn is not None and not new_btn.isDefault()
        assert recents is not None
        assert recents.currentItem() is not None
        assert recents.itemWidget(recents.currentItem())._label.text() == "MyDoc"
        assert loc is not None
        assert loc.text() == project_location_label(db)

    def test_missing_recent_is_tagged_not_green(
        self, qapp, monkeypatch, tmp_path: Path
    ):
        from PySide6.QtWidgets import QLabel, QListWidget

        from triage.dialogs import StartupDialog

        db = tmp_path / "MyDoc" / "triage.db"
        monkeypatch.setattr(
            "triage.dialogs.home_recent_entries",
            lambda: [
                HomeRecentEntry(path=db, missing=True, drive_offline=False)
            ],
        )
        dlg = StartupDialog()
        recents = dlg.findChild(QListWidget, "homeRecents")
        loc = dlg.findChild(QLabel, "homeLoc")
        assert recents is not None
        item = recents.currentItem()
        assert item is not None
        assert recents.itemWidget(item)._label.text() == "MyDoc  ·  not on disk"
        assert recents.property("missingSelected") == "true"
        assert loc is not None
        assert "disk" in loc.text().lower()

    def test_forget_recent_empties_list(
        self, qapp, monkeypatch, tmp_path: Path
    ):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QListWidget, QPushButton

        from triage.dialogs import StartupDialog

        db = tmp_path / "MyDoc" / "triage.db"
        monkeypatch.setattr(
            "triage.dialogs.home_recent_entries",
            lambda: [HomeRecentEntry(path=db, missing=True)],
        )
        monkeypatch.setattr(
            "triage.dialogs.remove_recent_catalog_path", lambda path: None
        )
        dlg = StartupDialog()
        recents = dlg.findChild(QListWidget, "homeRecents")
        new_btn = dlg.findChild(QPushButton, "homeNew")
        assert recents is not None
        item = recents.currentItem()
        assert item is not None
        dlg._forget_recent_item(item)
        assert recents.count() == 1
        assert recents.item(0).text() == "None yet"
        assert not (recents.item(0).flags() & Qt.ItemIsEnabled)
        assert new_btn is not None and new_btn.isDefault()

    def test_forget_button_armed_on_selected_only(
        self, qapp, monkeypatch, tmp_path: Path
    ):
        from PySide6.QtWidgets import QListWidget

        from triage.dialogs import StartupDialog

        db = tmp_path / "MyDoc" / "triage.db"
        other = tmp_path / "Other" / "triage.db"
        monkeypatch.setattr(
            "triage.dialogs.home_recent_entries",
            lambda: [
                HomeRecentEntry(path=db, missing=False),
                HomeRecentEntry(path=other, missing=False),
            ],
        )
        dlg = StartupDialog()
        recents = dlg.findChild(QListWidget, "homeRecents")
        assert recents is not None
        row0 = recents.itemWidget(recents.item(0))
        row1 = recents.itemWidget(recents.item(1))
        assert row0 is not None and row1 is not None
        assert row0._forget.isEnabled()
        assert not row1._forget.isEnabled()
        assert "files stay" in row0._forget.toolTip().lower()

    def test_forget_button_does_not_delete_catalog_files(
        self, qapp, isolated_settings, monkeypatch, tmp_path: Path
    ):
        from PySide6.QtWidgets import QListWidget

        from triage.dialogs import StartupDialog

        db = ensure_project_layout(tmp_path / "MyDoc")
        add_recent_catalog_path(db)
        monkeypatch.setattr(
            "triage.dialogs.home_recent_entries",
            lambda: [HomeRecentEntry(path=db, missing=False)],
        )
        dlg = StartupDialog()
        recents = dlg.findChild(QListWidget, "homeRecents")
        assert recents is not None
        row = recents.itemWidget(recents.currentItem())
        assert row is not None
        row._forget.click()
        assert db.is_file()
        assert (tmp_path / "MyDoc" / "export").is_dir()
        assert (tmp_path / "MyDoc" / "media").is_dir()
        assert db not in get_recent_catalog_paths_raw()
        assert recents.item(0).text() == "None yet"
