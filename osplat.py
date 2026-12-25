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


def idle_available() -> bool:
    idle_seconds()
    return bool(_idle_source) or IS_WINDOWS


def _windows_idle() -> float | None:
    try:
        import ctypes
        from ctypes import wintypes

        class LastInput(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

        info = LastInput(ctypes.sizeof(LastInput), 0)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return 0.0
        tick = ctypes.windll.kernel32.GetTickCount()
        return ((tick - info.dwTime) & 0xFFFFFFFF) / 1000
    except (AttributeError, OSError):
        return None


def _gnome_idle() -> float | None:
    if not shutil.which("gdbus"):
        return None
    try:
        out = subprocess.run(
            ["gdbus", "call", "--session",
             "--dest", "org.gnome.Mutter.IdleMonitor",
             "--object-path", "/org/gnome/Mutter/IdleMonitor/Core",
             "--method", "org.gnome.Mutter.IdleMonitor.GetIdletime"],
            capture_output=True, text=True, timeout=1.5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    match = re.search(r"uint64\s+(\d+)", out.stdout)
    if not match:
        return None
    return int(match.group(1)) / 1000


def _xss_idle() -> float | None:
    if not os.environ.get("DISPLAY"):
        return None
    try:
        import ctypes

        class Info(ctypes.Structure):
            _fields_ = [("window", ctypes.c_ulong), ("state", ctypes.c_int),
                        ("kind", ctypes.c_int), ("til_or_since", ctypes.c_ulong),
                        ("idle", ctypes.c_ulong), ("eventMask", ctypes.c_ulong)]

        x11 = ctypes.cdll.LoadLibrary("libX11.so.6")
        xss = ctypes.cdll.LoadLibrary("libXss.so.1")
        x11.XOpenDisplay.restype = ctypes.c_void_p
        dpy = x11.XOpenDisplay(None)
        if not dpy:
            return None
        try:
            x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
            x11.XDefaultRootWindow.restype = ctypes.c_ulong
            xss.XScreenSaverAllocInfo.restype = ctypes.POINTER(Info)
            xss.XScreenSaverQueryInfo.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(Info)]
            info = xss.XScreenSaverAllocInfo()
            if not info:
                return None
            root = x11.XDefaultRootWindow(dpy)
            if not xss.XScreenSaverQueryInfo(dpy, root, info):
                return None
            return info.contents.idle / 1000
        finally:
            x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            x11.XCloseDisplay(dpy)
    except (OSError, AttributeError, ValueError):
        return None


def work_area(root: object | None = None) -> tuple[int, int, int, int]:
    """Screen area not covered by panels: (left, top, right, bottom)."""
    if IS_WINDOWS:
        area = _windows_work_area()
        if area:
            return area
    area = _x11_work_area()
    if area:
        return area
    if root is not None:
        try:
            w = int(root.winfo_screenwidth())  # type: ignore[attr-defined]
            h = int(root.winfo_screenheight())  # type: ignore[attr-defined]
            top = 32 if IS_LINUX else 0
            return 0, top, w, h
        except Exception:  # noqa: BLE001 - Tk may not be ready
            pass
    return 0, 0, 1920, 1080


def _windows_work_area() -> tuple[int, int, int, int] | None:
    try:
        import ctypes
        from ctypes import wintypes

        rect = wintypes.RECT()
        ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0)
        return rect.left, rect.top, rect.right, rect.bottom
    except (AttributeError, OSError):
        return None


def _x11_work_area() -> tuple[int, int, int, int] | None:
    if not os.environ.get("DISPLAY"):
        return None
    try:
        import ctypes

        x11 = ctypes.cdll.LoadLibrary("libX11.so.6")
        x11.XOpenDisplay.restype = ctypes.c_void_p
        dpy = x11.XOpenDisplay(None)
        if not dpy:
            return None
        try:
            x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
            x11.XDefaultRootWindow.restype = ctypes.c_ulong
            x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
            x11.XInternAtom.restype = ctypes.c_ulong
            atom = x11.XInternAtom(dpy, b"_NET_WORKAREA", 0)
            actual_type = ctypes.c_ulong()
            actual_fmt = ctypes.c_int()
            nitems = ctypes.c_ulong()
            bytes_after = ctypes.c_ulong()
            prop = ctypes.c_void_p()
            x11.XGetWindowProperty.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_long,
                ctypes.c_long, ctypes.c_int, ctypes.c_ulong,
                ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(ctypes.c_void_p)]
            status = x11.XGetWindowProperty(
                dpy, x11.XDefaultRootWindow(dpy), atom, 0, 4, 0, 0,
                ctypes.byref(actual_type), ctypes.byref(actual_fmt),
                ctypes.byref(nitems), ctypes.byref(bytes_after), ctypes.byref(prop))
            if status != 0 or not prop or nitems.value < 4:
                return None
            vals = (ctypes.c_long * nitems.value).from_address(prop.value)
            x, y, w, h = int(vals[0]), int(vals[1]), int(vals[2]), int(vals[3])
            x11.XFree.argtypes = [ctypes.c_void_p]
            x11.XFree(prop)
            if w <= 0 or h <= 0:
                return None
            return x, y, x + w, y + h
        finally:
            x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            x11.XCloseDisplay(dpy)
    except (OSError, AttributeError, ValueError):
        return None


