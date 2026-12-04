"""Subtle OKLCH color palette generator, WCAG contrast guard, and KDE/GTK/terminal exporters."""

from __future__ import annotations

import json
import logging
import math
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aura.imaging import ImageFeatures

LOG = logging.getLogger(__name__)

RGB255 = tuple[int, int, int]


@dataclass(frozen=True)
class AdaptivePalette:
    """Resolved palette metadata and color tokens generated from a wallpaper."""

    is_dark: bool
    tint_strength: str
    dominant_hue_deg: float
    accent_hue_deg: float
    window_bg: RGB255
    view_bg: RGB255
    header_bg: RGB255
    accent_bg: RGB255
    accent_fg: RGB255
    link_fg: RGB255
    selection_fg: RGB255
    swatches_hex: list[str]
    overrides: dict[tuple[str, str], RGB255]

    @property
    def accent_hex(self) -> str:
        return rgb255_to_hex(self.accent_bg)

    @property
    def window_bg_hex(self) -> str:
        return rgb255_to_hex(self.window_bg)


# ---- Color space conversions (sRGB <-> Linear <-> OKLab <-> OKLCH) ----


def srgb_ch_to_lin(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def lin_ch_to_srgb(c: float) -> float:
    c = max(0.0, min(1.0, c))
    return c * 12.92 if c <= 0.0031308 else 1.055 * (c ** (1.0 / 2.4)) - 0.055


def rgb255_to_oklab(rgb: RGB255) -> tuple[float, float, float]:
    r = srgb_ch_to_lin(rgb[0] / 255.0)
    g = srgb_ch_to_lin(rgb[1] / 255.0)
    b = srgb_ch_to_lin(rgb[2] / 255.0)

    l = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b
    m = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b
    s = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b

    l_ = math.copysign(abs(l) ** (1.0 / 3.0), l)
    m_ = math.copysign(abs(m) ** (1.0 / 3.0), m)
    s_ = math.copysign(abs(s) ** (1.0 / 3.0), s)

    L = 0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_
    a = 1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_
    b_val = 0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_
    return L, a, b_val


def oklab_to_linear_rgb(L: float, a: float, b: float) -> tuple[float, float, float]:
    l_ = L + 0.3963377774 * a + 0.2158037573 * b
    m_ = L - 0.1055613458 * a - 0.0638541728 * b
    s_ = L - 0.0894841775 * a - 1.2914855480 * b

    l = l_ * l_ * l_
    m = m_ * m_ * m_
    s = s_ * s_ * s_

    r = +4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s
    g = -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s
    b_ch = -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s
    return r, g, b_ch


def rgb255_to_oklch(rgb: RGB255) -> tuple[float, float, float]:
    L, a, b = rgb255_to_oklab(rgb)
    C = math.hypot(a, b)
    H = (math.degrees(math.atan2(b, a)) + 360.0) % 360.0
    return L, C, H


def oklch_to_rgb255(L: float, C: float, H_deg: float) -> RGB255:
    """Convert OKLCH to sRGB 0..255 with perceptual chroma-reduction gamut clipping."""
    L = max(0.0, min(1.0, L))
    C = max(0.0, C)
    h_rad = math.radians(H_deg % 360.0)
    cos_h = math.cos(h_rad)
    sin_h = math.sin(h_rad)

    def in_gamut(c_val: float) -> tuple[bool, tuple[float, float, float]]:
        lin = oklab_to_linear_rgb(L, c_val * cos_h, c_val * sin_h)
        ok = all(-1e-4 <= ch <= 1.0001 for ch in lin)
        return ok, lin

    ok, lin = in_gamut(C)
    if not ok:
        lo, hi = 0.0, C
        for _ in range(18):
            mid = 0.5 * (lo + hi)
            mid_ok, _ = in_gamut(mid)
            if mid_ok:
                lo = mid
            else:
                hi = mid
        _, lin = in_gamut(lo)

    return (
        int(round(lin_ch_to_srgb(lin[0]) * 255)),
        int(round(lin_ch_to_srgb(lin[1]) * 255)),
        int(round(lin_ch_to_srgb(lin[2]) * 255)),
    )


def relative_luminance(rgb: RGB255) -> float:
    r = srgb_ch_to_lin(rgb[0] / 255.0)
    g = srgb_ch_to_lin(rgb[1] / 255.0)
    b = srgb_ch_to_lin(rgb[2] / 255.0)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(c1: RGB255, c2: RGB255) -> float:
    l1 = relative_luminance(c1)
    l2 = relative_luminance(c2)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def rgb255_to_hex(rgb: RGB255) -> str:
    return f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"


def _parse_rgb(val: str) -> RGB255 | None:
    parts = [p.strip() for p in val.split(",")]
    if len(parts) != 3:
        return None
    try:
        r, g, b = int(parts[0]), int(parts[1]), int(parts[2])
        if 0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255:
            return (r, g, b)
    except ValueError:
        return None
    return None


def parse_kde_colors_file(path: Path) -> dict[str, dict[str, str]]:
    """Parse a KDE .colors INI file while preserving nested headers like [Colors:Header][Inactive]."""
    sections: dict[str, dict[str, str]] = {}
    current_section: str | None = None
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith(";"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            current_section = stripped
            sections.setdefault(current_section, {})
            continue
        if "=" in stripped and current_section is not None:
            k, v = stripped.split("=", 1)
            sections[current_section][k.strip()] = v.strip()
    return sections


def _adjust_lightness_for_contrast(
    target_L: float,
    chroma: float,
    hue_deg: float,
    bg_rgb: RGB255,
    min_ratio: float,
    prefer_lighter: bool,
) -> RGB255:
    """Adjust OKLCH lightness L along constant hue/chroma to satisfy WCAG contrast."""
    rgb = oklch_to_rgb255(target_L, chroma, hue_deg)
    if contrast_ratio(rgb, bg_rgb) >= min_ratio:
        return rgb

    step = 0.02 if prefer_lighter else -0.02
    L = target_L
    for _ in range(45):
        L = max(0.05, min(0.97, L + step))
        cand = oklch_to_rgb255(L, chroma, hue_deg)
        if contrast_ratio(cand, bg_rgb) >= min_ratio:
            return cand
        if (prefer_lighter and L >= 0.96) or (not prefer_lighter and L <= 0.06):
            break

    # Last-resort polarity flip if contrast was unreachable in preferred direction
    fallback_L = 0.90 if relative_luminance(bg_rgb) < 0.35 else 0.25
    return oklch_to_rgb255(fallback_L, min(chroma, 0.09), hue_deg)


def _nudge_hue(base_hue: float, target_hue: float, max_deg: float) -> float:
    diff = ((target_hue - base_hue + 540.0) % 360.0) - 180.0
    delta = max(-max_deg, min(max_deg, diff))
    return (base_hue + delta + 360.0) % 360.0


_MOOD_WARM_HUE_DEG = 48.0
_MOOD_COOL_HUE_DEG = 225.0
_MOOD_DOM_MAX_DEG = 18.0
_MOOD_ACC_MAX_DEG = 28.0
_MOOD_CHROMA_MAX_DELTA = 0.015


def _mood_num(bias: dict[str, Any], key: str, lo: float, hi: float) -> float | None:
    """Read a finite numeric mood field clamped to [lo, hi]; None if absent/invalid."""
    raw = bias.get(key)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return max(lo, min(hi, val))


def _apply_mood_bias(
    mood_bias: dict[str, Any],
    *,
    strength: str,
    dom_hue: float,
    acc_hue: float,
    accent_chroma: float,
    surface_blend: float,
) -> tuple[float, float, float, float]:
    """Gently steer hues/accent chroma/tint wash from a music mood without touching safety caps.

    Returns (dom_hue, acc_hue, accent_chroma, surface_blend). Contrast guards and the per-strength
    ``surface_chroma_cap`` are applied downstream and are never relaxed here.
    """
    hue_bias = _mood_num(mood_bias, "hue_bias_deg", -1e6, 1e6)
    warmth = _mood_num(mood_bias, "warmth", 0.0, 1.0)
    warmth_bias = _mood_num(mood_bias, "warmth_bias", -0.5, 0.5)
    energy = _mood_num(mood_bias, "energy", 0.0, 1.0)
    energy_bias = _mood_num(mood_bias, "energy_bias", -0.5, 0.5)
    tint_boost = _mood_num(mood_bias, "tint_boost", -0.5, 0.5)

    # ---- Hue nudge toward the mood target (circular, bounded) ----
    target_hue: float | None = None
    weight = 0.0
    if hue_bias is not None:
        target_hue = hue_bias % 360.0
        weight = 0.8
    elif warmth is not None or warmth_bias is not None:
        signal = ((warmth if warmth is not None else 0.5) - 0.5) + (warmth_bias or 0.0)
        if abs(signal) >= 0.02:
            target_hue = _MOOD_WARM_HUE_DEG if signal > 0 else _MOOD_COOL_HUE_DEG
            weight = min(1.0, abs(signal) * 2.0)
    if target_hue is not None and weight > 0.0:
        dom_hue = _nudge_hue(dom_hue, target_hue, _MOOD_DOM_MAX_DEG * weight)
        acc_hue = _nudge_hue(acc_hue, target_hue, _MOOD_ACC_MAX_DEG * weight)

    if strength == "off":
        # Keep neutral surfaces pure Breeze and accent chroma fixed when tinting is off.
        return dom_hue, acc_hue, accent_chroma, surface_blend

    # ---- Accent chroma: energetic music is a touch more vivid, calm a touch softer ----
    if energy is not None or energy_bias is not None:
        e_signal = ((energy if energy is not None else 0.5) - 0.5) + (energy_bias or 0.0)
        delta = max(-_MOOD_CHROMA_MAX_DELTA, min(_MOOD_CHROMA_MAX_DELTA, e_signal * _MOOD_CHROMA_MAX_DELTA))
        lo_c, hi_c = (0.105, 0.145) if strength == "balanced" else (0.095, 0.125)
        accent_chroma = max(lo_c, min(hi_c, accent_chroma + delta))

    # ---- Surface wash intensity (cap is untouched; blend can never exceed 1.0) ----
    if tint_boost is not None:
        surface_blend = max(0.0, min(1.0, surface_blend * (1.0 + 0.4 * tint_boost)))

    return dom_hue, acc_hue, accent_chroma, surface_blend


def find_color_scheme_path(scheme_name: str, extra_dirs: list[Path] | None = None) -> Path | None:
    candidates = list(extra_dirs or []) + [
        Path.home() / ".local" / "share" / "color-schemes",
        Path("/usr/share/color-schemes"),
    ]
    for directory in candidates:
        candidate = directory / f"{scheme_name}.colors"
        if candidate.exists():
            return candidate
    return None


def generate_palette(
    features: ImageFeatures,
    *,
    is_dark: bool,
    tint_strength: str = "subtle",
    dark_template_path: Path | None = None,
    light_template_path: Path | None = None,
    mood_bias: dict[str, Any] | None = None,
) -> AdaptivePalette:
    """Generate a subtle, WCAG-contrast-safe KDE palette anchored to Breeze Dark/Light.

    ``mood_bias`` optionally applies a gentle live-music nudge (hue, accent chroma, tint wash);
    ``None`` or an empty dict leaves output identical to the wallpaper-only palette.
    """
    strength = tint_strength if tint_strength in ("off", "subtle", "balanced") else "subtle"
    template_path = (
        dark_template_path or Path("/usr/share/color-schemes/BreezeDark.colors")
        if is_dark
        else light_template_path or Path("/usr/share/color-schemes/BreezeLight.colors")
    )
    if not template_path.exists():
        raise FileNotFoundError(f"KDE base color scheme missing: {template_path}")

    parsed = parse_kde_colors_file(template_path)

    if strength == "off":
        surface_chroma_cap = 0.0
        accent_chroma = 0.105
        surface_blend = 0.0
    elif strength == "balanced":
        surface_chroma_cap = 0.024 if is_dark else 0.018
        accent_chroma = max(0.11, min(0.145, features.accent_chroma + 0.015))
        surface_blend = 1.0
    else:  # "subtle" (default)
        surface_chroma_cap = 0.014 if is_dark else 0.011
        accent_chroma = max(0.095, min(0.125, features.accent_chroma))
        surface_blend = 0.85

    dom_hue = features.dominant_hue_deg
    acc_hue = features.accent_hue_deg

    if mood_bias:
        dom_hue, acc_hue, accent_chroma, surface_blend = _apply_mood_bias(
            mood_bias,
            strength=strength,
            dom_hue=dom_hue,
            acc_hue=acc_hue,
            accent_chroma=accent_chroma,
            surface_blend=surface_blend,
        )

    overrides: dict[tuple[str, str], RGB255] = {}

    neutral_sections = (
        "[Colors:Window]",
        "[Colors:View]",
        "[Colors:Header]",
        "[Colors:Header][Inactive]",
        "[Colors:Tooltip]",
        "[Colors:Complementary]",
    )
    neutral_keys = ("BackgroundNormal", "BackgroundAlternate")

    def tint_neutral(base_rgb: RGB255, weight: float = 1.0) -> RGB255:
        if surface_chroma_cap <= 0.0:
            return base_rgb
        L, base_C, _ = rgb255_to_oklch(base_rgb)
        if L >= 0.992 or L <= 0.02:
            return base_rgb
        target_C = min(
            surface_chroma_cap,
            max(base_C * 0.65, surface_chroma_cap * surface_blend * weight),
        )
        return oklch_to_rgb255(L, target_C, dom_hue)

    for sec in neutral_sections:
        sec_data = parsed.get(sec, {})
        for key in neutral_keys:
            if key in sec_data:
                base_rgb = _parse_rgb(sec_data[key])
                if base_rgb is not None:
                    weight = 0.7 if sec == "[Colors:View]" else 1.0
                    overrides[(sec, key)] = tint_neutral(base_rgb, weight=weight)

    # Button background normal is neutral; alternate is subtle accent wash
    if "BackgroundNormal" in parsed.get("[Colors:Button]", {}):
        b_norm = _parse_rgb(parsed["[Colors:Button]"]["BackgroundNormal"])
        if b_norm is not None:
            overrides[("[Colors:Button]", "BackgroundNormal")] = tint_neutral(b_norm, weight=0.9)

    # WM titlebar backgrounds
    for wm_key in ("activeBackground", "inactiveBackground"):
        if wm_key in parsed.get("[WM]", {}):
            wm_rgb = _parse_rgb(parsed["[WM]"][wm_key])
            if wm_rgb is not None:
                overrides[("[WM]", wm_key)] = tint_neutral(wm_rgb, weight=0.95)
    if not is_dark:
        for wm_key in ("activeBlend", "inactiveBlend"):
            if wm_key in parsed.get("[WM]", {}):
                wm_rgb = _parse_rgb(parsed["[WM]"][wm_key])
                if wm_rgb is not None:
                    overrides[("[WM]", wm_key)] = tint_neutral(wm_rgb, weight=0.95)

    window_bg = overrides.get(
        ("[Colors:Window]", "BackgroundNormal"),
        _parse_rgb(parsed["[Colors:Window]"]["BackgroundNormal"]) or ((32, 35, 38) if is_dark else (239, 240, 241)),
    )
    view_bg = overrides.get(
        ("[Colors:View]", "BackgroundNormal"),
        _parse_rgb(parsed["[Colors:View]"]["BackgroundNormal"]) or ((20, 22, 24) if is_dark else (255, 255, 255)),
    )
    header_bg = overrides.get(
        ("[Colors:Header]", "BackgroundNormal"),
        _parse_rgb(parsed["[Colors:Header]"]["BackgroundNormal"]) or window_bg,
    )

    # Compute WCAG-safe foreground & selection accents
    prefer_lighter_on_bg = is_dark
    fg_accent = _adjust_lightness_for_contrast(
        0.72 if is_dark else 0.52,
        accent_chroma,
        acc_hue,
        window_bg,
        min_ratio=4.5,
        prefer_lighter=prefer_lighter_on_bg,
    )
    # Also verify against view_bg
    if contrast_ratio(fg_accent, view_bg) < 4.5:
        fg_accent = _adjust_lightness_for_contrast(
            0.74 if is_dark else 0.48,
            accent_chroma,
            acc_hue,
            view_bg,
            min_ratio=4.5,
            prefer_lighter=prefer_lighter_on_bg,
        )

    link_fg = _adjust_lightness_for_contrast(
        0.69 if is_dark else 0.48,
        min(0.145, accent_chroma + 0.01),
        acc_hue,
        view_bg,
        min_ratio=4.5,
        prefer_lighter=prefer_lighter_on_bg,
    )

    sel_fg_base = _parse_rgb(parsed.get("[Colors:Selection]", {}).get("ForegroundNormal", "255,255,255")) or (255, 255, 255)
    # Keep crisp white selection text and ensure selection fill achieves >= 4.5 contrast
    selection_fg = (252, 252, 252) if is_dark else (255, 255, 255)
    selection_bg = _adjust_lightness_for_contrast(
        0.54 if is_dark else 0.52,
        min(0.14, accent_chroma),
        acc_hue,
        selection_fg,
        min_ratio=4.5,
        prefer_lighter=False,
    )
    # Also compute muted alternate background for Selection & Button
    sel_alt_L = 0.36 if is_dark else 0.84
    sel_alt_C = 0.065 if is_dark else 0.05
    sel_alt_bg = oklch_to_rgb255(sel_alt_L, sel_alt_C, acc_hue)

    color_sections = (
        "[Colors:Button]",
        "[Colors:Complementary]",
        "[Colors:Header]",
        "[Colors:Header][Inactive]",
        "[Colors:Selection]",
        "[Colors:Tooltip]",
        "[Colors:View]",
        "[Colors:Window]",
    )
    for sec in color_sections:
        sec_data = parsed.get(sec, {})
        if "DecorationFocus" in sec_data:
            overrides[(sec, "DecorationFocus")] = fg_accent if sec != "[Colors:Selection]" else selection_bg
        if "DecorationHover" in sec_data:
            overrides[(sec, "DecorationHover")] = fg_accent if sec != "[Colors:Selection]" else selection_bg
        if "ForegroundActive" in sec_data:
            if sec == "[Colors:Selection]":
                overrides[(sec, "ForegroundActive")] = selection_fg
            else:
                overrides[(sec, "ForegroundActive")] = fg_accent
        if "ForegroundLink" in sec_data and sec != "[Colors:Selection]":
            overrides[(sec, "ForegroundLink")] = link_fg

        # Semantic colors: keep anchored with tiny <= 8 deg harmonization
        for sem_key in ("ForegroundNegative", "ForegroundPositive", "ForegroundNeutral"):
            if sem_key in sec_data and sec != "[Colors:Selection]":
                base_sem = _parse_rgb(sec_data[sem_key])
                if base_sem is not None:
                    sL, sC, sH = rgb255_to_oklch(base_sem)
                    nudged_H = _nudge_hue(sH, acc_hue, 8.0)
                    overrides[(sec, sem_key)] = oklch_to_rgb255(sL, sC, nudged_H)

    overrides[("[Colors:Selection]", "BackgroundNormal")] = selection_bg
    overrides[("[Colors:Selection]", "BackgroundAlternate")] = sel_alt_bg
    overrides[("[Colors:Selection]", "ForegroundNormal")] = selection_fg
    overrides[("[Colors:Button]", "BackgroundAlternate")] = sel_alt_bg

    # Selection link needs contrast against selection_bg
    sel_link_base = _parse_rgb(parsed.get("[Colors:Selection]", {}).get("ForegroundLink", "253,188,75")) or (253, 188, 75)
    if contrast_ratio(sel_link_base, selection_bg) < 3.5:
        overrides[("[Colors:Selection]", "ForegroundLink")] = selection_fg

    return AdaptivePalette(
        is_dark=is_dark,
        tint_strength=strength,
        dominant_hue_deg=dom_hue,
        accent_hue_deg=acc_hue,
        window_bg=window_bg,
        view_bg=view_bg,
        header_bg=header_bg,
        accent_bg=selection_bg,
        accent_fg=fg_accent,
        link_fg=link_fg,
        selection_fg=selection_fg,
        swatches_hex=features.swatches_hex,
        overrides=overrides,
    )


def ease_in_out_sine(t: float) -> float:
    """Return smooth sinusoidal ease-in-out factor for t in [0, 1]."""
    x = max(0.0, min(1.0, float(t)))
    return 0.5 * (1.0 - math.cos(math.pi * x))


def _interpolate_hue_deg(h1: float, h2: float, t: float) -> float:
    dh = ((h2 - h1 + 540.0) % 360.0) - 180.0
    return (h1 + dh * t + 360.0) % 360.0


def interpolate_rgb255_oklch(c1: RGB255, c2: RGB255, t: float) -> RGB255:
    """Interpolate two sRGB colors perceptually via OKLCH/OKLab."""
    x = max(0.0, min(1.0, float(t)))
    if x <= 0.0 or c1 == c2:
        return c1
    if x >= 1.0:
        return c2

    L1, a1, b1 = rgb255_to_oklab(c1)
    L2, a2, b2 = rgb255_to_oklab(c2)
    C1 = math.hypot(a1, b1)
    C2 = math.hypot(a2, b2)

    if C1 < 0.004 or C2 < 0.004:
        L = L1 + (L2 - L1) * x
        a = a1 + (a2 - a1) * x
        b = b1 + (b2 - b1) * x
        C = math.hypot(a, b)
        H = (math.degrees(math.atan2(b, a)) + 360.0) % 360.0
        return oklch_to_rgb255(L, C, H)

    L = L1 + (L2 - L1) * x
    C = C1 + (C2 - C1) * x
    H1 = (math.degrees(math.atan2(b1, a1)) + 360.0) % 360.0
    H2 = (math.degrees(math.atan2(b2, a2)) + 360.0) % 360.0
    H = _interpolate_hue_deg(H1, H2, x)
    return oklch_to_rgb255(L, C, H)


def palette_distance(a: AdaptivePalette, b: AdaptivePalette) -> float:
    """Return max RGB channel delta across primary palette tokens (255 on polarity change)."""
    if a.is_dark != b.is_dark:
        return 255.0
    pairs = (
        (a.window_bg, b.window_bg),
        (a.view_bg, b.view_bg),
        (a.header_bg, b.header_bg),
        (a.accent_bg, b.accent_bg),
        (a.accent_fg, b.accent_fg),
    )
    max_delta = 0.0
    for c1, c2 in pairs:
        for ch1, ch2 in zip(c1, c2):
            diff = abs(ch1 - ch2)
            if diff > max_delta:
                max_delta = float(diff)
    return max_delta


def interpolate_palette(
    start: AdaptivePalette, end: AdaptivePalette, t: float
) -> AdaptivePalette:
    """Perceptually interpolate two same-polarity AdaptivePalette snapshots at fraction t."""
    x = max(0.0, min(1.0, float(t)))
    if x <= 0.0:
        return start
    if x >= 1.0 or start.is_dark != end.is_dark:
        return end

    all_keys = set(start.overrides) | set(end.overrides)
    blended_overrides: dict[tuple[str, str], RGB255] = {}
    for key in all_keys:
        c1 = start.overrides.get(key)
        c2 = end.overrides.get(key)
        if c1 is not None and c2 is not None:
            blended_overrides[key] = interpolate_rgb255_oklch(c1, c2, x)
        elif c2 is not None:
            blended_overrides[key] = c2
        elif c1 is not None:
            blended_overrides[key] = c1

    return AdaptivePalette(
        is_dark=end.is_dark,
        tint_strength=end.tint_strength,
        dominant_hue_deg=_interpolate_hue_deg(start.dominant_hue_deg, end.dominant_hue_deg, x),
        accent_hue_deg=_interpolate_hue_deg(start.accent_hue_deg, end.accent_hue_deg, x),
        window_bg=interpolate_rgb255_oklch(start.window_bg, end.window_bg, x),
        view_bg=interpolate_rgb255_oklch(start.view_bg, end.view_bg, x),
        header_bg=interpolate_rgb255_oklch(start.header_bg, end.header_bg, x),
        accent_bg=interpolate_rgb255_oklch(start.accent_bg, end.accent_bg, x),
        accent_fg=interpolate_rgb255_oklch(start.accent_fg, end.accent_fg, x),
        link_fg=interpolate_rgb255_oklch(start.link_fg, end.link_fg, x),
        selection_fg=interpolate_rgb255_oklch(start.selection_fg, end.selection_fg, x),
        swatches_hex=end.swatches_hex,
        overrides=blended_overrides,
    )


def render_kde_colors(
    template_path: Path,
    palette: AdaptivePalette,
    scheme_name: str,
    display_name: str,
) -> str:
    """Render a valid KDE .colors INI file preserving section ordering and [Header][Inactive] blocks."""
    out_lines: list[str] = []
    current_section: str | None = None
    seen_general_keys: set[str] = set()

    for raw_line in template_path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            current_section = stripped
            out_lines.append(stripped)
            continue

        if "=" in stripped and current_section is not None and not stripped.startswith("#"):
            key, val = stripped.split("=", 1)
            k = key.strip()
            if current_section == "[General]":
                if k.startswith("Name["):
                    continue
                if k == "ColorScheme":
                    out_lines.append(f"ColorScheme={scheme_name}")
                    seen_general_keys.add("ColorScheme")
                    continue
                if k == "Name":
                    out_lines.append(f"Name={display_name}")
                    seen_general_keys.add("Name")
                    continue

            override_rgb = palette.overrides.get((current_section, k))
            if override_rgb is not None:
                out_lines.append(f"{k}={override_rgb[0]},{override_rgb[1]},{override_rgb[2]}")
                continue

        out_lines.append(raw_line)

    out_lines.append("")
    return "\n".join(out_lines)


def write_gtk4_accent_css(palette: AdaptivePalette, gtk4_dir: Path) -> Path:
    """Write standalone aura-accent.css and safely import it from gtk.css without clobbering."""
    gtk4_dir.mkdir(parents=True, exist_ok=True)
    accent_file = gtk4_dir / "aura-accent.css"
    css_body = (
        "/* Managed by Aura — subtle wallpaper-matched accent */\n"
        f"@define-color accent_bg_color {palette.accent_hex};\n"
        f"@define-color accent_color {rgb255_to_hex(palette.accent_fg)};\n"
        f"@define-color accent_fg_color {rgb255_to_hex(palette.selection_fg)};\n"
    )
    accent_file.write_text(css_body, encoding="utf-8")

    gtk_css = gtk4_dir / "gtk.css"
    import_line = '@import url("aura-accent.css"); /* aura-managed */'
    if gtk_css.exists():
        existing = gtk_css.read_text(encoding="utf-8")
        if "aura-accent.css" not in existing:
            sep = "" if (not existing or existing.endswith("\n")) else "\n"
            gtk_css.write_text(f"{existing}{sep}{import_line}\n", encoding="utf-8")
    else:
        gtk_css.write_text(f"{import_line}\n", encoding="utf-8")
    return accent_file


def remove_gtk4_accent_import(gtk4_dir: Path) -> None:
    """Cleanly remove Aura's import line from gtk.css and delete aura-accent.css."""
    accent_file = gtk4_dir / "aura-accent.css"
    if accent_file.exists():
        accent_file.unlink()
    gtk_css = gtk4_dir / "gtk.css"
    if gtk_css.exists():
        lines = [
            ln
            for ln in gtk_css.read_text(encoding="utf-8").splitlines()
            if "aura-accent.css" not in ln
        ]
        if lines:
            gtk_css.write_text("\n".join(lines) + "\n", encoding="utf-8")
        else:
            gtk_css.unlink()


def write_alacritty_theme(palette: AdaptivePalette, target_file: Path) -> Path:
    """Write an importable Alacritty TOML color snippet matching Aura's palette."""
    target_file.parent.mkdir(parents=True, exist_ok=True)
    fg = "#fcfcfc" if palette.is_dark else "#232629"
    content = (
        "# Managed by Aura — import in ~/.config/alacritty/alacritty.toml\n"
        "[colors.primary]\n"
        f'background = "{palette.window_bg_hex}"\n'
        f'foreground = "{fg}"\n'
        "\n[colors.cursor]\n"
        f'cursor = "{palette.accent_hex}"\n'
        "\n[colors.selection]\n"
        f'background = "{palette.accent_hex}"\n'
        f'text = "{rgb255_to_hex(palette.selection_fg)}"\n'
    )
    target_file.write_text(content, encoding="utf-8")
    return target_file


def write_konsole_scheme(palette: AdaptivePalette, konsole_dir: Path) -> Path:
    """Write a Konsole .colorscheme file matching Aura's current dark/light background & accent."""
    konsole_dir.mkdir(parents=True, exist_ok=True)
    target = konsole_dir / "AuraDynamic.colorscheme"
    bg = palette.view_bg
    fg = (252, 252, 252) if palette.is_dark else (35, 38, 41)
    acc = palette.accent_fg
    lines = [
        "[Background]",
        f"Color={bg[0]},{bg[1]},{bg[2]}",
        "",
        "[BackgroundIntense]",
        f"Color={palette.window_bg[0]},{palette.window_bg[1]},{palette.window_bg[2]}",
        "",
        "[Foreground]",
        f"Color={fg[0]},{fg[1]},{fg[2]}",
        "",
        "[ForegroundIntense]",
        f"Color={acc[0]},{acc[1]},{acc[2]}",
        "",
        "[General]",
        "Description=Aura Dynamic",
        "Opacity=0.95",
        "",
    ]
    target.write_text("\n".join(lines), encoding="utf-8")
    return target


def run_user_hooks(hooks_dir: Path, payload: dict[str, Any], timeout_s: float = 5.0) -> None:
    """Run executable user hook scripts in hooks.d with JSON metadata on stdin."""
    if not hooks_dir.exists():
        return
    encoded = json.dumps(payload).encode("utf-8")
    for script in sorted(hooks_dir.iterdir()):
        if not script.is_file() or not (script.stat().st_mode & 0o111):
            continue
        try:
            subprocess.run(
                [str(script)],
                input=encoded,
                timeout=timeout_s,
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            LOG.warning("User hook %s failed: %s", script.name, exc)
