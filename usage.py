"""Usage meter: how much of each AI provider's allowance is used.

All sources are local files; nothing is sent anywhere.

- Claude Code: pet_status.py runs as Claude Code's status line and saves the
  plan's 5-hour and weekly limits (which Claude Code passes to status lines)
  into USAGE_FILE. Today's tokens are summed from the transcripts in
  ~/.claude*/projects.
- Codex: its session logs in ~/.codex/sessions carry the ChatGPT plan's
  5-hour and weekly limits and token counts.
- Groq, Gemini API, Antigravity (only the pet calls these): providers.py
  calls record() after each request, with Groq's daily request limit taken
  from its response headers.
"""

import json
import os
import shutil
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

USAGE_FILE = Path.home() / ".claude-pet-usage.json"
WARN_AT = (80, 95)  # percent of a limit that triggers a warning
STALE_LIMITS = 6 * 3600  # Claude limits older than this are not trusted
CODEX_DIR = Path.home() / ".codex" / "sessions"
# status lines that were there before ours: pet_status.py runs and prints them
WRAPPED_FILE = Path.home() / ".claude-pet-statusline.json"
APP_DIR = Path(__file__).resolve().parent
WINDOWS = {"five_hour": "5h", "seven_day": "week"}


# ---------- the shared usage file ----------
def load() -> dict:
    try:
        return json.loads(USAGE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save(data: dict) -> None:
    tmp = USAGE_FILE.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        os.replace(tmp, USAGE_FILE)
    except OSError:
        pass


def record(provider: str, tokens: int = 0, requests: int = 1,
           limit: int | None = None, remaining: int | None = None) -> None:
    """Count one of the pet's own requests (Groq, Gemini API, Antigravity).

    limit / remaining: the provider's daily request allowance, when known.
    """
    data = load()
    today = date.today().isoformat()
    day = data.setdefault("pet", {}).get(provider, {})
    if day.get("day") != today:
        day = {"day": today, "tokens": 0, "requests": 0}
    day["tokens"] += int(tokens or 0)
    day["requests"] += requests
    if limit:
        day["limit"], day["remaining"] = int(limit), int(remaining or 0)
    data["pet"][provider] = day
    save(data)


def record_claude_limits(account: str, rate_limits: dict) -> None:
    """Called by the status line with Claude Code's rate_limits."""
    data = load()
    limits = {k: {"pct": float(v.get("used_percentage") or 0),
                  "resets_at": v.get("resets_at")}
              for k, v in (rate_limits or {}).items() if k in WINDOWS and v}
    if not limits:
        return
    data.setdefault("claude", {})[account] = {"time": time.time(), **limits}
    save(data)


# ---------- Claude Code status line ----------
def status_line_command() -> str:
    """The command Claude Code runs for the status line (our pet_status.py)."""
    import osplat
    exe = osplat.console_python()  # status lines need a stdout
    return f'"{exe}" "{APP_DIR / "pet_status.py"}"'


def status_line_targets() -> list[Path]:
    """settings.json of every Claude Code account folder."""
    home = Path.home()
    return [d / "settings.json" for d in home.glob(".claude*")
            if (d / "projects").is_dir() and not d.name.endswith("backups")]


def install_status_line() -> tuple[int, int]:
    """Make pet_status.py the status line of every Claude Code account.

    An account that already has a status line keeps it: the old command is
    saved in WRAPPED_FILE and pet_status.py runs it and prints its output
    unchanged. Returns (installed, skipped). Each changed settings file is
    backed up next to itself first.
    """
    done = skipped = 0
    try:
        wrapped = json.loads(WRAPPED_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        wrapped = {}
    for path in status_line_targets():
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except (OSError, ValueError):
            skipped += 1
            continue
        current = (data.get("statusLine") or {}).get("command", "")
        if "pet_status.py" in current:
            done += 1
            continue
        if current:
            wrapped[str(path.parent.resolve()).lower()] = current
            WRAPPED_FILE.write_text(json.dumps(wrapped, indent=1), encoding="utf-8")
        if path.exists():
            shutil.copy(path, path.with_suffix(".json.pet-backup"))
        data["statusLine"] = {"type": "command", "command": status_line_command(),
                              "padding": 0}
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        done += 1
    return done, skipped


def status_line_installed() -> bool:
    for path in status_line_targets():
        try:
            if "pet_status.py" in path.read_text(encoding="utf-8"):
                return True
        except OSError:
            continue
    return False


# ---------- Claude Code: today's tokens from transcripts ----------
class ClaudeTokens:
    """Sums today's tokens across all Claude Code accounts, incrementally."""

    def __init__(self) -> None:
        self.day = ""
        self.offsets: dict[Path, int] = {}
        self.seen: set[str] = set()
        self.total = {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0}

    def scan(self) -> dict:
        today = date.today()
        if self.day != today.isoformat():
            self.__init__()
            self.day = today.isoformat()
        midnight = datetime.combine(today, datetime.min.time()).timestamp()
        for cfg in Path.home().glob(".claude*"):
            projects = cfg / "projects"
            if not projects.is_dir() or cfg.name.endswith("backups"):
                continue
            for path in projects.glob("**/*.jsonl"):
                try:
                    st = path.stat()
                except OSError:
                    continue
                if st.st_mtime < midnight or self.offsets.get(path) == st.st_size:
                    continue
                self._read(path, st.st_size, midnight)
        return dict(self.total)

    def _read(self, path: Path, size: int, midnight: float) -> None:
        start = self.offsets.get(path, 0)
        if size < start:
            start = 0
        try:
            with open(path, "rb") as f:
                f.seek(start)
                chunk = f.read(size - start)
        except OSError:
            return
        end = chunk.rfind(b"\n") + 1
        self.offsets[path] = start + end
        for raw in chunk[:end].split(b"\n"):
            if b'"usage"' not in raw or b'"assistant"' not in raw:
                continue
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            msg = e.get("message") or {}
            usage = msg.get("usage")
            if e.get("type") != "assistant" or not usage:
                continue
            key = f"{msg.get('id')}:{e.get('requestId')}"  # one reply spans entries
            if key in self.seen:
                continue
            try:
                ts = datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00"))
            except (KeyError, ValueError):
                continue
            if ts.timestamp() < midnight:
                continue
            self.seen.add(key)
            self.total["input"] += usage.get("input_tokens") or 0
            self.total["output"] += usage.get("output_tokens") or 0
            self.total["cache_write"] += usage.get("cache_creation_input_tokens") or 0
            self.total["cache_read"] += usage.get("cache_read_input_tokens") or 0


# ---------- Codex ----------