# ---------- windows / foreground ----------

def hwnd_of(win: object) -> int:
    """Native window id. On Linux this is the Tk window id."""
    try:
        win.update_idletasks()  # type: ignore[attr-defined]
        wid = int(win.winfo_id())  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        return 0
    if not IS_WINDOWS:
        return wid
    try:
        import ctypes
        parent = ctypes.windll.user32.GetParent(wid)
        return parent or wid
    except (AttributeError, OSError):
        return wid


def focus_window_id(win: object) -> None:
    """Bring a Tk popup to the front so its caret blinks."""
    try:
        widget_focus = getattr(win, "focus_force", None)
        if IS_WINDOWS:
            import ctypes
            ctypes.windll.user32.SetForegroundWindow(hwnd_of(win))
        else:
            lift = getattr(win, "lift", None)
            if lift:
                lift()
            attr = getattr(win, "attributes", None)
            if attr:
                try:
                    win.attributes("-topmost", True)  # type: ignore[attr-defined]
                except Exception:  # noqa: BLE001
                    pass
        if widget_focus:
            widget_focus()
    except Exception:  # noqa: BLE001
        pass


def foreground_app() -> tuple[str, str, int]:
    """(window title, app name, window id) of the focused window, if known."""
    if IS_WINDOWS:
        return _windows_foreground()
    if os.environ.get("DISPLAY"):
        got = _x11_foreground()
        if got[0] or got[1]:
            return got
    return "", "", 0


def _windows_foreground() -> tuple[str, str, int]:
    try:
        import ctypes
        from ctypes import wintypes

        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return "", "", 0
        length = user32.GetWindowTextLengthW(hwnd)
        title = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, title, length + 1)
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        exe = ""
        handle = kernel32.OpenProcess(0x1000, False, pid.value)
        if handle:
            size = wintypes.DWORD(520)
            buf = ctypes.create_unicode_buffer(520)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                exe = buf.value.rsplit("\\", 1)[-1]
            kernel32.CloseHandle(handle)
        return title.value, exe, hwnd
    except (AttributeError, OSError):
        return "", "", 0


def _x11_window_title(x11: object, dpy: object, win: int) -> str:
    import ctypes

    x11.XFetchName.argtypes = [ctypes.c_void_p, ctypes.c_ulong,  # type: ignore[attr-defined]
                               ctypes.POINTER(ctypes.c_char_p)]
    name = ctypes.c_char_p()
    if x11.XFetchName(dpy, win, ctypes.byref(name)) and name.value:  # type: ignore[attr-defined]
        title = name.value.decode("utf-8", "replace")
        x11.XFree.argtypes = [ctypes.c_void_p]  # type: ignore[attr-defined]
        x11.XFree(name)
        return title
    return ""


