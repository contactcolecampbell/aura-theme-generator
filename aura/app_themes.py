"""Per-app theme sync for Aura: T3 Code, Obsidian, Brave (managed policy) and Alacritty."""

from __future__ import annotations

import asyncio
import colorsys
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

from aura.palette import (
    AdaptivePalette,
    contrast_ratio,
    oklch_to_rgb255,
    rgb255_to_hex,
    rgb255_to_oklch,
)

LOG = logging.getLogger(__name__)

RGB255 = tuple[int, int, int]

MIN_TEXT_CONTRAST = 4.5

# Obsidian selectors that get a smooth colour transition while Aura drifts the palette.
OBSIDIAN_TRANSITION_SELECTORS = (
    "body",
    ".workspace",
    ".workspace-leaf-content",
    ".titlebar",
    ".workspace-ribbon",
)

OBSIDIAN_SNIPPET_NAME = "aura"


# ---- Small colour helpers ----


def _mix(a: RGB255, b: RGB255, t: float) -> RGB255:
    """Linear sRGB-space blend of two colours (t=0 -> a, t=1 -> b)."""
    t = max(0.0, min(1.0, t))
    return (
        int(round(a[0] + (b[0] - a[0]) * t)),
        int(round(a[1] + (b[1] - a[1]) * t)),
        int(round(a[2] + (b[2] - a[2]) * t)),
    )


def _shift_lightness(rgb: RGB255, delta: float) -> RGB255:
    """Move a colour's OKLCH lightness by `delta`, keeping its hue and chroma."""
    lightness, chroma, hue = rgb255_to_oklch(rgb)
    return oklch_to_rgb255(max(0.0, min(1.0, lightness + delta)), chroma, hue)


def _min_contrast(fg: RGB255, bgs: list[RGB255]) -> float:
    return min(contrast_ratio(fg, bg) for bg in bgs)


def _ensure_contrast(
    fg: RGB255, bgs: list[RGB255], min_ratio: float = MIN_TEXT_CONTRAST
) -> RGB255:
    """Nudge `fg` lighter/darker (keeping its hue) until it reads on every background in `bgs`."""
    if _min_contrast(fg, bgs) >= min_ratio:
        return fg
    avg_lum = sum(
        0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2] for c in bgs
    ) / (255.0 * len(bgs))
    direction = 1.0 if avg_lum < 0.5 else -1.0
    lightness, chroma, hue = rgb255_to_oklch(fg)
    for step in range(1, 51):
        cand_l = lightness + direction * 0.02 * step
        if not 0.0 <= cand_l <= 1.0:
            break
        cand = oklch_to_rgb255(cand_l, chroma * max(0.4, 1.0 - 0.02 * step), hue)
        if _min_contrast(cand, bgs) >= min_ratio:
            return cand
    extreme: RGB255 = (255, 255, 255) if direction > 0 else (0, 0, 0)
    if _min_contrast(extreme, bgs) >= min_ratio:
        return extreme
    # Mixed light/dark backgrounds: pick whichever extreme reads best.
    return max(((255, 255, 255), (0, 0, 0)), key=lambda c: _min_contrast(c, bgs))


def _hex(rgb: RGB255) -> str:
    return rgb255_to_hex(rgb)


