"""AI providers the pet can run on, besides Claude Code.

The pet never pays for anything itself. Each provider uses the person's own
account or key:

- "claude"     Claude Code CLI (Claude plan or Console credits). Handled in
               claude_pet.py / account.py; listed here for menus and status.
- "codex"      OpenAI Codex CLI, signed in with ChatGPT (plan credits) or an
               OpenAI API key. Runs `codex exec --json`.
- "antigravity" Google's Antigravity CLI (`agy`), signed in with the Google
               account / AI plan Antigravity uses. Runs `agy -p --output-format
               stream-json`. (Gemini CLI stopped serving personal Google
               accounts on 18 June 2026; agy replaces it.)
- "groq"       Groq API key, gpt-oss-120b or gpt-oss-20b.
- "gemini"     Gemini API key (Google AI Studio).

API keys live in the pet's `.env` file (GROQ_API_KEY, GEMINI_API_KEY),
never in code. Chats for providers without their own sessions (Groq, Gemini
API) are kept as short local histories in ~/.claude-pet-chats.
"""

import base64
import json
import mimetypes
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path

import usage

from pet_paths import APP_DIR, ENV_FILE  # noqa: E402
import osplat  # noqa: E402
CHATS_DIR = Path.home() / ".claude-pet-chats"
TIMEOUT_SECONDS = 300
HISTORY_TURNS = 12  # user+assistant pairs kept for local chats
FILE_CHARS = 20_000  # text read from each attached file for API providers

PROVIDERS = {
    "claude": "Claude Code",
    "codex": "Codex (ChatGPT)",
    "antigravity": "Antigravity (Google account)",
    "groq": "Groq API key",
    "gemini": "Gemini API key",
}
SHORT = {"claude": "Claude", "codex": "Codex", "antigravity": "Gemini",
         "groq": "Groq", "gemini": "Gemini"}
KEY_NAMES = {"groq": "GROQ_API_KEY", "gemini": "GEMINI_API_KEY"}
KEY_PAGES = {"groq": "https://console.groq.com/keys",
             "gemini": "https://aistudio.google.com/apikey"}
GROQ_MODELS = ("openai/gpt-oss-120b", "openai/gpt-oss-20b")
GROQ_URL = "https://api.groq.com/openai/v1"
CITATION = re.compile(r"\s*【[^】]*】")  # gpt-oss browser_search source marks
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta"
INSTALL = {"codex": "npm install -g @openai/codex",
           "antigravity": "winget install --id Google.AntigravityCLI -e"}
# Antigravity model per pet effort: newest Flash at that thinking level.
AGY_LEVEL = {"low": "low", "medium": "medium", "high": "high",
             "xhigh": "high", "max": "high"}
# Pet effort levels mapped onto what each provider accepts.
CODEX_EFFORT = {"low": "low", "medium": "medium", "high": "high",
                "xhigh": "xhigh", "max": "xhigh"}
GROQ_EFFORT = {"low": "low", "medium": "medium", "high": "high",
               "xhigh": "high", "max": "high"}

OnText = Callable[[str], None]
OnTool = Callable[[str], None]


# ---------- keys (.env) ----------
def read_env() -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def get_key(provider: str) -> str:
    name = KEY_NAMES[provider]
    return read_env().get(name) or os.environ.get(name, "")


def set_key(provider: str, value: str) -> None:
    """Save (or with "" remove) a provider's key in the pet's .env file."""
    name = KEY_NAMES[provider]
    try:
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    lines = [ln for ln in lines if not ln.strip().startswith(name + "=")]
    if value:
        lines.append(f"{name}={value}")
    ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def mask(key: str) -> str:
    return f"…{key[-4:]}" if len(key) > 8 else "set"


# ---------- HTTP ----------
def _request(url: str, headers: dict, body: dict | None = None,
             timeout: int = 30) -> urllib.request.Request:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    for k, v in {"Content-Type": "application/json",
                 "User-Agent": "claude-pet", **headers}.items():
        req.add_header(k, v)
    return req


def _http_error(exc: urllib.error.HTTPError) -> str:
    try:
        detail = json.loads(exc.read().decode("utf-8", "replace"))
        err = detail.get("error", detail)
        msg = err.get("message") if isinstance(err, dict) else str(err)
    except (ValueError, OSError):
        msg = exc.reason
    return f"HTTP {exc.code}: {msg}"


def _sse(resp) -> "iter[dict]":
    """Yield JSON payloads from a server-sent-events response."""
    for raw in resp:
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            return
        try:
            yield json.loads(payload)
        except ValueError:
            continue


