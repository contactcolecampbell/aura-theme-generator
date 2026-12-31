"""Per-user setup and removal: `aura-theme-generator setup | uninstall | doctor`.

A package (a wheel, an AUR package) only puts files on disk. `setup` is what a person runs once
to switch Aura on for their own desktop: it registers the widget and the fade wallpaper plugin
with Plasma, installs the icon, writes a systemd user service that points at this install, starts
it and puts the widget on the panel. `uninstall` undoes each of those and gives the desktop back
the wallpaper and colours it had before. Neither needs root.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence

from aura.paths import APP_DIR_NAME, AuraPaths, get_paths, share_dir

APP_COMMAND = "aura-theme-generator"
APPLET_ID = "io.aura.applet"
WALLPAPER_ID = "io.aura.fade"
ICON_FILE = "aura-symbolic.svg"
SERVICE_NAME = "aura-theme-generator.service"
# The getting-started guide, named in setup's closing lines.
GUIDE_URL = "https://github.com/contactcolecampbell/aura-theme-generator/blob/main/docs/tutorial.md"
# The hand-installed service on machines set up before there was a `setup` command.
LEGACY_SERVICE_NAME = "aurad.service"
COLOR_SCHEME_FILES = ("AuraDynamicA.colors", "AuraDynamicB.colors")

Runner = Callable[[Sequence[str]], tuple[int, str, str]]
Printer = Callable[[str], None]


class SetupError(RuntimeError):
    """A setup step failed; the message says which and why."""


def run_command(argv: Sequence[str], timeout: float = 60.0) -> tuple[int, str, str]:
    """Run a program; (exit code, stdout, stderr). 127 when it is not installed."""
    try:
        proc = subprocess.run(
            list(argv), capture_output=True, text=True, timeout=timeout, check=False
        )
    except FileNotFoundError:
        return 127, "", f"{argv[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, "", f"{argv[0]}: timed out after {timeout:.0f} s"
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


@dataclass(frozen=True)
class Locations:
    """Where the add-ons come from and where a user-level install puts them."""

    applet_src: Path
    wallpaper_src: Path
    icon_src: Path
    applet_dir: Path
    wallpaper_dir: Path
    icon_dest: Path
    unit_dir: Path

    @property
    def unit_file(self) -> Path:
        return self.unit_dir / SERVICE_NAME

    @property
    def legacy_unit_file(self) -> Path:
        return self.unit_dir / LEGACY_SERVICE_NAME


def locations(env: Mapping[str, str] | None = None) -> Locations:
    env = os.environ if env is None else env
    home = Path.home()
    xdg_data = Path(env.get("XDG_DATA_HOME") or (home / ".local" / "share"))
    xdg_config = Path(env.get("XDG_CONFIG_HOME") or (home / ".config"))
    share = share_dir()
    return Locations(
        applet_src=share / "plasma-applet" / APPLET_ID,
        wallpaper_src=share / "plasma-plugin" / WALLPAPER_ID,
        icon_src=share / "assets" / ICON_FILE,
        applet_dir=xdg_data / "plasma" / "plasmoids" / APPLET_ID,
        wallpaper_dir=xdg_data / "plasma" / "wallpapers" / WALLPAPER_ID,
        icon_dest=xdg_data / "icons" / "hicolor" / "scalable" / "apps" / ICON_FILE,
        unit_dir=xdg_config / "systemd" / "user",
    )


# --------------------------------------------------------------------------------------------
# doctor
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Check:
    level: str  # "ok", "warn" (Aura runs, something is reduced) or "fail" (setup stops)
    name: str
    detail: str


Which = Callable[[str], "str | None"]


def qdbus_name(which: Which | None = None) -> str | None:
    which = which or shutil.which
    for name in ("qdbus6", "qdbus-qt6", "qdbus"):
        if which(name):
            return name
    return None


# Where distributions keep Qt 6's QML modules (Arch, Fedora/openSUSE, Debian/Ubuntu multiarch).
QML_DIR_PATTERNS = ("usr/lib/qt6/qml", "usr/lib64/qt6/qml", "usr/lib/*/qt6/qml")


def qml_module_installed(module: str, root: Path = Path("/")) -> bool | None:
    """True/False when Qt's QML folder was found, None when it was not (nothing to say)."""
    qml_dirs = [d for pattern in QML_DIR_PATTERNS for d in root.glob(pattern) if d.is_dir()]
    if not qml_dirs:
        return None
    return any((d / module / "qmldir").exists() for d in qml_dirs)


