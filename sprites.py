"""Pixel-art pet characters (32x32), composed from layers at runtime.

Each part is a filled shape; outlines are generated automatically around
every part, so overlapping parts get a dark separating line, like hand-drawn
pixel art. Frames are cached as Tk PhotoImages scaled up with zoom().

Add a character by dropping a `sprite_<name>.py` file next to this one with
`compose_<name>(...)`, an optional `NAME` for the menu and an optional
`EXTRA_PALETTE` dict; it is picked up automatically on the next start.
"""

import importlib
import tkinter as tk
from pathlib import Path

SIZE = 32
SCALE = 3

PALETTE = {
    "K": "#211F24",  # outline
    "H": "#2B2833",  # hat
    "h": "#4A4556",  # hat highlight
    "B": "#D97757",  # hat band (Claude orange)
    "W": "#FEF5E6",  # cream fur
    "O": "#FDD5B5",  # peach fur
    "S": "#E6B4A0",  # stripes
    "P": "#EB9486",  # blush / inner ear
    "E": "#121014",  # eyes
    "w": "#FFFFFF",  # eye shine
    "C": "#C9A27C",  # trench coat
    "c": "#A8835F",  # coat shadow / belt
    "G": "#E8B84A",  # brass (buckle, magnifier rim)
    "L": "#BFE3F5",  # lens
    "R": "#6B4A2F",  # handle
    "M": "#7A3B3B",  # open mouth
    "T": "#F29AA0",  # tongue
    "Z": "#8A8780",  # zzz
    "A": "#E5484D",  # sound waves / red LED
    # Jar-Bot
    "b": "#B85C3E",  # torso shadow
    "D": "#3A3540",  # dark panel / treads
    "Y": "#9AA3AE",  # metal
    "y2": "#C8CFD8",  # metal highlight
    "j": "#D6F1F7",  # jar glass
    "a": "#7A3B3B",  # antenna bulb off
    "g": "#5BE37D",  # green LED
    "y": "#FFD45A",  # yellow LED
    "s0": "#FFD45A",  # spark body
    "s1": "#FFF0B3",  # spark glow
    "s2": "#D9D3B8",  # sleeping glow
    "s3": "#C2A55A",  # sleeping spark
    "m": "#C9762E",  # spark mouth
    # Agent Floppy
    "N": "#2F3B5C",  # disk body
    "n": "#1E2740",  # notch
    "U": "#6B5136",  # magnetic disk
    "V": "#C9CED6",  # shutter / earpiece
    # Shellby
    "Q": "#B9A3E3",  # snail body
    "q": "#9A84C9",  # snail shade
    "X": "#E7DCC3",  # CRT case
    "x": "#CDBF9F",  # CRT case shade
    "k": "#12352A",  # screen
    "k2": "#0B1F18",  # screen off
    "k3": "#2C5A49",  # screen glare
    "v": "#6CFF9A",  # phosphor green
    # mood marks drawn over any character
    "dr": "#7CC4F5",  # sweat drop
    "dr2": "#D8F0FF",  # drop shine
}

Grid = list[list[str | None]]
Pixels = set[tuple[int, int]]


def rect(x0: int, y0: int, x1: int, y1: int) -> Pixels:
    return {(x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)}


def rows(spans: dict[int, tuple[int, int]]) -> Pixels:
    """Shape from {row: (x_start, x_end)}."""
    return {(x, y) for y, (a, b) in spans.items() for x in range(a, b + 1)}


def mirror(px: Pixels) -> Pixels:
    return {(SIZE - 1 - x, y) for x, y in px}


def gaze_shift(eyes: object) -> tuple[int, int]:
    """Pupil offset (dx, dy) for a gaze like "left", "up" or "down_right"."""
    parts = eyes.split("_") if isinstance(eyes, str) else []
    dx = -1 if "left" in parts else 1 if "right" in parts else 0
    dy = -1 if "up" in parts else 1 if "down" in parts else 0
    return dx, dy


class Canvas:
    def __init__(self) -> None:
        self.grid: Grid = [[None] * SIZE for _ in range(SIZE)]

    def part(self, px: Pixels, color: str, outline: bool = True) -> None:
        """Paint a filled part, with an auto outline drawn first."""
        if outline:
            for x, y in px:
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nx, ny = x + dx, y + dy
                    if (nx, ny) not in px and 0 <= nx < SIZE and 0 <= ny < SIZE:
                        self.grid[ny][nx] = "K"
        self.dots(px, color)

    def dots(self, px: Pixels, color: str) -> None:
        for x, y in px:
            if 0 <= x < SIZE and 0 <= y < SIZE:
                self.grid[y][x] = color


# ---------- shapes ----------
HEAD = rows({9: (9, 22), 10: (7, 24), 11: (6, 25), 12: (6, 25), 13: (6, 25),
             14: (6, 25), 15: (6, 25), 16: (7, 24), 17: (8, 23), 18: (10, 21)})
EAR_L = rows({4: (7, 7), 5: (7, 8), 6: (7, 9), 7: (7, 10), 8: (7, 11), 9: (7, 10)})
EAR_R = mirror(EAR_L)
INNER_EAR = {(8, 6), (8, 7), (9, 7), (8, 8)}
HEAD_STRIPES = {(13, 10), (13, 11), (16, 10), (16, 11), (16, 12), (19, 10), (19, 11)}

BODY = rows({19: (10, 21), 20: (9, 22), 21: (9, 22), 22: (8, 23), 23: (8, 23),
             24: (8, 23), 25: (8, 23), 26: (8, 23), 27: (8, 23), 28: (8, 23)})
