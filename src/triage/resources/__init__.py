"""Packaged UI assets (icons, etc.)."""

from __future__ import annotations

import sys
from pathlib import Path


def resource_dir() -> Path:
    """Directory containing bundled resources."""
    here = Path(__file__).resolve().parent
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidate = Path(meipass) / "triage" / "resources"
        if candidate.is_dir():
            return candidate
        candidate = Path(meipass) / "resources"
        if candidate.is_dir():
            return candidate
    return here


def icon_path(*, prefer_ico: bool = True) -> Path | None:
    """Return path to the app icon, preferring .ico on Windows when present."""
    base = resource_dir()
    if prefer_ico:
        ico = base / "icon.ico"
        if ico.is_file():
            return ico
    png = base / "icon.png"
    if png.is_file():
        return png
    return None


def license_path() -> Path | None:
    """LICENSE file if present."""
    return _first_existing_file("LICENSE")


def notices_path() -> Path | None:
    """THIRD_PARTY_NOTICES.md if present."""
    return _first_existing_file("THIRD_PARTY_NOTICES.md")


def freeze_pins_path() -> Path | None:
    """requirements-freeze.txt if present."""
    return _first_existing_file("requirements-freeze.txt")


def licenses_dir() -> Path | None:
    """Folder of full third-party license texts (licenses/)."""
    for path in _install_root_candidates():
        candidate = path / "licenses"
        if candidate.is_dir() and any(candidate.iterdir()):
            return candidate
    return None


def _first_existing_file(name: str) -> Path | None:
    for path in _install_root_candidates():
        candidate = path / name
        if candidate.is_file():
            return candidate
    return None


def _install_root_candidates() -> list[Path]:
    """Search roots for LICENSE, notices, pins, and licenses/."""
    roots: list[Path] = []
    if getattr(sys, "frozen", False):
        roots.append(Path(sys.executable).resolve().parent)
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
        roots.append(Path(meipass) / "triage")
    here = Path(__file__).resolve().parent
    roots.append(here.parents[2])  # resources/ → repo root
    roots.append(Path.cwd())
    seen: set[str] = set()
    out: list[Path] = []
    for root in roots:
        key = str(root)
        if key in seen:
            continue
        seen.add(key)
        out.append(root)
    return out
