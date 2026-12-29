"""KDE Plasma 6 integration: display detection, wallpaper crossfade, and color-scheme apply."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Callable

from aura.app_themes import (
    clear_alacritty_theme,
    clear_brave_policy,
    refresh_brave_policy,
    remove_obsidian_snippet,
    remove_t3_theme,
    select_brave_seed_hex,
    write_brave_policy,
    write_obsidian_snippet,
    write_t3_theme,
)
from aura.palette import (
    AdaptivePalette,
    ease_in_out_sine,
    find_color_scheme_path,
    interpolate_palette,
    palette_distance,
    remove_gtk4_accent_import,
    render_kde_colors,
    write_alacritty_theme,
    write_gtk4_accent_css,
    write_konsole_scheme,
)
from aura.paths import AuraPaths, get_paths, session_bus_address

LOG = logging.getLogger(__name__)


def detect_display_resolution() -> tuple[int, int]:
    """Read primary active display physical resolution via kscreen-doctor."""
    try:
        proc = subprocess.run(
            ["kscreen-doctor", "-o"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        # Look for active mode marked with *! or * e.g. "1:2560x1600@240.00*!"
        for match in re.finditer(r"(\d{3,5})x(\d{3,5})@[0-9.]+\*", proc.stdout):
            w, h = int(match.group(1)), int(match.group(2))
            if w >= 800 and h >= 600:
                return w, h
    except Exception as exc:
        LOG.debug("kscreen-doctor failed: %s", exc)
    return 2560, 1440


def is_custom_fade_plugin_installed(paths: AuraPaths | None = None) -> bool:
    """True when the fade wallpaper plugin is in the user's folder or a system data folder."""
    p = paths or get_paths()
    if (p.plasma_wallpapers_dir / "io.aura.fade" / "metadata.json").exists():
        return True
    if os.environ.get("AURA_PLASMA_WALLPAPERS_DIR"):
        return False  # an explicit override (tests) is the only place to look
    system_dirs = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    return any(
        (Path(d) / "plasma" / "wallpapers" / "io.aura.fade" / "metadata.json").exists()
        for d in system_dirs.split(":")
        if d
    )


async def _plasmashell_eval(script: str) -> str:
    """Execute a PlasmaShell desktop script over session D-Bus."""
    from dbus_fast.aio import MessageBus

    bus = await MessageBus(bus_address=session_bus_address()).connect()
    try:
        intro = await bus.introspect("org.kde.plasmashell", "/PlasmaShell")
        obj = bus.get_proxy_object("org.kde.plasmashell", "/PlasmaShell", intro)
        iface = obj.get_interface("org.kde.PlasmaShell")
        result = await iface.call_evaluate_script(script)
        return str(result or "")
    finally:
        bus.disconnect()


async def _run_cmd(args: list[str], timeout_s: float = 10.0) -> tuple[int, str, str]:
    env = dict(os.environ)
    if not env.get("WAYLAND_DISPLAY") and not env.get("DISPLAY"):
        env["QT_QPA_PLATFORM"] = "offscreen"
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        return 124, "", "timeout"
    return (
        int(proc.returncode or 0),
        stdout_b.decode("utf-8", errors="replace").strip(),
        stderr_b.decode("utf-8", errors="replace").strip(),
    )


async def current_color_scheme() -> str:
    """The colour scheme in use. A desktop that never changed it has no `ColorScheme` key."""
    _, scheme, _ = await _run_cmd(
        ["kreadconfig6", "--file", "kdeglobals", "--group", "General", "--key", "ColorScheme"]
    )
    if scheme:
        return scheme
    _, listing, _ = await _run_cmd(["plasma-apply-colorscheme", "--list-schemes"])
    for line in listing.splitlines():
        if "(current color scheme)" in line:
            return line.replace("(current color scheme)", "").strip(" *\t")
    return ""