def _atomic_write_text(target: Path, text: str) -> None:
    tmp = target.with_name(f".{target.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(target)


def _safe_theme_id(theme_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", str(theme_id or ""))
    return cleaned or "aura"


# ---- T3 Code ----


# Colour roles T3 sets as `--app-theme-<role>` variables on <html>; every surface and text colour
# derives from them, so fading these fades the whole window.
T3_COLOR_ROLES = (
    "canvas chrome toolbar toolbar-foreground toolbar-border toolbar-control "
    "toolbar-control-foreground toolbar-control-hover surface surface-raised surface-overlay text "
    "text-muted border input focus accent accent-foreground secondary secondary-foreground muted "
    "muted-foreground placeholder secondary-label icon-muted error error-foreground error-surface "
    "warning warning-foreground warning-surface update update-foreground update-surface "
    "accent-surface accent-surface-foreground message-surface message-foreground message-action "
    "message-action-foreground message-action-hover code-background code-foreground "
    "search-match-background search-match-foreground search-match-active-background "
    "search-match-active-foreground sidebar sidebar-foreground sidebar-muted-foreground "
    "sidebar-control-surface sidebar-row-hover sidebar-row-active sidebar-row-selected "
    "sidebar-border terminal-background terminal-foreground terminal-cursor "
    "terminal-selection-background terminal-scrollbar terminal-scrollbar-hover"
).split()

_T3_TEXT_ROLES = {"text", "text-muted", "placeholder", "secondary-label", "icon-muted"}

# Fades repaint this often rather than every screen refresh, which keeps them cheap.
FADE_FPS = 15
FLIP_TEXT_MS = 1000


def _transition_css(selectors: tuple[str, ...], transition_ms: int) -> str:
    ms = int(transition_ms)
    return (
        ",\n".join(selectors)
        + " {\n"
        + f"  transition: background-color {ms}ms linear, color {ms}ms linear, "
        + f"border-color {ms}ms linear;\n"
        + "}\n"
    )


def _t3_transition_css(transition_ms: int, *, flip: bool = False) -> str:
    """Fade T3's colour variables. In a light/dark `flip`, text changes quickly halfway through
    (a slow cross-fade would leave it the same shade as the background for several seconds)."""
    ms = int(transition_ms)
    steps = max(1, round(ms / 1000 * FADE_FPS))
    registrations = "".join(
        f'@property --app-theme-{role} {{ syntax: "<color>"; inherits: true; '
        "initial-value: transparent; }\n"
        for role in T3_COLOR_ROLES
    )
    parts = []
    for role in T3_COLOR_ROLES:
        if flip and (role in _T3_TEXT_ROLES or role.endswith("-foreground")):
            text_ms = min(FLIP_TEXT_MS, ms)
            parts.append(f"--app-theme-{role} {text_ms}ms linear {(ms - text_ms) // 2}ms")
        else:
            parts.append(f"--app-theme-{role} {ms}ms steps({steps})")
    # !important beats T3's own `.no-transitions` rule while it swaps themes.
    return (
        registrations
        + "html[data-theme-id] {\n  transition: "
        + ",\n    ".join(parts)
        + " !important;\n}\n"
    )


# Large filled "Approve" button on agent approval requests (T3 renders it as bare
# inline text). Covers the timeline row and the child-thread approval card; the
# accept button is the only default-tone (`text-foreground`) one in either.
T3_APPROVE_BUTTON_CSS = """\
[data-v2-item-type="approval_request"] button.underline-offset-2.text-foreground,
section[aria-label^="Approval from"] button.underline-offset-2.text-foreground {
  justify-content: center;
  gap: 5px;
  min-width: 96px;
  min-height: 28px;
  margin: 2px 4px;
  padding: 0 14px;
  border-radius: 6px;
  background: var(--primary) !important;
  color: var(--primary-foreground) !important;
  font-size: 13px;
  font-weight: 600;
  text-decoration: none !important;
  box-shadow: 0 1px 4px rgb(0 0 0 / 0.2);
}
[data-v2-item-type="approval_request"] button.underline-offset-2.text-foreground:hover,
section[aria-label^="Approval from"] button.underline-offset-2.text-foreground:hover {
  filter: brightness(1.12);
}
"""


# T3 dims and greys the project icon on inactive and settled sidebar rows; keep
# it in full colour. That class trio is only on those two wrappers.
T3_PROJECT_ICON_CSS = """\
.shrink-0.grayscale.opacity-40 {
  filter: none !important;
  opacity: 1 !important;
}
"""


def build_t3_theme_dict(
    palette: AdaptivePalette, *, transition_ms: int = 1500, flip: bool = False
) -> dict[str, Any]:
    """Build a T3 Code theme document from an Aura palette (WCAG AA text everywhere)."""
    dark = bool(palette.is_dark)
    canvas = palette.window_bg
    view = palette.view_bg
    header = palette.header_bg
    accent = palette.accent_bg

    raised_delta = 0.03 if dark else -0.025
    overlay_delta = 0.05 if dark else -0.04
    surface_raised = _shift_lightness(view, raised_delta)
    surface_overlay = _shift_lightness(view, overlay_delta)
    sidebar = _shift_lightness(canvas, -0.015 if dark else -0.02)
    code_bg = _shift_lightness(view, -0.02 if dark else -0.015)
    terminal_bg = _shift_lightness(canvas, -0.03 if dark else -0.02)

    # Neutral text tinted faintly with the wallpaper's dominant hue.
    base_text = oklch_to_rgb255(0.96 if dark else 0.22, 0.012, palette.dominant_hue_deg)
    text_bgs = [canvas, view, header, surface_raised, surface_overlay, sidebar]
    text = _ensure_contrast(base_text, text_bgs)
    text_muted = _ensure_contrast(_mix(text, canvas, 0.32), text_bgs)

    toolbar_fg = _ensure_contrast(text, [header])
    border = _mix(canvas, text, 0.14)
    input_color = _mix(canvas, text, 0.18)
    toolbar_border = _mix(header, text, 0.12)
    focus = _ensure_contrast(palette.link_fg, [canvas], 3.0)

    sidebar_control = _mix(sidebar, text, 0.06)
    sidebar_hover = _mix(sidebar, text, 0.08)
    sidebar_active = _mix(sidebar, accent, 0.18)
    sidebar_selected = _mix(sidebar, accent, 0.28)
    sidebar_bgs = [sidebar, sidebar_control, sidebar_hover, sidebar_active, sidebar_selected]
    sidebar_fg = _ensure_contrast(text, sidebar_bgs)
    sidebar_muted = _ensure_contrast(_mix(sidebar_fg, sidebar, 0.32), sidebar_bgs)
    sidebar_border = _mix(sidebar, text, 0.10)

    accent_fg = _ensure_contrast(palette.selection_fg, [accent])

    error = _ensure_contrast(
        oklch_to_rgb255(0.68 if dark else 0.50, 0.19, 25.0), [canvas, view, surface_raised]
    )
    warning = _ensure_contrast(
        oklch_to_rgb255(0.80 if dark else 0.52, 0.14, 80.0), [canvas, view, surface_raised]
    )

    code_fg = _ensure_contrast(text, [code_bg])
    terminal_fg = _ensure_contrast(text, [terminal_bg])
    terminal_cursor = _ensure_contrast(palette.accent_fg, [terminal_bg], 3.0)
    terminal_selection = _mix(terminal_bg, accent, 0.35)
    scrollbar = _mix(terminal_bg, terminal_fg, 0.22)
    scrollbar_hover = _mix(terminal_bg, terminal_fg, 0.38)

    colors = {
        "chrome": _hex(header),
        "toolbar": _hex(header),
        "toolbarForeground": _hex(toolbar_fg),
        "toolbarBorder": _hex(toolbar_border),
        "surface": _hex(view),
        "surfaceRaised": _hex(surface_raised),
        "surfaceOverlay": _hex(surface_overlay),
        "text": _hex(text),
        "textMuted": _hex(text_muted),
        "border": _hex(border),
        "input": _hex(input_color),
        "focus": _hex(focus),
        "accent": _hex(accent),
        "accentForeground": _hex(accent_fg),
        "secondary": _hex(surface_raised),
        "secondaryForeground": _hex(_ensure_contrast(text, [surface_raised])),
        "muted": _hex(_mix(view, text, 0.06)),
        "mutedForeground": _hex(text_muted),
        "sidebar": _hex(sidebar),
        "sidebarForeground": _hex(sidebar_fg),
        "sidebarMutedForeground": _hex(sidebar_muted),
        "sidebarControlSurface": _hex(sidebar_control),
        "sidebarRowHover": _hex(sidebar_hover),
        "sidebarRowActive": _hex(sidebar_active),
        "sidebarRowSelected": _hex(sidebar_selected),
        "sidebarBorder": _hex(sidebar_border),
        "error": _hex(error),
        "warning": _hex(warning),
        "codeBackground": _hex(code_bg),
        "codeForeground": _hex(code_fg),
        "terminalBackground": _hex(terminal_bg),
        "terminalForeground": _hex(terminal_fg),
        "terminalCursor": _hex(terminal_cursor),
        "terminalSelection": _hex(terminal_selection),
        "terminalScrollbar": _hex(scrollbar),
        "terminalScrollbarHover": _hex(scrollbar_hover),
    }
    theme: dict[str, Any] = {
        "name": "Aura",
        "appearance": "dark" if dark else "light",
        "canvas": palette.window_bg_hex,
        "accent": palette.accent_hex,
        "colors": colors,
    }
    css = T3_APPROVE_BUTTON_CSS + T3_PROJECT_ICON_CSS
    if int(transition_ms) > 0:
        css = _t3_transition_css(transition_ms, flip=flip) + css
    theme["css"] = css
    return theme


def write_t3_theme(
    palette: AdaptivePalette,
    themes_dir: Path,
    *,
    theme_id: str = "aura",
    transition_ms: int = 1500,
    flip: bool = False,
) -> Path | None:
    """Atomically write `<themes_dir>/<theme_id>.json`; None when T3 has no themes dir."""
    if not themes_dir.is_dir():
        return None
    target = themes_dir / f"{_safe_theme_id(theme_id)}.json"
    data = build_t3_theme_dict(palette, transition_ms=transition_ms, flip=flip)
    _atomic_write_text(target, json.dumps(data, indent=2) + "\n")
    return target


def remove_t3_theme(themes_dir: Path, *, theme_id: str = "aura") -> bool:
    """Delete Aura's T3 theme file; True if one was removed."""
    target = themes_dir / f"{_safe_theme_id(theme_id)}.json"
    if target.exists():
        target.unlink()
        return True
    return False


# ---- Obsidian ----


def rgb255_to_hsl(rgb: tuple[int, int, int]) -> tuple[int, int, int]:
    """Convert sRGB 0..255 to (hue 0..360, saturation 0..100, lightness 0..100)."""
    h, lightness, s = colorsys.rgb_to_hls(rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0)
    return (
        min(360, int(round(h * 360.0))),
        int(round(s * 100.0)),
        int(round(lightness * 100.0)),
    )


def _read_json_object(path: Path) -> dict[str, Any] | None:
    """Return the JSON object in `path`, `{}` when absent, None when unreadable/not an object."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _build_obsidian_css(palette: AdaptivePalette, transition_ms: int) -> str:
    scope = "body.theme-dark" if palette.is_dark else "body.theme-light"
    h, s, lightness = rgb255_to_hsl(palette.accent_bg)
    focused = _mix(palette.header_bg, palette.accent_bg, 0.10)
    lines = [
        "/* Managed by Aura - regenerated from the current wallpaper palette. */",
        f"{scope} {{",
        f"  --accent-h: {h};",
        f"  --accent-s: {s}%;",
        f"  --accent-l: {lightness}%;",
        f"  --background-primary: {_hex(palette.view_bg)};",
        f"  --background-primary-alt: {_hex(palette.window_bg)};",
        f"  --background-secondary: {_hex(palette.window_bg)};",
        f"  --background-secondary-alt: {_hex(palette.header_bg)};",
        f"  --titlebar-background: {_hex(palette.header_bg)};",
        f"  --titlebar-background-focused: {_hex(focused)};",
        f"  --ribbon-background: {_hex(palette.window_bg)};",
        "}",
    ]
    css = "\n".join(lines) + "\n"
    if int(transition_ms) > 0:
        css += "\n" + (
            ",\n".join(OBSIDIAN_TRANSITION_SELECTORS)
            + " {\n"
            + f"  transition: background-color {int(transition_ms)}ms linear, "
            + f"border-color {int(transition_ms)}ms linear;\n"
            + "}\n"
        )
    return css


def write_obsidian_snippet(
    palette: AdaptivePalette,
    vault_dir: Path,
    *,
    enable_in_appearance: bool = True,
    transition_ms: int = 1500,
) -> Path | None:
    """Write `.obsidian/snippets/aura.css` (and enable it); None when not an Obsidian vault."""
    obsidian_dir = vault_dir / ".obsidian"
    if not obsidian_dir.is_dir():
        return None
    snippets_dir = obsidian_dir / "snippets"
    snippets_dir.mkdir(parents=True, exist_ok=True)
    target = snippets_dir / f"{OBSIDIAN_SNIPPET_NAME}.css"
    _atomic_write_text(target, _build_obsidian_css(palette, transition_ms))

    if enable_in_appearance:
        appearance_path = obsidian_dir / "appearance.json"
        data = _read_json_object(appearance_path)
        if data is None:
            LOG.warning("Obsidian appearance.json is unreadable; not enabling the Aura snippet")
        else:
            enabled = data.get("enabledCssSnippets")
            snippets = [str(x) for x in enabled] if isinstance(enabled, list) else []
            if OBSIDIAN_SNIPPET_NAME not in snippets:
                snippets.append(OBSIDIAN_SNIPPET_NAME)
            if snippets != enabled:
                data["enabledCssSnippets"] = snippets
                _atomic_write_text(appearance_path, json.dumps(data, indent=2) + "\n")
    return target


def remove_obsidian_snippet(vault_dir: Path) -> bool:
    """Disable and delete Aura's Obsidian snippet; True if anything changed."""
    changed = False
    obsidian_dir = vault_dir / ".obsidian"
    appearance_path = obsidian_dir / "appearance.json"
    data = _read_json_object(appearance_path) if appearance_path.exists() else None
    if data is not None:
        enabled = data.get("enabledCssSnippets")
        if isinstance(enabled, list) and OBSIDIAN_SNIPPET_NAME in enabled:
            data["enabledCssSnippets"] = [x for x in enabled if x != OBSIDIAN_SNIPPET_NAME]
            _atomic_write_text(appearance_path, json.dumps(data, indent=2) + "\n")
            changed = True
    snippet = obsidian_dir / "snippets" / f"{OBSIDIAN_SNIPPET_NAME}.css"
    if snippet.exists():
        snippet.unlink()
        changed = True
    return changed


# ---- Brave managed policy ----


def select_brave_seed_hex(palette: AdaptivePalette, seed: str = "surface") -> str:
    """Colour Brave derives its browser theme from: the accent, or the window surface."""
    return palette.accent_hex if seed == "accent" else palette.window_bg_hex


def brave_policy_status(policy_file: Path) -> dict[str, Any]:
    """Report whether the managed policy file exists, is writable and which colour it holds."""
    exists = policy_file.exists()
    writable = os.access(policy_file if exists else policy_file.parent, os.W_OK)
    current: str | None = None
    if exists:
        data = _read_json_object(policy_file)
        value = (data or {}).get("BrowserThemeColor")
        current = str(value) if value else None
    return {
        "exists": exists,
        "writable": writable,
        "path": str(policy_file),
        "current_color": current,
    }


def _write_policy_json(policy_file: Path, data: dict[str, Any]) -> None:
    """Write policy JSON atomically if the folder is writable, else in place if the file is."""
    text = json.dumps(data, indent=2) + "\n"
    parent = policy_file.parent
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
    if os.access(parent, os.W_OK):
        _atomic_write_text(policy_file, text)
    elif policy_file.exists() and os.access(policy_file, os.W_OK):
        policy_file.write_text(text, encoding="utf-8")
    else:
        raise PermissionError(f"Cannot write Brave policy file: {policy_file}")


def write_brave_policy(
    palette: AdaptivePalette, policy_file: Path, *, seed: str = "surface"
) -> tuple[bool, str]:
    """Set BrowserThemeColor in Brave's managed policy; (ok, hex-or-error), never raises."""
    try:
        data = _read_json_object(policy_file) if policy_file.exists() else {}
        if data is None:
            data = {}
        hex_val = select_brave_seed_hex(palette, seed)
        data["BrowserThemeColor"] = hex_val
        _write_policy_json(policy_file, data)
        return True, hex_val
    except OSError as exc:
        return False, str(exc)


def clear_brave_policy(policy_file: Path) -> bool:
    """Remove only BrowserThemeColor from the policy (the file itself is never deleted)."""
    try:
        if not policy_file.exists():
            return False
        data = _read_json_object(policy_file)
        if not data or "BrowserThemeColor" not in data:
            return False
        data.pop("BrowserThemeColor", None)
        _write_policy_json(policy_file, data)  # an empty dict is written as "{}\n"
        return True
    except OSError as exc:
        LOG.debug("Could not clear Brave policy: %s", exc)
        return False


def is_brave_running() -> bool:
    """True if any process is named brave / brave-browser (scans /proc, no subprocess)."""
    try:
        entries = os.listdir("/proc")
    except OSError:
        return False
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            comm = Path("/proc", entry, "comm").read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if comm in ("brave", "brave-browser"):
            return True
    return False


async def refresh_brave_policy(brave_bin: str = "brave", *, timeout_s: float = 4.0) -> bool:
    """Ask a running Brave to reload platform policy; False if not running or it failed."""
    if not is_brave_running():
        return False
    try:
        proc = await asyncio.create_subprocess_exec(
            brave_bin,
            "--refresh-platform-policy",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as exc:
        LOG.debug("Could not launch %s: %s", brave_bin, exc)
        return False
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout_s)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        return False
    return proc.returncode == 0


# ---- Alacritty ----


def clear_alacritty_theme(target_file: Path) -> Path:
    """Blank Aura's Alacritty import file so `alacritty.toml`'s `import` never warns."""
    target_file.parent.mkdir(parents=True, exist_ok=True)
    target_file.write_text("# Aura Alacritty sync disabled\n", encoding="utf-8")
    return target_file