def _x11_foreground() -> tuple[str, str, int]:
    try:
        import ctypes

        x11 = ctypes.cdll.LoadLibrary("libX11.so.6")
        x11.XOpenDisplay.restype = ctypes.c_void_p
        dpy = x11.XOpenDisplay(None)
        if not dpy:
            return "", "", 0
        try:
            x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
            x11.XDefaultRootWindow.restype = ctypes.c_ulong
            x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
            x11.XInternAtom.restype = ctypes.c_ulong
            root = x11.XDefaultRootWindow(dpy)
            atom = x11.XInternAtom(dpy, b"_NET_ACTIVE_WINDOW", 1)
            actual_type = ctypes.c_ulong()
            actual_fmt = ctypes.c_int()
            nitems = ctypes.c_ulong()
            bytes_after = ctypes.c_ulong()
            prop = ctypes.c_void_p()
            x11.XGetWindowProperty.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_long,
                ctypes.c_long, ctypes.c_int, ctypes.c_ulong,
                ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(ctypes.c_void_p)]
            win = 0
            if atom:
                x11.XGetWindowProperty(
                    dpy, root, atom, 0, 1, 0, 0,
                    ctypes.byref(actual_type), ctypes.byref(actual_fmt),
                    ctypes.byref(nitems), ctypes.byref(bytes_after), ctypes.byref(prop))
                if prop and nitems.value:
                    win = int((ctypes.c_ulong * 1).from_address(prop.value)[0])
                    x11.XFree.argtypes = [ctypes.c_void_p]
                    x11.XFree(prop)
            if not win:
                focused = ctypes.c_ulong()
                revert = ctypes.c_int()
                x11.XGetInputFocus.argtypes = [
                    ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong),
                    ctypes.POINTER(ctypes.c_int)]
                x11.XGetInputFocus(dpy, ctypes.byref(focused), ctypes.byref(revert))
                win = int(focused.value)
            title = _x11_window_title(x11, dpy, win) if win else ""
            app = _x11_wm_class(x11, dpy, win) if win else ""
            return title, app, win
        finally:
            x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            x11.XCloseDisplay(dpy)
    except (OSError, AttributeError, ValueError):
        return "", "", 0


def _x11_wm_class(x11: object, dpy: object, win: int) -> str:
    import ctypes

    class XClassHint(ctypes.Structure):
        _fields_ = [("res_name", ctypes.c_char_p), ("res_class", ctypes.c_char_p)]

    hint = XClassHint()
    x11.XGetClassHint.argtypes = [ctypes.c_void_p, ctypes.c_ulong,  # type: ignore[attr-defined]
                                  ctypes.POINTER(XClassHint)]
    if not x11.XGetClassHint(dpy, win, ctypes.byref(hint)):  # type: ignore[attr-defined]
        return ""
    name = (hint.res_class or hint.res_name or b"").decode("utf-8", "replace")
    x11.XFree.argtypes = [ctypes.c_void_p]  # type: ignore[attr-defined]
    if hint.res_name:
        x11.XFree(hint.res_name)
    if hint.res_class:
        x11.XFree(hint.res_class)
    return name


def list_windows() -> list[dict]:
    """Visible windows as {hwnd, title, app}. Empty on Wayland without X11."""
    if IS_WINDOWS:
        return []
    if not os.environ.get("DISPLAY"):
        return []
    try:
        import ctypes

        x11 = ctypes.cdll.LoadLibrary("libX11.so.6")
        x11.XOpenDisplay.restype = ctypes.c_void_p
        dpy = x11.XOpenDisplay(None)
        if not dpy:
            return []
        try:
            x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
            x11.XDefaultRootWindow.restype = ctypes.c_ulong
            x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
            x11.XInternAtom.restype = ctypes.c_ulong
            root = x11.XDefaultRootWindow(dpy)
            atom = x11.XInternAtom(dpy, b"_NET_CLIENT_LIST", 1)
            if not atom:
                return []
            actual_type = ctypes.c_ulong()
            actual_fmt = ctypes.c_int()
            nitems = ctypes.c_ulong()
            bytes_after = ctypes.c_ulong()
            prop = ctypes.c_void_p()
            x11.XGetWindowProperty.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_long,
                ctypes.c_long, ctypes.c_int, ctypes.c_ulong,
                ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(ctypes.c_void_p)]
            x11.XGetWindowProperty(
                dpy, root, atom, 0, 1024, 0, 0,
                ctypes.byref(actual_type), ctypes.byref(actual_fmt),
                ctypes.byref(nitems), ctypes.byref(bytes_after), ctypes.byref(prop))
            out: list[dict] = []
            if prop and nitems.value:
                ids = (ctypes.c_ulong * nitems.value).from_address(prop.value)
                for wid in ids:
                    title = _x11_window_title(x11, dpy, int(wid))
                    app = _x11_wm_class(x11, dpy, int(wid))
                    if title or app:
                        out.append({"hwnd": int(wid), "title": title, "app": app})
                x11.XFree.argtypes = [ctypes.c_void_p]
                x11.XFree(prop)
            return out
        finally:
            x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            x11.XCloseDisplay(dpy)
    except (OSError, AttributeError, ValueError):
        return []