async def snapshot_original_desktop_if_needed(paths: AuraPaths | None = None) -> None:
    """Capture original Plasma wallpaper & color scheme once before Aura modifies anything."""
    p = paths or get_paths()
    if p.original_snapshot_path.exists():
        return

    color_scheme = await current_color_scheme()
    _, look_and_feel, _ = await _run_cmd(
        ["kreadconfig6", "--file", "kdeglobals", "--group", "KDE", "--key", "LookAndFeelPackage"]
    )
    _, auto_laf, _ = await _run_cmd(
        ["kreadconfig6", "--file", "kdeglobals", "--group", "KDE", "--key", "AutomaticLookAndFeel"]
    )

    desktop_state: list[dict[str, str]] = []
    try:
        raw = await _plasmashell_eval(
            """
            var ds = desktops();
            var out = [];
            for (var i = 0; i < ds.length; i++) {
                var d = ds[i];
                var plug = d.wallpaperPlugin;
                d.currentConfigGroup = ['Wallpaper', plug, 'General'];
                out.push({
                    screen: d.screen,
                    plugin: plug,
                    image: String(d.readConfig('Image') || '')
                });
            }
            print(JSON.stringify(out));
            """
        )
        if raw.strip():
            desktop_state = json.loads(raw.strip().splitlines()[-1])
    except Exception as exc:
        LOG.debug("Could not read Plasma desktop wallpaper via evaluateScript: %s", exc)

    snapshot = {
        "color_scheme": color_scheme or "BreezeDark",
        "look_and_feel": look_and_feel or "org.kde.breezedark.desktop",
        "automatic_look_and_feel": auto_laf or "true",
        "desktops": desktop_state,
    }
    p.original_snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    p.original_snapshot_path.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")


async def apply_wallpaper(
    image_path: Path,
    *,
    fade_duration_ms: int = 1800,
    use_custom_plugin: bool = True,
    paths: AuraPaths | None = None,
) -> str:
    """Apply wallpaper smoothly to all Plasma desktops, returning the plugin name used."""
    p = paths or get_paths()
    abs_path = image_path.resolve()
    file_url = f"file://{abs_path}"
    plugin_id = (
        "io.aura.fade"
        if use_custom_plugin and is_custom_fade_plugin_installed(p)
        else "org.kde.image"
    )

    url_literal = json.dumps(file_url)
    plugin_literal = json.dumps(plugin_id)
    dur_int = max(100, min(15000, int(fade_duration_ms)))

    script = f"""
    var ds = desktops();
    for (var i = 0; i < ds.length; i++) {{
        var d = ds[i];
        d.wallpaperPlugin = {plugin_literal};
        d.currentConfigGroup = ['Wallpaper', {plugin_literal}, 'General'];
        d.writeConfig('Image', {url_literal});
        d.writeConfig('FillMode', 2);
        if ({plugin_literal} === 'io.aura.fade') {{
            d.writeConfig('FadeDuration', {dur_int});
        }}
    }}
    """
    try:
        await _plasmashell_eval(script)
        return plugin_id
    except Exception as exc:
        LOG.warning("PlasmaShell evaluateScript failed (%s); falling back to plasma-apply-wallpaperimage", exc)
        rc, _, err = await _run_cmd(["plasma-apply-wallpaperimage", str(abs_path)])
        if rc != 0:
            raise RuntimeError(f"Failed applying wallpaper: {err}")
        return "org.kde.image"


