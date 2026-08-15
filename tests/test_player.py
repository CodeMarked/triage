"""VLC embed input hand-off and click-to-pause surface."""

from __future__ import annotations

import pytest

from triage.player import disable_vlc_os_input


class _FakeVlcPlayer:
    def __init__(self) -> None:
        self.mouse: bool | int | None = None
        self.key: bool | int | None = None

    def video_set_mouse_input(self, value) -> None:
        self.mouse = value

    def video_set_key_input(self, value) -> None:
        self.key = value


class _BrokenSetter:
    def video_set_mouse_input(self, value) -> None:
        raise RuntimeError("nope")

    def video_set_key_input(self, value) -> None:
        raise RuntimeError("nope")


def test_disable_vlc_os_input_clears_mouse_and_keys() -> None:
    player = _FakeVlcPlayer()
    disable_vlc_os_input(player)
    assert player.mouse is False
    assert player.key is False


def test_disable_vlc_os_input_none_is_noop() -> None:
    disable_vlc_os_input(None)


def test_disable_vlc_os_input_missing_methods_is_noop() -> None:
    disable_vlc_os_input(object())


def test_disable_vlc_os_input_swallows_setter_errors() -> None:
    disable_vlc_os_input(_BrokenSetter())


class _FakeMedia:
    pass


class _FakeInstance:
    def __init__(self) -> None:
        self.paths: list[str] = []

    def media_new(self, path: str) -> _FakeMedia:
        self.paths.append(path)
        return _FakeMedia()


class _StubState:
    Ended = 6
    Playing = 3


class _StubVlc:
    """Avoid loading libvlc.dll — CI Windows runners do not install VLC."""

    State = _StubState

    class Instance:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def media_player_new(self) -> _FakeEndedPlayer:
            return _FakeEndedPlayer(ended=False)


class _FakeEndedPlayer:
    """Minimal stand-in for libVLC media_player after EOF."""

    def __init__(self, *, ended: bool = True) -> None:
        self.ended = ended
        self.media: object | None = None
        self.play_calls = 0
        self.seek_times: list[int] = []
        self._time = 12_000
        self._length = 12_000

    def get_state(self):
        return _StubState.Ended if self.ended else _StubState.Playing

    def is_playing(self) -> bool:
        return not self.ended

    def get_time(self) -> int:
        return self._time

    def get_length(self) -> int:
        return self._length

    def set_media(self, media) -> None:
        self.media = media
        self.ended = False
        self._time = 0

    def play(self) -> None:
        self.play_calls += 1
        self.ended = False

    def set_time(self, ms: int) -> None:
        self.seek_times.append(int(ms))
        self._time = int(ms)

    def set_rate(self, rate: float) -> None:
        return None

    def pause(self) -> None:
        return None

    def release(self) -> None:
        return None


class TestResumeFromEnded:
    @pytest.fixture
    def qapp(self, monkeypatch):
        pytest.importorskip("PySide6")
        import triage.player as player_mod

        monkeypatch.setattr(player_mod, "vlc", _StubVlc)
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        if app is None:
            app = QApplication([])
        return app

    def test_seek_after_ended_reapplies_media(self, qapp, monkeypatch) -> None:
        from pathlib import Path

        from triage.player import VlcPlayer

        widget = VlcPlayer()
        try:
            fake_player = _FakeEndedPlayer(ended=True)
            fake_instance = _FakeInstance()
            widget._player = fake_player
            widget._instance = fake_instance
            widget._has_media = True
            widget._media_path = Path("C:/clips/demo.mp4")
            widget._length_cache_ms = 12_000
            monkeypatch.setattr(widget, "_bind_window", lambda: None)

            widget.seek_ms(3_000)

            assert fake_instance.paths == [str(Path("C:/clips/demo.mp4"))]
            assert fake_player.media is not None
            assert fake_player.play_calls == 1
            assert widget._pending_seek_ms == 3_000

            # Pending seek must survive while still Ended (force timers).
            fake_player.ended = True
            widget._apply_pending_seek(force=True)
            assert widget._pending_seek_ms == 3_000

            fake_player.ended = False
            widget._apply_pending_seek(force=True)
            assert widget._pending_seek_ms is None
            assert fake_player.seek_times == [3_000]
        finally:
            widget._player = None
            widget._instance = None
            widget._tick.stop()

    def test_segment_pause_seek_does_not_reload_media(self, qapp, monkeypatch) -> None:
        from pathlib import Path

        from triage.player import VlcPlayer

        widget = VlcPlayer()
        try:
            fake_player = _FakeEndedPlayer(ended=False)
            fake_player._time = 8_000
            fake_instance = _FakeInstance()
            widget._player = fake_player
            widget._instance = fake_instance
            widget._has_media = True
            widget._media_path = Path("C:/clips/demo.mp4")
            widget._length_cache_ms = 12_000
            widget._in_ms = 0
            widget._out_ms = 8_000
            widget._segment_ended_emitted = True
            monkeypatch.setattr(widget, "_bind_window", lambda: None)

            widget.seek_ms(2_000)

            assert fake_instance.paths == []
            assert fake_player.play_calls == 0
            assert fake_player.seek_times == [2_000]
            assert widget._segment_ended_emitted is False
        finally:
            widget._player = None
            widget._instance = None
            widget._tick.stop()


class TestVlcPlayerWidget:
    @pytest.fixture
    def qapp(self):
        pytest.importorskip("PySide6")
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        if app is None:
            app = QApplication([])
        return app

    def test_click_layer_emits_when_media_loaded(self, qapp) -> None:
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent

        from triage.player import VlcPlayer

        widget = VlcPlayer()
        try:
            widget._has_media = True
            widget._layout_click_layer()
            seen: list[bool] = []
            widget.surface_clicked.connect(lambda: seen.append(True))
            event = QMouseEvent(
                QEvent.MouseButtonPress,
                QPointF(8, 8),
                QPointF(8, 8),
                QPointF(8, 8),
                Qt.LeftButton,
                Qt.LeftButton,
                Qt.NoModifier,
            )
            assert widget.eventFilter(widget._click_layer, event) is True
            assert seen == [True]
        finally:
            widget.release()

    def test_click_layer_ignores_empty_player(self, qapp) -> None:
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent

        from triage.player import VlcPlayer

        widget = VlcPlayer()
        try:
            widget._has_media = False
            seen: list[bool] = []
            widget.surface_clicked.connect(lambda: seen.append(True))
            event = QMouseEvent(
                QEvent.MouseButtonPress,
                QPointF(8, 8),
                QPointF(8, 8),
                QPointF(8, 8),
                Qt.LeftButton,
                Qt.LeftButton,
                Qt.NoModifier,
            )
            assert widget.eventFilter(widget._click_layer, event) is False
            assert seen == []
        finally:
            widget.release()


class TestNoSpaceSteal:
    @pytest.fixture
    def qapp(self):
        pytest.importorskip("PySide6")
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        if app is None:
            app = QApplication([])
        return app

    def test_deck_buttons_do_not_take_focus(self, qapp) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QPushButton

        from triage.main_window import _no_space_steal

        btn = QPushButton("Play")
        btn.setAutoDefault(True)
        _no_space_steal(btn)
        assert btn.focusPolicy() == Qt.NoFocus
        assert btn.autoDefault() is False
        assert btn.isDefault() is False
