"""Configuration loading, validation, and TOML serialization for Aura."""

from __future__ import annotations

import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from aura.paths import ensure_dirs, get_paths

VALID_TINT_STRENGTHS = ("off", "subtle", "balanced")
VALID_SOLAR_MODES = ("auto", "light", "dark")
# "off": no colour drift; "fast": one ~20s drift to each new wallpaper; "continuous": after that
# drift, keep easing toward the predicted next wallpaper's palette until the next rotation.
VALID_DRIFT_MODES = ("off", "fast", "continuous")
VALID_BRAVE_SEEDS = ("surface", "accent")
# Empty: no vault is themed until the user names one (Configure, or obsidian_vault_path).
DEFAULT_OBSIDIAN_VAULT_PATH = ""


def default_local_ai_dir() -> str:
    """`<data folder>/local-model`, written with `~` so the config stays portable."""
    path = get_paths().data_dir / "local-model"
    try:
        return "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        return str(path)


# How often an AI wallpaper gets one grounded imaginative touch (see aura/art_director.py).
VALID_IMAGINATION_LEVELS = ("never", "sometimes", "often")
# Keys of aura.ai_image.LOCAL_MODELS (kept here so the config does not import the generators).
# "auto" alternates the heavier models and learns from votes which one to use (aura.model_chooser).
VALID_LOCAL_AI_MODELS = ("z-image-turbo", "krea2-turbo", "ernie-image-turbo", "auto")
VALID_MUSIC_SENSITIVITIES = ("calm", "smooth", "reactive")
VALID_OVERNIGHT_MODES = ("off", "auto", "fixed")


