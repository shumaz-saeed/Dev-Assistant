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


def gemini_headers(key: str) -> dict:
    return {"x-goog-api-key": key}


def check_key(provider: str, key: str) -> tuple[bool, str]:
    """Validate a key with a free model-list call. Returns (ok, detail).

    For Gemini, `detail` on success is the best Flash model the key can use.
    """
    if provider == "groq":
        req = _request(f"{GROQ_URL}/models", {"Authorization": f"Bearer {key}"})
    else:
        req = _request(f"{GEMINI_URL}/models?pageSize=200", gemini_headers(key))
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return False, _http_error(exc)
    except (OSError, ValueError) as exc:
        return False, f"Could not reach the API: {exc}"
    if provider == "groq":
        ids = {m.get("id") for m in data.get("data", [])}
        if not ids & set(GROQ_MODELS):
            return False, "This key can't use gpt-oss models."
        return True, ""
    model = pick_gemini_model(data.get("models", []))
    return (True, model) if model else (False, "No Gemini Flash model on this key.")


def pick_gemini_model(models: list[dict]) -> str:
    """Newest stable Flash or Flash-Lite chat model (falls back to previews).

    Free Gemini keys often have a better quota on Flash-Lite, so that name
    is allowed. Image, TTS, audio, live and embed models stay skipped.
    """
    best: tuple = ()
    for m in models:
        name = m.get("name", "").removeprefix("models/")
        if ("generateContent" not in m.get("supportedGenerationMethods", [])
                or "flash" not in name or re.search(
                    r"image|tts|audio|live|embed|thinking|exp|8b", name)):
            continue
        ver = [int(x) for x in re.findall(r"\d+", name.split("flash")[0])]
        stable = "preview" not in name and not re.search(r"-\d{2}-\d{2}|-\d{3}$", name)
        lite = "lite" in name
        rank = (stable, lite, ver, name.endswith("-flash-lite") or name.endswith("-flash"))
        if not best or rank > best[0]:
            best = (rank, name)
    return best[1] if best else ""


# ---------- status ----------
def which(exe: str) -> str | None:
    return shutil.which(exe)


def find_agy() -> str | None:
    """Antigravity CLI path (winget link, or the PowerShell installer's folder)."""
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    for path in (shutil.which("agy"), local / "Microsoft" / "WinGet" / "Links" / "agy.exe",
                 local / "agy" / "bin" / "agy.exe"):
        if path and Path(path).exists():
            return str(path)
    return None


def pick_agy_model(models: list[str], effort: str) -> str:
    """Newest Gemini Flash model at the effort's thinking level ("" = CLI default)."""
    level = AGY_LEVEL.get(effort, "low")
    flash = [m for m in models if re.fullmatch(rf"gemini-[\d.]+-flash-{level}", m)]
    ver = lambda m: [int(x) for x in re.findall(r"\d+", m.split("-flash")[0])]  # noqa: E731
    return max(flash, key=ver) if flash else ""


def status(provider: str) -> dict:
    """{"installed", "linked", "who"} for a non-Claude provider."""
    if provider in KEY_NAMES:
        key = get_key(provider)
        return {"installed": True, "linked": bool(key),
                "who": f"key {mask(key)}" if key else ""}
    if provider == "codex":
        exe = which("codex")
        if not exe:
            return {"installed": False, "linked": False, "who": ""}
        try:
            out = subprocess.run([exe, "login", "status"], capture_output=True,
                                 text=True, timeout=30, **osplat.popen_kwargs())
            text = (out.stdout + out.stderr).strip()
        except (OSError, subprocess.TimeoutExpired):
            return {"installed": True, "linked": False, "who": ""}
        ok = out.returncode == 0 and "logged in" in text.lower()
        who = text.replace("Logged in using ", "").strip() if ok else ""
        return {"installed": True, "linked": ok, "who": who}
    if provider == "antigravity":
        exe = find_agy()
        if not exe:
            return {"installed": False, "linked": False, "who": ""}
        try:  # listing models needs a signed-in account
            out = subprocess.run([exe, "models"], capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=60,
                                 stdin=subprocess.DEVNULL, **osplat.popen_kwargs())
        except (OSError, subprocess.TimeoutExpired):
            return {"installed": True, "linked": False, "who": ""}
        models = [ln.split("\t")[0] for ln in out.stdout.splitlines() if "\t" in ln]
        return {"installed": True, "linked": out.returncode == 0 and bool(models),
                "who": "Google account", "models": models}
    return {"installed": False, "linked": False, "who": ""}


def open_terminal(command: str) -> None:
    osplat.open_terminal(command)


def install(provider: str) -> None:
    open_terminal(INSTALL[provider])


def login(provider: str) -> None:
    """Open the provider's own sign-in in a terminal."""
    if provider == "codex":
        open_terminal("codex login")
    elif provider == "antigravity":
        exe = find_agy() or "agy"
        open_terminal(f"Write-Host 'Sign in with Google in the browser, then type /quit.'; "
                      f"& '{exe}'")


def logout(provider: str) -> None:
    if provider == "codex" and which("codex"):
        subprocess.run([which("codex"), "logout"], capture_output=True,
                       timeout=30, **osplat.popen_kwargs())


# ---------- local chat history ----------
def new_session(provider: str) -> str:
    return f"{provider}:{uuid.uuid4()}"


def session_provider(session: str | None) -> str:
    """Which provider a pet session id belongs to (plain UUIDs are Claude)."""
    if session and ":" in session:
        return session.split(":", 1)[0]
    return "claude"


def _chat_file(session: str) -> Path:
    return CHATS_DIR / (re.sub(r"[^\w-]", "_", session) + ".json")