def plasma_version(run: Runner = run_command) -> tuple[int, ...] | None:
    """(6, 8, 4) from `plasmashell --version`, None when it could not be read.

    plasmashell is a graphical program: without a display (an SSH login) it only answers when
    told to run offscreen, so that is tried second.
    """
    for argv in (
        ["plasmashell", "--version"],
        ["env", "QT_QPA_PLATFORM=offscreen", "plasmashell", "--version"],
    ):
        rc, out, _ = run(argv)
        if rc != 0:
            continue
        for word in out.split():
            parts = word.split(".")
            if parts[0].isdigit():
                return tuple(int(p) for p in parts if p.isdigit())
    return None


def doctor_checks(
    *,
    run: Runner = run_command,
    env: Mapping[str, str] | None = None,
    which: Which | None = None,
    is_root: bool | None = None,
    loc: Locations | None = None,
    root: Path = Path("/"),
) -> list[Check]:
    """Everything `setup` relies on, checked without changing anything."""
    which = which or shutil.which
    env = os.environ if env is None else env
    loc = loc or locations(env)
    checks: list[Check] = []

    if (os.geteuid() == 0) if is_root is None else is_root:
        checks.append(
            Check("fail", "User", "Run this as your own user, not as root or with sudo.")
        )

    version = plasma_version(run) if which("plasmashell") else None
    if not which("plasmashell"):
        checks.append(
            Check("fail", "KDE Plasma", "plasmashell was not found. Aura needs KDE Plasma 6.")
        )
    elif version is None:
        checks.append(
            Check("warn", "KDE Plasma", "found, but its version could not be read. Aura needs Plasma 6.")
        )
    elif version[0] < 6:
        found = ".".join(str(n) for n in version)
        checks.append(Check("fail", "KDE Plasma", f"Plasma {found} found; Aura needs Plasma 6."))
    else:
        checks.append(Check("ok", "KDE Plasma", ".".join(str(n) for n in version)))

    runtime_dir = env.get("XDG_RUNTIME_DIR") or ""
    has_bus = bool(env.get("DBUS_SESSION_BUS_ADDRESS")) or (
        bool(runtime_dir) and (Path(runtime_dir) / "bus").exists()
    )
    if not has_bus:
        checks.append(
            Check(
                "fail",
                "Desktop session",
                "No desktop session found. Run this in a terminal inside your Plasma session "
                "(not over SSH).",
            )
        )
    else:
        session = (env.get("XDG_SESSION_TYPE") or "").lower()
        if session not in ("wayland", "x11") and runtime_dir:
            # An SSH login says "tty"; the desktop it is setting up may still be Wayland.
            if any(Path(runtime_dir).glob("wayland-*")):
                session = "wayland"
        if session == "wayland":
            checks.append(Check("ok", "Desktop session", "Wayland"))
        else:
            checks.append(
                Check(
                    "warn",
                    "Desktop session",
                    f"{session or 'unknown'} session. Aura is built and tested on Wayland; "
                    "the wallpaper fade and idle checks may not work here.",
                )
            )

    for tool, package_hint in (
        ("kpackagetool6", "kpackage"),
        ("plasma-apply-colorscheme", "plasma-workspace"),
        ("kreadconfig6", "kconfig"),
        ("systemctl", "systemd"),
    ):
        if which(tool):
            checks.append(Check("ok", tool, "found"))
        else:
            checks.append(
                Check("fail", tool, f"not found (usually in the {package_hint} package).")
            )

    # The widget talks to the daemon over a WebSocket; without the module it does not load.
    if qml_module_installed("QtWebSockets", root) is False:
        checks.append(
            Check(
                "fail",
                "Qt WebSockets",
                "the QML module is missing; the widget cannot load without it. Install "
                "qt6-websockets (Arch), qt6-qtwebsockets (Fedora) or "
                "qml6-module-qtwebsockets (Debian, Ubuntu).",
            )
        )

    if qdbus_name(which):
        checks.append(Check("ok", "qdbus", qdbus_name(which) or ""))
    else:
        checks.append(
            Check(
                "warn",
                "qdbus",
                "not found (qt6-tools). Aura cannot tell when a fullscreen video is playing.",
            )
        )
    if which("kscreen-doctor"):
        checks.append(Check("ok", "kscreen-doctor", "found"))
    else:
        checks.append(
            Check(
                "warn",
                "kscreen-doctor",
                "not found (kscreen). Wallpapers are sized for 2560x1440 instead of your screen.",
            )
        )
    if which("pw-record"):
        checks.append(Check("ok", "pw-record", "found"))
    else:
        checks.append(
            Check("warn", "pw-record", "not found (pipewire-audio). Music reactivity stays off.")
        )

    for module, label in (
        ("aiohttp", "aiohttp"),
        ("dbus_fast", "dbus-fast"),
        ("PIL", "Pillow"),
        ("numpy", "numpy"),
    ):
        if importlib.util.find_spec(module) is None:
            checks.append(Check("fail", f"Python: {label}", "not installed."))
    if importlib.util.find_spec("secretstorage") is None:
        checks.append(
            Check(
                "warn",
                "Python: SecretStorage",
                "not installed. API keys cannot be saved in the wallet; "
                "set AURA_<PROVIDER>_API_KEY instead.",
            )
        )

    missing = [
        str(p)
        for p in (
            loc.applet_src / "metadata.json",
            loc.wallpaper_src / "metadata.json",
            loc.icon_src,
        )
        if not p.exists()
    ]
    if missing:
        checks.append(
            Check("fail", "Aura files", "missing from this install: " + ", ".join(missing))
        )
    return checks


