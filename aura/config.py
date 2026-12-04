"""Configuration loading, validation, and TOML serialization for Aura."""

from __future__ import annotations

import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from aura.paths import ensure_dirs, get_paths

VALID_TINT_STRENGTHS = ("off", "subtle", "balanced")
VALID_SOLAR_MODES = ("auto", "light", "dark")
# How often an AI wallpaper gets one grounded imaginative touch (see aura/art_director.py).
VALID_IMAGINATION_LEVELS = ("never", "sometimes", "often")
# Keys of aura.ai_image.LOCAL_MODELS (kept here so the config does not import the generators).
# "auto" alternates the heavier models and learns from votes which one to use (aura.model_chooser).
VALID_LOCAL_AI_MODELS = ("z-image-turbo", "krea2-turbo", "ernie-image-turbo", "auto")


@dataclass
class AuraConfig:
    """User-configurable runtime parameters for the Aura daemon and UI."""

    interval_minutes: int = 15
    fade_duration_ms: int = 1800
    smooth_theme_transition: bool = True
    theme_drift_seconds: int = 20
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
    llm_gemini_model: str = "gemini-3.5-flash-lite"
    llm_anthropic_model: str = "claude-haiku-4-5"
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
    local_ai_dir: str = "~/.local/share/aura/local-model"
    local_ai_model: str = "z-image-turbo"
    ai_imagination: str = "sometimes"
    # Full-size AI wallpapers the local model draws overnight, while the session is locked and the
    # computer idle on AC power (aura/overnight.py); 0 turns it off. Hours are local time.
    overnight_ai_count: int = 4
    overnight_start_hour: int = 1
    overnight_end_hour: int = 6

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
        self.overnight_ai_count = max(0, min(12, int(self.overnight_ai_count)))
        self.overnight_start_hour = int(self.overnight_start_hour) % 24
        self.overnight_end_hour = int(self.overnight_end_hour) % 24
        if self.solar_mode not in VALID_SOLAR_MODES:
            self.solar_mode = "auto"
        valid_llm_providers = ("auto", "gemini", "anthropic", "openai", "ollama")
        if self.llm_provider not in valid_llm_providers:
            self.llm_provider = "gemini"
        if not isinstance(self.llm_gemini_model, str) or not self.llm_gemini_model.strip():
            self.llm_gemini_model = "gemini-3.5-flash-lite"
        else:
            self.llm_gemini_model = self.llm_gemini_model.strip()
        if not isinstance(self.llm_anthropic_model, str) or not self.llm_anthropic_model.strip():
            self.llm_anthropic_model = "claude-haiku-4-5"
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
            self.local_ai_dir = "~/.local/share/aura/local-model"
        else:
            self.local_ai_dir = self.local_ai_dir.strip()
        self.interval_minutes = max(1, min(1440, int(self.interval_minutes)))
        self.fade_duration_ms = max(100, min(10000, int(self.fade_duration_ms)))
        self.smooth_theme_transition = bool(self.smooth_theme_transition)
        self.theme_drift_seconds = max(5, min(60, int(self.theme_drift_seconds)))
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
        return self

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return asdict(self)

    def apply_patch(self, patch: dict[str, Any]) -> AuraConfig:
        """Apply a partial dictionary update onto known config fields."""
        valid_fields = {f.name: f for f in fields(self)}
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