async def apply_color_scheme(
    palette: AdaptivePalette,
    *,
    dark_base: str = "BreezeDark",
    light_base: str = "BreezeLight",
    slot: str = "A",
    sync_gtk4_accent: bool = True,
    sync_alacritty: bool = False,
    sync_konsole: bool = False,
    sync_externals: bool = True,
    sync_brave: bool = False,
    brave_seed: str = "surface",
    refresh_brave: bool = True,
    sync_t3: bool = False,
    t3_transition_ms: int = 1500,
    sync_obsidian: bool = False,
    obsidian_vault_dir: Path | None = None,
    obsidian_transition_ms: int = 1500,
    paths: AuraPaths | None = None,
    palette_filter: Callable[[AdaptivePalette], AdaptivePalette] | None = None,
) -> str:
    """Write ping-ponged AuraDynamic{slot}.colors and apply it live in KDE Plasma."""
    p = paths or get_paths()
    if palette_filter is not None:
        palette = palette_filter(palette)
    p.color_schemes_dir.mkdir(parents=True, exist_ok=True)
    next_slot = "B" if slot == "A" else "A"
    scheme_name = f"AuraDynamic{next_slot}"
    display_name = f"Aura Dynamic ({'Dark' if palette.is_dark else 'Light'} {next_slot})"

    base_name = dark_base if palette.is_dark else light_base
    template_path = find_color_scheme_path(base_name, [p.color_schemes_dir])
    if template_path is None:
        fallback_name = "BreezeDark" if palette.is_dark else "BreezeLight"
        template_path = find_color_scheme_path(fallback_name)
    if template_path is None:
        raise FileNotFoundError(f"No KDE base color scheme found for {base_name}")

    rendered = render_kde_colors(template_path, palette, scheme_name, display_name)
    target_file = p.color_schemes_dir / f"{scheme_name}.colors"
    tmp_file = p.color_schemes_dir / f".{scheme_name}.colors.tmp"
    tmp_file.write_text(rendered, encoding="utf-8")
    tmp_file.replace(target_file)

    rc, _, err = await _run_cmd(["plasma-apply-colorscheme", scheme_name])
    if rc != 0:
        LOG.warning("plasma-apply-colorscheme %s returned %s: %s", scheme_name, rc, err)

    if sync_externals:
        if sync_gtk4_accent:
            try:
                write_gtk4_accent_css(palette, p.gtk4_dir)
            except Exception as exc:
                LOG.debug("GTK4 accent sync failed: %s", exc)
        if sync_alacritty:
            try:
                write_alacritty_theme(palette, p.alacritty_theme_file)
            except Exception as exc:
                LOG.debug("Alacritty theme sync failed: %s", exc)
        if sync_konsole:
            try:
                write_konsole_scheme(palette, p.konsole_dir)
            except Exception as exc:
                LOG.debug("Konsole theme sync failed: %s", exc)
        if sync_t3:
            try:
                write_t3_theme(palette, p.t3_themes_dir, transition_ms=t3_transition_ms)
            except Exception as exc:
                LOG.debug("T3 Code theme sync failed: %s", exc)
        if sync_obsidian:
            try:
                write_obsidian_snippet(
                    palette,
                    obsidian_vault_dir or p.obsidian_vault_dir,
                    transition_ms=obsidian_transition_ms,
                )
            except Exception as exc:
                LOG.debug("Obsidian snippet sync failed: %s", exc)
        if sync_brave:
            try:
                ok, detail = write_brave_policy(palette, p.brave_policy_file, seed=brave_seed)
                if ok and refresh_brave:
                    await refresh_brave_policy()
                elif not ok:
                    LOG.debug("Brave policy sync failed: %s", detail)
            except Exception as exc:
                LOG.debug("Brave policy sync failed: %s", exc)

    return next_slot


def compute_ambient_drift_steps(drift_seconds: float) -> int:
    """Choose 6-8 subtle background OKLCH steps across drift_seconds (1 when < 5s)."""
    if float(drift_seconds) < 5.0:
        return 1
    return max(6, min(8, round(float(drift_seconds) / 2.8)))


