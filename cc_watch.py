"""Watches running Claude Code sessions through their transcripts.

Every Claude Code account keeps one transcript per session at
~/.claude*/projects/<project>/<session>.jsonl. Watcher.poll() reads only the
lines added since the last poll, for transcripts changed in the last few
minutes, and works out per session whether a turn is running. It also
reports notable moments: a turn finished, a test run failed or passed, an
API error (like a usage limit). Message text never leaves this machine and
is not kept; only short command names and error lines are. The one
exception is opt-in: for folders listed in Watcher.prompt_dirs (hackathon
mode's prompt coach), each new prompt you type is passed on as a "prompt"
event.

The pet's own `claude -p` calls (entrypoint "sdk-cli") are skipped.
"""

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

FULL_SCAN_SECONDS = 60  # list every transcript at most this often
RECENT_SECONDS = 15 * 60  # only transcripts written this recently are read
STALL_SECONDS = 10 * 60  # a "running" turn this quiet has died or is stuck
FIRST_READ_BYTES = 256 * 1024  # catching up on an already-open transcript
TEST_CMD = re.compile(
    r"\b(pytest|jest|vitest|mocha|unittest|phpunit|rspec|"
    r"(npm|pnpm|yarn|bun)( run)? test|npx (hardhat|jest|vitest) test|hardhat test|"
    r"cargo test|go test|dotnet test|gradle\w* test|mvn\w* test|ctest)\b")
TEST_FAILED = re.compile(
    r"\b[1-9]\d* (failed|failing|errors?)\b|^(FAILED|FAIL)\b|\bTests?:.*\b[1-9]\d* failed",
    re.MULTILINE)
TEST_PASSED = re.compile(r"\b[1-9]\d* (passed|passing)\b|\bok\b.*\btest", re.IGNORECASE)
INTERRUPTED = "[Request interrupted by user"


def config_dirs() -> list[Path]:
    """Every Claude Code account folder (~/.claude, ~/.claude-<name>, ...)."""
    home = Path.home()
    try:
        return [d for d in home.iterdir()
                if d.name.startswith(".claude") and (d / "projects").is_dir()]
    except OSError:
        return []


def account_of(config_dir: Path) -> str:
    """~/.claude-work gives "work"; plain ~/.claude gives ""."""
    return config_dir.name.removeprefix(".claude").lstrip("-_")


@dataclass
class Session:
    """What the pet knows about one Claude Code session."""

    id: str
    account: str
    project: str = ""
    cwd: str = ""
    running: bool = False
    started: float = 0.0  # when the running turn began
    last_write: float = 0.0  # newest transcript line (time this poll saw it)
    interactive: bool | None = None  # None until an entry says which
    tests: dict[str, str] = field(default_factory=dict)  # tool_use id: command

    @property
    def active(self) -> bool:
        return self.running and time.time() - self.last_write < STALL_SECONDS


@dataclass
class Event:
    """Something worth reacting to. kind: finish, interrupted, tests_failed,
    tests_passed, api_error, tool_error, prompt (detail = the prompt text)."""

    kind: str
    session: Session
    detail: str = ""
    took: float = 0.0


def _text_of(content: object) -> str:
    """Plain text of a tool result's content (a string or text blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _under(cwd: str, folder: str) -> bool:
    if not cwd or not folder:
        return False
    a = str(Path(cwd)).lower().rstrip("\\/")
    b = str(Path(folder)).lower().rstrip("\\/")
    return a == b or a.startswith(b + "\\") or a.startswith(b + "/")


