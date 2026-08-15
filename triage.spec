# -*- mode: python ; coding: utf-8 -*-
"""One-folder PyInstaller build (Qt Widgets). Does not bundle VLC or FFmpeg."""

import atexit
import os
import sys
from pathlib import Path

from PyInstaller.building.api import COLLECT, EXE, PYZ
from PyInstaller.building.build_main import Analysis
from PyInstaller.utils.hooks import collect_data_files

block_cipher = None
project = Path(SPECPATH)

datas: list[tuple[str, str]] = []

resources_dir = project / "src" / "triage" / "resources"
for name in ("icon.ico", "icon.png", "checkbox_tick.svg"):
    candidate = resources_dir / name
    if candidate.is_file():
        datas.append((str(candidate), "triage/resources"))

notices = project / "THIRD_PARTY_NOTICES.md"
if notices.is_file():
    datas.append((str(notices), "."))

license_file = project / "LICENSE"
if license_file.is_file():
    datas.append((str(license_file), "."))

freeze_pins = project / "requirements-freeze.txt"
if freeze_pins.is_file():
    datas.append((str(freeze_pins), "."))

licenses_dir = project / "licenses"
if licenses_dir.is_dir():
    for path in licenses_dir.iterdir():
        if path.is_file():
            datas.append((str(path), "licenses"))

# Qt platform / style / image plugins only (not QML, WebEngine, 3D, …).
_qt_plugin_includes = (
    "plugins/platforms/*",
    "plugins/styles/*",
    "plugins/imageformats/*",
    "plugins/iconengines/*",
    "plugins/generic/*",
)
for pattern in _qt_plugin_includes:
    datas += collect_data_files("PySide6", includes=[pattern])

icon_file = resources_dir / "icon.ico"
if not icon_file.is_file():
    icon_file = resources_dir / "icon.png"
icon_arg = str(icon_file) if icon_file.is_file() else None

_pyside_excludes = [
    "PySide6.Qt3DAnimation",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DExtras",
    "PySide6.Qt3DInput",
    "PySide6.Qt3DLogic",
    "PySide6.Qt3DRender",
    "PySide6.QtBluetooth",
    "PySide6.QtCharts",
    "PySide6.QtDataVisualization",
    "PySide6.QtDesigner",
    "PySide6.QtGraphs",
    "PySide6.QtHelp",
    "PySide6.QtHttpServer",
    "PySide6.QtLocation",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtNetworkAuth",
    "PySide6.QtNfc",
    "PySide6.QtOpenGL",
    "PySide6.QtOpenGLWidgets",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtPositioning",
    "PySide6.QtPrintSupport",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuick3D",
    "PySide6.QtQuickControls2",
    "PySide6.QtQuickWidgets",
    "PySide6.QtRemoteObjects",
    "PySide6.QtScxml",
    "PySide6.QtSensors",
    "PySide6.QtSerialPort",
    "PySide6.QtSpatialAudio",
    "PySide6.QtSql",
    "PySide6.QtStateMachine",
    "PySide6.QtSvg",
    "PySide6.QtSvgWidgets",
    "PySide6.QtTest",
    "PySide6.QtTextToSpeech",
    "PySide6.QtUiTools",
    "PySide6.QtWebChannel",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebSockets",
    "PySide6.QtWebView",
    "PySide6.QtXml",
]

a = Analysis(
    [str(project / "src" / "triage" / "__main__.py")],
    pathex=[str(project / "src")],
    binaries=[],
    datas=datas,
    hiddenimports=[
        "vlc",
        "PySide6.QtCore",
        "PySide6.QtGui",
        "PySide6.QtWidgets",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=_pyside_excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="triage",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=icon_arg,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Triage",
)


def _install_desktop_shortcut() -> None:
    """Point Desktop at dist\\Triage\\triage.exe when TRIAGE_UPDATE_DESKTOP_SHORTCUT is set."""
    scripts = project / "scripts"
    if str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    try:
        from install_desktop_shortcut import install_shortcut
    except ImportError:
        print("WARNING: could not import install_desktop_shortcut; skipping Desktop .lnk")
        return

    packaged = Path(DISTPATH) / "Triage" / "triage.exe"
    if not packaged.is_file():
        return
    icon = resources_dir / "icon.ico"
    if not icon.is_file():
        icon = resources_dir / "icon.png"
    try:
        path = install_shortcut(packaged, icon=icon if icon.is_file() else None)
        print(f"Desktop shortcut updated: {path}")
    except Exception as exc:  # noqa: BLE001 — build should still succeed
        print(f"WARNING: Desktop shortcut not created: {exc}")


if os.environ.get("TRIAGE_UPDATE_DESKTOP_SHORTCUT", "").strip().lower() in (
    "1",
    "true",
    "yes",
):
    atexit.register(_install_desktop_shortcut)
