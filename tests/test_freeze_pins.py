"""Freeze pin parsing / About display helpers."""

from __future__ import annotations

from unittest.mock import patch

from triage.freeze_pins import (
    freeze_pins_for_about,
    parse_freeze_pins,
    runtime_package_pins,
)


def test_parse_freeze_pins_skips_comments_and_blank():
    text = """
# comment
PySide6==6.11.1
shiboken6==6.11.1

python-vlc==3.0.21203  # trailing
"""
    assert parse_freeze_pins(text) == [
        ("PySide6", "6.11.1"),
        ("shiboken6", "6.11.1"),
        ("python-vlc", "3.0.21203"),
    ]


def test_freeze_pins_for_about_from_file(tmp_path):
    path = tmp_path / "requirements-freeze.txt"
    path.write_text("PySide6==1.2.3\npyinstaller==9.9.9\n", encoding="utf-8")
    with patch("triage.freeze_pins.freeze_pins_path", return_value=path):
        block = freeze_pins_for_about()
    assert "Release pins:" in block
    assert "PySide6==1.2.3" in block
    assert "pyinstaller==9.9.9" in block


def test_freeze_pins_for_about_runtime_fallback():
    with patch("triage.freeze_pins.freeze_pins_path", return_value=None):
        with patch(
            "triage.freeze_pins.runtime_package_pins",
            return_value=[("PySide6", "0.0.1")],
        ):
            block = freeze_pins_for_about()
    assert "Runtime packages:" in block
    assert "PySide6==0.0.1" in block


def test_runtime_package_pins_handles_missing():
    pins = runtime_package_pins(names=("definitely-not-a-real-pkg-xyz",))
    assert pins == [("definitely-not-a-real-pkg-xyz", "(unavailable)")]
