"""File logging and uncaught-exception hook for desktop runs."""

from __future__ import annotations

import logging
import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path


_LOG = logging.getLogger("triage")
_CONFIGURED = False

LOG_RETENTION_DAYS = 14
_LOG_NAME_RE = re.compile(r"^triage-(\d{4}-\d{2}-\d{2})\.log$")


def log_dir() -> Path:
    """Return %LOCALAPPDATA%\\triage\\logs (or ~/triage/logs fallback)."""
    local = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local:
        return Path(local) / "triage" / "logs"
    return Path.home() / "triage" / "logs"


def log_file_path() -> Path:
    return log_dir() / f"triage-{date.today().isoformat()}.log"


def prune_old_logs(
    directory: Path,
    *,
    keep_days: int = LOG_RETENTION_DAYS,
    today: date | None = None,
) -> list[Path]:
    """Delete triage-YYYY-MM-DD.log files older than keep_days. Returns removed paths."""
    if keep_days < 1:
        return []
    day = today or date.today()
    cutoff = day - timedelta(days=keep_days)
    removed: list[Path] = []
    if not directory.is_dir():
        return removed
    for path in directory.iterdir():
        if not path.is_file():
            continue
        match = _LOG_NAME_RE.match(path.name)
        if not match:
            continue
        try:
            file_day = date.fromisoformat(match.group(1))
        except ValueError:
            continue
        if file_day >= day:
            continue
        if file_day < cutoff:
            try:
                path.unlink()
                removed.append(path)
            except OSError as exc:
                _LOG.warning("Could not prune log %s: %s", path, exc)
    return removed


def configure_logging() -> Path:
    """Attach a daily log file under log_dir(). Safe to call once; returns path."""
    global _CONFIGURED
    path = log_file_path()
    if _CONFIGURED:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    prune_old_logs(path.parent)

    root = logging.getLogger()
    if not any(
        isinstance(h, logging.FileHandler)
        and getattr(h, "baseFilename", None) == str(path)
        for h in root.handlers
    ):
        handler = logging.FileHandler(path, encoding="utf-8")
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s [%(name)s] %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        handler.setLevel(logging.INFO)
        root.addHandler(handler)
        if root.level == logging.NOTSET or root.level > logging.INFO:
            root.setLevel(logging.INFO)

    def _excepthook(exc_type, exc, tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        _LOG.error("Uncaught exception", exc_info=(exc_type, exc, tb))
        app = None
        try:
            from PySide6.QtWidgets import QApplication, QMessageBox

            app = QApplication.instance()
            if app is not None:
                QMessageBox.critical(
                    None,
                    "Triage crashed",
                    "An unexpected error occurred.\n\n"
                    f"Details were written to:\n{path}",
                )
                app.processEvents()
        except Exception:  # noqa: BLE001
            pass
        sys.__excepthook__(exc_type, exc, tb)

    sys.excepthook = _excepthook
    frozen = bool(getattr(sys, "frozen", False))
    _LOG.info(
        "Logging to %s (frozen=%s)",
        path,
        frozen,
    )
    _CONFIGURED = True
    return path