CHEST = rows({19: (14, 17), 20: (14, 17), 21: (15, 16), 22: (15, 16)})
LAPEL = {(13, 19), (13, 20), (14, 21), (18, 19), (18, 20), (17, 21)}
BELT = rect(8, 24, 23, 24)
BUCKLE = {(15, 24), (16, 24)}
COAT_SHADOW = {(9, 25), (9, 26), (9, 27), (22, 25), (22, 26), (22, 27)}
PAWS = rows({28: (9, 14), 29: (8, 14)}) | rows({28: (17, 22), 29: (17, 23)})
PAW_SPLIT = {(11, 29), (20, 29)}

HAT_CROWN = rows({1: (12, 19), 2: (10, 21), 3: (10, 21), 4: (10, 21), 5: (10, 21)})
HAT_DENT: Pixels = set()
HAT_SHINE = {(12, 2), (12, 3)}
HAT_BAND = rect(10, 6, 21, 6)
HAT_BRIM = rows({7: (5, 26), 8: (6, 25)})

# Tail poses, curling up on the right side of the body.
TAILS = [
    {(24, 27), (25, 27), (25, 26), (26, 26), (26, 25), (27, 25), (27, 24),
     (27, 23), (28, 23), (28, 22), (27, 22)},
    {(24, 27), (25, 27), (25, 26), (26, 26), (26, 25), (27, 25), (27, 24),
     (28, 24), (28, 23), (29, 23), (29, 22)},
    {(24, 27), (25, 27), (26, 27), (26, 26), (27, 26), (27, 25), (28, 25),
     (28, 24), (29, 24), (29, 23), (30, 23)},
    {(24, 27), (25, 27), (25, 26), (26, 26), (26, 25), (26, 24), (27, 24),
     (27, 23), (27, 22), (26, 21), (27, 21)},
]
TAIL_STRIPE = {(26, 25), (27, 23)}

EYES = {
    "open": (rect(11, 12, 12, 14) | rect(19, 12, 20, 14), {(11, 12), (19, 12)}),
    "left": (rect(10, 12, 11, 14) | rect(18, 12, 19, 14), {(10, 12), (18, 12)}),
    "right": (rect(12, 12, 13, 14) | rect(20, 12, 21, 14), {(12, 12), (20, 12)}),
    "blink": ({(10, 13), (11, 13), (12, 13), (19, 13), (20, 13), (21, 13)}, set()),
    "happy": ({(10, 13), (11, 12), (12, 13), (19, 13), (20, 12), (21, 13)}, set()),
    "sleep": ({(10, 13), (11, 14), (12, 13), (19, 13), (20, 14), (21, 13)}, set()),
    "wide": (rect(10, 11, 12, 14) | rect(19, 11, 21, 14),
             {(10, 11), (11, 11), (19, 11), (20, 11)}),
}


def _gaze_eyes(dx: int, dy: int) -> tuple[Pixels, Pixels]:
    """Pupils shifted one pixel toward where the cat is looking."""
    shape = (rect(11 + dx, 12 + dy, 12 + dx, 14 + dy)
             | rect(19 + dx, 12 + dy, 20 + dx, 14 + dy))
    return shape, {(11 + dx, 12 + dy), (19 + dx, 12 + dy)}


for _v, _dy in (("up", -1), ("", 0), ("down", 1)):
    for _h, _dx in (("left", -1), ("", 0), ("right", 1)):
        _name = "_".join(n for n in (_v, _h) if n)
        if _name:
            EYES[_name] = _gaze_eyes(_dx, _dy)
BLUSH = {(8, 15), (9, 15), (22, 15), (23, 15), (8, 16), (23, 16)}
NOSE = {(15, 15), (16, 15)}
MOUTH_CLOSED = {(14, 16), (15, 17), (16, 17), (17, 16)}
MOUTH_OPEN = rows({16: (14, 17), 17: (14, 17)})
TONGUE = {(15, 17), (16, 17)}

# Magnifying glass held up in the right paw (two positions to "search").
def magnifier(dx: int, dy: int) -> tuple[Pixels, Pixels, Pixels, Pixels]:
    ring = {(x + dx, y + dy) for x, y in
            rows({14: (24, 27), 15: (23, 28), 16: (23, 28), 17: (23, 28),
                  18: (23, 28), 19: (24, 27)})}
    lens = {(x + dx, y + dy) for x, y in rows({15: (24, 27), 16: (24, 27),
                                                17: (24, 27), 18: (24, 27)})}
    shine = {(24 + dx, 15 + dy), (25 + dx, 15 + dy), (24 + dx, 16 + dy)}
    handle = {(23 + dx, 20 + dy), (22 + dx, 20 + dy), (22 + dx, 21 + dy)}
    return ring, lens, shine, handle

PAW_UP = rows({21: (21, 22), 22: (20, 22)})
SOUND = [{(3, 12), (2, 13), (2, 14), (3, 15)},
         {(1, 11), (0, 12), (0, 13), (0, 14), (0, 15), (1, 16)}]
ZZZ = [{(26, 3), (27, 3), (28, 3), (27, 4), (26, 5), (27, 5), (28, 5)},
       {(29, 0), (30, 0), (30, 1), (29, 2), (30, 2)}]


def finish_overlays(cv: Canvas, sound: int, zzz: int) -> Grid:
    for i in range(sound):
        cv.dots(SOUND[i], "A")
    for i in range(zzz):
        cv.dots(ZZZ[i], "Z")
    return cv.grid


