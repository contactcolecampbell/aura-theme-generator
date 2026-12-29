"""CLI client (`aura-theme-generator`) talking to `io.aura.Daemon` over session D-Bus.

`setup`, `uninstall`, `doctor` and `daemon` run on their own; every other command asks the
running daemon.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from dbus_fast.aio import MessageBus

from aura.paths import session_bus_address

DBUS_NAME = "io.aura.Daemon"
DBUS_PATH = "/io/aura/Daemon"
DBUS_IFACE = "io.aura.Daemon"


async def _call_daemon(method_name: str, *args: Any) -> Any:
    bus = await MessageBus(bus_address=session_bus_address()).connect()
    try:
        intro = await bus.introspect(DBUS_NAME, DBUS_PATH)
        obj = bus.get_proxy_object(DBUS_NAME, DBUS_PATH, intro)
        iface = obj.get_interface(DBUS_IFACE)
        fn = getattr(iface, f"call_{method_name}")
        raw = await fn(*args)
        if isinstance(raw, str):
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return raw
        return raw
    finally:
        bus.disconnect()


def _overnight_line(night: dict[str, Any]) -> str:
    """One line about the overnight batch, from its status or the config."""
    mode = str(night.get("mode") or ("off" if int(night.get("count") or 0) <= 0 else "fixed"))
    if mode == "off":
        return "Overnight: off"
    hours = f"{int(night.get('start_hour', 1)):02d}:00-{int(night.get('end_hour', 6)):02d}:00"
    if mode == "auto":
        pred = night.get("prediction")
        if isinstance(pred, dict):
            target = int(pred.get("target", night.get("count") or 0))
            to_draw = int(pred.get("to_draw", 0))
            queued = int(pred.get("already_queued", 0))
            days = int(pred.get("history_days", 0))
            cycles = float(pred.get("predicted_daily_cycles", 0.0))
            basis = (
                "no full day yet, using default"
                if days == 0
                else f"~{cycles:.0f} cycled/day over {days}d"
            )
            line = (
                f"Overnight: auto — target {target} ({basis}; "
                f"{queued} queued, {to_draw} to draw tonight), {hours}, "
                "while the computer is locked, plugged in and idle"
            )
        else:
            line = (
                f"Overnight: auto (predicts from daily cycling history), {hours}, "
                "while the computer is locked, plugged in and idle"
            )
    else:
        count = int(night.get("count") or 0)
        line = (
            f"Overnight: up to {count} full-size wallpaper{'s' if count != 1 else ''} a night, "
            f"{hours}, while the computer is locked, plugged in and idle"
        )
    if "drawn_last_window" in night:
        line += f" (last run: {night['drawn_last_window']} drawn, {night.get('waiting', 0)} not shown yet)"
    if night.get("running_now"):
        line += " [drawing now]"
    return line


# `aura sync <target> on|off` -> config flag.
SYNC_TARGETS = {
    "brave": "sync_brave",
    "t3": "sync_t3",
    "obsidian": "sync_obsidian",
    "alacritty": "sync_alacritty",
    "konsole": "sync_konsole",
    "gtk4": "sync_gtk4_accent",
}


def _synced_apps_line(state: dict[str, Any]) -> str:
    """Names of the apps Aura currently themes (from the state payload)."""
    apps: list[str] = []
    if state.get("sync_gtk4_accent"):
        apps.append("GTK4")
    if state.get("sync_konsole"):
        apps.append("Konsole")
    if state.get("sync_alacritty"):
        apps.append("Alacritty")
    if state.get("sync_brave"):
        apps.append(f"Brave ({state.get('brave_theme_seed', 'surface')})")
    if state.get("sync_t3"):
        apps.append("T3")
    if state.get("sync_obsidian"):
        apps.append("Obsidian")
    return ", ".join(apps) if apps else "none"


def _to_snake(name: str) -> str:
    out = []
    for idx, ch in enumerate(name):
        if ch.isupper() and idx > 0:
            out.append("_")
        out.append(ch.lower())
    return "".join(out)


def _fmt_time(ts: float) -> str:
    if not ts:
        return "n/a"
    return datetime.fromtimestamp(ts).astimezone().strftime("%H:%M")


def _music_summary_line(music: dict[str, Any]) -> str:
    """Compact one-line description of live music tracking state."""
    if not music or not music.get("enabled", True):
        return "disabled"
    status = str(music.get("status") or "idle")
    status_label = {
        "listening": "Listening",
        "settling": "Settling",
        "paused_grace": "Paused grace",
        "ignored": "Ignored",
        "non_music": "Filtered (non-music)",
        "idle": "Idle",
        "disabled": "Disabled",
    }.get(status, status)
    track = music.get("track") or {}
    mood = music.get("mood") or {}
    title = str(track.get("title") or "").strip()
    artist = str(track.get("artist") or "").strip()
    player = str(music.get("player_name") or "").strip()
    mood_label = str(mood.get("label") or "").strip()
    parts: list[str] = [status_label]
    if title:
        track_str = f"{title} - {artist}" if artist else title
        parts.append(track_str)
    elif player:
        parts.append(player)
    if mood_label:
        parts.append(f"[{mood_label}]")
    if title and player:
        parts.append(f"({player})")
    return ": ".join([parts[0], " ".join(parts[1:])]) if len(parts) > 1 else parts[0]


def _print_music_status(music: dict[str, Any]) -> None:
    """Print detailed live music tracker state."""
    print(f"Music:       {_music_summary_line(music)}")
    track = music.get("track") or {}
    if track.get("title"):
        album = str(track.get("album") or "").strip()
        kind = str(track.get("content_kind") or "unknown")
        conf = float(track.get("confidence") or 0.0)
        extra = f" | album={album}" if album else ""
        print(f"Track:       {track.get('title')} - {track.get('artist') or '-'}{extra} [{kind}, conf={conf:.2f}]")
    playlist = music.get("playlist_context") or {}
    if playlist.get("name"):
        print(f"Context:     {playlist.get('type') or 'playlist'}: {playlist.get('name')}")
    mood = music.get("mood") or {}
    if mood.get("label"):
        hue_val = mood.get("hue_bias_deg")
        hue_part = f", hue={float(hue_val):+.0f}deg" if hue_val is not None else ""
        print(
            f"Mood:        {mood.get('label')} "
            f"(energy={float(mood.get('energy') or 0):.2f}, "
            f"valence={float(mood.get('valence') or 0):.2f}, "
            f"warmth={float(mood.get('warmth') or 0):.2f}{hue_part})"
        )
    dsp = music.get("dsp") or {}
    dsp_str = (
        f"active (rms={float(dsp.get('rms_energy') or 0):.2f}, brightness={float(dsp.get('brightness') or 0):.2f})"
        if dsp.get("active")
        else "inactive"
    )
    spotify_str = (
        "connected"
        if music.get("spotify_connected")
        else ("configured" if music.get("spotify_client_id_set") else "not configured")
    )
    print(
        f"Settings:    sensitivity={music.get('sensitivity', 'smooth')} | "
        f"DSP={dsp_str} | Spotify={spotify_str}"
    )
    ignored = music.get("ignored_sources") or []
    if ignored:
        summary = ", ".join(f"#{row.get('id')} {row.get('label') or row.get('match_value')}" for row in ignored)
        print(f"Ignored:     {summary}")


def _print_status(state: dict[str, Any]) -> None:
    theme = state.get("active_theme") or {}
    wp = state.get("current_wallpaper")
    solar = state.get("solar") or {}
    paused = state.get("paused", False)

    print(f"Theme:     {theme.get('name')} ({theme.get('kind')}) [{theme.get('slug')}]")
    steers = theme.get("steering_notes") or []
    if steers:
        print(f"Steer:     {' | '.join(str(s) for s in steers)}")
    music = state.get("music") or {}
    theme_music = theme.get("music") or {}
    music_status = str(music.get("status") or "idle")
    if (
        music.get("active")
        or music_status in ("settling", "listening", "paused_grace")
        or theme.get("kind") == "music"
        or theme_music.get("react_to_music")
    ):
        print(f"Music:     {_music_summary_line(music)}")
    print(
        f"Solar:     {solar.get('phase')} | {'Dark' if solar.get('is_dark') else 'Light'} "
        f"(mode={solar.get('mode')}, {solar.get('next_transition_label')})"
    )
    print(
        f"Tint:      {state.get('tint_strength')} | Next fade: {_fmt_time(float(state.get('next_rotation_at') or 0))}"
        f" | Status: {'Paused' if paused else 'Active'}"
    )
    print(f"Drift:     {state.get('theme_drift_mode', 'fast')} | Synced: {_synced_apps_line(state)}")
    llm_st = state.get("llm") or {}
    ai_on = state.get("ai_wallpapers_enabled")
    if ai_on is None:
        ai_on = llm_st.get("ai_wallpapers_enabled")
    print(f"AI Images: {'On' if ai_on else 'Off'} ({llm_st.get('ai_wallpaper_model') or 'gemini-3.1-flash-image'})")
    print(f"Favorites: {state.get('favorites_count', 0)}")
    if wp:
        pal = wp.get("palette") or {}
        print(
            f"Wallpaper: #{wp.get('id')} \"{wp.get('title')}\" by {wp.get('author')} "
            f"[{wp.get('source')}, {wp.get('width')}x{wp.get('height')}] "
            f"(upvotes={wp.get('upvotes')}, accent={pal.get('accent_hex', '-')})"
        )
        print(f"File:      {wp.get('path') or '(pending)'}")
    else:
        print("Wallpaper: (none yet)")
    if state.get("last_error"):
        print(f"Notice:    {state['last_error']}")


PROGRAM_NAME = "aura-theme-generator"
# Commands that do not talk to the daemon.
LOCAL_COMMANDS = ("setup", "uninstall", "doctor", "daemon", "local-ai")


def _program_name() -> str:
    """The name this was started as: `aura` on older installs, else `aura-theme-generator`."""
    name = Path(sys.argv[0]).name if sys.argv and sys.argv[0] else ""
    return name if name in ("aura", PROGRAM_NAME) else PROGRAM_NAME


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=_program_name(), description="Control Aura wallpaper & theme daemon"
    )
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    sub = p.add_subparsers(dest="cmd", required=True)

    setup_p = sub.add_parser(
        "setup", help="Switch Aura on for your desktop: widget, wallpaper plugin and service"
    )
    setup_p.add_argument(
        "--no-panel", action="store_true", help="Do not add the widget to the panel"
    )
    setup_p.add_argument(
        "--no-start", action="store_true", help="Write the service but do not start it"
    )
    setup_p.add_argument(
        "--dry-run", action="store_true", help="Only show what would be installed and where"
    )
    setup_p.add_argument(
        "--ask", action="store_true",
        help="Ask the first-time questions again (AI, theme, panel)",
    )
    setup_p.add_argument(
        "--yes", "-y", action="store_true", help="Ask nothing; take the defaults"
    )
    setup_p.add_argument(
        "--ai", choices=("none", "cloud", "local"),
        help="AI features without being asked: none, cloud (your API key) or local (Ollama)",
    )
    setup_p.add_argument(
        "--provider", choices=("anthropic", "gemini", "openai"),
        help="Cloud service to use with --ai cloud (add the key afterwards with `keys set`)",
    )
    setup_p.add_argument("--theme", help="First theme, e.g. \"misty forests\"")
    setup_p.add_argument(
        "--model", help="Ollama model to use for a local model instead of the recommended one"
    )
    uninstall_p = sub.add_parser(
        "uninstall", help="Switch Aura off and restore your original wallpaper and colours"
    )
    uninstall_p.add_argument(
        "--purge", action="store_true",
        help="Also delete settings, saved wallpapers, history, cache and stored API keys",
    )
    sub.add_parser("doctor", help="Check that this computer has what Aura needs")
    local_p = sub.add_parser(
        "local-ai",
        help="Draw wallpapers on this computer's graphics card: status, install, devices, use",
        description=(
            "local-ai [status] shows the graphics cards, the drawing program and the models; "
            "local-ai install downloads a ready-made drawing program for this computer's card "
            "(AMD, Intel or NVIDIA) and a model, after asking; local-ai devices lists what the "
            "program can draw on; local-ai use DEVICE picks one of them (or `auto`)."
        ),
    )
    local_p.add_argument("action", nargs="?", default="status", choices=["status", "install", "devices", "use"])
    local_p.add_argument("value", nargs="?", help="Device name for `use` (from `local-ai devices`), or auto")
    local_p.add_argument(
        "--backend", choices=["auto", "vulkan", "rocm", "cuda", "cpu"], default="auto",
        help="Which build to install: vulkan (AMD, Intel, NVIDIA; the default for any card), "
        "rocm (AMD with ROCm), cuda (NVIDIA, 1.1 GB) or cpu (no graphics card, slow)",
    )
    local_p.add_argument(
        "--model", action="append", choices=["z-image-turbo", "krea2-turbo", "ernie-image-turbo"],
        help="Model to download (default z-image-turbo, 7.9 GB); may be given more than once",
    )
    local_p.add_argument("--program-only", action="store_true", help="Only the drawing program")
    local_p.add_argument("--models-only", action="store_true", help="Only the model files")
    local_p.add_argument("--reinstall", action="store_true", help="Replace a drawing program that is already there")
    local_p.add_argument("--yes", "-y", action="store_true", help="Download without asking")
    sub.add_parser("daemon", help="Run the Aura daemon (the service does this for you)")

    sub.add_parser("status", help="Show active theme, wallpaper, and solar phase")
    sub.add_parser("next", help="Smoothly crossfade to the next wallpaper")

    up_p = sub.add_parser("up", help="Thumbs up current wallpaper (optional reason)")
    up_p.add_argument("reason", nargs="*", help="Why you like this wallpaper")

    down_p = sub.add_parser("down", help="Thumbs down & permanently ban current wallpaper")
    down_p.add_argument("reason", nargs="*", help="Why you dislike this wallpaper")

    th_p = sub.add_parser("theme", help="Switch to favorites, discover, or a new/existing prompt")
    th_p.add_argument("prompt", nargs="+", help="Theme name or prompt (e.g. 'skiing', 'favorites', 'discover')")

    st_p = sub.add_parser("steer", help="Refine suggestions while keeping the current theme")
    st_p.add_argument("--clear", action="store_true", help="Clear active steering notes on current theme")
    st_p.add_argument("instruction", nargs="*", help="Steering prompt (e.g. 'more snow peaks, no people')")

    sub.add_parser("themes", help="List saved themes")

    del_p = sub.add_parser("delete-theme", help="Delete a custom theme")
    del_p.add_argument("slug")

    mode_p = sub.add_parser("mode", help="Set solar dark/light mode")
    mode_p.add_argument("mode", choices=["auto", "light", "dark"])

    tint_p = sub.add_parser("tint", help="Set subtle palette tint strength")
    tint_p.add_argument("strength", choices=["off", "subtle", "balanced"])

    drift_p = sub.add_parser(
        "drift",
        help="Set colour drift: off, fast (~20s per wallpaper) or continuous (slow, toward the next wallpaper)",
    )
    drift_p.add_argument("mode", choices=["off", "fast", "continuous"])

    sync_p = sub.add_parser("sync", help="Turn per-app theme syncing on or off")
    sync_p.add_argument("target", choices=list(SYNC_TARGETS))
    sync_p.add_argument("state", choices=["on", "off"])
    sync_p.add_argument(
        "--seed",
        choices=["surface", "accent"],
        help="Colour Brave's theme follows (brave only): window surface or accent",
    )

    pause_p = sub.add_parser("pause", help="Pause rotation (minutes, or omit to pause indefinitely)")
    pause_p.add_argument("minutes", nargs="?", type=int, default=-1)

    sub.add_parser("resume", help="Resume automatic rotation")
    sub.add_parser("favorites", help="List favorited wallpapers")
    sub.add_parser("history", help="Show recent wallpaper history")

    keys_p = sub.add_parser("keys", help="Manage optional provider/LLM API keys in KWallet")
    keys_p.add_argument("action", choices=["list", "set", "delete"])
    keys_p.add_argument("provider", nargs="?", default="", help="Provider name (unsplash, pexels, pixabay, wallhaven, gemini, anthropic, openai)")

    chat_p = sub.add_parser("chat", help="Talk with Aura's AI wallpaper curator")
    chat_p.add_argument("--clear", action="store_true", help="Clear current theme chat history")
    chat_p.add_argument("message", nargs="*", help="Message for the curator (omit to view history)")

    ai_p = sub.add_parser(
        "ai",
        help="AI wallpapers: status, on/off, imaginative touches, or the local model",
        description=(
            "aura ai [status|on|off]; aura ai imagination never|sometimes|often; "
            "aura ai model z-image-turbo|krea2-turbo|ernie-image-turbo|auto "
            "(auto alternates the heavier models and learns from your votes which one to use); "
            "aura ai ratio 0-100 (the most AI-generated wallpapers shown, as a percentage of all; "
            "photos make up the rest); "
            "aura ai overnight [auto|N|off|now] [START-END] (full-size wallpapers drawn while the computer "
            "is locked, plugged in and idle; e.g. 'aura ai overnight auto 1-6', or 'aura ai overnight now')"
        ),
    )
    ai_p.add_argument(
        "action",
        choices=["status", "on", "off", "imagination", "model", "ratio", "overnight", "reflect"],
        nargs="?",
        default="status",
    )
    ai_p.add_argument(
        "value",
        nargs="?",
        help=(
            "Level for imagination, model key for model, percentage 0-100 for ratio, "
            "auto/count/off/now for overnight, "
            "or theme slug for reflect"
        ),
    )
    ai_p.add_argument("hours", nargs="?", help="Overnight hours as START-END in local time, e.g. 1-6")

    music_p = sub.add_parser(
        "music",
        help="Live music tracking, saved music themes, ignore rules, and Spotify seeding",
    )
    music_sub = music_p.add_subparsers(dest="music_cmd")
    music_sub.add_parser("status", help="Show live music tracking status")

    music_save = music_sub.add_parser("save", help="Save the active music vibe as a named Aura theme")
    music_save.add_argument("name", nargs="*", help="Theme name (optional; defaults to current music context)")
    music_save.add_argument("--linked", action="store_true", help="Keep following live music when activated")

    music_sub.add_parser("ignore", help="Ignore the currently playing music source")

    music_unignore = music_sub.add_parser("unignore", help="Remove a music ignore rule by ID")
    music_unignore.add_argument("id", type=int, help="Ignore rule ID")

    music_react = music_sub.add_parser("react", help="Toggle live music reactivity on the active custom theme")
    music_react.add_argument("state", choices=["on", "off"], help="Turn music reactivity on or off")

    music_sens = music_sub.add_parser("sensitivity", help="Set live music shift sensitivity")
    music_sens.add_argument("level", choices=["calm", "smooth", "reactive"], help="Sensitivity profile")

    music_seed = music_sub.add_parser("seed", help="Seed a new theme from a Spotify URL or 'current'")
    music_seed.add_argument("url", help="Spotify playlist/album/track URL or 'current'")
    music_seed.add_argument("name", nargs="*", help="Theme name (optional)")
    music_seed.add_argument("--linked", action="store_true", help="Keep following live music when activated")

    sub.add_parser("restore", help="Restore original desktop wallpaper and color scheme")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.cmd in LOCAL_COMMANDS:
        if args.cmd == "daemon":
            from aura.daemon import main as daemon_main

            return daemon_main()
        from aura import install

        if args.cmd == "doctor":
            return install.doctor()
        if args.cmd == "local-ai":
            from aura import local_ai

            return local_ai.command(args, _program_name())
        if args.cmd == "uninstall":
            return install.uninstall(purge=args.purge)
        if args.dry_run:
            install.describe()
            return 0
        if args.provider and not args.ai:
            args.ai = "cloud"
        return install.guided_setup(
            ask=args.ask,
            assume_yes=args.yes,
            ai=args.ai,
            provider=args.provider,
            theme=args.theme,
            model=args.model,
            add_to_panel=not args.no_panel,
            start=not args.no_start,
        )

    async def _run() -> int:
        if args.cmd == "status":
            res = await _call_daemon("get_state")
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                _print_status(res)
            return 0

        if args.cmd == "next":
            res = await _call_daemon("next_wallpaper", True)
        elif args.cmd == "up":
            res = await _call_daemon("vote", 1, " ".join(args.reason).strip())
        elif args.cmd == "down":
            res = await _call_daemon("vote", -1, " ".join(args.reason).strip())
        elif args.cmd == "theme":
            res = await _call_daemon("set_theme", " ".join(args.prompt).strip())
        elif args.cmd == "steer":
            if args.clear:
                res = await _call_daemon("clear_steer", " ".join(args.instruction).strip())
            else:
                text = " ".join(args.instruction).strip()
                if not text:
                    print("Provide steering text or use --clear", file=sys.stderr)
                    return 2
                res = await _call_daemon("steer_theme", text)
        elif args.cmd == "themes":
            res = await _call_daemon("list_themes")
            if not args.json:
                for t in res.get("themes") or []:
                    mark = "*" if t.get("is_active") else " "
                    print(f" {mark} [{t['kind']:9s}] {t['slug']:22s} — {t['prompt']}")
                return 0
        elif args.cmd == "delete-theme":
            res = await _call_daemon("delete_theme", args.slug)
        elif args.cmd == "mode":
            res = await _call_daemon("set_solar_mode", args.mode)
        elif args.cmd == "tint":
            res = await _call_daemon("set_tint_strength", args.strength)
        elif args.cmd == "drift":
            res = await _call_daemon("set_drift_mode", args.mode)
        elif args.cmd == "sync":
            if args.seed and args.target != "brave":
                print("--seed only applies to the brave target", file=sys.stderr)
                return 2
            sync_patch: dict[str, Any] = {SYNC_TARGETS[args.target]: args.state == "on"}
            if args.seed:
                sync_patch["brave_theme_seed"] = args.seed
            res = await _call_daemon("update_config", json.dumps(sync_patch))
        elif args.cmd == "pause":
            res = await _call_daemon("set_paused", int(args.minutes))
        elif args.cmd == "resume":
            res = await _call_daemon("set_paused", 0)
        elif args.cmd == "favorites":
            res = await _call_daemon("get_favorites")
            if not args.json:
                for f in res.get("favorites") or []:
                    print(f"★ {f['upvotes']} | #{f['id']} {f['title']} ({f['source']}) -> {f.get('favorite_path') or f.get('local_path')}")
                return 0
        elif args.cmd == "history":
            res = await _call_daemon("get_history", 25)
            if not args.json:
                for h in res.get("history") or []:
                    replay = " [replay]" if h.get("was_replay") else ""
                    print(f"#{h['seq']} [{_fmt_time(h['shown_at'])}] ({h['solar_phase']}) {h.get('theme_slug')}: {h.get('title')}{replay}")
                return 0
        elif args.cmd == "keys":
            if args.action == "list":
                res = await _call_daemon("get_provider_status")
                if not args.json:
                    for p in res.get("providers") or []:
                        req = "key required" if p["requires_key"] else "keyless"
                        has = "key stored" if p["has_key"] else "no key"
                        active = "ACTIVE" if p["active"] else "inactive"
                        print(f" {p['name']:12s} | {active:8s} | {req:12s} | {has}")
                    llm = res.get("llm") or {}
                    if llm:
                        print(f"\nAI Curator: active={llm.get('active_provider')} ({llm.get('model')}) configured={llm.get('configured_provider')}")
                        for lp, ok in (llm.get("llm_keys") or {}).items():
                            print(f" {lp:12s} | {'LLM' :8s} | {'optional' :12s} | {'key stored' if ok else 'no key'}")
                    return 0
            elif args.action == "set":
                if not args.provider:
                    print("Specify provider name (unsplash, pexels, pixabay, wallhaven)", file=sys.stderr)
                    return 2
                secret = getpass.getpass(f"Enter API key for {args.provider}: ")
                res = await _call_daemon("set_api_key", args.provider, secret)
            else:
                if not args.provider:
                    print("Specify provider name to delete", file=sys.stderr)
                    return 2
                res = await _call_daemon("set_api_key", args.provider, "")
        elif args.cmd == "chat":
            if args.clear:
                res = await _call_daemon("clear_chat")
                if not args.json:
                    print("Cleared chat history for active theme.")
                    return 0
            else:
                text = " ".join(args.message).strip()
                if text:
                    res = await _call_daemon("chat", text)
                else:
                    res = await _call_daemon("get_chat", 20)
                if not args.json:
                    msgs = res.get("messages") or ([] if "message" not in res else [res["message"]])
                    for m in msgs:
                        role = "You" if m.get("role") == "user" else f"Aura ({m.get('provider') or 'ai'})"
                        print(f"[{role}] {m.get('text', '')}")
                        for idx, p in enumerate(m.get("picks") or [], start=1):
                            print(f"   #{idx} id={p.get('id')} {p.get('title')} ({p.get('source')})")
                    if res.get("picks") and "message" in res and not msgs:
                        for idx, p in enumerate(res["picks"], start=1):
                            print(f"   #{idx} id={p.get('id')} {p.get('title')} ({p.get('source')})")
                    return 0
        elif args.cmd == "ai":
            if args.action == "status":
                cfg = await _call_daemon("get_config")
                if args.json:
                    print(json.dumps(cfg, indent=2))
                else:
                    enabled = bool(cfg.get("ai_wallpapers_enabled"))
                    print(
                        f"AI Wallpaper Mixing: {'ON' if enabled else 'OFF'} "
                        f"(model={cfg.get('ai_wallpaper_model', 'gemini-3.1-flash-image')}, "
                        f"at most {round(float(cfg.get('ai_wallpaper_ratio', 0.35)) * 100)}% of wallpapers shown)"
                    )
                    print(f"Imaginative touches: {cfg.get('ai_imagination', 'sometimes')}")
                    local = cfg.get("local_ai_model", "z-image-turbo")
                    if local == "auto":
                        local += " (alternates Krea 2 and ERNIE, learns from your votes)"
                    print(f"Local model: {local}")
                    night_fallback = {
                        "mode": cfg.get("overnight_ai_mode", "auto"),
                        "count": cfg.get("overnight_ai_count", 0),
                        "start_hour": cfg.get("overnight_start_hour", 1),
                        "end_hour": cfg.get("overnight_end_hour", 6),
                    }
                    try:
                        status = await _call_daemon("get_provider_status")
                        night = ((status or {}).get("image") or {}).get("overnight") or night_fallback
                    except Exception:
                        night = night_fallback
                    print(_overnight_line(night))
                return 0
            if args.action == "overnight":
                if args.value is None:
                    status = await _call_daemon("get_provider_status")
                    night = ((status or {}).get("image") or {}).get("overnight") or {}
                    print(json.dumps(night, indent=2) if args.json else _overnight_line(night))
                    return 0
                if args.value == "now":
                    res = await _call_daemon("run_overnight_now")
                    if args.json:
                        print(json.dumps(res, indent=2))
                        return 0 if res.get("ok") else 1
                    if not res.get("ok"):
                        print(res.get("error") or "Could not start overnight generation.", file=sys.stderr)
                        return 1
                    if res.get("already_running"):
                        print("Overnight pregeneration is already running.")
                    elif res.get("already_stocked"):
                        print("Queue is already stocked for today.")
                    else:
                        print("Started overnight pregeneration in the background.")
                    print(_overnight_line(res.get("overnight") or {}))
                    return 0
                patch: dict[str, Any] = {}
                if args.value == "auto":
                    patch["overnight_ai_mode"] = "auto"
                elif args.value == "off":
                    patch["overnight_ai_mode"] = "off"
                elif args.value.isdigit():
                    num = int(args.value)
                    if num <= 0:
                        patch["overnight_ai_mode"] = "off"
                        patch["overnight_ai_count"] = 0
                    else:
                        patch["overnight_ai_mode"] = "fixed"
                        patch["overnight_ai_count"] = num
                else:
                    print("Give 'auto', 'now', a number of wallpapers a night (0-24), or 'off'.", file=sys.stderr)
                    return 2
                if args.hours:
                    m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", args.hours.strip())
                    if not m or int(m[1]) > 23 or int(m[2]) > 23 or m[1] == m[2]:
                        print("Give the hours as START-END in local time, e.g. 1-6 or 23-5.", file=sys.stderr)
                        return 2
                    patch["overnight_start_hour"], patch["overnight_end_hour"] = int(m[1]), int(m[2])
                res = await _call_daemon("update_config", json.dumps(patch))
                if not args.json and res.get("ok"):
                    cfg = res.get("config") or {}
                    night_fallback = {
                        "mode": cfg.get("overnight_ai_mode", "auto"),
                        "count": cfg.get("overnight_ai_count", 0),
                        "start_hour": cfg.get("overnight_start_hour", 1),
                        "end_hour": cfg.get("overnight_end_hour", 6),
                    }
                    try:
                        status = await _call_daemon("get_provider_status")
                        night = ((status or {}).get("image") or {}).get("overnight") or night_fallback
                    except Exception:
                        night = night_fallback
                    print(_overnight_line(night))
                    return 0
            elif args.action == "reflect":
                res = await _call_daemon("reflect_now", str(args.value or "").strip())
                if not args.json:
                    if not isinstance(res, dict) or not res.get("ok"):
                        err = res.get("error") if isinstance(res, dict) else "Reflection failed."
                        print(err or "Reflection failed.", file=sys.stderr)
                        return 1
                    ref = res.get("reflection") or {}
                    title = ref.get("theme_name") or ref.get("theme_slug") or "active theme"
                    print(
                        f"Reflected on {title} ({ref.get('provider', 'llm')}): "
                        f"{ref.get('summary', 'Done.')}"
                    )
                    if ref.get("updated_prompt"):
                        print(f"Prompt: {ref.get('prompt_before')!r} -> {ref.get('prompt_after')!r}")
                    notes = ref.get("notes") or []
                    if notes:
                        print("Changes: " + "; ".join(str(n) for n in notes))
                    return 0
            elif args.action == "ratio":
                if args.value is None:
                    cfg = await _call_daemon("get_config")
                    print(f"At most {round(float(cfg.get('ai_wallpaper_ratio', 0.35)) * 100)}% AI wallpapers.")
                    return 0
                try:
                    pct = float(str(args.value).rstrip("%"))
                except ValueError:
                    pct = -1.0
                if not 0.0 <= pct <= 100.0:
                    print("Give a percentage from 0 to 100, e.g. 'aura ai ratio 25'.", file=sys.stderr)
                    return 2
                res = await _call_daemon("update_config", json.dumps({"ai_wallpaper_ratio": pct / 100.0}))
                if not args.json and res.get("ok"):
                    got = float((res.get("config") or {}).get("ai_wallpaper_ratio", 0.0))
                    print(f"AI wallpapers are now capped at {round(got * 100)}% of what is shown.")
                    return 0
            elif args.action in ("imagination", "model"):
                key = "ai_imagination" if args.action == "imagination" else "local_ai_model"
                choices = (
                    ("never", "sometimes", "often")
                    if args.action == "imagination"
                    else ("z-image-turbo", "krea2-turbo", "ernie-image-turbo", "auto")
                )
                if args.value not in choices:
                    print(f"Choose one of: {', '.join(choices)}", file=sys.stderr)
                    return 2
                res = await _call_daemon("update_config", json.dumps({key: args.value}))
                if not args.json and res.get("ok"):
                    print(f"{args.action.capitalize()}: {(res.get('config') or {}).get(key)}")
                    return 0
            else:
                res = await _call_daemon(
                    "update_config",
                    json.dumps({"ai_wallpapers_enabled": args.action == "on"}),
                )
                if not args.json and res.get("ok"):
                    enabled = bool((res.get("config") or {}).get("ai_wallpapers_enabled"))
                    print(
                        f"AI-generated wallpaper mixing is now {'ON' if enabled else 'OFF'}."
                    )
                    return 0
        elif args.cmd == "music":
            mcmd = args.music_cmd or "status"
            if mcmd == "status":
                res = await _call_daemon("get_music_state")
                if not args.json:
                    _print_music_status(res if isinstance(res, dict) else {})
                    return 0
            elif mcmd == "save":
                name = " ".join(args.name).strip()
                mode = "linked" if args.linked else "snapshot"
                res = await _call_daemon("save_music_theme", name, mode, bool(args.linked))
                if not args.json:
                    if not isinstance(res, dict) or not res.get("ok"):
                        msg = res.get("error") if isinstance(res, dict) else "Could not save music theme."
                        print(msg or "Could not save music theme.", file=sys.stderr)
                        return 1
                    saved = res.get("theme") or {}
                    print(f"Saved theme: {saved.get('name')} [{saved.get('slug')}] ({mode})")
                    if "state" in res:
                        _print_status(res["state"])
                    return 0
            elif mcmd == "ignore":
                res = await _call_daemon("ignore_music_source", "", "", "")
                if not args.json:
                    if not isinstance(res, dict) or not res.get("ok"):
                        msg = res.get("error") if isinstance(res, dict) else "No active music source to ignore."
                        print(msg or "No active music source to ignore.", file=sys.stderr)
                        return 1
                    ign = res.get("ignored") or {}
                    label = ign.get("label") or ign.get("match_value") or "source"
                    print(f"Ignored music source #{ign.get('id')}: {label} (undo: aura music unignore {ign.get('id')})")
                    return 0
            elif mcmd == "unignore":
                res = await _call_daemon("unignore_music_source", int(args.id))
                if not args.json:
                    if not isinstance(res, dict) or not res.get("ok"):
                        print(f"Music ignore rule #{args.id} not found.", file=sys.stderr)
                        return 1
                    print(f"Removed music ignore rule #{args.id}.")
                    return 0
            elif mcmd == "react":
                react = args.state == "on"
                cur_state = await _call_daemon("get_state")
                active = (cur_state.get("active_theme") or {}) if isinstance(cur_state, dict) else {}
                override_solar = bool((active.get("music") or {}).get("override_solar", False))
                res = await _call_daemon("set_theme_music_react", "", react, override_solar)
                if not args.json:
                    if not isinstance(res, dict) or not res.get("ok"):
                        msg = res.get("error") if isinstance(res, dict) else "Could not update music reactivity."
                        print(msg or "Could not update music reactivity.", file=sys.stderr)
                        return 1
            elif mcmd == "sensitivity":
                res = await _call_daemon(
                    "update_config",
                    json.dumps({"music_shift_sensitivity": args.level}),
                )
                if not args.json and isinstance(res, dict) and res.get("ok"):
                    print(
                        f"Music shift sensitivity: {(res.get('config') or {}).get('music_shift_sensitivity')}"
                    )
                    return 0
            elif mcmd == "seed":
                name = " ".join(args.name).strip()
                mode = "linked" if args.linked else "snapshot"
                res = await _call_daemon("seed_music_theme", args.url.strip(), name, mode)
                if not args.json:
                    if not isinstance(res, dict) or not res.get("ok"):
                        msg = res.get("error") if isinstance(res, dict) else "Could not seed music theme."
                        print(msg or "Could not seed music theme.", file=sys.stderr)
                        return 1
                    saved = res.get("theme") or {}
                    print(f"Seeded theme: {saved.get('name')} [{saved.get('slug')}] ({mode})")
                    if "state" in res:
                        _print_status(res["state"])
                    return 0
            else:
                return 2
        elif args.cmd == "restore":
            res = await _call_daemon("restore_desktop")
        else:
            return 2

        if args.json:
            print(json.dumps(res, indent=2))
        else:
            if isinstance(res, dict) and "state" in res:
                _print_status(res["state"])
            else:
                print(json.dumps(res, indent=2))
        return 0

    try:
        return asyncio.run(_run())
    except Exception as exc:
        reason = str(exc) or type(exc).__name__
        print(f"Could not reach the Aura daemon ({DBUS_NAME}): {reason}", file=sys.stderr)
        print(
            f"If Aura is not set up yet, run `{PROGRAM_NAME} setup`; "
            "otherwise check `systemctl --user status aura-theme-generator`.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
