"""Logging setup path helpers and retention."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from triage.logging_setup import log_dir, log_file_path, prune_old_logs


def test_log_dir_uses_localappdata(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "la"))
    assert log_dir() == tmp_path / "la" / "triage" / "logs"
    assert log_file_path().parent == log_dir()
    assert log_file_path().name.startswith("triage-")


def test_log_dir_fallback_without_localappdata(monkeypatch):
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    d = log_dir()
    assert d.name == "logs"
    assert d.parent.name == "triage"


def test_prune_old_logs_keeps_recent_and_unrelated(tmp_path: Path):
    today = date(2026, 8, 11)
    old = tmp_path / "triage-2026-07-01.log"  # before cutoff (today - 14d = 2026-07-28)
    on_cutoff = tmp_path / "triage-2026-07-28.log"
    recent = tmp_path / "triage-2026-08-10.log"
    today_file = tmp_path / "triage-2026-08-11.log"
    other = tmp_path / "notes.txt"
    for path in (old, on_cutoff, recent, today_file, other):
        path.write_text("x", encoding="utf-8")

    removed = prune_old_logs(tmp_path, keep_days=14, today=today)
    assert set(removed) == {old}
    assert not old.exists()
    assert on_cutoff.exists()
    assert recent.exists()
    assert today_file.exists()
    assert other.exists()


def test_prune_old_logs_empty_dir(tmp_path: Path):
    assert prune_old_logs(tmp_path / "missing") == []


def test_configure_logging_sets_excepthook():
    import sys

    from triage.logging_setup import configure_logging

    old = sys.excepthook
    try:
        configure_logging()
        assert sys.excepthook is not old
    finally:
        sys.excepthook = old
