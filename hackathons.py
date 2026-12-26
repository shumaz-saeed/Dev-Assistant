"""Hackathons for the desktop pet, shared with the hack-clock Claude Code mod.

Both read and write %USERPROFILE%\\.hackclock\\hackathons.json, so an event
added, marked or removed here shows on the strip above the Claude Code prompt
within a few seconds, and the other way round. Countdowns and progress are
worked out locally. Adding a link runs the mod's own `/hack add <url>` in a
headless Claude Code, which makes the single Claude Haiku 5.5 extraction call
and saves the result; a link already saved is reused without a model call.
"""

import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import osplat

DATA_FILE = Path.home() / ".hackclock" / "hackathons.json"
URGENT_SECONDS = 6 * 3600
ADD_TIMEOUT_SECONDS = 180
# The add runs in a bare Claude Code: only the hack-clock mod, no other plugins.
ADD_SETTINGS = json.dumps({"enabledPlugins": {
    "design@synced": False,
    "cowork-plugin-management@synced": False,
    "caveman@caveman": False,
    "savvy-flow@azam-local": False,
    "hack-clock@azam-local": True,
}})


def _instant(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _read() -> list[dict]:
    """The saved list; raises when the file is unreadable or mid-write."""
    events = json.loads(DATA_FILE.read_text(encoding="utf-8")).get("events")
    if not isinstance(events, list):
        raise ValueError("hackathons.json has no events list")
    return events


def load() -> list[dict]:
    try:
        return _read()
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        time.sleep(0.05)  # the mod may be mid-write; one retry
        try:
            return _read()
        except (OSError, ValueError):
            return []


def _edit(change) -> None:
    """Apply change to the latest list; never writes over a file it could not read."""
    try:
        events = _read()
    except FileNotFoundError:
        events = []
    except (OSError, ValueError):
        time.sleep(0.05)
        events = _read()
    save(change(events))


def save(events: list[dict]) -> None:
    """Write the list the way the mod does, through a temp file so a reader never sees half."""
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"version": 1, "events": events}, indent=2,
                              ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, DATA_FILE)


def update(event_id: str, **change: object) -> None:
    """Change one event in the file's latest list (the mod may have written it)."""
    _edit(lambda events: [{**e, **change} if e.get("id") == event_id else e
                          for e in events])


def remove(event_id: str) -> None:
    _edit(lambda events: [e for e in events if e.get("id") != event_id])


def mtime() -> float:
    try:
        return DATA_FILE.stat().st_mtime
    except OSError:
        return 0.0


def phase(event: dict, now: float) -> tuple[str, float | None]:
    """Where an event stands: (kind, deadline), the same rules as the mod.

    Kinds: register, starts, submit, submitted, missing, closed.
    """
    if event.get("isSubmitted"):
        return "submitted", None
    reg = _instant(event.get("registrationDeadline"))
    start = _instant(event.get("start"))
    sub = _instant(event.get("submissionDeadline"))
    if not event.get("isRegistered"):
        if reg is not None and now < reg:
            return "register", reg
        if reg is None and (start is None or now < start):
            return "missing", None
        if reg is not None:
            return "closed", None
    if start is not None and now < start:
        return "starts", start
    if sub is None:
        return "missing", None
    if now < sub:
        return "submit", sub
    return "closed", None


RANK = {"register": 0, "submit": 0, "starts": 1, "missing": 2, "submitted": 3, "closed": 4}


