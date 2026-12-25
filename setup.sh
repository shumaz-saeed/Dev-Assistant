#!/usr/bin/env bash
# Rebuild the Boba Pet environment from scratch on Linux.
#
#   ./setup.sh              create .venv if needed and install pinned deps
#   ./setup.sh --fresh      delete .venv and recreate it
#   ./setup.sh --setup      also download offline models and add a launcher
#   ./setup.sh --autostart  same as --setup, and start the pet at login
#
# Uses only this project's .venv. Does not install packages globally.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

say() { printf '==> %s\n' "$*"; }

FRESH=0
DO_SETUP=0
DO_AUTOSTART=0
for arg in "$@"; do
    case "$arg" in
        --fresh) FRESH=1 ;;
        --setup) DO_SETUP=1 ;;
        --autostart) DO_SETUP=1; DO_AUTOSTART=1 ;;
        -h|--help)
            sed -n '2,12p' "$0"
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            exit 1
            ;;
    esac
done

if ! command -v python3 >/dev/null; then
    echo "python3 is required." >&2
    exit 1
fi

if ! python3 -c "import tkinter" 2>/dev/null; then
    echo "Tk is missing. On Debian/Ubuntu/Zorin: sudo apt install python3-tk" >&2
fi

if [[ "$FRESH" == "1" && -d .venv ]]; then
    say "Removing existing .venv"
    rm -rf .venv
fi

if [[ ! -x .venv/bin/python ]]; then
    say "Creating .venv"
    python3 -m venv .venv
fi

say "Installing pinned dependencies into .venv"
if [[ -f requirements.lock ]]; then
    .venv/bin/pip install --require-hashes -r requirements.lock
else
    .venv/bin/pip install -r requirements.txt
fi

if ! .venv/bin/python -c "import ctypes.util,sys; sys.exit(0 if ctypes.util.find_library('portaudio') else 1)" 2>/dev/null; then
    echo "PortAudio is missing (needed for the mic). On Debian/Ubuntu/Zorin: sudo apt install libportaudio2" >&2
    echo "Trying a user-space copy of libportaudio2..." >&2
    mkdir -p .venv/lib/portaudio
    tmp="$(mktemp -d)"
    if command -v apt-get >/dev/null && (cd "$tmp" && apt-get download libportaudio2); then
        deb="$(ls "$tmp"/libportaudio2_*.deb | head -1)"
        dpkg-deb -x "$deb" "$tmp/extract"
        cp -a "$tmp"/extract/usr/lib/*/libportaudio.so* .venv/lib/portaudio/ || true
    fi
    rm -rf "$tmp"
fi

if [[ "$DO_SETUP" == "1" ]]; then
    say "Downloading models and adding a launcher"
    if [[ "$DO_AUTOSTART" == "1" ]]; then
        .venv/bin/python launch.py --autostart
    else
        .venv/bin/python launch.py --setup
    fi
fi

say "Done. Start the pet with: .venv/bin/python claude_pet.py"
echo "Paste a Groq or Gemini key from the pet menu: AI provider > Set API key."
