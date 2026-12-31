# Instructions for AI assistants

This file is for an AI assistant (Claude Code, Codex, Gemini CLI and the like) that someone has
asked to install, set up or change Aura Theme Generator on their computer. People should read
[docs/tutorial.md](docs/tutorial.md) instead.

Aura changes the KDE Plasma wallpaper through the day and tints the desktop colours to match.
It installs into the person's home folder: a program (`aura-theme-generator`), a background
service (a systemd user unit), a panel widget and a wallpaper plugin. Nothing needs root.

## What you must not do

- **No root for Aura.** Never run `install.sh` or `aura-theme-generator` as root or with
  `sudo`. If a system package is missing (`uv`, `pipx`, Ollama), tell the person the command
  and get their go-ahead before it runs.
- **No remote scripts piped into a shell** (`curl … | sh`), for Aura or for anything it can
  use. Install from the distribution's packages.
- **No API keys through you.** Never ask for a key in the conversation, and never put one in
  a file or on a command line. The person adds keys themselves (see API keys below).
- **Leave personal data alone.** Do not read the KDE wallet or stored keys. Do not move,
  rename or delete the person's pictures, saved wallpapers or settings. Do not uninstall
  with `--purge` unless they ask for it.
- **No large downloads without a yes.** That means the Ollama model (6.6 GB) and
  `aura-theme-generator local-ai install` (about 8 GB).
- **Do not edit Plasma's own settings files by hand.** `setup` and `uninstall` add and
  remove the widget, and `uninstall` gives back the wallpaper and colours the person had.

## Before you install

1. **Check the computer.** Aura needs KDE Plasma 6, Python 3.12 or newer, `git`, and `uv` or
   `pipx`. If both `uv` and `pipx` are missing, one of these installs one (Arch:
   `sudo pacman -S uv`, Fedora: `sudo dnf install uv`, Debian/Ubuntu: `sudo apt install pipx`).
2. **Run in the person's own desktop session.** Setup talks to the running Plasma desktop and
   to `systemctl --user`, and downloads Python libraries. It does not work over plain SSH, in
   a container, or in a sandbox without network and session D-Bus access.
3. **Ask the person these three questions.** In a terminal the installer asks them itself.
   Run by an assistant there is usually no terminal, and setup then asks nothing and takes the
   defaults. So ask first, and pass the answers as flags.
   - **AI features:** none (photos only, the default), a cloud model with their own API key
     (Anthropic, Google Gemini or OpenAI), or a local model through Ollama (a 6.6 GB download).
   - **First theme:** a few words for what the wallpapers should show, such as "misty forests".
   - **Panel:** add the Aura widget to their panel? The default is yes.

## Install

```bash
git clone https://github.com/contactcolecampbell/aura-theme-generator.git
cd aura-theme-generator
./install.sh --ai none --theme "misty forests"
```

Everything after `./install.sh` is passed to `aura-theme-generator setup`:

| Answer | Flag |
|---|---|
| No AI | `--ai none` |
| Cloud model | `--ai cloud --provider gemini` (or `anthropic`, `openai`) |
| Local model | `--ai local` (add `--model NAME` for another Ollama model) |
| First theme | `--theme "a few words"` |
| No panel widget | `--no-panel` |

Always pass `--ai`, so the result does not depend on whether you have a terminal.
`aura-theme-generator setup --dry-run` shows what would be installed and where, and changes
nothing.

**API keys.** Keys are kept in the person's KDE wallet. Install with `--ai cloud`, then have
the person add the key themselves: right-click the widget, choose Configure Aura Wallpaper,
then API Keys. Or they run `aura-theme-generator keys set gemini` in their own terminal, which
asks for the key without showing it. Chat stays off until the key is there; photos and colours
work meanwhile.

**Local model.** `--ai local` neither installs Ollama nor downloads a model. If Ollama is
missing, it comes from the distribution's packages (Arch: `sudo pacman -S ollama`, then
`sudo systemctl enable --now ollama`). If the model is missing, ask before running
`ollama pull qwen3.5:9b`.

**Wallpapers drawn on the graphics card** are a separate, optional setup
(`aura-theme-generator local-ai install`). README.md describes it.

## Check that it worked

```bash
aura-theme-generator doctor      # what the computer has, and anything missing
aura-theme-generator status      # theme, wallpaper, time of day
journalctl --user -u aura-theme-generator -n 30 --no-pager
```

`doctor` should end with "Ready." Lines marked `note` are optional extras, not faults. The
first wallpaper arrives within a minute or two. Then tell the person to click the Aura icon on
their panel, and point them to [docs/tutorial.md](docs/tutorial.md).

## Common problems

| What you see | What to do |
|---|---|
| `aura-theme-generator: command not found` | `uv` and `pipx` install into `~/.local/bin`. Use the full path, or run `uv tool update-shell` and open a new shell. |
| "uv or pipx is needed to install the program" | Install one of them (see Before you install) and run `./install.sh` again. |
| "KDE Plasma 6 was not found" | Aura only works on KDE Plasma 6. Stop here and tell the person. |
| `doctor` shows a line marked `FAIL`, or setup says "Nothing was changed" | Fix what the line names and run setup again. A failure about the desktop session means you are not inside the person's Plasma session. |
| No new wallpaper after a few minutes | Check `status` and the journal. Aura holds wallpaper changes while the screen is locked. |
| "No matching wallpapers found" | The theme's words found too few photos: try simpler words. The free photo sources also limit requests per hour; free keys for Unsplash, Pexels or Pixabay add more sources. |
| The widget is not on the panel | The person right-clicks the panel, chooses Add Widgets… and picks Aura Wallpaper. |
| After an update the widget looks unchanged | Plasma loads a new widget at the next login. |
| Chat says it needs an AI model | Expected until a key or a local model is added. Everything else works without one. |

## Changing things afterwards

- **Commands:** `theme "tokyo streets"`, `steer "more fog"`, `mode auto|light|dark`,
  `tint off|subtle|balanced`, `pause 30`, `resume`, `next`, `keys list`. Run
  `aura-theme-generator --help` for the rest.
- **Settings dialog:** how often the wallpaper changes, folders of the person's own pictures
  and which apps are recoloured are in the widget's Configure dialog.
- **Settings file:** `~/.config/aura-theme-generator/config.toml`. The running service keeps
  its own copy and writes it back, so stop the service before editing the file and start it
  after: `systemctl --user stop aura-theme-generator`, edit, then `start`.
- **Asking the first-time questions again:** `aura-theme-generator setup --ask`, in a terminal.

## Update and remove

```bash
git pull && ./install.sh         # update; settings, themes and saved wallpapers are kept
./install.sh --uninstall         # switch off, restore the wallpaper and colours, remove the program
```

`./install.sh --uninstall --purge` also deletes the person's settings, saved wallpapers and
stored keys. Use it only when they ask for that.

## Working on the code

- Python package in `aura/`, the widget in `plasma-applet/`, the wallpaper plugin in
  `plasma-plugin/`, tests in `tests/`.
- Run the tests with `python3 -m unittest discover -s tests -t .`; they need no network and
  do not touch the desktop.
- After changing the widget or plugin, `./install.sh` installs the new copy. Plasma loads it
  at the next login.
