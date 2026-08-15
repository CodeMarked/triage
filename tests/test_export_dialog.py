"""Export selects sheet: visible copy, no hover, facts are estimate-only."""

from __future__ import annotations

from pathlib import Path

import pytest

from triage.collapsible import HintChevron
from triage.dialogs import (
    ExportFilesContext,
    ExportFilesDialog,
    export_folder_to_open,
    load_open_export_folder_when_done,
    load_write_resolve_csv,
    open_local_folder,
    save_open_export_folder_when_done,
    save_write_resolve_csv,
)
from tests.helpers import make_item


@pytest.fixture
def qapp():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _empty_ctx() -> ExportFilesContext:
    return ExportFilesContext(
        selection_jobs=[],
        projected=[],
        encode_new=[],
        encode_all=[],
        parents={},
    )


@pytest.fixture
def isolated_settings(tmp_path: Path, monkeypatch):
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QSettings

    ini = tmp_path / "export.ini"

    def _settings():
        return QSettings(str(ini), QSettings.IniFormat)

    monkeypatch.setattr("triage.dialogs._settings", _settings)
    return ini


class TestHintChevron:
    def test_starts_collapsed(self, qapp):
        hint = HintChevron("About selects", "Starts at the previous keyframe.")
        assert not hint.is_expanded()
        assert hint._body.isHidden()
        hint._toggle.click()
        assert hint.is_expanded()
        assert not hint._body.isHidden()


class TestExportFilesDialog:
    def test_no_tooltips_and_selects_facts_visible(
        self, qapp, catalog, isolated_settings
    ):
        dlg = ExportFilesDialog("selects", catalog, _empty_ctx())
        assert not dlg.facts_box.isHidden()
        assert "crops" in dlg.facts_label.text().lower()
        titles = [h._toggle.text() for h in dlg.findChildren(HintChevron)]
        assert "About selects" in titles
        assert "About the CSV" in titles
        csv_hints = [
            h for h in dlg.findChildren(HintChevron) if h._toggle.text() == "About the CSV"
        ]
        assert csv_hints and "camera TC" in csv_hints[0]._body.text()
        assert "What this encodes" not in titles
        assert dlg.save_defaults_check.text() == "Remember folders"
        assert dlg.open_folder_check.text() == "Open in File Explorer when done"
        assert dlg.open_folder_check.isChecked()
        assert "Write selects" in dlg.radio_selects.text()
        assert dlg.write_csv_check.text() == "Write Resolve metadata CSV"
        assert dlg.write_csv_check.isChecked()

    def test_open_folder_check_remembers_off(self, qapp, catalog, isolated_settings):
        save_open_export_folder_when_done(False)
        dlg = ExportFilesDialog("selects", catalog, _empty_ctx())
        assert not dlg.open_folder_check.isChecked()

    def test_accept_persists_open_folder_off(self, qapp, catalog, isolated_settings):
        dlg = ExportFilesDialog("selects", catalog, _empty_ctx())
        assert dlg.open_folder_check.isChecked()
        dlg.open_folder_check.setChecked(False)
        dlg._accept()
        assert dlg.open_folder_when_done is False
        assert load_open_export_folder_when_done() is False

    def test_write_csv_check_remembers_off(self, qapp, catalog, isolated_settings):
        save_write_resolve_csv(False)
        dlg = ExportFilesDialog("encode", catalog, _empty_ctx())
        assert not dlg.write_csv_check.isChecked()

    def test_accept_persists_write_csv_off(self, qapp, catalog, isolated_settings):
        dlg = ExportFilesDialog("encode", catalog, _empty_ctx())
        assert dlg.write_csv_check.isChecked()
        dlg.write_csv_check.setChecked(False)
        dlg._accept()
        assert dlg.write_resolve_csv is False
        assert load_write_resolve_csv() is False


class TestExportFolderToOpen:
    def test_selects_and_both_prefer_selects(self, tmp_path: Path):
        selects = tmp_path / "selects"
        encode = tmp_path / "dnxhr"
        assert export_folder_to_open("selects", selects, encode) == selects
        assert export_folder_to_open("selects_encode", selects, encode) == selects

    def test_encode_uses_encode_dir(self, tmp_path: Path):
        selects = tmp_path / "selects"
        encode = tmp_path / "dnxhr"
        assert export_folder_to_open("encode", selects, encode) == encode

    def test_missing_dir_is_none(self):
        assert export_folder_to_open("selects", None, None) is None


class TestOpenLocalFolder:
    def test_missing_returns_false(self, tmp_path: Path):
        assert open_local_folder(tmp_path / "nope") is False

    def test_opens_existing_dir(self, tmp_path: Path, monkeypatch):
        opened: list[str] = []

        def fake_open(url):
            opened.append(url.toLocalFile())
            return True

        monkeypatch.setattr(
            "triage.dialogs.QDesktopServices.openUrl", fake_open
        )
        assert open_local_folder(tmp_path) is True
        assert opened
        assert Path(opened[0]) == tmp_path.resolve()

    def test_encode_facts_are_estimate_without_paths(self, qapp, catalog):
        item = make_item(status="hero", role="cropped", parent_id=1)
        ctx = ExportFilesContext(
            selection_jobs=[],
            projected=[],
            encode_new=[item],
            encode_all=[item],
            parents={1: make_item()},
        )
        dlg = ExportFilesDialog("encode", catalog, ctx)
        assert not dlg.facts_box.isHidden()
        text = dlg.facts_label.text()
        assert "encode" in text.lower()
        assert "free" in text
        paths = catalog.get_paths()
        assert paths is not None
        assert str(paths.encode) not in text
        assert str(paths.selects) not in text
        assert "keyframe" not in text.lower()
        assert "receipt" not in text.lower()
        assert "Not encoded yet" in dlg.scope_combo.itemText(0)