def focus_native(hwnd: int) -> bool:
    """Focus a native window id. False when the session cannot do it."""
    if not hwnd:
        return False
    if IS_WINDOWS:
        try:
            import ctypes
            user32 = ctypes.windll.user32
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)
            user32.SetForegroundWindow(hwnd)
            return True
        except (AttributeError, OSError):
            return False
    if not os.environ.get("DISPLAY"):
        return False
    try:
        import ctypes

        x11 = ctypes.cdll.LoadLibrary("libX11.so.6")
        x11.XOpenDisplay.restype = ctypes.c_void_p
        dpy = x11.XOpenDisplay(None)
        if not dpy:
            return False
        try:
            x11.XRaiseWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            x11.XSetInputFocus.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
            x11.XRaiseWindow(dpy, hwnd)
            x11.XSetInputFocus(dpy, hwnd, 1, 0)
            x11.XFlush.argtypes = [ctypes.c_void_p]
            x11.XFlush(dpy)
            return True
        finally:
            x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            x11.XCloseDisplay(dpy)
    except (OSError, AttributeError, ValueError):
        return False


def find_window_for_pids(pids: list[int]) -> int:
    """Best-effort top-level window belonging to one of these pids (X11)."""
    if not pids:
        return 0
    if IS_WINDOWS:
        return 0  # claude_pet keeps the Win32 EnumWindows path
    wanted = set(pids)
    for win in list_windows():
        pid = _x11_window_pid(win["hwnd"])
        if pid in wanted:
            return int(win["hwnd"])
    return 0


def _x11_window_pid(hwnd: int) -> int:
    if not os.environ.get("DISPLAY") or not hwnd:
        return 0
    try:
        import ctypes

        x11 = ctypes.cdll.LoadLibrary("libX11.so.6")
        x11.XOpenDisplay.restype = ctypes.c_void_p
        dpy = x11.XOpenDisplay(None)
        if not dpy:
            return 0
        try:
            x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
            x11.XInternAtom.restype = ctypes.c_ulong
            atom = x11.XInternAtom(dpy, b"_NET_WM_PID", 1)
            if not atom:
                return 0
            actual_type = ctypes.c_ulong()
            actual_fmt = ctypes.c_int()
            nitems = ctypes.c_ulong()
            bytes_after = ctypes.c_ulong()
            prop = ctypes.c_void_p()
            x11.XGetWindowProperty.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_long,
                ctypes.c_long, ctypes.c_int, ctypes.c_ulong,
                ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(ctypes.c_void_p)]
            x11.XGetWindowProperty(
                dpy, hwnd, atom, 0, 1, 0, 0,
                ctypes.byref(actual_type), ctypes.byref(actual_fmt),
                ctypes.byref(nitems), ctypes.byref(bytes_after), ctypes.byref(prop))
            pid = 0
            if prop and nitems.value:
                pid = int((ctypes.c_ulong * 1).from_address(prop.value)[0])
                x11.XFree.argtypes = [ctypes.c_void_p]
                x11.XFree(prop)
            return pid
        finally:
            x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            x11.XCloseDisplay(dpy)
    except (OSError, AttributeError, ValueError):
        return 0


def minimize_native(hwnd: int) -> None:
    if not hwnd:
        return
    if IS_WINDOWS:
        try:
            import ctypes
            ctypes.windll.user32.ShowWindow(hwnd, 6)
        except (AttributeError, OSError):
            pass
        return
    if shutil.which("xdotool"):
        subprocess.run(["xdotool", "windowminimize", str(hwnd)],
                       capture_output=True, timeout=3)


# ---------- TTS / chime ----------

_speak_proc: subprocess.Popen | None = None


