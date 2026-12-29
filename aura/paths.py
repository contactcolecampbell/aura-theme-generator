"""XDG path helpers for Aura with environment variable overrides for testing."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

# Folder name under the XDG config, data and cache folders. The Arch `aura` package manager
# owns `~/.config/aura/config.toml` and `~/.cache/aura`, so only installs made before the
# rename (they have `aura/state.db`) keep the short name.
APP_DIR_NAME = "aura-theme-generator"
LEGACY_DIR_NAME = "aura"


def app_dir_name(xdg_data: Path) -> str:
    """`aura` for an install made before the rename, `aura-theme-generator` for everyone else."""
    if (xdg_data / LEGACY_DIR_NAME / "state.db").exists() and not (xdg_data / APP_DIR_NAME).exists():
        return LEGACY_DIR_NAME
    return APP_DIR_NAME


def session_bus_address() -> str | None:
    """Address of the user's D-Bus session bus when the environment does not name it.

    A terminal inside the desktop has DBUS_SESSION_BUS_ADDRESS; an SSH login or a bare
    service may not, but systemd keeps the bus at `$XDG_RUNTIME_DIR/bus`. None means "use the
    default" (the variable is set, or no bus was found).
    """
    if os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return None
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    bus = Path(runtime_dir) / "bus"
    return f"unix:path={bus}" if bus.exists() else None


def share_dir() -> Path:
    """Folder holding `assets/`, `plasma-applet/` and `plasma-plugin/`.

    An installed package carries them in `aura/share/`; a source checkout has them beside `aura/`.
    """
    package_dir = Path(__file__).resolve().parent
    bundled = package_dir / "share"
    return bundled if bundled.is_dir() else package_dir.parent


@dataclass(frozen=True)
class AuraPaths:
    """Resolved filesystem paths for Aura state, cache, and configuration."""

    config_dir: Path
    config_file: Path
    hooks_dir: Path
    alacritty_theme_file: Path

    data_dir: Path
    db_path: Path
    favorites_dir: Path
    original_snapshot_path: Path

    cache_dir: Path
    wallpapers_cache_dir: Path
    thumbs_cache_dir: Path

    color_schemes_dir: Path
    gtk4_dir: Path
    konsole_dir: Path
    plasma_wallpapers_dir: Path
    assets_dir: Path

    # External apps Aura themes; never created by ensure_dirs (they belong to those apps).
    brave_policy_file: Path
    t3_themes_dir: Path
    obsidian_vault_dir: Path


def get_paths() -> AuraPaths:
    """Resolve Aura paths using XDG defaults and AURA_* overrides."""
    home = Path.home()
    xdg_config = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
    xdg_data = Path(os.environ.get("XDG_DATA_HOME") or (home / ".local" / "share"))
    xdg_cache = Path(os.environ.get("XDG_CACHE_HOME") or (home / ".cache"))

    name = app_dir_name(xdg_data)
    config_dir = Path(os.environ.get("AURA_CONFIG_DIR") or (xdg_config / name))
    data_dir = Path(os.environ.get("AURA_DATA_DIR") or (xdg_data / name))
    cache_dir = Path(os.environ.get("AURA_CACHE_DIR") or (xdg_cache / name))
    color_schemes_dir = Path(
        os.environ.get("AURA_COLOR_SCHEMES_DIR") or (xdg_data / "color-schemes")
    )
    gtk4_dir = Path(os.environ.get("AURA_GTK4_DIR") or (xdg_config / "gtk-4.0"))
    konsole_dir = Path(os.environ.get("AURA_KONSOLE_DIR") or (xdg_data / "konsole"))
    plasma_wallpapers_dir = Path(
        os.environ.get("AURA_PLASMA_WALLPAPERS_DIR") or (xdg_data / "plasma" / "wallpapers")
    )
    assets_dir = share_dir() / "assets"
    brave_policy_file = Path(
        os.environ.get("AURA_BRAVE_POLICY_FILE")
        or "/etc/brave/policies/managed/aura-theme.json"
    )
    t3_themes_dir = Path(
        os.environ.get("AURA_T3_THEMES_DIR") or (home / ".t3" / "userdata" / "themes")
    )
    obsidian_vault_dir = Path(
        os.environ.get("AURA_OBSIDIAN_VAULT_DIR") or (home / "Documents" / "Obsidian Vault")
    )

    return AuraPaths(
        config_dir=config_dir,
        config_file=config_dir / "config.toml",
        hooks_dir=config_dir / "hooks.d",
        alacritty_theme_file=config_dir / "alacritty-theme.toml",
        data_dir=data_dir,
        db_path=data_dir / "state.db",
        favorites_dir=data_dir / "favorites",
        original_snapshot_path=data_dir / "original_desktop.json",
        cache_dir=cache_dir,
        wallpapers_cache_dir=cache_dir / "wallpapers",
        thumbs_cache_dir=cache_dir / "thumbs",
        color_schemes_dir=color_schemes_dir,
        gtk4_dir=gtk4_dir,
        konsole_dir=konsole_dir,
        plasma_wallpapers_dir=plasma_wallpapers_dir,
        assets_dir=assets_dir,
        brave_policy_file=brave_policy_file,
        t3_themes_dir=t3_themes_dir,
        obsidian_vault_dir=obsidian_vault_dir,
    )


def ensure_dirs(paths: AuraPaths | None = None) -> AuraPaths:
    """Create all Aura-owned directories if they do not yet exist."""
    resolved = paths or get_paths()
    for directory in (
        resolved.config_dir,
        resolved.hooks_dir,
        resolved.data_dir,
        resolved.favorites_dir,
        resolved.cache_dir,
        resolved.wallpapers_cache_dir,
        resolved.thumbs_cache_dir,
        resolved.color_schemes_dir,
    ):
        directory.mkdir(parents=True, exist_ok=True)
    return resolved