@dataclass
class AuraConfig:
    """User-configurable runtime parameters for the Aura daemon and UI."""

    interval_minutes: int = 15
    fade_duration_ms: int = 1800
    smooth_theme_transition: bool = True
    theme_drift_seconds: int = 20
    theme_drift_mode: str = "fast"
    continuous_drift_step_seconds: int = 20
    catchup_drift_seconds: int = 300
    brave_drift_step_seconds: int = 45
    tint_strength: str = "subtle"
    solar_mode: str = "auto"
    fallback_lat: float = 43.65
    fallback_lon: float = -79.38
    dark_base_scheme: str = "BreezeDark"
    light_base_scheme: str = "BreezeLight"
    use_custom_fade_plugin: bool = True
    sync_gtk4_accent: bool = True
    sync_alacritty: bool = False
    sync_konsole: bool = False
    sync_brave: bool = False
    brave_theme_seed: str = "surface"
    sync_t3: bool = False
    t3_fallback_theme: str = "omarchy"
    sync_obsidian: bool = False
    obsidian_vault_path: str = DEFAULT_OBSIDIAN_VAULT_PATH
    ollama_enabled: bool = True
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen3.5:9b"
    ollama_keep_alive: str = "30s"
    prefetch_target: int = 5
    cache_max_mb: int = 500
    replay_p_max: float = 0.35
    replay_k: float = 6.0
    replay_alpha: float = 0.8
    replay_cooldown_hours: float = 48.0
    replay_cooldown_min_seq: int = 18
    replay_ramp_days: float = 14.0
    pause_on_fullscreen: bool = True
    pause_on_low_battery_pct: int = 20
    api_port: int = 49731
    local_wallpaper_dirs: list[str] = field(
        default_factory=lambda: ["~/Pictures/Wallpapers"]
    )
    enabled_providers: list[str] = field(
        default_factory=lambda: [
            "wallhaven",
            "openverse",
            "unsplash",
            "pexels",
            "pixabay",
            "wikimedia",
            "local",
        ]
    )
    llm_provider: str = "gemini"
    llm_gemini_model: str = "gemini-3-flash-preview"
    llm_anthropic_model: str = "claude-haiku-5-5"
    llm_openai_model: str = "gpt-4.1-mini"
    llm_openai_base_url: str = "https://api.openai.com/v1"
    vision_vetting_enabled: bool = True
    ai_wallpapers_enabled: bool = False
    ai_wallpaper_model: str = "gemini-3.1-flash-image"
    ai_wallpaper_ratio: float = 0.35
    # AI wallpapers kept ready for the active theme's current light, so flipping through quickly
    # never runs out (Cole, 2026-12-04). Photos are fetched alongside as before.
    ai_ready_min: int = 4
    # Cloudflare Workers AI image generation (the API token lives in KWallet as provider "cloudflare").
    cloudflare_account_id: str = ""
    # Local Z-Image Turbo fallback via stable-diffusion.cpp; only runs on AC power.
    local_ai_enabled: bool = True
    local_ai_dir: str = field(default_factory=lambda: default_local_ai_dir())
    local_ai_model: str = "z-image-turbo"
    ai_imagination: str = "sometimes"
    # Full-size AI wallpapers the local model draws overnight, while the session is locked and the
    # computer idle on AC power (aura/overnight.py); 'auto' predicts from history, 'fixed' draws
    # overnight_ai_count, 'off' disables it. Hours are local time.
    overnight_ai_mode: str = "auto"
    overnight_ai_count: int = 4
    overnight_start_hour: int = 1
    overnight_end_hour: int = 6
    overnight_reflect_enabled: bool = True
    overnight_reflect_model: str = "gemma4:26b"
    music_enabled: bool = True
    music_sources_apps: bool = True
    music_sources_web_music: bool = True
    music_sources_youtube: bool = True
    music_pipewire_dsp: bool = True
    music_shift_sensitivity: str = "smooth"
    music_settle_seconds: int = 15
    music_pause_grace_minutes: int = 15
    music_override_solar: bool = False
    spotify_client_id: str = ""

    def normalize(self) -> AuraConfig:
        """Clamp and normalize enum and numeric fields to safe bounds."""
        if self.tint_strength not in VALID_TINT_STRENGTHS:
            self.tint_strength = "subtle"
        self.local_ai_model = str(self.local_ai_model or "").strip().lower()
        if self.local_ai_model not in VALID_LOCAL_AI_MODELS:
            self.local_ai_model = "z-image-turbo"
        self.ai_imagination = str(self.ai_imagination or "").strip().lower()
        if self.ai_imagination not in VALID_IMAGINATION_LEVELS:
            self.ai_imagination = "sometimes"
        self.overnight_ai_mode = str(self.overnight_ai_mode or "").strip().lower()
        if self.overnight_ai_mode not in VALID_OVERNIGHT_MODES:
            self.overnight_ai_mode = "auto"
        self.overnight_ai_count = max(0, min(24, int(self.overnight_ai_count)))
        if self.overnight_ai_mode == "fixed" and self.overnight_ai_count <= 0:
            self.overnight_ai_mode = "off"
        self.overnight_start_hour = int(self.overnight_start_hour) % 24
        self.overnight_end_hour = int(self.overnight_end_hour) % 24
        self.overnight_reflect_enabled = bool(self.overnight_reflect_enabled)
        if not isinstance(self.overnight_reflect_model, str) or not self.overnight_reflect_model.strip():
            self.overnight_reflect_model = "gemma4:26b"
        else:
            self.overnight_reflect_model = self.overnight_reflect_model.strip()
        if self.solar_mode not in VALID_SOLAR_MODES:
            self.solar_mode = "auto"
        valid_llm_providers = ("auto", "gemini", "anthropic", "openai", "ollama")
        if self.llm_provider not in valid_llm_providers:
            self.llm_provider = "gemini"
        if not isinstance(self.llm_gemini_model, str) or not self.llm_gemini_model.strip():
            self.llm_gemini_model = "gemini-3-flash-preview"
        else:
            self.llm_gemini_model = self.llm_gemini_model.strip()
        if not isinstance(self.llm_anthropic_model, str) or not self.llm_anthropic_model.strip():
            self.llm_anthropic_model = "claude-haiku-5-5"
        else:
            self.llm_anthropic_model = self.llm_anthropic_model.strip()
        if not isinstance(self.llm_openai_model, str) or not self.llm_openai_model.strip():
            self.llm_openai_model = "gpt-4.1-mini"
        else:
            self.llm_openai_model = self.llm_openai_model.strip()
        if not isinstance(self.llm_openai_base_url, str) or not self.llm_openai_base_url.strip():
            self.llm_openai_base_url = "https://api.openai.com/v1"
        else:
            self.llm_openai_base_url = self.llm_openai_base_url.strip().rstrip("/")
        self.vision_vetting_enabled = bool(self.vision_vetting_enabled)
        self.ai_wallpapers_enabled = bool(self.ai_wallpapers_enabled)
        if not isinstance(self.ai_wallpaper_model, str) or not self.ai_wallpaper_model.strip():
            self.ai_wallpaper_model = "gemini-3.1-flash-image"
        else:
            self.ai_wallpaper_model = self.ai_wallpaper_model.strip()
        self.ai_wallpaper_ratio = max(0.0, min(1.0, float(self.ai_wallpaper_ratio)))
        self.ai_ready_min = max(0, min(12, int(self.ai_ready_min)))
        self.cloudflare_account_id = "".join(
            ch for ch in str(self.cloudflare_account_id or "") if ch.isalnum()
        )[:64]
        self.local_ai_enabled = bool(self.local_ai_enabled)
        if not isinstance(self.local_ai_dir, str) or not self.local_ai_dir.strip():
            self.local_ai_dir = default_local_ai_dir()
        else:
            self.local_ai_dir = self.local_ai_dir.strip()
        self.interval_minutes = max(1, min(1440, int(self.interval_minutes)))
        self.fade_duration_ms = max(100, min(10000, int(self.fade_duration_ms)))
        self.smooth_theme_transition = bool(self.smooth_theme_transition)
        self.theme_drift_seconds = max(5, min(60, int(self.theme_drift_seconds)))
        self.theme_drift_mode = str(self.theme_drift_mode or "").strip().lower()
        if self.theme_drift_mode not in VALID_DRIFT_MODES:
            self.theme_drift_mode = "fast"
        self.smooth_theme_transition = self.theme_drift_mode != "off"
        self.continuous_drift_step_seconds = max(10, min(120, int(self.continuous_drift_step_seconds)))
        self.catchup_drift_seconds = max(60, min(900, int(self.catchup_drift_seconds)))
        self.brave_drift_step_seconds = max(15, min(180, int(self.brave_drift_step_seconds)))
        self.sync_brave = bool(self.sync_brave)
        self.brave_theme_seed = str(self.brave_theme_seed or "").strip().lower()
        if self.brave_theme_seed not in VALID_BRAVE_SEEDS:
            self.brave_theme_seed = "surface"
        self.sync_t3 = bool(self.sync_t3)
        self.t3_fallback_theme = str(self.t3_fallback_theme or "").strip() or "omarchy"
        self.sync_obsidian = bool(self.sync_obsidian)
        self.obsidian_vault_path = str(self.obsidian_vault_path or "").strip()
        self.prefetch_target = max(1, min(25, int(self.prefetch_target)))
        self.cache_max_mb = max(50, min(20480, int(self.cache_max_mb)))
        self.replay_p_max = max(0.0, min(0.8, float(self.replay_p_max)))
        self.replay_k = max(0.5, float(self.replay_k))
        self.replay_alpha = max(0.0, float(self.replay_alpha))
        self.replay_cooldown_hours = max(0.0, float(self.replay_cooldown_hours))
        self.replay_cooldown_min_seq = max(0, int(self.replay_cooldown_min_seq))
        self.replay_ramp_days = max(1.0, float(self.replay_ramp_days))
        self.pause_on_low_battery_pct = max(
            0, min(95, int(self.pause_on_low_battery_pct))
        )
        self.api_port = max(1024, min(65535, int(self.api_port)))
        self.music_enabled = bool(self.music_enabled)
        self.music_sources_apps = bool(self.music_sources_apps)
        self.music_sources_web_music = bool(self.music_sources_web_music)
        self.music_sources_youtube = bool(self.music_sources_youtube)
        self.music_pipewire_dsp = bool(self.music_pipewire_dsp)
        self.music_shift_sensitivity = str(self.music_shift_sensitivity or "").strip().lower()
        if self.music_shift_sensitivity not in VALID_MUSIC_SENSITIVITIES:
            self.music_shift_sensitivity = "smooth"
        self.music_settle_seconds = max(5, min(60, int(self.music_settle_seconds)))
        self.music_pause_grace_minutes = max(1, min(120, int(self.music_pause_grace_minutes)))
        self.music_override_solar = bool(self.music_override_solar)
        self.spotify_client_id = "".join(
            ch for ch in str(self.spotify_client_id or "") if ch.isalnum()
        )[:64]
        return self

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return asdict(self)

    def apply_patch(self, patch: dict[str, Any]) -> AuraConfig:
        """Apply a partial dictionary update onto known config fields."""
        valid_fields = {f.name: f for f in fields(self)}
        if "theme_drift_mode" not in patch and "smooth_theme_transition" in patch:
            # Legacy toggle: map it onto the drift mode so the two never disagree.
            if not patch["smooth_theme_transition"]:
                self.theme_drift_mode = "off"
            elif self.theme_drift_mode == "off":
                self.theme_drift_mode = "fast"
        if "overnight_ai_mode" not in patch and "overnight_ai_count" in patch:
            # Legacy numeric patch: map 0 to off and >0 to fixed so mode and count never disagree.
            self.overnight_ai_mode = "off" if int(patch["overnight_ai_count"]) <= 0 else "fixed"
        for key, value in patch.items():
            if key not in valid_fields:
                continue
            current = getattr(self, key)
            if isinstance(current, bool):
                setattr(self, key, bool(value))
            elif isinstance(current, int):
                setattr(self, key, int(value))
            elif isinstance(current, float):
                setattr(self, key, float(value))
            elif isinstance(current, list) and isinstance(value, list):
                setattr(self, key, [str(item) for item in value])
            elif isinstance(current, str):
                setattr(self, key, str(value))
        if "overnight_ai_mode" in patch:
            self.overnight_ai_mode = str(self.overnight_ai_mode or "").strip().lower()
            if self.overnight_ai_mode not in VALID_OVERNIGHT_MODES:
                self.overnight_ai_mode = "auto"
            if (
                self.overnight_ai_mode == "fixed"
                and "overnight_ai_count" not in patch
                and self.overnight_ai_count <= 0
            ):
                self.overnight_ai_count = 4
        if "theme_drift_mode" in patch:
            self.theme_drift_mode = str(self.theme_drift_mode or "").strip().lower()
            if self.theme_drift_mode not in VALID_DRIFT_MODES:
                self.theme_drift_mode = "fast"
            self.smooth_theme_transition = self.theme_drift_mode != "off"
        elif "smooth_theme_transition" in patch:
            # smooth_theme_transition was already assigned above; the mode set earlier wins.
            self.smooth_theme_transition = self.theme_drift_mode != "off"
        return self.normalize()


