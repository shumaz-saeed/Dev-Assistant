"""Claude Pet: an always-on-top desktop pet that chats via Claude Code (Haiku).

Click the pet (or hover and pick Type / Talk) to open the ask box. Replies
pop up in a speech bubble above the pet. Drag the pet to move it.
Right-click for the menu. Each question runs `claude -p --model haiku
--effort <level>` and resumes the same session, so the pet remembers the
conversation until you pick "New chat".

Voice (offline):
  - Mic button / Ctrl+M in the box / Ctrl+Alt+V anywhere: start or stop the
    mic. Words appear in the box live (Whisper); press Enter to send.
  - Menu "Read replies aloud": speak every reply with Windows TTS. Questions
    that used the mic are always answered aloud.
  - Say "Hey Bob" (or "Hey Babe" / "Hey Boba"): the box opens and listens;
    pause when done and the question is sent (Vosk, offline).
Run with the pet's own .venv (faster-whisper, sounddevice, vosk) for voice input.

Claude Code: the pet watches your sessions' transcripts. It looks thoughtful
while a session works, celebrates when it finishes, sweats when tests fail,
and waves with a "!" when a session waits for permission, until you switch
to that window. Menu "Usage meter" shows each AI's limits and today's tokens.
Ctrl+Alt+Space anywhere shows or hides the ask box; hold it for a second
to open the box and start listening.

The pet has no API key of its own: on first start it asks you to link an
AI (menu "AI provider"): Claude Code, Codex (ChatGPT plan), Antigravity
CLI (Google account), or a Groq / Gemini API key saved in the pet's .env file.
Every request then runs on that account's plan or credits.
"""

import ctypes
import json
import math
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import webbrowser
from tkinter import filedialog, simpledialog
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path

# Small footprint: one math thread per library (each BLAS/OpenMP thread
# reserves its own buffers) and no progress-bar threads from model downloads.
# Must run before numpy or any model library is imported.
for _var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
             "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(_var, "1")
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
os.environ.setdefault("TQDM_DISABLE", "1")

from ui_fx import (Fader, enable_dpi_awareness, hwnd_of, lerp_color, pick_font,
                   render_markdown, round_corners, set_border, setup_markdown)

DPI_SCALE = enable_dpi_awareness()  # must run before any Tk window exists
_fast_timer = False


def fast_timer(on: bool) -> None:
    """1 ms timer resolution, only while animating, so Tk's after() can hit
    ~60 fps. At rest Windows' normal 15.6 ms tick saves power and CPU."""
    global _fast_timer
    if on == _fast_timer:
        return
    _fast_timer = on
    if not osplat.IS_WINDOWS:
        return
    try:
        winmm = ctypes.windll.winmm
        (winmm.timeBeginPeriod if on else winmm.timeEndPeriod)(1)
    except (AttributeError, OSError):
        pass


def release_memory() -> None:
    """Hand unused RAM back to Windows: collect garbage, then trim the
    working set (pages come back on their own if needed)."""
    import gc

    gc.collect()
    if not osplat.IS_WINDOWS:
        return
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.SetProcessWorkingSetSize.argtypes = (wintypes.HANDLE, ctypes.c_size_t,
                                                      ctypes.c_size_t)
        kernel32.SetProcessWorkingSetSize(kernel32.GetCurrentProcess(),
                                          ctypes.c_size_t(-1).value, ctypes.c_size_t(-1).value)
    except (AttributeError, OSError):
        pass

from sprites import CHARACTERS, DEFAULT_CHARACTER, SIZE, SpriteCache, compose  # noqa: E402

from tasks import (DEFAULT_DISTRACTIONS, FocusGuard, TaskStore,  # noqa: E402
                   display_name, minimize)
import hackathons  # noqa: E402
from focus import BREAK_SECONDS, FOCUS_SECONDS, EdgeGlow, FocusRing  # noqa: E402
from snip import SnipOverlay, save_shot  # noqa: E402
import projects  # noqa: E402
import account  # noqa: E402
import providers  # noqa: E402
import cc_watch  # noqa: E402
import computer  # noqa: E402
import usage  # noqa: E402
import chatlog  # noqa: E402
import news  # noqa: E402
import hackmode  # noqa: E402
import pet_paths  # noqa: E402
import water  # noqa: E402
import keys  # noqa: E402
import updater  # noqa: E402
import osplat  # noqa: E402
osplat.ensure_portaudio()