def print_checks(checks: Sequence[Check], out: Printer = print, *, problems_only: bool = False) -> None:
    marks = {"ok": "  ok  ", "warn": " note ", "fail": " FAIL "}
    for check in checks:
        if problems_only and check.level == "ok":
            continue
        out(f"[{marks[check.level]}] {check.name}: {check.detail}")


def doctor(out: Printer = print) -> int:
    from aura import local_ai

    checks = doctor_checks()
    # Drawing wallpapers on this computer is optional, so these two rows only inform.
    checks += [Check("ok", name, detail) for name, detail in local_ai.doctor_lines(local_ai.read_config(), APP_COMMAND)]
    print_checks(checks, out)
    failed = [c for c in checks if c.level == "fail"]
    if failed:
        out(f"\n{len(failed)} problem(s) to fix before `{APP_COMMAND} setup` can run.")
        return 1
    out("\nReady. Nothing here stops Aura from running.")
    return 0


# --------------------------------------------------------------------------------------------
# setup
# --------------------------------------------------------------------------------------------


def _system_copy_exists(kind_dir: str, package_id: str, env: Mapping[str, str]) -> bool:
    """True when a distribution package already provides this add-on for every user."""
    system_dirs = env.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    return any(
        (Path(d) / "plasma" / kind_dir / package_id / "metadata.json").exists()
        for d in system_dirs.split(":")
        if d
    )


def install_kpackage(
    kind: str, src: Path, user_dir: Path, run: Runner, env: Mapping[str, str]
) -> str:
    """Install or update one Plasma add-on for this user. Returns what was done."""
    kind_dir = "plasmoids" if kind == "Plasma/Applet" else "wallpapers"
    user_copy = (user_dir / "metadata.json").exists()
    if not user_copy and _system_copy_exists(kind_dir, user_dir.name, env):
        return "provided by the system package"
    action = "-u" if user_copy else "-i"
    rc, out, err = run(["kpackagetool6", "-t", kind, action, str(src)])
    if rc != 0:
        raise SetupError(f"kpackagetool6 could not install {user_dir.name}: {err or out}")
    return "updated" if user_copy else "installed"


