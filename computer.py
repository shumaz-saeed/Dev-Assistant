"""Computer tools: lets the pet's AI operate this Windows PC like an assistant.

One toolset for every provider. Claude Code and Codex reach it through the
MCP server in pet_mcp.py (which forwards calls to the running pet); Groq and
the Gemini API call it directly through function calling.

Each call goes through Computer.call(), which checks the risk of the action:
"safe" actions (open an app, change volume, list windows, read a file...)
run at once; "ask" actions (typing, clicking, shell commands, closing
windows, seeing the screen, power...) first ask the user through the
`confirm` callback the pet provides. Mode "trust" skips the
questions and "off" disables every tool.

Whatever the mode, nothing gets deleted: blocked() refuses delete commands,
overwriting files, the Delete key, typing delete commands into terminals and
clicking buttons named Delete / Remove / Trash. It is a best-effort pattern
check, not a sandbox.
"""

import base64
import ctypes
import difflib
import html
import json
import os
import re
import secrets
import shutil
import socket
import socketserver
import subprocess
import threading
import time
import urllib.request
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path

import osplat
import pet_paths
OUTPUT_LIMIT = 6000  # characters of tool output handed back to the model
EXEC_EXTS = {".exe", ".bat", ".cmd", ".ps1", ".vbs", ".msi", ".com", ".scr", ".js", ".jse"}
SKIP_DIRS = {"node_modules", ".git", ".venv", "venv", "__pycache__", "AppData",
             "$Recycle.Bin", ".cache", "site-packages", "dist", "build", ".next"}
SHOTS_DIR = pet_paths.SHOTS_DIR
SHOT_MAX_W = 1400  # screenshots are shrunk to about this width for the model
SCRIPT_EXTS = {".bat", ".cmd", ".ps1", ".vbs", ".js", ".jse", ".py"}
FOLDERS = {"desktop": "Desktop", "documents": "Documents", "downloads": "Downloads",
           "pictures": "Pictures", "music": "Music", "videos": "Videos", "home": ""}

PROMPT = (
    "Your PC tools (named mcp__pc__*) are available now, even if earlier in this "
    "chat you had no tools or PowerShell was disabled; use them, never say you "
    "can't reach the PC. "
    "You can operate the user's PC with the pet's computer tools: open "
    "apps, files, folders and websites; manage windows; type and press keys; "
    "click; see or read the screen; media and volume; system info, processes "
    "and power; clipboard; files; commands; web pages; reminders and to-dos. "
    "Before your first tool call, say in one short sentence what you are about "
    "to do (it is read aloud), e.g. 'Okay, opening WhatsApp and Mufis's chat.' "
    "Do what the user asks, then confirm in one short sentence what you did. "
    "Prefer `open` and "
    "`windows` over commands. After opening an app, `wait` 2-4 s for it to load. "
    "Focus the right window before typing or pressing keys. To click something, "
    "take a screenshot first and click its coordinates; check with another "
    "screenshot when it matters. Never delete anything: deleting files, "
    "messages, chats, emails or data is blocked, so don't try and don't look "
    "for workarounds; tell the user it's not allowed. If an action is declined "
    "or blocked, don't retry it.\n"
    "WhatsApp: open 'whatsapp', wait, focus it, press ctrl+f, type the contact "
    "name, wait 1 s, press down then enter (or click the chat in a "
    "screenshot). The message box is then focused: type the text, press enter "
    "to send. To read a chat use screen read_text or a screenshot. If `open` "
    "says it opened WhatsApp Web in the browser instead: wait 6 s, take a "
    "screenshot, click the 'Search' box at the top left, type the name, wait "
    "2 s, screenshot and click the chat, then click the 'Type a message' box, "
    "type the text and press enter. If it shows a QR code, tell the user to "
    "scan it with their phone first.")

_obj = {"type": "object"}


def _spec(name: str, desc: str, props: dict, required: list[str]) -> dict:
    return {"name": name, "description": desc,
            "parameters": {**_obj, "properties": props, "required": required}}