def speak(text: str) -> subprocess.Popen | None:
    """Start speaking text. Returns the process so the caller can stop it."""
    global _speak_proc
    stop_speaking()
    clean = " ".join((text or "").split())
    if not clean:
        return None
    try:
        if IS_WINDOWS:
            script = Path(__file__).resolve().parent / "speak.ps1"
            proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                 "-File", str(script)],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, **popen_kwargs())
            assert proc.stdin is not None
            proc.stdin.write(clean.encode("utf-8"))
            proc.stdin.close()
        elif shutil.which("spd-say"):
            proc = subprocess.Popen(
                ["spd-say", "-w", clean],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            return None
    except OSError:
        return None
    _speak_proc = proc
    return proc


def stop_speaking(proc: subprocess.Popen | None = None) -> None:
    global _speak_proc
    target = proc or _speak_proc
    if target is not None and target.poll() is None:
        try:
            target.kill()
        except OSError:
            pass
    if IS_LINUX and shutil.which("spd-say"):
        subprocess.run(["spd-say", "-C"], capture_output=True, timeout=2)
    if target is _speak_proc or proc is None:
        _speak_proc = None


def play_chime() -> None:
    """Short notification sound for the water reminder."""
    if IS_WINDOWS:
        try:
            import winsound
            for freq, ms in ((1047, 140), (1319, 140), (1568, 140), (2093, 260)):
                winsound.Beep(freq, ms)
        except (ImportError, RuntimeError):
            pass
        return
    players = [
        ["canberra-gtk-play", "-i", "complete"],
        ["canberra-gtk-play", "-i", "bell"],
        ["paplay", "/usr/share/sounds/freedesktop/stereo/complete.oga"],
        ["pw-play", "/usr/share/sounds/freedesktop/stereo/complete.oga"],
    ]
    for args in players:
        if shutil.which(args[0]) and (len(args) < 2 or args[0].startswith("canberra")
                                      or Path(args[-1]).exists()):
            try:
                subprocess.run(args, capture_output=True, timeout=4)
                return
            except (OSError, subprocess.TimeoutExpired):
                continue
    if shutil.which("spd-say"):
        subprocess.run(["spd-say", "-w", "ding"], capture_output=True, timeout=4)


# ---------- screenshot ----------

def virtual_screen() -> tuple[int, int, int, int]:
    """(x, y, width, height) spanning the desktop."""
    if IS_WINDOWS:
        try:
            import ctypes
            metrics = ctypes.windll.user32.GetSystemMetrics
            return metrics(76), metrics(77), metrics(78), metrics(79)
        except (AttributeError, OSError):
            pass
    left, top, right, bottom = work_area()
    # work_area already excludes panels; snipping wants the full screen
    try:
        import tkinter as tk
        root = tk._default_root  # type: ignore[attr-defined]
        if root is not None:
            return 0, 0, int(root.winfo_screenwidth()), int(root.winfo_screenheight())
    except Exception:  # noqa: BLE001
        pass
    return left, top, max(1, right - left), max(1, bottom - top)


def grab_png(path: Path | None = None) -> Path:
    """Capture the screen to a PNG. Raises OSError with a clear reason."""
    dest = path or Path(os.environ.get("TMPDIR", "/tmp")) / f"boba-shot-{int(time.time())}.png"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS:
        raise OSError("Windows capture uses snip.grab")
    # Portal waits on a GLib loop; keep that off the Tk thread.
    if threading.current_thread() is threading.main_thread():
        box: dict = {}

        def work() -> None:
            try:
                box["path"] = _grab_png_linux(dest)
            except Exception as exc:  # noqa: BLE001
                box["error"] = exc

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        thread.join(16)
        if "path" in box:
            return box["path"]
        raise OSError(str(box.get("error") or "Screenshot timed out"))
    return _grab_png_linux(dest)


def _grab_png_linux(dest: Path) -> Path:
    errors: list[str] = []
    for grabber in (_portal_screenshot, _gnome_screenshot_cli, _grim_screenshot,
                    _x11_screenshot):
        try:
            grabber(dest)
            if dest.is_file() and dest.stat().st_size > 0:
                return dest
        except Exception as exc:  # noqa: BLE001 - try the next backend
            errors.append(f"{grabber.__name__}: {exc}")
    raise OSError("Screenshot is not available on this session"
                  + (f" ({'; '.join(errors)})" if errors else ""))


def grab_bgra(x: int, y: int, w: int, h: int) -> bytes:
    """Screen rectangle as top-down BGRA. Linux captures then crops."""
    png = grab_png()
    raw, pw, ph = png_to_bgra(png.read_bytes())
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(pw, x0 + max(1, w)), min(ph, y0 + max(1, h))
    cw, ch = max(1, x1 - x0), max(1, y1 - y0)
    out = bytearray(cw * ch * 4)
    for row in range(ch):
        src = ((y0 + row) * pw + x0) * 4
        dst = row * cw * 4
        out[dst:dst + cw * 4] = raw[src:src + cw * 4]
    try:
        png.unlink()
    except OSError:
        pass
    return bytes(out)


def png_to_bgra(data: bytes) -> tuple[bytes, int, int]:
    """Decode an 8-bit RGB/RGBA PNG to BGRA. Stdlib only."""
    import struct
    import zlib

    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise OSError("not a PNG")
    pos = 8
    width = height = 0
    bit_depth = color = 0
    raw = b""
    while pos + 8 <= len(data):
        size = struct.unpack(">I", data[pos:pos + 4])[0]
        kind = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + size]
        pos += 12 + size
        if kind == b"IHDR":
            width, height, bit_depth, color = struct.unpack(">IIBB", chunk[:10])
        elif kind == b"IDAT":
            raw += chunk
        elif kind == b"IEND":
            break
    if bit_depth != 8 or color not in (2, 6) or not width:
        raise OSError("unsupported PNG format")
    channels = 3 if color == 2 else 4
    decoded = zlib.decompress(raw)
    stride = width * channels
    rows = []
    prev = bytearray(stride)
    i = 0
    for _ in range(height):
        filt = decoded[i]
        i += 1
        row = bytearray(decoded[i:i + stride])
        i += stride
        _png_unfilter(filt, row, prev, channels)
        rows.append(row)
        prev = row
    out = bytearray(width * height * 4)
    for y, row in enumerate(rows):
        for x in range(width):
            s = x * channels
            d = (y * width + x) * 4
            r, g, b = row[s], row[s + 1], row[s + 2]
            a = row[s + 3] if channels == 4 else 255
            out[d:d + 4] = bytes((b, g, r, a))
    return bytes(out), width, height