def _unit_quote(value: str) -> str:
    return f'"{value}"' if any(ch.isspace() for ch in value) else value


def service_command(which: Which | None = None) -> tuple[str, list[str]]:
    """(ExecStart line, Environment lines) that start the daemon from this install.

    The user's systemd does not have `~/.local/bin` on its PATH, so the unit names the program
    by its full path.
    """
    exe = (which or shutil.which)(APP_COMMAND)
    if not exe:
        argv0 = Path(sys.argv[0])
        if argv0.name == APP_COMMAND and argv0.is_absolute() and argv0.exists():
            exe = str(argv0)
    if exe:
        return f"{_unit_quote(exe)} daemon", []
    # A source checkout run as `python -m aura.cli`.
    source_root = Path(__file__).resolve().parent.parent
    return (
        f"{_unit_quote(sys.executable)} -m aura.cli daemon",
        [f"Environment={_unit_quote('PYTHONPATH=' + str(source_root))}"],
    )


def service_unit_text(exec_start: str, environment: Sequence[str] = ()) -> str:
    env_lines = "".join(f"{line}\n" for line in environment)
    return (
        "[Unit]\n"
        "Description=Aura Theme Generator: sun-tracking wallpapers and matching desktop colours\n"
        "After=plasma-workspace.target plasma-knighttimed.service graphical-session.target\n"
        "PartOf=graphical-session.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"{env_lines}"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\n"
        "RestartSec=3\n"
        "Nice=10\n"
        "\n"
        "[Install]\n"
        "WantedBy=graphical-session.target\n"
    )


PANEL_ADD_SCRIPT = f"""
var found = false;
var ps = panels();
for (var i = 0; i < ps.length; i++) {{
    var ws = ps[i].widgets();
    for (var j = 0; j < ws.length; j++) {{
        if (ws[j].type === '{APPLET_ID}') {{ found = true; }}
    }}
}}
if (found) {{
    print('present');
}} else if (ps.length === 0) {{
    print('nopanel');
}} else {{
    ps[0].addWidget('{APPLET_ID}');
    print('added');
}}
"""

PANEL_REMOVE_SCRIPT = f"""
var removed = 0;
var cs = panels().concat(desktops());
for (var i = 0; i < cs.length; i++) {{
    var ws = cs[i].widgets();
    for (var j = 0; j < ws.length; j++) {{
        if (ws[j].type === '{APPLET_ID}') {{ ws[j].remove(); removed++; }}
    }}
}}
print(removed);
"""


def plasma_script(script: str) -> str:
    """Run a Plasma desktop script; the text it printed (last line)."""
    from aura.plasma import _plasmashell_eval

    result = asyncio.run(_plasmashell_eval(script))
    lines = [line for line in result.strip().splitlines() if line.strip()]
    return lines[-1].strip() if lines else ""


