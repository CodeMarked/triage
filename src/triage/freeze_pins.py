"""Dependency pins for Help → About."""

from __future__ import annotations

import re
from importlib import metadata

from triage.resources import freeze_pins_path

_PIN_RE = re.compile(r"^([A-Za-z0-9_.-]+)\s*==\s*([^\s#]+)\s*(?:#.*)?$")
_FALLBACK_PACKAGES = ("PySide6", "shiboken6", "python-vlc")


def parse_freeze_pins(text: str) -> list[tuple[str, str]]:
    """Return (name, version) pairs from requirements-freeze.txt contents."""
    pins: list[tuple[str, str]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _PIN_RE.match(line)
        if match:
            pins.append((match.group(1), match.group(2)))
    return pins


def runtime_package_pins(
    names: tuple[str, ...] = _FALLBACK_PACKAGES,
) -> list[tuple[str, str]]:
    """Installed versions if the freeze file is missing."""
    pins: list[tuple[str, str]] = []
    for name in names:
        try:
            pins.append((name, metadata.version(name)))
        except metadata.PackageNotFoundError:
            pins.append((name, "(unavailable)"))
    return pins


def freeze_pins_for_about() -> str:
    """Multi-line pin block for Help → About."""
    path = freeze_pins_path()
    pins: list[tuple[str, str]] = []
    source = "Release pins"
    if path is not None:
        try:
            pins = parse_freeze_pins(path.read_text(encoding="utf-8"))
        except OSError:
            pins = []
    if not pins:
        pins = runtime_package_pins()
        source = "Runtime packages"
    lines = [f"{source}:"]
    lines.extend(f"  {name}=={version}" for name, version in pins)
    return "\n".join(lines)