async def apply_color_scheme_transition(
    start_palette: AdaptivePalette | None,
    end_palette: AdaptivePalette,
    *,
    drift_seconds: float = 20.0,
    initial_delay_s: float = 0.0,
    smooth: bool = True,
    dark_base: str = "BreezeDark",
    light_base: str = "BreezeLight",
    slot: str = "A",
    sync_gtk4_accent: bool = True,
    sync_alacritty: bool = False,
    sync_konsole: bool = False,
    sync_externals_each_step: bool = False,
    min_step_interval_s: float | None = None,
    min_delta: float = 1.0,
    brave_min_interval_s: float = 45.0,
    sync_brave: bool = False,
    brave_seed: str = "surface",
    sync_t3: bool = False,
    sync_obsidian: bool = False,
    obsidian_vault_dir: Path | None = None,
    paths: AuraPaths | None = None,
    cancel_check: Callable[[], bool] | None = None,
    on_step: Callable[[str, AdaptivePalette], None] | None = None,
    palette_filter: Callable[[AdaptivePalette], AdaptivePalette] | None = None,
) -> str:
    """Drift same-polarity Plasma colors in OKLCH; ~20s by default, minutes when continuous.

    With ``min_step_interval_s`` set the step count follows the duration (one step per
    interval); otherwise 6-8 steps are used. Intermediate steps only touch KDE unless
    ``sync_externals_each_step`` is set, in which case GTK/terminal/T3/Obsidian/Brave follow
    along too (Brave refreshes are throttled by ``brave_min_interval_s``).
    """
    can_animate = (
        smooth
        and start_palette is not None
        and start_palette.is_dark == end_palette.is_dark
        and palette_distance(start_palette, end_palette) >= 4.0
    )
    total_s = max(5.0, float(drift_seconds))
    if can_animate and min_step_interval_s is not None:
        steps = max(2, int(round(total_s / max(1.0, float(min_step_interval_s)))))
    else:
        steps = compute_ambient_drift_steps(drift_seconds) if can_animate else 1

    if steps <= 1:
        new_slot = await apply_color_scheme(
            end_palette,
            dark_base=dark_base,
            light_base=light_base,
            slot=slot,
            sync_gtk4_accent=sync_gtk4_accent,
            sync_alacritty=sync_alacritty,
            sync_konsole=sync_konsole,
            sync_externals=True,
            sync_brave=sync_brave,
            brave_seed=brave_seed,
            refresh_brave=sync_brave,
            sync_t3=sync_t3,
            sync_obsidian=sync_obsidian,
            obsidian_vault_dir=obsidian_vault_dir,
            paths=paths,
            palette_filter=palette_filter,
        )
        if on_step is not None:
            on_step(new_slot, end_palette)
        return new_slot

    assert start_palette is not None
    lead_s = max(0.0, float(initial_delay_s))
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    current_slot = slot
    prev_applied = start_palette
    # Let T3/Obsidian fade between consecutive writes instead of snapping. Kept short: fading for
    # the whole gap would keep both apps repainting all the time.
    step_ms = int(max(800.0, min(1500.0, total_s / steps * 1000.0)))
    last_brave_refresh_t = 0.0
    last_brave_hex: str | None = None

    for idx in range(1, steps + 1):
        target_elapsed = lead_s + (idx / steps) * total_s
        remaining = target_elapsed - (loop.time() - t0)
        if remaining > 0.01:
            await asyncio.sleep(remaining)
        if cancel_check is not None and cancel_check():
            break

        is_final = idx == steps
        if total_s > 60.0:
            # Long drifts: stay quiet while locked or the display is off.
            if not is_final and (is_display_off() or await is_session_locked()):
                continue
        step_palette = (
            end_palette
            if is_final
            else interpolate_palette(
                start_palette, end_palette, ease_in_out_sine(idx / steps)
            )
        )
        if not is_final and palette_distance(prev_applied, step_palette) < min_delta:
            continue

        externals_now = True if sync_externals_each_step else is_final
        should_refresh_brave = False
        brave_hex = select_brave_seed_hex(step_palette, brave_seed)
        if externals_now and sync_brave:
            if is_final:
                should_refresh_brave = brave_hex != last_brave_hex or last_brave_refresh_t == 0.0
            else:
                should_refresh_brave = (
                    loop.time() - last_brave_refresh_t >= float(brave_min_interval_s)
                    and brave_hex != last_brave_hex
                )

        ext_ms = step_ms if sync_externals_each_step else 1800
        current_slot = await apply_color_scheme(
            step_palette,
            dark_base=dark_base,
            light_base=light_base,
            slot=current_slot,
            sync_gtk4_accent=sync_gtk4_accent,
            sync_alacritty=sync_alacritty,
            sync_konsole=sync_konsole,
            sync_externals=externals_now,
            sync_brave=sync_brave,
            brave_seed=brave_seed,
            refresh_brave=should_refresh_brave,
            sync_t3=sync_t3,
            t3_transition_ms=ext_ms,
            sync_obsidian=sync_obsidian,
            obsidian_vault_dir=obsidian_vault_dir,
            obsidian_transition_ms=ext_ms,
            paths=paths,
            palette_filter=palette_filter,
        )
        if should_refresh_brave:
            last_brave_refresh_t = loop.time()
            last_brave_hex = brave_hex
        prev_applied = step_palette
        if on_step is not None:
            on_step(current_slot, step_palette)

    return current_slot


async def _remove_external_themes(p: AuraPaths, obsidian_vault_dir: Path | None = None) -> None:
    """Undo Aura's Brave, Obsidian, Alacritty and T3 Code theming (each step independent)."""
    vault_dir = obsidian_vault_dir or p.obsidian_vault_dir
    try:
        if clear_brave_policy(p.brave_policy_file):
            await refresh_brave_policy()
    except Exception as exc:
        LOG.debug("Brave policy cleanup failed: %s", exc)
    for label, cleanup in (
        ("Obsidian", lambda: remove_obsidian_snippet(vault_dir)),
        ("Alacritty", lambda: clear_alacritty_theme(p.alacritty_theme_file)),
        ("T3 Code", lambda: remove_t3_theme(p.t3_themes_dir)),
    ):
        try:
            cleanup()
        except Exception as exc:
            LOG.debug("%s theme cleanup failed: %s", label, exc)


