"""Main triage window: watch, mark crop selections, encode batches."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
import logging
import sys
import time

from PySide6.QtCore import QEvent, QPoint, QRect, QSettings, QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDropEvent,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractItemView,
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSplitter,
    QStackedWidget,
    QStatusBar,
    QTextEdit,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from triage.capabilities import media_capabilities
from triage.captions import (
    Cue,
    format_cue_clock,
    parse_caption_file,
)
from triage.collapsible import CollapsiblePanel
from triage.cropping import CropRange, path_is_under, projected_crop_items
from triage.db import (
    Catalog,
    CropSelection,
    MediaItem,
    apply_default_paths,
)
from triage.dialogs import (
    FFmpegSetupDialog,
    ExportFilesContext,
    ExportFilesDialog,
    ProjectPathsDialog,
    RelinkPathsDialog,
    ResetTriageDialog,
    VlcSetupDialog,
    catalog_missing_kind,
    create_project_folder,
    export_folder_to_open,
    get_recent_catalog_paths_raw,
    load_catalog_session,
    open_local_folder,
    prompt_missing_catalog,
    prompt_open_catalog,
    project_display_name,
    recent_catalog_label,
    remove_recent_catalog_path,
    save_catalog_session,
    set_last_catalog_path,
)
from triage.encoding import EncodeResult, ffmpeg_available
from triage.exporting import (
    RESOLVE_METADATA_CSV,
    encode_match_filename,
    export_csv,
    export_edl,
    export_json,
    export_resolve_metadata_csv,
    export_select_paths,
    still_select_items,
    whole_select_items,
)
from triage.filmstrip import MediaFilmstrip
from triage.formatters import (
    _fmt_audio_tech,
    _fmt_clock,
    _fmt_duration,
    _fmt_res,
    _fmt_size,
    _kind_label,
    _status_label,
    join_note_entries,
    parse_note_entries,
    sanitize_note_entry,
)
from triage.fsutil import (
    clear_availability_cache,
    invalidate_availability,
    path_is_file_quick,
)
from triage.peaks import BIN_COUNT, extract_peaks, slice_peaks, unpack_peaks
from triage.player import VlcPlayer
from triage.scanner import (
    ScanResult,
    collect_drop_paths,
    media_file_dialog_filter,
    scan_into_catalog,
)
from triage.still_preview import StillPreview
from triage.taskbar import TaskbarProgress
from triage.tools import (
    CancelledError,
    refresh_ffmpeg_cache,
    refresh_vlc_cache,
    resolve_ffmpeg,
    resolve_vlc,
    vlc_available,
)
from triage.workers import (
    CropAllWorker,
    CropJob,
    EncodeWorker,
    PeaksWorker,
    ScanWorker,
)

def _draft_ranges(drafts: Sequence[CropSelection]) -> list[CropRange]:
    """Draft rows as the crop specs a worker consumes."""
    return [
        CropRange(d.in_ms, d.out_ms, d.status, d.extract_kind) for d in drafts
    ]


def _no_space_steal(btn: QPushButton) -> None:
    """Keep Space as play/pause after the user clicks a deck button."""
    btn.setFocusPolicy(Qt.NoFocus)
    btn.setAutoDefault(False)
    btn.setDefault(False)


_PRECISION_FACTOR = 5.0
_DWELL_MS = 1000
_EDGE_PX = 8
_MIN_PIN_MS = 100
_TRIM_SEEK_THROTTLE_MS = 100
_PLAY_SETTLE_MS = 200
_ADVANCE_PAUSE_MS = 280
_PLAYBACK_RATES = (0.5, 1.0, 1.5, 2.0)

# Swallow on the stack list so Qt type-ahead does not steal them.
_TRIAGE_LETTER_KEYS = frozenset(
    {
        Qt.Key_H,
        Qt.Key_K,
        Qt.Key_X,
        Qt.Key_C,
        Qt.Key_I,
        Qt.Key_O,
        Qt.Key_V,
        Qt.Key_A,
        Qt.Key_N,
        Qt.Key_J,
        Qt.Key_L,
    }
)

_STATUS_COLORS = {
    "hero": QColor(196, 92, 38, 140),
    "keep": QColor(45, 106, 79, 140),
    "audio": QColor(232, 140, 140, 110),
    "audio_hero": QColor(220, 110, 110, 130),
    "provisional": QColor(200, 200, 80, 100),
    "selected": QColor(255, 255, 255, 50),
}

_SCRUB_BAND = QColor(28, 32, 38)
_SCRUB_BAND_IMMERSIVE = QColor(28, 32, 38, 150)
_SCRUB_WAVE = QColor(130, 148, 158, 200)
_SCRUB_PLAYHEAD = QColor(235, 240, 245, 230)
_SCRUB_PLAYHEAD_EDGE = QColor(90, 100, 112, 210)
_SCRUB_SELECT_EDGE = QColor(220, 228, 235, 230)

_SETTINGS_ORG = "triage"
_SETTINGS_APP = "Triage"
_IMMERSIVE_BOTTOM_THRESHOLD = 48
_IMMERSIVE_EDGE_PX = 8
_IMMERSIVE_EXIT_DRAG_PX = 12
_CONTEXT_NOTES_DEFAULT_H = 56
_CONTEXT_OVERLAY_MAX_FRAC = 0.4
_CONTEXT_OVERLAY_WIDTH = 320

_RATE_BTN_COLORS = {
    "hero": ("#c45c26", "#fff"),
    "keep": ("#2d6a4f", "#fff"),
    "skip": ("#46648c", "#fff"),
    "unreviewed": ("#5c5c56", "#eee"),
}

_SCRUBBER_STYLE = """
QSlider::groove:horizontal {
    height: 0px;
    background: transparent;
    border: none;
}
QSlider::sub-page:horizontal,
QSlider::add-page:horizontal {
    background: transparent;
    border: none;
}
QSlider::handle:horizontal {
    width: 0px;
    height: 0px;
    margin: 0;
    background: transparent;
    border: none;
}
"""


@dataclass
class Pin:
    in_ms: int
    out_ms: int
    status: str = "keep"  # hero | keep
    kind: str = "av"  # av | audio
    uid: int = 0


@dataclass
class Provisional:
    kind: str  # av | audio
    in_ms: int
    out_ms: int

class PrecisionScrubber(QSlider):
    """Timeline scrubber with dwell-to-precision, crop ranges, and Shift+drag create."""

    scrub_started = Signal()
    scrub_moved = Signal(int)
    scrub_ended = Signal(int)
    pin_selected = Signal(int)  # crop uid or -1
    pin_changed = Signal()
    trim_seek = Signal(int)  # playhead ms while dragging a pin edge
    range_create_started = Signal(int)  # origin ms
    range_create_moved = Signal(int, int)  # in_ms, out_ms
    range_create_finished = Signal(int, int)
    range_create_cancelled = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(Qt.Horizontal, parent)
        self.setMinimum(0)
        self.setMaximum(0)
        self.setSingleStep(1000)
        self.setPageStep(5000)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setMinimumHeight(88)
        self.setStyleSheet(_SCRUBBER_STYLE)
        self._length_ms = 0
        self._dragging = False
        self._precision = False
        self._press_pos: QPoint | None = None
        self._anchor_ms = 0
        self._anchor_x = 0
        self._last_move_pos: QPoint | None = None
        self._dwell = QTimer(self)
        self._dwell.setSingleShot(True)
        self._dwell.setInterval(_DWELL_MS)
        self._dwell.timeout.connect(self._enter_precision)
        self._last_trim_seek_ms = -10_000

        self._pins: list[Pin] = []
        self._selected_uid: int | None = None
        self._provisional: Provisional | None = None
        self._peak_mins: list[int] = []
        self._peak_maxs: list[int] = []
        self._wave_pixmap: QPixmap | None = None
        self._wave_pixmap_width = -1
        self._drag_mode: str | None = None
        self._drag_uid: int | None = None
        self._drag_origin_in = 0
        self._drag_origin_out = 0
        self._drag_origin_ms = 0
        self._create_origin_ms = 0
        self._create_allowed = True
        self._immersive_band = False

    def set_create_allowed(self, allowed: bool) -> None:
        """When False, Shift+drag will not start a new crop (e.g. on segments)."""
        self._create_allowed = allowed

    def set_immersive_band(self, immersive: bool) -> None:
        """Use a translucent trough so video shows through in immersive mode."""
        if self._immersive_band == immersive:
            return
        self._immersive_band = immersive
        self.update()

    def set_pins(
        self,
        pins: list[Pin],
        selected_uid: int | None = None,
        provisional: Provisional | None = None,
    ) -> None:
        self._pins = list(pins)
        self._selected_uid = selected_uid
        self._provisional = provisional
        self.update()

    def set_peaks(
        self,
        peaks: bytes | None,
        *,
        start_frac: float = 0.0,
        end_frac: float = 1.0,
    ) -> None:
        if not peaks:
            self._peak_mins = []
            self._peak_maxs = []
            self._wave_pixmap = None
            self._wave_pixmap_width = -1
            self.update()
            return
        blob = peaks
        if start_frac > 0.0 or end_frac < 1.0:
            blob = slice_peaks(peaks, start_frac, end_frac)
        self._peak_mins, self._peak_maxs = unpack_peaks(blob)
        self._wave_pixmap = None
        self._wave_pixmap_width = -1
        self.update()

    def set_length_ms(self, length_ms: int) -> None:
        self._length_ms = max(0, int(length_ms))
        self.setMaximum(self._length_ms if self._length_ms > 0 else 0)

    def set_time_ms(self, time_ms: int) -> None:
        if self._dragging and self._drag_mode == "scrub":
            return
        self.blockSignals(True)
        self.setValue(max(0, min(self.maximum(), int(time_ms))))
        self.blockSignals(False)
        self.update()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self.width() != self._wave_pixmap_width:
            self._wave_pixmap = None
            self._wave_pixmap_width = -1

    def _enter_precision(self) -> None:
        if not self._dragging or self._drag_mode not in ("scrub", "pin_in", "pin_out"):
            return
        self._precision = True
        if self._drag_mode == "scrub":
            self._anchor_ms = self.value()
        elif self._drag_mode == "pin_in" and self._drag_uid is not None:
            pin = next((p for p in self._pins if p.uid == self._drag_uid), None)
            self._anchor_ms = pin.in_ms if pin else self._ms_from_x(
                self._last_move_pos.x() if self._last_move_pos else 0
            )
        elif self._drag_mode == "pin_out" and self._drag_uid is not None:
            pin = next((p for p in self._pins if p.uid == self._drag_uid), None)
            self._anchor_ms = pin.out_ms if pin else self._ms_from_x(
                self._last_move_pos.x() if self._last_move_pos else 0
            )
        if self._last_move_pos is not None:
            self._anchor_x = self._last_move_pos.x()
        elif self._press_pos is not None:
            self._anchor_x = self._press_pos.x()

    def _precision_ms_from_pos(self, pos: QPoint) -> int:
        dx = pos.x() - self._anchor_x
        w = max(1, self.width())
        coarse_ms_per_px = self._length_ms / w
        ms = int(self._anchor_ms + dx * coarse_ms_per_px / _PRECISION_FACTOR)
        return max(0, min(self._length_ms, ms))

    def _emit_trim_seek(self, ms: int, *, force: bool = False) -> None:
        now = int(time.monotonic() * 1000)
        if not force and now - self._last_trim_seek_ms < _TRIM_SEEK_THROTTLE_MS:
            return
        self._last_trim_seek_ms = now
        self.trim_seek.emit(ms)

    def _ms_from_x(self, x: int) -> int:
        w = max(1, self.width())
        ratio = max(0.0, min(1.0, x / w))
        return int(ratio * self._length_ms)

    def _x_from_ms(self, ms: int) -> int:
        if self._length_ms <= 0:
            return 0
        w = max(1, self.width())
        return int(max(0.0, min(1.0, ms / self._length_ms)) * w)

    def _pin_color(self, pin: Pin) -> QColor:
        if pin.kind == "audio":
            return _STATUS_COLORS["audio_hero" if pin.status == "hero" else "audio"]
        return _STATUS_COLORS.get(pin.status, _STATUS_COLORS["keep"])

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, False)
        h = self.height()
        w = self.width()
        band = QRect(0, 0, w, h)
        painter.fillRect(
            band, _SCRUB_BAND_IMMERSIVE if self._immersive_band else _SCRUB_BAND
        )
        self._ensure_wave_pixmap(band)
        if self._wave_pixmap is not None and not self._wave_pixmap.isNull():
            painter.drawPixmap(0, 0, self._wave_pixmap)
        if self._length_ms <= 0:
            painter.end()
            return

        for pin in self._pins:
            x0 = self._x_from_ms(pin.in_ms)
            x1 = self._x_from_ms(pin.out_ms)
            if x1 < x0:
                x0, x1 = x1, x0
            painter.fillRect(x0, band.y(), max(2, x1 - x0), band.height(), self._pin_color(pin))
            if pin.uid == self._selected_uid:
                painter.fillRect(
                    x0, band.y(), max(2, x1 - x0), band.height(), _STATUS_COLORS["selected"]
                )
                painter.fillRect(x0, 0, 3, h, _SCRUB_SELECT_EDGE)
                painter.fillRect(x1 - 2, 0, 3, h, _SCRUB_SELECT_EDGE)

        if self._provisional:
            p = self._provisional
            x0 = self._x_from_ms(p.in_ms)
            x1 = self._x_from_ms(p.out_ms)
            if x1 < x0:
                x0, x1 = x1, x0
            painter.fillRect(
                x0, band.y(), max(2, x1 - x0), band.height(), _STATUS_COLORS["provisional"]
            )
            painter.fillRect(x0, 0, 3, h, QColor(255, 220, 50, 230))
            painter.fillRect(x1 - 2, 0, 3, h, QColor(255, 220, 50, 230))

        play_x = self._x_from_ms(self.value())
        painter.fillRect(play_x, 0, 1, h, _SCRUB_PLAYHEAD)
        painter.fillRect(play_x + 1, 0, 1, h, _SCRUB_PLAYHEAD_EDGE)
        painter.end()

    def _ensure_wave_pixmap(self, band: QRect) -> None:
        n = len(self._peak_mins)
        if n == 0 or band.width() <= 0 or band.height() <= 0:
            self._wave_pixmap = None
            self._wave_pixmap_width = -1
            return
        if (
            self._wave_pixmap is not None
            and not self._wave_pixmap.isNull()
            and self._wave_pixmap_width == band.width()
            and self._wave_pixmap.height() == band.height()
        ):
            return
        pix = QPixmap(band.width(), band.height())
        pix.fill(QColor(0, 0, 0, 0))
        painter = QPainter(pix)
        mid = band.height() / 2.0
        half = band.height() / 2.0
        color = _SCRUB_WAVE
        w = band.width()
        for x in range(w):
            i = (x * n) // w
            if i >= n:
                i = n - 1
            lo = self._peak_mins[i] / 127.0
            hi = self._peak_maxs[i] / 127.0
            y0 = int(mid - hi * half)
            y1 = int(mid - lo * half)
            if y1 < y0:
                y0, y1 = y1, y0
            painter.fillRect(x, y0, 1, max(1, y1 - y0), color)
        painter.end()
        self._wave_pixmap = pix
        self._wave_pixmap_width = band.width()

    def _hit_pin(self, x: int) -> tuple[Pin | None, str | None]:
        ordered = sorted(
            self._pins,
            key=lambda p: 0 if p.uid == self._selected_uid else 1,
        )
        for pin in ordered:
            x0, x1 = self._x_from_ms(pin.in_ms), self._x_from_ms(pin.out_ms)
            if x0 > x1:
                x0, x1 = x1, x0
            if abs(x - x0) <= _EDGE_PX:
                return pin, "pin_in"
            if abs(x - x1) <= _EDGE_PX:
                return pin, "pin_out"
        for pin in ordered:
            x0, x1 = self._x_from_ms(pin.in_ms), self._x_from_ms(pin.out_ms)
            if x0 > x1:
                x0, x1 = x1, x0
            if x0 <= x <= x1:
                return pin, "pin_body"
        return None, None

    def _create_span(self, ms: int) -> tuple[int, int]:
        a, b = self._create_origin_ms, ms
        if b < a:
            a, b = b, a
        a = max(0, a)
        b = min(self._length_ms, b)
        if b - a < 1:
            b = min(self._length_ms, a + 1)
        return a, b

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() != Qt.LeftButton or self._length_ms <= 0:
            super().mousePressEvent(event)
            return
        pos = event.position().toPoint()
        x = pos.x()
        ms = self._ms_from_x(x)
        self._press_pos = pos
        self._last_move_pos = pos
        self._dragging = True
        self._precision = False
        self._last_trim_seek_ms = -10_000
        mods = event.modifiers()
        shift = bool(mods & Qt.ShiftModifier)
        alt = bool(mods & Qt.AltModifier)
        force_create = shift and alt  # new crop even when the press lands inside a pin

        pin, hit = self._hit_pin(x)
        if pin and hit and not force_create:
            self._drag_uid = pin.uid
            self._drag_origin_in = pin.in_ms
            self._drag_origin_out = pin.out_ms
            self._drag_origin_ms = ms
            self.pin_selected.emit(pin.uid)
            if hit == "pin_in":
                self._drag_mode = "pin_in"
                self._dwell.start()
                self._emit_trim_seek(pin.in_ms, force=True)
            elif hit == "pin_out":
                self._drag_mode = "pin_out"
                self._dwell.start()
                self._emit_trim_seek(pin.out_ms, force=True)
            else:
                self._drag_mode = "pin_move"
            event.accept()
            return

        if shift and self._create_allowed:
            self._drag_mode = "create"
            self._create_origin_ms = ms
            self.pin_selected.emit(-1)
            self.range_create_started.emit(ms)
            self.range_create_moved.emit(ms, min(self._length_ms, ms + 1))
            event.accept()
            return

        self.pin_selected.emit(-1)
        self._drag_mode = "scrub"
        self.setValue(ms)
        self._anchor_ms = ms
        self._anchor_x = x
        self.scrub_started.emit()
        self.scrub_moved.emit(ms)
        self._dwell.start()
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if not self._dragging or self._length_ms <= 0:
            super().mouseMoveEvent(event)
            return
        pos = event.position().toPoint()
        ms = self._ms_from_x(pos.x())
        self._last_move_pos = pos

        if self._drag_mode == "create":
            a, b = self._create_span(ms)
            self.range_create_moved.emit(a, b)
            event.accept()
            return

        if (
            self._drag_mode == "scrub"
            and self._create_allowed
            and bool(event.modifiers() & Qt.ShiftModifier)
        ):
            self._dwell.stop()
            origin = (
                self._ms_from_x(self._press_pos.x())
                if self._press_pos is not None
                else ms
            )
            self._drag_mode = "create"
            self._create_origin_ms = origin
            self.pin_selected.emit(-1)
            self.range_create_started.emit(origin)
            a, b = self._create_span(ms)
            self.range_create_moved.emit(a, b)
            event.accept()
            return

        if self._drag_mode in ("pin_in", "pin_out", "pin_move") and self._drag_uid is not None:
            pin = next((p for p in self._pins if p.uid == self._drag_uid), None)
            if pin:
                if self._drag_mode in ("pin_in", "pin_out"):
                    moved = (
                        self._press_pos is None
                        or abs(pos.x() - self._press_pos.x()) > 1
                    )
                    if moved and not self._precision:
                        self._dwell.start()
                    if self._precision:
                        ms = self._precision_ms_from_pos(pos)
                    else:
                        ms = self._ms_from_x(pos.x())
                    if self._drag_mode == "pin_in":
                        pin.in_ms = max(0, min(ms, pin.out_ms - _MIN_PIN_MS))
                        self._emit_trim_seek(pin.in_ms)
                    else:
                        pin.out_ms = min(
                            self._length_ms, max(ms, pin.in_ms + _MIN_PIN_MS)
                        )
                        self._emit_trim_seek(pin.out_ms)
                else:
                    span = self._drag_origin_out - self._drag_origin_in
                    delta = ms - self._drag_origin_ms
                    new_in = self._drag_origin_in + delta
                    new_out = new_in + span
                    if new_in < 0:
                        new_in = 0
                        new_out = span
                    if new_out > self._length_ms:
                        new_out = self._length_ms
                        new_in = max(0, new_out - span)
                    pin.in_ms = new_in
                    pin.out_ms = new_out
                self.update()  # paint only; persist on release
            event.accept()
            return

        if self._drag_mode == "scrub":
            moved = (
                self._last_move_pos is None
                or abs(pos.x() - (self._press_pos.x() if self._press_pos else 0)) > 1
            )
            if moved and not self._precision:
                self._dwell.start()
            if self._precision:
                ms = self._precision_ms_from_pos(pos)
            else:
                ms = self._ms_from_x(pos.x())
            self.setValue(ms)
            self.scrub_moved.emit(ms)
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() != Qt.LeftButton or not self._dragging:
            super().mouseReleaseEvent(event)
            return
        self._dwell.stop()
        was_scrub = self._drag_mode == "scrub"
        was_create = self._drag_mode == "create"
        self._dragging = False
        self._precision = False
        pos = event.position().toPoint()
        mode = self._drag_mode
        drag_uid = self._drag_uid
        self._drag_mode = None
        self._drag_uid = None
        self._press_pos = None
        self._last_move_pos = None
        if was_create:
            a, b = self._create_span(self._ms_from_x(pos.x()))
            if b - a >= _MIN_PIN_MS:
                self.range_create_finished.emit(a, b)
            else:
                self.range_create_cancelled.emit()
        elif was_scrub:
            self.scrub_ended.emit(self.value())
        elif mode and mode.startswith("pin"):
            if mode in ("pin_in", "pin_out") and drag_uid is not None:
                pin = next((p for p in self._pins if p.uid == drag_uid), None)
                if pin is not None:
                    edge = pin.in_ms if mode == "pin_in" else pin.out_ms
                    self._emit_trim_seek(edge, force=True)
            self.pin_changed.emit()
        event.accept()

    def cancel_active_drag(self) -> bool:
        """Cancel an in-progress scrubber gesture without committing (Esc)."""
        if not self._dragging:
            return False
        was_create = self._drag_mode == "create"
        was_pin = bool(self._drag_mode and self._drag_mode.startswith("pin"))
        drag_uid = self._drag_uid
        origin_in = self._drag_origin_in
        origin_out = self._drag_origin_out
        self._dwell.stop()
        self._dragging = False
        self._precision = False
        self._drag_mode = None
        self._drag_uid = None
        self._press_pos = None
        self._last_move_pos = None
        if was_create:
            self.range_create_cancelled.emit()
        elif was_pin and drag_uid is not None:
            pin = next((p for p in self._pins if p.uid == drag_uid), None)
            if pin is not None:
                pin.in_ms = origin_in
                pin.out_ms = origin_out
            self.update()
        return True


class MainWindow(QMainWindow):
    def __init__(
        self,
        catalog: Catalog,
        catalog_path: Path,
        *,
        created_new: bool = False,
    ) -> None:
        super().__init__()
        self.catalog = catalog
        self.catalog_path = catalog_path
        self.created_new = created_new
        self.items: list[MediaItem] = []
        self.index = 0
        self._notes_dirty = False
        self._notes: list[str] = []
        self._note_edit_index: int | None = None
        self._scan_worker: ScanWorker | None = None
        self._encode_worker: EncodeWorker | None = None
        self._crop_worker: CropAllWorker | None = None
        self._open_export_folder: Path | None = None
        self._write_resolve_csv = True
        self._handoff_csv_dir: Path | None = None
        self._handoff_csv_encode = False
        self._job_label = ""
        self._job_started: float | None = None
        self._peaks_worker: PeaksWorker | None = None
        self._peaks_orphans: set[PeaksWorker] = set()
        self._peaks_token: str | None = None
        self._peaks_start_frac = 0.0
        self._peaks_end_frac = 1.0
        self._play_token = 0
        self._advance_token = 0
        self._selection_hint_count = 0

        self._pins: list[Pin] = []
        self._pin_parent_id: int | None = None
        self._selected_pin_uid: int | None = None
        self._pin_click_was_reselect = False
        self._next_pin_uid = 1
        self._provisional: Provisional | None = None
        self._io_anchor: str | None = None  # "in" | "out" while I/O provisional open
        self._source_length_ms = 0
        self._crop_kind: str = "av"  # av | audio for next Shift+drag
        self._drafts_locked = False  # True while CropWorker owns crop_selections
        self._playback_rate = 1.0  # session-sticky; cycles via - / =
        self._caption_cues: list[Cue] = []
        self._caption_source_id: int | None = None  # caption row cues came from
        self._linked_play_id: int | None = None  # A/V target when viewing caption
        self._immersive = False
        self._immersive_root_sizes: list[int] | None = None
        self._immersive_deck_sizes: list[int] | None = None
        self._immersive_edge_by_widget: dict[QWidget, str] = {}
        self._immersive_edge_drag: str | None = None
        self._immersive_edge_origin: QPoint | None = None
        self._immersive_edge_exited = False
        self._splitter_guard = False

        self.setWindowTitle(f"Triage — {project_display_name(catalog_path)}")
        self.resize(1280, 860)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(self.on_filter_changed)

        self._build_menu()
        self._build_toolbar()
        self._build_ui()
        self._apply_deck_style()
        self.setAcceptDrops(True)

        self.setStatusBar(QStatusBar(self))
        self.job_progress = QProgressBar()
        self.job_progress.setMaximumWidth(220)
        self.job_progress.setTextVisible(True)
        self.job_progress.setVisible(False)
        self.statusBar().addPermanentWidget(self.job_progress)
        self.taskbar = TaskbarProgress()
        self.taskbar.attach(self)
        self.btn_cancel_job = QPushButton("Cancel job")
        self.btn_cancel_job.setEnabled(False)
        self.btn_cancel_job.setVisible(False)
        self.btn_cancel_job.clicked.connect(self._cancel_active_job)
        self.statusBar().addPermanentWidget(self.btn_cancel_job)
        pending_err = getattr(self, "_pending_player_error", None)
        if pending_err:
            self.statusBar().showMessage(pending_err, 10000)
            self._pending_player_error = None
        QApplication.instance().installEventFilter(self)
        self._restore_session()
        self.reload_items(keep_id=self._session_clip_id)
        QTimer.singleShot(0, self._focus_playlist_if_ready)
        self._refresh_setup_banners()
        self._update_chrome()
        if self.created_new:
            QTimer.singleShot(
                0,
                lambda: self.statusBar().showMessage(
                    "New catalog — drop folders or files on the Stack, or Add media",
                    12000,
                ),
            )

    def _apply_deck_style(self) -> None:
        self.setStyleSheet(
            """
            QPushButton#transportBtn {
                min-width: 40px;
                min-height: 28px;
                padding: 2px 8px;
                font-size: 20px;
                font-weight: bold;
            }
            QPushButton#rateBtn {
                min-width: 58px;
                max-width: 102px;
                min-height: 40px;
                padding: 3px 6px;
                font-weight: bold;
            }
            QPushButton#kindBtn {
                min-width: 52px;
                min-height: 40px;
                padding: 2px 6px;
                font-weight: bold;
            }
            QPushButton#kindBtn:checked {
                background-color: #2d6a4f;
                color: white;
                border: 1px solid #1b4332;
            }
            QLabel#cropModeChip {
                font-weight: bold;
                padding: 4px 10px;
                color: white;
                background: #6b5b2e;
                border-radius: 2px;
            }
            QToolButton#contextChip {
                font-weight: bold;
                padding: 4px 10px;
                color: #eee;
                background: #3a4048;
                border: none;
                border-radius: 2px;
            }
            QToolButton#contextChip:checked {
                background: #2d6a4f;
                color: white;
            }
            QFrame#contextOverlay {
                background-color: rgba(18, 20, 24, 220);
                border-radius: 4px;
            }
            QLabel#rateChip {
                font-weight: bold;
                padding: 2px 8px;
                color: #222;
                background: #d8d8d0;
                border-radius: 2px;
                min-width: 36px;
            }
            QToolButton#exportFilesBtn {
                padding: 4px 12px;
                font-weight: bold;
            }
            """
        )

    def _build_menu(self) -> None:
        file_menu = self.menuBar().addMenu("&File")

        self.act_add_folder = QAction("Add &Media Folder…", self)
        self.act_add_folder.setShortcut(QKeySequence("Ctrl+Shift+I"))
        self.act_add_folder.triggered.connect(self.add_folder)
        file_menu.addAction(self.act_add_folder)

        self.act_add_files = QAction("Add Media &Files…", self)
        self.act_add_files.setShortcut(QKeySequence("Ctrl+I"))
        self.act_add_files.triggered.connect(self.add_files)
        file_menu.addAction(self.act_add_files)

        file_menu.addSeparator()

        act_export_files = QAction("Export &selects…", self)
        act_export_files.triggered.connect(lambda: self.export_files())
        file_menu.addAction(act_export_files)
        self._batch_actions = (act_export_files,)

        lists_menu = file_menu.addMenu("&Advanced")
        act_remove_offline = QAction("Remove &offline from catalog…", self)
        act_remove_offline.triggered.connect(self.remove_offline)
        lists_menu.addAction(act_remove_offline)
        lists_menu.addSeparator()

        act_export_csv = QAction("&CSV…", self)
        act_export_csv.triggered.connect(lambda: self.export_data("csv"))
        lists_menu.addAction(act_export_csv)

        act_export_json = QAction("&JSON…", self)
        act_export_json.triggered.connect(lambda: self.export_data("json"))
        lists_menu.addAction(act_export_json)

        act_export_paths = QAction("Hero+Keep &Paths…", self)
        act_export_paths.triggered.connect(lambda: self.export_data("paths"))
        lists_menu.addAction(act_export_paths)

        act_export_edl = QAction("&EDL (approximate)…", self)
        act_export_edl.triggered.connect(lambda: self.export_data("edl"))
        lists_menu.addAction(act_export_edl)

        file_menu.addSeparator()

        act_new = QAction("&New catalog…", self)
        act_new.triggered.connect(self.new_catalog_dialog)
        file_menu.addAction(act_new)

        act_open = QAction("&Open catalog…", self)
        act_open.triggered.connect(self.open_catalog_dialog)
        file_menu.addAction(act_open)

        self._recent_menu = file_menu.addMenu("Open &Recent")
        self._rebuild_recent_menu()

        file_menu.addSeparator()

        act_folders = QAction("&Media and Export Settings…", self)
        act_folders.triggered.connect(self.edit_project_folders)
        file_menu.addAction(act_folders)

        act_backup = QAction("&Back up catalog…", self)
        act_backup.triggered.connect(self.backup_catalog)
        file_menu.addAction(act_backup)

        act_reset = QAction("&Reset triage…", self)
        act_reset.triggered.connect(self.reset_project_triage)
        file_menu.addAction(act_reset)

        file_menu.addSeparator()
        act_quit = QAction("&Quit", self)
        act_quit.triggered.connect(self.close)
        file_menu.addAction(act_quit)

        help_menu = self.menuBar().addMenu("&Help")
        act_vlc = QAction("&VLC setup…", self)
        act_vlc.triggered.connect(self.show_vlc_setup)
        help_menu.addAction(act_vlc)
        act_ffmpeg = QAction("&FFmpeg setup…", self)
        act_ffmpeg.triggered.connect(self.show_ffmpeg_setup)
        help_menu.addAction(act_ffmpeg)
        act_keys = QAction("&Keyboard Shortcuts", self)
        act_keys.triggered.connect(self.show_shortcuts)
        help_menu.addAction(act_keys)
        act_about = QAction("&About", self)
        act_about.triggered.connect(self.show_about)
        help_menu.addAction(act_about)

    def _build_toolbar(self) -> None:
        tb = QToolBar("Main")
        tb.setMovable(False)
        self.addToolBar(tb)

        self.btn_export_files = QToolButton()
        self.btn_export_files.setObjectName("exportFilesBtn")
        self.btn_export_files.setText("Export selects")
        self.btn_export_files.clicked.connect(lambda: self.export_files())
        tb.addWidget(self.btn_export_files)

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        tb.addWidget(spacer)

        self.counts_label = QLabel("")
        self.counts_label.setStyleSheet("color: #555; padding-right: 8px;")
        tb.addWidget(self.counts_label)

    def _build_ui(self) -> None:
        shell = QWidget()
        self.setCentralWidget(shell)
        shell_layout = QVBoxLayout(shell)
        shell_layout.setContentsMargins(0, 0, 0, 0)
        shell_layout.setSpacing(0)

        self._setup_banner_host = QWidget()
        self._setup_banner_layout = QVBoxLayout(self._setup_banner_host)
        self._setup_banner_layout.setContentsMargins(8, 8, 8, 0)
        self._setup_banner_layout.setSpacing(4)
        shell_layout.addWidget(self._setup_banner_host)

        self._root_splitter = QSplitter(Qt.Horizontal)
        self._root_splitter.setObjectName("rootSplitter")
        self._root_splitter.setChildrenCollapsible(True)
        self._root_splitter.setHandleWidth(6)
        shell_layout.addWidget(self._root_splitter, stretch=1)

        # --- Stack (left): filters above filmstrip ---
        stack = QFrame()
        self._stack_column = stack
        stack.setObjectName("stackColumn")
        stack.setMinimumWidth(120)
        stack_layout = QVBoxLayout(stack)
        stack_layout.setContentsMargins(8, 8, 8, 8)
        stack_layout.setSpacing(6)

        stack_header = QWidget()
        stack_header_row = QHBoxLayout(stack_header)
        stack_header_row.setContentsMargins(0, 0, 0, 0)
        stack_header_row.setSpacing(6)
        stack_heading = QLabel("Stack")
        stack_heading.setStyleSheet("font-weight: bold; color: #ddd;")
        stack_header_row.addWidget(stack_heading)
        stack_header_row.addStretch(1)

        self.btn_add_media = QToolButton()
        self.btn_add_media.setObjectName("addMediaBtn")
        self.btn_add_media.setText("Add media")
        self.btn_add_media.setPopupMode(QToolButton.MenuButtonPopup)
        self.btn_add_media.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.btn_add_media.clicked.connect(self.add_folder)
        add_menu = QMenu(self.btn_add_media)
        add_menu.addAction(self.act_add_folder)
        add_menu.addAction(self.act_add_files)
        add_menu.addSeparator()
        drop_hint = add_menu.addAction("Or drop files and folders on the Stack")
        drop_hint.setEnabled(False)
        self.btn_add_media.setMenu(add_menu)
        stack_header_row.addWidget(self.btn_add_media)
        stack_layout.addWidget(stack_header)

        self.filter_combo = QComboBox()
        self.filter_combo.addItem("All", "all")
        self.filter_combo.addItem("Unreviewed", "unreviewed")
        self.filter_combo.addItem("Hero", "hero")
        self.filter_combo.addItem("Keep", "keep")
        self.filter_combo.addItem("Ignore", "skip")
        self.filter_combo.addItem("Hero + Keep", "selects")
        self.filter_combo.addItem("Processed (has crops)", "processed")
        self.filter_combo.addItem("Not encoded", "no_receipt")
        self.filter_combo.currentIndexChanged.connect(self.on_filter_changed)
        stack_layout.addWidget(self.filter_combo)

        self.kind_combo = QComboBox()
        self.kind_combo.addItem("All kinds", "all")
        self.kind_combo.addItem("Video + Audio", "av")
        self.kind_combo.addItem("Video", "video")
        self.kind_combo.addItem("Audio", "audio")
        self.kind_combo.addItem("Images", "image")
        self.kind_combo.addItem("Captions", "caption")
        self.kind_combo.currentIndexChanged.connect(self.on_filter_changed)
        stack_layout.addWidget(self.kind_combo)

        self.order_combo = QComboBox()
        for label, key in (
            ("Date (oldest first)", "date_asc"),
            ("Date (newest first)", "date_desc"),
            ("Name (A–Z)", "name_asc"),
            ("Name (Z–A)", "name_desc"),
            ("Duration (shortest)", "duration_asc"),
            ("Duration (longest)", "duration_desc"),
            ("Status (unreviewed first)", "status_asc"),
            ("Status (ignore first)", "status_desc"),
            ("Recently updated", "updated_desc"),
            ("Least recently updated", "updated_asc"),
        ):
            self.order_combo.addItem(label, key)
        self.order_combo.currentIndexChanged.connect(self.on_filter_changed)
        stack_layout.addWidget(self.order_combo)

        self.hide_skip = QCheckBox("Hide Ignored")
        self.hide_skip.setChecked(True)
        self.hide_skip.stateChanged.connect(self.on_filter_changed)
        stack_layout.addWidget(self.hide_skip)

        self.hide_processed = QCheckBox("Hide Processed")
        self.hide_processed.setChecked(False)
        self.hide_processed.stateChanged.connect(self.on_filter_changed)
        stack_layout.addWidget(self.hide_processed)

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search filename, notes, path…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._on_search_text_changed)
        self.search_edit.returnPressed.connect(self.on_filter_changed)
        stack_layout.addWidget(self.search_edit)

        self.filmstrip = MediaFilmstrip()
        self.filmstrip.set_cache_dir(self.catalog_path.parent)
        self.filmstrip.index_activated.connect(self._on_filmstrip_index)
        self.filmstrip.selection_changed.connect(self._on_filmstrip_selection)
        self.filmstrip.list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.filmstrip.list.customContextMenuRequested.connect(
            self._filmstrip_context_menu
        )
        self.filmstrip_panel = CollapsiblePanel(
            "Clips",
            self.filmstrip,
            settings_key="filmstrip",
            expanded=True,
            vertical_handle=True,
        )
        self.filmstrip_panel.toggled.connect(self._on_filmstrip_toggled)
        stack_layout.addWidget(self.filmstrip_panel, stretch=1)

        from triage.resources import resource_dir

        tick_path = resource_dir() / "checkbox_tick.svg"
        tick_url = tick_path.resolve().as_posix()

        stack.setStyleSheet(
            f"""
            QFrame#stackColumn {{
                background-color: #2b2b2b;
                border-right: 1px solid #1a1a1a;
            }}
            QFrame#stackColumn[dropTarget="true"] {{
                border: 2px dashed #95d5b2;
            }}
            QFrame#stackColumn QLabel {{ color: #c8c8c8; }}
            QFrame#stackColumn QCheckBox {{
                color: #c8c8c8;
                spacing: 6px;
            }}
            QFrame#stackColumn QCheckBox::indicator {{
                width: 13px;
                height: 13px;
                border: 1px solid #666;
                border-radius: 2px;
                background-color: #2a2a2a;
            }}
            QFrame#stackColumn QCheckBox::indicator:checked {{
                border: 1px solid #95d5b2;
                background-color: #2d6a4f;
                image: url("{tick_url}");
            }}
            QFrame#stackColumn QCheckBox::indicator:hover {{
                border: 1px solid #888;
            }}
            QFrame#stackColumn QCheckBox::indicator:checked:hover {{
                border: 1px solid #b7e4c7;
                background-color: #40916c;
            }}
            QFrame#stackColumn QComboBox, QFrame#stackColumn QLineEdit {{
                background-color: #3a3a3a;
                color: #eee;
                border: 1px solid #555;
                padding: 3px;
                selection-background-color: #2d6a4f;
            }}
            QFrame#stackColumn QToolButton {{
                color: #ddd;
                background: transparent;
            }}
            QFrame#stackColumn QToolButton#addMediaBtn {{
                color: #eee;
                background: #3a3a3a;
                border: 1px solid #555;
                padding: 3px 8px;
                border-radius: 3px;
            }}
            QFrame#stackColumn QToolButton#addMediaBtn:hover {{
                border: 1px solid #888;
                background: #444;
            }}
            QFrame#stackColumn QToolButton#addMediaBtn::menu-button {{
                border: none;
                width: 16px;
            }}
            """
        )
        self._root_splitter.addWidget(stack)

        # --- Deck (center): preview is the stage ---
        main = QWidget()
        layout = QVBoxLayout(main)
        layout.setContentsMargins(8, 4, 8, 4)
        layout.setSpacing(2)
        self._root_splitter.addWidget(main)
        self._root_splitter.setStretchFactor(0, 0)
        self._root_splitter.setStretchFactor(1, 1)

        title_block = QWidget()
        title_col = QVBoxLayout(title_block)
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(0)
        self.title_label = QLabel("No clips")
        self.title_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        font = self.title_label.font()
        font.setPointSize(10)
        font.setBold(True)
        self.title_label.setFont(font)
        title_col.addWidget(self.title_label)

        self.meta_label = QLabel("")
        self.meta_label.setStyleSheet("color: #666; font-size: 11px;")
        self.meta_label.setWordWrap(False)
        title_col.addWidget(self.meta_label)
        layout.addWidget(title_block)

        self.missing_actions = QWidget()
        missing_row = QHBoxLayout(self.missing_actions)
        missing_row.setContentsMargins(0, 2, 0, 4)
        missing_row.setSpacing(8)
        self.missing_hint = QLabel(
            "File missing — reconnect the drive, or:"
        )
        self.missing_hint.setStyleSheet("color: #8a6a2a;")
        self.missing_hint.setWordWrap(True)
        missing_row.addWidget(self.missing_hint, stretch=1)
        self.btn_relink_missing = QPushButton("Files moved? Relink…")
        self.btn_relink_missing.clicked.connect(self._relink_current_missing)
        missing_row.addWidget(self.btn_relink_missing)
        self.missing_actions.hide()
        layout.addWidget(self.missing_actions)

        self.empty_actions = QWidget()
        empty_row = QHBoxLayout(self.empty_actions)
        empty_row.setContentsMargins(0, 2, 0, 4)
        empty_row.setSpacing(8)
        self.btn_empty_reset_filters = QPushButton("Reset filters")
        self.btn_empty_export_files = QPushButton("Export selects…")
        self.btn_empty_reset_filters.clicked.connect(self.reset_filters)
        self.btn_empty_export_files.clicked.connect(lambda: self.export_files())
        empty_row.addWidget(self.btn_empty_reset_filters)
        empty_row.addWidget(self.btn_empty_export_files)
        empty_row.addStretch(1)
        self.empty_actions.hide()
        layout.addWidget(self.empty_actions)

        self._deck_splitter = QSplitter(Qt.Vertical)
        self._deck_splitter.setChildrenCollapsible(True)
        self._deck_splitter.setHandleWidth(6)
        layout.addWidget(self._deck_splitter, stretch=1)

        self._preview_host = QWidget()
        self._preview_host.setObjectName("previewHost")
        preview_host_layout = QVBoxLayout(self._preview_host)
        preview_host_layout.setContentsMargins(0, 0, 0, 0)
        preview_host_layout.setSpacing(0)

        self.preview_stack = QStackedWidget()
        self.player = VlcPlayer()
        self.still_preview = StillPreview()
        self.caption_preview = QLabel("Caption sidecar")
        self.caption_preview.setAlignment(Qt.AlignCenter)
        self.caption_preview.setMinimumHeight(160)
        self.caption_preview.setStyleSheet(
            "background-color: #1a1a1a; color: #bbb; font-size: 14px;"
        )
        self.caption_preview.setWordWrap(True)
        self.preview_stack.addWidget(self.player)
        self.preview_stack.addWidget(self.still_preview)
        self.preview_stack.addWidget(self.caption_preview)
        self.preview_stack.setMinimumHeight(200)
        preview_host_layout.addWidget(self.preview_stack, stretch=1)

        self._overlay_bar = QWidget()
        self._overlay_bar.setObjectName("immersiveOverlay")
        self._overlay_bar.setVisible(False)
        overlay_layout = QVBoxLayout(self._overlay_bar)
        overlay_layout.setContentsMargins(6, 4, 6, 6)
        overlay_layout.setSpacing(4)
        self._overlay_bar.setStyleSheet(
            """
            QWidget#immersiveOverlay {
                background-color: rgba(18, 20, 24, 160);
            }
            """
        )
        preview_host_layout.addWidget(self._overlay_bar)
        # Grips before the filter: ChildAdded/Resize would re-enter before pin_list exists.
        self._install_immersive_edges()
        self._preview_host.installEventFilter(self)
        self._build_context_overlay()
        self._deck_splitter.addWidget(self._preview_host)
        self._pending_player_error = self.player.error or None

        self._bottom_chrome = QWidget()
        bottom_layout = QVBoxLayout(self._bottom_chrome)
        bottom_layout.setContentsMargins(0, 0, 0, 0)
        bottom_layout.setSpacing(4)

        self._scrub_row_widget = QWidget()
        scrub_row = QHBoxLayout(self._scrub_row_widget)
        scrub_row.setContentsMargins(0, 0, 0, 0)
        scrub_row.setSpacing(6)
        self.kind_toggle = QWidget()
        kind_layout = QVBoxLayout(self.kind_toggle)
        kind_layout.setContentsMargins(0, 0, 0, 0)
        kind_layout.setSpacing(2)
        self.btn_kind_video = QPushButton("Video\nV")
        self.btn_kind_audio = QPushButton("Audio\nA")
        self.btn_kind_video.setObjectName("kindBtn")
        self.btn_kind_audio.setObjectName("kindBtn")
        self.btn_kind_video.setCheckable(True)
        self.btn_kind_audio.setCheckable(True)
        self.btn_kind_video.setChecked(True)
        _no_space_steal(self.btn_kind_video)
        _no_space_steal(self.btn_kind_audio)
        self.btn_kind_video.clicked.connect(lambda: self._set_crop_kind("av"))
        self.btn_kind_audio.clicked.connect(lambda: self._set_crop_kind("audio"))
        kind_layout.addWidget(self.btn_kind_video)
        kind_layout.addWidget(self.btn_kind_audio)
        scrub_row.addWidget(self.kind_toggle)

        self.scrubber = PrecisionScrubber()
        self.scrubber.scrub_started.connect(self._on_scrub_started)
        self.scrubber.scrub_moved.connect(self._on_scrub_moved)
        self.scrubber.scrub_ended.connect(self._on_scrub_ended)
        self.scrubber.pin_selected.connect(self._on_pin_selected)
        self.scrubber.pin_changed.connect(self._on_pin_changed)
        self.scrubber.trim_seek.connect(self._on_trim_seek)
        self.scrubber.range_create_started.connect(self._on_range_create_started)
        self.scrubber.range_create_moved.connect(self._on_range_create_moved)
        self.scrubber.range_create_finished.connect(self._on_range_create_finished)
        self.scrubber.range_create_cancelled.connect(self._on_range_create_cancelled)
        scrub_row.addWidget(self.scrubber, stretch=1)

        self.rate_chip = QLabel("1×")
        self.rate_chip.setObjectName("rateChip")
        self.rate_chip.setAlignment(Qt.AlignCenter)
        self.rate_chip.setVisible(False)
        scrub_row.addWidget(self.rate_chip)

        self.time_label = QLabel("0:00 / 0:00")
        self.time_label.setMinimumWidth(110)
        self.time_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        scrub_row.addWidget(self.time_label)
        bottom_layout.addWidget(self._scrub_row_widget)

        self.scrub_hint = QLabel("Shift+drag the bar, or I then O")
        self.scrub_hint.setObjectName("scrubHint")
        self.scrub_hint.setStyleSheet("color: #888; padding-left: 58px;")
        self.scrub_hint.setVisible(False)
        bottom_layout.addWidget(self.scrub_hint)

        self.player.position_changed.connect(self._on_player_position)
        self.player.surface_clicked.connect(self._on_video_surface_clicked)

        self._deck_controls_widget = QWidget()
        deck_controls = QHBoxLayout(self._deck_controls_widget)
        deck_controls.setContentsMargins(0, 0, 0, 0)
        deck_controls.setSpacing(4)
        self.btn_prev = QPushButton("←")
        self.btn_play = QPushButton("▶")
        self.btn_next = QPushButton("→")
        for btn in (self.btn_prev, self.btn_play, self.btn_next):
            btn.setObjectName("transportBtn")
            _no_space_steal(btn)
        self._sync_play_button()
        self.btn_prev.clicked.connect(self.on_previous)
        self.btn_next.clicked.connect(self.next_clip)
        self.btn_play.clicked.connect(self._toggle_play_pause)
        deck_controls.addWidget(self.btn_prev)
        deck_controls.addWidget(self.btn_play)
        deck_controls.addWidget(self.btn_next)
        deck_controls.addSpacing(12)

        self.btn_mark_in = QPushButton("In\nI")
        self.btn_mark_out = QPushButton("Out\nO")
        for btn in (self.btn_mark_in, self.btn_mark_out):
            btn.setObjectName("rateBtn")
            _no_space_steal(btn)
        self.btn_mark_in.clicked.connect(self._mark_in_at_playhead)
        self.btn_mark_out.clicked.connect(self._mark_out_at_playhead)
        deck_controls.addWidget(self.btn_mark_in)
        deck_controls.addWidget(self.btn_mark_out)
        deck_controls.addSpacing(12)

        self.btn_hero = QPushButton("Hero\nH")
        self.btn_keep = QPushButton("Keep\nK")
        self.btn_skip = QPushButton("Ignore\nX")
        self.btn_clear = QPushButton("Clear\nC")
        for btn in (self.btn_hero, self.btn_keep, self.btn_skip, self.btn_clear):
            btn.setObjectName("rateBtn")
            _no_space_steal(btn)
        self.btn_hero.clicked.connect(lambda: self._on_hero_keep("hero"))
        self.btn_keep.clicked.connect(lambda: self._on_hero_keep("keep"))
        self.btn_skip.clicked.connect(lambda: self.set_status("skip"))
        self.btn_clear.clicked.connect(self.clear_clip_triage)
        deck_controls.addWidget(self.btn_hero)
        deck_controls.addWidget(self.btn_keep)
        deck_controls.addWidget(self.btn_skip)
        deck_controls.addWidget(self.btn_clear)

        self.crop_mode_chip = QLabel("")
        self.crop_mode_chip.setObjectName("cropModeChip")
        self.crop_mode_chip.setAlignment(Qt.AlignCenter)
        self.crop_mode_chip.setVisible(False)
        deck_controls.addSpacing(8)
        deck_controls.addWidget(self.crop_mode_chip)

        self.context_chip = QToolButton()
        self.context_chip.setObjectName("contextChip")
        self.context_chip.setCheckable(True)
        self.context_chip.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.context_chip.setText("Notes")
        self.context_chip.setFocusPolicy(Qt.NoFocus)
        self.context_chip.toggled.connect(self._on_context_chip_toggled)
        deck_controls.addSpacing(8)
        deck_controls.addWidget(self.context_chip)

        self.status_badge = QLabel("")
        self.status_badge.setMinimumWidth(88)
        self.status_badge.setAlignment(Qt.AlignCenter)
        deck_controls.addSpacing(8)
        deck_controls.addWidget(self.status_badge)
        deck_controls.addStretch(1)
        bottom_layout.addWidget(self._deck_controls_widget)

        self.caption_chrome = QWidget()
        cap_layout = QVBoxLayout(self.caption_chrome)
        cap_layout.setContentsMargins(0, 0, 0, 0)
        cap_row = QHBoxLayout()
        self.caption_link_label = QLabel("")
        self.caption_link_label.setStyleSheet("color: #555;")
        cap_row.addWidget(self.caption_link_label, stretch=1)
        self.btn_link_caption = QPushButton("Link to clip…")
        self.btn_link_caption.clicked.connect(self._link_caption_dialog)
        cap_row.addWidget(self.btn_link_caption)
        self.btn_pins_from_cues = QPushButton("Crops from cues")
        self.btn_pins_from_cues.clicked.connect(self._pins_from_selected_cues)
        cap_row.addWidget(self.btn_pins_from_cues)
        cap_layout.addLayout(cap_row)

        self.cue_list = QListWidget()
        self.cue_list.setMaximumHeight(120)
        self.cue_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.cue_list.itemActivated.connect(self._on_cue_activated)
        self.cue_list.itemClicked.connect(self._on_cue_activated)
        self.cue_list.itemSelectionChanged.connect(
            lambda: self._update_caption_chrome_buttons()
        )
        cap_layout.addWidget(self.cue_list)
        self.caption_panel = CollapsiblePanel(
            "Captions",
            self.caption_chrome,
            settings_key="deck_captions",
            expanded=False,
        )
        bottom_layout.addWidget(self.caption_panel)
        self.caption_panel.setVisible(False)

        self._deck_splitter.addWidget(self._bottom_chrome)
        self._deck_splitter.setStretchFactor(0, 1)
        self._deck_splitter.setStretchFactor(1, 0)
        self._deck_splitter.splitterMoved.connect(self._on_deck_splitter_moved)
        self._root_splitter.splitterMoved.connect(self._on_root_splitter_moved)

        self._restore_splitter_sizes()
        self._restore_context_overlay()

        if not self.filmstrip_panel.is_expanded():
            self._on_filmstrip_toggled(False)

        self._drop_hover = False
        self._drop_overlay = QLabel(shell)
        self._drop_overlay.setObjectName("dropOverlay")
        self._drop_overlay.setAlignment(Qt.AlignCenter)
        self._drop_overlay.setWordWrap(True)
        self._drop_overlay.setText("Add to catalog — sources stay in place")
        self._drop_overlay.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._drop_overlay.setAttribute(Qt.WA_StyledBackground, True)
        self._drop_overlay.setStyleSheet(
            """
            QLabel#dropOverlay {
                background: rgba(20, 28, 24, 200);
                color: #e8f5e9;
                font-size: 18px;
                font-weight: bold;
                border: 3px dashed #95d5b2;
            }
            """
        )
        self._drop_overlay.hide()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_drop_overlay_geometry()

    def _sync_drop_overlay_geometry(self) -> None:
        overlay = getattr(self, "_drop_overlay", None)
        shell = self.centralWidget()
        if overlay is None or shell is None:
            return
        overlay.setGeometry(shell.rect())

    def _set_drop_hover(self, active: bool) -> None:
        if getattr(self, "_drop_hover", False) == active:
            return
        self._drop_hover = active
        stack = getattr(self, "_stack_column", None)
        if stack is not None:
            stack.setProperty("dropTarget", active)
            style = stack.style()
            style.unpolish(stack)
            style.polish(stack)
            stack.update()
        overlay = getattr(self, "_drop_overlay", None)
        if overlay is not None:
            if active:
                self._sync_drop_overlay_geometry()
                overlay.raise_()
                overlay.show()
            else:
                overlay.hide()

    def _on_search_text_changed(self, _text: str) -> None:
        self._search_timer.start()

    def _focus_is_filmstrip(self) -> bool:
        focus = QApplication.focusWidget()
        return focus is self.filmstrip.list

    def _hotkeys_suppressed(self, key: int) -> bool:
        """True when global triage hotkeys should not steal this key from focus."""
        focus = QApplication.focusWidget()
        if focus is None:
            return False
        if isinstance(focus, (QLineEdit, QTextEdit, QAbstractSpinBox)):
            return True
        if isinstance(focus, QComboBox):
            view = focus.view()
            if view is not None and view.isVisible():
                return True
            return False  # popup closed: ↑/↓ navigate the stack
        if key == Qt.Key_Space and isinstance(focus, QAbstractButton):
            return True  # Space clicks a focused button; on the stack it play/pauses
        return False

    def _focus_playlist_if_ready(self) -> None:
        """Focus the stack list when clips exist and the user is not typing."""
        if not self.items:
            return
        focus = QApplication.focusWidget()
        if isinstance(focus, (QLineEdit, QTextEdit)):
            return
        self.filmstrip.focus_list()

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        # Filters can fire while _build_ui is still wiring; never raise into Qt ctors.
        preview_host = getattr(self, "_preview_host", None)
        if preview_host is not None and obj is preview_host and event.type() == QEvent.Resize:
            self._layout_context_overlay()
            self._layout_immersive_edges()
            return False
        edges = getattr(self, "_immersive_edge_by_widget", None) or {}
        if obj in edges and self._handle_immersive_edge_event(obj, event):
            return True
        notes_list = getattr(self, "notes_list", None)
        if (
            notes_list is not None
            and obj is notes_list
            and event.type() == QEvent.Resize
        ):
            self._relayout_note_items()
        if not self.isActiveWindow():
            return super().eventFilter(obj, event)

        et = event.type()
        if et in (QEvent.KeyPress, QEvent.ShortcutOverride):
            if not hasattr(self, "scrubber") or not hasattr(self, "search_edit"):
                return super().eventFilter(obj, event)
            key = event.key()
            notes_edit = getattr(self, "notes_edit", None)
            if (
                notes_edit is not None
                and QApplication.focusWidget() is notes_edit
            ):
                handled_note = self._handle_notes_edit_key(et, event)
                if handled_note is not None:
                    return handled_note
            if self._hotkeys_suppressed(key):
                return super().eventFilter(obj, event)
            if et == QEvent.ShortcutOverride:
                if key == Qt.Key_Space:  # claim before a default button can arm it
                    cur = self.current_item()
                    caps = media_capabilities(cur) if cur is not None else None
                    if caps and caps.play:
                        event.accept()
                        return True
                if (
                    self._focus_is_filmstrip()
                    and key == Qt.Key_A
                    and event.modifiers() & Qt.ControlModifier
                ):
                    event.accept()
                    return True
                return super().eventFilter(obj, event)
            handled = True
            mods = event.modifiers()
            ctrl = bool(mods & Qt.ControlModifier)
            chord = bool(
                mods & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)
            )
            caps = None
            cur = self.current_item()
            if cur is not None:
                caps = media_capabilities(cur)
            if (
                self._focus_is_filmstrip()
                and key == Qt.Key_A
                and ctrl
            ):
                self.filmstrip.select_all()
            elif chord and key in _TRIAGE_LETTER_KEYS:
                handled = False
            elif key in (Qt.Key_Up, Qt.Key_Down) and self._focus_is_filmstrip():
                handled = False
            elif key == Qt.Key_Space:
                if event.isAutoRepeat():  # would toggle play then pause
                    handled = True
                elif caps and caps.play:
                    self._toggle_play_pause()
                else:
                    handled = False
            elif key == Qt.Key_Up:
                self.prev_clip()
            elif key in (Qt.Key_Down, Qt.Key_N):
                self.next_clip()
            elif key == Qt.Key_Left:
                if caps and caps.play:
                    self._seek_back_five_or_restart()
                else:
                    handled = False
            elif key == Qt.Key_Right:
                if caps and caps.play:
                    self.player.seek_relative(5)
                else:
                    handled = False
            elif key == Qt.Key_H:
                self._on_hero_keep("hero")
            elif key == Qt.Key_K:
                self._on_hero_keep("keep")
            elif key == Qt.Key_X:
                self.set_status("skip")
            elif key == Qt.Key_C:
                self.clear_clip_triage()
            elif key in (Qt.Key_Delete, Qt.Key_Backspace):
                notes_list = getattr(self, "notes_list", None)
                if notes_list is not None and QApplication.focusWidget() is notes_list:
                    self._remove_selected_note()
                elif self._selected_pin() is not None and self._can_pin():
                    self._remove_selected_pin()
                else:
                    handled = False
            elif key == Qt.Key_J:
                if caps and caps.play:
                    self.player.seek_relative(-5)
                else:
                    handled = False
            elif key == Qt.Key_L:
                if caps and caps.play:
                    self.player.seek_relative(5)
                else:
                    handled = False
            elif key == Qt.Key_Comma:
                if self._selected_pin() is not None and self._can_pin():
                    delta = -100 if ctrl else -1000
                    self._nudge_selected_pin(delta)
                elif caps and caps.play:
                    self.player.seek_relative(-1)
                else:
                    handled = False
            elif key == Qt.Key_Period:
                if self._selected_pin() is not None and self._can_pin():
                    delta = 100 if ctrl else 1000
                    self._nudge_selected_pin(delta)
                elif caps and caps.play:
                    self.player.seek_relative(1)
                else:
                    handled = False
            elif key == Qt.Key_I:
                if self._can_pin() and caps and caps.play:
                    self._mark_in_at_playhead()
                else:
                    handled = False
            elif key == Qt.Key_O:
                if self._can_pin() and caps and caps.play:
                    self._mark_out_at_playhead()
                else:
                    handled = False
            elif key in (Qt.Key_Minus, Qt.Key_Underscore):
                if caps and caps.play:
                    self._cycle_playback_rate(-1)
                else:
                    handled = False
            elif key in (Qt.Key_Equal, Qt.Key_Plus):
                if caps and caps.play:
                    self._cycle_playback_rate(1)
                else:
                    handled = False
            elif key == Qt.Key_V:
                if caps and caps.crop_av:
                    self._set_crop_kind("av")
                elif caps and caps.pin:
                    self.statusBar().showMessage(
                        "Audio sources: audio crops only", 3000
                    )
                else:
                    handled = False
            elif key == Qt.Key_A:
                if caps and caps.crop_audio:
                    self._set_crop_kind("audio")
                elif caps and caps.pin:
                    self.statusBar().showMessage(
                        "This clip has no audio — video crops only", 3000
                    )
                else:
                    handled = False
            elif key == Qt.Key_Escape:
                notes_edit = getattr(self, "notes_edit", None)
                editing_note = (
                    notes_edit is not None
                    and QApplication.focusWidget() is notes_edit
                )
                if self._immersive:
                    self._exit_immersive()
                    self.statusBar().showMessage("Exited immersive preview", 2000)
                elif self.scrubber.cancel_active_drag():
                    self._provisional = None
                    self._io_anchor = None
                    self.player.set_scrubbing(False)
                    self._refresh_pin_ui()
                    self.statusBar().showMessage("Crop mark cancelled", 2000)
                elif self._provisional is not None and self._can_pin():
                    self._provisional = None
                    self._io_anchor = None
                    self._refresh_pin_ui()
                    self.statusBar().showMessage("Crop mark cancelled", 2000)
                elif (
                    not editing_note
                    and getattr(self, "_context_overlay", None) is not None
                    and self._context_overlay.isVisible()
                ):
                    self._set_context_overlay_open(False)
                elif self._selected_pin_uid is not None and self._can_pin():
                    self._selected_pin_uid = None
                    self._refresh_pin_ui()
                    self.statusBar().showMessage("Crop deselected", 2000)
                elif self.search_edit.text():
                    self.search_edit.clear()
                elif self.search_edit.hasFocus():
                    self.search_edit.clearFocus()
                else:
                    handled = False
            else:
                handled = False
            if (
                not handled
                and self._focus_is_filmstrip()
                and key in _TRIAGE_LETTER_KEYS
                and not (
                    mods & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)
                )
            ):
                return True
            if handled:
                return True
        return super().eventFilter(obj, event)

    # --- Crops / Shift+drag create ---------------------------------------

    def _seek_back_five_or_restart(self) -> None:
        """Seek back 5s; restart from the segment start if under 5s in."""
        if self.player.get_display_time_ms() < 5000:
            self.player.restart()
            self._sync_play_button()
        else:
            self.player.seek_relative(-5)

    def _can_pin(self) -> bool:
        if self._drafts_locked:
            return False
        item = self.current_item()
        if not item or not item.available:
            return False
        return media_capabilities(item).pin

    def _source_has_audio(self) -> bool:
        """False only when probe says no audio; unknown (None) still allows audio crops."""
        item = self.current_item()
        if item is None:
            return False
        return media_capabilities(item).crop_audio

    def _timeline_length(self) -> int:
        if self._source_length_ms > 0:
            return self._source_length_ms
        length = self.player.get_file_length_ms()
        if length > 0:
            self._source_length_ms = length
            return length
        item = self.current_item()
        if item and item.duration_sec:
            return int(round(item.duration_sec * 1000))
        return 0

    def _set_crop_kind(self, kind: str) -> None:
        item = self.current_item()
        caps = media_capabilities(item) if item else None
        if kind == "audio" and not self._source_has_audio():
            self.statusBar().showMessage(
                "This clip has no audio — video crops only", 3000
            )
            kind = "av"
        if kind == "av" and caps is not None and not caps.crop_av:
            self.statusBar().showMessage(
                "Audio sources: audio crops only", 3000
            )
            kind = "audio"
        self._crop_kind = "audio" if kind == "audio" else "av"
        self.btn_kind_video.blockSignals(True)
        self.btn_kind_audio.blockSignals(True)
        self.btn_kind_video.setChecked(self._crop_kind == "av")
        self.btn_kind_audio.setChecked(self._crop_kind == "audio")
        self.btn_kind_video.blockSignals(False)
        self.btn_kind_audio.blockSignals(False)
        self.statusBar().showMessage(
            f"Next Shift+drag → {_kind_label(self._crop_kind)} crop", 2500
        )

    def _on_range_create_started(self, origin_ms: int) -> None:
        if not self._can_pin():
            return
        self._io_anchor = None
        self._provisional = Provisional(
            kind=self._crop_kind,
            in_ms=origin_ms,
            out_ms=min(self._timeline_length() or origin_ms + 1, origin_ms + 1),
        )
        self._refresh_pin_ui()

    def _on_range_create_moved(self, in_ms: int, out_ms: int) -> None:
        if self._provisional is None:
            if not self._can_pin():
                return
            self._provisional = Provisional(kind=self._crop_kind, in_ms=in_ms, out_ms=out_ms)
        else:
            self._provisional.in_ms = in_ms
            self._provisional.out_ms = out_ms
        self._refresh_pin_ui()

    def _on_range_create_finished(self, in_ms: int, out_ms: int) -> None:
        kind = self._provisional.kind if self._provisional else self._crop_kind
        self._provisional = None
        self._io_anchor = None
        self._add_pin(in_ms, out_ms, kind=kind, status="keep")
        self.statusBar().showMessage(
            f"Added {_kind_label(kind)} crop {_fmt_clock(in_ms)}–{_fmt_clock(out_ms)}",
            4000,
        )

    def _on_range_create_cancelled(self) -> None:
        self._provisional = None
        self._io_anchor = None
        self._refresh_pin_ui()
        self.statusBar().showMessage("Crop mark cancelled (drag a longer range)", 2500)

    def _playhead_ms(self) -> int:
        """Timeline playhead in ms (segment-local when clamped)."""
        return max(0, int(self.player.get_display_time_ms()))

    def _mark_in_at_playhead(self) -> None:
        if not self._can_pin():
            return
        length = self._timeline_length()
        if length <= 0:
            return
        t = min(self._playhead_ms(), max(0, length - _MIN_PIN_MS))
        if self._provisional is None:
            out = min(length, t + _MIN_PIN_MS)
            self._provisional = Provisional(kind=self._crop_kind, in_ms=t, out_ms=out)
            self._io_anchor = "in"
            self._selected_pin_uid = None
            self._refresh_pin_ui()
            self.statusBar().showMessage(
                f"In {_fmt_clock(t)} — press O to set out", 3000
            )
            return
        self._provisional.in_ms = max(0, min(t, self._provisional.out_ms - _MIN_PIN_MS))
        if self._io_anchor == "out":
            self._commit_io_provisional()
            return
        self._io_anchor = "in"
        self._refresh_pin_ui()
        self.statusBar().showMessage(
            f"In {_fmt_clock(self._provisional.in_ms)} — press O to set out", 3000
        )

    def _mark_out_at_playhead(self) -> None:
        if not self._can_pin():
            return
        length = self._timeline_length()
        if length <= 0:
            return
        t = max(_MIN_PIN_MS, min(self._playhead_ms(), length))
        if self._provisional is None:
            inn = max(0, t - _MIN_PIN_MS)
            self._provisional = Provisional(kind=self._crop_kind, in_ms=inn, out_ms=t)
            self._io_anchor = "out"
            self._selected_pin_uid = None
            self._refresh_pin_ui()
            self.statusBar().showMessage(
                f"Out {_fmt_clock(t)} — press I to set in", 3000
            )
            return
        self._provisional.out_ms = min(
            length, max(t, self._provisional.in_ms + _MIN_PIN_MS)
        )
        if self._io_anchor == "in":
            self._commit_io_provisional()
            return
        self._io_anchor = "out"
        self._refresh_pin_ui()
        self.statusBar().showMessage(
            f"Out {_fmt_clock(self._provisional.out_ms)} — press I to set in", 3000
        )

    def _commit_io_provisional(self) -> None:
        if self._provisional is None:
            return
        inn = self._provisional.in_ms
        out = self._provisional.out_ms
        kind = self._provisional.kind
        self._provisional = None
        self._io_anchor = None
        if out - inn < _MIN_PIN_MS:
            self._refresh_pin_ui()
            self.statusBar().showMessage("Crop too short — mark a longer range", 2500)
            return
        self._add_pin(inn, out, kind=kind, status="keep")
        self.statusBar().showMessage(
            f"Added {_kind_label(kind)} crop {_fmt_clock(inn)}–{_fmt_clock(out)}",
            4000,
        )

    def _nudge_selected_pin(self, delta_ms: int) -> None:
        if self._drafts_locked:
            self.statusBar().showMessage("Selections locked while a crop job runs", 3000)
            return
        pin = self._selected_pin()
        if pin is None or not self._can_pin():
            return
        length = self._timeline_length()
        if length <= 0:
            return
        t = self._playhead_ms()
        edit_in = abs(t - pin.in_ms) <= abs(t - pin.out_ms)
        if edit_in:
            pin.in_ms = max(0, min(pin.in_ms + delta_ms, pin.out_ms - _MIN_PIN_MS))
            edge = pin.in_ms
        else:
            pin.out_ms = min(length, max(pin.out_ms + delta_ms, pin.in_ms + _MIN_PIN_MS))
            edge = pin.out_ms
        self._persist_draft_pins()
        self._refresh_pin_ui()
        self.player.seek_ms(edge)
        self.scrubber.set_time_ms(edge)
        which = "in" if edit_in else "out"
        self.statusBar().showMessage(
            f"Crop {which} → {_fmt_clock(edge)}", 2000
        )

    def _add_pin(
        self, in_ms: int, out_ms: int, *, kind: str, status: str = "keep"
    ) -> None:
        item = self.current_item()
        if not item:
            return
        if kind == "audio" and not self._source_has_audio():
            self.statusBar().showMessage(
                "This clip has no audio — marked as video crop", 3000
            )
            kind = "av"
        a, b = (in_ms, out_ms) if out_ms >= in_ms else (out_ms, in_ms)
        if b - a < _MIN_PIN_MS:
            return
        self._pin_parent_id = item.id
        uid = self._next_pin_uid
        self._next_pin_uid += 1
        self._pins.append(Pin(a, b, status=status, kind=kind, uid=uid))
        self._selected_pin_uid = uid
        self._persist_draft_pins()
        self._refresh_pin_ui()

    def clear_pins(self) -> None:
        """User-facing clear: wipe memory and draft rows for this parent."""
        if self._drafts_locked:
            self.statusBar().showMessage("Selections locked while a crop job runs", 3000)
            return
        if not self._pins:
            return
        n = len(self._pins)
        answer = QMessageBox.question(
            self,
            "Clear selections",
            f"Remove all {n} crop selection(s) on this clip?\n"
            "Clip rating is left unchanged.\n"
            "Cropped files on disk are not deleted.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        self._wipe_draft_pins()
        self._refresh_pin_ui()
        self.statusBar().showMessage("Selections cleared", 2500)

    def clear_clip_triage(self) -> None:
        """Clear mark and all crop selections on the current clip (hotkey C)."""
        if self._drafts_locked:
            self.statusBar().showMessage("Selections locked while a crop job runs", 3000)
            return
        item = self.current_item()
        if not item:
            return
        has_mark = item.status != "unreviewed"
        n_pins = len(self._pins)
        if not has_mark and n_pins == 0:
            self.statusBar().showMessage("Nothing to clear on this clip", 2000)
            return
        bits: list[str] = []
        if has_mark:
            bits.append(f"rating ({_status_label(item.status)})")
        if n_pins:
            bits.append(f"{n_pins} crop selection(s)")
        answer = QMessageBox.question(
            self,
            "Clear clip",
            "Clear " + " and ".join(bits) + " on this clip?\n"
            "Media files are not deleted.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        if n_pins:
            self._wipe_draft_pins()
            self._refresh_pin_ui()
        if has_mark:
            if not self._guard_catalog_write(silent=True):
                return
            self._flush_notes()
            self.catalog.set_status(item.id, "unreviewed")
            item.status = "unreviewed"
            self._apply_status_chrome(item)
            if not self._item_matches_filter(item):
                del self.items[self.index]
                if self.index >= len(self.items):
                    self.index = max(0, len(self.items) - 1)
                self.filmstrip.set_items(self.items, self.index)
                self.show_current()
                return
            self.filmstrip.update_item_at(self.index, item)
            self._update_chrome()
        else:
            self._update_chrome()
        self.statusBar().showMessage("Clip cleared", 2500)

    def _wipe_draft_pins(self) -> None:
        parent_id = self._pin_parent_id
        self._clear_pins_memory()
        if parent_id is not None:
            try:
                self.catalog.clear_crop_selections(parent_id)
            except Exception:  # noqa: BLE001
                pass
            self._refresh_filmstrip_draft_accents(parent_id)

    def _clear_pins_memory(self) -> None:
        self._pins.clear()
        self._selected_pin_uid = None
        self._pin_parent_id = None
        self._provisional = None
        self._io_anchor = None

    def _remove_selected_pin(self) -> None:
        if self._drafts_locked:
            self.statusBar().showMessage("Selections locked while a crop job runs", 3000)
            return
        pin = self._selected_pin()
        if not pin or not self._can_pin():
            self.statusBar().showMessage("Select a crop to delete", 2000)
            return
        parent_id = self._pin_parent_id
        self._pins = [p for p in self._pins if p.uid != pin.uid]
        self._selected_pin_uid = None
        if not self._pins:
            if parent_id is not None:
                try:
                    self.catalog.clear_crop_selections(parent_id)
                except Exception:  # noqa: BLE001
                    pass
            self._pin_parent_id = None
            if parent_id is not None:
                self._refresh_filmstrip_draft_accents(parent_id)
        else:
            self._persist_draft_pins()
        self._refresh_pin_ui()
        self.statusBar().showMessage("Crop removed", 2500)

    def _pin_list_context_menu(self, pos) -> None:
        row = self.pin_list.indexAt(pos).row()
        if row < 0 or row >= len(self._pins):
            return
        self._selected_pin_uid = self._pins[row].uid
        self._refresh_pin_ui(sync_list=False)
        self.pin_list.setCurrentRow(row)
        menu = QMenu(self)
        act_hero = menu.addAction("Hero")
        act_keep = menu.addAction("Keep")
        menu.addSeparator()
        act_del = menu.addAction("Delete selection")
        chosen = menu.exec(self.pin_list.mapToGlobal(pos))
        if chosen == act_hero:
            self._set_selected_pin_status("hero")
        elif chosen == act_keep:
            self._set_selected_pin_status("keep")
        elif chosen == act_del:
            self._remove_selected_pin()

    def _set_selected_pin_status(self, status: str) -> None:
        pin = self._selected_pin()
        if pin is None or status not in ("hero", "keep"):
            return
        if self._drafts_locked:
            self.statusBar().showMessage("Selections locked while a crop job runs", 3000)
            return
        pin.status = status
        self._persist_draft_pins()
        self._refresh_pin_ui()
        self.statusBar().showMessage(f"Crop → {status}", 2500)

    def _on_pin_list_pressed(self, item) -> None:
        row = self.pin_list.row(item)
        pin = self._pins[row] if 0 <= row < len(self._pins) else None
        self._pin_click_was_reselect = bool(
            pin is not None and pin.uid == self._selected_pin_uid
        )

    def _on_pin_list_clicked(self, _item) -> None:
        if not self._pin_click_was_reselect:
            return
        self._pin_click_was_reselect = False
        pin = self._selected_pin()
        if pin is None:
            return
        self._set_selected_pin_status("keep" if pin.status == "hero" else "hero")

    def _persist_draft_pins(self) -> None:
        """Write in-memory pins for the current source to SQLite."""
        if self._drafts_locked:
            return
        if self._any_writer_job_running():
            return
        parent_id = self._pin_parent_id
        if parent_id is None:
            return
        drafts = [
            CropSelection(
                in_ms=p.in_ms,
                out_ms=p.out_ms,
                status=p.status if p.status in ("hero", "keep") else "keep",
                extract_kind=p.kind if p.kind in ("av", "audio") else "av",
                sort_order=i,
            )
            for i, p in enumerate(self._pins)
        ]
        try:
            self.catalog.set_crop_selections(parent_id, drafts)
        except Exception as exc:  # noqa: BLE001
            self.statusBar().showMessage(f"Could not save crop selections: {exc}", 5000)
            return
        self._refresh_filmstrip_draft_accents(parent_id)

    def _load_draft_pins(self, parent_id: int) -> None:
        drafts = self.catalog.get_crop_selections(parent_id)
        self._pins = []
        self._selected_pin_uid = None
        self._pin_parent_id = parent_id if drafts else None
        self._provisional = None
        self._io_anchor = None
        for d in drafts:
            uid = self._next_pin_uid
            self._next_pin_uid += 1
            self._pins.append(
                Pin(d.in_ms, d.out_ms, status=d.status, kind=d.extract_kind, uid=uid)
            )
        if self._pins:
            self._pin_parent_id = parent_id

    def _selected_pin(self) -> Pin | None:
        if self._selected_pin_uid is None:
            return None
        return next((p for p in self._pins if p.uid == self._selected_pin_uid), None)

    def _on_pin_selected(self, uid: int) -> None:
        self._selected_pin_uid = None if uid < 0 else uid
        self._refresh_pin_ui()

    def _on_pin_changed(self) -> None:
        self.player.set_scrubbing(False)
        self._persist_draft_pins()
        self._refresh_pin_ui()

    def _on_trim_seek(self, ms: int) -> None:
        self.player.set_scrubbing(True)
        self.player.seek_ms(ms)
        length = self.player.get_length_ms()
        self.time_label.setText(f"{_fmt_clock(ms)} / {_fmt_clock(length)}")
        self.scrubber.set_time_ms(ms)

    def _on_pin_list_row(self, row: int) -> None:
        if row < 0 or row >= len(self._pins):
            return
        self._selected_pin_uid = self._pins[row].uid
        self._refresh_pin_ui(sync_list=False)

    def _on_hero_keep(self, status: str) -> None:
        self.set_status(status)

    def _cycle_playback_rate(self, direction: int) -> None:
        rates = _PLAYBACK_RATES
        try:
            idx = rates.index(self._playback_rate)
        except ValueError:
            idx = rates.index(1.0)
        idx = (idx + direction) % len(rates)
        self._playback_rate = rates[idx]
        self.player.set_rate(self._playback_rate)
        self._update_rate_chip()
        label = self._format_rate(self._playback_rate)
        self.statusBar().showMessage(f"Playback {label}", 2000)

    @staticmethod
    def _format_rate(rate: float) -> str:
        if rate == int(rate):
            return f"{int(rate)}×"
        return f"{rate:g}×"

    def _update_rate_chip(self) -> None:
        label = self._format_rate(self._playback_rate)
        self.rate_chip.setText(label)
        item = self.current_item()
        caps = media_capabilities(item) if item else None
        show = bool(caps and caps.play)
        self.rate_chip.setVisible(show)
        if self._playback_rate == 1.0:
            self.rate_chip.setStyleSheet("")
        else:
            self.rate_chip.setStyleSheet(
                "QLabel#rateChip { background: #c45c26; color: #fff; }"
            )

    def _refresh_pin_ui(self, *, sync_list: bool = True) -> None:
        item = self.current_item()
        if item and item.is_source:
            self.scrubber.set_pins(self._pins, self._selected_pin_uid, self._provisional)
        else:
            self.scrubber.set_pins([], None, None)

        if sync_list:
            self.pin_list.blockSignals(True)
            self.pin_list.clear()
            selected_row = -1
            for i, p in enumerate(self._pins):
                kind = _kind_label(p.kind).upper()
                text = (
                    f"{kind} {p.status.upper()}  "
                    f"{_fmt_clock(p.in_ms)} – {_fmt_clock(p.out_ms)}"
                )
                self.pin_list.addItem(QListWidgetItem(text))
                if p.uid == self._selected_pin_uid:
                    selected_row = i
            if selected_row >= 0:
                self.pin_list.setCurrentRow(selected_row)
            self.pin_list.blockSignals(False)
            self._sync_context_overlay()

        bits: list[str] = []
        if self._pins:
            bits.append(f"{len(self._pins)}")
        pin = self._selected_pin()
        if pin:
            bits.append(f"{_fmt_clock(pin.in_ms)}–{_fmt_clock(pin.out_ms)}")
        if self._provisional:
            bits.append("marking…")
        self.pins_label.setText(" · ".join(bits))
        self._update_chrome()
        if item is not None:
            self._apply_rating_mode_chrome(item)

    # --- Captions / sidecars ---------------------------------------------

    def _clear_caption_ui(self) -> None:
        self._caption_cues = []
        self._caption_source_id = None
        self._linked_play_id = None
        self.cue_list.clear()
        self.caption_link_label.setText("")
        self.caption_panel.setVisible(False)

    def _load_caption_ui(self, item: MediaItem) -> None:
        """Populate cue list for a caption row or an A/V source with sidecars."""
        caption: MediaItem | None = None
        linked_play: MediaItem | None = None

        if item.media_kind == "caption":
            caption = item
            if item.linked_media_id is not None:
                linked_play = self.catalog.get(item.linked_media_id)
        elif item.is_source and item.media_kind in ("video", "audio"):
            linked_play = item
            caps = self.catalog.captions_for(item.id)
            caption = caps[0] if caps else None
        else:
            self._clear_caption_ui()
            return

        if caption is None:
            self._clear_caption_ui()
            return

        cues = parse_caption_file(caption.path) if path_is_file_quick(caption.path) else []
        self._caption_cues = cues
        self._caption_source_id = caption.id
        self._linked_play_id = linked_play.id if linked_play else None

        self.cue_list.blockSignals(True)
        self.cue_list.clear()
        for cue in cues:
            one_line = cue.text.replace("\n", " / ")
            text = (
                f"{format_cue_clock(cue.start_ms)}–{format_cue_clock(cue.end_ms)}  "
                f"{one_line}"
            )
            list_item = QListWidgetItem(text)
            list_item.setData(Qt.UserRole, cue.index)
            self.cue_list.addItem(list_item)
        self.cue_list.blockSignals(False)

        if item.media_kind == "caption":
            if linked_play:
                self.caption_link_label.setText(f"Linked → {linked_play.filename}")
            else:
                stem_hits = self.catalog.find_link_candidates(
                    stem=Path(item.filename).stem,
                    prefer_dir=Path(item.path).parent,
                )
                if len(stem_hits) > 1:
                    self.caption_link_label.setText(
                        f"Ambiguous stem ({len(stem_hits)} clips) — Link to clip…"
                    )
                else:
                    self.caption_link_label.setText("Not linked — Link to clip…")
        else:
            extra = self.catalog.captions_for(item.id)
            names = ", ".join(c.filename for c in extra)
            self.caption_link_label.setText(names or caption.filename)

        self.caption_panel.setVisible(True)
        self._update_caption_chrome_buttons(item)

    def _update_caption_chrome_buttons(self, item: MediaItem | None = None) -> None:
        item = item or self.current_item()
        is_caption = bool(item and item.media_kind == "caption")
        self.btn_link_caption.setVisible(is_caption)
        self.btn_link_caption.setEnabled(is_caption)
        can_pin_target = False
        if self._linked_play_id is not None:
            target = self.catalog.get(self._linked_play_id)
            if target and media_capabilities(target).pin and not self._drafts_locked:
                can_pin_target = True
        self.btn_pins_from_cues.setEnabled(
            can_pin_target and bool(self.cue_list.selectedItems())
        )

    def _on_cue_activated(self, list_item: QListWidgetItem) -> None:
        self._update_caption_chrome_buttons()
        idx = list_item.data(Qt.UserRole)
        if idx is None:
            return
        try:
            cue = self._caption_cues[int(idx)]
        except (IndexError, TypeError, ValueError):
            return
        self._seek_to_cue(cue)

    def _seek_to_cue(self, cue: Cue) -> None:
        item = self.current_item()
        if item is None:
            return
        if item.media_kind == "caption":
            if item.linked_media_id is None:
                self.statusBar().showMessage(
                    "Link this caption to a clip to seek", 4000
                )
                return
            linked = self.catalog.get(item.linked_media_id)
            if linked is None:
                self.statusBar().showMessage("Linked clip missing from catalog", 4000)
                return
            self._goto_media_id(linked.id, seek_ms=cue.start_ms)
            return

        if media_capabilities(item).play:
            self.player.seek_ms(cue.start_ms)
            self.statusBar().showMessage(
                f"Seek {_fmt_clock(cue.start_ms)} — {cue.text.splitlines()[0][:60]}",
                3000,
            )

    def _goto_media_id(self, media_id: int, *, seek_ms: int | None = None) -> None:
        """Jump to a catalog id, preserving the kind filter."""
        for i, it in enumerate(self.items):
            if it.id == media_id:
                self.index = i
                self.show_current()
                if seek_ms is not None:
                    QTimer.singleShot(350, lambda ms=seek_ms: self.player.seek_ms(ms))
                return

        target = self.catalog.get(media_id)
        if target is None:
            self.statusBar().showMessage(f"Clip #{media_id} not in catalog", 3000)
            return

        self.reload_items(keep_id=media_id)
        if any(it.id == media_id for it in self.items):
            if seek_ms is not None:
                QTimer.singleShot(350, lambda ms=seek_ms: self.player.seek_ms(ms))
            return

        insert_at = min(self.index + 1, len(self.items))
        self.items.insert(insert_at, target)
        self.index = insert_at
        self.filmstrip.set_items(self.items, self.index)
        self.show_current()
        if seek_ms is not None:
            QTimer.singleShot(350, lambda ms=seek_ms: self.player.seek_ms(ms))
        self.statusBar().showMessage(
            f"Showing {target.display_name} (hidden by current filter; "
            "kind filter unchanged)",
            5000,
        )

    def _link_caption_dialog(self) -> None:
        item = self.current_item()
        if item is None or item.media_kind != "caption":
            return
        sources = self.catalog.linkable_sources()
        if not sources:
            QMessageBox.information(
                self,
                "Link to clip",
                "No video or audio sources in the catalog to link.",
            )
            return

        preferred = self.catalog.find_link_candidates(
            stem=Path(item.filename).stem,
            prefer_dir=Path(item.path).parent,
        )
        preferred_ids = {s.id for s in preferred}

        dlg = QDialog(self)
        dlg.setWindowTitle("Link caption to clip")
        form = QFormLayout(dlg)
        combo = QComboBox()
        combo.addItem("(unlink)", None)
        select_idx = 0
        for i, src in enumerate(sources, start=1):
            mark = " ★" if src.id in preferred_ids else ""
            combo.addItem(f"{src.filename}{mark}  [{src.media_kind}]", src.id)
            if item.linked_media_id == src.id:
                select_idx = i
            elif select_idx == 0 and src.id in preferred_ids and len(preferred) == 1:
                select_idx = i
        combo.setCurrentIndex(select_idx)
        form.addRow("Clip:", combo)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        if dlg.exec() != QDialog.Accepted:
            return
        linked_id = combo.currentData()
        try:
            self.catalog.set_linked_media_id(item.id, linked_id)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "Link to clip", str(exc))
            return
        self.show_current()
        if linked_id is None:
            self.statusBar().showMessage("Caption unlinked", 3000)
        else:
            linked = self.catalog.get(linked_id)
            name = linked.filename if linked else str(linked_id)
            self.statusBar().showMessage(f"Linked to {name}", 4000)

    def _pins_from_selected_cues(self) -> None:
        """Stretch: multi-select cues → draft pins on the linked A/V source."""
        if self._drafts_locked:
            self.statusBar().showMessage("Selections locked while a crop job runs", 3000)
            return
        if self._linked_play_id is None:
            self.statusBar().showMessage("Link caption to a clip first", 4000)
            return
        target = self.catalog.get(self._linked_play_id)
        if target is None or not media_capabilities(target).pin:
            self.statusBar().showMessage("Linked clip cannot hold crop selections", 4000)
            return

        selected = self.cue_list.selectedItems()
        if not selected:
            self.statusBar().showMessage("Select one or more cues first", 3000)
            return

        cues: list[Cue] = []
        for list_item in selected:
            idx = list_item.data(Qt.UserRole)
            try:
                cues.append(self._caption_cues[int(idx)])
            except (IndexError, TypeError, ValueError):
                continue
        if not cues:
            return

        current = self.current_item()
        if current is None or current.id != target.id:
            if self._pin_parent_id is not None and self._pins:
                self._persist_draft_pins()
            self._load_draft_pins(target.id)

        kind = "audio" if target.media_kind == "audio" else "av"
        if kind == "av" and not media_capabilities(target).crop_av:
            kind = "audio"
        added = 0
        for cue in sorted(cues, key=lambda c: c.start_ms):
            a, b = cue.start_ms, cue.end_ms
            if b - a < _MIN_PIN_MS:
                b = a + _MIN_PIN_MS  # instantaneous cues would not persist as drafts
            uid = self._next_pin_uid
            self._next_pin_uid += 1
            self._pins.append(Pin(a, b, status="keep", kind=kind, uid=uid))
            added += 1
        self._pin_parent_id = target.id
        self._persist_draft_pins()
        self._refresh_pin_ui()
        self.statusBar().showMessage(
            f"Added {added} crop selection(s) on {target.filename}",
            5000,
        )
        if current and current.media_kind == "caption":
            self._goto_media_id(target.id)

    # --- Player / scrub --------------------------------------------------

    def _on_player_position(self, time_ms: int, length_ms: int) -> None:
        self.scrubber.set_length_ms(length_ms)
        self.scrubber.set_time_ms(time_ms)
        self.time_label.setText(f"{_fmt_clock(time_ms)} / {_fmt_clock(length_ms)}")
        self._sync_play_button()
        item = self.current_item()
        if item and item.is_source:
            file_len = self.player.get_file_length_ms()
            if file_len > 0:
                self._source_length_ms = file_len

    def _toggle_play_pause(self) -> None:
        self.player.toggle_pause()
        self._sync_play_button()

    def _on_video_surface_clicked(self) -> None:
        """Click-to-pause on the picture; return keys to the stack list."""
        self._toggle_play_pause()
        self._focus_playlist_if_ready()

    def _sync_play_button(self) -> None:
        self.btn_play.setText("❚❚" if self.player.is_playing() else "▶")  # text glyphs; system icons often tint

    def _on_scrub_started(self) -> None:
        self.player.set_scrubbing(True)

    def _on_scrub_moved(self, ms: int) -> None:
        self.player.seek_ms(ms)
        length = self.player.get_length_ms()
        self.time_label.setText(f"{_fmt_clock(ms)} / {_fmt_clock(length)}")

    def _on_scrub_ended(self, ms: int) -> None:
        self.player.seek_ms(ms)
        self.player.set_scrubbing(False)

    def on_previous(self) -> None:
        if self.player.is_ended():
            self.player.restart()
            self._sync_play_button()
            return
        self.prev_clip()

    # --- Catalog / list --------------------------------------------------

    def _restore_session(self) -> None:
        session = load_catalog_session(self.catalog_path)
        self._session_clip_id: int | None = None
        clip_id = int(session.get("clip_id") or 0)
        if clip_id > 0:
            self._session_clip_id = clip_id

        self.filter_combo.blockSignals(True)
        self.kind_combo.blockSignals(True)
        self.order_combo.blockSignals(True)
        self.hide_skip.blockSignals(True)
        self.hide_processed.blockSignals(True)
        self.search_edit.blockSignals(True)
        try:
            filter_mode = str(session.get("filter") or "all")
            idx = self.filter_combo.findData(filter_mode)
            if idx >= 0:
                self.filter_combo.setCurrentIndex(idx)

            kind_mode = str(session.get("kind") or "all")
            idx = self.kind_combo.findData(kind_mode)
            if idx >= 0:
                self.kind_combo.setCurrentIndex(idx)

            order_mode = str(session.get("order") or "date_asc")
            idx = self.order_combo.findData(order_mode)
            if idx >= 0:
                self.order_combo.setCurrentIndex(idx)

            self.hide_skip.setChecked(bool(session.get("hide_skip", True)))
            self.hide_processed.setChecked(bool(session.get("hide_processed", False)))
            self.search_edit.setText(str(session.get("search") or ""))
        finally:
            self.filter_combo.blockSignals(False)
            self.kind_combo.blockSignals(False)
            self.order_combo.blockSignals(False)
            self.hide_skip.blockSignals(False)
            self.hide_processed.blockSignals(False)
            self.search_edit.blockSignals(False)

    def _save_session(self) -> None:
        current = self.current_item()
        save_catalog_session(
            self.catalog_path,
            filter_mode=str(self.filter_combo.currentData() or "all"),
            kind_mode=str(self.kind_combo.currentData() or "all"),
            hide_skip=self.hide_skip.isChecked(),
            hide_processed=self.hide_processed.isChecked(),
            search=self.search_edit.text(),
            clip_id=current.id if current else None,
            order=str(self.order_combo.currentData() or "date_asc"),
        )

    def _refresh_setup_banners(self) -> None:
        layout = self._setup_banner_layout
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        if not vlc_available():
            layout.addWidget(
                self._make_setup_banner(
                    "VLC is not installed — playback is disabled. "
                    "Click here for setup instructions.",
                    self.show_vlc_setup,
                    "#5a3d00",
                )
            )
        if not ffmpeg_available():
            layout.addWidget(
                self._make_setup_banner(
                    "FFmpeg is not installed — waveforms, crop selections, and Encode (DNxHR) "
                    "are disabled. Click here for setup instructions.",
                    self.show_ffmpeg_setup,
                    "#4a3050",
                )
            )
        self._setup_banner_host.setVisible(layout.count() > 0)
        self._update_ffmpeg_ui()
        self._update_vlc_ui()

    def _make_setup_banner(
        self, text: str, handler, bg: str
    ) -> QPushButton:
        btn = QPushButton(text)
        btn.setFlat(True)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setStyleSheet(
            f"QPushButton {{ text-align: left; padding: 8px 12px; "
            f"background: {bg}; color: #fff; border-radius: 4px; }}"
            "QPushButton:hover { filter: brightness(1.08); }"
        )
        btn.clicked.connect(handler)
        return btn

    def backup_catalog(self) -> None:
        try:
            dest = self.catalog.backup_to()
        except OSError as exc:
            QMessageBox.critical(self, "Backup failed", str(exc))
            return
        QMessageBox.information(
            self,
            "Backup complete",
            f"Catalog copied to:\n{dest}\n\n"
            "Original media files were not touched.",
        )
        self.statusBar().showMessage(f"Backed up catalog → {dest.name}", 8000)

    def on_filter_changed(self) -> None:
        current = self.current_item()
        keep = current.id if current else None
        self.reload_items(keep_id=keep)
        QTimer.singleShot(0, self._focus_playlist_if_ready)

    def _media_kinds_filter(self) -> list[str] | None:
        mode = self.kind_combo.currentData()
        if mode == "av":
            return ["video", "audio"]
        if mode in ("video", "audio", "image", "caption"):
            return [mode]
        return None

    def reload_items(
        self, keep_id: int | None, *, extra_ids: list[int] | None = None
    ) -> None:
        self._flush_notes()
        mode = self.filter_combo.currentData()
        search = self.search_edit.text()
        kinds = self._media_kinds_filter()
        order_by = str(self.order_combo.currentData() or "date_asc")

        hide_processed = self.hide_processed.isChecked()  # own axis; Ignore stays the reject set

        if mode == "processed":
            self.items = self.catalog.list_media(
                processed_only=True, search=search, media_kinds=kinds, order_by=order_by
            )
        elif mode == "no_receipt":
            self.items = self.catalog.list_media(
                without_receipts=True, search=search, media_kinds=kinds, order_by=order_by
            )
        elif mode == "unreviewed":
            self.items = self.catalog.list_media(
                unreviewed_only=True,
                hide_processed=hide_processed,
                search=search,
                media_kinds=kinds,
                order_by=order_by,
            )
        elif mode == "selects":
            self.items = self.catalog.list_media(
                statuses=["hero", "keep"],
                hide_processed=hide_processed,
                search=search,
                media_kinds=kinds,
                order_by=order_by,
            )
        elif mode in ("hero", "keep", "skip"):
            self.items = self.catalog.list_media(
                statuses=[mode],
                hide_processed=hide_processed,
                search=search,
                media_kinds=kinds,
                order_by=order_by,
            )
        else:
            self.items = self.catalog.list_media(
                hide_skip=self.hide_skip.isChecked(),
                hide_processed=hide_processed,
                search=search,
                media_kinds=kinds,
                order_by=order_by,
            )

        if extra_ids:
            present = {item.id for item in self.items}
            for eid in extra_ids:
                if eid in present:
                    continue
                extra = self.catalog.get(eid)
                if extra is not None:
                    self.items.insert(0, extra)
                    present.add(eid)

        self.index = 0
        if keep_id is not None:
            for i, item in enumerate(self.items):
                if item.id == keep_id:
                    self.index = i
                    break
        self.filmstrip.set_items(self.items, self.index)
        self.show_current()

    def current_item(self) -> MediaItem | None:
        if not self.items or self.index < 0 or self.index >= len(self.items):
            return None
        return self.items[self.index]

    def show_current(self) -> None:
        self._notes_dirty = False
        self._play_token += 1
        self._advance_token += 1
        item = self.current_item()
        if not item:
            self._show_empty_deck()
            return

        self.filmstrip.set_catalog_empty(False)
        self.empty_actions.hide()
        fresh = self.catalog.get(item.id) or item
        self.items[self.index] = fresh
        item = fresh
        item.available = path_is_file_quick(item.path)
        self.missing_actions.setVisible(not item.available)
        caps = media_capabilities(item)

        if item.is_segment or not caps.pin:
            if self._pin_parent_id is not None and self._pins:
                self._persist_draft_pins()
            self._clear_pins_memory()
        elif self._pin_parent_id != item.id:
            if self._pin_parent_id is not None and self._pins:
                self._persist_draft_pins()
            self._load_draft_pins(item.id)

        self._source_length_ms = 0
        offline = "" if item.available else "  [MISSING]"
        if not item.is_segment:
            if item.media_kind == "audio":
                kind = "AUD"
            elif item.media_kind == "image":
                kind = "IMG"
            elif item.media_kind == "caption":
                kind = "CAP"
            else:
                kind = "VID"
        elif item.extract_kind == "audio" or item.media_kind == "audio":
            kind = "AUDIO"
        else:
            kind = "VIDEO"
        self.title_label.setText(
            f"[{kind}] {item.display_name}{offline}    "
            f"{self.index + 1} / {len(self.items)}"
        )
        codec_bits = [c for c in (item.video_codec, item.audio_codec) if c]
        bits = [
            _status_label(item.status).upper(),
            _fmt_size(item.file_size),
            _fmt_duration(item.duration_sec),
            _fmt_res(item.width, item.height, item.fps),
            _fmt_audio_tech(item.sample_rate, item.audio_channels),
            "+".join(codec_bits) if codec_bits else "",
        ]
        if item.is_segment and item.in_ms is not None and item.out_ms is not None:
            bits.insert(2, f"{_fmt_clock(item.in_ms)}–{_fmt_clock(item.out_ms)}")
            marked_sec = max(0.0, (item.out_ms - item.in_ms) / 1000.0)
            if item.duration_sec is not None and abs(item.duration_sec - marked_sec) > 0.25:
                bits.insert(
                    3,
                    f"marked {_fmt_duration(marked_sec)} → file "
                    f"{_fmt_duration(item.duration_sec)} (keyframe-aligned)",
                )
        if item.is_segment:
            receipts = self.catalog.resolve_receipts_for(item.id)
            if receipts:
                bits.append(f"Resolve ✓ {receipts[0].filename}")
            elif media_capabilities(item).encode_dnxhr and item.status in (
                "hero",
                "keep",
            ):
                bits.append("Not encoded")
        if item.media_kind == "caption" and item.linked_media_id is not None:
            linked = self.catalog.get(item.linked_media_id)
            if linked:
                bits.append(f"→ {linked.filename}")
        elif item.media_kind in ("video", "audio") and item.is_source:
            caps_linked = self.catalog.captions_for(item.id)
            if caps_linked:
                bits.append(
                    f"captions: {', '.join(c.filename for c in caps_linked[:3])}"
                )
        self.meta_label.setText(" · ".join(b for b in bits if b))
        self._apply_status_chrome(item)

        self._load_notes_from_item(item)
        self._sync_context_overlay()

        if item.media_kind == "caption":
            self._cancel_peaks_worker()
            self.player.load(None)
            self.player.set_segment_bounds(None, None)
            self.still_preview.clear()
            self.scrubber.set_length_ms(0)
            self.scrubber.set_time_ms(0)
            self.scrubber.set_peaks(None)
            self.time_label.setText("—")
            self._load_caption_ui(item)
            n = len(self._caption_cues)
            link_bit = ""
            if item.linked_media_id is not None:
                linked = self.catalog.get(item.linked_media_id)
                if linked:
                    link_bit = f"\nLinked to {linked.filename}"
            self.caption_preview.setText(
                f"{item.filename}\n{n} cue{'s' if n != 1 else ''}{link_bit}"
            )
            self.preview_stack.setCurrentWidget(self.caption_preview)
            if not item.available:
                self.statusBar().showMessage(
                    "Missing file — Files moved? Relink…", 6000
                )
        elif caps.preview_still:
            self._cancel_peaks_worker()
            self.player.load(None)
            self.player.set_segment_bounds(None, None)
            self.scrubber.set_length_ms(0)
            self.scrubber.set_time_ms(0)
            self.scrubber.set_peaks(None)
            self.time_label.setText("—")
            self._clear_caption_ui()
            if item.available:
                if not self.still_preview.load(item.path):
                    self.statusBar().showMessage(
                        "Still preview unavailable (try Help → FFmpeg setup…)",
                        5000,
                    )
            else:
                self.still_preview.clear()
                self.statusBar().showMessage(
                    "Missing file — Files moved? Relink…", 6000
                )
            self.preview_stack.setCurrentWidget(self.still_preview)
        elif item.available:
            self.still_preview.clear()
            self.preview_stack.setCurrentWidget(self.player)
            self.player.load(item.path)
            self.player.set_rate(self._playback_rate)
            parent = (
                self.catalog.get(item.parent_id) if item.parent_id is not None else None
            )
            if item.is_segment and not item.is_cropped_file(parent):
                self.player.set_segment_bounds(item.in_ms, item.out_ms)
            else:
                self.player.set_segment_bounds(None, None)
            self._schedule_play()  # settle so the first frame paints before audio
            self._request_peaks(item, parent)
            self._load_caption_ui(item)
            self._update_rate_chip()
        else:
            self.still_preview.clear()
            self.preview_stack.setCurrentWidget(self.player)
            self.player.load(None)
            self.player.set_segment_bounds(None, None)
            self._cancel_peaks_worker()
            self.scrubber.set_peaks(None)
            self._load_caption_ui(item)
            self.statusBar().showMessage(
                "Missing file — Files moved? Relink…", 6000
            )

        self._refresh_pin_ui()
        self._update_chrome()
        self._sync_play_button()
        self.filmstrip.set_current_index(self.index)

    def _on_filmstrip_index(self, row: int) -> None:
        if row < 0 or row >= len(self.items) or row == self.index:
            return
        self._flush_notes()
        self.index = row
        self.show_current()

    def _on_filmstrip_toggled(self, _expanded: bool) -> None:
        self.filmstrip_panel.setMaximumWidth(16777215)
        self.filmstrip_panel.setMinimumWidth(0)

    def _settings(self) -> QSettings:
        return QSettings(_SETTINGS_ORG, _SETTINGS_APP)

    def _build_context_overlay(self) -> None:
        """Notes/crops inspector painted on the picture; does not resize the deck."""
        self._context_overlay = QFrame(self._preview_host)
        self._context_overlay.setObjectName("contextOverlay")
        self._context_overlay.setAttribute(Qt.WA_StyledBackground, True)
        overlay_layout = QVBoxLayout(self._context_overlay)
        overlay_layout.setContentsMargins(8, 8, 8, 8)
        overlay_layout.setSpacing(6)

        self.crop_chrome = QWidget()
        crop_layout = QVBoxLayout(self.crop_chrome)
        crop_layout.setContentsMargins(0, 0, 0, 0)
        crop_layout.setSpacing(2)

        self._pin_actions = QWidget()
        pin_row = QHBoxLayout(self._pin_actions)
        pin_row.setContentsMargins(0, 0, 0, 0)
        self.btn_delete_pin = QPushButton("Delete")
        self.btn_delete_pin.clicked.connect(self._remove_selected_pin)
        pin_row.addWidget(self.btn_delete_pin)
        self.btn_clear_pins = QPushButton("Clear")
        self.btn_clear_pins.clicked.connect(self.clear_pins)
        pin_row.addWidget(self.btn_clear_pins)
        pin_row.addStretch(1)
        self.pins_label = QLabel("")
        self.pins_label.setStyleSheet("color: #aaa;")
        pin_row.addWidget(self.pins_label)
        crop_layout.addWidget(self._pin_actions)

        self.pin_list = QListWidget()
        self.pin_list.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.pin_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.pin_list.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.pin_list.setMinimumHeight(0)
        self.pin_list.currentRowChanged.connect(self._on_pin_list_row)
        self.pin_list.itemPressed.connect(self._on_pin_list_pressed)
        self.pin_list.itemClicked.connect(self._on_pin_list_clicked)
        self.pin_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.pin_list.customContextMenuRequested.connect(self._pin_list_context_menu)
        crop_layout.addWidget(self.pin_list, stretch=1)
        overlay_layout.addWidget(self.crop_chrome)

        self.notes_chrome = QWidget()
        notes_layout = QVBoxLayout(self.notes_chrome)
        notes_layout.setContentsMargins(0, 0, 0, 0)
        notes_layout.setSpacing(2)
        composer_row = QHBoxLayout()
        composer_row.setSpacing(6)
        self.notes_edit = QTextEdit()
        self.notes_edit.setAcceptRichText(False)
        self.notes_edit.setTabChangesFocus(True)
        self.notes_edit.setPlaceholderText(
            "Write a note… Enter saves, Shift+Enter for a new line"
        )
        self.notes_edit.setFixedHeight(_CONTEXT_NOTES_DEFAULT_H)
        self.notes_edit.textChanged.connect(self._on_notes_changed)
        composer_row.addWidget(self.notes_edit, stretch=1)
        self.btn_save_note = QPushButton("Save")
        self.btn_save_note.setAutoDefault(False)
        self.btn_save_note.setDefault(False)
        self.btn_save_note.setEnabled(False)
        self.btn_save_note.clicked.connect(self._save_note_entry)
        composer_row.addWidget(self.btn_save_note, alignment=Qt.AlignTop)
        notes_layout.addLayout(composer_row)

        self.notes_list = QListWidget()
        self.notes_list.setWordWrap(True)
        self.notes_list.setTextElideMode(Qt.ElideNone)
        self.notes_list.setUniformItemSizes(False)
        self.notes_list.setResizeMode(QListView.Adjust)
        self.notes_list.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.notes_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.notes_list.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.notes_list.setMinimumHeight(0)
        self.notes_list.itemDoubleClicked.connect(self._on_note_double_clicked)
        self.notes_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.notes_list.customContextMenuRequested.connect(
            self._notes_list_context_menu
        )
        self.notes_list.installEventFilter(self)
        notes_layout.addWidget(self.notes_list, stretch=1)
        overlay_layout.addWidget(self.notes_chrome)
        self._context_overlay.hide()

    def _restore_context_overlay(self) -> None:
        raw = self._settings().value("overlay/context", False)
        open_ = str(raw).lower() in ("1", "true", "yes")
        self._set_context_overlay_open(open_, persist=False)

    def _on_context_chip_toggled(self, checked: bool) -> None:
        self._set_context_overlay_open(checked)

    def _set_context_overlay_open(self, open_: bool, *, persist: bool = True) -> None:
        overlay = getattr(self, "_context_overlay", None)
        chip = getattr(self, "context_chip", None)
        if overlay is None:
            return
        overlay.setVisible(open_)
        if chip is not None and chip.isChecked() != open_:
            chip.blockSignals(True)
            chip.setChecked(open_)
            chip.blockSignals(False)
        if persist:
            self._settings().setValue("overlay/context", open_)
        if open_:
            self._sync_context_overlay()
            self._layout_context_overlay()
            overlay.raise_()
            self._layout_immersive_edges()

    def _layout_context_overlay(self) -> None:
        overlay = getattr(self, "_context_overlay", None)
        if overlay is None or not overlay.isVisible():
            return
        stack = getattr(self, "preview_stack", None)
        if stack is None:
            return
        r = stack.geometry()
        margin = 8
        width = min(_CONTEXT_OVERLAY_WIDTH, max(240, r.width() - 2 * margin))
        max_h = max(120, int(r.height() * _CONTEXT_OVERLAY_MAX_FRAC))
        overlay.setFixedWidth(width)
        overlay.setMaximumHeight(max_h)
        hint_h = overlay.sizeHint().height()
        h = min(max(hint_h, 120), max_h)
        x = r.x() + max(margin, r.width() - width - margin)
        y = r.y() + max(margin, r.height() - h - margin)
        overlay.setGeometry(x, y, width, h)
        overlay.raise_()

    def _update_context_chip(self) -> None:
        chip = getattr(self, "context_chip", None)
        if chip is None:
            return
        n_pins = len(self._pins)
        n_notes = len(self._notes)
        bits: list[str] = []
        if n_pins:
            bits.append(f"{n_pins} crop{'s' if n_pins != 1 else ''}")
        if n_notes:
            bits.append(f"{n_notes} note{'s' if n_notes != 1 else ''}")
        chip.setText(" · ".join(bits) if bits else "Notes")

    def _sync_context_overlay(self) -> None:
        """Show/hide empty sections inside the overlay; never opens it."""
        if getattr(self, "crop_chrome", None) is None:
            return
        item = self.current_item()
        caps = media_capabilities(item) if item else None
        can_pin = bool(item and item.available and caps and caps.pin)
        has_pins = bool(self._pins) or self._provisional is not None
        self.crop_chrome.setVisible(can_pin or has_pins)
        self._pin_actions.setVisible(bool(self._pins))
        self.pin_list.setVisible(bool(self._pins))
        self.notes_list.setVisible(bool(self._notes))
        self._update_context_chip()
        if self._context_overlay.isVisible():
            self._layout_context_overlay()

    def _restore_splitter_sizes(self) -> None:
        settings = self._settings()

        def _sizes(key: str, fallback: list[int]) -> list[int]:
            raw = settings.value(key)
            if isinstance(raw, (list, tuple)) and len(raw) == 2:
                try:
                    return [int(raw[0]), int(raw[1])]
                except (TypeError, ValueError):
                    return fallback
            return fallback

        self._root_splitter.setSizes(_sizes("split/root", [200, 1080]))
        self._deck_splitter.setSizes(_sizes("split/deck", [600, 220]))

    def _persist_splitter_sizes(self) -> None:
        if self._immersive:
            return
        settings = self._settings()
        settings.setValue("split/root", self._root_splitter.sizes())
        settings.setValue("split/deck", self._deck_splitter.sizes())

    def _on_root_splitter_moved(self, _pos: int = 0, _index: int = 0) -> None:
        if self._splitter_guard or self._immersive:
            return
        sizes = self._root_splitter.sizes()
        if sizes and sizes[0] < 80 and self.filmstrip_panel.is_expanded():
            self.filmstrip_panel.set_expanded(False)
        self._persist_splitter_sizes()

    def _on_deck_splitter_moved(self, _pos: int = 0, _index: int = 0) -> None:
        if self._splitter_guard or self._immersive:
            return
        sizes = self._deck_splitter.sizes()
        if len(sizes) >= 2 and sizes[1] < _IMMERSIVE_BOTTOM_THRESHOLD:
            self._enter_immersive()
            return
        self._persist_splitter_sizes()

    def _install_immersive_edges(self) -> None:
        """Qt overlays on preview edges so VLC's native surface cannot steal the grab."""
        cursors = {
            "left": Qt.SizeHorCursor,
            "right": Qt.SizeHorCursor,
            "top": Qt.SizeVerCursor,
            "bottom": Qt.SizeVerCursor,
        }
        for name, cursor in cursors.items():
            grip = QWidget(self._preview_host)
            grip.setObjectName(f"immersiveEdge_{name}")
            grip.setCursor(cursor)
            grip.setMouseTracking(True)
            grip.setAttribute(Qt.WA_StyledBackground, True)
            grip.setStyleSheet("background-color: rgba(255, 255, 255, 0);")
            grip.hide()
            grip.installEventFilter(self)
            self._immersive_edge_by_widget[grip] = name
        self._layout_immersive_edges()

    def _layout_immersive_edges(self) -> None:
        if not self._immersive_edge_by_widget:
            return
        by_name = {name: wdg for wdg, name in self._immersive_edge_by_widget.items()}
        if not all(k in by_name for k in ("left", "right", "top", "bottom")):
            return
        w = self._preview_host.width()
        h = self._preview_host.height()
        px = _IMMERSIVE_EDGE_PX
        by_name["bottom"].setGeometry(0, max(0, h - px), w, min(px, h))  # corners; same axis as enter
        by_name["left"].setGeometry(0, 0, min(px, w), max(0, h - px))
        by_name["right"].setGeometry(max(0, w - px), 0, min(px, w), max(0, h - px))
        by_name["top"].setGeometry(px, 0, max(0, w - 2 * px), min(px, h))
        for grip in by_name.values():
            grip.raise_()
            grip.setVisible(self._immersive)

    def _set_immersive_edges_visible(self, visible: bool) -> None:
        for grip in self._immersive_edge_by_widget:
            grip.setVisible(visible)
            if visible:
                grip.raise_()

    def _handle_immersive_edge_event(self, obj: QWidget, event: QEvent) -> bool:
        edge = self._immersive_edge_by_widget.get(obj)
        if edge is None:
            return False
        et = event.type()
        if et == QEvent.MouseButtonPress and isinstance(event, QMouseEvent):
            if event.button() != Qt.LeftButton or not self._immersive:
                return False
            self._immersive_edge_drag = edge
            self._immersive_edge_origin = event.globalPosition().toPoint()
            self._immersive_edge_exited = False
            obj.grabMouse()
            return True
        if et == QEvent.MouseMove and self._immersive_edge_drag is not None:
            if not isinstance(event, QMouseEvent):
                return True
            pos = event.globalPosition().toPoint()
            origin = self._immersive_edge_origin or pos
            dx = pos.x() - origin.x()
            dy = pos.y() - origin.y()
            if not self._immersive_edge_exited:
                inward = (
                    (edge == "left" and dx >= _IMMERSIVE_EXIT_DRAG_PX)
                    or (edge == "right" and dx <= -_IMMERSIVE_EXIT_DRAG_PX)
                    or (edge == "top" and dy >= _IMMERSIVE_EXIT_DRAG_PX)
                    or (edge == "bottom" and dy <= -_IMMERSIVE_EXIT_DRAG_PX)
                )
                if not inward:
                    return True
                self._exit_immersive()
                self._immersive_edge_exited = True
                self.statusBar().showMessage("Exited immersive preview", 2000)
            self._apply_immersive_edge_drag(edge, pos)
            return True
        if et == QEvent.MouseButtonRelease and self._immersive_edge_drag is not None:
            self._immersive_edge_drag = None
            self._immersive_edge_origin = None
            self._immersive_edge_exited = False
            obj.releaseMouse()
            self._persist_splitter_sizes()
            return True
        return False

    def _apply_immersive_edge_drag(self, edge: str, global_pos: QPoint) -> None:
        """After exiting, keep squashing so the drag restores panel size."""
        self._splitter_guard = True
        try:
            if edge == "left":
                local = self._root_splitter.mapFromGlobal(global_pos)
                total = max(1, self._root_splitter.width())
                left = max(120, min(local.x(), total - 200))
                self._root_splitter.setSizes([left, max(200, total - left)])
                if not self.filmstrip_panel.is_expanded():
                    self.filmstrip_panel.set_expanded(True)
            elif edge == "bottom":
                local = self._deck_splitter.mapFromGlobal(global_pos)
                total = max(1, self._deck_splitter.height())
                bottom = max(120, min(total - local.y(), total - 200))
                self._deck_splitter.setSizes([max(200, total - bottom), bottom])
        finally:
            self._splitter_guard = False

    def _enter_immersive(self) -> None:
        if self._immersive:
            return
        self._immersive = True
        self._immersive_root_sizes = list(self._root_splitter.sizes())
        self._immersive_deck_sizes = list(self._deck_splitter.sizes())
        self._splitter_guard = True
        try:
            self._stack_column.setVisible(False)
            overlay_layout = self._overlay_bar.layout()
            assert overlay_layout is not None
            bottom_layout = self._bottom_chrome.layout()
            assert bottom_layout is not None
            bottom_layout.removeWidget(self._scrub_row_widget)
            bottom_layout.removeWidget(self._deck_controls_widget)
            overlay_layout.addWidget(self._scrub_row_widget)
            overlay_layout.addWidget(self._deck_controls_widget)
            self._overlay_bar.setVisible(True)
            self._bottom_chrome.setVisible(False)
            self.scrubber.set_immersive_band(True)
            total = sum(self._deck_splitter.sizes()) or self._deck_splitter.height()
            self._deck_splitter.setSizes([max(1, total), 0])
            self._set_immersive_edges_visible(True)
            self._layout_context_overlay()
            self._layout_immersive_edges()
        finally:
            self._splitter_guard = False
        self.statusBar().showMessage(
            "Immersive preview — Esc or drag edges to exit", 4000
        )

    def _exit_immersive(self) -> None:
        if not self._immersive:
            return
        self._immersive = False
        self._splitter_guard = True
        try:
            overlay_layout = self._overlay_bar.layout()
            assert overlay_layout is not None
            bottom_layout = self._bottom_chrome.layout()
            assert bottom_layout is not None
            overlay_layout.removeWidget(self._scrub_row_widget)
            overlay_layout.removeWidget(self._deck_controls_widget)
            bottom_layout.insertWidget(0, self._scrub_row_widget)
            bottom_layout.insertWidget(1, self._deck_controls_widget)
            self._overlay_bar.setVisible(False)
            self._bottom_chrome.setVisible(True)
            self._stack_column.setVisible(True)
            self.scrubber.set_immersive_band(False)
            self._set_immersive_edges_visible(False)
            if self._immersive_root_sizes:
                self._root_splitter.setSizes(self._immersive_root_sizes)
            if self._immersive_deck_sizes:
                sizes = list(self._immersive_deck_sizes)
                if len(sizes) >= 2 and sizes[1] < _IMMERSIVE_BOTTOM_THRESHOLD + 40:
                    total = sum(sizes) or 800
                    sizes[1] = max(220, _IMMERSIVE_BOTTOM_THRESHOLD + 80)
                    sizes[0] = max(200, total - sizes[1])
                self._deck_splitter.setSizes(sizes)
            self._persist_splitter_sizes()
        finally:
            self._splitter_guard = False
            self._immersive_root_sizes = None
            self._immersive_deck_sizes = None
        self._layout_context_overlay()

    def _schedule_play(self) -> None:
        self._play_token += 1
        token = self._play_token
        QTimer.singleShot(_PLAY_SETTLE_MS, lambda t=token: self._delayed_play(t))

    def _delayed_play(self, token: int) -> None:
        if token != self._play_token:
            return
        item = self.current_item()
        if item is None or not item.available:
            return
        if not media_capabilities(item).play:
            return
        self.player.play()
        self._sync_play_button()

    def _cancel_peaks_worker(self) -> None:
        """Cancel in-flight peaks without blocking the UI thread."""
        self._peaks_token = None
        worker = self._peaks_worker
        self._peaks_worker = None
        if worker is None:
            return
        try:
            worker.finished_ok.disconnect(self._on_peaks_ok)
            worker.failed.disconnect(self._on_peaks_failed)
        except (TypeError, RuntimeError):
            pass
        if worker.isRunning():
            worker.cancel()
            self._peaks_orphans.add(worker)

            def _retire(w: PeaksWorker = worker) -> None:
                self._peaks_orphans.discard(w)

            worker.finished.connect(_retire)
        else:
            self._peaks_orphans.discard(worker)

    def _peaks_window(
        self, item: MediaItem, parent: MediaItem | None
    ) -> tuple[float, float]:
        if (
            item.is_segment
            and not item.is_cropped_file(parent)
            and item.in_ms is not None
            and item.out_ms is not None
        ):
            file_dur_ms = 0.0
            if parent and parent.duration_sec and parent.duration_sec > 0:
                file_dur_ms = parent.duration_sec * 1000.0
            if file_dur_ms > 0:
                return item.in_ms / file_dur_ms, item.out_ms / file_dur_ms
        return 0.0, 1.0

    def _request_peaks(self, item: MediaItem, parent: MediaItem | None) -> None:
        self._cancel_peaks_worker()
        self.scrubber.set_peaks(None)
        if not media_capabilities(item).peaks:
            return

        start_frac, end_frac = self._peaks_window(item, parent)
        self._peaks_start_frac = start_frac
        self._peaks_end_frac = end_frac

        if (
            item.is_segment
            and not item.is_cropped_file(parent)
            and parent is not None
        ):
            duration_sec = parent.duration_sec
            file_size = parent.file_size
            date_modified = parent.date_modified
        else:
            duration_sec = item.duration_sec
            file_size = item.file_size
            date_modified = item.date_modified

        cached = self.catalog.get_peaks(item.path, file_size, date_modified)
        if cached is not None:
            _, peaks = cached
            self.scrubber.set_peaks(peaks, start_frac=start_frac, end_frac=end_frac)
            return

        if not ffmpeg_available():
            return

        self._peaks_token = item.path
        worker = PeaksWorker(
            self.catalog_path,
            item.path,
            file_size=file_size,
            date_modified=date_modified,
            duration_sec=duration_sec,
        )
        self._peaks_worker = worker
        worker.finished_ok.connect(self._on_peaks_ok)
        worker.failed.connect(self._on_peaks_failed)
        worker.start()

    def _on_peaks_ok(self, payload: object) -> None:
        if not isinstance(payload, dict):
            return
        path = payload.get("path")
        peaks = payload.get("peaks")
        if path != self._peaks_token or not isinstance(peaks, (bytes, bytearray)):
            return
        self.scrubber.set_peaks(
            bytes(peaks),
            start_frac=self._peaks_start_frac,
            end_frac=self._peaks_end_frac,
        )

    def _on_peaks_failed(self, message: str) -> None:
        if self._peaks_token is None:
            return
        self.statusBar().showMessage(f"Waveform: {message}", 4000)

    def _style_status_badge(self, status: str) -> None:
        colors = {
            "hero": "#c45c26",
            "keep": "#2d6a4f",
            "skip": "#46648c",
            "unreviewed": "#5c5c56",
            "receipt": "#1b4332",
            "no_receipt": "#6c757d",
        }
        color = colors.get(status, "#333")
        self.status_badge.setStyleSheet(
            f"font-weight: bold; padding: 4px 10px; color: white; background: {color};"
        )

    def _style_rate_buttons(self, status: str | None) -> None:
        mapping = {
            "hero": self.btn_hero,
            "keep": self.btn_keep,
            "skip": self.btn_skip,
        }
        for key, btn in mapping.items():
            if status == key:
                bg, fg = _RATE_BTN_COLORS[key]
                btn.setStyleSheet(
                    f"QPushButton#rateBtn {{ background-color: {bg}; color: {fg}; "
                    f"border: 1px solid {bg}; }}"
                )
            else:
                btn.setStyleSheet("")
        self.btn_clear.setStyleSheet("")

    def _style_crop_mode_chip(self, status: str) -> None:
        bg, fg = _RATE_BTN_COLORS.get(status, ("#6b5b2e", "#fff"))
        self.crop_mode_chip.setStyleSheet(
            f"QLabel#cropModeChip {{ background: {bg}; color: {fg}; "
            f"font-weight: bold; padding: 4px 10px; border-radius: 2px; }}"
        )

    def _apply_rating_mode_chrome(self, item: MediaItem) -> None:
        """H/K/X always follow the source clip. CROP chip is informational."""
        pin = self._selected_pin() if self._can_pin() else None
        if pin is not None:
            self.crop_mode_chip.setText(f"CROP · {pin.status.upper()}")
            self.crop_mode_chip.setVisible(True)
            self._style_crop_mode_chip(pin.status)
        else:
            self.crop_mode_chip.clear()
            self.crop_mode_chip.setVisible(False)
        self._style_rate_buttons(item.status)

    def _apply_status_chrome(self, item: MediaItem) -> None:
        if item.status == "unreviewed":
            self.status_badge.setText("UNREVIEWED")
            self.status_badge.setVisible(True)
            self._style_status_badge("unreviewed")
        elif (
            item.is_segment
            and media_capabilities(item).encode_dnxhr
            and item.status in ("hero", "keep")
        ):
            if item.has_receipt:
                self.status_badge.setText("RESOLVE ✓")
                self._style_status_badge("receipt")
            else:
                self.status_badge.setText("NO RECEIPT")
                self._style_status_badge("no_receipt")
            self.status_badge.setVisible(True)
        else:
            self.status_badge.clear()
            self.status_badge.setVisible(False)
        self._apply_rating_mode_chrome(item)

    def _classify_deck_state(self) -> str:
        counts = self.catalog.counts_by_status()
        src_total = sum(counts["sources"].values())
        if src_total == 0:
            return "catalog_empty"
        if self._filters_at_defaults() and self.catalog.funnel_unreviewed_count() == 0:
            return "done"
        return "filter_empty"

    def _filters_at_defaults(self) -> bool:
        return (
            self.filter_combo.currentData() == "all"
            and self.kind_combo.currentData() == "all"
            and self.hide_skip.isChecked()
            and not self.hide_processed.isChecked()
            and not self.search_edit.text().strip()
        )

    def _format_active_filters(self) -> str:
        parts: list[str] = []
        mode = self.filter_combo.currentData()
        if mode != "all":
            parts.append(str(self.filter_combo.currentText()))
        kind = self.kind_combo.currentData()
        if kind != "all":
            parts.append(str(self.kind_combo.currentText()))
        if self.hide_skip.isChecked():
            parts.append("hiding ignore")
        if self.hide_processed.isChecked():
            parts.append("hiding processed")
        q = self.search_edit.text().strip()
        if q:
            parts.append(f'search "{q}"')
        return ", ".join(parts) if parts else "active filters"

    def reset_filters(self) -> None:
        self.filter_combo.blockSignals(True)
        self.kind_combo.blockSignals(True)
        self.hide_skip.blockSignals(True)
        self.hide_processed.blockSignals(True)
        self.search_edit.blockSignals(True)
        self.filter_combo.setCurrentIndex(0)
        self.kind_combo.setCurrentIndex(0)
        self.hide_skip.setChecked(True)
        self.hide_processed.setChecked(False)
        self.search_edit.clear()
        self.filter_combo.blockSignals(False)
        self.kind_combo.blockSignals(False)
        self.hide_skip.blockSignals(False)
        self.hide_processed.blockSignals(False)
        self.search_edit.blockSignals(False)
        self.on_filter_changed()

    def _show_empty_deck(self) -> None:
        state = self._classify_deck_state()
        counts = self.catalog.counts_by_status()
        src = counts["sources"]
        processed = counts["processed"]["sources"]
        drafts = counts["crop_selections_total"]
        unsent = counts["crops_without_receipts"]

        for btn in (
            self.btn_empty_reset_filters,
            self.btn_empty_export_files,
        ):
            btn.setVisible(False)

        if state == "catalog_empty":
            self.title_label.setText("Add media to begin")
            self.meta_label.setText(
                "Drop folders or files on the Stack, or use Add media"
            )
            self.filmstrip.set_catalog_empty(True)
            self.empty_actions.setVisible(False)
        elif state == "done":
            self.title_label.setText("Triage done")
            self.meta_label.setText(
                f"H{src['hero']} · K{src['keep']} · X{src['skip']} · "
                f"{processed} processed · {drafts} selections · {unsent} not encoded"
            )
            self.filmstrip.set_catalog_empty(False)
            self.btn_empty_export_files.setVisible(True)
            self.empty_actions.setVisible(True)
        else:
            self.title_label.setText("No clips match these filters")
            self.meta_label.setText(self._format_active_filters())
            self.filmstrip.set_catalog_empty(False)
            self.btn_empty_reset_filters.setVisible(True)
            self.empty_actions.setVisible(True)
        self.missing_actions.hide()
        self._clear_notes_ui()
        self._sync_context_overlay()
        self.player.load(None)
        self.player.set_segment_bounds(None, None)
        self.still_preview.clear()
        self.caption_preview.setText("Caption sidecar")
        self.preview_stack.setCurrentWidget(self.player)
        self.status_badge.clear()
        self.status_badge.setVisible(False)
        self.crop_mode_chip.clear()
        self.crop_mode_chip.setVisible(False)
        self._style_rate_buttons(None)
        self.scrubber.set_length_ms(0)
        self.scrubber.set_time_ms(0)
        self.scrubber.set_peaks(None)
        self.time_label.setText("0:00 / 0:00")
        self.rate_chip.setVisible(False)
        if self._pin_parent_id is not None and self._pins:
            self._persist_draft_pins()
        self._clear_pins_memory()
        self._refresh_pin_ui()
        self._clear_caption_ui()
        self._cancel_peaks_worker()
        self._sync_play_button()
        self._update_chrome()

    def _update_chrome(self) -> None:
        counts = self.catalog.counts_by_status()
        src = counts["sources"]
        src_total = sum(src.values())
        reviewed = src_total - self.catalog.funnel_unreviewed_count()
        drafts = counts["crop_selections_total"]
        unsent = counts["crops_without_receipts"]
        draft_word = "selection" if drafts == 1 else "selections"
        self.counts_label.setText(
            f"Reviewed {reviewed}/{src_total} · "
            f"H{src['hero']} K{src['keep']} · "
            f"{drafts} {draft_word} · {unsent} not encoded"
        )
        has = self.current_item() is not None
        item = self.current_item()
        caps = media_capabilities(item) if item else None
        can_play = bool(item and caps and caps.play)
        can_pin = bool(item and item.available and caps and caps.pin)
        can_av = can_pin and bool(caps and caps.crop_av)
        can_audio = can_pin and bool(caps and caps.crop_audio)
        self.btn_prev.setEnabled(has)
        self.btn_next.setEnabled(has and self.index < len(self.items) - 1)
        for b in (self.btn_hero, self.btn_keep, self.btn_skip, self.btn_clear):
            b.setEnabled(has)
        show_transport = can_play or not has  # stills hide play/scrubber; empty keeps chrome
        self.btn_play.setEnabled(can_play)
        self.btn_play.setVisible(show_transport)
        self.scrubber.setEnabled(can_play)
        self.scrubber.setVisible(show_transport)
        self.time_label.setVisible(show_transport)
        self.scrubber.set_create_allowed(can_pin)
        self.kind_toggle.setVisible(can_pin and show_transport)
        mark_ok = can_pin and show_transport
        self.btn_mark_in.setVisible(mark_ok)
        self.btn_mark_out.setVisible(mark_ok)
        self.btn_mark_in.setEnabled(can_pin)
        self.btn_mark_out.setEnabled(can_pin)
        self.scrub_hint.setVisible(
            mark_ok and not self._pins and self._provisional is None
        )
        if self.caption_panel.isVisible():
            self._update_caption_chrome_buttons(item)
        self.btn_kind_video.setVisible(can_av)
        self.btn_kind_video.setEnabled(can_av)
        self.btn_kind_audio.setEnabled(can_audio)
        if can_pin and can_audio and not can_av and self._crop_kind != "audio":
            self._crop_kind = "audio"
            self.btn_kind_video.blockSignals(True)
            self.btn_kind_audio.blockSignals(True)
            self.btn_kind_video.setChecked(False)
            self.btn_kind_audio.setChecked(True)
            self.btn_kind_video.blockSignals(False)
            self.btn_kind_audio.blockSignals(False)
        elif can_pin and not can_audio and self._crop_kind == "audio":
            self._crop_kind = "av"
            self.btn_kind_video.blockSignals(True)
            self.btn_kind_audio.blockSignals(True)
            self.btn_kind_video.setChecked(True)
            self.btn_kind_audio.setChecked(False)
            self.btn_kind_video.blockSignals(False)
            self.btn_kind_audio.blockSignals(False)
        self.btn_clear_pins.setEnabled(can_pin and bool(self._pins))
        self.btn_delete_pin.setEnabled(
            can_pin and self._selected_pin() is not None
        )
        self._update_rate_chip()
        self._sync_context_overlay()

    # --- Actions ---------------------------------------------------------

    def set_status(self, status: str) -> None:
        rows = self.filmstrip.selected_rows()
        if len(rows) > 1:
            self._set_status_rows(rows, status)
            return
        item = self.current_item()
        if not item:
            return
        if not self._guard_catalog_write(silent=True):
            return
        self._flush_notes()
        if status == "skip":
            self._persist_draft_pins()
            self._sync_item_draft_accents(item)
        self.catalog.set_status(item.id, status)
        item.status = status
        self._apply_status_chrome(item)

        if not self._item_matches_filter(item):
            del self.items[self.index]
            if self.index >= len(self.items):
                self.index = max(0, len(self.items) - 1)
            self.filmstrip.set_items(self.items, self.index)
            self.show_current()
            return

        self.filmstrip.update_item_at(self.index, item)
        self._update_chrome()
        if status in ("hero", "keep", "skip"):
            self._schedule_advance()

    def _set_status_rows(self, rows: list[int], status: str) -> None:
        """Rate a filmstrip multi-selection in one guarded batch write.

        No auto-advance here: the user picked these clips deliberately, so
        jumping the deck afterwards would lose their place.
        """
        targets = [self.items[row] for row in rows if 0 <= row < len(self.items)]
        if not targets:
            return
        if not self._guard_catalog_write(silent=True):
            return
        self._flush_notes()
        if status == "skip":
            self._persist_draft_pins()
            for item in targets:
                self._sync_item_draft_accents(item)
        self.catalog.set_status_many([item.id for item in targets], status)
        for item in targets:
            item.status = status

        current = self.current_item()
        dropped = {
            item.id for item in targets if not self._item_matches_filter(item)
        }
        if dropped:
            keep_id = (
                None if current is None or current.id in dropped else current.id
            )
            self.reload_items(keep_id=keep_id)
        else:
            for row in rows:
                if 0 <= row < len(self.items):
                    self.filmstrip.update_item_at(row, self.items[row])
            if current is not None:
                self._apply_status_chrome(current)
        self._update_chrome()
        count = len(targets)
        self.statusBar().showMessage(
            f"Rated {count} clip{'' if count == 1 else 's'} → {_status_label(status)}", 3000
        )

    def _on_filmstrip_selection(self, rows: list) -> None:
        count = len(rows)
        if count > 1 and count != self._selection_hint_count:
            self.statusBar().showMessage(
                f"{count} clips selected — H / K / X (Ignore) rates all of them", 4000
            )
        self._selection_hint_count = count

    def _schedule_advance(self) -> None:
        self._advance_token += 1
        token = self._advance_token
        QTimer.singleShot(
            _ADVANCE_PAUSE_MS, lambda t=token: self._delayed_advance(t)
        )

    def _delayed_advance(self, token: int) -> None:
        if token != self._advance_token:
            return
        self.next_clip()

    def _item_matches_filter(self, item: MediaItem) -> bool:
        kinds = self._media_kinds_filter()
        if kinds is not None and item.media_kind not in kinds:
            return False
        mode = self.filter_combo.currentData()
        if mode == "processed":
            return item.is_processed
        if self.hide_processed.isChecked() and item.is_processed:
            return False
        if mode == "unreviewed":
            return item.status == "unreviewed"
        if mode == "selects":
            return item.status in ("hero", "keep")
        if mode in ("hero", "keep", "skip"):
            return item.status == mode
        if (
            self.hide_skip.isChecked()
            and item.status == "skip"
            and not item.has_draft_crops
        ):
            return False
        return True

    def _sync_item_draft_accents(self, item: MediaItem) -> None:
        """Refresh draft_hero/keep on a stack item from pins or the catalog."""
        if not item.is_source:
            item.draft_hero = False
            item.draft_keep = False
            return
        if item.id == self._pin_parent_id:
            statuses = {
                p.status for p in self._pins if p.status in ("hero", "keep")
            }
        else:
            statuses = {
                d.status for d in self.catalog.get_crop_selections(item.id)
            }
        item.draft_hero = "hero" in statuses
        item.draft_keep = "keep" in statuses

    def _refresh_filmstrip_draft_accents(self, parent_id: int) -> None:
        """Repaint a source tile after its draft set changes."""
        for row, item in enumerate(self.items):
            if item.id != parent_id:
                continue
            self._sync_item_draft_accents(item)
            if (
                self.hide_skip.isChecked()
                and item.status == "skip"
                and not item.has_draft_crops
            ):
                # Drafts cleared on an ignored source — drop it from the funnel.
                keep_id = None
                current = self.current_item()
                if current is not None and current.id != parent_id:
                    keep_id = current.id
                self.reload_items(keep_id=keep_id)
                return
            self.filmstrip.update_item_at(row, item)
            return

    def prev_clip(self) -> None:
        if self.index <= 0:
            return
        self._flush_notes()
        self.index -= 1
        self.show_current()

    def next_clip(self) -> None:
        if self.index >= len(self.items) - 1:
            self._flush_notes()
            self.reload_items(keep_id=None)
            if self.items:
                self.index = min(self.index, len(self.items) - 1)
                self.show_current()
            return
        self._flush_notes()
        self.index += 1
        self.show_current()

    def _on_notes_changed(self) -> None:
        self._notes_dirty = True
        draft = sanitize_note_entry(self.notes_edit.toPlainText())
        btn = getattr(self, "btn_save_note", None)
        if btn is not None:
            btn.setEnabled(bool(draft))

    def _handle_notes_edit_key(self, et, event) -> bool | None:
        """Enter saves; Shift+Enter inserts a newline. None = not our key."""
        key = event.key()
        if key not in (Qt.Key_Return, Qt.Key_Enter):
            return None
        if event.modifiers() & Qt.ShiftModifier:
            return False
        if et == QEvent.ShortcutOverride:
            event.accept()
            return True
        self._save_note_entry()
        return True

    def _load_notes_from_item(self, item: MediaItem) -> None:
        self._notes = parse_note_entries(item.notes)
        self._note_edit_index = None
        self._clear_notes_composer()
        self._refresh_notes_list()

    def _clear_notes_ui(self) -> None:
        self._notes = []
        self._note_edit_index = None
        self._clear_notes_composer()
        self._refresh_notes_list()

    def _clear_notes_composer(self) -> None:
        self.notes_edit.blockSignals(True)
        self.notes_edit.clear()
        self.notes_edit.blockSignals(False)
        self._notes_dirty = False
        btn = getattr(self, "btn_save_note", None)
        if btn is not None:
            btn.setEnabled(False)

    def _note_wrap_width(self) -> int:
        vw = self.notes_list.viewport().width()
        if vw <= 0:
            vw = self.notes_list.width() - 2 * self.notes_list.frameWidth()
        return max(40, vw - 8)

    def _note_item_height(self, text: str) -> int:
        fm = self.notes_list.fontMetrics()
        width = self._note_wrap_width()
        rect = fm.boundingRect(0, 0, width, 8000, Qt.TextWordWrap, text)
        return max(fm.height() + 8, rect.height() + 10)

    def _refresh_notes_list(self) -> None:
        self.notes_list.blockSignals(True)
        self.notes_list.clear()
        width = self._note_wrap_width()
        for text in self._notes:
            item = QListWidgetItem(text)
            item.setSizeHint(QSize(width, self._note_item_height(text)))
            self.notes_list.addItem(item)
        self.notes_list.blockSignals(False)
        self._sync_context_overlay()

    def _relayout_note_items(self) -> None:
        if getattr(self, "_notes_relayouting", False):
            return
        self._notes_relayouting = True
        try:
            width = self._note_wrap_width()
            for i, text in enumerate(self._notes):
                item = self.notes_list.item(i)
                if item is None:
                    continue
                item.setSizeHint(QSize(width, self._note_item_height(text)))
        finally:
            self._notes_relayouting = False

    def _save_note_entry(self) -> None:
        item = self.current_item()
        if not item:
            return
        draft = sanitize_note_entry(self.notes_edit.toPlainText())
        if not draft:
            return
        if not self._guard_catalog_write(silent=True):
            return
        if self._note_edit_index is not None and 0 <= self._note_edit_index < len(
            self._notes
        ):
            self._notes[self._note_edit_index] = draft
            self._note_edit_index = None
            msg = "Note updated"
        else:
            self._notes.append(draft)
            msg = "Note saved"
        text = join_note_entries(self._notes)
        self.catalog.set_notes(item.id, text)
        item.notes = text
        self._clear_notes_composer()
        self._refresh_notes_list()
        self.statusBar().showMessage(msg, 2000)

    def _remove_selected_note(self) -> None:
        row = self.notes_list.currentRow()
        if row < 0 or row >= len(self._notes):
            return
        if not self._guard_catalog_write(silent=True):
            return
        if self._note_edit_index == row:
            self._note_edit_index = None
            self._clear_notes_composer()
        elif self._note_edit_index is not None and self._note_edit_index > row:
            self._note_edit_index -= 1
        del self._notes[row]
        item = self.current_item()
        if item:
            text = join_note_entries(self._notes)
            self.catalog.set_notes(item.id, text)
            item.notes = text
        self._refresh_notes_list()
        self.statusBar().showMessage("Note removed", 2000)

    def _on_note_double_clicked(self, item: QListWidgetItem) -> None:
        row = self.notes_list.row(item)
        if row < 0 or row >= len(self._notes):
            return
        if self._notes_dirty:
            self._save_note_entry()
            if row >= len(self._notes):
                return
        self._note_edit_index = row
        self.notes_edit.blockSignals(True)
        self.notes_edit.setPlainText(self._notes[row])
        self.notes_edit.blockSignals(False)
        self._notes_dirty = False
        self.btn_save_note.setEnabled(True)
        self.notes_edit.setFocus()

    def _notes_list_context_menu(self, pos) -> None:
        row = self.notes_list.indexAt(pos).row()
        if row < 0 or row >= len(self._notes):
            return
        self.notes_list.setCurrentRow(row)
        menu = QMenu(self)
        act_del = menu.addAction("Delete note")
        chosen = menu.exec(self.notes_list.mapToGlobal(pos))
        if chosen == act_del:
            self._remove_selected_note()

    def _flush_notes(self, *, force: bool = False) -> None:
        if not self._notes_dirty:
            return
        item = self.current_item()
        if not item:
            self._notes_dirty = False
            return
        if not force and self._any_writer_job_running():
            return  # keep dirty; flush after the worker finishes
        draft = sanitize_note_entry(self.notes_edit.toPlainText())
        if draft:
            if self._note_edit_index is not None and 0 <= self._note_edit_index < len(
                self._notes
            ):
                self._notes[self._note_edit_index] = draft
            else:
                self._notes.append(draft)
            text = join_note_entries(self._notes)
            self.catalog.set_notes(item.id, text)
            item.notes = text
            self._note_edit_index = None
            self._clear_notes_composer()
            self._refresh_notes_list()
        else:
            self._note_edit_index = None
            self._notes_dirty = False

    def add_folder(self) -> None:
        paths = self.catalog.get_paths()
        start = str(paths.media) if paths is not None else ""
        folder = QFileDialog.getExistingDirectory(
            self,
            "Add folder of media (video, audio, images, captions)",
            start,
        )
        if folder:
            self._start_scan([Path(folder)])

    def add_files(self) -> None:
        paths = self.catalog.get_paths()
        start = str(paths.media) if paths is not None else ""
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "Add media files",
            start,
            media_file_dialog_filter(),
        )
        if files:
            self._start_scan([Path(f) for f in files])

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if self._drop_paths_acceptable(event):
            event.acceptProposedAction()
            self._set_drop_hover(True)
        else:
            self._set_drop_hover(False)
            event.ignore()

    def dragMoveEvent(self, event: QDragEnterEvent) -> None:
        if self._drop_paths_acceptable(event):
            event.acceptProposedAction()
            self._set_drop_hover(True)
        else:
            self._set_drop_hover(False)
            event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self._set_drop_hover(False)
        event.accept()

    def dropEvent(self, event: QDropEvent) -> None:
        self._set_drop_hover(False)
        paths = self._paths_from_drop(event)
        if paths:
            self._start_scan(paths)
            event.acceptProposedAction()
        else:
            event.ignore()

    def _local_paths_from_mime(
        self, event: QDragEnterEvent | QDropEvent
    ) -> list[Path]:
        mime = event.mimeData()
        if not mime.hasUrls():
            return []
        raw: list[Path] = []
        for url in mime.urls():
            if url.isLocalFile():
                raw.append(Path(url.toLocalFile()))
        return collect_drop_paths(raw)

    def _drop_paths_acceptable(self, event: QDragEnterEvent | QDropEvent) -> bool:
        return bool(self._local_paths_from_mime(event))

    def _paths_from_drop(self, event: QDropEvent) -> list[Path]:
        return self._local_paths_from_mime(event)

    def edit_project_folders(self) -> None:
        if not self._guard_catalog_write():
            return
        old_paths = self.catalog.get_paths()
        old_media = old_paths.media if old_paths else None
        dlg = ProjectPathsDialog(
            self.catalog,
            self,
        )
        if dlg.exec() != QDialog.Accepted:
            return
        new_paths = self.catalog.get_paths()
        if (
            old_media is not None
            and new_paths is not None
            and str(old_media).lower() != str(new_paths.media).lower()
        ):
            n = self.catalog.count_paths_with_prefix(str(old_media))
            if n > 0:
                answer = QMessageBox.question(
                    self,
                    "Relink media paths?",
                    f"Media folder changed.\n\n"
                    f"{n} catalog path(s) still start with:\n{old_media}\n\n"
                    f"Remap them to:\n{new_paths.media}?",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.Yes,
                )
                if answer == QMessageBox.Yes:
                    updated = self.catalog.remap_path_prefix(
                        str(old_media), str(new_paths.media)
                    )
                    clear_availability_cache()
                    self.reload_items(
                        keep_id=self.current_item().id if self.current_item() else None
                    )
                    self.statusBar().showMessage(
                        f"Settings updated · remapped {updated} path(s)", 6000
                    )
                    return
        self._refresh_pin_ui()
        self.statusBar().showMessage("Media and Export Settings updated", 4000)

    def reset_project_triage(self) -> None:
        """Reset all ratings to unreviewed and wipe every crop selection (clean slate)."""
        if not self._guard_catalog_write():
            return
        dlg = ResetTriageDialog(self.catalog, self.catalog_path, self)
        if dlg.exec() != QDialog.Accepted or not dlg.confirmed:
            return
        self._flush_notes()
        self._clear_pins_memory()
        try:
            result = self.catalog.reset_triage()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Reset failed", str(exc))
            return
        self.reload_items(keep_id=None)
        self.statusBar().showMessage(
            f"Reset — {result['statuses']} rating(s), "
            f"{result['drafts']} crop selection(s)",
            8000,
        )

    def remove_offline(self) -> None:
        if not self._guard_catalog_write():
            return
        self._flush_notes()
        offline = [
            item
            for item in self.catalog.list_media()
            if not path_is_file_quick(item.path)
        ]
        if not offline:
            QMessageBox.information(
                self,
                "Remove offline",
                "No offline files found.\n"
                "(Paths that respond within the quick probe are treated as present.)",
            )
            return
        offline_ids = {i.id for i in offline}
        safe: list[MediaItem] = []  # skip parents whose crop children are still online
        skipped_parents = 0
        for item in offline:
            if item.parent_id is None:
                children = self.catalog.children_of(item.id)
                if any(c.id not in offline_ids for c in children):
                    skipped_parents += 1
                    continue
            safe.append(item)
        if not safe:
            QMessageBox.information(
                self,
                "Remove offline",
                "Some sources with missing files still have present cropped-file "
                "rows in this catalog.\n\n"
                "Open a missing clip and use Files moved? Relink…, or remove "
                "those cropped rows first.",
            )
            return
        names = "\n".join(f"• {i.display_name}" for i in safe[:20])
        more = f"\n… and {len(safe) - 20} more" if len(safe) > 20 else ""
        note = ""
        if skipped_parents:
            note = (
                f"\n\n({skipped_parents} source(s) with missing files kept because "
                "they still have present cropped-file rows.)"
            )
        answer = QMessageBox.question(
            self,
            "Remove offline",
            f"Remove {len(safe)} offline row(s) from the catalog?\n"
            "Media files on disk are never deleted.\n\n"
            f"{names}{more}{note}",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        deleted = self.catalog.delete_media([i.id for i in safe])
        clear_availability_cache()
        self.reload_items(keep_id=None)
        self.statusBar().showMessage(
            f"Removed {deleted} offline row(s) from the catalog", 8000
        )

    def _filmstrip_context_menu(self, pos) -> None:
        row = self.filmstrip.list.indexAt(pos).row()
        if row < 0 or row >= len(self.items):
            return
        item = self.items[row]
        offline = not path_is_file_quick(item.path)
        if not offline:
            return
        if self.index != row:
            self._flush_notes()
            self.index = row
            self.show_current()
        menu = QMenu(self)
        act_relink = menu.addAction("Files moved? Relink…")
        chosen = menu.exec(self.filmstrip.list.mapToGlobal(pos))
        if chosen == act_relink:
            self._relink_current_missing()

    def _relink_current_missing(self) -> None:
        item = self.current_item()
        example = str(item.path) if item is not None else None
        seed_old = None
        if item is not None:
            paths = self.catalog.get_paths()
            media = str(paths.media) if paths is not None else ""
            item_path = str(item.path)
            if media and item_path.lower().startswith(media.lower().rstrip("\\/")):
                seed_old = media
            else:
                parent = Path(item.path).parent
                seed_old = str(parent) if str(parent).strip() else None
        self.relink_paths(seed_old=seed_old, example_path=example)

    def relink_paths(
        self,
        *,
        seed_old: str | None = None,
        example_path: str | None = None,
    ) -> None:
        if not self._guard_catalog_write():
            return
        self._flush_notes()
        dlg = RelinkPathsDialog(
            self.catalog,
            self,
            seed_old=seed_old,
            example_path=example_path,
        )
        if dlg.exec() != QDialog.Accepted:
            return
        clear_availability_cache()
        self.reload_items(
            keep_id=self.current_item().id if self.current_item() else None
        )
        self.statusBar().showMessage(
            f"Remapped {dlg.updated_count} media path(s)", 8000
        )

    def _any_writer_job_running(self) -> bool:
        # Scan/crop hold the catalog. Encode and peaks must not block triage.
        return any(
            w is not None and w.isRunning()
            for w in (
                self._scan_worker,
                self._crop_worker,
            )
        )

    def _any_job_running(self) -> bool:
        return any(
            w is not None and w.isRunning()
            for w in (
                self._scan_worker,
                self._crop_worker,
                self._encode_worker,
            )
        )

    def _reopen_ui_catalog(self) -> None:
        """Reopen the UI Catalog after a worker finished mutating the DB.

        Workers own short-lived Catalog connections; reopening drops stale UI
        connection state and ensures subsequent reads see committed writes.
        """
        try:
            self.catalog.close()
        except Exception:  # noqa: BLE001
            pass
        self.catalog = Catalog(self.catalog_path)

    def _guard_catalog_write(self, *, silent: bool = False) -> bool:
        """Block UI catalog writers while scan/crop/encode owns the DB."""
        if not self._any_writer_job_running():
            return True
        if silent:
                self.statusBar().showMessage(
                "Busy — wait for the current job to finish", 3000
            )
        else:
            QMessageBox.information(
                self,
                "Busy",
                "Wait for the current scan, crop write, or Encode (DNxHR) to finish.",
            )
        return False

    def start_media_scan(self, folder: Path) -> None:
        """Scan a media folder into the catalog (used at startup and from Add Media Folder)."""
        self._start_scan([Path(folder)])

    def _start_scan(self, paths: list[Path]) -> None:
        if self._any_job_running():
            QMessageBox.information(
                self,
                "Busy",
                "Wait for the current scan, crop write, or Encode (DNxHR) to finish.",
            )
            return
        self._flush_notes()
        self.statusBar().showMessage("Scanning…")
        self._scan_worker = ScanWorker(self.catalog_path, paths)
        self._scan_worker.progress.connect(self._on_scan_progress)
        self._scan_worker.finished_ok.connect(self._on_scan_done)
        self._scan_worker.failed.connect(self._on_scan_failed)
        self._scan_worker.finished.connect(lambda: self._set_job_busy(False))
        self._scan_worker.start()
        self._set_job_busy(True)

    def _on_scan_progress(self, i: int, total: int, path: str) -> None:
        name = Path(path).name
        self.statusBar().showMessage(f"Scanning {i}/{total}: {name}")

    def _on_scan_done(self, result: object) -> None:
        assert isinstance(result, ScanResult)
        self._set_job_busy(False)
        self._reopen_ui_catalog()
        self._flush_notes()
        self.reload_items(keep_id=None)
        QTimer.singleShot(0, self._focus_playlist_if_ready)
        parts = [
            f"added {result.added}",
            f"updated {result.updated}",
            f"unchanged {result.unchanged}",
            f"skipped {result.skipped}",
        ]
        if result.unsupported:
            parts.append(f"unsupported {result.unsupported}")
        self.statusBar().showMessage(f"Scan done — {', '.join(parts)}", 8000)
        if result.unsupported:
            sample = result.unsupported_names
            listed = "\n".join(f"• {name}" for name in sample)
            extra = ""
            if result.unsupported > len(sample):
                extra = f"\n…and {result.unsupported - len(sample)} more"
            QMessageBox.information(
                self,
                "Unsupported files skipped",
                f"{result.unsupported} file(s) were not added "
                f"(not a supported media type (video, audio, image, or caption)):\n\n"
                f"{listed}{extra}",
            )

    def _on_scan_failed(self, message: str) -> None:
        self._set_job_busy(False)
        self._reopen_ui_catalog()  # scan may have committed partial inserts
        self.reload_items(
            keep_id=self.current_item().id if self.current_item() else None
        )
        QMessageBox.critical(self, "Scan failed", message)
        self.statusBar().showMessage("Scan failed", 5000)

    def export_data(self, kind: str) -> None:
        self._flush_notes()
        if kind == "csv":
            path, _ = QFileDialog.getSaveFileName(
                self, "Export CSV", "triage.csv", "CSV (*.csv)"
            )
            if not path:
                return
            n = export_csv(self.catalog, Path(path))
        elif kind == "json":
            path, _ = QFileDialog.getSaveFileName(
                self, "Export JSON", "triage.json", "JSON (*.json)"
            )
            if not path:
                return
            n = export_json(self.catalog, Path(path))
        elif kind == "edl":
            path, _ = QFileDialog.getSaveFileName(
                self,
                "Export EDL (approximate)",
                "triage.edl",
                "EDL (*.edl);;All files (*.*)",
            )
            if not path:
                return
            n = export_edl(self.catalog, Path(path))
            self.statusBar().showMessage(
                f"Exported {n} EDL events to {path} "
                "(approximate: non-drop, rounded fps)",
                10000,
            )
            return
        else:
            path, _ = QFileDialog.getSaveFileName(
                self,
                "Export Hero+Keep paths",
                "triage_selects.txt",
                "Text (*.txt)",
            )
            if not path:
                return
            n = export_select_paths(self.catalog, Path(path))
        self.statusBar().showMessage(f"Exported {n} rows to {path}", 8000)

    def export_files(self, mode: str | None = None) -> None:
        """Open the Export selects sheet. Every batch is decided here, then runs."""
        self._flush_notes()
        if self._any_job_running():
            QMessageBox.information(
                self,
                "Busy",
                "Wait for the current scan, crop write, or Encode (DNxHR) to finish.",
            )
            return

        if self._pin_parent_id is not None and self._pins:  # include on-screen drafts
            self._persist_draft_pins()

        ctx = self._export_files_context()
        if not ctx.can_write_selects and not ctx.can_encode:
            QMessageBox.information(
                self,
                "Nothing to export",
                "Nothing to write. Rate a clip Hero or Keep, mark a crop "
                "with Shift+drag or I / O, then try again.",
            )
            return

        needs_ffmpeg = ctx.selection_total > 0 or ctx.can_encode
        if needs_ffmpeg and not ffmpeg_available():
            dlg = FFmpegSetupDialog(self)
            dlg.exec()
            refresh_ffmpeg_cache()
            self._update_ffmpeg_ui()
            if not ffmpeg_available():
                return

        if mode not in ("selects", "encode", "selects_encode"):
            mode = "selects" if ctx.can_write_selects else "encode"

        dlg = ExportFilesDialog(mode, self.catalog, ctx, self)
        if dlg.exec() != QDialog.Accepted:
            return
        if dlg.mode in ("selects", "selects_encode"):
            self._start_write_selects(dlg, ctx)
        else:
            self._start_encode(dlg, ctx)

    def _export_files_context(self) -> ExportFilesContext:
        """Snapshot drafts, stills, wholes, and unsent crops."""
        audio_fmt = self.catalog.get_audio_crop_format()
        selection_jobs: list[tuple[MediaItem, list[CropSelection]]] = []
        projected: list[MediaItem] = []
        parents: dict[int, MediaItem] = {}
        for parent_id, drafts in self.catalog.list_all_crop_selections().items():
            parent = self.catalog.get(parent_id)
            if parent is None:
                continue
            selection_jobs.append((parent, drafts))
            parents[parent.id] = parent
            projected.extend(
                projected_crop_items(
                    parent, _draft_ranges(drafts), audio_format=audio_fmt
                )
            )
        resolve_new = self.catalog.crops_without_receipts()
        resolve_all = self.catalog.segments_for_encode()
        for seg in (*resolve_new, *resolve_all):
            if seg.parent_id and seg.parent_id not in parents:
                parent = self.catalog.get(seg.parent_id)
                if parent is not None:
                    parents[seg.parent_id] = parent
        return ExportFilesContext(
            selection_jobs=selection_jobs,
            projected=projected,
            encode_new=resolve_new,
            encode_all=resolve_all,
            parents=parents,
            stills=still_select_items(self.catalog),
            wholes=whole_select_items(self.catalog),
        )

    def _remember_export_folder(self, dlg: ExportFilesDialog) -> None:
        if dlg.open_folder_when_done:
            self._open_export_folder = export_folder_to_open(
                dlg.mode, dlg.selects_dir, dlg.encode_dir
            )
        else:
            self._open_export_folder = None
        self._write_resolve_csv = dlg.write_resolve_csv
        if dlg.mode in ("encode", "selects_encode"):
            self._handoff_csv_dir = dlg.encode_dir
            self._handoff_csv_encode = True
        else:
            self._handoff_csv_dir = dlg.selects_dir
            self._handoff_csv_encode = False

    def _maybe_open_export_folder(self) -> None:
        folder = self._open_export_folder
        self._open_export_folder = None
        if folder is None:
            return
        open_local_folder(folder)

    def _parents_for_items(self, items: list[MediaItem]) -> dict[int, MediaItem]:
        parents: dict[int, MediaItem] = {}
        for item in items:
            pid = item.parent_id
            if pid is None or pid in parents:
                continue
            parent = self.catalog.get(pid)
            if parent is not None:
                parents[pid] = parent
        return parents

    def _items_from_encode_written(self, result: EncodeResult) -> list[MediaItem]:
        items: list[MediaItem] = []
        seen: set[int] = set()
        for crop_id, _dest in result.written or []:
            if crop_id in seen:
                continue
            seen.add(crop_id)
            item = self.catalog.get(crop_id)
            if item is not None:
                items.append(item)
        return items

    def _write_handoff_csv(self, items: list[MediaItem]) -> str | None:
        """Write triage_resolve.csv next to this bag. Returns a status snippet."""
        dest_dir = self._handoff_csv_dir
        if not self._write_resolve_csv or dest_dir is None or not items:
            return None
        dest = dest_dir / RESOLVE_METADATA_CSV
        try:
            n = export_resolve_metadata_csv(
                items,
                dest,
                parents=self._parents_for_items(items),
                file_name_for=(
                    encode_match_filename if self._handoff_csv_encode else None
                ),
            )
        except OSError as exc:
            logging.getLogger("triage").exception(
                "Failed to write Resolve metadata CSV: %s", dest
            )
            return f"CSV failed ({exc})"
        return f"CSV {n}"

    def _start_write_selects(
        self, dlg: ExportFilesDialog, ctx: ExportFilesContext
    ) -> None:
        if dlg.selects_dir is None:
            return
        jobs = [
            CropJob(parent=parent, ranges=_draft_ranges(drafts))
            for parent, drafts in ctx.selection_jobs
        ]
        total = (
            sum(len(job.ranges) for job in jobs)
            + len(ctx.stills)
            + len(ctx.wholes)
        )
        if not total:
            return
        self._crop_worker = CropAllWorker(
            jobs,
            dlg.selects_dir,
            stills=ctx.stills,
            wholes=ctx.wholes,
            also_encode=dlg.mode == "selects_encode",
            encode_dir=dlg.encode_dir,
            catalog_path=self.catalog_path,
            overwrite=dlg.overwrite,
            timeout_sec=dlg.timeout_sec,
        )
        self._drafts_locked = True
        self._remember_export_folder(dlg)
        self._crop_worker.progress.connect(self._on_job_progress)
        self._crop_worker.file_written.connect(self._on_resolve_file_written)
        self._crop_worker.finished_ok.connect(self._on_crop_done)
        self._crop_worker.failed.connect(self._on_crop_failed)
        self._crop_worker.finished.connect(lambda: self._set_job_busy(False))
        self._begin_job("Writing selects", total)
        self._crop_worker.start()
        self._set_job_busy(True)

    def _start_encode(self, dlg: ExportFilesDialog, ctx: ExportFilesContext) -> None:
        if dlg.encode_dir is None:
            return
        items = dlg.encode_items()
        if not items:
            self.statusBar().showMessage(
                "Nothing to encode — every hero/keep crop already has a receipt",
                8000,
            )
            return
        self._remember_export_folder(dlg)
        self._encode_worker = EncodeWorker(
            items,
            dlg.encode_dir,
            dict(ctx.parents),
            overwrite=dlg.overwrite,
            skip_existing=not dlg.overwrite,
            timeout_sec=dlg.timeout_sec,
            profiles=self.catalog.get_encode_profiles(),
        )
        self._encode_worker.progress.connect(self._on_job_progress)
        self._encode_worker.file_written.connect(self._on_resolve_file_written)
        self._encode_worker.finished_ok.connect(self._on_encode_done)
        self._encode_worker.failed.connect(self._on_encode_failed)
        self._encode_worker.finished.connect(lambda: self._set_job_busy(False))
        self._begin_job("Encode (DNxHR)", len(items))
        self._encode_worker.start()
        self._set_job_busy(True)

    # --- batch progress ---------------------------------------------------

    def _begin_job(self, label: str, total: int) -> None:
        self._job_label = label
        self._job_started = time.monotonic()
        self.job_progress.setRange(0, max(0, total))
        self.job_progress.setValue(0)
        self.job_progress.setFormat("%v / %m")
        self.job_progress.setVisible(True)
        self.taskbar.set_value(0, total)
        noun = "file" if total == 1 else "files"
        self.statusBar().showMessage(f"{label} {total} {noun}…")

    def _job_eta(self, done: int, total: int) -> str:
        """Remaining time from the average so far, once there is one to average."""
        if self._job_started is None or done <= 0 or done >= total:
            return ""
        elapsed = time.monotonic() - self._job_started
        if elapsed < 2.0:
            return ""
        remaining = elapsed / done * (total - done)
        return f" · ~{_fmt_duration(remaining)} left"

    def _on_job_progress(self, i: int, total: int, name: str) -> None:
        if name.startswith("Encode ·") or name.startswith("Encode (DNxHR)"):
            self._job_label = "Encode (DNxHR)"
        if self.job_progress.maximum() != total:
            self.job_progress.setRange(0, total)
        self.job_progress.setValue(i)
        self.taskbar.set_value(i, total)
        self.statusBar().showMessage(
            f"{self._job_label} {i}/{total}: {name}{self._job_eta(i, total)}"
        )

    def _end_job(self, message: str) -> None:
        """Report the outcome in the status bar; modals are for errors only."""
        self.job_progress.setVisible(False)
        self.taskbar.clear()
        self._job_started = None
        self.statusBar().showMessage(message, 15000)

    def _on_crop_done(self, payload: object) -> None:
        assert isinstance(payload, dict)
        self._drafts_locked = False
        self._set_job_busy(False)
        crop_result: EncodeResult = payload["crop_result"]
        encode_result: EncodeResult | None = payload.get("encode_result")
        copy_result = payload.get("copy_result")
        new_ids: list[int] = payload.get("new_ids") or []
        orphans: list[str] = list(payload.get("orphans") or [])
        parent_ids: list[int] = list(payload.get("parent_ids") or [])
        crop_root = payload.get("selects_dir")
        orphan_roots: list[Path] = []
        if crop_root:
            orphan_roots.append(Path(crop_root))

        self._reopen_ui_catalog()
        self._flush_notes()

        unfinished = [
            pid for pid in parent_ids if self.catalog.get_crop_selections(pid)
        ]
        current = self.current_item()
        if current is not None and current.id in unfinished:
            keep_id: int | None = current.id
        elif new_ids:
            keep_id = new_ids[0]
        else:
            keep_id = current.id if current is not None else None
        self.reload_items(keep_id=keep_id, extra_ids=unfinished or None)
        showing = self.current_item()
        if showing is not None and showing.id in unfinished:
            self._load_draft_pins(showing.id)
        else:
            self._clear_pins_memory()
        self._refresh_pin_ui()

        if encode_result is not None:
            self._register_resolve_receipts(encode_result)

        csv_bit = None
        if encode_result is not None:
            csv_bit = self._write_handoff_csv(
                self._items_from_encode_written(encode_result)
            )
        elif not self._handoff_csv_encode:
            select_items: list[MediaItem] = []
            seen_ids: set[int] = set()
            for mid in new_ids:
                item = self.catalog.get(mid)
                if item is not None and item.id not in seen_ids:
                    seen_ids.add(item.id)
                    select_items.append(item)
            for item in (*still_select_items(self.catalog), *whole_select_items(self.catalog)):
                if item.id not in seen_ids:
                    seen_ids.add(item.id)
                    select_items.append(item)
            csv_bit = self._write_handoff_csv(select_items)

        msg = f"Selects done — crops ok {crop_result.ok}"
        if crop_result.existing:
            msg += f", already on disk {crop_result.existing}"
        if crop_result.failed:
            msg += f", failed {crop_result.failed}"
        if copy_result is not None:
            msg += (
                f" · copies {getattr(copy_result, 'copied', 0)}"
                f", skipped {getattr(copy_result, 'skipped', 0)}"
            )
        if encode_result is not None:
            msg += f" · Resolve ok {encode_result.ok}"
            if encode_result.existing:
                msg += f", already sent {encode_result.existing}"
            if encode_result.failed:
                msg += f", failed {encode_result.failed}"
            if encode_result.skipped:
                msg += f", skipped {encode_result.skipped}"
        if csv_bit:
            msg += f" · {csv_bit}"
        landed = crop_result.ok + crop_result.existing
        if landed and parent_ids:
            n = len(parent_ids) - len(unfinished)
            noun = "source" if n == 1 else "sources"
            msg += f" · {n} {noun} marked processed; originals unchanged"
            if unfinished:
                msg += f"; {len(unfinished)} kept visible with drafts left"
        self._end_job(msg)
        errors = list(crop_result.errors or [])
        if copy_result is not None:
            errors.extend(getattr(copy_result, "errors", None) or [])
        if encode_result and encode_result.errors:
            errors.extend(encode_result.errors)

        if orphans:
            names = "\n".join(Path(p).name for p in orphans[:20])
            more = f"\n… and {len(orphans) - 20} more" if len(orphans) > 20 else ""
            answer = QMessageBox.question(
                self,
                "Orphan crop files",
                f"{msg}\n\n"
                f"{len(orphans)} generated crop output(s) on disk are not in the "
                f"catalog (cancel mid-batch, failed insert, or leftover from earlier):\n\n"
                f"{names}{more}\n\n"
                "Delete these orphan crop outputs?\n\n"
                "Only generated crop files are removed — camera/source originals "
                "are never deleted.",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer == QMessageBox.Yes:
                deleted = 0
                for raw in orphans:
                    path = Path(raw)
                    if orphan_roots and not path_is_under(path, orphan_roots):
                        logging.getLogger("triage").warning(
                            "Refusing orphan delete outside crop/audio dirs: %s",
                            path,
                        )
                        errors.append(
                            f"Skipped delete (outside crop/audio folders): {path.name}"
                        )
                        continue
                    try:
                        path.unlink(missing_ok=True)
                        deleted += 1
                    except OSError as exc:
                        errors.append(f"Could not delete {path.name}: {exc}")
                self.statusBar().showMessage(
                    f"{msg} · deleted {deleted} orphan(s)", 10000
                )

        if errors:
            detail = "\n".join(errors[:30])
            if len(errors) > 30:
                detail += f"\n… and {len(errors) - 30} more"
            QMessageBox.warning(self, "Batch finished with issues", f"{msg}\n\n{detail}")
        self._maybe_open_export_folder()

    def _on_crop_failed(self, message: str) -> None:
        self._drafts_locked = False
        self._set_job_busy(False)
        self._open_export_folder = None
        self._reopen_ui_catalog()  # crop may have committed partial inserts
        self.reload_items(
            keep_id=self.current_item().id if self.current_item() else None
        )
        self._end_job("Export drafts failed")
        QMessageBox.critical(self, "Export drafts failed", message)

    def _register_resolve_receipts(self, result: EncodeResult) -> None:
        """Record DNxHR handoff receipts for successful encodes."""
        written = result.written or []
        if not written:
            return
        for crop_id, dest in written:
            self._register_resolve_receipt(crop_id, dest, result=result)

    def _register_resolve_receipt(
        self,
        crop_id: int,
        dest: Path,
        *,
        result: EncodeResult | None = None,
    ) -> None:
        try:
            crop = self.catalog.get(crop_id)
            status = crop.status if crop is not None else "keep"
            if status not in ("hero", "keep"):
                status = "keep"
            self.catalog.add_resolve_receipt(crop_id, dest, status=status)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger("triage").exception(
                "Failed to record Resolve receipt for crop %s: %s", crop_id, dest
            )
            if result is not None and result.errors is not None:
                result.errors.append(f"Receipt for crop {crop_id}: {exc}")

    def _on_resolve_file_written(self, crop_id: int, dest_path: str) -> None:
        self._register_resolve_receipt(crop_id, Path(dest_path))

    def _on_encode_done(self, result: object) -> None:
        assert isinstance(result, EncodeResult)
        self._set_job_busy(False)
        self._register_resolve_receipts(result)
        self.reload_items(
            keep_id=self.current_item().id if self.current_item() else None
        )
        csv_bit = self._write_handoff_csv(self._items_from_encode_written(result))
        msg = f"Encode (DNxHR) done — ok {result.ok}"
        if result.existing:
            msg += f", already sent {result.existing}"
        if result.failed:
            msg += f", failed {result.failed}"
        if result.skipped:
            msg += f", skipped {result.skipped}"
        if csv_bit:
            msg += f" · {csv_bit}"
        self._end_job(msg)
        if result.errors:
            detail = "\n".join(result.errors[:30])
            if len(result.errors) > 30:
                detail += f"\n… and {len(result.errors) - 30} more"
            QMessageBox.warning(
                self, "Encode (DNxHR) finished with issues", f"{msg}\n\n{detail}"
            )
        self._maybe_open_export_folder()

    def _on_encode_failed(self, message: str) -> None:
        self._set_job_busy(False)
        self._open_export_folder = None
        self._end_job("Encode (DNxHR) failed")
        QMessageBox.critical(self, "Encode (DNxHR) failed", message)

    def show_vlc_setup(self) -> None:
        dlg = VlcSetupDialog(self)
        dlg.exec()
        refresh_vlc_cache()
        self._refresh_setup_banners()

    def show_ffmpeg_setup(self) -> None:
        dlg = FFmpegSetupDialog(self)
        dlg.exec()
        refresh_ffmpeg_cache()
        self._refresh_setup_banners()

    def show_about(self) -> None:
        from triage import __copyright__, __version__
        from triage.freeze_pins import freeze_pins_for_about
        from triage.logging_setup import log_file_path
        from triage.resources import license_path, licenses_dir, notices_path

        pins_block = freeze_pins_for_about()
        frozen = bool(getattr(sys, "frozen", False))
        ff = resolve_ffmpeg() or "(not found — Help → FFmpeg setup…)"
        if frozen:
            ffmpeg_line = f"FFmpeg: {ff}\nFFmpeg resolution: system PATH"
        else:
            ffmpeg_line = f"FFmpeg: {ff}"
        vlc_path = resolve_vlc()
        if vlc_available():
            if vlc_path:
                vlc_line = f"VLC: {vlc_path}"
            else:
                vlc_line = "VLC: libVLC ok (install path not resolved)"
        else:
            vlc_line = "VLC: missing — Help → VLC setup…"
            if vlc_path:
                vlc_line += f"\nVLC path seen: {vlc_path}"
        own_license = license_path()
        own_license_line = (
            f"License: {own_license}"
            if own_license is not None
            else "License: LICENSE (see install folder)"
        )
        notices = notices_path()
        notices_line = (
            f"Notices: {notices}"
            if notices is not None
            else "Notices: THIRD_PARTY_NOTICES.md (see install folder)"
        )
        lic = licenses_dir()
        licenses_line = (
            f"Third-party license texts: {lic}"
            if lic is not None
            else "Third-party license texts: licenses/ folder (see install folder)"
        )
        unsigned_line = (
            "This Windows build may be unsigned — SmartScreen may warn.\n\n"
            if frozen
            else ""
        )
        log_line = f"Log file: {log_file_path()}\n"
        QMessageBox.information(
            self,
            "About Triage",
            f"Triage {__version__}\n"
            f"{__copyright__}\n\n"
            f"{unsigned_line}"
            "Local video triage for documentary selects.\n"
            "Originals are never modified.\n"
            "Catalog format 1 (mismatch → create a new catalog).\n\n"
            f"Catalog: {self.catalog_path}\n"
            f"{vlc_line}\n"
            f"{ffmpeg_line}\n"
            f"{pins_block}\n"
            f"{log_line}\n"
            "All rights reserved — see LICENSE. "
            "Official builds: personal / documentary use.\n"
            "Third-party (PySide6/Qt, etc.): own licenses.\n"
            f"{own_license_line}\n"
            f"{notices_line}\n"
            f"{licenses_line}",
        )

    def _update_vlc_ui(self) -> None:
        if vlc_available():
            return
        self.statusBar().showMessage(
            "VLC missing — click the banner or Help → VLC setup… "
            "(playback disabled until VLC is installed)",
            12000,
        )

    def _update_ffmpeg_ui(self) -> None:
        ok = ffmpeg_available()
        for act in getattr(self, "_batch_actions", ()):
            act.setEnabled(ok)
        btn = getattr(self, "btn_export_files", None)
        if btn is not None:
            btn.setEnabled(ok)
        empty = getattr(self, "btn_empty_export_files", None)
        if empty is not None:
            empty.setEnabled(ok)
        if ok:
            ff = resolve_ffmpeg()
            if ff:
                self.statusBar().showMessage(f"FFmpeg: {ff}", 4000)
            return
        self.statusBar().showMessage(
            "FFmpeg missing — click the banner or Help → FFmpeg setup… "
            "(posters, crops, Resolve, and waveforms disabled)",
            10000,
        )

    def show_shortcuts(self) -> None:
        QMessageBox.information(
            self,
            "Shortcuts",
            "Space — play/pause (restarts if clip ended; A/V only)\n"
            "↑ / ↓ — previous / next clip in the stack\n"
            "← / → — seek −5s / +5s (← restarts if under 5s in; A/V only)\n"
            "N — next clip\n"
            "H — hero (rates the clip/still, not the selected crop)\n"
            "K — keep (rates the clip/still, not the selected crop)\n"
            "X — ignore (hides when no draft crops remain; crops still export)\n"
            "Ctrl/Shift+click stack — multi-select; H/K/X rates all selected\n"
            "C — clear mark and all draft crops on this clip "
            "(files unchanged)\n"
            "Del — delete selected draft crop or selected note\n"
            "J / L — seek −5s / +5s (A/V only)\n"
            ", / . — seek −1s / +1s; with crop selected, nudge nearer edge "
            "(Ctrl+,/. = ±100ms)\n"
            "− / = — playback rate 0.5× / 1× / 1.5× / 2× (session-sticky)\n"
            "\nCrops (video/audio sources):\n"
            "Ctrl+I — Add media files; Ctrl+Shift+I — Add media folder\n"
            "Drop files and folders on the Stack (mixed selection)\n"
            "I / O — mark in/out at playhead (creates a draft crop)\n"
            "Shift+drag on scrubber — mark a crop (Shift can be pressed mid-drag)\n"
            "Alt+Shift+drag — create a crop inside an existing crop\n"
            "V / A — next mark is video or audio (toggles beside scrubber)\n"
            "Esc — cancel mark / deselect crop (clears CROP chip) / clear search\n"
            "Click a crop to select (CROP chip). Click again to cycle Hero/Keep\n"
            "Right-click a crop — Hero / Keep / Delete\n"
            "Drag crop edges to trim (hold still 1s for precision; seeks while trimming)\n"
            "Draft crops are saved in the catalog until you Export selects…\n"
            "File → Back up catalog… — checkpointed copy to backups/\n"
            "File → Reset triage… — type catalog name (backs up on OK)\n"
            "Missing clips: Files moved? Relink… on the deck or stack right-click\n"
            "Stills: preview + rate/notes only (no scrubber or crops).\n"
            "Notes — Enter saves a row; Shift+Enter new line; "
            "double-click to edit; Del removes.\n"
            "Captions (.srt/.vtt): cues + link to clip; click cue to seek.\n"
            "Multi-select cues → Crops from cues.\n"
            "\nExport selects… — write selects (crops, stills, wholes) and/or Encode (DNxHR)\n"
            "  (Not encoded yet is the encode default; Resolve CSV is on by default)\n"
            "Advanced — CSV, JSON, paths, EDL (approximate).\n"
            "Originals are never modified.\n"
            "\nScrubber: drag to seek; hold still 1s while dragging for finer control.",
        )

    def _rebuild_recent_menu(self) -> None:
        menu = getattr(self, "_recent_menu", None)
        if menu is None:
            return
        menu.clear()
        recent = get_recent_catalog_paths_raw()
        if not recent:
            empty = QAction("(no recent catalogs)", self)
            empty.setEnabled(False)
            menu.addAction(empty)
            return
        for path in recent:
            kind = catalog_missing_kind(path)
            label = recent_catalog_label(
                path,
                missing=kind is not None,
                drive_offline=kind == "drive_offline",
            )
            act = QAction(label, self)
            act.triggered.connect(
                lambda checked=False, p=path: self.switch_catalog(p)
            )
            menu.addAction(act)

    def new_catalog_dialog(self) -> None:
        path = create_project_folder(self)
        if path is None:
            return
        self.switch_catalog(
            path,
            opened_message=(
                "New catalog — drop folders or files on the Stack, or Add media"
            ),
        )

    def open_catalog_dialog(self) -> None:
        path = prompt_open_catalog(self)
        if path:
            self.switch_catalog(path)

    def switch_catalog(self, path: Path, *, opened_message: str | None = None) -> None:
        """Close the current catalog and open another .db in this window."""
        path = Path(path)
        if path.resolve() == self.catalog_path.resolve():
            self.statusBar().showMessage("Already open", 3000)
            return
        if not path_is_file_quick(path, use_cache=False):
            kind = catalog_missing_kind(path, use_cache=False)
            action = prompt_missing_catalog(
                self, path, drive_offline=kind == "drive_offline"
            )
            if action == "retry":
                invalidate_availability(path)
                if path_is_file_quick(path, use_cache=False):
                    self.switch_catalog(path, opened_message=opened_message)
                else:
                    QMessageBox.information(
                        self,
                        "Catalog missing",
                        f"Still can't reach {project_display_name(path)}.",
                    )
                    self._rebuild_recent_menu()
                return
            if action == "browse":
                self.open_catalog_dialog()
                return
            if action == "remove":
                remove_recent_catalog_path(path)
                self._rebuild_recent_menu()
                return
            self._rebuild_recent_menu()
            return

        self._shutdown_background_workers()
        self._flush_notes(force=True)
        if self._pin_parent_id is not None and self._pins:
            self._persist_draft_pins()
        self._save_session()
        self.player.load(None)
        try:
            self.catalog.close()
        except Exception:  # noqa: BLE001
            pass

        try:
            new_catalog = Catalog(path)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Catalog error", str(exc))
            try:
                self.catalog = Catalog(self.catalog_path)
            except Exception as reopen_exc:  # noqa: BLE001
                QMessageBox.critical(
                    self,
                    "Catalog error",
                    f"Could not reopen previous catalog:\n{reopen_exc}",
                )
            return

        self.catalog = new_catalog
        self.catalog_path = path
        self.filmstrip.set_cache_dir(path.parent)
        set_last_catalog_path(path)
        self.setWindowTitle(f"Triage — {project_display_name(path)}")
        self._clear_pins_memory()
        clear_availability_cache()
        self._restore_session()
        self.reload_items(keep_id=self._session_clip_id)
        QTimer.singleShot(0, self._focus_playlist_if_ready)
        self._refresh_setup_banners()
        self._update_chrome()
        self._rebuild_recent_menu()
        apply_default_paths(self.catalog)
        if opened_message:
            self.statusBar().showMessage(opened_message, 12000)
        else:
            self.statusBar().showMessage(f"Opened {project_display_name(path)}", 5000)

    def _shutdown_background_workers(self) -> None:
        self._cancel_peaks_worker()
        workers: list[QThread] = []
        for worker in (
            self._encode_worker,
            self._crop_worker,
            self._scan_worker,
            *list(self._peaks_orphans),
        ):
            if worker and worker.isRunning():
                self._disconnect_worker(worker)
                if hasattr(worker, "cancel"):
                    worker.cancel()
                workers.append(worker)
        for worker in workers:
            worker.wait(8000)
        self._drain_worker_resolve_receipts()
        self._peaks_worker = None
        self._peaks_orphans.clear()
        self._drafts_locked = False
        self._set_job_busy(False)

    def _drain_worker_resolve_receipts(self) -> None:
        """Register receipts for encodes finished after signals were disconnected."""
        for worker in (self._encode_worker, self._crop_worker):
            if worker is None:
                continue
            result = getattr(worker, "encode_result", None)
            if isinstance(result, EncodeResult):
                self._register_resolve_receipts(result)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._shutdown_background_workers()
        self.filmstrip.shutdown()
        self._flush_notes(force=True)
        if self._pin_parent_id is not None and self._pins:
            self._persist_draft_pins()
        if self._immersive:
            self._exit_immersive()
        self._persist_splitter_sizes()
        self._save_session()
        app = QApplication.instance()
        if app:
            app.removeEventFilter(self)
        self.player.release()
        self.catalog.close()
        super().closeEvent(event)

    def _set_job_busy(self, busy: bool) -> None:
        running = busy or any(
            w is not None and w.isRunning()
            for w in (
                self._scan_worker,
                self._crop_worker,
                self._encode_worker,
            )
        )
        if hasattr(self, "btn_cancel_job"):
            self.btn_cancel_job.setVisible(running)
            self.btn_cancel_job.setEnabled(running)
        if not running and hasattr(self, "job_progress"):
            self.job_progress.setVisible(False)
            self.taskbar.clear()
            self._job_started = None

    def _cancel_active_job(self) -> None:
        for worker in (self._crop_worker, self._encode_worker, self._scan_worker):
            if worker is not None and worker.isRunning() and hasattr(worker, "cancel"):
                worker.cancel()
                self.statusBar().showMessage("Cancelling…", 4000)
                return
        self._set_job_busy(False)

    @staticmethod
    def _disconnect_worker(worker: QThread) -> None:
        for name in ("progress", "finished_ok", "failed", "file_written"):
            sig = getattr(worker, name, None)
            if sig is None:
                continue
            try:
                sig.disconnect()
            except (TypeError, RuntimeError):
                pass
