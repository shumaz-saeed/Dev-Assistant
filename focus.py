"""Focus timer visuals for the desktop pet.

FocusRing is a see-through window behind the pet: a thin ring that fills
clockwise as the session runs, a small time pill, and a confetti burst for
the finish. EdgeGlow is a click-through, per-pixel-alpha window covering the
screen that paints a soft purple haze along every edge while you focus.
"""

import ctypes
import math
import random
import time
import tkinter as tk
from ctypes import wintypes

import osplat
from ui_fx import ease_in_cubic, ease_out_cubic, hwnd_of

FOCUS_SECONDS = 25 * 60
BREAK_SECONDS = 5 * 60

RING_FOCUS, RING_FOCUS_HEAD, RING_FOCUS_TRACK = "#A78BFA", "#F0ABFC", "#4A3A70"
RING_BREAK, RING_BREAK_HEAD, RING_BREAK_TRACK = "#6EE7B7", "#ECFDF5", "#24493E"
CONFETTI = ("#B9A3E3", "#F0ABFC", "#8B5CF6", "#6EE7B7", "#FDE68A", "#FCA5A5")
GLOW_RGB = (180, 140, 255)  # light purple


class FocusRing:
    """Progress ring drawn in its own window so it can extend past the pet."""

    CONFETTI_SECONDS = 2.2

    def __init__(self, root: tk.Tk, transparent: str, radius: int, width: int,
                 font: tuple, pill_bg: str, pill_fg: str) -> None:
        self.r = radius
        self.w = width
        self.pill_fg = pill_fg
        self.pad = round(radius * 0.9)  # room for confetti to fly
        self.size = 2 * (radius + self.pad)
        self.c = self.size / 2
        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        osplat.apply_transparency(self.win, transparent)
        self.win.configure(bg=transparent)
        self.win.withdraw()
        self.canvas = tk.Canvas(self.win, width=self.size, height=self.size,
                                bg=transparent, highlightthickness=0)
        self.canvas.pack()
        c, r = self.c, radius
        self.track = self.canvas.create_oval(c - r, c - r, c + r, c + r,
                                             outline=RING_FOCUS_TRACK, width=width)
        self.arc = self.canvas.create_arc(c - r, c - r, c + r, c + r, start=90,
                                          extent=0, style="arc",
                                          outline=RING_FOCUS, width=width)
        self.head = self.canvas.create_oval(0, 0, 0, 0, fill=RING_FOCUS_HEAD,
                                            outline="")
        # time pill sitting on the bottom of the ring
        ph = font[1] * 2 + 4
        pw = ph * 2.9
        py = c + r
        self.pill = [
            self.canvas.create_oval(c - pw / 2, py - ph / 2, c - pw / 2 + ph,
                                    py + ph / 2, fill=pill_bg, outline=""),
            self.canvas.create_oval(c + pw / 2 - ph, py - ph / 2, c + pw / 2,
                                    py + ph / 2, fill=pill_bg, outline=""),
            self.canvas.create_rectangle(c - pw / 2 + ph / 2, py - ph / 2,
                                         c + pw / 2 - ph / 2, py + ph / 2,
                                         fill=pill_bg, outline=""),
        ]
        self.label = self.canvas.create_text(c, py, text="", fill=pill_fg,
                                             font=font)
        self.shown = False
        self.drawn: tuple = ()
        self.particles: list[list] = []
        self.burst_at = 0.0

    def bind_click(self, fn) -> None:
        for item in (*self.pill, self.label):
            self.canvas.tag_bind(item, "<Button-1>", lambda _e: fn())
        self.canvas.configure(cursor="hand2")

    def place(self, cx: float, cy: float) -> None:
        """Center the ring on a screen point (the pet's sprite center)."""
        self.win.geometry(f"{self.size}x{self.size}+{round(cx - self.c)}"
                          f"+{round(cy - self.c)}")

    def show(self) -> None:
        if not self.shown:
            self.shown = True
            self.win.deiconify()

    def hide(self) -> None:
        self.shown = False
        self.drawn = ()
        if not self.particles:
            self.win.withdraw()

    def set(self, progress: float, text: str, on_break: bool,
            colors: tuple[str, str, str] | None = None) -> None:
        """progress 0..1 fills the ring clockwise from the top.

        colors: (arc, head, track) instead of the focus / break colors.
        """
        extent = round(-359.9 * min(max(progress, 0.0), 1.0), 1)
        state = (extent, text, on_break, colors)
        if state == self.drawn:
            return
        self.drawn = state
        color, head, track = colors or ((RING_BREAK, RING_BREAK_HEAD, RING_BREAK_TRACK)
                                        if on_break else
                                        (RING_FOCUS, RING_FOCUS_HEAD, RING_FOCUS_TRACK))
        cv = self.canvas
        cv.itemconfigure(self.track, outline=track)
        cv.itemconfigure(self.arc, extent=extent, outline=color)
        angle = math.radians(90 + extent)
        hx = self.c + self.r * math.cos(angle)
        hy = self.c - self.r * math.sin(angle)
        d = self.w * 1.3
        cv.coords(self.head, hx - d, hy - d, hx + d, hy + d)
        cv.itemconfigure(self.head, fill=head,
                         state="normal" if extent else "hidden")
        cv.itemconfigure(self.label, text=text,
                         fill=color if colors else
                         RING_BREAK if on_break else self.pill_fg)

    # ---------- celebration ----------
    def burst(self) -> None:
        """Confetti flies out from the ring."""
        self.win.deiconify()
        self.burst_at = time.perf_counter()
        for item in self.particles:
            self.canvas.delete(item[0])
        self.particles = []
        s = max(4, round(self.w * 2.2))
        for _ in range(46):
            a = random.uniform(0, 2 * math.pi)
            speed = random.uniform(0.9, 1.8) * self.pad
            x = self.c + self.r * math.cos(a)
            y = self.c + self.r * math.sin(a)
            item = self.canvas.create_rectangle(x, y, x + s, y + s,
                                                fill=random.choice(CONFETTI),
                                                outline="")
            self.particles.append([item, x, y, speed * math.cos(a),
                                   speed * math.sin(a) - 0.6 * self.pad])

    def step(self, now: float) -> bool:
        """Advance confetti. Returns True while it is still flying."""
        if not self.particles:
            return False
        t = now - self.burst_at
        if t > self.CONFETTI_SECONDS:
            for item in self.particles:
                self.canvas.delete(item[0])
            self.particles = []
            if not self.shown:
                self.win.withdraw()
            return False
        gravity = 2.4 * self.pad
        s = max(4, round(self.w * 2.2))
        for item, x, y, vx, vy in self.particles:
            px = x + vx * t
            py = y + vy * t + 0.5 * gravity * t * t
            self.canvas.coords(item, px, py, px + s, py + s)
        if t > self.CONFETTI_SECONDS * 0.7:  # flicker out at the end
            on = int(t * 14) % 2 == 0
            for item in self.particles:
                self.canvas.itemconfigure(item[0],
                                          state="normal" if on else "hidden")
        return True


# ---------- Win32: layered, click-through window ----------

class _BlendFunction(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte),
                ("AlphaFormat", ctypes.c_ubyte)]