try:  # drag & drop of files / text onto the pet
    from tkinterdnd2 import DND_FILES, DND_TEXT, TkinterDnD
except ImportError:
    TkinterDnD = None

try:
    from listener import LiveListener, preload as preload_whisper
except (ImportError, OSError):  # faster-whisper / sounddevice missing: typing still works
    LiveListener = None
    preload_whisper = None

try:
    import wake
except (ImportError, OSError):  # numpy missing: no wake word
    wake = None

MODEL = "haiku"  # default chat model, and the one for cheap background calls
CLAUDE_MODELS = ("haiku", "sonnet", "opus")  # Claude Code aliases: newest of each
EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_EFFORT = "low"

# Token diet for the pet only (your normal Claude Code setup is untouched).
# Measured on a "hi": ~29.2k input tokens with everything, ~12.8k with this.
# - Plugins off: drops the design plugin's MCP servers (Slack, Figma, Notion,
#   Linear, Atlassian, Intercom), its skills, and per-prompt hook text.
#   claude.ai connectors (Claude Docs, Gmail) stay.
# - Only the tools a desktop helper needs; skill listing off.
# - Short replies (output tokens cost the most), compact long chats early,
#   and start a fresh chat after a long idle so history stops piling up.
PET_SETTINGS = json.dumps({"enabledPlugins": {
    "design@synced": False,
    "cowork-plugin-management@synced": False,
    "caveman@caveman": False,
    "savvy-flow@azam-local": False,
}})
PET_TOOLS = (("Bash" if osplat.IS_LINUX else "PowerShell")
             + ",Read,Edit,Write,Glob,Grep,WebSearch,WebFetch,ToolSearch")
PET_PROMPT = ("You are a desktop pet assistant. Reply short, in plain text, "
              "with minimal markdown. Use tools only when needed.")

# Two-tier routing: tool definitions (~12k tokens) load only when needed.
# 1. "lite" call: no tools, no MCP, tiny system prompt (~0.7k tokens).
#    If it needs tools it answers only ESCALATE.
# 2. Then the same session continues in "tools" mode with a one-line nudge,
#    so the question is never sent twice.
# Obvious tool requests (KEYWORDS, or a "/t " prefix) skip straight to tools.
ESCALATE = "NEED_TOOLS"
LITE_PROMPT = (
    "You are a desktop pet assistant. Today is {today}. You have no tools "
    "right now. If a correct answer needs live or recent info, the web, files "
    "or apps on this PC, running commands, email, or Claude Docs, reply "
    f"exactly {ESCALATE} and nothing else. Otherwise reply short, in plain "
    "text, minimal markdown.")
ESCALATE_NUDGE = "Go ahead, use your tools."
# A chat started in lite mode keeps answering NEED_TOOLS in tools mode unless
# the new message says the tools are on now.
TOOLS_ON_PREFIX = "(Your tools are enabled now.) "
# Computer mode: an old chat may hold "I can't, PowerShell is disabled"; only
# a note in the message itself (not the system prompt) overrides that.
PC_ON_PREFIX = ("(Your PC tools mcp__pc__* work now; PowerShell is not needed. "
                "Use them.) ")
FORCE_PREFIX = "/t "
# Only unambiguous signals: a wrong hit costs ~12k tokens, a miss only ~0.7k.
KEYWORDS = re.compile(
    r"\b(e-?mails?|gmail|inbox|claude docs|look\s*up|google it|"
    r"search (the )?(web|internet|online)|"
    r"my (files?|folders?|downloads|desktop|docs?|documents|pc|computer))\b"
    r"|https?://|www\.|\b[a-z]:\\", re.I)
# Requests to operate the PC skip the lite route (menu "Computer control").
COMPUTER_WORDS = re.compile(
    r"\b(open|launch|close|click|press|type|write .{1,40} (in|to|on)|send|whatsapp|"
    r"chrome|edge|browser|spotify|youtube|volume|brightness|screenshot|screen|"
    r"windows?|minimi[sz]e|maximi[sz]e|tab|app|chat (of|with)|message|battery|"
    r"memory|ram|cpu|disk|storage|wi-?fi|internet|processes|clipboard|remind|"
    r"files?|folders?|downloads?|lock|sleep|shut ?down|restart|mute|play|pause)\b", re.I)