def setup(
    *,
    add_to_panel: bool = True,
    start: bool = True,
    run: Runner = run_command,
    out: Printer = print,
    env: Mapping[str, str] | None = None,
    script: Callable[[str], str] = plasma_script,
    which: Which | None = None,
) -> int:
    """Switch Aura on for this user. Safe to run again: it updates what is already there."""
    env = os.environ if env is None else env
    loc = locations(env)
    checks = doctor_checks(run=run, env=env, loc=loc, which=which)
    if any(c.level == "fail" for c in checks):
        print_checks(checks, out, problems_only=True)
        out("\nNothing was changed. Fix the problems marked FAIL and run setup again.")
        return 1
    print_checks(checks, out, problems_only=True)

    try:
        done = install_kpackage("Plasma/Applet", loc.applet_src, loc.applet_dir, run, env)
        out(f"Widget (Aura Wallpaper): {done}")
        updated_widget = done == "updated"
        done = install_kpackage("Plasma/Wallpaper", loc.wallpaper_src, loc.wallpaper_dir, run, env)
        out(f"Wallpaper fade plugin: {done}")

        loc.icon_dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(loc.icon_src, loc.icon_dest)
        out("Icon: installed")

        if loc.legacy_unit_file.exists():
            out(
                f"Service: an earlier Aura service ({LEGACY_SERVICE_NAME}) is already set up "
                "here and was left as it is."
            )
        else:
            exec_start, environment = service_command(which)
            loc.unit_dir.mkdir(parents=True, exist_ok=True)
            loc.unit_file.write_text(service_unit_text(exec_start, environment), encoding="utf-8")
            run(["systemctl", "--user", "daemon-reload"])
            if start:
                # restart, not start: a second run of setup is also how an upgrade takes effect
                rc, _, err = run(["systemctl", "--user", "enable", SERVICE_NAME])
                if rc == 0:
                    rc, _, err = run(["systemctl", "--user", "restart", SERVICE_NAME])
                if rc != 0:
                    raise SetupError(f"systemd could not start {SERVICE_NAME}: {err}")
                out(f"Service: {SERVICE_NAME} enabled and started")
            else:
                out(f"Service: {SERVICE_NAME} written (not started)")
    except (SetupError, OSError) as exc:
        out(f"\nSetup stopped: {exc}")
        return 1

    manual_panel = "right-click the panel, choose Add Widgets… and pick Aura Wallpaper"
    on_panel = False
    if add_to_panel:
        try:
            result = script(PANEL_ADD_SCRIPT)
        except Exception as exc:  # Plasma not reachable; the widget can still be added by hand
            result = f"error: {exc}"
        on_panel = result in ("added", "present")
        if result == "added":
            out("Panel: the Aura Wallpaper widget was added to your panel")
        elif result == "present":
            out("Panel: the widget is already on your panel")
        else:
            out(f"Panel: could not add the widget automatically; {manual_panel}.")
    else:
        out(f"Panel: not changed. To add the widget, {manual_panel}.")

    if updated_widget:
        out("The widget was updated: log out and back in to load its new version.")
    out("")
    out("Aura is set up. The first wallpaper arrives within a minute or two.")
    if on_panel:
        out("  Open it:    click the Aura icon on your panel")
    out(f"  Guide:      {GUIDE_URL}")
    out(f"  Status:     {APP_COMMAND} status")
    out("  API keys:   optional; right-click the widget → Configure → API Keys")
    out(f"  Local AI:   optional; draw wallpapers on your own graphics card: {APP_COMMAND} local-ai install")
    out(f"  Remove:     {APP_COMMAND} uninstall")
    return 0


def _save_key(provider: str, key: str) -> bool:
    from aura.secrets import SecretStore

    return SecretStore().set_key(provider, key)


def set_first_theme(theme: str, out: Printer = print, *, wait_s: float = 25.0) -> bool:
    """Ask the freshly started daemon for a theme; it needs a few seconds to come up."""
    import time

    from aura import cli

    deadline = time.monotonic() + wait_s
    while True:
        try:
            result = asyncio.run(cli._call_daemon("set_theme", theme))
        except Exception:  # not up yet: try again until the deadline
            result = None
        if result is not None:
            if not isinstance(result, dict) or result.get("ok", True):
                out(f"Theme: {theme}")
                return True
            out(f"Theme: not set ({result.get('error') or 'the service refused it'}).")
            return False
        if time.monotonic() >= deadline:
            out(f"Theme: could not be set yet. Run `{APP_COMMAND} theme \"{theme}\"` in a moment.")
            return False
        time.sleep(1.5)


