"""UI polish helpers: Windows 11 window styling, fades, easing, markdown.

Kept separate from claude_pet.py so the app file stays about behaviour.
"""

import ctypes
import re
import time
import tkinter as tk
import tkinter.font as tkfont
import webbrowser
from collections.abc import Callable

import osplat

# ---------- easing ----------


def ease_out_cubic(p: float) -> float:
    return 1 - (1 - p) ** 3


def ease_in_cubic(p: float) -> float:
    return p ** 3


def lerp_color(a: str, b: str, p: float) -> str:
    """Blend two #rrggbb colors (p=0 gives a, p=1 gives b)."""
    ca = [int(a[i:i + 2], 16) for i in (1, 3, 5)]
    cb = [int(b[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x + (y - x) * p):02x}" for x, y in zip(ca, cb))


# ---------- Windows: DPI + Windows 11 window chrome ----------


def enable_dpi_awareness() -> float:
    """Crisp text on scaled displays. Returns the scale (1.0 at 100%)."""
    return osplat.dpi_scale()


def hwnd_of(win: tk.Misc) -> int:
    return osplat.hwnd_of(win)


DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWCP_ROUND = 2


def _colorref(hex_color: str) -> int:
    r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    return r | (g << 8) | (b << 16)


def round_corners(win: tk.Misc, border: str | None = None) -> None:
    """Windows 11 rounded corners + thin colored border (no-op elsewhere)."""
    try:
        hwnd = hwnd_of(win)
        dwm = ctypes.windll.dwmapi
        pref = ctypes.c_int(DWMWCP_ROUND)
        dwm.DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE,
                                  ctypes.byref(pref), ctypes.sizeof(pref))
        if border:
            set_border(win, border)
    except (AttributeError, OSError):
        pass


def set_border(win: tk.Misc, color: str) -> None:
    try:
        ref = ctypes.c_uint(_colorref(color))
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd_of(win), DWMWA_BORDER_COLOR, ctypes.byref(ref), ctypes.sizeof(ref))
    except (AttributeError, OSError):
        pass


# ---------- fade / slide for popup windows ----------


class Fader:
    """Fade + short slide for borderless Toplevels.

    `shown(win)` is the logical state: a window that is fading out already
    counts as hidden, so toggles never fight an animation in progress.
    """

    SHOW_MS = 150
    HIDE_MS = 110
    SLIDE_PX = 8

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.visible: set[tk.Toplevel] = set()
        self.jobs: dict[tk.Toplevel, str] = {}
        self.targets: dict[tk.Toplevel, tuple[int, int]] = {}

    def shown(self, win: tk.Toplevel) -> bool:
        return win in self.visible

    def place(self, win: tk.Toplevel, x: int, y: int) -> None:
        """Set the resting position (respected mid-animation too)."""
        self.targets[win] = (x, y)
        if win not in self.jobs:
            win.geometry(f"+{x}+{y}")

    def _cancel(self, win: tk.Toplevel) -> None:
        job = self.jobs.pop(win, None)
        if job:
            self.root.after_cancel(job)

    def show(self, win: tk.Toplevel, slide: int = 1) -> None:
        """slide=+1 rises into place, -1 drops into place, 0 fade only."""
        if win in self.visible and win not in self.jobs:
            win.lift()
            return
        self._cancel(win)
        self.visible.add(win)
        start_alpha = float(win.attributes("-alpha")) if win.winfo_viewable() else 0.0
        win.attributes("-alpha", start_alpha)
        win.deiconify()
        win.lift()
        t0 = time.perf_counter()

        def step() -> None:
            p = min((time.perf_counter() - t0) * 1000 / self.SHOW_MS, 1.0)
            e = ease_out_cubic(p)
            win.attributes("-alpha", start_alpha + (1 - start_alpha) * e)
            x, y = self.targets.get(win, (win.winfo_x(), win.winfo_y()))
            win.geometry(f"+{x}+{round(y + slide * self.SLIDE_PX * (1 - e))}")
            if p < 1:
                self.jobs[win] = self.root.after(8, step)
            else:
                self.jobs.pop(win, None)

        step()

    def hide(self, win: tk.Toplevel, on_done: Callable[[], None] | None = None) -> None:
        if win not in self.visible:
            return
        self._cancel(win)
        self.visible.discard(win)
        if not win.winfo_viewable():
            return
        start_alpha = float(win.attributes("-alpha"))
        t0 = time.perf_counter()

        def step() -> None:
            p = min((time.perf_counter() - t0) * 1000 / self.HIDE_MS, 1.0)
            win.attributes("-alpha", start_alpha * (1 - ease_in_cubic(p)))
            if p < 1:
                self.jobs[win] = self.root.after(8, step)
            else:
                self.jobs.pop(win, None)
                win.withdraw()
                if on_done:
                    on_done()

        step()


# ---------- markdown into a Text widget ----------

CODE_FONT = ("Cascadia Mono", 9)
UI_FONTS = ("Segoe UI Variable Text", "Segoe UI", "Ubuntu", "Cantarell",
            "Noto Sans", "DejaVu Sans", "TkDefaultFont")
MONO_FONTS = ("Cascadia Mono", "Consolas", "Ubuntu Mono", "DejaVu Sans Mono",
              "Courier New")


