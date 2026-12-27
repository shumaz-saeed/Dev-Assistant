"""Project launcher: find a project from a loose description and open it.

The pet keeps an index of the projects under the project roots (name,
folder, a one-line summary from the README or package files, key
dependencies, and how to start the dev server).

Finding a project from a request like "open the whatsapp carpool bot":
1. If the request is just a project's name, that project opens directly.
2. Otherwise a tiny local embedding model (model2vec potion-base-2M, 8 MB,
   a lookup table, so almost no CPU) plus word matching shortlists the 10
   closest projects.
3. Haiku reads only that shortlist and picks the best 3, and the user
   chooses one. Haiku sees ~10 lines instead of the whole catalog.
Launching opens VS Code and, inside its integrated terminal, Claude Code
plus one terminal per dev server. A tiny companion extension (vscode-ext/)
does the terminal part: the pet writes a request file, and the VS Code
window with that folder open claims it. Without the extension, the pet falls
back to Windows Terminal tabs.
"""

import difflib
import json
import os
import re
import shutil
import subprocess
import time
import zipfile
from collections.abc import Callable
from pathlib import Path

import osplat
from pet_paths import MODELS_DIR


def _roots() -> list[Path]:
    """Folders scanned for projects. BOBA_PET_PROJECTS (paths separated by
    ";") wins; otherwise the usual places that exist on this PC."""
    custom = os.environ.get("BOBA_PET_PROJECTS", "")
    if custom.strip():
        return [Path(p).expanduser() for p in custom.split(os.pathsep) if p.strip()]
    home = Path.home()
    found = [p for p in (home / "VS Code" / "PROJECTS", home / "Projects",
                         home / "projects", home / "source" / "repos", home / "code",
                         home / "Code", home / "dev", home / "Documents" / "GitHub",
                         home / "GitHub", home / "Desktop" / "codes",
                         home / "src")
             if p.is_dir()]
    return found or [home]


ROOTS = _roots()
INDEX_FILE = Path.home() / ".claude-pet-projects.json"
INDEX_MAX_AGE = 12 * 3600
MAX_DEPTH = 4
EMBED_MODEL = MODELS_DIR / "potion-base-2M"
EMBED_MODEL_ID = "minishlab/potion-base-2M"  # downloaded on first use
SHORTLIST = 10
LEXICAL_WEIGHT = 0.03  # word-match score added to cosine similarity
EXT_DIR = Path(__file__).resolve().parent / "vscode-ext"
VSCODE_REQUEST = Path.home() / ".claude-pet-vscode.json"
CLAUDE_COMMAND = "claude"

MARKERS = {"package.json", "requirements.txt", "pyproject.toml", "setup.py",
           "manage.py", "main.py", "app.py", "index.html", "Cargo.toml", "go.mod",
           "pom.xml", "build.gradle", "Dockerfile", "README.md", "readme.md",
           "hardhat.config.ts", "hardhat.config.js", "CMakeLists.txt", "Makefile"}
MARKER_EXTS = {".sln", ".ipynb", ".csproj", ".cpp", ".java"}
SUBAPPS = ("frontend", "backend", "client", "server", "web", "app", "api",
           "admin", "dashboard", "backend-python", "backend_production")
SKIP = {"node_modules", ".venv", "venv", "env", "__pycache__", ".git", "dist",
        "build", ".next", "target", "site-packages", ".idea", ".vscode", "shots",
        "models", "data", "assets", "public", "static", "images", "img"}
STOPWORDS = {"open", "launch", "start", "run", "load", "resume", "switch", "to",
             "work", "on", "lets", "let", "s", "continue", "with", "go", "jump",
             "into", "fire", "spin", "boot", "up", "the", "my", "a", "an", "that",
             "project", "repo", "codebase", "folder", "please", "can", "you", "for",
             "me", "i", "was", "working", "one", "about", "of", "in", "and", "is",
             "it", "app", "code", "pls", "hey", "where", "made", "built", "we"}

# "open ...", "let's work on ...", "/p ..." -> the part after the verb
LAUNCH_RE = re.compile(
    r"^\s*(?:hey\s+|please\s+|can you\s+|could you\s+|pls\s+)*"
    r"(?:/p\b|/open\b|open(?: up)?|launch|fire up|spin up|boot up|load|resume|"
    r"switch to|let'?s (?:work on|open|start|continue)|work on|continue (?:on|with)|"
    r"jump into|start(?: working on)?)\s+(?P<what>.+)$", re.I)
