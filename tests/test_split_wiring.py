"""MainWindow still binds the same workers, dialogs, and formatters."""

from __future__ import annotations

import importlib

import pytest
from PySide6.QtCore import Signal


def test_app_imports_from_dialogs_and_main_window():
    """app.py must keep resolving its public entry symbols after the split."""
    from triage.dialogs import (
        FFmpegSetupDialog,
        ProjectPathsDialog,
        VlcSetupDialog,
        resolve_startup,
        set_last_catalog_path,
    )
    from triage.main_window import MainWindow

    assert callable(resolve_startup)
    assert callable(set_last_catalog_path)
    assert MainWindow is not None
    assert FFmpegSetupDialog is not None
    assert VlcSetupDialog is not None
    assert ProjectPathsDialog is not None


def test_package_modules_import():
    for name in ("triage.workers", "triage.dialogs", "triage.formatters", "triage.main_window"):
        importlib.import_module(name)


def test_main_window_uses_workers_module_classes():
    """No silent fork: MainWindow must bind the same worker classes as workers.py."""
    import triage.main_window as mw
    import triage.workers as workers

    assert mw.ScanWorker is workers.ScanWorker
    assert mw.EncodeWorker is workers.EncodeWorker
    assert mw.CropAllWorker is workers.CropAllWorker
    assert mw.PeaksWorker is workers.PeaksWorker


def test_main_window_formatters_are_shared():
    import triage.formatters as fmt
    import triage.main_window as mw

    assert mw._kind_label is fmt._kind_label
    assert mw._fmt_clock is fmt._fmt_clock
    assert mw._fmt_duration is fmt._fmt_duration
    assert mw._fmt_size is fmt._fmt_size


def test_worker_signal_contracts():
    from triage.workers import (
        CropAllWorker,
        EncodeWorker,
        PeaksWorker,
        ScanWorker,
        _WingetInstallWorker,
    )

    for cls in (ScanWorker, EncodeWorker, CropAllWorker):
        assert isinstance(cls.progress, Signal)
        assert isinstance(cls.finished_ok, Signal)
        assert isinstance(cls.failed, Signal)

    assert isinstance(PeaksWorker.finished_ok, Signal)
    assert isinstance(PeaksWorker.failed, Signal)
    assert "progress" not in PeaksWorker.__dict__  # no progress signal by design

    assert isinstance(_WingetInstallWorker.finished_ok, Signal)
    assert "failed" not in _WingetInstallWorker.__dict__