def guided_setup(
    *,
    ask: bool = False,
    assume_yes: bool = False,
    ai: str | None = None,
    provider: str | None = None,
    theme: str | None = None,
    model: str | None = None,
    add_to_panel: bool = True,
    start: bool = True,
    out: Printer = print,
    interactive: bool | None = None,
    prompter: object | None = None,
    setup_fn: Callable[..., int] | None = None,
    save_key: Callable[[str, str], bool] = _save_key,
    pull: Callable[[str], bool] | None = None,
    set_theme: Callable[[str, Printer], bool] = set_first_theme,
    ollama: object | None = None,
    precheck: Callable[[], list[Check]] | None = None,
) -> int:
    """`setup` as a person meets it: ask the first-time questions, then install.

    Questions are asked on the first setup (no settings file yet) or with `--ask`, and only
    in a terminal. A later run, which is also how an update is applied, keeps every choice.
    """
    from aura import setup_questions as questions
    from aura.config import load_config, save_config

    setup_fn = setup_fn or setup
    paths = get_paths()
    first_time = not paths.config_file.exists()
    chosen_on_command_line = ai is not None or provider is not None

    if not (first_time or ask or chosen_on_command_line):
        if theme:
            out("Keeping your settings. (The theme is only set on first setup or with --ask.)")
        return setup_fn(add_to_panel=add_to_panel, start=start, out=out)

    # Don't ask five questions and then discover Plasma is missing.
    if any(c.level == "fail" for c in (precheck or doctor_checks)()):
        return setup_fn(add_to_panel=add_to_panel, start=start, out=out)

    if interactive is None:
        interactive = sys.stdin.isatty() or os.environ.get("AURA_SETUP_INTERACTIVE") == "1"
    config = load_config(paths.config_file)
    state = ollama or questions.ollama_state(config.ollama_url)
    model = (model or "").strip() or questions.DEFAULT_OLLAMA_MODEL

    if interactive and not assume_yes and not chosen_on_command_line:
        out("Aura Theme Generator setup")
        out("Three short questions; press Enter to take the answer in [brackets].")
        answers = questions.ask(
            prompter or questions.Prompter(out=out),
            state,
            questions.ollama_install_hint(),
            first_time=first_time,
            ai_wallpapers_now=config.ai_wallpapers_enabled,
            model=model,
        )
        if theme:
            answers.theme = theme
    else:
        answers = questions.unattended(ai, provider, theme, state, model)
        if answers.ai == "local" and not state.has(answers.ollama_model):
            out(
                f"Local model chosen, but {answers.ollama_model} is not downloaded. "
                f"Run `ollama pull {answers.ollama_model}`."
            )
    if not add_to_panel:
        answers.add_to_panel = False

    save_config(questions.apply_to_config(answers, config), paths.config_file)
    questions.apply_extras(
        answers, out, save_key=save_key, pull=pull or questions.pull_model
    )

    code = setup_fn(add_to_panel=answers.add_to_panel, start=start, out=out)
    if code == 0 and start and answers.theme:
        set_theme(answers.theme, out)
    return code


# --------------------------------------------------------------------------------------------
# uninstall
# --------------------------------------------------------------------------------------------


def _restore_desktop(paths: AuraPaths) -> dict[str, object]:
    from aura.config import load_config
    from aura.plasma import restore_original_desktop

    vault = None
    try:
        configured = str(load_config(paths.config_file).obsidian_vault_path or "").strip()
        if configured:
            vault = Path(os.path.expanduser(configured))
    except Exception:
        vault = None
    return asyncio.run(restore_original_desktop(paths, obsidian_vault_dir=vault))