SPECS = [
    _spec("open", "Open an installed app (by name, e.g. 'spotify', 'whatsapp', "
          "'calculator'), a file or folder path, a known folder ('downloads'), a "
          "website or any URI (https://, mailto:, ms-settings:, spotify:).",
          {"target": {"type": "string"}}, ["target"]),
    _spec("windows", "List open windows, or focus / minimize / maximize / restore / "
          "close one matched by part of its title or app name.",
          {"action": {"type": "string",
                      "enum": ["list", "focus", "minimize", "maximize", "restore", "close"]},
           "title": {"type": "string", "description": "part of the title or app name"}},
          ["action"]),
    _spec("keyboard", "Type text into the focused window and/or press a key combo "
          "like 'ctrl+s', 'enter', 'alt+tab', 'win+d', 'ctrl+shift+esc'. Focus the "
          "right window first.",
          {"text": {"type": "string"}, "keys": {"type": "string"}}, []),
    _spec("mouse", "Mouse at pixel x, y of the latest screenshot.",
          {"action": {"type": "string",
                      "enum": ["click", "double_click", "right_click", "move", "scroll"]},
           "x": {"type": "integer"}, "y": {"type": "integer"},
           "amount": {"type": "integer", "description": "scroll notches, + up / - down"}},
          ["action"]),
    _spec("screen", "screenshot: capture the main screen (an image, for models that "
          "can see). read_text: the text and controls of a window (or the focused "
          "one), for any model.",
          {"action": {"type": "string", "enum": ["screenshot", "read_text"]},
           "title": {"type": "string"}}, ["action"]),
    _spec("media", "Media keys and volume.",
          {"action": {"type": "string",
                      "enum": ["play_pause", "next", "previous", "mute", "volume_up",
                               "volume_down", "set_volume"]},
           "level": {"type": "integer", "description": "0-100 for set_volume"}},
          ["action"]),
    _spec("system", "info: time, battery, CPU, memory, disk, network. processes: top "
          "apps by memory. kill: end an app by name. brightness: 0-100. lock, sleep, "
          "shutdown, restart (in 60 s), cancel_shutdown.",
          {"action": {"type": "string",
                      "enum": ["info", "processes", "kill", "brightness", "lock",
                               "sleep", "shutdown", "restart", "cancel_shutdown"]},
           "name": {"type": "string"}, "level": {"type": "integer"}}, ["action"]),
    _spec("clipboard", "Read or set the clipboard text.",
          {"action": {"type": "string", "enum": ["get", "set"]},
           "text": {"type": "string"}}, ["action"]),
    _spec("files", "find: files by name (query, optional folder). list: a folder. "
          "read: a text file. write: create or overwrite a text file.",
          {"action": {"type": "string", "enum": ["find", "list", "read", "write"]},
           "path": {"type": "string"}, "query": {"type": "string"},
           "content": {"type": "string"}}, ["action"]),
    _spec("run_command",
          ("Run a bash command and get its output (60 s limit)."
           if osplat.IS_LINUX else
           "Run a PowerShell command and get its output (60 s limit)."),
          {"command": {"type": "string"}}, ["command"]),
    _spec("web_page", "Fetch a web page and return its readable text.",
          {"url": {"type": "string"}}, ["url"]),
    _spec("reminder", "remind: show and say a reminder after `minutes` or at `at` "
          "(HH:MM, 24h). task: add a to-do to the pet's task list.",
          {"action": {"type": "string", "enum": ["remind", "task"]},
           "text": {"type": "string"}, "minutes": {"type": "number"},
           "at": {"type": "string"}}, ["action", "text"]),
    _spec("wait", "Pause, e.g. for an app or page to load (max 15 s).",
          {"seconds": {"type": "number"}}, ["seconds"]),
]
NAMES = {s["name"] for s in SPECS}
# Set by the pet when the user interrupts: tool calls stop and typing halts.
CANCEL = threading.Event()
NEEDS_VISION = {"screen.screenshot"}


def risk(name: str, args: dict) -> str:
    """"safe" or "ask" for one call."""
    action = str(args.get("action", ""))
    if name == "open":
        target = str(args.get("target", "")).strip().strip('"')
        return "ask" if Path(target).suffix.lower() in EXEC_EXTS else "safe"
    if name == "windows":
        return "ask" if action == "close" else "safe"
    if name in ("keyboard", "mouse", "run_command"):
        return "ask" if not (name == "mouse" and action == "move") else "safe"
    if name == "screen":
        return "ask"  # the screen may show private things
    if name == "system":
        return "safe" if action in ("info", "processes", "brightness",
                                    "cancel_shutdown") else "ask"
    if name == "clipboard":
        return "ask" if action == "get" else "safe"
    if name == "files":
        return "ask" if action == "write" else "safe"
    return "safe"