# Computer mode: the pet's guarded tools replace PowerShell and Write, so
# nothing can be deleted or overwritten through Claude Code's own tools.
PC_TOOLS = "Read,Edit,Glob,Grep,WebSearch,WebFetch,ToolSearch"
COMPUTER_MODES = (("trust", "Do everything (never delete)"),
                  ("ask", "Ask before risky actions"),
                  ("off", "Off"))
AUTOCOMPACT_TOKENS = "100k"  # CLI minimum
IDLE_RESET_SECONDS = 30 * 60
APP_DIR = Path(__file__).resolve().parent
SPEAK_SCRIPT = APP_DIR / "speak.ps1"
STATE_FILE = Path.home() / ".claude-pet.json"
WORK_DIR = Path.home()

# ---------- look ----------
TRANSPARENT = "#010203"
ACCENT = "#B9A3E3"  # light purple, same as Shellby the snail
ACCENT_DARK = "#4A3F66"  # text selection
ACCENT_HOVER = "#CDBDF0"
RED = "#E5484D"
RED_SOFT = "#FF9A9A"
MUTED = "#8A8780"
PANEL_BG = "#1F1E1D"
PANEL_FG = "#ECEAE4"
INPUT_BG = "#2B2A28"
HOVER_BG = "#34322F"
BORDER = "#3D3935"
SHADOW = "#141316"
RIM = "#E4DAFB"  # thin light outline around the pet, for dark wallpapers

# ---------- pet geometry & motion ----------
# Pet size (menu "Size"): scales the sprite pixel size. Read before any
# window exists, because every layout size below derives from ZOOM.
PET_SIZES = {"Small": 2 / 3, "Normal": 1.0, "Large": 4 / 3, "Extra large": 5 / 3,
             "Huge": 2.0}
try:
    PET_SIZE = json.loads(STATE_FILE.read_text(encoding="utf-8")).get("size", "Normal")
except (OSError, ValueError, AttributeError):
    PET_SIZE = "Normal"
if PET_SIZE not in PET_SIZES:
    PET_SIZE = "Normal"
ZOOM = max(2, round(3 * DPI_SCALE * PET_SIZES[PET_SIZE]))  # sprite pixel size on screen
SPRITE_PX = SIZE * ZOOM
SWAY_ROOM = 3 * ZOOM  # side room for drag sway / shake
HOP_ROOM = 5 * ZOOM  # headroom for hops
SHADOW_ROOM = 2 * ZOOM
PET_W = SPRITE_PX + 2 * SWAY_ROOM
PET_H = HOP_ROOM + SPRITE_PX + SHADOW_ROOM
TICK_MS = 16  # ~60 fps, only while something moves
IDLE_TICK_MS = 100  # awake but calm
IDLE_SLEEP_MS = 200  # asleep (also how fast hotkeys are picked up)
MEMORY_POLL_MS = 60_000  # check for models to unload / RAM to give back
SPRITE_FPS = 16.7  # pose timing base (sprites were authored at this rate)
SLEEP_AFTER_SECONDS = 3 * 60
# idle strolls along the taskbar
WALK_EVERY = (30, 45)  # seconds between strolls
WALK_SPEED = 60 * DPI_SCALE  # screen px per second
WALK_STEP_HZ = 3.4  # little bounces per second while walking
WALK_GRAVITY = 2600 * DPI_SCALE  # px/s^2 when hopping down to the taskbar
WALK_USER_IDLE_MAX = 60  # only stroll while you're using the PC

