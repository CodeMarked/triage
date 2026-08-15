"""Still image preview widget (no timeline). Falls back to ffmpeg when Qt cannot decode."""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QLabel, QSizePolicy, QVBoxLayout, QWidget

from triage.tools import resolve_ffmpeg, run_hidden


class _StillLoadWorker(QThread):
    """Decode a still off the GUI thread (Qt, then ffmpeg). Emits QImage."""

    loaded = Signal(object, object)  # Path, QImage | None

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path

    def run(self) -> None:
        try:
            img = load_image(self.path)
        except Exception:  # noqa: BLE001
            img = None
        self.loaded.emit(self.path, img)


class StillPreview(QWidget):
    """Centered pixmap preview for image sources."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._path: Path | None = None
        self._source: QPixmap | None = None
        self._message = "No image"
        self._load_token = 0
        self._worker: _StillLoadWorker | None = None

        self._label = QLabel(self)
        self._label.setAlignment(Qt.AlignCenter)
        self._label.setMinimumHeight(240)
        self._label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._label.setStyleSheet("background-color: #111; color: #aaa;")
        self._label.setWordWrap(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._label)
        self.clear()

    def clear(self) -> None:
        self._load_token += 1
        self._path = None
        self._source = None
        self._message = "No image"
        self._label.setPixmap(QPixmap())
        self._label.setText(self._message)

    def load(self, path: Path | str | None) -> bool:
        """Load *path* for preview. Returns True when a pixmap is shown or load started.

        Qt-decodable images apply immediately on the GUI thread. Formats that need
        ffmpeg (HEIC/DNG/etc.) show a placeholder and decode on a worker thread.
        """
        if path is None:
            self.clear()
            return False
        p = Path(path)
        self._load_token += 1
        token = self._load_token
        self._path = p
        self._source = None

        if not p.is_file():
            self._message = f"Preview unavailable\n{p.name}"
            self._label.setPixmap(QPixmap())
            self._label.setText(self._message)
            return False

        pix = _qt_pixmap(p)
        if pix is not None:
            self._source = pix
            self._message = ""
            self._label.setText("")
            self._apply_scaled()
            return True

        self._message = f"Loading preview…\n{p.name}"
        self._label.setPixmap(QPixmap())
        self._label.setText(self._message)

        worker = _StillLoadWorker(p)
        self._worker = worker
        worker.loaded.connect(
            lambda path_out, img, t=token: self._on_worker_loaded(t, path_out, img)
        )
        worker.finished.connect(worker.deleteLater)
        worker.start()
        return True

    def _on_worker_loaded(self, token: int, path: object, img: object) -> None:
        if token != self._load_token:
            return
        if self._path is None or Path(str(path)) != self._path:
            return
        if img is None or not isinstance(img, QImage) or img.isNull():
            self._source = None
            self._message = (
                f"Preview unavailable\n{self._path.name}\n"
                "(try Help → FFmpeg setup…)"
            )
            self._label.setPixmap(QPixmap())
            self._label.setText(self._message)
            return
        self._source = QPixmap.fromImage(img)
        self._message = ""
        self._label.setText("")
        self._apply_scaled()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._apply_scaled()

    def _apply_scaled(self) -> None:
        if self._source is None or self._source.isNull():
            return
        size = self._label.size()
        if size.width() < 2 or size.height() < 2:
            return
        scaled = self._source.scaled(
            size,
            Qt.KeepAspectRatio,
            Qt.SmoothTransformation,
        )
        self._label.setPixmap(scaled)


def _qt_pixmap(path: Path) -> QPixmap | None:
    pix = QPixmap(str(path))
    return None if pix.isNull() else pix


def load_image(path: Path) -> QImage | None:
    """Try Qt first; for HEIC/DNG/etc. decode one frame via ffmpeg when needed.

    Safe to call from a worker thread (returns QImage, not QPixmap).
    """
    if not path.is_file():
        return None
    img = QImage(str(path))
    if not img.isNull():
        return img
    return _ffmpeg_preview_image(path)


def load_pixmap(path: Path) -> QPixmap | None:
    """Load a pixmap (may call ffmpeg). Prefer async loaders on the GUI thread."""
    img = load_image(path)
    if img is None or img.isNull():
        return None
    return QPixmap.fromImage(img)


def _ffmpeg_preview_image(path: Path) -> QImage | None:
    ffmpeg = resolve_ffmpeg()
    if not ffmpeg:
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="triage_still_") as tmp:
            out = Path(tmp) / "preview.png"
            proc = run_hidden(
                [
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(path),
                    "-frames:v",
                    "1",
                    str(out),
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if proc.returncode != 0 or not out.is_file():
                return None
            img = QImage(str(out))
            return None if img.isNull() else img
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return None