# ---------- the no-delete guard ----------
DELETE_CMD = re.compile(
    r"(?ix)"
    r"\b(remove|uninstall|unregister|dismount)-\w+ | \bclear-(?!host\b)\w+ | \bformat-volume\b"
    r"|(^|[\s;|&(]) (rm|rmdir|rd|del|erase|ri|unlink|shred|srm|wipe) (\s|$)"
    r"|\b(diskpart|cipher\s+/w|vssadmin\s+delete|wevtutil\s+cl|sdelete)\b"
    r"|\bformat\s+[a-z]:"
    r"|\bgit\s+(clean|reset\s+--hard|push\s.*(-f\b|--force)|branch\s+-d|stash\s+(drop|clear))"
    r"|\b(os\.(remove|unlink|rmdir|removedirs)|shutil\.rmtree|rmSync|unlinkSync|rimraf)"
    r"|\.unlink\( | \.Delete\( | ::Delete\( | DeleteFile"
    r"|\bdrop\s+(table|database|schema)\b|\btruncate\s+table\b|\bdelete\s+from\b"
    r"|\$Recycle\.Bin|\bRecycleBin\b"
    r"|\breg\s+delete\b|\bschtasks\s+/delete\b|\bsc\s+delete\b|\bnet\s+user\s+\S+\s+/delete")
HIDDEN_CMD = re.compile(r"(?i)-e(nc(odedcommand)?)?\s+[A-Za-z0-9+/=]{16,}|FromBase64String"
                        r"|\biex\b|Invoke-Expression")
DELETE_KEYS = {"delete", "del"}
DELETE_UI = re.compile(
    r"(?i)\b(delete|remove|trash|erase|discard|uninstall|wipe|bin|"
    r"clear (chat|history|all|messages|data)|empty recycle bin)\b")
TERMINALS = {"windowsterminal.exe", "powershell.exe", "pwsh.exe", "cmd.exe",
             "conhost.exe", "openconsole.exe", "wt.exe", "bash.exe", "mintty.exe",
             "wsl.exe", "alacritty.exe", "wezterm-gui.exe", "code.exe",
             "code - insiders.exe", "gnome-terminal", "kgx", "bash", "zsh",
             "kitty", "tilix", "konsole", "xfce4-terminal", "code"}
NO_DELETE = "Blocked: this pet never deletes anything ({}). Tell the user it's not allowed."


def element_at(x: int, y: int) -> str:
    """Names of the UI element under a screen point and its two parents."""
    if not osplat.IS_WINDOWS:
        return ""
    script = f"""
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes, WindowsBase
$e = [System.Windows.Automation.AutomationElement]::FromPoint((New-Object System.Windows.Point {int(x)}, {int(y)}))
$w = [System.Windows.Automation.TreeWalker]::ControlViewWalker
for ($i = 0; $i -lt 3 -and $e; $i++) {{ $e.Current.Name; $e = $w.GetParent($e) }}
"""
    try:
        return powershell(script, 10)
    except subprocess.TimeoutExpired:
        return ""


def blocked(name: str, args: dict, point: tuple[int, int] | None = None) -> str | None:
    """Why this call would delete something, or None. Runs in every mode."""
    action = str(args.get("action", ""))
    if name == "run_command":
        cmd = str(args.get("command", ""))
        if DELETE_CMD.search(cmd):
            return NO_DELETE.format("delete command")
        if HIDDEN_CMD.search(cmd):
            return NO_DELETE.format("hidden or encoded command")
    if name == "files" and action == "write":
        path = Path(os.path.expanduser(str(args.get("path", ""))))
        if path.exists():
            return NO_DELETE.format("overwriting an existing file; use a new file name")
    if name == "open":
        target = Path(os.path.expandvars(os.path.expanduser(
            str(args.get("target", "")).strip().strip('"'))))
        if target.suffix.lower() in SCRIPT_EXTS and target.is_file():
            try:
                code = target.read_text(encoding="utf-8", errors="replace")[:500_000]
            except OSError:
                code = ""
            if DELETE_CMD.search(code):
                return NO_DELETE.format("script that deletes")
    if name == "keyboard":
        for chord in re.split(r"[\s,]+", str(args.get("keys", "")).lower()):
            parts = set(chord.split("+"))
            if parts & DELETE_KEYS or parts == {"ctrl", "d"}:  # ctrl+d deletes in Explorer
                return NO_DELETE.format("Delete key")
        text = str(args.get("text", ""))
        fg = find_window("") if text else None
        if fg and fg["app"].lower() in TERMINALS and (DELETE_CMD.search(text)
                                                      or HIDDEN_CMD.search(text)):
            return NO_DELETE.format("delete command typed into a terminal")
    if name == "mouse" and action in ("click", "double_click") and point:
        label = element_at(*point)
        if DELETE_UI.search(label):
            return NO_DELETE.format(f"button “{' '.join(label.split())[:40]}”")
    return None


