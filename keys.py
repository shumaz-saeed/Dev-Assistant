"""Keystroke counter: how many keys you press each day, and in total.

Only a number is kept. A low-level keyboard hook bumps a counter on each
new key press; which key it was is used for nothing except skipping
auto-repeat (a held key counts once) and is never stored, logged or sent
anywhere. Keys typed by software (the pet's own computer tools, macros)
are not counted.

Stored in the pet's state file under "keys":
    {"total": 123456, "days": {"2026-10-10": 8123, ...}, "best": ["2026-10-02", 15000]}
"days" keeps the last DAYS_KEPT days; "total" holds every day ever counted.
"""

import ctypes
import os
import struct
import threading
import time
from ctypes import wintypes
from pathlib import Path

import osplat

WH_KEYBOARD_LL = 13
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0100, 0x0101, 0x0104, 0x0105
LLKHF_INJECTED = 0x10
DAYS_KEPT = 60
MILESTONE = 100_000  # celebrate every 100k keys in total


class _KbdLL(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


_HOOKPROC = None
if osplat.IS_WINDOWS:
    _HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM,
                                   wintypes.LPARAM)

# Linux input_event: timeval (16 bytes on 64-bit) + type, code, value
_EVENT_FMT = "llHHi" if struct.calcsize("l") == 8 else "iiHHi"
_EVENT_SIZE = struct.calcsize(_EVENT_FMT)
EV_KEY = 0x01


class Counter:
    """Counts key presses on a background thread; take() hands them over."""

    def __init__(self) -> None:
        self.pending = 0
        self.lock = threading.Lock()
        self.down: set[int] = set()  # keys held right now (auto-repeat filter)
        self.thread: threading.Thread | None = None
        self.thread_id = 0
        self._proc = _HOOKPROC(self._on_key) if _HOOKPROC else None
        self._stop = threading.Event()
        self.available = True
        self.reason = ""

    def start(self) -> bool:
        if self.thread:
            return True
        if not osplat.IS_WINDOWS:
            return self._start_linux()
        ready = threading.Event()
        ok = [False]

        def run() -> None:
            user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
            user32.SetWindowsHookExW.restype = wintypes.HHOOK
            user32.SetWindowsHookExW.argtypes = (ctypes.c_int, _HOOKPROC,
                                                 wintypes.HINSTANCE, wintypes.DWORD)
            user32.CallNextHookEx.restype = ctypes.c_ssize_t
            user32.CallNextHookEx.argtypes = (wintypes.HHOOK, ctypes.c_int,
                                              wintypes.WPARAM, wintypes.LPARAM)
            self.thread_id = kernel32.GetCurrentThreadId()
            hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._proc, None, 0)
            ok[0] = bool(hook)
            ready.set()
            if not hook:
                return
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                pass
            user32.UnhookWindowsHookEx(hook)

        self.thread = threading.Thread(target=run, daemon=True, name="key-counter")
        self.thread.start()
        ready.wait(3)
        if not ok[0]:
            self.thread = None
            self.available = False
            self.reason = "Windows keyboard hook failed"
        return ok[0]

    def _linux_devices(self) -> list[Path]:
        found: list[Path] = []
        folder = Path("/dev/input")
        if not folder.is_dir():
            return found
        for path in sorted(folder.glob("event*")):
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                continue
            os.close(fd)
            found.append(path)
        return found

    def _start_linux(self) -> bool:
        devices = self._linux_devices()
        if not devices:
            self.available = False
            self.reason = ("Keystroke counter unavailable: no readable "
                           "/dev/input devices (Wayland often blocks this).")
            return False
        self._stop.clear()

