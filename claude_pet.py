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

