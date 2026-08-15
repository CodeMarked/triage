"""Embedded VLC video player widget for HEVC playback."""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QEvent, QTimer, Qt, Signal
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QFrame, QVBoxLayout, QWidget

try:
    import vlc
except (ImportError, OSError):  # pragma: no cover
    # python-vlc raises OSError/FileNotFoundError when libvlc.dll is absent.
    vlc = None  # type: ignore


def disable_vlc_os_input(player) -> None:
    """Stop libVLC eating mouse/keys so Qt receives clicks and hotkeys.

    Embedded HWND output (especially Direct3D / ``--avcodec-hw``) otherwise
    steals the first click and Space. Safe no-op when methods are missing.
    """
    if player is None:
        return
    for name in ("video_set_mouse_input", "video_set_key_input"):
        fn = getattr(player, name, None)
        if fn is None:
            continue
        try:
            fn(False)
        except Exception:  # noqa: BLE001
            try:
                fn(0)
            except Exception:  # noqa: BLE001
                pass


class VlcPlayer(QWidget):
    """Minimal play/pause/seek player backed by libVLC."""

    position_changed = Signal(int, int)  # time_ms, length_ms (segment-local when clamped)
    segment_ended = Signal()
    surface_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._instance = None
        self._player = None
        self._error: str | None = None
        self._has_media = False
        self._media_path: Path | None = None
        self._length_cache_ms = 0
        self._pending_seek_ms: int | None = None
        self._scrubbing = False
        self._in_ms: int | None = None
        self._out_ms: int | None = None
        self._segment_ended_emitted = False
        self._rate = 1.0

        self._frame = QFrame(self)
        self._frame.setObjectName("vlcVideoFrame")
        self._frame.setStyleSheet("background-color: #111;")
        self._frame.setMinimumHeight(240)
        self._frame.setAttribute(Qt.WA_NativeWindow, True)
        # Transparent child so Qt hit-tests clicks after libVLC lets them through.
        self._click_layer = QWidget(self._frame)
        self._click_layer.setObjectName("videoClickLayer")
        self._click_layer.setFocusPolicy(Qt.NoFocus)
        self._click_layer.setAttribute(Qt.WA_StyledBackground, True)
        self._click_layer.setStyleSheet("background-color: rgba(0, 0, 0, 0);")
        self._frame.installEventFilter(self)
        self._click_layer.installEventFilter(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._frame)

        self._tick = QTimer(self)
        self._tick.setInterval(100)
        self._tick.timeout.connect(self._on_tick)

        if vlc is None:
            self._error = "python-vlc is not installed."
            return

        try:
            # Windows HEVC often needs hardware decode; let VLC decide.
            self._instance = vlc.Instance(
                "--no-video-title-show",
                "--quiet",
                "--avcodec-hw=any",
            )
            self._player = self._instance.media_player_new()
        except Exception as exc:  # noqa: BLE001
            self._error = f"Could not start libVLC: {exc}"
            self._instance = None
            self._player = None
            return

        # Bind output after the widget has a native winId.
        QTimer.singleShot(0, self._bind_window)

    @property
    def error(self) -> str | None:
        return self._error

    @property
    def in_ms(self) -> int | None:
        return self._in_ms

    @property
    def out_ms(self) -> int | None:
        return self._out_ms

    def set_scrubbing(self, active: bool) -> None:
        """While True, skip emitting position ticks so the scrubber stays put."""
        self._scrubbing = active

    def set_segment_bounds(self, in_ms: int | None, out_ms: int | None) -> None:
        """Clamp playback to [in_ms, out_ms]. None clears bounds (full file)."""
        self._in_ms = None if in_ms is None else max(0, int(in_ms))
        self._out_ms = None if out_ms is None else max(0, int(out_ms))
        if (
            self._in_ms is not None
            and self._out_ms is not None
            and self._out_ms < self._in_ms
        ):
            self._in_ms, self._out_ms = self._out_ms, self._in_ms
        self._segment_ended_emitted = False

    def set_rate(self, rate: float) -> None:
        """Set playback rate (libVLC). Sticky across seeks; reapply after load."""
        self._rate = float(rate)
        if self._player is not None:
            try:
                self._player.set_rate(self._rate)
            except Exception:  # noqa: BLE001
                pass

    def get_rate(self) -> float:
        return self._rate

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if obj is self._frame and event.type() == QEvent.Resize:
            self._layout_click_layer()
            return False
        if (
            event.type() == QEvent.MouseButtonPress
            and obj in (self._frame, self._click_layer)
            and isinstance(event, QMouseEvent)
            and event.button() == Qt.LeftButton
            and self._has_media
        ):
            self.surface_clicked.emit()
            return True
        return super().eventFilter(obj, event)

    def _layout_click_layer(self) -> None:
        self._click_layer.setGeometry(self._frame.rect())
        self._click_layer.raise_()

    def _bind_window(self) -> None:
        if not self._player:
            return
        wid = int(self._frame.winId())
        if sys.platform.startswith("win"):
            self._player.set_hwnd(wid)
        elif sys.platform.startswith("darwin"):
            self._player.set_nsobject(wid)
        else:
            self._player.set_xwindow(wid)
        # Re-apply after hwnd bind: some outputs reset input flags on attach.
        disable_vlc_os_input(self._player)
        self._layout_click_layer()
        QTimer.singleShot(0, self._layout_click_layer)

    def load(self, path: Path | str | None) -> None:
        if not self._player or not self._instance:
            return
        self._pending_seek_ms = None
        # Do not call stop(): it can block the UI thread (hang on rapid next_clip).
        # set_media() stops current media without that deadlock.
        self._has_media = False
        self._media_path = None
        self._length_cache_ms = 0
        self._segment_ended_emitted = False
        self._tick.stop()
        self.position_changed.emit(0, 0)
        if not path:
            self._player.set_media(None)
            self.set_segment_bounds(None, None)
            return
        self._media_path = Path(path)
        media = self._instance.media_new(str(self._media_path))
        self._player.set_media(media)
        self._bind_window()
        self._has_media = True
        self.set_rate(self._rate)
        self._tick.start()

    def play(self) -> None:
        if self._player:
            self._segment_ended_emitted = False
            self._player.play()
            if self._in_ms is not None:
                QTimer.singleShot(50, lambda: self.seek_ms(self._in_ms or 0))
                QTimer.singleShot(150, lambda: self.seek_ms(self._in_ms or 0))

    def pause(self) -> None:
        if self._player:
            self._player.pause()

    def stop(self) -> None:
        """Stop playback without calling blocking libvlc stop()."""
        if not self._player:
            return
        try:
            self._player.pause()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._player.set_media(None)
        except Exception:  # noqa: BLE001
            pass
        self._has_media = False
        self._media_path = None
        self._tick.stop()

    def toggle_pause(self) -> None:
        if not self._player:
            return
        if self.is_ended():
            self.restart()
            return
        if self._player.is_playing():
            self._player.pause()
        else:
            self._player.play()

    def is_playing(self) -> bool:
        return bool(self._player and self._player.is_playing())

    def _vlc_ended(self) -> bool:
        """True when libVLC itself is in Ended (not synthetic segment pause)."""
        if not self._player or vlc is None:
            return False
        try:
            return self._player.get_state() == vlc.State.Ended
        except Exception:  # noqa: BLE001
            return False

    def is_ended(self) -> bool:
        if not self._player or vlc is None:
            return False
        if self._segment_ended_emitted:
            return True
        return self._vlc_ended()

    def get_file_length_ms(self) -> int:
        if not self._player:
            return 0
        length = self._player.get_length()
        if length > 0:
            self._length_cache_ms = int(length)
        return self._length_cache_ms

    def get_length_ms(self) -> int:
        """Visible timeline length (segment duration when bounded)."""
        if self._in_ms is not None and self._out_ms is not None:
            return max(0, self._out_ms - self._in_ms)
        return self.get_file_length_ms()

    def get_time_ms(self) -> int:
        """Absolute file time in ms."""
        if not self._player:
            return 0
        if self.is_ended() and self._out_ms is not None:
            return self._out_ms
        if self.is_ended():
            length = self.get_file_length_ms()
            return length if length > 0 else 0
        t = self._player.get_time()
        if t < 0:
            return 0
        return int(t)

    def get_display_time_ms(self) -> int:
        """Time relative to segment in-point (or absolute if unbounded)."""
        t = self.get_time_ms()
        if self._in_ms is not None:
            return max(0, t - self._in_ms)
        return t

    def seek_ms(self, ms: int) -> None:
        """Seek using display/timeline coordinates (0 = segment start when bounded)."""
        if not self._player or not self._has_media:
            return
        absolute = self._display_to_absolute(ms)
        self._seek_absolute(absolute)

    def seek_absolute_ms(self, ms: int) -> None:
        """Seek using absolute file time."""
        if not self._player or not self._has_media:
            return
        self._seek_absolute(ms)

    def _display_to_absolute(self, display_ms: int) -> int:
        if self._in_ms is not None:
            return self._in_ms + max(0, int(display_ms))
        return max(0, int(display_ms))

    def _clamp_absolute(self, ms: int) -> int:
        target = int(ms)
        file_len = self.get_file_length_ms()
        if self._in_ms is not None:
            target = max(self._in_ms, target)
        else:
            target = max(0, target)
        if self._out_ms is not None:
            target = min(self._out_ms, target)
        elif file_len > 0:
            target = min(file_len, target)
        return target

    def _seek_absolute(self, ms: int) -> None:
        # Capture before clearing the synthetic segment-end flag.
        needs_resume = self._vlc_ended() or (
            self._player is not None and self._player.get_time() < 0
        )
        self._segment_ended_emitted = False
        file_len = self.get_file_length_ms()
        if file_len <= 0:
            self._pending_seek_ms = max(0, int(ms))
            if needs_resume:
                self._resume_from_ended()
            return

        target = self._clamp_absolute(ms)
        if needs_resume:
            self._pending_seek_ms = target
            self._resume_from_ended()
            QTimer.singleShot(50, lambda: self._apply_pending_seek(force=True))
            QTimer.singleShot(150, lambda: self._apply_pending_seek(force=True))
            return

        assert self._player is not None
        self._player.set_time(target)
        self._pending_seek_ms = None
        if not self._scrubbing:
            self.position_changed.emit(self.get_display_time_ms(), self.get_length_ms())

    def seek_relative(self, seconds: float) -> None:
        length = self.get_length_ms()
        if length <= 0 and not self.is_ended():
            if self._player:
                raw = self._player.get_length()
                if raw > 0:
                    self._length_cache_ms = int(raw)
                    length = self.get_length_ms()
        if length <= 0 and self._in_ms is None:
            return
        cur = self.get_display_time_ms()
        self.seek_ms(cur + int(seconds * 1000))

    def restart(self) -> None:
        start = self._in_ms if self._in_ms is not None else 0
        self._seek_absolute(start)
        if self._player and not self._player.is_playing() and not self._vlc_ended():
            self._player.play()

    def _resume_from_ended(self) -> None:
        """Leave libVLC Ended so seek/play work again.

        Bare play() often stays stuck at EOF on Windows. Re-applying the same
        media via set_media() matches what clip navigation already does, without
        calling the blocking stop() API.
        """
        if not self._player:
            return
        self._segment_ended_emitted = False
        if self._instance and self._media_path is not None:
            try:
                media = self._instance.media_new(str(self._media_path))
                self._player.set_media(media)
                self._has_media = True
                self.set_rate(self._rate)
            except Exception:  # noqa: BLE001
                pass
        # Avoid stop() — it can freeze the UI thread. Seek is applied via pending seek.
        self._bind_window()
        self._player.play()

    def _apply_pending_seek(self, force: bool = False) -> None:
        if self._pending_seek_ms is None or not self._player:
            return
        # set_time is ignored while still Ended; keep pending until resume sticks.
        if self._vlc_ended():
            return
        length = self.get_file_length_ms()
        if length <= 0 and not force:
            return
        target = self._clamp_absolute(self._pending_seek_ms)
        self._player.set_time(target)
        if self._player.is_playing() or force:
            self._pending_seek_ms = None
        if not self._scrubbing:
            self.position_changed.emit(self.get_display_time_ms(), self.get_length_ms())

    def _on_tick(self) -> None:
        if not self._player or not self._has_media:
            return
        if self._pending_seek_ms is not None:
            self._apply_pending_seek()
        if self._scrubbing:
            return

        time_abs = self.get_time_ms()
        if (
            self._out_ms is not None
            and time_abs >= self._out_ms
            and self._player.is_playing()
        ):
            self._player.pause()
            self._player.set_time(self._out_ms)
            if not self._segment_ended_emitted:
                self._segment_ended_emitted = True
                self.segment_ended.emit()

        self.position_changed.emit(self.get_display_time_ms(), self.get_length_ms())

    def release(self) -> None:
        self._tick.stop()
        self._has_media = False
        self._media_path = None
        if self._player:
            try:
                self._player.pause()
            except Exception:  # noqa: BLE001
                pass
            try:
                self._player.set_media(None)
            except Exception:  # noqa: BLE001
                pass
            self._player.release()
            self._player = None
        if self._instance:
            self._instance.release()
            self._instance = None
