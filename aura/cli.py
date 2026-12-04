"""CLI client (`aura`) talking to `io.aura.Daemon` over session D-Bus."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import re
import sys
from datetime import datetime
from typing import Any

from dbus_fast.aio import MessageBus

DBUS_NAME = "io.aura.Daemon"
DBUS_PATH = "/io/aura/Daemon"
DBUS_IFACE = "io.aura.Daemon"


async def _call_daemon(method_name: str, *args: Any) -> Any:
    bus = await MessageBus().connect()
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
    count = int(night.get("count") or 0)
    if count <= 0:
        return "Overnight: off"
    line = (
        f"Overnight: up to {count} full-size wallpaper{'s' if count != 1 else ''} a night, "
        f"{int(night.get('start_hour', 1)):02d}:00-{int(night.get('end_hour', 6)):02d}:00, "
        "while the computer is locked, plugged in and idle"
    )
    if "drawn_last_window" in night:
        line += f" (last run: {night['drawn_last_window']} drawn, {night.get('waiting', 0)} not shown yet)"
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


def _print_status(state: dict[str, Any]) -> None:
    theme = state.get("active_theme") or {}
    wp = state.get("current_wallpaper")
    solar = state.get("solar") or {}
    paused = state.get("paused", False)

    print(f"Theme:     {theme.get('name')} ({theme.get('kind')}) [{theme.get('slug')}]")
    steers = theme.get("steering_notes") or []
    if steers:
        print(f"Steer:     {' | '.join(str(s) for s in steers)}")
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


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="aura", description="Control Aura wallpaper & theme daemon")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    sub = p.add_subparsers(dest="cmd", required=True)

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
        help="Set colour drift: off, fast (~20s per wallpaper) or continuous (predictive, until next rotation)",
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
            "aura ai overnight [N|off] [START-END] (full-size wallpapers drawn while the computer "
            "is locked, plugged in and idle; e.g. 'aura ai overnight 4 1-6')"
        ),
    )
    ai_p.add_argument(
        "action",
        choices=["status", "on", "off", "imagination", "model", "overnight"],
        nargs="?",
        default="status",
    )
    ai_p.add_argument(
        "value", nargs="?", help="Level for imagination, model key for model, or a count / off for overnight"
    )
    ai_p.add_argument("hours", nargs="?", help="Overnight hours as START-END in local time, e.g. 1-6")

    sub.add_parser("restore", help="Restore original desktop wallpaper and color scheme")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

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
                        f"ratio={cfg.get('ai_wallpaper_ratio', 0.35)})"
                    )
                    print(f"Imaginative touches: {cfg.get('ai_imagination', 'sometimes')}")
                    local = cfg.get("local_ai_model", "z-image-turbo")
                    if local == "auto":
                        local += " (alternates Krea 2 and ERNIE, learns from your votes)"
                    print(f"Local model: {local}")
                    print(_overnight_line({
                        "count": cfg.get("overnight_ai_count", 0),
                        "start_hour": cfg.get("overnight_start_hour", 1),
                        "end_hour": cfg.get("overnight_end_hour", 6),
                    }))
                return 0
            if args.action == "overnight":
                if args.value is None:
                    status = await _call_daemon("get_provider_status")
                    night = ((status or {}).get("image") or {}).get("overnight") or {}
                    print(json.dumps(night, indent=2) if args.json else _overnight_line(night))
                    return 0
                patch: dict[str, Any] = {}
                if args.value == "off":
                    patch["overnight_ai_count"] = 0
                elif args.value.isdigit():
                    patch["overnight_ai_count"] = int(args.value)
                else:
                    print("Give a number of wallpapers a night (0-12) or 'off'.", file=sys.stderr)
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
                    print(_overnight_line({
                        "count": cfg.get("overnight_ai_count", 0),
                        "start_hour": cfg.get("overnight_start_hour", 1),
                        "end_hour": cfg.get("overnight_end_hour", 6),
                    }))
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
        print(f"Error communicating with aurad ({DBUS_NAME}): {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