async def restore_original_desktop(
    paths: AuraPaths | None = None, *, obsidian_vault_dir: Path | None = None
) -> dict[str, Any]:
    """Restore original Plasma color scheme and wallpaper captured on first Aura run."""
    p = paths or get_paths()
    remove_gtk4_accent_import(p.gtk4_dir)
    await _remove_external_themes(p, obsidian_vault_dir)

    if not p.original_snapshot_path.exists():
        await _run_cmd(["plasma-apply-colorscheme", "BreezeDark"])
        return {"restored": True, "note": "No snapshot found; reverted to BreezeDark"}

    snapshot = json.loads(p.original_snapshot_path.read_text(encoding="utf-8"))
    orig_scheme = snapshot.get("color_scheme") or "BreezeDark"
    await _run_cmd(["plasma-apply-colorscheme", orig_scheme])

    desktops = [d for d in (snapshot.get("desktops") or []) if isinstance(d, dict)]
    if desktops:
        # Each screen gets back what it had; a screen added since then gets the first one's.
        # An empty picture means Plasma's own default was showing, so the key is cleared.
        saved = [
            {"plugin": d.get("plugin") or "org.kde.image", "image": d.get("image") or ""}
            for d in desktops
        ]
        script = f"""
        var saved = {json.dumps(saved)};
        var ds = desktops();
        for (var i = 0; i < ds.length; i++) {{
            var d = ds[i];
            var s = saved[i] || saved[0];
            d.wallpaperPlugin = s.plugin;
            d.currentConfigGroup = ['Wallpaper', s.plugin, 'General'];
            d.writeConfig('Image', s.image);
        }}
        """
        try:
            await _plasmashell_eval(script)
        except Exception:
            image = saved[0]["image"]
            if image:
                await _run_cmd(["plasma-apply-wallpaperimage", image.removeprefix("file://")])
    return {"restored": True, "color_scheme": orig_scheme, "desktops": len(desktops)}


def is_low_battery(threshold_pct: int = 20) -> bool:
    """Return True if any battery is discharging at or below threshold_pct."""
    if threshold_pct <= 0:
        return False
    ps_dir = Path("/sys/class/power_supply")
    if not ps_dir.exists():
        return False
    for entry in ps_dir.iterdir():
        if not entry.name.startswith("BAT"):
            continue
        try:
            status = (entry / "status").read_text(encoding="utf-8").strip()
            cap = int((entry / "capacity").read_text(encoding="utf-8").strip())
            if status == "Discharging" and cap <= threshold_pct:
                return True
        except Exception:
            continue
    return False


async def is_session_locked() -> bool:
    """True while the lock screen is active (org.freedesktop.ScreenSaver); False if unknown."""
    try:
        from dbus_fast.aio import MessageBus

        bus = await MessageBus().connect()
        try:
            intro = await bus.introspect(
                "org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver"
            )
            obj = bus.get_proxy_object(
                "org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver", intro
            )
            iface = obj.get_interface("org.freedesktop.ScreenSaver")
            if bool(await iface.call_get_active()):
                return True
        finally:
            bus.disconnect()
    except Exception:
        pass
    return False


def is_display_off(drm_dir: Path = Path("/sys/class/drm")) -> bool:
    """Return True when connected DRM outputs exist and all of them report DPMS off/sleep."""
    try:
        if not drm_dir.is_dir():
            return False
        connected_states: list[str] = []
        for conn in drm_dir.iterdir():
            if "-" not in conn.name:
                continue
            status_path = conn / "status"
            dpms_path = conn / "dpms"
            if not status_path.is_file() or not dpms_path.is_file():
                continue
            try:
                status = status_path.read_text(encoding="utf-8").strip().lower()
                if status != "connected":
                    continue
                dpms = dpms_path.read_text(encoding="utf-8").strip().lower()
            except OSError:
                continue
            if dpms:
                connected_states.append(dpms)
        if not connected_states:
            return False
        return all(state != "on" for state in connected_states)
    except OSError:
        return False


async def is_fullscreen_or_inhibited() -> bool:
    """Check if the session lock screen or DPMS screen-off is currently active."""
    return is_display_off() or await is_session_locked()
