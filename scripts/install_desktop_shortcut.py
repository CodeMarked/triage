"""Create or refresh a Desktop shortcut to the packaged Triage exe."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path


DEFAULT_NAME = "Triage.lnk"


def _desktop_dir() -> Path:
    return Path.home() / "Desktop"


def install_shortcut(
    exe: Path,
    *,
    icon: Path | None = None,
    name: str = DEFAULT_NAME,
) -> Path:
    """Write a .lnk on the Desktop targeting *exe*. Returns the shortcut path."""
    if sys.platform != "win32":
        raise RuntimeError("Desktop shortcuts are only supported on Windows")

    exe = exe.resolve()
    if not exe.is_file():
        raise FileNotFoundError(f"Packaged exe not found: {exe}")

    desktop = _desktop_dir()
    if not desktop.is_dir():
        raise FileNotFoundError(f"Desktop folder not found: {desktop}")

    shortcut = desktop / name
    icon_path = icon.resolve() if icon and icon.is_file() else exe
    work_dir = str(exe.parent)

    # PowerShell + WScript.Shell — no pywin32 dependency.
    ps = f"""
$ErrorActionPreference = 'Stop'
$shell = New-Object -ComObject WScript.Shell
$sc = $shell.CreateShortcut({_ps_quote(str(shortcut))})
$sc.TargetPath = {_ps_quote(str(exe))}
$sc.WorkingDirectory = {_ps_quote(work_dir)}
$sc.IconLocation = {_ps_quote(str(icon_path) + ",0")}
$sc.Description = 'Triage'
$sc.Save()
"""
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
        check=True,
        capture_output=True,
        text=True,
    )

    return shortcut


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--exe",
        type=Path,
        default=root / "dist" / "Triage" / "triage.exe",
        help="Path to packaged triage.exe",
    )
    parser.add_argument(
        "--icon",
        type=Path,
        default=root / "src" / "triage" / "resources" / "icon.ico",
        help="Icon for the shortcut (.ico preferred)",
    )
    parser.add_argument("--name", default=DEFAULT_NAME, help="Shortcut filename")
    args = parser.parse_args(argv)

    try:
        path = install_shortcut(args.exe, icon=args.icon, name=args.name)
    except (FileNotFoundError, RuntimeError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", None) or str(exc)
        print(f"Shortcut not created: {detail}", file=sys.stderr)
        return 1

    print(f"Desktop shortcut: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
