"""Per-catalog session persistence (QSettings)."""

from __future__ import annotations

from pathlib import Path

pytest = __import__("pytest")
pytest.importorskip("PySide6")

from PySide6.QtCore import QSettings

from triage.dialogs import (
    _SETTINGS_APP,
    _SETTINGS_ORG,
    _catalog_session_group,
    load_catalog_session,
    save_catalog_session,
)


def test_catalog_session_roundtrip(tmp_path: Path):
    catalog_path = tmp_path / "proj" / "triage.db"
    catalog_path.parent.mkdir(parents=True)
    catalog_path.write_bytes(b"x")

    save_catalog_session(
        catalog_path,
        filter_mode="hero",
        kind_mode="video",
        hide_skip=False,
        hide_processed=True,
        search="interview",
        clip_id=42,
        order="name_desc",
    )
    session = load_catalog_session(catalog_path)
    assert session["filter"] == "hero"
    assert session["kind"] == "video"
    assert session["hide_skip"] is False
    assert session["hide_processed"] is True
    assert session["search"] == "interview"
    assert session["clip_id"] == 42
    assert session["order"] == "name_desc"


def test_catalog_session_isolated_by_path(tmp_path: Path):
    a = tmp_path / "a" / "triage.db"
    b = tmp_path / "b" / "triage.db"
    a.parent.mkdir(parents=True)
    b.parent.mkdir(parents=True)
    a.write_bytes(b"x")
    b.write_bytes(b"x")

    save_catalog_session(
        a,
        filter_mode="skip",
        kind_mode="all",
        hide_skip=True,
        hide_processed=False,
        search="",
        clip_id=1,
    )
    save_catalog_session(
        b,
        filter_mode="keep",
        kind_mode="audio",
        hide_skip=False,
        hide_processed=True,
        search="b-roll",
        clip_id=9,
    )

    sa = load_catalog_session(a)
    sb = load_catalog_session(b)
    assert sa["filter"] == "skip"
    assert sb["filter"] == "keep"
    assert sa["clip_id"] == 1
    assert sb["clip_id"] == 9
    assert _catalog_session_group(a) != _catalog_session_group(b)


def test_catalog_session_defaults(tmp_path: Path):
    catalog_path = tmp_path / "triage.db"
    catalog_path.write_bytes(b"x")
    session = load_catalog_session(catalog_path)
    assert session["filter"] == "all"
    assert session["kind"] == "all"
    assert session["hide_skip"] is True
    assert session["hide_processed"] is False
    assert session["search"] == ""
    assert session["clip_id"] == 0
    assert session["order"] == "date_asc"

    settings = QSettings(_SETTINGS_ORG, _SETTINGS_APP)
    settings.remove(_catalog_session_group(catalog_path))