BAR_CHARS = 34
BAR_MAX_LINES = 6  # ask box grows downward up to this, then scrolls
BUBBLE_CHARS = 44
BUBBLE_MIN_CHARS = 16
BUBBLE_MAX_LINES = 14
REMIND_CHOICES = (15, 30, 45, 60, 0)  # minutes; 0 = off
DEFAULT_REMIND_MINUTES = 45
FOCUS_CHOICES = (15, 25, 30, 45, 60, 90)  # menu presets; any length works
FOCUS_MIN_MINUTES, FOCUS_MAX_MINUTES = 1, 240
TASK_POLL_MS = 5000
TASKS_WIDTH = 340
# Claude Code alerts: pet_hook.py (a Stop/Notification hook) appends events
# here; the pet watches the file.
CC_EVENTS_FILE = Path.home() / ".claude-pet-events.jsonl"
CC_POLL_MS = 700
CC_MIN_TURN_SECONDS = 20  # quick replies you watched happen don't alert
WATCH_POLL_SECONDS = 1.5  # transcript watcher
WAIT_MAX_SECONDS = 15 * 60  # stop waving about a permission prompt after this
WAVE_HOP_SECONDS = 2.2
USAGE_POLL_SECONDS = 60
USAGE_COLORS = ((60, ("#6EE7B7", "#ECFDF5", "#24493E")),  # (below %, colors)
                (80, ("#FDE68A", "#FFFBEB", "#4A4122")),
                (101, ("#FCA5A5", "#FEF2F2", "#4E2626")))
WAKE_SILENCE_MS = 8000  # after "Hey Bob": give up if nothing is said
# Scoped calls (dropped files, screenshots, briefing): only the tools named,
# a tiny system prompt and no MCP, so they cost far less than tools mode.
SCOPED_PROMPT = ("You are a desktop pet assistant. Today is {today}. Reply short, "
                 "in plain text, with minimal markdown.")
SHOTS_DIR = pet_paths.SHOTS_DIR
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
DROP_TEXT_LIMIT = 20_000  # characters of dropped text sent to Claude
DROP_ACTIONS = {
    "Explain": "Explain this clearly and briefly.",
    "Summarize": "Summarize this in a few short bullet points.",
    "Fix": ("Find mistakes or bugs and show the corrected version. "
            "Do not edit any files."),
}
SHOT_ACTIONS = {
    "Explain": "What is in this screenshot? Explain it briefly.",
    "Extract text": "Extract all text in this image exactly as written.",
}
# Morning briefing: first activity of the day, after BRIEF_HOUR.
BRIEF_HOUR = 5
BRIEF_POLL_MS = 60_000
BRIEF_IDLE_MAX = 120  # seconds since last keyboard/mouse input = "you're here"
# After the morning briefing, news updates every NEWS_GAP_S, NEWS_PER_DAY in all.
NEWS_PER_DAY = 3
NEWS_GAP_S = 4 * 3600
NEWS_UPDATE_COUNT = 3  # items in a later update (the morning one has 5)
STREAM_FRAME_S = 0.045  # redraw streamed text at most ~22 times a second


def idle_seconds() -> float:
    """Seconds since the last keyboard or mouse input anywhere."""
    return osplat.idle_seconds()


def cc_find_window(pids: list[int]) -> int:
    """Visible top-level window of the nearest ancestor that owns one.

    `pids` is the hook's parent chain (claude, shell, ..., terminal app), so
    the first owner found is the terminal or editor the session runs in.
    """
    if not osplat.IS_WINDOWS:
        return osplat.find_window_for_pids(pids)
    user32 = ctypes.windll.user32
    owners: dict[int, int] = {}

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd: int, _lparam: int) -> bool:
        if (user32.IsWindowVisible(hwnd) and not user32.GetWindow(hwnd, 4)
                and user32.GetWindowTextLengthW(hwnd)):  # unowned, has a title
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            owners.setdefault(pid.value, hwnd)
        return True

    user32.EnumWindows(visit, 0)
    return next((owners[p] for p in pids if p in owners), 0)


def tool_caption(name: str, args: dict) -> str:
    """Short, friendly caption for a tool Claude is running."""
    def short(text: str, n: int = 28) -> str:
        text = " ".join(str(text).split())
        return text if len(text) <= n else text[:n - 1] + "…"

    def file_name(path: str) -> str:
        return short(str(path).replace("\\", "/").rsplit("/", 1)[-1], 24)

    low = name.lower()
    if name == "WebSearch":
        q = args.get("query")
        return f"Searching “{short(q)}”" if q else "Searching the web"
    if name == "WebFetch":
        url = str(args.get("url", ""))
        host = re.sub(r"^https?://(www\.)?", "", url).split("/", 1)[0]
        return f"Reading {short(host)}" if host else "Reading a page"
    if name == "Read":
        f = args.get("file_path")
        return f"Reading {file_name(f)}" if f else "Reading a file"
    if name in ("Edit", "Write"):
        f = args.get("file_path")
        verb = "Editing" if name == "Edit" else "Writing"
        return f"{verb} {file_name(f)}" if f else f"{verb} a file"
    if name in ("Glob", "Grep"):
        pat = args.get("pattern")
        return f"Looking for {short(pat, 22)}" if pat else "Looking through files"
    if name in ("PowerShell", "Bash"):
        return "Running a command"
    if name == "ToolSearch":
        return "Picking the right tool"
    if "gmail" in low:
        return "Checking Gmail"
    if "docs" in low:
        return "Opening Claude Docs"
    return f"Using {short(name.split('__')[-1], 20)}"


