# Boba Pet

An always-on-top pixel-art desktop pet for Windows and Linux that talks to **Claude Code**
(and Codex, Antigravity, Gemini or Groq). Click it, type or say "Hey Boba", and
the answer pops up in a speech bubble. It watches your Claude Code sessions,
reacts when they finish or fail, and keeps you on track with tasks, focus
timers and a hackathon mode.

## Install (one line)

Open **PowerShell** and run:

```powershell
irm https://raw.githubusercontent.com/AbdulRahmanAzam/boba-pet/main/install.ps1 | iex
```

That's it. The installer:

1. installs [uv](https://docs.astral.sh/uv/) if you don't have it,
2. installs Boba Pet with its own private Python 3.12 (your Python is untouched),
3. downloads the offline voice and search models (about 200 MB, one time),
4. adds **Boba Pet** to the Start menu and starts the pet.

No admin rights, no git clone. To also start the pet with Windows, run
`$env:BOBA_PET_AUTOSTART="1"` before the line above, or later run
`boba-pet-setup --autostart`.

### Already have Python 3.11+?

Install it in its own environment, not into the Python you use for other
projects:

```powershell
pipx install boba-pet        # or: uv tool install boba-pet
boba-pet
```

or, with [uv](https://docs.astral.sh/uv/), just `uvx boba-pet`. The first
start downloads the voice models in the background; run `boba-pet-setup`
once to get them right away and add a Start menu shortcut.

> **Seeing `pip's dependency resolver does not currently take into account all
> the packages that are installed`?** That means `pip install boba-pet` went
> into a Python shared with other projects (for example one with
> `transformers` or `streamlit-authenticator`). Boba itself installed fine, but
> it pulled a newer `huggingface-hub` that an older `transformers` doesn't
> accept. To fix it, remove Boba from that Python and put the old version back
> (`pip uninstall boba-pet` then `pip install "huggingface-hub<1.0"`), then
> install Boba with `pipx` or `uv tool` as above. Warnings about packages Boba doesn't use (such as
> `cryptography`) were already there before Boba was installed.
### Updates

Boba updates itself. Once you've linked an AI, it checks for a new release and asks **Update now** or **Later** (Later asks again the next day). Update now restarts the pet on the new version in a few seconds. You can also check any time: right-click > **Check for updates**.

On v1.0.0 (before self-updates existed)? Update once by hand: `pip install -U boba-pet`, or run the install line again.

### Uninstall

```powershell
boba-pet-setup --uninstall-shortcuts; uv tool uninstall boba-pet   # remove
```

Your settings and models stay in `%USERPROFILE%\.boba-pet` and
`%USERPROFILE%\.claude-pet*.json`; delete them to remove everything.

## Linux (Zorin / GNOME, Wayland or X11)

From a clone:

```bash
git clone https://github.com/AbdulRahmanAzam/boba-pet
cd boba-pet
./setup.sh
.venv/bin/python claude_pet.py
```

`setup.sh` creates `.venv`, installs the pinned packages, and can add a
`.desktop` launcher. Then:

```bash
.venv/bin/python launch.py --setup      # models + app menu entry
.venv/bin/python launch.py --autostart  # also start Boba when you log in
```

You need Python 3.11+ with Tk (`python3-tk`), PortAudio (`libportaudio2`) for
the mic, and `spd-say` for speech. On Debian/Ubuntu/Zorin:

```bash
sudo apt install python3-tk python3-venv libportaudio2 speech-dispatcher
```

If `sudo` is not available, `setup.sh` tries to unpack `libportaudio2` into
`.venv/lib/portaudio` so the mic can still work.

Paste a free Groq or Gemini key from the pet menu **AI provider** > **Set API
key…**, or sign in to Claude Code (`claude`). Keys are saved only in the pet's
`.env` file.

On Wayland, global hotkeys, typing/clicking, and the keystroke counter may be
unavailable; the pet still starts, chats, and uses in-app shortcuts
(Ctrl+Alt+Space and the menu). Screenshots use the desktop portal.

## Requirements