def _png_unfilter(filt: int, row: bytearray, prev: bytearray, bpp: int) -> None:
    if filt == 0:
        return
    for i in range(len(row)):
        left = row[i - bpp] if i >= bpp else 0
        up = prev[i]
        ul = prev[i - bpp] if i >= bpp else 0
        if filt == 1:
            row[i] = (row[i] + left) & 255
        elif filt == 2:
            row[i] = (row[i] + up) & 255
        elif filt == 3:
            row[i] = (row[i] + ((left + up) // 2)) & 255
        elif filt == 4:
            row[i] = (row[i] + _paeth(left, up, ul)) & 255


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def _portal_screenshot(dest: Path) -> None:
    try:
        import gi
        from gi.repository import Gio, GLib
    except ImportError as exc:
        raise OSError("python3-gi is not available") from exc
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    token = f"boba{os.getpid()}{int(time.time() * 1000) % 100000}"
    sender = bus.get_unique_name()[1:].replace(".", "_")
    request_path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
    loop = GLib.MainLoop()
    result: dict = {}

    def on_response(_c, _s, _p, _i, _sig, params) -> None:
        result["params"] = params.unpack()
        loop.quit()

    bus.signal_subscribe(None, "org.freedesktop.portal.Request", "Response",
                         request_path, None, Gio.DBusSignalFlags.NONE, on_response)
    proxy = Gio.DBusProxy.new_sync(
        bus, Gio.DBusProxyFlags.NONE, None,
        "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
        "org.freedesktop.portal.Screenshot", None)
    opts = {"handle_token": GLib.Variant("s", token),
            "interactive": GLib.Variant("b", False)}
    proxy.call_sync("Screenshot", GLib.Variant("(sa{sv})", ("", opts)),
                    Gio.DBusCallFlags.NONE, 8000, None)

    def timed_out() -> bool:
        result["timeout"] = True
        loop.quit()
        return False

    GLib.timeout_add_seconds(12, timed_out)
    loop.run()
    if result.get("timeout") or "params" not in result:
        raise OSError("desktop portal screenshot timed out")
    code, payload = result["params"]
    if code != 0:
        raise OSError("desktop portal screenshot was cancelled or denied")
    uri = str(payload.get("uri") or "")
    src = Path(uri[7:] if uri.startswith("file://") else uri)
    if not src.is_file():
        raise OSError("portal screenshot file missing")
    dest.write_bytes(src.read_bytes())


def _gnome_screenshot_cli(dest: Path) -> None:
    exe = shutil.which("gnome-screenshot")
    if not exe:
        raise OSError("gnome-screenshot not installed")
    subprocess.run([exe, "-f", str(dest)], check=True, timeout=10,
                   capture_output=True)


def _grim_screenshot(dest: Path) -> None:
    exe = shutil.which("grim")
    if not exe:
        raise OSError("grim not installed")
    subprocess.run([exe, str(dest)], check=True, timeout=10, capture_output=True)


def _x11_screenshot(dest: Path) -> None:
    if session_type() == "wayland":
        raise OSError("X11 grab skipped on Wayland")
    try:
        import gi
        gi.require_version("Gdk", "3.0")
        from gi.repository import Gdk
    except (ImportError, ValueError) as exc:
        raise OSError("Gdk not available") from exc
    root = Gdk.get_default_root_window()
    if root is None:
        raise OSError("no root window")
    w, h = root.get_width(), root.get_height()
    if w <= 0 or h <= 0:
        raise OSError("empty root window")
    pix = Gdk.pixbuf_get_from_window(root, 0, 0, w, h)
    if pix is None:
        raise OSError("Gdk grab failed")
    pix.savev(str(dest), "png", [], [])


# ---------- clipboard / media / apps ----------

def clipboard_get(widget: object | None = None) -> str:
    if widget is not None:
        try:
            return str(widget.clipboard_get())  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
    for args in (["wl-paste", "-n"], ["xclip", "-selection", "clipboard", "-o"],
                 ["xsel", "-b", "-o"]):
        if shutil.which(args[0]):
            try:
                out = subprocess.run(args, capture_output=True, timeout=3)
                if out.returncode == 0:
                    return out.stdout.decode("utf-8", "replace")
            except (OSError, subprocess.TimeoutExpired):
                continue
    return ""


def clipboard_set(text: str, widget: object | None = None) -> None:
    if widget is not None:
        try:
            widget.clipboard_clear()  # type: ignore[attr-defined]
            widget.clipboard_append(text)  # type: ignore[attr-defined]
            widget.update()  # type: ignore[attr-defined]
            return
        except Exception:  # noqa: BLE001
            pass
    payload = text.encode("utf-8")
    for args in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "-b", "-i"]):
        if shutil.which(args[0]):
            subprocess.run(args, input=payload, timeout=3, capture_output=True)
            return
    raise OSError("No clipboard tool available")