GAZE_HOLD_SECONDS = 4  # pointer still this long: eyes drift back to center
GAZE_DEADZONE = 7  # sprite pixels around the eyes where it looks straight on
CARET_GAP = 6  # hint text starts after the blinking caret, never on top of it
CARET = dict(insertbackground="#ECEAE4", insertwidth=2,
             insertontime=530, insertofftime=530)  # standard Windows blink
TASKS_MAX_LIST_PX = 300
HACKS_WIDTH = 380
HACKS_MAX_LIST_PX = 420
HACK_BAR_SEGMENTS = 48
# Same colors as the hack-clock strip above the Claude Code prompt.
HACK_FROM, HACK_TO, HACK_GLOW = "#8B5CF6", "#F0ABFC", "#FAF5FF"
HACK_RED_FROM, HACK_RED_TO, HACK_RED_GLOW = "#F87171", "#DC2626", "#FFF1F2"
HACK_DONE_FROM, HACK_DONE_TO, HACK_DONE_GLOW = "#10B981", "#6EE7B7", "#ECFDF5"
HACK_TRACK = "#3B2A5C"
HACK_GREEN = "#6EE7B7"
POWERSHELL = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"]

# Global hotkeys (Win32 RegisterHotKey)
MOD_ALT, MOD_CONTROL, MOD_NOREPEAT = 0x1, 0x2, 0x4000
VK_SPACE, VK_V = 0x20, 0x56
WM_HOTKEY = 0x0312
HOTKEY_TOGGLE, HOTKEY_TALK = 1, 2
VK_S = 0x53
HOTKEY_SHOT = 3
VK_L = 0x4C
HOTKEY_CONT = 4
# Continuous voice (Ctrl+Alt+L): the mic stays open, each spoken command is
# sent after a short pause, and speaking while the pet works stops it.
CONT_SEND_MS = 900  # quiet time after a phrase before it is sent
STOP_WORDS = re.compile(
    r"^\W*(stop|stop it|wait|cancel|pause|hold on|enough|no|leave it|ruko|ruk jao|"
    r"bas|bas karo|nahi|band karo)\W*$", re.I)
STOP_IN_PARTIAL = re.compile(r"\b(stop|ruko|cancel)\b", re.I)
# Whisper "hears" these in silence or noise; never treat them as commands.
NOISE_PHRASES = {"", "you", "thank you", "thanks", "bye", "so", "uh", "um", "hmm",
                 "thanks for watching", "thank you for watching", "subscribe",
                 "please subscribe", "okay", "ok", "oh", "ah", "yeah"}
HOLD_TO_TALK = 1.0  # seconds Ctrl+Alt+Space is held before listening starts


def find_claude() -> str:
    """Locate the Claude Code executable."""
    found = osplat.find_claude()
    if found:
        return found
    name = "claude.exe" if osplat.IS_WINDOWS else "claude"
    return str(Path.home() / ".local" / "bin" / name)


def claude_usage(result: dict, context: int = 0) -> dict:
    """Tokens of one `claude -p` call from its result message.

    "in" counts everything sent (fresh, cache writes and cache reads), "out"
    what the model wrote, "context" the size of the last model call.
    """
    u = result.get("usage") or {}
    sent = (u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
            + u.get("cache_read_input_tokens", 0))
    window = max((m.get("contextWindow") or 0
                  for m in (result.get("modelUsage") or {}).values()), default=0)
    return {"in": sent, "out": u.get("output_tokens", 0),
            "context": context or sent + u.get("output_tokens", 0), "window": window}