def uninstall(
    *,
    purge: bool = False,
    run: Runner = run_command,
    out: Printer = print,
    env: Mapping[str, str] | None = None,
    script: Callable[[str], str] = plasma_script,
    restore: Callable[[AuraPaths], dict[str, object]] = _restore_desktop,
    paths: AuraPaths | None = None,
) -> int:
    """Undo `setup` and give the desktop back its own wallpaper and colours."""
    env = os.environ if env is None else env
    loc = locations(env)
    paths = paths or get_paths()

    if loc.legacy_unit_file.exists():
        out(
            f"This desktop runs an earlier, hand-installed Aura ({LEGACY_SERVICE_NAME}), "
            "which this command did not set up, so nothing was changed. To remove it:"
        )
        out("  aura restore")
        out(f"  systemctl --user disable --now {LEGACY_SERVICE_NAME}")
        out(f"  kpackagetool6 -t Plasma/Applet -r {APPLET_ID}")
        out(f"  kpackagetool6 -t Plasma/Wallpaper -r {WALLPAPER_ID}")
        return 1

    # The service goes first, or it would put its wallpaper back after the restore.
    if loc.unit_file.exists():
        run(["systemctl", "--user", "disable", "--now", SERVICE_NAME])
        out("Service: stopped and disabled")

    if paths.original_snapshot_path.exists():
        try:
            result = restore(paths)
            scheme = result.get("color_scheme") or result.get("note") or "restored"
            out(f"Desktop: wallpaper and colours restored ({scheme})")
            # A later install records the desktop as it is then, not as it was before this one.
            paths.original_snapshot_path.unlink(missing_ok=True)
        except Exception as exc:
            out(f"Desktop: could not restore the original wallpaper and colours: {exc}")
    else:
        out("Desktop: Aura had not changed the wallpaper or colours")

    try:
        removed = script(PANEL_REMOVE_SCRIPT)
        if removed.isdigit() and int(removed) > 0:
            out("Panel: widget removed")
    except Exception:
        out("Panel: could not reach Plasma; remove the Aura Wallpaper widget by hand if it is still there")

    for kind, user_dir, label in (
        ("Plasma/Applet", loc.applet_dir, "Widget"),
        ("Plasma/Wallpaper", loc.wallpaper_dir, "Wallpaper fade plugin"),
    ):
        if (user_dir / "metadata.json").exists():
            rc, stdout, err = run(["kpackagetool6", "-t", kind, "-r", user_dir.name])
            out(f"{label}: removed" if rc == 0 else f"{label}: could not be removed: {err or stdout}")

    for path in (
        loc.icon_dest,
        loc.unit_file,
        *(paths.color_schemes_dir / name for name in COLOR_SCHEME_FILES),
    ):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            out(f"Could not delete {path}: {exc}")
    run(["systemctl", "--user", "daemon-reload"])

    own_dirs = [paths.config_dir, paths.data_dir, paths.cache_dir]
    if purge:
        if any(d.name != APP_DIR_NAME for d in own_dirs):
            out("Data: kept. These folders are not named aura-theme-generator, so delete them yourself:")
            for d in own_dirs:
                out(f"  {d}")
        else:
            _delete_saved_keys(out)
            for d in own_dirs:
                shutil.rmtree(d, ignore_errors=True)
            out("Data: settings, saved wallpapers, history and cache deleted")
    else:
        out("Data: kept (settings, saved wallpapers, history). To delete it too, run:")
        out(f"  {APP_COMMAND} uninstall --purge")
        for d in own_dirs:
            if d.exists():
                out(f"  {d}")
    out("")
    out("Aura is switched off for this user. The program itself is still installed; remove it")
    out("the way you installed it (uv tool uninstall, pipx uninstall or your package manager).")
    return 0


def _delete_saved_keys(out: Printer) -> None:
    """Remove Aura's API keys from the wallet (best effort: a locked wallet keeps them)."""
    try:
        from aura.secrets import SecretStore

        count = SecretStore().delete_all_keys()
        if count:
            out(f"Keys: {count} removed from the wallet")
    except Exception as exc:
        out(f"Keys: could not be removed from the wallet: {exc}")


def describe(out: Printer = print) -> None:
    """What `setup` would touch, for `--dry-run`."""
    loc = locations()
    paths = get_paths()
    exec_start, _ = service_command()
    out(json.dumps(
        {
            "widget": str(loc.applet_dir),
            "wallpaper_plugin": str(loc.wallpaper_dir),
            "icon": str(loc.icon_dest),
            "service_file": str(loc.unit_file),
            "service_runs": exec_start,
            "settings": str(paths.config_dir),
            "data": str(paths.data_dir),
            "cache": str(paths.cache_dir),
        },
        indent=2,
    ))