def _toml_value(val: Any) -> str:
    """Format a Python scalar or list of strings as TOML."""
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return f"{val:.6g}" if ("." in str(val) or "e" in str(val).lower()) else f"{val}.0"
    if isinstance(val, str):
        escaped = val.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    if isinstance(val, list):
        items = ", ".join(_toml_value(str(item)) for item in val)
        return f"[{items}]"
    raise TypeError(f"Unsupported TOML value type: {type(val)!r}")


def save_config(config: AuraConfig, config_path: Path | None = None) -> Path:
    """Persist AuraConfig cleanly as TOML without external serializer deps."""
    paths = ensure_dirs()
    target = config_path or paths.config_file
    target.parent.mkdir(parents=True, exist_ok=True)
    config.normalize()
    lines = ["# Aura configuration (auto-generated defaults, safe to edit)"]
    for f in fields(config):
        lines.append(f"{f.name} = {_toml_value(getattr(config, f.name))}")
    lines.append("")
    tmp_path = target.with_suffix(".toml.tmp")
    tmp_path.write_text("\n".join(lines), encoding="utf-8")
    tmp_path.replace(target)
    return target


def load_config(config_path: Path | None = None) -> AuraConfig:
    """Load AuraConfig from disk, creating default config.toml if absent."""
    paths = ensure_dirs()
    target = config_path or paths.config_file
    cfg = AuraConfig()
    if not target.exists():
        save_config(cfg, target)
        return cfg

    raw = tomllib.loads(target.read_text(encoding="utf-8"))
    cfg.apply_patch(raw)
    return cfg