def set_volume(level: int | None = None, delta: int | None = None,
               mute: bool | None = None) -> str:
    """Change the default sink volume. Returns a short status line."""
    if shutil.which("wpctl"):
        if mute is True:
            subprocess.run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1"],
                           capture_output=True, timeout=3)
            return "Muted."
        if mute is False:
            subprocess.run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"],
                           capture_output=True, timeout=3)
        if level is not None:
            subprocess.run(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@",
                            f"{max(0, min(100, level))}%"],
                           capture_output=True, timeout=3)
            return f"Volume set to about {level}%."
        if delta:
            sign = "+" if delta > 0 else "-"
            subprocess.run(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@",
                            f"{abs(delta)}%{sign}"],
                           capture_output=True, timeout=3)
            return "Volume changed."
        subprocess.run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "toggle"],
                       capture_output=True, timeout=3)
        return "Mute toggled."
    if shutil.which("amixer"):
        if mute is not None or (level is None and delta is None):
            subprocess.run(["amixer", "-q", "set", "Master", "toggle"],
                           capture_output=True, timeout=3)
            return "Mute toggled."
        if level is not None:
            subprocess.run(["amixer", "-q", "set", "Master", f"{level}%"],
                           capture_output=True, timeout=3)
            return f"Volume set to about {level}%."
        step = "5%+" if (delta or 0) > 0 else "5%-"
        subprocess.run(["amixer", "-q", "set", "Master", step],
                       capture_output=True, timeout=3)
        return "Volume changed."
    raise OSError("No volume control (wpctl / amixer) found")


def media_action(action: str) -> str:
    mapping = {"play_pause": "play-pause", "next": "next", "previous": "previous"}
    key = mapping.get(action)
    if key and shutil.which("playerctl"):
        subprocess.run(["playerctl", key], capture_output=True, timeout=3)
        return f"Done: {action.replace('_', ' ')}."
    # GNOME media keys via dbus is unreliable; report the limit clearly.
    raise OSError("Media keys need playerctl on Linux")


def linux_apps() -> list[tuple[str, str]]:
    """(display name, desktop file id) from installed .desktop files."""
    apps: list[tuple[str, str]] = []
    dirs = [Path("/usr/share/applications"),
            Path.home() / ".local" / "share" / "applications"]
    for folder in dirs:
        if not folder.is_dir():
            continue
        for path in folder.glob("*.desktop"):
            name = path.stem
            try:
                for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                    if line.startswith("Name=") and not line.startswith("Name["):
                        name = line.split("=", 1)[1].strip() or name
                        break
            except OSError:
                continue
            apps.append((name, path.stem))
    return apps


def launch_desktop(app_id: str) -> None:
    desktop = app_id if app_id.endswith(".desktop") else f"{app_id}.desktop"
    if shutil.which("gtk-launch"):
        subprocess.Popen(["gtk-launch", desktop], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return
    open_path(desktop)


def run_shell(command: str, timeout: int = 60) -> str:
    """Run a user command: PowerShell on Windows, bash on Linux."""
    if IS_WINDOWS:
        args = ["powershell", "-NoProfile", "-NonInteractive", "-Command", command]
    else:
        args = ["bash", "-lc", command]
    out = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                         errors="replace", timeout=timeout, stdin=subprocess.DEVNULL,
                         **popen_kwargs())
    text = (out.stdout + ("\n" + out.stderr if out.stderr.strip() else "")).strip()
    return text or f"(no output, exit code {out.returncode})"


