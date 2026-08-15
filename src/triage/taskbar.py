"""Windows taskbar button progress (ITaskbarList3), with a no-op fallback.

Qt 6 dropped QtWinExtras, so the taskbar overlay is reached through COM. Every
failure path degrades to doing nothing: a missing progress bar on the taskbar
must never take the app down with it.
"""

from __future__ import annotations

import logging
import sys

_LOG = logging.getLogger("triage")

# TBPFLAG
TBPF_NOPROGRESS = 0x0
TBPF_INDETERMINATE = 0x1
TBPF_NORMAL = 0x2
TBPF_ERROR = 0x4

# ITaskbarList3 vtable (IUnknown 0–2, ITaskbarList 3–7, ITaskbarList2 8).
_SLOT_SET_PROGRESS_VALUE = 9
_SLOT_SET_PROGRESS_STATE = 10


class TaskbarProgress:
    """Progress on the app's taskbar button. Inert when unavailable."""

    def __init__(self) -> None:
        self._taskbar = None
        self._set_value = None
        self._set_state = None
        self._hwnd = 0
        if sys.platform == "win32":
            self._init_com()

    @property
    def available(self) -> bool:
        return self._taskbar is not None

    def _init_com(self) -> None:
        try:
            import ctypes
            from ctypes import POINTER, byref, c_int, c_ulonglong, c_void_p
            from ctypes.wintypes import HWND

            class GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", ctypes.c_ulong),
                    ("Data2", ctypes.c_ushort),
                    ("Data3", ctypes.c_ushort),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

            ole32 = ctypes.oledll.ole32
            clsid = GUID()
            iid = GUID()
            ole32.CLSIDFromString(
                "{56FDF344-FD6D-11d0-958A-006097C9A090}", byref(clsid)
            )
            ole32.IIDFromString(
                "{EA1AFB91-9E28-4B86-90E9-9E9F8A5EEFAF}", byref(iid)
            )
            ole32.CoInitialize(None)
            taskbar = c_void_p()
            # CLSCTX_INPROC_SERVER
            ole32.CoCreateInstance(
                byref(clsid), None, 1, byref(iid), byref(taskbar)
            )
            if not taskbar.value:
                return

            vtable = ctypes.cast(
                taskbar, POINTER(POINTER(c_void_p))
            ).contents
            hr_init = ctypes.WINFUNCTYPE(c_int, c_void_p)(vtable[3])
            if hr_init(taskbar) != 0:
                return
            self._set_value = ctypes.WINFUNCTYPE(
                c_int, c_void_p, HWND, c_ulonglong, c_ulonglong
            )(vtable[_SLOT_SET_PROGRESS_VALUE])
            self._set_state = ctypes.WINFUNCTYPE(c_int, c_void_p, HWND, c_int)(
                vtable[_SLOT_SET_PROGRESS_STATE]
            )
            self._taskbar = taskbar
        except Exception:  # noqa: BLE001
            _LOG.debug("Taskbar progress unavailable", exc_info=True)
            self._taskbar = None

    def attach(self, window) -> None:
        """Bind to a QWidget's native window handle."""
        if self._taskbar is None:
            return
        try:
            self._hwnd = int(window.winId())
        except Exception:  # noqa: BLE001
            self._hwnd = 0

    def set_value(self, completed: int, total: int) -> None:
        """Show a determinate bar; a non-positive total switches to busy."""
        if self._taskbar is None or not self._hwnd:
            return
        try:
            if total <= 0:
                self._set_state(self._taskbar, self._hwnd, TBPF_INDETERMINATE)
                return
            self._set_state(self._taskbar, self._hwnd, TBPF_NORMAL)
            self._set_value(
                self._taskbar,
                self._hwnd,
                max(0, min(int(completed), int(total))),
                int(total),
            )
        except Exception:  # noqa: BLE001
            _LOG.debug("Taskbar progress update failed", exc_info=True)

    def set_error(self) -> None:
        if self._taskbar is None or not self._hwnd:
            return
        try:
            self._set_state(self._taskbar, self._hwnd, TBPF_ERROR)
        except Exception:  # noqa: BLE001
            _LOG.debug("Taskbar error state failed", exc_info=True)

    def clear(self) -> None:
        if self._taskbar is None or not self._hwnd:
            return
        try:
            self._set_state(self._taskbar, self._hwnd, TBPF_NOPROGRESS)
        except Exception:  # noqa: BLE001
            _LOG.debug("Taskbar clear failed", exc_info=True)
