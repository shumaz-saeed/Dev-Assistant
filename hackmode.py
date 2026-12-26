"""Hackathon mode: one workspace per hackathon, plus a prompt coach.

hackathons.py keeps the events themselves (shared with the hack-clock mod).
This module keeps what the pet adds on top, per event, in
~/.claude-pet-hackmode.json:

- the project folder you build it in,
- a submission checklist (made from the event's details, editable),
- notes, focus time spent, coaching stats,
- which deadline nudges were already shown,
- which hackathon is "active" (hackathon mode on).

The prompt coach: while hackathon mode is on and coaching is enabled, every
prompt you type into Claude Code inside the linked project folder is read
from the session transcript (cc_watch) and sent, with the hackathon's facts
and time left, to the cheapest model. It answers with a sharper prompt and
a tip or two. This is the one place where your Claude Code prompts leave
the machine, so it is a switch in the hackathon's workspace.
"""

import json
import os
import re
import time
import uuid
from pathlib import Path

import hackathons

DATA_FILE = Path.home() / ".claude-pet-hackmode.json"
COACH_MIN_CHARS = 25  # shorter prompts ("yes", "go on") are not coached
COACH_GAP_SECONDS = 120  # at most one coaching bubble this often
SPRINT_MINUTES = 25
# (hours before the submission deadline, nudge)
MILESTONES = (
    (48, "2 days left. Lock the scope: pick the one feature judges must see working."),
    (24, "24 hours left. Get the core flow working end to end, then plan the demo."),
    (12, "12 hours left. Start the README and record a rough demo now, not later."),
    (6, "6 hours left. Feature freeze. Fix bugs, polish the demo, write the pitch."),
    (2, "2 hours left. Submit a working version now; you can update it later."),
    (0.5, "30 minutes left! Submit now if you haven't."),
)

COACH_PROMPT = """You coach someone at a hackathon who is prompting Claude Code (an AI coding agent working in their repo). Make their prompt get better results, faster.

Hackathon: {name}
Theme / rules: {theme}
Time left to submit: {left}
Project: {project}
Still to do: {todo}

Their prompt:
<prompt>
{prompt}
</prompt>

Reply in exactly this format:
SCORE: <1-10, how well the prompt will work as written>
BETTER:
<the improved prompt, ready to paste. Keep their intent and wording where it is fine. Add what is missing: the exact goal, files or components, constraints, how to verify (run, test), and what to leave alone. Keep it short; no filler.>
TIPS:
- <one hackathon-aware tip, e.g. scope, demo, time, judging>
- <optional second tip>
If the prompt is already good (8+), say so in TIPS and keep BETTER close to the original."""


# ---------- storage ----------
def load() -> dict:
    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(data: dict) -> None:
    tmp = DATA_FILE.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, DATA_FILE)
    except OSError:
        pass


def workspace(data: dict, event: dict) -> dict:
    """The event's workspace, created with a starter checklist on first use."""
    spaces = data.setdefault("events", {})
    ws = spaces.get(event["id"])
    if ws is None:
        ws = spaces[event["id"]] = {
            "project": "", "notes": "", "checklist": default_checklist(event),
            "focus_minutes": 0, "sprints": 0, "coached": 0, "nudged": [],
            "coach": True}
    return ws


def active_id(data: dict) -> str:
    return data.get("active") or ""


# ---------- checklist ----------
def _item(text: str) -> dict:
    return {"id": uuid.uuid4().hex[:8], "text": text, "done": False}


def default_checklist(event: dict) -> list[dict]:
    details = event.get("details") or {}
    items = []
    if not event.get("isRegistered"):
        items.append("Register")
    team = str(details.get("teamSize") or "")
    if team and not re.fullmatch(r"(?i)solo|1|individual", team.strip()):
        items.append(f"Team formed ({team})")
    if details.get("theme"):
        items.append(f"Idea fits the theme: {details['theme']}")
    else:
        items.append("Idea locked (one sentence pitch)")
    items += ["Repo created and pushed", "Core feature works end to end",
              "README: problem, how it works, setup steps",
              "Demo video (2-3 min)", "Pitch deck / slides",
              "Deployed or runnable demo link", "Submission form filled"]
    if details.get("community"):
        items.insert(1, "Joined the community / Discord")
    return [_item(t) for t in items]