# ---------- hotkeys ----------

class Hotkeys:
    """Global hotkeys when the session allows them; otherwise a no-op.

    On Windows the pet still uses its own RegisterHotKey loop. This helper
    is the Linux path: XGrabKey on Xorg, nothing on Wayland.
    """

    def __init__(self, bindings: dict[str, Callable[[], None]],
                 post: Callable[[Callable[[], None]], None]) -> None:
        self.bindings = bindings
        self.post = post
        self._stop = False
        self.available = False

    def start(self) -> bool:
        if IS_WINDOWS or is_wayland() or not os.environ.get("DISPLAY"):
            return False
        try:
            import threading
            threading.Thread(target=self._x11_loop, daemon=True, name="hotkeys").start()
            self.available = True
            return True
        except Exception:  # noqa: BLE001
            return False

    def stop(self) -> None:
        self._stop = True

    def _x11_loop(self) -> None:
        try:
            import ctypes

            x11 = ctypes.cdll.LoadLibrary("libX11.so.6")
            x11.XOpenDisplay.restype = ctypes.c_void_p
            dpy = x11.XOpenDisplay(None)
            if not dpy:
                self.available = False
                return
            x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
            x11.XDefaultRootWindow.restype = ctypes.c_ulong
            root = x11.XDefaultRootWindow(dpy)
            x11.XStringToKeysym.argtypes = [ctypes.c_char_p]
            x11.XStringToKeysym.restype = ctypes.c_ulong
            x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            x11.XKeysymToKeycode.restype = ctypes.c_uint
            # ControlMask | Mod1Mask
            mods = 0x4 | 0x8
            keys = {"space": "space", "v": "v", "s": "s", "l": "l"}
            grabbed: dict[int, str] = {}
            x11.XGrabKey.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_ulong,
                ctypes.c_int, ctypes.c_int, ctypes.c_int]
            for name, keysym in keys.items():
                if name not in self.bindings:
                    continue
                code = x11.XKeysymToKeycode(dpy, x11.XStringToKeysym(keysym.encode()))
                if not code:
                    continue
                for extra in (0, 0x2, 0x10, 0x12):  # lock / numlock variants
                    x11.XGrabKey(dpy, code, mods | extra, root, 1, 1, 1)
                grabbed[code] = name
            x11.XSelectInput.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_long]
            x11.XSelectInput(dpy, root, 1)  # KeyPressMask
            # XEvent is large; read keycode from the KeyPress layout.
            event = (ctypes.c_long * 24)()
            x11.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            x11.XPending.argtypes = [ctypes.c_void_p]
            while not self._stop:
                if x11.XPending(dpy):
                    x11.XNextEvent(dpy, event)
                    etype = event[0] & 0xFFFFFFFF
                    if etype == 2:  # KeyPress
                        keycode = event[10] & 0xFF  # typical 64-bit layout; best effort
                        # Fallback: xkey.keycode is at offset 84 on LP64
                        raw = ctypes.cast(event, ctypes.POINTER(ctypes.c_char))
                        keycode = raw[84] if True else keycode
                        name = grabbed.get(keycode)
                        if name and name in self.bindings:
                            self.post(self.bindings[name])
                else:
                    time.sleep(0.05)
            x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            x11.XCloseDisplay(dpy)
        except Exception:  # noqa: BLE001
            self.available = False


def apply_transparency(win: object, color: str) -> bool:
    """Try Tk color-key transparency. False when the session paints a box."""
    try:
        win.attributes("-transparentcolor", color)  # type: ignore[attr-defined]
        return True
    except Exception:  # noqa: BLE001 - TclError on some Linux builds
        return False


def dpi_scale() -> float:
    """UI scale. Linux reads Xft.dpi when present, else 1.0."""
    if IS_WINDOWS:
        try:
            import ctypes
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
            except (AttributeError, OSError):
                ctypes.windll.user32.SetProcessDPIAware()
            return ctypes.windll.user32.GetDpiForSystem() / 96
        except (AttributeError, OSError):
            return 1.0
    raw = os.environ.get("BOBA_PET_SCALE") or os.environ.get("GDK_SCALE")
    if raw:
        try:
            return max(1.0, float(raw))
        except ValueError:
            pass
    try:
        out = subprocess.run(["xrdb", "-query"], capture_output=True, text=True, timeout=1)
        for line in out.stdout.splitlines():
            if "Xft.dpi" in line:
                dpi = float(line.split(":")[-1].strip())
                return max(1.0, dpi / 96)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return 1.0