def describe(name: str, args: dict) -> str:
    """Short human line for the approval popup and the thinking caption."""
    a = {k: v for k, v in args.items() if v not in (None, "")}
    action = a.get("action", "")

    def cut(text: object, n: int = 60) -> str:
        text = " ".join(str(text).split())
        return text if len(text) <= n else text[:n - 1] + "…"

    if name == "open":
        return f"Open {cut(a.get('target'))}"
    if name == "windows":
        return "List windows" if action == "list" else f"{action.title()} “{cut(a.get('title'), 40)}”"
    if name == "keyboard":
        bits = []
        if a.get("text"):
            bits.append(f"Type “{cut(a['text'])}”")
        if a.get("keys"):
            bits.append(f"Press {a['keys']}")
        return " then ".join(bits) or "Keyboard"
    if name == "mouse":
        where = f" at {a.get('x')}, {a.get('y')}" if "x" in a else ""
        return f"{action.replace('_', ' ').capitalize()}{where}"
    if name == "screen":
        return "See your screen" if action == "screenshot" else (
            f"Read the text in “{cut(a.get('title'), 40)}”" if a.get("title")
            else "Read the text of the focused window")
    if name == "media":
        return (f"Set volume to {a.get('level')}%" if action == "set_volume"
                else action.replace("_", " ").capitalize())
    if name == "system":
        return {"kill": f"Close the app {a.get('name')}", "info": "Check system info",
                "processes": "List running apps", "lock": "Lock the PC",
                "sleep": "Put the PC to sleep", "shutdown": "Shut down the PC in 60 s",
                "restart": "Restart the PC in 60 s", "cancel_shutdown": "Cancel shutdown",
                "brightness": f"Set brightness to {a.get('level')}%"}.get(action, action)
    if name == "clipboard":
        return "Read your clipboard" if action == "get" else "Copy text to the clipboard"
    if name == "files":
        return {"find": f"Find files “{cut(a.get('query'), 40)}”",
                "list": f"List {cut(a.get('path'), 50)}",
                "read": f"Read {cut(a.get('path'), 50)}",
                "write": f"Write {cut(a.get('path'), 50)}"}.get(action, "Files")
    if name == "run_command":
        return f"Run: {cut(a.get('command'), 80)}"
    if name == "web_page":
        return f"Read {cut(a.get('url'), 50)}"
    if name == "reminder":
        return f"Remind: {cut(a.get('text'), 50)}" if action == "remind" else (
            f"Add task: {cut(a.get('text'), 50)}")
    if name == "wait":
        return f"Wait {a.get('seconds')} s"
    return name


# ---------- Win32 helpers ----------
user32 = kernel32 = dwmapi = None
EnumWindowsProc = None
if osplat.IS_WINDOWS:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    dwmapi = ctypes.WinDLL("dwmapi")
    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [EnumWindowsProc, wintypes.LPARAM]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.GetForegroundWindow.restype = wintypes.HWND
    dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD,
                                             ctypes.c_void_p, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                    wintypes.LPWSTR,
                                                    ctypes.POINTER(wintypes.DWORD)]


def _process_name(pid: int) -> str:
    if not osplat.IS_WINDOWS or kernel32 is None:
        return ""
    handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(520)
        size = wintypes.DWORD(520)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return Path(buf.value).name
        return ""
    finally:
        kernel32.CloseHandle(handle)