# a short line that just names a project: "fastverse project"
BARE_RE = re.compile(r"^(?P<what>[\w .'&-]{2,50}?)\s+(?:project|repo|codebase)$", re.I)
NOT_PROJECT = re.compile(
    r"^(?:a |an |the |my )?(?:focus|timer|pomodoro|break|new chat|chat|"
    r"conversation|reminder)\b|https?://|www\.|\.(?:com|org|io|net|pk)\b|"
    r"^(?:the |my )?(?:youtube|gmail|google|chrome|edge|microsoft edge|browser|"
    r"spotify|settings|notepad|calculator|explorer|file explorer|whatsapp|"
    r"word|excel|powerpoint|outlook|teams|discord|telegram|camera|photos|"
    r"task manager|control panel|downloads|desktop|documents)"
    r"(?: browser| app| application| folder)?$", re.I)
# Explicit project requests, used when the pet can operate the PC: then any
# other "open ..." means an app, file or site.
EXPLICIT_PROJECT = re.compile(r"^\s*/(?:p|open)\b|\b(?:project|repo|codebase)\b", re.I)
# words that mark the rest as a project, so "start a focus timer" stays chat
PROJECT_WORDS = re.compile(
    r"\b(project|repo|codebase|app|website|site|bot|backend|frontend|dashboard|"
    r"game|assignment|lab|portal|api|server|landing|extension|agent|automation|"
    r"hackathon|competition|portfolio|tool|script|platform)\b", re.I)

PICK_PROMPT = (
    "You match a request to the user's coding projects. Below are candidate "
    "projects, one per line: id | name | folder | summary | tech. Choose the "
    "3 that best fit what the request means, best first, judging by meaning, "
    "not just shared words (e.g. 'carpool whatsapp bot' fits a project about "
    "ride sharing over WhatsApp). Leave out projects that clearly don't fit. "
    "Reply with JSON only: {\"top\": [<ids, best first, at most 3>]}."
    "\n\nCandidates:\n{catalog}")


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower().replace("_", " ").replace("-", " "))


def compact(text: str) -> str:
    return "".join(words(text))


# ---------- index ----------
def is_project(path: Path, names: set[str]) -> bool:
    if names & MARKERS or any(Path(n).suffix in MARKER_EXTS for n in names):
        return True
    return any(n.lower() in SUBAPPS and (path / n).is_dir() for n in names)


# template READMEs and agent-instruction preambles say nothing about the project
BOILERPLATE = re.compile(
    r"^(react \+ (vite|typescript)|this template|getting started|run and deploy|"
    r"read (this|docs)|@|both claude|this file|follow the user|currently, two "
    r"official plugins|this is a next\.?js project|welcome to)", re.I)
TEMPLATE_README = re.compile(
    r"template\s+provides\s+a\s+minimal\s+setup|bootstrapped\s+with\W+create-|"
    r"NextJS starter in Firebase Studio|contains everything you need to run\s+\w+",
    re.I)


def useful(text: str) -> str:
    """The text, or "" when it is starter boilerplate."""
    return "" if TEMPLATE_README.search(text) or BOILERPLATE.match(text) else text


def readme_summary(path: Path) -> str:
    for name in ("README.md", "readme.md", "README.MD", "Readme.md", "README.txt",
                 "AGENTS.md", "CLAUDE.md", "docs/PROJECT.md", "docs/README.md",
                 "QUICKSTART.md", "IMPLEMENTATION_SUMMARY.md", "Plan.md"):
        f = path / name
        if not f.is_file():
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")[:6000]
        except OSError:
            continue
        if TEMPLATE_README.search(text[:1500]):
            continue  # untouched starter README
        title, body = "", ""
        for line in text.splitlines():
            line = line.strip()
            if (not line or line.startswith(("![", "[![", "<", "```", "|", "---", "==="))
                    or BOILERPLATE.match(line)):
                continue
            if line.startswith("#"):
                heading = line.lstrip("# ").strip()
                if not BOILERPLATE.match(heading) and not re.search(
                        r"instructions|^purpose|^overview|^about", heading, re.I):
                    title = title or heading
                if body:
                    break
                continue
            body += " " + re.sub(r"[*_`>\[\]]|\(http\S*\)", "", line)
            if len(body) > 200:
                break
        out = (title + ": " if title else "") + body.strip()
        if out:
            return out[:220]
    return ""


