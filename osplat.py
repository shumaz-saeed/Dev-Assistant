"""OS helpers so the pet can run on Windows and Linux.

Windows keeps the original Win32 / PowerShell paths. Linux prefers Wayland
tools and uses X11 extras when they exist. Missing desktop features return
a safe fallback instead of crashing.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

IS_WINDOWS = os.name == "nt"
IS_LINUX = sys.platform.startswith("linux")
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_CONSOLE = 0x00000010
CREATE_NEW_PROCESS_GROUP = 0x00000200

_idle_source = ""  # last idle backend that worked, for diagnostics


def ensure_portaudio() -> None:
    """Make a venv-local PortAudio visible when the system library is missing."""
    if not IS_LINUX:
        return
    folders = [
        Path(__file__).resolve().parent / ".venv" / "lib" / "portaudio",
        Path(sys.prefix) / "lib" / "portaudio",
        Path(sys.prefix) / "lib",
    ]
    for folder in folders:
        lib = folder / "libportaudio.so.2"
        if not lib.exists():
            continue
        current = os.environ.get("LD_LIBRARY_PATH", "")
        prefix = str(folder)
        if prefix not in current.split(":"):
            os.environ["LD_LIBRARY_PATH"] = prefix + ((":" + current) if current else "")
        try:
            import ctypes
            import ctypes.util
            ctypes.CDLL(str(lib))
            original = ctypes.util.find_library

            def find_library(name: str, _orig=original, _lib=str(lib)) -> str | None:
                found = _orig(name)
                if found:
                    return found
                if name in ("portaudio", "libportaudio", "libportaudio.so.2"):
                    return _lib
                return None

            ctypes.util.find_library = find_library  # type: ignore[method-assign]
        except OSError:
            pass
        return


def session_type() -> str:
    """'windows', 'wayland', 'x11', or '' when unknown."""
    if IS_WINDOWS:
        return "windows"
    kind = (os.environ.get("XDG_SESSION_TYPE") or "").lower()
    if kind in ("wayland", "x11"):
        return kind
    if os.environ.get("WAYLAND_DISPLAY"):
        return "wayland"
    if os.environ.get("DISPLAY"):
        return "x11"
    return ""


def is_wayland() -> bool:
    return session_type() == "wayland"


def is_x11() -> bool:
    return session_type() == "x11" or (
        IS_LINUX and bool(os.environ.get("DISPLAY")) and not is_wayland())


def popen_kwargs(*, new_console: bool = False, new_group: bool = False) -> dict:
    """subprocess kwargs that hide a console on Windows and stay valid on Linux."""
    if not IS_WINDOWS:
        return {}
    flags = CREATE_NEW_CONSOLE if new_console else CREATE_NO_WINDOW
    if new_group:
        flags |= CREATE_NEW_PROCESS_GROUP
    return {"creationflags": flags}


def gui_python() -> str:
    """Interpreter for GUI relaunch: pythonw.exe on Windows when present."""
    exe = Path(sys.executable)
    if IS_WINDOWS:
        gui = exe.with_name("pythonw.exe")
        if gui.exists():
            return str(gui)
    return str(exe)


def console_python() -> str:
    """Interpreter that still has a stdout (status lines, hooks)."""
    exe = Path(sys.executable)
    if IS_WINDOWS:
        console = exe.with_name("python.exe")
        if console.exists():
            return str(console)
    return str(exe)


def find_claude() -> str | None:
    """Claude Code CLI on PATH, then the usual per-user install folder."""
    found = shutil.which("claude")
    if found:
        return found
    names = ("claude.exe", "claude.cmd", "claude") if IS_WINDOWS else ("claude",)
    for name in names:
        local = Path.home() / ".local" / "bin" / name
        if local.exists():
            return str(local)
    return None


def open_path(target: str | Path) -> None:
    """Open a file, folder or URL with the desktop's default app."""
    text = str(target)
    if IS_WINDOWS:
        os.startfile(text)  # type: ignore[attr-defined]
        return
    opener = shutil.which("xdg-open") or shutil.which("gio")
    if not opener:
        raise OSError("xdg-open is not installed")
    args = [opener, text] if Path(opener).name == "xdg-open" else [opener, "open", text]
    subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


def open_terminal(command: str) -> None:
    """Run a command in a new visible terminal that stays open."""
    if IS_WINDOWS:
        shell = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
        subprocess.Popen([shell, "-NoExit", "-Command", command],
                         **popen_kwargs(new_console=True))
        return
    hold = f"{command}; echo; read -r -p 'Press Enter to close…' _"
    candidates = [
        ["gnome-terminal", "--", "bash", "-lc", hold],
        ["kgx", "--", "bash", "-lc", hold],
        ["xfce4-terminal", "-e", f"bash -lc {hold!r}"],
        ["konsole", "-e", "bash", "-lc", hold],
        ["x-terminal-emulator", "-e", "bash", "-lc", hold],
        ["xterm", "-e", "bash", "-lc", hold],
    ]
    for args in candidates:
        if shutil.which(args[0]):
            subprocess.Popen(args, start_new_session=True)
            return
    subprocess.Popen(["bash", "-lc", command], start_new_session=True)


def kill_tree(pid: int) -> None:
    """Stop a process and its children (best effort)."""
    if pid <= 0:
        return
    if IS_WINDOWS:
        subprocess.run(["taskkill", "/pid", str(pid), "/T", "/F"],
                       capture_output=True, **popen_kwargs())
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except (OSError, ProcessLookupError):
        try:
            os.kill(pid, signal.SIGTERM)
        except (OSError, ProcessLookupError):
            return
    time.sleep(0.05)
    try:
        os.killpg(pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            os.kill(pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass


# ---------- idle / work area ----------

def idle_seconds() -> float:
    """Seconds since the last keyboard or mouse input, or 0 if unknown."""
    global _idle_source
    if IS_WINDOWS:
        value = _windows_idle()
        if value is not None:
            _idle_source = "win32"
            return value
        return 0.0
    value = _gnome_idle()
    if value is not None:
        _idle_source = "gnome"
        return value
    value = _xss_idle()
    if value is not None:
        _idle_source = "xss"
        return value
    _idle_source = ""
    return 0.0


