"""Aura background daemon (`aurad`): scheduler, prefetch pipeline, D-Bus IPC, and Plasma apply."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import random
import re
import shutil
import signal as posix_signal
import sys
import time
from dataclasses import replace as dc_replace
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp
from aiohttp import web
from dbus_fast import Message, MessageType
from dbus_fast.aio import MessageBus
from dbus_fast.service import ServiceInterface, method, signal as dbus_signal

from aura.ai_image import (
    AUTO_LOCAL_MODEL,
    DEFAULT_LOCAL_MODEL,
    HEAVY_LOCAL_MODELS,
    LOCAL_MODELS,
    _cooling_down,
    build_wallpaper_prompt,
    free_ram_gb,
    generate_ai_wallpaper_detailed,
    generation_size,
    is_on_ac_power,
    _cpu_busy_fraction,
    local_build,
    local_idle_reason,
    local_model_ram_gb,
    local_model_status,
    local_render_mp,
)
from aura.app_themes import (
    write_t3_theme,
    brave_policy_status,
    clear_alacritty_theme,
    clear_brave_policy,
    refresh_brave_policy,
    remove_obsidian_snippet,
    remove_t3_theme,
)
from aura.art_director import (
    FLYING_TOUCH_MODEL,
    Scene,
    direct_scene,
    wants_flying_touch,
    wants_imaginative_touch,
)
from aura.config import VALID_DRIFT_MODES, VALID_MUSIC_SENSITIVITIES, AuraConfig, load_config, save_config
from aura.curator import run_curator_turn
from aura.db import AuraDB
from aura.dusk import FADE_MS, IDLE_S, PolarityGate, soften
from aura.idle import IdleWatcher, run_fullscreen_probe, video_playing
from aura.theme_card import card_inputs, write_theme_card
from aura.imaging import ImageFeatures, analyze_image, features_from_dict
from aura.intelligence import (
    apply_steer_deterministic,
    build_broader_queries,
    build_deterministic_queries,
    classify_feedback_scope,
    classify_feedback_scope_llm,
    build_discover_queries,
    distill_taste_profile_deterministic,
    distill_taste_profile_ollama,
    expand_theme_queries_ollama,
    extract_keywords,
    remove_steer_deterministic,
    sanitize_search_query,
)
from aura.llm import LLMClient
from aura.model_chooser import ModelVote, choose_model
from aura.music import MusicDecision, MusicTracker, build_music_queries
from aura.palette import (
    AdaptivePalette,
    generate_palette,
    palette_distance,
    remove_gtk4_accent_import,
    run_user_hooks,
)
from aura.paths import AuraPaths, ensure_dirs, get_paths
from aura.plasma import (
    apply_color_scheme,
    apply_color_scheme_transition,
    apply_wallpaper,
    detect_display_resolution,
    is_fullscreen_or_inhibited,
    is_low_battery,
    is_display_off,
    is_session_locked,
    restore_original_desktop,
    snapshot_original_desktop_if_needed,
)
from aura.providers import ProviderManager
from aura.providers.base import Candidate
from aura.recommender import (
    SelectionDecision,
    build_visual_preference,
    music_mood_score,
    score_candidate,
    select_next_wallpaper,
)
from aura.secrets import SecretStore
from aura.overnight import (
    AUTO_DEFAULT_COUNT,
    AUTO_LOOKBACK_DAYS,
    OVERNIGHT_BATCH,
    PHASE_IS_DARK,
    NightshiftSchedule,
    OvernightPrediction,
    format_minute_hhmm,
    in_window,
    pick_phase,
    pick_phase_for_targets,
    predict_overnight_plan,
    read_nightshift_schedule,
    window_start,
    window_start_minutes,
)
from aura.reflection import run_reflection
from aura.solar import PHASE_LUMA_RANGES, SolarState, SolarTracker, luma_matches_solar
from aura.vision import encode_single_thumbnail, vet_candidates_batch

LOG = logging.getLogger("aurad")

DBUS_NAME = "io.aura.Daemon"
DBUS_PATH = "/io/aura/Daemon"
DBUS_IFACE = "io.aura.Daemon"

# "Never show" can be undone for this long (the applet shows its Undo bar for the same time).
UNDO_BAN_SECONDS = 10.0
# Shown as the "author" of AI wallpapers, by generator.
_AI_AUTHORS = {
    "gemini": "Gemini AI",
    "openai": "OpenAI",
    "cloudflare": "Cloudflare Workers AI",
    "local": "Generated on this computer",
}
# Extra time the daemon keeps the files so a click at the last moment still works.
_UNDO_BAN_GRACE_SECONDS = 5.0

_AI_GEN_REQUEST_RE = re.compile(
    r"\b(?:ai[- ]?(?:generated?|image|wallpaper|art|pick)s?|generate\b.{0,30}\b(?:image|wallpaper|picture|scene|one)|create\b.{0,30}\b(?:image|wallpaper|art)|imagine)\b",
    re.IGNORECASE,
)


def _guess_extension(url: str, fallback: str = ".jpg") -> str:
    parsed = urlparse(url)
    ext = Path(parsed.path).suffix.lower()
    if ext in (".jpg", ".jpeg", ".png", ".webp"):
        return ext
    return fallback


def _safe_filename(source: str, external_id: str, ext: str) -> str:
    clean_src = "".join(ch if ch.isalnum() else "_" for ch in source)
    clean_id = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in external_id)
    return f"{clean_src}_{clean_id[:64]}{ext}"


@web.middleware
async def _bad_json_is_400(request: web.Request, handler: Any) -> web.StreamResponse:
    """A malformed JSON body is the caller's mistake: answer 400 instead of logging a traceback."""
    try:
        return await handler(request)
    except json.JSONDecodeError as exc:
        return web.json_response({"ok": False, "error": f"invalid JSON body: {exc}"}, status=400)


# Names a program on this computer uses to reach the API.
_LOOPBACK_NAMES = frozenset({"127.0.0.1", "localhost", "[::1]"})
# The one address a browser is sent to on purpose: Spotify's sign-in ends by opening it. It
# carries a one-time `state` value that is checked there.
_BROWSER_LANDING_PATHS = frozenset({"/api/music/spotify/callback"})


def _host_name(value: str) -> str:
    """The name part of a Host header: '127.0.0.1:49731' -> '127.0.0.1', '[::1]:80' -> '[::1]'."""
    value = value.strip().lower()
    if value.startswith("["):
        return value.split("]", 1)[0] + "]"
    return value.rsplit(":", 1)[0] if ":" in value else value


def web_page_refusal(request: web.BaseRequest) -> str | None:
    """Why a request is refused as coming from a web page; None lets it through.

    The API listens on this computer only, but every web page open in a browser on it can
    still send requests here. The widget, the command line and scripts are programs, not pages,
    and none of them send the headers below; browsers always do.

    - Host: a page that points its own domain at 127.0.0.1 (DNS rebinding) still sends that
      domain's name, never a loopback one.
    - Origin: browsers add it to every WebSocket and every POST from another site. Only an
      origin equal to this very server would be acceptable, and no such page exists.
    - Sec-Fetch-Site: browsers say where a request came from; "none" is somebody typing the
      address in to look at it, anything else but "same-origin" is another site.
    """
    host = request.headers.get("Host", "")
    if _host_name(host) not in _LOOPBACK_NAMES:
        return f"unexpected Host {host!r}"
    if request.path in _BROWSER_LANDING_PATHS and request.method == "GET":
        return None
    origin = request.headers.get("Origin")
    if origin is not None and origin.strip().lower() != f"http://{host.strip().lower()}":
        return f"request from web page {origin!r}"
    site = request.headers.get("Sec-Fetch-Site", "").strip().lower()
    if site and site not in ("same-origin", "none"):
        return f"request from another website ({site})"
    return None


_REFUSALS_LOGGED: set[str] = set()


@web.middleware
async def _programs_only(request: web.Request, handler: Any) -> web.StreamResponse:
    """Refuse web pages before any handler runs (see web_page_refusal)."""
    reason = web_page_refusal(request)
    if reason is None:
        return await handler(request)
    if reason not in _REFUSALS_LOGGED and len(_REFUSALS_LOGGED) < 50:
        _REFUSALS_LOGGED.add(reason)  # say each kind once, not once per request
        LOG.warning("Refused %s %s: %s", request.method, request.path, reason)
    return web.json_response(
        {"ok": False, "error": "Aura only answers programs on this computer, not web pages."},
        status=403,
    )


class AuraDBusInterface(ServiceInterface):
    """Session D-Bus interface exposed by `aurad` at `io.aura.Daemon`."""

    def __init__(self, daemon: AuraDaemon) -> None:
        super().__init__(DBUS_IFACE)
        self._daemon = daemon

    @method()
    def ReportFullscreen(self, fullscreen: "b"):
        self._daemon.report_fullscreen(bool(fullscreen))

    @method()
    async def GetState(self) -> "s":
        return json.dumps(self._daemon.build_state_payload())

    @method()
    async def NextWallpaper(self, skipped_early: "b") -> "s":
        res = await self._daemon.next_by_user(skipped_early=bool(skipped_early))
        return json.dumps(res)

    @method()
    async def Vote(self, vote: "i", reason: "s") -> "s":
        res = await self._daemon.handle_vote(int(vote), str(reason))
        return json.dumps(res)

    @method()
    async def SetTheme(self, prompt_or_slug: "s") -> "s":
        res = await self._daemon.handle_set_theme(str(prompt_or_slug))
        return json.dumps(res)

    @method()
    async def SteerTheme(self, instruction: "s") -> "s":
        res = await self._daemon.handle_steer(str(instruction))
        return json.dumps(res)

    @method()
    async def ClearSteer(self, note: "s") -> "s":
        res = await self._daemon.handle_clear_steer(str(note))
        return json.dumps(res)

    @method()
    async def ListThemes(self) -> "s":
        return json.dumps({"themes": self._daemon.db.list_themes()})

    @method()
    async def DeleteTheme(self, slug: "s") -> "s":
        ok = self._daemon.db.delete_custom_theme(str(slug))
        self._daemon.emit_state_changed()
        return json.dumps({"ok": ok, "state": self._daemon.build_state_payload()})

    @method()
    async def SetSolarMode(self, mode: "s") -> "s":
        res = await self._daemon.handle_set_solar_mode(str(mode))
        return json.dumps(res)

    @method()
    async def SetTintStrength(self, strength: "s") -> "s":
        res = await self._daemon.handle_set_tint_strength(str(strength))
        return json.dumps(res)

    @method()
    async def SetDriftMode(self, mode: "s") -> "s":
        res = await self._daemon.handle_set_drift_mode(str(mode))
        return json.dumps(res)

    @method()
    async def SetPaused(self, minutes: "i") -> "s":
        res = self._daemon.handle_set_paused(int(minutes))
        return json.dumps(res)

    @method()
    async def GetHistory(self, limit: "i") -> "s":
        items = self._daemon.db.get_recent_history(max(1, min(200, int(limit))))
        return json.dumps({"history": items})

    @method()
    async def GetFavorites(self) -> "s":
        items = self._daemon.db.get_all_favorites()
        return json.dumps({"favorites": items})

    @method()
    async def RemoveFavorite(self, wallpaper_id: "i") -> "s":
        return json.dumps(self._daemon.handle_unfavorite(int(wallpaper_id)))

    @method()
    async def GetConfig(self) -> "s":
        return json.dumps(self._daemon.config.to_dict())

    @method()
    async def UpdateConfig(self, patch_json: "s") -> "s":
        res = await self._daemon.handle_update_config(str(patch_json))
        return json.dumps(res)

    @method()
    async def SetApiKey(self, provider: "s", key: "s") -> "s":
        ok = await asyncio.to_thread(self._daemon.secrets.set_key, str(provider), str(key))
        self._daemon._clear_ai_error_state()
        self._daemon.emit_state_changed()
        return json.dumps(
            {
                "ok": ok,
                "providers": self._daemon.providers.provider_status(),
            }
        )

    @method()
    async def GetProviderStatus(self) -> "s":
        return json.dumps(
            {
                "providers": self._daemon.providers.provider_status(),
                "llm": self._daemon.llm.status(),
                "image": self._daemon.image_generation_status(),
            }
        )

    @method()
    async def RunOvernightNow(self) -> "s":
        return json.dumps(self._daemon.handle_run_overnight_now())

    @method()
    async def TriggerOvernight(self) -> "s":
        return json.dumps(self._daemon.handle_trigger_overnight())

    @method()
    async def CancelOvernight(self) -> "s":
        return json.dumps(self._daemon.handle_cancel_overnight())

    @method()
    async def ReflectNow(self, theme_slug: "s") -> "s":
        res = await self._daemon.handle_reflect_now(theme_slug=str(theme_slug))
        return json.dumps(res)

    @method()
    async def Chat(self, message: "s") -> "s":
        return json.dumps(await self._daemon.handle_chat(message))

    @method()
    async def GetChat(self, limit: "i") -> "s":
        return json.dumps(self._daemon.handle_get_chat(int(limit)))

    @method()
    async def ClearChat(self) -> "s":
        return json.dumps(self._daemon.handle_clear_chat())

    @method()
    async def ApplyWallpaperById(self, wallpaper_id: "i") -> "s":
        return json.dumps(await self._daemon.apply_wallpaper_by_id(int(wallpaper_id)))

    @method()
    async def RestoreDesktop(self) -> "s":
        self._daemon._cancel_theme_transition()
        res = await restore_original_desktop(
            self._daemon.paths, obsidian_vault_dir=self._daemon._obsidian_vault_dir()
        )
        return json.dumps(res)

    @method()
    async def GetMusicState(self) -> "s":
        return json.dumps(self._daemon.music.get_state_payload())

    @method()
    async def SaveMusicTheme(self, name: "s", mode: "s", react_to_music: "b") -> "s":
        res = await self._daemon.handle_save_music_theme(
            name=str(name),
            mode=str(mode) or "snapshot",
            react_to_music=bool(react_to_music),
            activate=True,
        )
        return json.dumps(res)

    @method()
    async def IgnoreMusicSource(self, match_kind: "s", match_value: "s", label: "s") -> "s":
        res = await self._daemon.handle_music_ignore(
            match_kind=str(match_kind),
            match_value=str(match_value),
            label=str(label),
        )
        return json.dumps(res)

    @method()
    async def UnignoreMusicSource(self, ignore_id: "i") -> "s":
        res = await self._daemon.handle_music_unignore(int(ignore_id))
        return json.dumps(res)

    @method()
    async def SetThemeMusicReact(self, slug: "s", react_to_music: "b", override_solar: "b") -> "s":
        res = await self._daemon.handle_music_react(
            slug=str(slug),
            react_to_music=bool(react_to_music),
            override_solar=bool(override_solar),
        )
        return json.dumps(res)

    @method()
    async def SeedMusicTheme(self, url_or_current: "s", name: "s", mode: "s") -> "s":
        raw = str(url_or_current).strip()
        src = "current" if not raw or raw == "current" else "spotify_url"
        res = await self._daemon.handle_music_seed(
            source=src,
            url="" if src == "current" else raw,
            name=str(name),
            mode=str(mode) or "snapshot",
        )
        return json.dumps(res)

    @dbus_signal()
    def StateChanged(self, state_json: "s") -> "s":
        return state_json


# Shortest gap between colour writes in a long drift while on battery.
BATTERY_DRIFT_STEP_S = 30.0


class AuraDaemon:
    """Core orchestrator coordinating solar timing, providers, recommender, and Plasma."""

    def __init__(self, paths: AuraPaths | None = None) -> None:
        self.paths = ensure_dirs(paths)
        self.config: AuraConfig = load_config(self.paths.config_file)
        self.db = AuraDB(self.paths.db_path)
        self.secrets = SecretStore()
        self.display_w, self.display_h = detect_display_resolution()
        self.providers = ProviderManager(
            self.config,
            self.secrets,
            display_w=self.display_w,
            display_h=self.display_h,
        )
        self.llm = LLMClient(self.config, self.secrets)
        self.solar = SolarTracker(
            fallback_lat=self.config.fallback_lat,
            fallback_lon=self.config.fallback_lon,
            on_schedule_updated=self._on_solar_schedule_updated,
        )
        self.music = MusicTracker(
            self.config,
            self.db,
            self.llm,
            secrets=self.secrets,
            on_event=self._on_music_event,
            is_consumer_active=self._music_consumer_active,
        )
        self.rng = random.Random()
        self.session: aiohttp.ClientSession | None = None
        self.bus: MessageBus | None = None
        self.dbus_iface: AuraDBusInterface | None = None
        self._http_runner: web.AppRunner | None = None
        self._ws_clients: set[web.WebSocketResponse] = set()

        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._prefetch_event = asyncio.Event()
        self._apply_lock = asyncio.Lock()
        self._fetch_lock = asyncio.Lock()
        self._music_lock = asyncio.Lock()
        self._music_event_gen: int = 0
        # One AI draw at a time (top-ups, chat requests, the overnight batch), apart from photo fetching.
        self._ai_lock = asyncio.Lock()
        # Failed or rejected AI draws in a row; each one doubles the wait before the next (_ai_gap).
        self._ai_fail_streak = 0
        # One theme-card rewrite at a time per theme (aura/theme_card.py).
        self._card_locks: dict[int, asyncio.Lock] = {}

        self._next_rotation_at: float = time.time() + self.config.interval_minutes * 60.0
        self._last_solar_phase: str | None = None
        self._last_solar_is_dark: bool | None = None
        self._solar_deferred: bool = False
        # Light/dark side on screen, which may lag (or lead) the sun: see aura/dusk.py.
        self._gate = PolarityGate.from_json(self.db.get_meta("polarity_gate", ""))
        self._gate_saved = ""
        self._idle_watch = IdleWatcher(IDLE_S)
        self._fullscreen_reply: asyncio.Future[bool] | None = None
        self._flip_fade = False
        self._softened_by = 0.0
        self._last_ai_gen_at: float = 0.0
        self._ai_backoff_until: float = 0.0
        self._last_ai_error: str = ""
        self._last_applied_palette: AdaptivePalette | None = None
        self._theme_transition_gen: int = 0
        self._theme_transition_task: asyncio.Task[Any] | None = None
        # Wallpaper picked ahead of time for the continuous drift, with the (theme id, phase,
        # is_dark) it was picked for; rotate_now reuses it so the drift lands on what is shown.
        self._queued_next_decision: SelectionDecision | None = None
        self._queued_next_context: tuple[int, str, bool] | None = None
        self._last_error: str = ""
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        # Last "Never show" that can still be undone (files are parked in pending-delete/ meanwhile).
        self._pending_ban: dict[str, Any] | None = None
        # Image generators that hit a quota are skipped until their cooldown ends.
        self._ai_cooldowns: dict[str, float] = {}
        # Where the latest "Why?" note was learned, for the popup's confirmation.
        self._last_note: dict[str, Any] | None = None
        # Overnight renders tried in the current window ({window start: attempts}), so a render
        # that keeps failing or being rejected stops for the night.
        self._overnight_attempts: dict[float, int] = {}
        self._overnight_manual_task: asyncio.Task[Any] | None = None
        self._overnight_cancel_event: asyncio.Event = asyncio.Event()
        self._overnight_managed_task: asyncio.Task[Any] | None = None
        self._overnight_auto_running: bool = False
        self._last_ai_gen_cancelled: bool = False

    def _clear_ai_error_state(self) -> None:
        # Any banner an AI draw left (e.g. "Gemini: ... · Local model: ...") goes once one works.
        if self._last_error and (
            self._last_error == self._last_ai_error
            or self._last_error.startswith(("Gemini image", "OpenAI image"))
        ):
            self._last_error = ""
        self._ai_backoff_until = 0.0
        self._last_ai_error = ""

    def _invalidate_queued_next(self) -> None:
        """Forget the pre-picked next wallpaper (theme, solar, tint or taste changed)."""
        self._queued_next_decision = None
        self._queued_next_context = None

    def _obsidian_vault_dir(self) -> Path:
        """Vault to theme: the AURA_OBSIDIAN_VAULT_DIR override, else the configured path."""
        if os.environ.get("AURA_OBSIDIAN_VAULT_DIR"):
            return self.paths.obsidian_vault_dir
        configured = str(self.config.obsidian_vault_path or "").strip()
        if not configured:
            return self.paths.obsidian_vault_dir
        return Path(os.path.expanduser(configured))

    def _effective_drift_mode(self) -> str:
        """Configured drift mode, or off when smooth transitions are disabled."""
        if not self.config.smooth_theme_transition:
            return "off"
        return self.config.theme_drift_mode

    def _drift_step_seconds(self) -> float:
        """Seconds between colour writes in a long drift: fewer writes on battery."""
        step = float(self.config.continuous_drift_step_seconds)
        return step if is_on_ac_power() else max(step, BATTERY_DRIFT_STEP_S)

    def _catchup_drift_seconds(self) -> float:
        """How long an automatic switch takes to reach colours the drift did not predict."""
        before_next = self.config.interval_minutes * 60.0 - 30.0
        return max(
            float(self.config.theme_drift_seconds),
            min(float(self.config.catchup_drift_seconds), before_next),
        )

    def _external_sync_kwargs(self) -> dict[str, Any]:
        """Brave / T3 Code / Obsidian sync options shared by every colour apply."""
        return {
            "sync_brave": self.config.sync_brave,
            "brave_seed": self.config.brave_theme_seed,
            "sync_t3": self.config.sync_t3,
            "sync_obsidian": self.config.sync_obsidian,
            "obsidian_vault_dir": self._obsidian_vault_dir(),
            "palette_filter": self._soften_palette,
        }

    def _spawn_bg(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _on_solar_schedule_updated(self) -> None:
        self._wake_event.set()
        self.emit_state_changed()

    def _paused_until(self) -> float:
        raw = self.db.get_meta("paused_until", "0")
        try:
            return float(raw)
        except ValueError:
            return 0.0

    def is_paused(self, now: float | None = None) -> bool:
        ts = now if now is not None else time.time()
        until = self._paused_until()
        if until < 0:
            return True
        return until > ts

    def _theme_music_cfg(self, theme: dict[str, Any] | None) -> dict[str, Any]:
        raw = (theme or {}).get("music")
        return dict(raw) if isinstance(raw, dict) else {}

    def _is_music_reactive(self, theme: dict[str, Any] | None) -> bool:
        if not theme:
            return False
        if theme.get("kind") == "music":
            return True
        return bool(self._theme_music_cfg(theme).get("react_to_music"))

    def _music_consumer_active(self) -> bool:
        return bool(self.config.music_enabled and self._is_music_reactive(self.db.get_active_theme()))

    async def _music_event_allowed(
        self, now: float | None = None
    ) -> tuple[bool, dict[str, Any] | None]:
        ts = time.time() if now is None else now
        if not self.config.music_enabled or self.is_paused(ts):
            return False, None
        if self.config.pause_on_low_battery_pct > 0 and is_low_battery(
            self.config.pause_on_low_battery_pct
        ):
            return False, None
        if self.config.pause_on_fullscreen and await is_fullscreen_or_inhibited():
            return False, None
        theme = self.db.get_active_theme()
        if not self._is_music_reactive(theme):
            return False, None
        return True, theme

    def _active_music_context(
        self, theme: dict[str, Any] | None
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Return `(mood_target, mood_bias)` for recommender and palette generation."""
        if not theme:
            return None, None
        music_cfg = self._theme_music_cfg(theme)
        live_mood = (
            self.music.current_mood_dict()
            if (self.config.music_enabled and self._is_music_reactive(theme))
            else None
        )
        saved_mood = (
            dict(music_cfg["mood_profile"])
            if isinstance(music_cfg.get("mood_profile"), dict)
            else None
        )
        mood_target = live_mood or (saved_mood if theme.get("kind") == "custom" else None)
        overrides = (
            dict(music_cfg["mood_overrides"])
            if isinstance(music_cfg.get("mood_overrides"), dict)
            else {}
        )
        if mood_target is None and not overrides:
            return None, None

        mood_bias: dict[str, Any] = {}
        if mood_target:
            for key in ("hue_bias_deg", "warmth", "energy", "valence"):
                if mood_target.get(key) is not None:
                    mood_bias[key] = mood_target[key]
        for key in ("warmth_bias", "energy_bias", "tint_boost", "hue_bias_deg"):
            if overrides.get(key) is not None:
                mood_bias[key] = overrides[key]
        art_w_raw = overrides.get("album_art_weight")
        if art_w_raw is not None:
            try:
                art_w = max(0.0, min(1.0, float(art_w_raw)))
                if art_w <= 0.1 and "hue_bias_deg" not in overrides:
                    mood_bias.pop("hue_bias_deg", None)
                elif "tint_boost" not in mood_bias:
                    mood_bias["tint_boost"] = round((art_w - 0.5) * 0.4, 3)
            except (TypeError, ValueError):
                pass

        effective_target = dict(mood_target or {})
        if effective_target:
            if overrides.get("warmth_bias") is not None:
                try:
                    effective_target["warmth"] = max(
                        0.0,
                        min(1.0, float(effective_target.get("warmth", 0.5)) + float(overrides["warmth_bias"])),
                    )
                except (TypeError, ValueError):
                    pass
            if overrides.get("energy_bias") is not None:
                try:
                    effective_target["energy"] = max(
                        0.0,
                        min(1.0, float(effective_target.get("energy", 0.5)) + float(overrides["energy_bias"])),
                    )
                except (TypeError, ValueError):
                    pass
        return (effective_target or None), (mood_bias or None)

    def _effective_solar_state(
        self, theme: dict[str, Any] | None = None, now: float | None = None
    ) -> SolarState:
        """Current solar state, optionally overridden by mood only when explicitly opted in.

        In auto mode `is_dark` is the side on screen, which waits for a good moment to switch.
        """
        base = self.solar.current_state(solar_mode=self.config.solar_mode, now=now)
        if self.config.solar_mode != "auto":
            self._gate = PolarityGate()  # a manual choice applies at once, and so does leaving it
            return base
        if theme is None:
            return self._gated(base, now)
        music_cfg = self._theme_music_cfg(theme)
        overrides = (
            music_cfg.get("mood_overrides")
            if isinstance(music_cfg.get("mood_overrides"), dict)
            else {}
        )
        override_solar = bool(
            self.config.music_override_solar
            or music_cfg.get("override_solar")
            or overrides.get("override_solar")
        )
        if not override_solar or not self._is_music_reactive(theme) or not self.config.music_enabled:
            return self._gated(base, now)
        mood_target, _ = self._active_music_context(theme)
        if not mood_target:
            return self._gated(base, now)
        score = 0.6 * float(mood_target.get("valence", 0.5)) + 0.4 * float(mood_target.get("energy", 0.5))
        if score >= 0.65 and base.is_dark:
            return dc_replace(
                base, phase="day", is_dark=False, target_luma_range=PHASE_LUMA_RANGES["day"]
            )
        if score <= 0.38 and not base.is_dark:
            return dc_replace(
                base, phase="night", is_dark=True, target_luma_range=PHASE_LUMA_RANGES["night"]
            )
        return self._gated(base, now)

    def _gated(self, base: SolarState, now: float | None = None) -> SolarState:
        """`base` with the light/dark side Aura is actually showing."""
        now = time.time() if now is None else now
        gate = self._gate
        gate.observe(now, base.is_dark, base.next_transition_at)
        if gate.applied_dark is None or gate.applied_dark == base.is_dark:
            return base
        phase = base.phase
        if phase not in ("dawn", "dusk"):
            # Evening when the sun is heading into dark (late), or we went dark early.
            evening = gate.applied_dark if gate.early_until is not None else base.is_dark
            phase = "dusk" if evening else "dawn"
        return dc_replace(
            base,
            phase=phase,
            is_dark=gate.applied_dark,
            target_luma_range=PHASE_LUMA_RANGES[phase],
        )

    def _save_gate(self) -> None:
        text = self._gate.to_json()
        if text != self._gate_saved:
            self.db.set_meta("polarity_gate", text)
            self._gate_saved = text

    def _soften_palette(self, palette: AdaptivePalette) -> AdaptivePalette:
        """Ease palettes toward the other side around the switch."""
        gate = self._gate
        if self.config.solar_mode != "auto" or palette.is_dark != gate.applied_dark:
            return palette
        self._softened_by = gate.soften_amount(time.time())
        return soften(palette, self._softened_by)

    def report_fullscreen(self, fullscreen: bool) -> None:
        reply = self._fullscreen_reply
        if reply is not None and not reply.done():
            reply.set_result(fullscreen)

    async def _active_window_fullscreen(self) -> bool:
        if self.bus is None:
            return False
        reply = asyncio.get_running_loop().create_future()
        self._fullscreen_reply = reply
        try:
            self.paths.data_dir.mkdir(parents=True, exist_ok=True)
            await run_fullscreen_probe(self.paths.data_dir / "fullscreen_probe.js")
            return await asyncio.wait_for(reply, 2.0)
        except (OSError, asyncio.TimeoutError):
            return False
        finally:
            self._fullscreen_reply = None

    async def _current_moment(self) -> str:
        """away, video, game, idle, busy or active: how welcome a visible change is now."""
        if is_display_off() or await is_session_locked():
            return "away"
        # Before idle: a game played with a controller looks idle.
        if await self._active_window_fullscreen():
            return "video" if await video_playing() else "game"
        if self._idle_watch.idle:
            return "idle"
        return "busy" if await _cpu_busy_fraction() > 0.5 else "active"

    async def _switch_sides(self, moment: str) -> None:
        """Make the light/dark switch, with a new photo and a slow fade."""
        dark = self._gate.commit(time.time())
        self._save_gate()
        state = self._effective_solar_state(self.db.get_active_theme())
        self._last_solar_phase = state.phase
        self._last_solar_is_dark = state.is_dark
        self._solar_deferred = False
        self._invalidate_queued_next()
        LOG.info("Switching to %s (%s)", "dark" if dark else "light", moment)
        self._flip_fade = True
        try:
            if self.is_paused():
                await self._reapply_current_palette()
            else:
                res = await self.rotate_now(skipped_early=False, gentle=True)
                if not res.get("ok"):
                    await self._reapply_current_palette()
        finally:
            self._flip_fade = False

    async def _dusk_step(self) -> float:
        """Move the softening ramp along and switch sides when the moment is right."""
        if self.config.solar_mode != "auto":
            return 60.0
        self._effective_solar_state(self.db.get_active_theme())
        self._save_gate()
        now = time.time()
        amount = self._gate.soften_amount(now)
        if abs(amount - self._softened_by) >= 0.1 or (amount == 0.0 and self._softened_by > 0.0):
            await self._refresh_softening()
        if self._gate.target(now) is None:
            return 60.0
        self._idle_watch.start()  # connected a little early; reconnects if the compositor restarted
        moment = await self._current_moment()
        if self._gate.should_switch(time.time(), moment):
            await self._switch_sides(moment)
        return 10.0

    async def _refresh_softening(self) -> None:
        async with self._apply_lock:
            palette = self._last_applied_palette or self._resolve_previous_palette()
            if palette is None:
                return
            slot = await apply_color_scheme(
                palette,
                dark_base=self.config.dark_base_scheme,
                light_base=self.config.light_base_scheme,
                slot=self.db.get_meta("active_scheme_slot", "A"),
                sync_gtk4_accent=self.config.sync_gtk4_accent,
                sync_alacritty=self.config.sync_alacritty,
                sync_konsole=self.config.sync_konsole,
                paths=self.paths,
                **self._external_sync_kwargs(),
            )
            self.db.set_meta("active_scheme_slot", slot)

    async def _dusk_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                delay = await self._dusk_step()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep watching
                LOG.warning("Light/dark switch check failed: %s", exc)
                delay = 60.0
            try:
                await asyncio.wait_for(self._stop_event.wait(), delay)
            except asyncio.TimeoutError:
                pass

    def build_state_payload(self) -> dict[str, Any]:
        """Build complete JSON-serializable state snapshot for UI & CLI."""
        now = time.time()
        active_theme = self.db.get_active_theme()
        solar_state = self._effective_solar_state(active_theme, now=now)
        current_wp = self.db.get_current_wallpaper()
        paused_until = self._paused_until()
        if paused_until > 0 and paused_until <= now:
            self.db.set_meta("paused_until", "0")
            paused_until = 0.0

        active_path = ""
        if current_wp is not None:
            fav_p = current_wp.get("favorite_path") or ""
            loc_p = current_wp.get("local_path") or ""
            if fav_p and Path(fav_p).exists():
                active_path = fav_p
            elif loc_p and Path(loc_p).exists():
                active_path = loc_p

        active_taste = (
            self.db.get_global_taste()
            if active_theme["kind"] == "discover"
            else (active_theme.get("taste_profile") or {})
        )

        return {
            "version": "0.1.0",
            "active_theme": {
                "id": active_theme["id"],
                "slug": active_theme["slug"],
                "name": active_theme["name"],
                "kind": active_theme["kind"],
                "prompt": active_theme["prompt"],
                "description": active_theme.get("description") or "",
                "description_source": active_theme.get("description_source") or "",
                "steering_notes": list(active_taste.get("steering_notes") or []),
                "music": active_theme.get("music") or {},
            },
            "themes": [
                {
                    "id": t["id"],
                    "slug": t["slug"],
                    "name": t["name"],
                    "kind": t["kind"],
                    "prompt": t["prompt"],
                    "description": t.get("description") or "",
                    "description_source": t.get("description_source") or "",
                    "is_active": t["is_active"],
                    "music": t.get("music") or {},
                }
                for t in self.db.list_themes()
            ],
            "current_wallpaper": {
                "id": current_wp["id"],
                "source": current_wp["source"],
                "external_id": current_wp["external_id"],
                "title": current_wp["title"],
                "author": current_wp["author"],
                "source_url": current_wp["source_url"],
                "license": current_wp["license"],
                "width": current_wp["width"],
                "height": current_wp["height"],
                "path": active_path,
                "status": current_wp["status"],
                "upvotes": current_wp["upvotes"],
                "palette": current_wp["palette"],
            }
            if current_wp
            else None,
            "solar": {
                "phase": solar_state.phase,
                "is_dark": solar_state.is_dark,
                "mode": self.config.solar_mode,
                "next_transition_at": solar_state.next_transition_at,
                "next_transition_label": solar_state.next_transition_label,
                "source": solar_state.source,
            },
            "tint_strength": self.config.tint_strength,
            "theme_drift_mode": self.config.theme_drift_mode,
            "smooth_theme_transition": self.config.smooth_theme_transition,
            "sync_gtk4_accent": self.config.sync_gtk4_accent,
            "sync_konsole": self.config.sync_konsole,
            "sync_alacritty": self.config.sync_alacritty,
            "sync_brave": self.config.sync_brave,
            "brave_theme_seed": self.config.brave_theme_seed,
            "sync_t3": self.config.sync_t3,
            "sync_obsidian": self.config.sync_obsidian,
            "brave_policy": brave_policy_status(self.paths.brave_policy_file),
            "interval_minutes": self.config.interval_minutes,
            "fade_duration_ms": self.config.fade_duration_ms,
            "ai_wallpapers_enabled": self.config.ai_wallpapers_enabled,
            "next_rotation_at": self._next_rotation_at,
            "paused": self.is_paused(now),
            "paused_until": paused_until,
            "favorites_count": self.db.count_favorites(),
            "display": {"width": self.display_w, "height": self.display_h},
            "last_error": self._last_error,
            "llm": self.llm.status(),
            "last_note": self._last_note,
            "music": self.music.get_state_payload(),
        }

    def emit_state_changed(self) -> None:
        payload_str: str | None = None
        if self.dbus_iface is not None:
            try:
                payload_str = json.dumps(self.build_state_payload())
                self.dbus_iface.StateChanged(payload_str)
            except Exception as exc:
                LOG.debug("Failed emitting StateChanged: %s", exc)
        if self._ws_clients:
            if payload_str is None:
                payload_str = json.dumps(self.build_state_payload())
            self._spawn_bg(self._broadcast_ws(payload_str))

    async def _broadcast_ws(self, payload_str: str) -> None:
        dead: list[web.WebSocketResponse] = []
        for ws in list(self._ws_clients):
            if ws.closed:
                dead.append(ws)
                continue
            try:
                await ws.send_str(payload_str)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._ws_clients.discard(ws)

    def build_http_app(self) -> web.Application:
        """Build loopback HTTP + WebSocket API for native Plasma tray applet."""
        app = web.Application(middlewares=[_programs_only, _bad_json_is_400])

        async def handle_ws(request: web.Request) -> web.WebSocketResponse:
            ws = web.WebSocketResponse(heartbeat=30.0)
            await ws.prepare(request)
            self._ws_clients.add(ws)
            try:
                await ws.send_str(json.dumps(self.build_state_payload()))
                async for _ in ws:
                    pass
            finally:
                self._ws_clients.discard(ws)
            return ws

        async def handle_state(_: web.Request) -> web.Response:
            return web.json_response(self.build_state_payload())

        async def handle_next(_: web.Request) -> web.Response:
            return web.json_response(await self.next_by_user(skipped_early=True))

        async def handle_vote_http(request: web.Request) -> web.Response:
            data = await request.json()
            return web.json_response(
                await self.handle_vote(
                    int(data.get("vote", 1)), str(data.get("reason", ""))
                )
            )

        async def handle_theme_http(request: web.Request) -> web.Response:
            data = await request.json()
            return web.json_response(
                await self.handle_set_theme(str(data.get("prompt", "")))
            )

        async def handle_edit_theme_http(request: web.Request) -> web.Response:
            data = await request.json()
            name = data.get("name")
            description = data.get("description")
            return web.json_response(
                await self.handle_edit_theme(
                    str(data.get("slug", "")),
                    name=None if name is None else str(name),
                    description=None if description is None else str(description),
                )
            )

        async def handle_steer_http(request: web.Request) -> web.Response:
            data = await request.json()
            return web.json_response(
                await self.handle_steer(str(data.get("instruction", "")))
            )

        async def handle_clear_steer_http(request: web.Request) -> web.Response:
            data = await request.json()
            return web.json_response(
                await self.handle_clear_steer(str(data.get("note", "")))
            )

        async def handle_delete_theme_http(request: web.Request) -> web.Response:
            data = await request.json()
            ok = self.db.delete_custom_theme(str(data.get("slug", "")))
            self.emit_state_changed()
            return web.json_response({"ok": ok, "state": self.build_state_payload()})

        async def handle_hidden_get(_: web.Request) -> web.Response:
            return web.json_response(self.handle_get_hidden())

        async def handle_unhide_http(request: web.Request) -> web.Response:
            data = await request.json()
            try:
                wp_id = int(data.get("id", 0))
            except (TypeError, ValueError):
                wp_id = 0
            return web.json_response(await self.handle_unhide(wp_id))

        async def handle_undo_ban_http(request: web.Request) -> web.Response:
            data = await request.json()
            try:
                wp_id = int(data.get("id", 0))
            except (TypeError, ValueError):
                wp_id = 0
            return web.json_response(await self.handle_undo_ban(wp_id))

        async def handle_solar_http(request: web.Request) -> web.Response:
            data = await request.json()
            return web.json_response(
                await self.handle_set_solar_mode(str(data.get("mode", "")))
            )

        async def handle_tint_http(request: web.Request) -> web.Response:
            data = await request.json()
            return web.json_response(
                await self.handle_set_tint_strength(str(data.get("strength", "")))
            )

        async def handle_drift_http(request: web.Request) -> web.Response:
            data = await request.json()
            return web.json_response(
                await self.handle_set_drift_mode(str(data.get("mode", "")))
            )

        async def handle_pause_http(request: web.Request) -> web.Response:
            data = await request.json()
            return web.json_response(
                self.handle_set_paused(int(data.get("minutes", 60)))
            )

        async def handle_ai_scenes_http(request: web.Request) -> web.Response:
            data = await request.json() if request.can_read_body else {}
            raw_touch = data.get("imaginative")
            raw_flying = data.get("flying")
            return web.json_response(
                await self.handle_preview_ai_scenes(
                    str(data.get("theme") or ""),
                    int(data.get("count") or 3),
                    None if raw_touch is None else bool(raw_touch),
                    str(data.get("phase") or ""),
                    raw_flying if isinstance(raw_flying, str) else (None if raw_flying is None else bool(raw_flying)),
                )
            )

        async def handle_overnight_run_http(_: web.Request) -> web.Response:
            return web.json_response(self.handle_run_overnight_now())

        async def handle_overnight_trigger_http(_: web.Request) -> web.Response:
            return web.json_response(self.handle_trigger_overnight())

        async def handle_overnight_cancel_http(_: web.Request) -> web.Response:
            return web.json_response(self.handle_cancel_overnight())

        async def handle_ai_reflect_http(request: web.Request) -> web.Response:
            payload: dict[str, Any] = {}
            if request.can_read_body:
                raw = (await request.text()).strip()
                if raw:
                    try:
                        loaded = json.loads(raw)
                    except Exception:
                        return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
                    if not isinstance(loaded, dict):
                        return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
                    payload = loaded
            slug = str(payload.get("theme") or payload.get("slug") or "").strip()
            res = await self.handle_reflect_now(theme_slug=slug)
            return web.json_response(res, status=200 if res.get("ok") else 400)

        async def handle_get_config(_: web.Request) -> web.Response:
            return web.json_response(self.config.to_dict())

        async def handle_post_config(request: web.Request) -> web.Response:
            raw_text = await request.text()
            return web.json_response(await self.handle_update_config(raw_text))

        async def handle_providers(_: web.Request) -> web.Response:
            return web.json_response(
                {
                    "providers": self.providers.provider_status(),
                    "llm": self.llm.status(),
                    "image": self.image_generation_status(),
                }
            )

        async def handle_llm_status(_: web.Request) -> web.Response:
            return web.json_response(self.llm.status())

        async def handle_key(request: web.Request) -> web.Response:
            data = await request.json()
            ok = await asyncio.to_thread(
                self.secrets.set_key, str(data.get("provider", "")), str(data.get("key", ""))
            )
            self._clear_ai_error_state()
            self.emit_state_changed()
            return web.json_response(
                {
                    "ok": ok,
                    "providers": self.providers.provider_status(),
                    "llm": self.llm.status(),
                    "image": self.image_generation_status(),
                }
            )

        async def handle_chat_get(request: web.Request) -> web.Response:
            try:
                limit = int(request.query.get("limit", "30"))
            except ValueError:
                limit = 30
            return web.json_response(self.handle_get_chat(limit))

        async def handle_chat_post(request: web.Request) -> web.Response:
            data = await request.json()
            return web.json_response(
                await self.handle_chat(str(data.get("message", "")))
            )

        async def handle_chat_clear(_: web.Request) -> web.Response:
            return web.json_response(self.handle_clear_chat())

        async def handle_apply_wallpaper(request: web.Request) -> web.Response:
            data = await request.json()
            try:
                wp_id = int(data.get("id") or 0)
            except (TypeError, ValueError):
                wp_id = 0
            return web.json_response(await self.apply_wallpaper_by_id(wp_id))

        async def handle_thumb(request: web.Request) -> web.StreamResponse:
            try:
                wp_id = int(request.match_info.get("id", "0"))
            except ValueError:
                return web.Response(status=404, text="Not found")
            wp = self.db.get_wallpaper(wp_id)
            if wp is None:
                return web.Response(status=404, text="Not found")
            file_path = self._resolve_wallpaper_file(wp)
            if file_path is None or not file_path.exists():
                return web.Response(status=404, text="Not found")
            return web.FileResponse(path=file_path)

        async def handle_restore(_: web.Request) -> web.Response:
            self._cancel_theme_transition()
            return web.json_response(
                await restore_original_desktop(
                    self.paths, obsidian_vault_dir=self._obsidian_vault_dir()
                )
            )

        async def handle_favorites_get(_: web.Request) -> web.Response:
            return web.json_response(self.handle_get_favorites())

        async def handle_unfavorite_http(request: web.Request) -> web.Response:
            data = await request.json()
            try:
                wp_id = int(data.get("id") or 0)
            except (TypeError, ValueError):
                wp_id = 0
            return web.json_response(self.handle_unfavorite(wp_id))

        async def handle_music_state_get(_: web.Request) -> web.Response:
            return web.json_response(self.music.get_state_payload())

        async def handle_music_save_theme_http(request: web.Request) -> web.Response:
            data = await request.json() if request.can_read_body else {}
            if not isinstance(data, dict):
                return web.json_response({"ok": False, "error": "Expected JSON object"}, status=400)
            mode = str(data.get("mode") or "snapshot").strip().lower()
            react = data.get("react_to_music")
            activate = data.get("activate", True)
            return web.json_response(
                await self.handle_save_music_theme(
                    name=str(data.get("name") or ""),
                    mode=mode,
                    react_to_music=(mode == "linked") if react is None else bool(react),
                    activate=bool(activate),
                )
            )

        async def handle_music_ignore_http(request: web.Request) -> web.Response:
            data = await request.json() if request.can_read_body else {}
            if not isinstance(data, dict):
                return web.json_response({"ok": False, "error": "Expected JSON object"}, status=400)
            return web.json_response(
                await self.handle_music_ignore(
                    match_kind=str(data.get("match_kind") or ""),
                    match_value=str(data.get("match_value") or ""),
                    label=str(data.get("label") or ""),
                )
            )

        async def handle_music_unignore_http(request: web.Request) -> web.Response:
            data = await request.json() if request.can_read_body else {}
            if not isinstance(data, dict):
                return web.json_response({"ok": False, "error": "Expected JSON object"}, status=400)
            try:
                ign_id = int(data.get("id") or 0)
            except (TypeError, ValueError):
                ign_id = 0
            return web.json_response(await self.handle_music_unignore(ign_id))

        async def handle_music_react_http(request: web.Request) -> web.Response:
            data = await request.json() if request.can_read_body else {}
            if not isinstance(data, dict):
                return web.json_response({"ok": False, "error": "Expected JSON object"}, status=400)
            override_raw = data.get("override_solar")
            slug = str(data.get("slug") or "")
            if "react_to_music" not in data and override_raw is None:
                return web.json_response(
                    {"ok": False, "error": "Specify react_to_music or override_solar"},
                    status=400,
                )
            if "react_to_music" in data:
                react_flag = bool(data.get("react_to_music"))
            else:
                target = self.db.get_theme(slug.strip()) if slug.strip() else self.db.get_active_theme()
                react_flag = bool(self._theme_music_cfg(target).get("react_to_music", False))
            return web.json_response(
                await self.handle_music_react(
                    slug=slug,
                    react_to_music=react_flag,
                    override_solar=None if override_raw is None else bool(override_raw),
                )
            )

        async def handle_music_seed_http(request: web.Request) -> web.Response:
            data = await request.json() if request.can_read_body else {}
            if not isinstance(data, dict):
                return web.json_response({"ok": False, "error": "Expected JSON object"}, status=400)
            return web.json_response(
                await self.handle_music_seed(
                    source=str(data.get("source") or ("spotify_url" if data.get("url") else "current")),
                    url=str(data.get("url") or ""),
                    name=str(data.get("name") or ""),
                    mode=str(data.get("mode") or "snapshot"),
                )
            )

        async def handle_spotify_auth_start(_: web.Request) -> web.Response:
            url = self.music.spotify.create_auth_url() if self.music.spotify else ""
            if not url:
                err = (
                    (self.music.spotify.last_error if self.music.spotify else "")
                    or "Set your Spotify Client ID first."
                )
                return web.json_response({"ok": False, "error": err})
            return web.json_response({"ok": True, "auth_url": url})

        async def handle_spotify_callback(request: web.Request) -> web.Response:
            err = request.query.get("error", "")
            code = request.query.get("code", "")
            state = request.query.get("state", "")
            if err:
                safe = html.escape(err)
                return web.Response(
                    status=400,
                    text=f"<html><body><h3>Spotify sign-in failed</h3><p>{safe}</p></body></html>",
                    content_type="text/html",
                )
            if not self.music.spotify:
                return web.Response(status=500, text="Spotify client unavailable")
            if self.session is None:
                async with aiohttp.ClientSession() as tmp_sess:
                    res = await self.music.spotify.exchange_code(tmp_sess, code, state)
            else:
                res = await self.music.spotify.exchange_code(self.session, code, state)
            if not res.get("ok"):
                safe = html.escape(str(res.get("error") or "Authorization failed"))
                return web.Response(
                    status=400,
                    text=f"<html><body><h3>Spotify sign-in failed</h3><p>{safe}</p></body></html>",
                    content_type="text/html",
                )
            self.music.on_config_updated(self.config)
            self.emit_state_changed()
            return web.Response(
                text=(
                    "<html><body style='font-family:sans-serif;padding:2rem'>"
                    "<h3>Spotify connected to Aura</h3>"
                    "<p>You can close this tab and return to KDE Plasma.</p>"
                    "</body></html>"
                ),
                content_type="text/html",
            )

        async def handle_spotify_disconnect(_: web.Request) -> web.Response:
            if self.music.spotify:
                self.music.spotify.disconnect()
                self.music.on_config_updated(self.config)
            self.emit_state_changed()
            return web.json_response({"ok": True, "state": self.build_state_payload()})

        app.router.add_get("/ws", handle_ws)
        app.router.add_get("/api/state", handle_state)
        app.router.add_post("/api/next", handle_next)
        app.router.add_post("/api/vote", handle_vote_http)
        app.router.add_post("/api/undo_ban", handle_undo_ban_http)
        app.router.add_get("/api/hidden", handle_hidden_get)
        app.router.add_post("/api/unhide", handle_unhide_http)
        app.router.add_post("/api/theme", handle_theme_http)
        app.router.add_post("/api/theme/edit", handle_edit_theme_http)
        app.router.add_post("/api/steer", handle_steer_http)
        app.router.add_post("/api/clear_steer", handle_clear_steer_http)
        app.router.add_post("/api/delete_theme", handle_delete_theme_http)
        app.router.add_post("/api/solar", handle_solar_http)
        app.router.add_post("/api/tint", handle_tint_http)
        app.router.add_post("/api/drift", handle_drift_http)
        app.router.add_post("/api/pause", handle_pause_http)
        app.router.add_post("/api/ai/scenes", handle_ai_scenes_http)
        app.router.add_post("/api/ai/overnight/run", handle_overnight_run_http)
        app.router.add_post("/api/ai/overnight/trigger", handle_overnight_trigger_http)
        app.router.add_post("/api/ai/overnight/cancel", handle_overnight_cancel_http)
        app.router.add_post("/api/ai/reflect", handle_ai_reflect_http)
        app.router.add_get("/api/config", handle_get_config)
        app.router.add_post("/api/config", handle_post_config)
        app.router.add_get("/api/providers", handle_providers)
        app.router.add_get("/api/llm_status", handle_llm_status)
        app.router.add_post("/api/key", handle_key)
        app.router.add_get("/api/chat", handle_chat_get)
        app.router.add_post("/api/chat", handle_chat_post)
        app.router.add_post("/api/chat/clear", handle_chat_clear)
        app.router.add_post("/api/apply_wallpaper", handle_apply_wallpaper)
        app.router.add_get("/api/favorites", handle_favorites_get)
        app.router.add_post("/api/unfavorite", handle_unfavorite_http)
        app.router.add_get("/api/thumb/{id}", handle_thumb)
        app.router.add_post("/api/restore", handle_restore)
        app.router.add_get("/api/music/state", handle_music_state_get)
        app.router.add_post("/api/music/save_theme", handle_music_save_theme_http)
        app.router.add_post("/api/music/ignore", handle_music_ignore_http)
        app.router.add_post("/api/music/unignore", handle_music_unignore_http)
        app.router.add_post("/api/music/react", handle_music_react_http)
        app.router.add_post("/api/music/seed", handle_music_seed_http)
        app.router.add_post("/api/music/spotify/auth_start", handle_spotify_auth_start)
        app.router.add_get("/api/music/spotify/callback", handle_spotify_callback)
        app.router.add_post("/api/music/spotify/disconnect", handle_spotify_disconnect)
        return app

    async def start_http_api(self, host: str = "127.0.0.1", port: int | None = None) -> int:
        app = self.build_http_app()
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        bind_port = self.config.api_port if port is None else port
        site = web.TCPSite(runner, host, bind_port)
        await site.start()
        self._http_runner = runner
        bound = runner.addresses[0][1] if runner.addresses else bind_port
        return int(bound)

    # ---- Startup & Lifecycle ----

    async def start(self) -> None:
        # Files parked for Undo by a previous run were never restored, so finish deleting them.
        shutil.rmtree(self._pending_delete_dir(), ignore_errors=True)
        connector = aiohttp.TCPConnector(limit=12)
        self.session = aiohttp.ClientSession(connector=connector)
        await self.solar.start()

        solar_state = self._effective_solar_state(self.db.get_active_theme())
        self._last_solar_phase = solar_state.phase
        self._last_solar_is_dark = solar_state.is_dark

        self.bus = await MessageBus().connect()
        self.dbus_iface = AuraDBusInterface(self)
        self.bus.export(DBUS_PATH, self.dbus_iface)
        await self.bus.request_name(DBUS_NAME)
        await self._subscribe_screensaver_signals()

        try:
            http_port = await self.start_http_api()
            LOG.info("Loopback UI API listening on http://127.0.0.1:%d", http_port)
        except Exception as exc:
            LOG.warning("Failed starting loopback UI API: %s", exc)

        await self.music.start(self.session)

        # Resume schedule from last shown wallpaper if recently rotated
        last_hist = self.db.get_last_history_entry()
        current_wp = self.db.get_current_wallpaper()
        now = time.time()
        if last_hist and current_wp and self._resolve_wallpaper_file(current_wp):
            elapsed = now - float(last_hist["shown_at"])
            remaining = max(5.0, self.config.interval_minutes * 60.0 - elapsed)
            self._next_rotation_at = now + remaining
        else:
            # First run or missing cached file -> rotate shortly after startup
            self._next_rotation_at = now + 2.0

        self._spawn_bg(self._scheduler_loop())
        self._spawn_bg(self._dusk_loop())
        self._spawn_bg(self._prefetch_loop())
        if current_wp is not None:
            self._spawn_bg(self._sync_solar_state_if_mismatched())
        active_theme = self.db.get_active_theme()
        if (
            active_theme["kind"] == "custom"
            and self.config.ollama_enabled
            and not (active_theme.get("queries") or {}).get("day")
        ):
            self._spawn_bg(self._async_expand_theme(active_theme["id"]))
        self._spawn_bg(self._backfill_theme_cards())
        self._prefetch_event.set()
        LOG.info(
            "aurad started on %dx%d | solar=%s (%s) | theme=%s",
            self.display_w,
            self.display_h,
            solar_state.phase,
            "dark" if solar_state.is_dark else "light",
            self.db.get_active_theme()["slug"],
        )

    async def run_forever(self) -> None:
        await self.start()
        try:
            await self._stop_event.wait()
        finally:
            await self.stop()

    def request_stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        self._prefetch_event.set()

    async def _subscribe_screensaver_signals(self) -> None:
        """Listen for ScreenSaver ActiveChanged so unlock cancels autonomous/managed overnight renders."""
        if self.bus is None:
            return
        try:
            def _on_bus_message(message: Any) -> None:
                if (
                    message.message_type == MessageType.SIGNAL
                    and message.interface == "org.freedesktop.ScreenSaver"
                    and message.member == "ActiveChanged"
                    and message.body
                ):
                    self._on_screensaver_active_changed(bool(message.body[0]))

            self.bus.add_message_handler(_on_bus_message)
            await self.bus.call(
                Message(
                    destination="org.freedesktop.DBus",
                    path="/org/freedesktop/DBus",
                    interface="org.freedesktop.DBus",
                    member="AddMatch",
                    signature="s",
                    body=[
                        "type='signal',interface='org.freedesktop.ScreenSaver',"
                        "member='ActiveChanged'"
                    ],
                )
            )
        except Exception as exc:  # noqa: BLE001
            LOG.debug("Could not subscribe to ScreenSaver ActiveChanged: %s", exc)

    def _on_screensaver_active_changed(self, active: bool) -> None:
        """Cancel autonomous or nightshift-managed overnight renders immediately when unlocked."""
        if active:
            return
        managed_running = (
            self._overnight_managed_task is not None
            and not self._overnight_managed_task.done()
        )
        if managed_running or self._overnight_auto_running:
            LOG.info("Screen unlocked during overnight render; cancelling in-flight render")
            self._overnight_cancel_event.set()

    async def stop(self) -> None:
        self._stop_event.set()
        self._overnight_cancel_event.set()
        self._finalize_pending_ban()
        self._idle_watch.stop()
        await self.music.stop()
        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        for ws in list(self._ws_clients):
            try:
                await ws.close()
            except Exception:
                pass
        self._ws_clients.clear()
        if self._http_runner is not None:
            await self._http_runner.cleanup()
            self._http_runner = None
        await self.solar.stop()
        if self.session is not None:
            await self.session.close()
        if self.bus is not None:
            self.bus.disconnect()
        self.db.close()

    # ---- Background Loops ----

    async def _scheduler_step(self, now: float | None = None) -> float:
        """Run one solar-transition and periodic-rotation scheduler pass and return sleep seconds."""
        now = time.time() if now is None else now
        active_theme = self.db.get_active_theme()
        solar_state = self._effective_solar_state(active_theme, now=now)

        # Detect solar phase boundary (night -> dawn -> day -> dusk -> night) or dark/light flip immediately
        phase_changed = (
            self._last_solar_phase is not None
            and solar_state.phase != self._last_solar_phase
        )
        dark_changed = (
            self._last_solar_is_dark is not None
            and solar_state.is_dark != self._last_solar_is_dark
        )
        if phase_changed or dark_changed:
            if (
                not self.is_paused(now)
                and self.config.pause_on_fullscreen
                and await is_fullscreen_or_inhibited()
            ):
                if not self._solar_deferred:
                    LOG.info(
                        "Deferring solar transition (%s, %s) while screen is locked/off",
                        solar_state.phase,
                        "dark" if solar_state.is_dark else "light",
                    )
                self._solar_deferred = True
            else:
                self._solar_deferred = False
                self._last_solar_phase = solar_state.phase
                self._last_solar_is_dark = solar_state.is_dark
                LOG.info(
                    "Solar transition detected -> %s (%s)",
                    solar_state.phase,
                    "dark" if solar_state.is_dark else "light",
                )
                if phase_changed:
                    if self.is_paused(now):
                        await self._reapply_current_palette()
                    else:
                        res = await self.rotate_now(skipped_early=False, gentle=True)
                        if not res.get("ok"):
                            await self._reapply_current_palette()
                else:
                    current_wp = self.db.get_current_wallpaper()
                    wp_ok = current_wp is not None and luma_matches_solar(
                        current_wp.get("mean_luma"),
                        (current_wp.get("palette") or {}).get("p90_luma"),
                        solar_state.phase,
                        solar_state.is_dark,
                    )
                    if not wp_ok and not self.is_paused(now):
                        res = await self.rotate_now(skipped_early=False, gentle=True)
                        if not res.get("ok"):
                            await self._reapply_current_palette()
                    else:
                        await self._reapply_current_palette()
                # Re-apply subtle color scheme after 5s in case Plasma's day/night switcher fired
                self._spawn_bg(self._delayed_color_reapply())
        else:
            self._solar_deferred = False

        # Hourly tick due?
        if now >= self._next_rotation_at:
            if self.is_paused(now):
                self._next_rotation_at = now + 60.0
            elif self.config.pause_on_low_battery_pct > 0 and is_low_battery(
                self.config.pause_on_low_battery_pct
            ):
                LOG.info("Deferring wallpaper swap on low battery")
                self._next_rotation_at = now + 300.0
            elif self.config.pause_on_fullscreen and await is_fullscreen_or_inhibited():
                LOG.info("Deferring wallpaper swap during fullscreen/inhibited session")
                self._next_rotation_at = now + 120.0
            else:
                await self.rotate_now(skipped_early=False, gentle=True)

        if self._stop_event.is_set():
            return 0.0

        now = time.time()
        solar_state = self.solar.current_state(solar_mode=self.config.solar_mode, now=now)
        next_wake = self._next_rotation_at
        for boundary in (solar_state.next_transition_at, solar_state.next_phase_at):
            if boundary is not None and boundary > now:
                next_wake = min(next_wake, boundary + 1.0)
        max_sleep = 30.0 if self._solar_deferred else 300.0
        return max(1.0, min(max_sleep, next_wake - now))

    async def _scheduler_loop(self) -> None:
        while not self._stop_event.is_set():
            sleep_for = await self._scheduler_step()
            if self._stop_event.is_set():
                break

            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=sleep_for)
            except asyncio.TimeoutError:
                pass

    async def _delayed_color_reapply(self) -> None:
        await asyncio.sleep(5.0)
        if self._theme_transition_task is not None and not self._theme_transition_task.done():
            return
        if not self._stop_event.is_set():
            await self._reapply_current_palette()

    async def _prefetch_loop(self) -> None:
        while not self._stop_event.is_set():
            more_ai = False  # the AI buffer is still short: come back after _ai_gap(), not 15 minutes
            try:
                now = time.time()
                theme = self.db.get_active_theme()
                solar_state = self._effective_solar_state(theme, now=now)
                if theme["kind"] != "favorites":
                    try:
                        await self._overnight_tick()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - never let it stop the prefetcher
                        LOG.warning("Overnight batch error: %s", exc)
                    await self.ensure_pool(theme, solar_state.phase, target=self.config.prefetch_target)
                    more_ai = await self._top_up_ai(theme, solar_state.phase, want=self._ai_ready_want())
                    if theme["kind"] == "music" and self.config.music_enabled and self.music.current_mood_dict() is not None:
                        await self._warm_music_quadrants(theme, solar_state)
                    # Pre-warm upcoming phase within 45 min of sunset/sunrise/phase shift
                    boundaries = [
                        t
                        for t in (solar_state.next_phase_at, solar_state.next_transition_at)
                        if t is not None and t > now
                    ]
                    soonest_boundary = min(boundaries) if boundaries else None
                    if soonest_boundary is not None and (soonest_boundary - now) <= 2700.0:
                        if solar_state.phase == "night":
                            upcoming = [("dawn", False), ("day", False)]
                        elif solar_state.phase == "dawn":
                            upcoming = [("day", False)]
                        elif solar_state.phase == "day":
                            upcoming = [("dusk", True), ("night", True)]
                        else:
                            upcoming = [("night", True)]
                        for next_phase, next_dark in upcoming:
                            await self.ensure_pool(
                                theme,
                                next_phase,
                                target=2,
                                target_is_dark=next_dark,
                            )
                            if not more_ai:  # the current light's buffer comes first
                                more_ai = await self._top_up_ai(
                                    theme, next_phase, want=self._ai_share(2), target_is_dark=next_dark
                                )
                self.cleanup_cache()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.debug("Prefetch worker error: %s", exc)

            self._prefetch_event.clear()
            wait = 900.0
            if more_ai:
                wait = max(5.0, self._ai_gap() - (time.time() - self._last_ai_gen_at))
            try:
                await asyncio.wait_for(self._prefetch_event.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass

    # ---- Fetching, Analysis & Pool Management ----

    def _queries_for_theme_and_phase(
        self, theme: dict[str, Any], solar_phase: str
    ) -> list[str]:
        key = "twilight" if solar_phase in ("dawn", "dusk") else solar_phase
        if theme["kind"] == "discover":
            det_dict = build_discover_queries(
                self.db.get_all_favorites(),
                self.db.get_recent_feedback(None, 40),
                self.db.get_global_taste(),
            )
            stored = theme.get("queries") or {}
            stored_age = time.time() - float(theme.get("updated_at") or 0.0)
            merged: list[str] = []
            if stored and stored_age < 6 * 3600:
                for q in stored.get(key) or stored.get("day") or []:
                    if q not in merged:
                        merged.append(q)
            for q in det_dict.get(key) or det_dict.get("day") or []:
                if q not in merged:
                    merged.append(q)
            return merged[:8]

        if theme["kind"] == "music":
            mood_target, _ = self._active_music_context(theme)
            if mood_target:
                mq = build_music_queries(mood_target, theme.get("taste_profile"))
                return list(mq.get(key) or mq.get("day") or [theme["prompt"]])

        q_dict = theme.get("queries") or {}
        if not q_dict or not q_dict.get("day"):
            q_dict = build_deterministic_queries(
                theme["prompt"], theme.get("taste_profile")
            )
            self.db.update_theme_queries(theme["id"], q_dict)

        base_queries = list(q_dict.get(key) or q_dict.get("day") or [theme["prompt"]])
        if theme["kind"] == "custom" and self._is_music_reactive(theme):
            mood_target, _ = self._active_music_context(theme)
            if mood_target:
                mq = build_music_queries(
                    mood_target,
                    theme.get("taste_profile"),
                    base_prompt=str(theme.get("prompt") or ""),
                )
                merged: list[str] = []
                for q in list(mq.get(key) or mq.get("day") or []) + base_queries:
                    if q not in merged:
                        merged.append(q)
                return merged[:8]
        return base_queries

    async def _warm_music_quadrants(self, theme: dict[str, Any], solar_state: SolarState) -> None:
        """Keep a few opposite-mood wallpapers cached for live music shifts."""
        if self.session is None or theme["kind"] != "music" or self._fetch_lock.locked():
            return
        async with self._fetch_lock:
            ready = self._ready_queued_candidates(
                theme["id"], solar_state.phase, solar_state.is_dark, require_unseen=True, limit=25
            )
            if len(ready) >= max(4, self.config.prefetch_target + 2):
                return
            taste = theme.get("taste_profile") or {}
            quadrants = (
                {"label": "Calm Cool", "energy": 0.25, "valence": 0.45, "warmth": 0.25, "visual_motifs": ["misty forest lake", "quiet blue rain"]},
                {"label": "Warm Energetic", "energy": 0.85, "valence": 0.78, "warmth": 0.85, "visual_motifs": ["glowing city market", "warm sunset skyline"]},
            )
            queries: list[str] = []
            key = "twilight" if solar_state.phase in ("dawn", "dusk") else solar_state.phase
            for quad in quadrants:
                q_map = build_music_queries(quad, taste)
                for q in (q_map.get(key) or q_map.get("day") or [])[:1]:
                    if q not in queries:
                        queries.append(q)
            if not queries:
                return
            try:
                cands = await self.providers.search_all(
                    self.session,
                    queries,
                    solar_phase=solar_state.phase,
                    db=self.db,
                    exclude_seen=False,
                    page=1,
                    limit_per_provider=4,
                )
                fresh = [
                    c for c in cands
                    if self.db.get_wallpaper_by_external(c.source, c.external_id) is None
                ][:3]
                if fresh:
                    staged = await self._stage_pool_candidates(
                        [(1.0, c) for c in fresh],
                        limit=2,
                        solar_phase=solar_state.phase,
                        effective_is_dark=solar_state.is_dark,
                        strict_luma=True,
                        exclude_seen=False,
                        solar_state=solar_state,
                        prompt_terms=extract_keywords(" ".join(queries), limit=6),
                        boost_tags=list(taste.get("boost_tags") or []),
                        avoid_tags=list(taste.get("avoid_tags") or []),
                        vis_pref=None,
                        recent_sources=[],
                    )
                    if staged:
                        await self._vet_and_queue(
                            theme,
                            staged,
                            solar_phase=solar_state.phase,
                            effective_is_dark=solar_state.is_dark,
                            taste=taste,
                            vision_on=bool(self.llm.status().get("vision_enabled")),
                        )
            except Exception as exc:
                LOG.debug("Music quadrant pre-warm skipped: %s", exc)

    def _ready_queued_candidates(
        self,
        theme_id: int,
        solar_phase: str,
        effective_is_dark: bool,
        *,
        require_unseen: bool = True,
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        existing = self.db.get_queued_candidates(
            theme_id, solar_phase, require_unseen=require_unseen, limit=limit
        )
        allow_ai = bool(self.config.ai_wallpapers_enabled)
        return [
            wp
            for wp in existing
            if (allow_ai or wp.get("source") != "ai_gen")
            and self._resolve_wallpaper_file(wp) is not None
            and luma_matches_solar(
                wp.get("mean_luma"),
                (wp.get("palette") or {}).get("p90_luma"),
                solar_phase,
                effective_is_dark,
            )
        ]

    def _local_ai_paths(self) -> tuple[Path, Path]:
        base = Path(os.path.expanduser(self.config.local_ai_dir))
        return base / "bin" / "sd-cli", base / "models"

    def _local_backend(self) -> str:
        """What the installed sd-cli draws on (cuda, vulkan, rocm or cpu)."""
        return local_build(self._local_ai_paths()[0]).backend

    def _cloudflare_token(self) -> str | None:
        return self.secrets.get_key("cloudflare") if self.config.cloudflare_account_id else None

    def image_generation_status(self) -> dict[str, Any]:
        """What the applet shows about AI image generators (no secrets)."""
        sd_binary, model_dir = self._local_ai_paths()
        local = local_model_status(model_dir, sd_binary, self.config.local_ai_model)
        models = []
        for key, model in LOCAL_MODELS.items():
            st = local_model_status(model_dir, sd_binary, key)
            models.append(
                {
                    "key": key,
                    "label": model.label,
                    "short": model.short,
                    "weight": model.weight,
                    "installed": bool(st["installed"]),
                    "ram_gb": local_model_ram_gb(key) if st["installed"] else None,
                }
            )
        heavy = [m for m in models if m["weight"] == "heavy" and m["installed"]]
        auto = {
            "key": AUTO_LOCAL_MODEL,
            "label": "Alternate " + " and ".join(LOCAL_MODELS[k].short for k in HEAVY_LOCAL_MODELS),
            "weight": "auto",
            "installed": bool(heavy),
            "ram_gb": max((m["ram_gb"] for m in heavy), default=None),
        }
        models.append(auto)
        if self.config.local_ai_model == AUTO_LOCAL_MODEL:
            local = {
                "installed": bool(heavy) or bool(local["installed"]),
                "model": AUTO_LOCAL_MODEL,
                "label": auto["label"],
            }
        usage = self.db.get_model_usage(list(LOCAL_MODELS))
        votes = self.db.get_model_votes(list(LOCAL_MODELS))
        model_votes = {
            key: {
                "made": int(usage.get(key, {}).get("made", 0)),
                "liked": sum(1 for v in votes if v["model"] == key and v["vote"] > 0),
                "disliked": sum(1 for v in votes if v["model"] == key and v["vote"] < 0),
            }
            for key in LOCAL_MODELS
        }
        return {
            "cloudflare": bool(self.config.cloudflare_account_id and self.secrets.get_key("cloudflare")),
            "cloudflare_account_id": self.config.cloudflare_account_id,
            "local_installed": bool(local["installed"]),
            "local_backend": self._local_backend() if sd_binary.is_file() else "",
            # What to type to get the drawing program and models (shown in Configure).
            "local_install_command": (
                ("aura" if self.paths.data_dir.name == "aura" else "aura-theme-generator")
                + " local-ai install"
            ),
            "local_enabled": bool(self.config.local_ai_enabled),
            "local_model": local["model"],
            "local_label": local["label"],
            "local_models": models,
            "model_votes": model_votes,
            "on_ac_power": is_on_ac_power(),
            "overnight": self._overnight_status(),
        }

    def _resolve_local_model(
        self, theme: dict[str, Any], solar_phase: str, scene: str, flying: str = ""
    ) -> tuple[str, str]:
        """The local model to draw this scene with, and why (local_ai_model = "auto" chooses).
        A scene with a flying touch goes to the one model that draws them (FLYING_TOUCH_MODEL)."""
        key = self.config.local_ai_model
        if key != AUTO_LOCAL_MODEL:
            return key, ""
        sd_binary, model_dir = self._local_ai_paths()
        heavy = [k for k in HEAVY_LOCAL_MODELS if local_model_status(model_dir, sd_binary, k)["installed"]]
        if not heavy:
            return DEFAULT_LOCAL_MODEL, "no heavier model is downloaded"
        if flying and FLYING_TOUCH_MODEL in heavy:
            # No RAM check here: an Ollama fallback for the scene may still be unloading, and the
            # render waits for enough free RAM anyway. ERNIE would leave the flying thing out.
            return FLYING_TOUCH_MODEL, f"{LOCAL_MODELS[FLYING_TOUCH_MODEL].short} draws flying touches ({flying})"
        choice = choose_model(
            heavy,
            theme_id=theme.get("id"),
            phase=solar_phase,
            scene=scene,
            votes=[ModelVote(**v) for v in self.db.get_model_votes(heavy)],
            last_used={m: u["last"] for m, u in self.db.get_model_usage(heavy).items()},
            rng=self.rng,
            labels={k: LOCAL_MODELS[k].short for k in heavy},
        )
        # Skip a model that cannot fit in the RAM free right now if another one can.
        free = free_ram_gb()
        fits = [m for m in choice.ranked if free is None or local_model_ram_gb(m) <= free]
        pick = fits[0] if fits else choice.model
        if pick != choice.model:
            return pick, f"{choice.reason}; {LOCAL_MODELS[pick].short} fits in the free RAM"
        return pick, choice.reason

    def _flying_touch_drawable(self) -> bool:
        """Roll a flying touch only when Krea 2 (FLYING_TOUCH_MODEL) would draw it now: the local
        model is Krea 2, or auto with Krea 2 downloaded and fitting in the free RAM. ERNIE and
        Z-Image leave flying things out (flying-test, 2026-12-03)."""
        if not self.config.local_ai_enabled:
            return False
        if self.config.local_ai_model not in (FLYING_TOUCH_MODEL, AUTO_LOCAL_MODEL):
            return False
        sd_binary, model_dir = self._local_ai_paths()
        if not local_model_status(model_dir, sd_binary, FLYING_TOUCH_MODEL)["installed"]:
            return False
        free = free_ram_gb()
        return free is None or local_model_ram_gb(FLYING_TOUCH_MODEL) <= free

    def _has_ai_image_key(self) -> bool:
        if self.llm._get_key("gemini") or self.llm._get_key("openai") or self._cloudflare_token():
            return True
        if self.config.local_ai_enabled:
            sd_binary, model_dir = self._local_ai_paths()
            keys = (
                [*HEAVY_LOCAL_MODELS, DEFAULT_LOCAL_MODEL]
                if self.config.local_ai_model == AUTO_LOCAL_MODEL
                else [self.config.local_ai_model, DEFAULT_LOCAL_MODEL]
            )
            return any(
                local_model_status(model_dir, sd_binary, key)["installed"]
                for key in dict.fromkeys(keys)
            )
        return False

    def _ai_share(self, target: int) -> int:
        """AI wallpapers the rotation mixes into a pool of `target` (ai_wallpaper_ratio); 0 when off."""
        cfg = self.config
        if not cfg.ai_wallpapers_enabled or cfg.ai_wallpaper_ratio <= 0.0:
            return 0
        return max(1, round(max(target, cfg.prefetch_target) * cfg.ai_wallpaper_ratio))

    def _ai_ready_want(self) -> int:
        """AI wallpapers to keep ready for the active theme's current light (ai_ready_min, 4 by
        default), so flipping through quickly never runs out."""
        share = self._ai_share(self.config.prefetch_target)
        return max(self.config.ai_ready_min, share) if share else 0

    def _pool_fill(self, ready: list[dict[str, Any]], target: int) -> int:
        """How full a pool is for photo fetching: AI wallpapers count only up to their share, so the
        extra ones kept ready for quick flipping never stop photos being fetched."""
        ai = sum(1 for wp in ready if wp.get("source") == "ai_gen")
        return len(ready) - ai + min(ai, self._ai_share(target))

    def _ai_gap(self) -> float:
        """Seconds from one AI draw to the next: 30, doubling after each draw in a row that produced
        no picture, up to 15 minutes. A rejected picture or a busy computer does not slow it."""
        return min(900.0, 30.0 * (2 ** min(self._ai_fail_streak, 5)))

    def _only_local_can_draw(self) -> bool:
        """Every cloud image generator is unset or resting after a quota (_ai_cooldowns)."""
        cloud = {
            "gemini": self.llm._get_key("gemini"),
            "openai": self.llm._get_key("openai"),
            "cloudflare": self._cloudflare_token(),
        }
        return all(not key or _cooling_down(self._ai_cooldowns, name) for name, key in cloud.items())

    def _ai_context(self, theme: dict[str, Any]) -> dict[str, Any]:
        """Taste and scoring inputs for drawing an AI wallpaper for `theme`."""
        discover = theme["kind"] == "discover"
        taste = self.db.get_global_taste() if discover else (theme.get("taste_profile") or {})
        return {
            "taste": taste,
            "prompt_terms": extract_keywords(theme["prompt"], limit=8),
            "boost_tags": list(taste.get("boost_tags") or []),
            "avoid_tags": list(taste.get("avoid_tags") or []),
            "vis_pref": build_visual_preference(
                self.db.get_feedback_visual_samples(None if discover else theme["id"])
            ),
            "recent_sources": [str(h.get("source") or "") for h in self.db.get_recent_history(5)],
        }

    async def _top_up_ai(
        self,
        theme: dict[str, Any],
        solar_phase: str,
        *,
        want: int,
        target_is_dark: bool | None = None,
    ) -> bool:
        """Draw one AI wallpaper for `(theme, solar_phase)` when fewer than `want` are ready and
        unseen. Runs apart from the photo fetch lock, so photos keep coming while it draws.
        True when the buffer is still short and another draw can follow after `_ai_gap()`."""
        cfg = self.config
        if (
            want <= 0
            or theme["kind"] == "favorites"
            or self.session is None
            or not cfg.ai_wallpapers_enabled
            or not self._has_ai_image_key()
        ):
            return False
        solar_state = self.solar.current_state(solar_mode=cfg.solar_mode)
        is_dark = (
            bool(target_is_dark)
            if target_is_dark is not None
            else solar_phase == "night" or (solar_phase in ("dawn", "dusk") and solar_state.is_dark)
        )

        def ready_ai() -> int:
            ready = self._ready_queued_candidates(theme["id"], solar_phase, is_dark, limit=80)
            return sum(1 for wp in ready if wp.get("source") == "ai_gen")

        if ready_ai() >= want or time.time() < self._ai_backoff_until:
            return False
        if self._ai_lock.locked() or time.time() - self._last_ai_gen_at < self._ai_gap():
            return True
        if self._only_local_can_draw():
            # Don't write a scene (an LLM call) for a model that can't draw now, and don't count it
            # as a failure: look again after the gap.
            if not cfg.local_ai_enabled or not is_on_ac_power():
                return False
            busy = await local_idle_reason(
                local_model_ram_gb(DEFAULT_LOCAL_MODEL), self._local_backend()
            )
            if busy:
                LOG.debug("AI top-up waits for the local model: %s", busy)
                self._last_ai_gen_at = time.time()
                return True
        async with self._ai_lock:
            ctx = self._ai_context(theme)
            item = await self._generate_and_stage_ai_wallpaper(
                theme,
                solar_phase=solar_phase,
                effective_is_dark=is_dark,
                solar_state=solar_state,
                quiet=True,
                **ctx,
            )
            added = 0
            if item is not None:
                added = await self._vet_and_queue(
                    theme,
                    [item],
                    solar_phase=solar_phase,
                    effective_is_dark=is_dark,
                    taste=ctx["taste"],
                    vision_on=bool(self.llm.status().get("vision_enabled")),
                )
        note = ""
        if not self._last_ai_gen_cancelled:
            waiting = item is None and "waiting:" in self._last_ai_error
            if item is not None:  # drawing works, even if the picture was not kept
                self._ai_fail_streak = 0
            elif not waiting:
                self._ai_fail_streak += 1
            if not added:
                outcome = (
                    "that picture was not kept" if item is not None
                    else "the computer was busy" if waiting
                    else f"that draw failed ({self._last_ai_error or 'no reason given'})"
                )
                note = f"; {outcome}, next try in {self._ai_gap():.0f} s"
        LOG.info(
            "AI wallpapers ready for %s (%s): %d of %d%s",
            theme.get("name") or theme.get("slug") or "the theme",
            solar_phase,
            have := ready_ai(),
            want,
            note,
        )
        return have < want and time.time() >= self._ai_backoff_until

    async def _direct_ai_scene(
        self,
        theme: dict[str, Any],
        *,
        solar_phase: str,
        is_dark: bool,
        taste: dict[str, Any],
        imaginative: bool | None = None,
        flying: str | bool | None = None,
    ) -> Scene | None:
        """Have the curator model write one specific scene; None falls back to the template.
        `flying`: "lanterns", True when it suits the theme, or False; None rolls FLYING_SHARE of
        imaginative touches when Krea 2 can draw it, by day or night (Cole, 2026-12-04)."""
        if self.session is None or self.llm.resolve_backend()[0] == "none":
            return None
        if imaginative is None:
            imaginative = bool(flying) or wants_imaginative_touch(self.config.ai_imagination, self.rng)
        if flying is None:
            flying = imaginative and self._flying_touch_drawable() and wants_flying_touch(self.rng)
        flying = flying if (flying and imaginative) else False
        mood_target, _ = self._active_music_context(theme)
        effective_kind = "custom" if (theme.get("kind") == "music" or mood_target) else str(theme.get("kind") or "custom")
        effective_prompt = str(theme.get("prompt") or "")
        effective_taste = dict(taste or {})
        if mood_target:
            motifs = [str(m).strip() for m in (mood_target.get("visual_motifs") or []) if str(m).strip()]
            mood_bits = [
                str(mood_target.get("label") or "").strip(),
                str(mood_target.get("texture") or "").strip(),
                ", ".join(motifs[:3]),
            ]
            mood_desc = " — ".join(b for b in mood_bits if b)
            if mood_desc:
                effective_prompt = f"{effective_prompt}; music mood: {mood_desc}".strip("; ")
            notes = list(effective_taste.get("steering_notes") or [])
            if mood_desc:
                notes = (notes + [f"Music mood: {mood_desc}"])[-6:]
                effective_taste["steering_notes"] = notes
            if motifs:
                boosts = list(effective_taste.get("subject_boosts") or [])
                effective_taste["subject_boosts"] = list(dict.fromkeys(motifs[:3] + boosts))[:8]

        favorite_titles = (
            [str(f.get("title") or "") for f in self.db.get_all_favorites()[:8]]
            if theme.get("kind") not in ("custom", "music")
            else []
        )
        try:
            if theme.get("id") is not None:
                effective_taste["direction"] = self.db.get_meta(f"theme_direction_{theme['id']}")
            scene = await direct_scene(
                self.session,
                self.llm,
                theme_name=str(theme.get("name") or ""),
                theme_prompt=effective_prompt,
                theme_kind=effective_kind,
                theme_id=int(theme["id"]) if effective_kind == "custom" else None,
                solar_phase=solar_phase,
                is_dark=is_dark,
                theme_taste=effective_taste if effective_kind == "custom" else {},
                global_taste=self.db.get_global_taste(),
                examples=self.db.get_ai_examples(60),
                recent_scenes=self.db.get_recent_ai_scenes(int(theme["id"]), 4),
                favorite_titles=favorite_titles,
                imaginative=imaginative,
                flying=flying,
            )
        except Exception as exc:  # the template prompt still works
            LOG.warning("Art direction failed, using the template prompt: %s", exc)
            return None
        if scene is not None:
            LOG.info(
                "AI scene via %s (imaginative touch: %s): %s",
                scene.provider,
                (f"yes, flying: {scene.flying}" if scene.flying else "yes") if scene.imaginative else "no",
                scene.scene,
            )
        return scene

    async def handle_preview_ai_scenes(
        self,
        theme_key: str = "",
        count: int = 3,
        imaginative: bool | None = None,
        phase: str = "",
        flying: str | bool | None = None,
    ) -> dict[str, Any]:
        """Scenes the art director would paint for a theme, without generating images."""
        theme = self.db.get_theme(theme_key) if theme_key else self.db.get_active_theme()
        if theme is None:
            return {"ok": False, "error": f"No theme called {theme_key!r}"}
        solar_state = self.solar.current_state(solar_mode=self.config.solar_mode)
        if phase in ("dawn", "day", "dusk", "night"):
            is_dark = phase in ("dusk", "night")
        else:
            phase, is_dark = solar_state.phase, solar_state.is_dark
        taste = (
            self.db.get_global_taste()
            if theme["kind"] == "discover"
            else (theme.get("taste_profile") or {})
        )
        scenes: list[dict[str, Any]] = []
        for _ in range(max(1, min(6, int(count)))):
            scene = await self._direct_ai_scene(
                theme, solar_phase=phase, is_dark=is_dark, taste=taste, imaginative=imaginative, flying=flying
            )
            if scene is None:
                break
            local_key, local_reason = self._resolve_local_model(theme, phase, scene.scene, scene.flying)
            scenes.append(
                {
                    "scene": scene.scene,
                    "title": scene.title,
                    "prompt": scene.prompt,
                    "imaginative": scene.imaginative,
                    "flying": scene.flying,
                    "provider": scene.provider,
                    "local_model": local_key,
                    "local_reason": local_reason,
                }
            )
        return {
            "ok": bool(scenes),
            "theme": theme["name"],
            "phase": phase,
            "is_dark": is_dark,
            "scenes": scenes,
            **({} if scenes else {"error": "The curator model did not answer."}),
        }

    async def _generate_and_stage_ai_wallpaper(
        self,
        theme: dict[str, Any],
        *,
        solar_phase: str,
        effective_is_dark: bool,
        solar_state: SolarState,
        taste: dict[str, Any],
        prompt_terms: list[str],
        boost_tags: list[str],
        avoid_tags: list[str],
        vis_pref: Any,
        recent_sources: list[str],
        allow_relaxed_luma: bool = False,
        overnight: bool = False,
        quiet: bool = False,
        mood_target: dict[str, Any] | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> dict[str, Any] | None:
        """Draw one AI wallpaper and stage it. `overnight`: local model only (cloud allowances are
        for the day), at the screen's full size as far as the model draws it cleanly."""
        self._last_ai_gen_cancelled = False
        if cancel_event is not None and cancel_event.is_set():
            self._last_ai_gen_cancelled = True
            return None
        if not self.config.ai_wallpapers_enabled or self.session is None:
            return None
        if not self._has_ai_image_key():
            return None
        gemini_key = None if overnight else self.llm._get_key("gemini")
        openai_key = None if overnight else self.llm._get_key("openai")
        sd_binary, model_dir = self._local_ai_paths()
        use_local = self.config.local_ai_enabled

        self._last_ai_gen_at = time.time()
        directed = await self._direct_ai_scene(
            theme, solar_phase=solar_phase, is_dark=effective_is_dark, taste=taste
        )
        if cancel_event is not None and cancel_event.is_set():
            self._last_ai_gen_cancelled = True
            return None
        if directed is not None:
            prompt_text, title, gen_prompt = directed.prompt, directed.title, directed.scene
        else:
            prompt_text, title = build_wallpaper_prompt(
                str(theme.get("prompt") or "scenic landscape"),
                solar_phase=solar_phase,
                is_dark=effective_is_dark,
                taste_profile=taste,
                rng=self.rng,
            )
            gen_prompt = prompt_text
        local_key, local_reason = (
            self._resolve_local_model(theme, solar_phase, gen_prompt, directed.flying if directed else "")
            if use_local
            else (self.config.local_ai_model, "")
        )
        gen_res = await generate_ai_wallpaper_detailed(
            self.session,
            gemini_api_key=gemini_key,
            openai_api_key=openai_key,
            openai_base_url=self.config.llm_openai_base_url,
            model=self.config.ai_wallpaper_model,
            prompt=prompt_text,
            cache_dir=self.paths.wallpapers_cache_dir,
            display_w=self.display_w,
            display_h=self.display_h,
            cloudflare_account_id=None if overnight else self.config.cloudflare_account_id,
            cloudflare_api_token=None if overnight else self._cloudflare_token(),
            local_sd_binary=sd_binary if use_local else None,
            local_model_dir=model_dir if use_local else None,
            local_model_key=local_key,
            local_megapixels=self.display_w * self.display_h / 1_000_000 if overnight else None,
            cooldowns=self._ai_cooldowns,
            cancel_event=cancel_event,
        )
        if gen_res.cancelled:
            self._last_ai_gen_cancelled = True
            LOG.info("AI wallpaper render cancelled: %s", gen_res.error)
            return None
        if gen_res.image is None and overnight:
            LOG.info("Overnight wallpaper not drawn: %s", gen_res.error)
            return None
        if gen_res.image is None:
            self._last_ai_error = gen_res.error
            # A cloud quota already skips that generator for its cooldown (_ai_cooldowns); pausing all
            # AI drawing too would also hold back the local model, the main source once quotas run out.
            if gen_res.quota_exceeded and not use_local:
                self._ai_backoff_until = time.time() + 900.0
            if gen_res.error and not quiet:  # background top-ups don't put up a banner
                self._last_error = gen_res.error
                self.emit_state_changed()
            return None

        gen = gen_res.image
        self._clear_ai_error_state()
        if gen.provider == "local":
            LOG.info(
                "Drawn on this computer by %s%s",
                LOCAL_MODELS[gen.model].label if gen.model in LOCAL_MODELS else gen.model,
                f" ({local_reason})" if local_reason else "",
            )

        try:
            feats = analyze_image(gen.path)
        except Exception:
            gen.path.unlink(missing_ok=True)
            return None

        if self.db.is_phash_banned(feats.phash, max_hamming=6):
            gen.path.unlink(missing_ok=True)
            return None
        if not allow_relaxed_luma and not luma_matches_solar(
            feats.mean_luma, feats.p90_luma, solar_phase, effective_is_dark
        ):
            LOG.info(
                "Generated AI wallpaper %s failed strict solar luma (mean=%.3f p90=%.3f phase=%s dark=%s)",
                gen.path.name,
                feats.mean_luma,
                feats.p90_luma,
                solar_phase,
                effective_is_dark,
            )
            gen.path.unlink(missing_ok=True)
            return None

        tags = list(dict.fromkeys([*prompt_terms[:5], solar_phase, "ai_generated"]))
        base_score = score_candidate(
            feats,
            tags=tags,
            title=title,
            source="ai_gen",
            target_luma_range=solar_state.target_luma_range,
            display_w=self.display_w,
            display_h=self.display_h,
            prompt_terms=prompt_terms,
            boost_tags=boost_tags,
            avoid_tags=avoid_tags,
            visual_pref=vis_pref,
            recent_sources=recent_sources,
            mood_target=mood_target,
        )
        palette_meta = {
            "dominant_hue_deg": feats.dominant_hue_deg,
            "accent_hue_deg": feats.accent_hue_deg,
            "accent_chroma": feats.accent_chroma,
            "swatches_hex": feats.swatches_hex,
            "p90_luma": feats.p90_luma,
        }
        wp = self.db.upsert_wallpaper(
            source="ai_gen",
            external_id=gen.external_id,
            url_full="",
            url_thumb="",
            title=title,
            author=_AI_AUTHORS.get(gen.provider, gen.provider),
            author_url="",
            source_url="",
            license_name="AI Generated",
            width=feats.width,
            height=feats.height,
            phash=feats.phash,
            local_path=str(gen.path),
            mean_luma=feats.mean_luma,
            saturation=feats.saturation,
            busyness=feats.busyness,
            dominant_hue=feats.dominant_hue_deg,
            palette=palette_meta,
            tags=tags,
            gen_prompt=gen_prompt,
            gen_model=gen.model,
            gen_batch=OVERNIGHT_BATCH if overnight else "",
        )
        return {
            "id": int(wp["id"]),
            "wp": wp,
            "local_path": str(gen.path),
            "title": title,
            "source": "ai_gen",
            "base_score": base_score,
        }

    async def _vet_and_queue(
        self,
        theme: dict[str, Any],
        staged: list[dict[str, Any]],
        *,
        solar_phase: str,
        effective_is_dark: bool,
        taste: dict[str, Any],
        vision_on: bool,
    ) -> int:
        """Vision-check staged wallpapers (when on), drop rejects, queue the rest; returns how many."""
        vet_scores: dict[int, tuple[float, bool, str]] = {}
        if staged and vision_on and self.session is not None:
            rubric = list(taste.get("aesthetic_rubric") or [])
            avoid_subj = list(taste.get("avoid_subjects") or taste.get("avoid_tags") or [])
            for start in range(0, len(staged), 4):
                batch = staged[start : start + 4]
                batch_scores = await vet_candidates_batch(
                    self.llm,
                    self.session,
                    batch,
                    theme_prompt=theme["prompt"],
                    aesthetic_rubric=rubric,
                    avoid_subjects=avoid_subj,
                    solar_phase=solar_phase,
                    is_dark=effective_is_dark,
                )
                vet_scores.update(batch_scores)

        added = 0
        for item in staged:
            wp_id = item["id"]
            final_score = item["base_score"]
            if wp_id in vet_scores:
                fit, reject, reason = vet_scores[wp_id]
                if reject:
                    LOG.info("Vision rejected candidate #%d (%s): %s", wp_id, item["source"], reason)
                    self.db.set_wallpaper_rejected(wp_id)
                    Path(item["local_path"]).unlink(missing_ok=True)
                    continue
                final_score = float(final_score) + (fit - 0.5) * 4.0
            self.db.link_wallpaper_theme(wp_id, theme["id"], solar_phase, final_score)
            added += 1
        return added

    # ---- Overnight batch: full-size AI wallpapers while nobody uses the computer ----

    def _effective_overnight_window(
        self, now: float | None = None
    ) -> tuple[int, int, NightshiftSchedule | None]:
        """Return (start_min, end_min, nightshift_schedule) using nightshiftd when active."""
        cfg = self.config
        ns = read_nightshift_schedule(now=now)
        if ns is not None and ns.managed:
            return ns.start_min, ns.end_min, ns
        return cfg.overnight_start_hour * 60, cfg.overnight_end_hour * 60, None

    def _predict_overnight(self, now: float | None = None) -> OvernightPrediction:
        cfg = self.config
        ts_now = time.time() if now is None else now
        local_now = datetime.fromtimestamp(ts_now)
        start_min, end_min, _ns = self._effective_overnight_window(ts_now)
        since = window_start_minutes(local_now, start_min).timestamp()
        history_rows = self.db.get_cycling_history(
            since - (AUTO_LOOKBACK_DAYS + 2) * 86400.0,
            since,
        )
        theme = self.db.get_active_theme()
        queued = (
            {}
            if theme["kind"] == "favorites"
            else self.db.queued_ai_by_phase(int(theme["id"]))
        )
        rejected_since = self.db.count_rejected_ai_batch_since(OVERNIGHT_BATCH, since)
        return predict_overnight_plan(
            history_rows,
            now=local_now,
            start_hour=start_min // 60,
            end_hour=end_min // 60,
            start_min=start_min,
            end_min=end_min,
            ai_wallpaper_ratio=cfg.ai_wallpaper_ratio,
            solar_mode=cfg.solar_mode,
            queued_by_phase=queued,
            rejected_since=rejected_since,
            cache_max_mb=cfg.cache_max_mb,
            fallback_count=AUTO_DEFAULT_COUNT,
        )

    def _overnight_status(self, now: float | None = None) -> dict[str, Any]:
        cfg = self.config
        ts_now = time.time() if now is None else now
        local_now = datetime.fromtimestamp(ts_now)
        start_min, _end_min, ns = self._effective_overnight_window(ts_now)
        since = window_start_minutes(local_now, start_min).timestamp()
        w, h = self.display_w, self.display_h
        mode = cfg.overnight_ai_mode
        prediction_dict: dict[str, Any] | None = None
        if mode == "auto":
            plan = self._predict_overnight(now)
            count = plan.target
            prediction_dict = {
                "target": plan.target,
                "to_draw": plan.to_draw,
                "already_queued": plan.already_queued,
                "phase_targets": plan.phase_targets,
                "phase_deficits": plan.phase_deficits,
                "phase_weights": {k: round(v, 3) for k, v in plan.phase_weights.items()},
                "history_days": plan.history_days,
                "predicted_daily_cycles": round(plan.predicted_daily_cycles, 1),
                "effective_ai_share": round(plan.effective_ai_share, 3),
                "cap": plan.cap,
                "used_fallback": plan.used_fallback,
            }
        elif mode == "fixed":
            count = cfg.overnight_ai_count
        else:
            count = 0
        payload: dict[str, Any] = {
            "mode": mode,
            "count": count,
            "fixed_count": cfg.overnight_ai_count,
            "start_hour": cfg.overnight_start_hour,
            "end_hour": cfg.overnight_end_hour,
            "drawn_last_window": self.db.count_ai_batch_since(OVERNIGHT_BATCH, since),
            "waiting": self.db.count_unseen_ai_batch(OVERNIGHT_BATCH),
            "running_now": bool(
                self._overnight_manual_task is not None and not self._overnight_manual_task.done()
            ),
            "running_managed": bool(
                self._overnight_managed_task is not None and not self._overnight_managed_task.done()
            ),
            "screen": [w, h],
            "daytime_size": list(generation_size(w, h)),
            # What each local model draws overnight: the screen's size, or less where it repeats objects.
            "sizes": {
                key: list(generation_size(w, h, megapixels=local_render_mp(key, w, h, w * h / 1_000_000)))
                for key in LOCAL_MODELS
            },
        }
        if ns is not None:
            payload["nightshift"] = {
                "managed": True,
                "start": format_minute_hhmm(ns.start_min),
                "end": format_minute_hhmm(ns.end_min),
                "state": ns.state,
                "overnight_ready": ns.overnight_ready,
            }
        if prediction_dict is not None:
            payload["prediction"] = prediction_dict
        return payload

    async def _overnight_idle(self, *, require_lock: bool = True) -> bool:
        """Nobody is using the computer: the session is locked (when required), it is plugged in
        and CPU, GPU and RAM are free (the generator checks the chosen model's exact RAM need again)."""
        if require_lock and not await is_session_locked():
            return False
        if not is_on_ac_power():
            return False
        busy = await local_idle_reason(
            local_model_ram_gb(DEFAULT_LOCAL_MODEL), self._local_backend()
        )
        if busy:
            LOG.debug("Overnight batch %s", busy)
        return busy is None

    async def _sleep_until_stopped(self, seconds: float) -> bool:
        """Sleep up to `seconds`, returning True if shutdown was requested."""
        if self._stop_event.is_set():
            return True
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=max(0.0, float(seconds)))
            return True
        except asyncio.TimeoutError:
            return self._stop_event.is_set()

    async def _sleep_until_stopped_or_cancelled(self, seconds: float) -> bool:
        """Sleep up to `seconds`, returning True if shutdown or overnight cancel was requested."""
        if self._stop_event.is_set() or self._overnight_cancel_event.is_set():
            return True
        stop_task = asyncio.create_task(self._stop_event.wait())
        cancel_task = asyncio.create_task(self._overnight_cancel_event.wait())
        try:
            done, pending = await asyncio.wait(
                {stop_task, cancel_task},
                timeout=max(0.0, float(seconds)),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()
            for t in pending:
                try:
                    await t
                except asyncio.CancelledError:
                    pass
            return bool(done) or self._stop_event.is_set() or self._overnight_cancel_event.is_set()
        except asyncio.CancelledError:
            for t in (stop_task, cancel_task):
                if not t.done():
                    t.cancel()
            for t in (stop_task, cancel_task):
                try:
                    await t
                except asyncio.CancelledError:
                    pass
            raise

    async def handle_reflect_now(self, theme_slug: str = "") -> dict[str, Any]:
        """Run an immediate post-mortem reflection pass for `theme_slug` (or active theme)."""
        if self.session is None:
            return {"ok": False, "error": "daemon_not_started"}
        slug = str(theme_slug or "").strip()
        if slug:
            theme = self.db.get_theme(slug)
            if theme is None:
                for cand in self.db.list_themes():
                    if str(cand.get("name") or "").strip().lower() == slug.lower():
                        theme = cand
                        break
            if theme is None:
                return {"ok": False, "error": f"Unknown theme: {slug}"}
        else:
            theme = self.db.get_active_theme()
        if theme.get("kind") == "favorites":
            return {"ok": False, "error": "Favorites theme does not use AI reflection."}

        async with self._ai_lock:
            result = await run_reflection(
                self.db,
                self.llm,
                self.session,
                theme,
                ollama_model=self.config.overnight_reflect_model,
            )
        if result is None:
            return {"ok": False, "error": "Reflection LLM request failed."}

        self.db.set_meta(f"reflect_last_ts_{int(theme['id'])}", f"{time.time():.3f}")
        if result.updated_prompt or result.updated_taste or result.updated_queries:
            try:
                self._invalidate_queued_next()
            except Exception:
                pass
        self.emit_state_changed()
        return {"ok": True, "reflection": result.to_dict()}

    async def _maybe_reflect_overnight(
        self,
        theme: dict[str, Any],
        since: float,
        *,
        now: float | None = None,
        require_lock: bool = True,
    ) -> bool:
        """Run once-per-night holistic reflection when new chat or feedback arrived.

        `require_lock=False` is for nightshift-triggered batches: nightshiftd has already decided
        the computer is idle.
        """
        cfg = self.config
        if not cfg.overnight_reflect_enabled or self.session is None:
            return False
        if theme.get("kind") == "favorites":
            return False
        theme_id = int(theme["id"])
        meta_key = f"reflect_last_ts_{theme_id}"
        try:
            last_ts = float(self.db.get_meta(meta_key, "0") or 0.0)
        except (TypeError, ValueError):
            last_ts = 0.0
        if last_ts >= since:
            return False
        latest_act = self.db.get_latest_theme_activity_ts(theme_id)
        if latest_act is None:
            return False
        if last_ts > 0.0 and latest_act <= last_ts:
            return False
        if not await self._overnight_idle(require_lock=require_lock):
            return False

        try:
            async with self._ai_lock:
                res = await run_reflection(
                    self.db,
                    self.llm,
                    self.session,
                    theme,
                    ollama_model=cfg.overnight_reflect_model,
                )
        except Exception as exc:  # noqa: BLE001 - reflection must never block overnight draws
            LOG.warning("Overnight reflection failed: %s", exc)
            return False

        if res is None:
            return False
        ts = float(time.time() if now is None else now)
        self.db.set_meta(meta_key, f"{ts:.3f}")
        if res.updated_prompt or res.updated_taste or res.updated_queries:
            try:
                self._invalidate_queued_next()
            except Exception:
                pass
        LOG.info(
            "Overnight reflection (%s) for %s: %s%s",
            res.provider,
            res.theme_name or res.theme_slug,
            res.summary,
            f" [{'; '.join(res.notes)}]" if res.notes else "",
        )
        return True

    def handle_run_overnight_now(self) -> dict[str, Any]:
        """Start an immediate background pass for today's remaining overnight AI wallpaper budget."""
        cfg = self.config
        if not cfg.ai_wallpapers_enabled or not cfg.local_ai_enabled:
            return {"ok": False, "error": "Local AI wallpapers are currently disabled."}
        if cfg.overnight_ai_mode == "off":
            return {"ok": False, "error": "Overnight generation is off."}
        if self.session is None:
            return {"ok": False, "error": "Daemon session is not ready."}
        theme = self.db.get_active_theme()
        if theme["kind"] == "favorites":
            return {"ok": False, "error": "Favorites theme only cycles saved wallpapers."}
        if not is_on_ac_power():
            return {"ok": False, "error": "Plug in AC power to run local generation."}
        if self._overnight_manual_task is not None and not self._overnight_manual_task.done():
            return {"ok": True, "already_running": True, "overnight": self._overnight_status()}
        if cfg.overnight_ai_mode == "auto":
            if self._predict_overnight().to_draw <= 0:
                return {
                    "ok": True,
                    "started": False,
                    "already_stocked": True,
                    "overnight": self._overnight_status(),
                }
        elif cfg.overnight_ai_count <= 0:
            return {"ok": False, "error": "Overnight generation is off."}
        self._overnight_manual_task = self._spawn_bg(self._run_overnight_now_task())
        return {"ok": True, "started": True, "overnight": self._overnight_status()}

    async def _run_overnight_now_task(self) -> int:
        """Immediately draw today's remaining predicted (or fixed) overnight AI wallpapers."""
        cfg = self.config
        mode = cfg.overnight_ai_mode
        theme = self.db.get_active_theme()
        if theme["kind"] == "favorites" or mode == "off" or self.session is None:
            return 0
        plan = self._predict_overnight() if mode == "auto" else None
        budget = plan.to_draw if plan is not None else max(0, int(cfg.overnight_ai_count))
        if budget <= 0:
            return 0

        made = 0
        failures = 0
        consecutive_failures = 0
        busy_waits = 0
        max_failures = max(2, min(6, budget))
        LOG.info(
            "Overnight now: starting background pregeneration for %s (%d wallpaper%s)",
            theme.get("name") or theme.get("slug") or "the theme",
            budget,
            "" if budget == 1 else "s",
        )
        try:
            while not self._stop_event.is_set() and made < budget:
                active = self.db.get_active_theme()
                if int(active["id"]) != int(theme["id"]) or active["kind"] == "favorites":
                    LOG.info("Overnight now: stopping because active theme changed")
                    break
                if (
                    not cfg.ai_wallpapers_enabled
                    or not cfg.local_ai_enabled
                    or cfg.overnight_ai_mode == "off"
                ):
                    break
                if plan is not None:
                    queued = self.db.queued_ai_by_phase(int(theme["id"]))
                    raw_shortfall = sum(
                        max(0, plan.phase_targets.get(p, 0) - queued.get(p, 0))
                        for p in plan.phase_targets
                    )
                    if raw_shortfall <= 0:
                        break
                    phase = pick_phase_for_targets(queued, plan.phase_targets, plan.phase_weights)
                    if phase is None:
                        break
                else:
                    phase = pick_phase(self.db.queued_ai_by_phase(int(theme["id"])))

                if not is_on_ac_power():
                    LOG.info("Overnight now: stopping on battery power")
                    break
                if not await self._overnight_idle(require_lock=False):
                    busy_waits += 1
                    if busy_waits >= 10:
                        LOG.info("Overnight now: stopping after repeated busy waits")
                        break
                    if await self._sleep_until_stopped(30.0):
                        break
                    continue

                busy_waits = 0
                ok = await self._make_overnight_wallpaper(theme, phase)
                if ok:
                    made += 1
                    consecutive_failures = 0
                else:
                    failures += 1
                    consecutive_failures += 1
                    if failures >= max_failures or consecutive_failures >= 3:
                        LOG.info(
                            "Overnight now: stopping after %d failed/skipped attempt(s)",
                            failures,
                        )
                        break
                    if await self._sleep_until_stopped(15.0):
                        break
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            LOG.warning("Overnight now error: %s", exc)
        finally:
            self.cleanup_cache()
            current_task = asyncio.current_task()
            if self._overnight_manual_task is current_task:
                self._overnight_manual_task = None
            LOG.info("Overnight now: drew %d of %d wallpaper(s)", made, budget)
        return made

    def handle_trigger_overnight(self) -> dict[str, Any]:
        """Start a nightshift-managed overnight AI wallpaper batch."""
        cfg = self.config
        if not cfg.ai_wallpapers_enabled or not cfg.local_ai_enabled:
            return {"ok": False, "error": "Local AI wallpapers are currently disabled."}
        if cfg.overnight_ai_mode == "off" or (
            cfg.overnight_ai_mode == "fixed" and cfg.overnight_ai_count <= 0
        ):
            return {"ok": False, "error": "Overnight generation is off."}
        if self.session is None:
            return {"ok": False, "error": "Daemon session is not ready."}
        theme = self.db.get_active_theme()
        if theme["kind"] == "favorites":
            return {"ok": False, "error": "Favorites theme only cycles saved wallpapers."}
        if not is_on_ac_power():
            return {"ok": False, "error": "Plug in AC power to run local generation."}
        if (
            self._overnight_managed_task is not None and not self._overnight_managed_task.done()
        ) or (
            self._overnight_manual_task is not None and not self._overnight_manual_task.done()
        ):
            return {
                "ok": True,
                "started": False,
                "already_running": True,
                "overnight": self._overnight_status(),
            }
        ts_now = time.time()
        start_min, _end_min, _ns = self._effective_overnight_window(ts_now)
        since = window_start_minutes(datetime.fromtimestamp(ts_now), start_min).timestamp()
        if cfg.overnight_ai_mode == "auto":
            if self._predict_overnight(ts_now).to_draw <= 0:
                return {
                    "ok": True,
                    "started": False,
                    "already_stocked": True,
                    "overnight": self._overnight_status(ts_now),
                }
        else:
            drawn = self.db.count_ai_batch_since(OVERNIGHT_BATCH, since)
            if drawn >= cfg.overnight_ai_count:
                return {
                    "ok": True,
                    "started": False,
                    "already_stocked": True,
                    "overnight": self._overnight_status(ts_now),
                }
        self._overnight_cancel_event = asyncio.Event()
        self._overnight_managed_task = self._spawn_bg(self._run_overnight_managed_task())
        return {"ok": True, "started": True, "overnight": self._overnight_status(ts_now)}

    def handle_cancel_overnight(self) -> dict[str, Any]:
        """Cancel any active overnight local wallpaper batch immediately."""
        managed = self._overnight_managed_task
        manual = self._overnight_manual_task
        managed_active = managed is not None and not managed.done()
        manual_active = manual is not None and not manual.done()
        was_running = managed_active or manual_active or self._overnight_auto_running
        self._overnight_cancel_event.set()
        if managed_active and managed is not None:
            managed.cancel()
        if manual_active and manual is not None:
            manual.cancel()
        return {"ok": True, "cancelled": bool(was_running)}

    async def _run_overnight_managed_task(self) -> int:
        """Run the nightshift-triggered overnight batch until stocked, cancelled, or capped."""
        cfg = self.config
        mode = cfg.overnight_ai_mode
        theme = self.db.get_active_theme()
        if theme["kind"] == "favorites" or mode == "off" or self.session is None:
            return 0
        ts_now = time.time()
        start_min, _end_min, _ns = self._effective_overnight_window(ts_now)
        since = window_start_minutes(datetime.fromtimestamp(ts_now), start_min).timestamp()
        # The nightly review runs here too: once nightshift manages scheduling, _overnight_tick
        # returns before reaching it. It runs even when nothing needs drawing, since its cleanup
        # also steers tomorrow's daytime pictures.
        if await self._maybe_reflect_overnight(theme, since, now=ts_now, require_lock=False):
            theme = self.db.get_active_theme()
        plan = self._predict_overnight(ts_now) if mode == "auto" else None
        if plan is not None and (plan.target <= 0 or plan.to_draw <= 0):
            return 0
        if plan is None and cfg.overnight_ai_count <= 0:
            return 0

        made = 0
        busy_waits = 0
        consecutive_failures = 0
        LOG.info(
            "Overnight managed: starting nightshift-triggered batch for %s",
            theme.get("name") or theme.get("slug") or "the theme",
        )
        try:
            while not self._stop_event.is_set() and not self._overnight_cancel_event.is_set():
                active = self.db.get_active_theme()
                if int(active["id"]) != int(theme["id"]) or active["kind"] == "favorites":
                    LOG.info("Overnight managed: stopping because active theme changed")
                    break
                if (
                    not cfg.ai_wallpapers_enabled
                    or not cfg.local_ai_enabled
                    or cfg.overnight_ai_mode == "off"
                ):
                    break

                if plan is not None:
                    drawn = self.db.count_ai_batch_since(OVERNIGHT_BATCH, since)
                    if drawn >= plan.target:
                        break
                    queued = self.db.queued_ai_by_phase(int(theme["id"]))
                    rejected_since = self.db.count_rejected_ai_batch_since(OVERNIGHT_BATCH, since)
                    raw_shortfall = sum(
                        max(0, plan.phase_targets.get(p, 0) - queued.get(p, 0))
                        for p in plan.phase_targets
                    )
                    if max(0, raw_shortfall - rejected_since) <= 0:
                        break
                    attempts = self._overnight_attempts.get(since, 0)
                    max_attempts = min(2 * plan.target, drawn + max(2, min(6, plan.target)))
                    if attempts >= max_attempts:
                        break
                    phase = pick_phase_for_targets(queued, plan.phase_targets, plan.phase_weights)
                    if phase is None:
                        break
                else:
                    drawn = self.db.count_ai_batch_since(OVERNIGHT_BATCH, since)
                    if drawn >= cfg.overnight_ai_count:
                        break
                    attempts = self._overnight_attempts.get(since, 0)
                    if attempts >= 2 * cfg.overnight_ai_count:
                        break
                    phase = pick_phase(self.db.queued_ai_by_phase(int(theme["id"])))

                if not is_on_ac_power():
                    LOG.info("Overnight managed: stopping on battery power")
                    break
                if not await self._overnight_idle(require_lock=False):
                    busy_waits += 1
                    if busy_waits >= 10:
                        LOG.info("Overnight managed: stopping after repeated busy waits")
                        break
                    if await self._sleep_until_stopped_or_cancelled(30.0):
                        break
                    continue

                if self._stop_event.is_set() or self._overnight_cancel_event.is_set():
                    break

                busy_waits = 0
                ok = await self._make_overnight_wallpaper(
                    theme, phase, cancel_event=self._overnight_cancel_event
                )
                if not ok and (self._last_ai_gen_cancelled or self._overnight_cancel_event.is_set()):
                    LOG.info("Overnight managed: render cancelled; stopping immediately")
                    break
                self._overnight_attempts = {since: attempts + 1}
                if ok:
                    made += 1
                    consecutive_failures = 0
                else:
                    consecutive_failures += 1
                    if consecutive_failures >= 3:
                        LOG.info(
                            "Overnight managed: stopping after %d consecutive failures",
                            consecutive_failures,
                        )
                        break
                    if await self._sleep_until_stopped_or_cancelled(15.0):
                        break
        except asyncio.CancelledError:
            LOG.info("Overnight managed: task cancelled")
            return made
        except Exception as exc:  # noqa: BLE001
            LOG.warning("Overnight managed error: %s", exc)
        finally:
            self.cleanup_cache()
            current_task = asyncio.current_task()
            if self._overnight_managed_task is current_task:
                self._overnight_managed_task = None
            LOG.info("Overnight managed: drew %d wallpaper(s)", made)
        return made

    async def _overnight_tick(self, now: float | None = None) -> int:
        """In the overnight window, draw this night's full-size AI wallpapers one at a time while
        nobody uses the computer (`_overnight_idle`)."""
        cfg = self.config
        mode = cfg.overnight_ai_mode
        if (
            mode == "off"
            or (mode == "fixed" and cfg.overnight_ai_count <= 0)
            or not cfg.ai_wallpapers_enabled
            or not cfg.local_ai_enabled
            or self.session is None
        ):
            return 0
        clock = (lambda: now) if now is not None else time.time
        ns = read_nightshift_schedule(now=clock())
        if ns is not None and ns.managed:
            return 0  # nightshiftd owns scheduling and triggers /api/ai/overnight/trigger
        local_now = datetime.fromtimestamp(clock())
        if not in_window(local_now, cfg.overnight_start_hour, cfg.overnight_end_hour):
            return 0
        theme = self.db.get_active_theme()
        if theme["kind"] == "favorites":
            return 0  # cycles saved wallpapers only
        since = window_start(local_now, cfg.overnight_start_hour).timestamp()
        if await self._maybe_reflect_overnight(theme, since, now=clock()):
            theme = self.db.get_active_theme()
        made = 0
        self._overnight_cancel_event = asyncio.Event()
        self._overnight_auto_running = True
        try:
            if mode == "auto":
                plan = self._predict_overnight(clock())
                if plan.target <= 0:
                    return 0
                while not self._stop_event.is_set() and not self._overnight_cancel_event.is_set():
                    drawn = self.db.count_ai_batch_since(OVERNIGHT_BATCH, since)
                    if drawn >= plan.target:
                        break
                    queued = self.db.queued_ai_by_phase(int(theme["id"]))
                    rejected_since = self.db.count_rejected_ai_batch_since(OVERNIGHT_BATCH, since)
                    raw_shortfall = sum(
                        max(0, plan.phase_targets.get(p, 0) - queued.get(p, 0))
                        for p in plan.phase_targets
                    )
                    if max(0, raw_shortfall - rejected_since) <= 0:
                        break
                    attempts = self._overnight_attempts.get(since, 0)
                    max_attempts = min(2 * plan.target, drawn + max(2, min(6, plan.target)))
                    if attempts >= max_attempts:
                        break
                    if not in_window(
                        datetime.fromtimestamp(clock()), cfg.overnight_start_hour, cfg.overnight_end_hour
                    ):
                        break
                    if not await self._overnight_idle():
                        break  # in use, on battery or busy: the prefetcher looks again in 15 minutes
                    phase = pick_phase_for_targets(queued, plan.phase_targets, plan.phase_weights)
                    if phase is None:
                        break
                    ok = await self._make_overnight_wallpaper(
                        theme, phase, cancel_event=self._overnight_cancel_event
                    )
                    if not ok and (self._last_ai_gen_cancelled or self._overnight_cancel_event.is_set()):
                        break
                    self._overnight_attempts = {since: attempts + 1}
                    if not ok:
                        break
                    made += 1
                if made > 0:
                    LOG.info(
                        "Overnight auto: drew %d wallpaper(s) toward target %d "
                        "(predicted %.1f cycles/day over %dd, AI share %.0f%%)",
                        made,
                        plan.target,
                        plan.predicted_daily_cycles,
                        plan.history_days,
                        plan.effective_ai_share * 100.0,
                    )
                return made

            while self.db.count_ai_batch_since(OVERNIGHT_BATCH, since) < cfg.overnight_ai_count:
                attempts = self._overnight_attempts.get(since, 0)
                if (
                    attempts >= 2 * cfg.overnight_ai_count
                    or self._stop_event.is_set()
                    or self._overnight_cancel_event.is_set()
                ):
                    break  # renders keep failing or being rejected: leave the rest for tomorrow night
                if not in_window(datetime.fromtimestamp(clock()), cfg.overnight_start_hour, cfg.overnight_end_hour):
                    break
                if not await self._overnight_idle():
                    break  # in use, on battery or busy: the prefetcher looks again in 15 minutes
                phase = pick_phase(self.db.queued_ai_by_phase(int(theme["id"])))
                ok = await self._make_overnight_wallpaper(
                    theme, phase, cancel_event=self._overnight_cancel_event
                )
                if not ok and (self._last_ai_gen_cancelled or self._overnight_cancel_event.is_set()):
                    break
                self._overnight_attempts = {since: attempts + 1}
                if not ok:
                    break
                made += 1
            return made
        finally:
            self._overnight_auto_running = False

    async def _make_overnight_wallpaper(
        self,
        theme: dict[str, Any],
        phase: str,
        *,
        cancel_event: asyncio.Event | None = None,
    ) -> bool:
        """Draw one full-size AI wallpaper for `phase` of the coming day, vet it like any other and
        queue it. False when nothing was drawn."""
        if cancel_event is not None and cancel_event.is_set():
            self._last_ai_gen_cancelled = True
            return False
        is_dark = PHASE_IS_DARK[phase]
        luma = (0.015, 0.17) if is_dark and phase in ("dawn", "dusk") else PHASE_LUMA_RANGES[phase]
        solar_state = dc_replace(
            self.solar.current_state(solar_mode=self.config.solar_mode),
            phase=phase,
            is_dark=is_dark,
            target_luma_range=luma,
        )
        ctx = self._ai_context(theme)
        taste = ctx["taste"]
        async with self._ai_lock:
            item = await self._generate_and_stage_ai_wallpaper(
                theme,
                solar_phase=phase,
                effective_is_dark=is_dark,
                solar_state=solar_state,
                overnight=True,
                cancel_event=cancel_event,
                **ctx,
            )
        if item is None:
            return False
        if cancel_event is not None and cancel_event.is_set():
            self._last_ai_gen_cancelled = True
            return False
        added = await self._vet_and_queue(
            theme,
            [item],
            solar_phase=phase,
            effective_is_dark=is_dark,
            taste=taste,
            vision_on=bool(self.llm.status().get("vision_enabled")),
        )
        LOG.info(
            "Overnight: drew a %s wallpaper for %s (%s)",
            phase,
            theme.get("name") or theme.get("slug") or "the theme",
            "queued for the day" if added else "the vision check rejected it",
        )
        return True

    async def ensure_pool(
        self,
        theme: dict[str, Any],
        solar_phase: str,
        *,
        target: int = 4,
        target_is_dark: bool | None = None,
        force_ai: bool = False,
    ) -> int:
        """Fetch photos until `(theme, solar_phase)` has `target` vetted wallpapers ready, AI ones
        counting only up to their share (`_pool_fill`). AI wallpapers are drawn here only when
        `force_ai` (a chat request) or as the last resort for an empty pool; `_top_up_ai` keeps the
        AI buffer full."""
        if theme["kind"] == "favorites" or self.session is None:
            return 0

        solar_state = self.solar.current_state(solar_mode=self.config.solar_mode)
        if target_is_dark is not None:
            effective_is_dark = bool(target_is_dark)
        else:
            effective_is_dark = solar_phase == "night" or (
                solar_phase in ("dawn", "dusk") and solar_state.is_dark
            )

        require_unseen = True
        ready_existing = self._ready_queued_candidates(
            theme["id"], solar_phase, effective_is_dark, require_unseen=require_unseen, limit=40
        )
        if self._pool_fill(ready_existing, target) >= target and not force_ai:
            return len(ready_existing)

        async with self._fetch_lock:
            ready_existing = self._ready_queued_candidates(
                theme["id"], solar_phase, effective_is_dark, require_unseen=require_unseen, limit=40
            )
            wants_ai = (
                force_ai and self.config.ai_wallpapers_enabled and self._has_ai_image_key()
            )
            fill = self._pool_fill(ready_existing, target)
            if fill >= target and not wants_ai:
                return len(ready_existing)

            taste = (
                self.db.get_global_taste()
                if theme["kind"] == "discover"
                else (theme.get("taste_profile") or {})
            )
            vis_pref = build_visual_preference(
                self.db.get_feedback_visual_samples(
                    None if theme["kind"] == "discover" else theme["id"]
                )
            )
            recent_sources = [str(h.get("source") or "") for h in self.db.get_recent_history(5)]
            prompt_terms = extract_keywords(theme["prompt"], limit=8)
            boost_tags = list(taste.get("boost_tags") or [])
            avoid_tags = list(taste.get("avoid_tags") or [])
            mood_target, _ = self._active_music_context(theme)

            exclude_seen = theme["kind"] == "discover"
            vision_on = bool(self.llm.status().get("vision_enabled"))
            needed = max(1, target - fill)
            fresh_cands: list[Candidate] = []
            staged: list[dict[str, Any]] = []

            if fill < target:
                phase_suffix = (
                    "night"
                    if solar_phase == "night"
                    else ("sunset" if solar_phase == "dusk" else ("sunrise" if solar_phase == "dawn" else ""))
                )
                queries = self._queries_for_theme_and_phase(theme, solar_phase)
                base_explore = sanitize_search_query(theme["prompt"], max_words=2)
                explore_q = f"{base_explore} {phase_suffix}".strip() if base_explore else phase_suffix
                if explore_q and all(explore_q.lower() != q.lower() for q in queries):
                    if self.rng.random() < 0.25 or len(queries) <= 1:
                        queries = list(queries[:4]) + [explore_q]

                page = self.db.get_search_page(theme["id"], solar_phase)
                candidates = await self.providers.search_all(
                    self.session,
                    queries,
                    solar_phase=solar_phase,
                    db=self.db,
                    exclude_seen=exclude_seen,
                    page=page,
                    limit_per_provider=12,
                )
                if not candidates and page > 1:
                    self.db.reset_search_page(theme["id"])
                    candidates = await self.providers.search_all(
                        self.session,
                        queries,
                        solar_phase=solar_phase,
                        db=self.db,
                        exclude_seen=exclude_seen,
                        page=1,
                        limit_per_provider=12,
                    )
                if not candidates and queries:
                    # Fallback broader search preserving phase lighting cues
                    fallback_q = sanitize_search_query(theme["prompt"], max_words=3) or theme["prompt"]
                    fallback_list = [f"{fallback_q} {phase_suffix}".strip()]
                    if solar_phase == "night":
                        fallback_list.append(f"{fallback_q} dark".strip())
                    candidates = await self.providers.search_all(
                        self.session,
                        fallback_list,
                        solar_phase=solar_phase,
                        db=self.db,
                        exclude_seen=exclude_seen,
                        page=1,
                        limit_per_provider=12,
                    )
                self.db.bump_search_page(theme["id"], solar_phase, max_page=8)

                # Skip candidates already downloaded/queued/shown for same source+id
                taken: set[tuple[str, str]] = set()

                def take_fresh(found: list[Candidate]) -> None:
                    for cand in found:
                        key = (cand.source, cand.external_id)
                        if key in taken:
                            continue
                        taken.add(key)
                        existing_wp = self.db.get_wallpaper_by_external(
                            cand.source, cand.external_id
                        )
                        if existing_wp is not None:
                            if existing_wp["status"] == "banned":
                                continue
                            if exclude_seen and (
                                existing_wp["show_count"] > 0 or existing_wp["status"] != "queued"
                            ):
                                continue
                            if (
                                existing_wp["status"] == "queued"
                                and self._resolve_wallpaper_file(existing_wp)
                            ):
                                if luma_matches_solar(
                                    existing_wp.get("mean_luma"),
                                    (existing_wp.get("palette") or {}).get("p90_luma"),
                                    solar_phase,
                                    effective_is_dark,
                                ):
                                    self.db.link_wallpaper_theme(
                                        existing_wp["id"], theme["id"], solar_phase, 1.0
                                    )
                                continue
                        fresh_cands.append(cand)

                take_fresh(candidates)
                if len(fresh_cands) < needed:
                    # The free sources match every word: "alpine mountains night" can find one
                    # photo where "mountains night" finds dozens. Ask more broadly, but only when
                    # the theme's own queries came back too thin to fill the pool.
                    broader = build_broader_queries(theme["prompt"], phase_suffix, tried=queries)
                    if broader:
                        LOG.info(
                            "Only %d new photo(s) for %s at %s; also searching %s",
                            len(fresh_cands),
                            theme.get("name") or theme.get("slug") or "the theme",
                            solar_phase,
                            ", ".join(repr(q) for q in broader),
                        )
                        for broader_page in dict.fromkeys((page, 1)):
                            found = await self.providers.search_all(
                                self.session,
                                broader,
                                solar_phase=solar_phase,
                                db=self.db,
                                exclude_seen=exclude_seen,
                                page=broader_page,
                                limit_per_provider=12,
                            )
                            if found:
                                take_fresh(found)
                                break

                # Pre-score via thumbnail analysis (fast & catches pHash bans/dupes & day/night mismatch before full download)
                scored_cands: list[tuple[float, Candidate]] = []
                for cand in fresh_cands[:18]:
                    score = await self._prescore_candidate(
                        cand,
                        solar_state.target_luma_range,
                        prompt_terms=prompt_terms,
                        boost_tags=boost_tags,
                        avoid_tags=avoid_tags,
                        vis_pref=vis_pref,
                        recent_sources=recent_sources,
                        exclude_seen=exclude_seen,
                        solar_phase=solar_phase,
                        is_dark=effective_is_dark,
                        strict_luma=True,
                        mood_target=mood_target,
                    )
                    if score is not None:
                        scored_cands.append((score, cand))

                scored_cands.sort(key=lambda pair: pair[0], reverse=True)
                stage_limit = max(needed, 4) if vision_on else needed
                real_limit = max(1, stage_limit - 1) if wants_ai else stage_limit
                staged = await self._stage_pool_candidates(
                    scored_cands,
                    limit=real_limit,
                    solar_phase=solar_phase,
                    effective_is_dark=effective_is_dark,
                    strict_luma=True,
                    exclude_seen=exclude_seen,
                    solar_state=solar_state,
                    prompt_terms=prompt_terms,
                    boost_tags=boost_tags,
                    avoid_tags=avoid_tags,
                    vis_pref=vis_pref,
                    recent_sources=recent_sources,
                    mood_target=mood_target,
                )

            if wants_ai:
                async with self._ai_lock:
                    ai_item = await self._generate_and_stage_ai_wallpaper(
                        theme,
                        solar_phase=solar_phase,
                        effective_is_dark=effective_is_dark,
                        solar_state=solar_state,
                        taste=taste,
                        prompt_terms=prompt_terms,
                        boost_tags=boost_tags,
                        avoid_tags=avoid_tags,
                        vis_pref=vis_pref,
                        recent_sources=recent_sources,
                        mood_target=mood_target,
                    )
                if ai_item is not None:
                    staged.append(ai_item)

            added = await self._vet_and_queue(
                theme,
                staged,
                solar_phase=solar_phase,
                effective_is_dark=effective_is_dark,
                taste=taste,
                vision_on=vision_on,
            )

            # Tier 2 graceful fallback: never paint a theme or twilight window into an empty corner
            if added == 0 and len(ready_existing) == 0:
                relax_cands = list(fresh_cands)
                if solar_phase in ("dawn", "dusk"):
                    adj_phase = "day" if solar_phase == "dawn" else "night"
                    adj_queries = self._queries_for_theme_and_phase(theme, adj_phase)
                    adj_raw = await self.providers.search_all(
                        self.session,
                        adj_queries,
                        solar_phase=adj_phase,
                        db=self.db,
                        exclude_seen=exclude_seen,
                        page=1,
                        limit_per_provider=8,
                    )
                    seen_ext = {(c.source, c.external_id) for c in relax_cands}
                    for cand in adj_raw:
                        if (cand.source, cand.external_id) in seen_ext:
                            continue
                        ex = self.db.get_wallpaper_by_external(cand.source, cand.external_id)
                        if ex is not None and ex["status"] == "banned":
                            continue
                        relax_cands.append(cand)
                        seen_ext.add((cand.source, cand.external_id))

                relax_scored: list[tuple[float, Candidate]] = []
                for cand in relax_cands[:14]:
                    sc = await self._prescore_candidate(
                        cand,
                        solar_state.target_luma_range,
                        prompt_terms=prompt_terms,
                        boost_tags=boost_tags,
                        avoid_tags=avoid_tags,
                        vis_pref=vis_pref,
                        recent_sources=recent_sources,
                        exclude_seen=exclude_seen,
                        solar_phase=solar_phase,
                        is_dark=effective_is_dark,
                        strict_luma=False,
                        mood_target=mood_target,
                    )
                    if sc is not None:
                        relax_scored.append((sc, cand))
                relax_scored.sort(key=lambda pair: pair[0], reverse=True)
                relaxed_staged = await self._stage_pool_candidates(
                    relax_scored,
                    limit=min(2, needed),
                    solar_phase=solar_phase,
                    effective_is_dark=effective_is_dark,
                    strict_luma=False,
                    exclude_seen=exclude_seen,
                    solar_state=solar_state,
                    prompt_terms=prompt_terms,
                    boost_tags=boost_tags,
                    avoid_tags=avoid_tags,
                    vis_pref=vis_pref,
                    recent_sources=recent_sources,
                    mood_target=mood_target,
                )
                for item in relaxed_staged:
                    self.db.link_wallpaper_theme(
                        item["id"], theme["id"], solar_phase, item["base_score"]
                    )
                    added += 1

                if added == 0 and self.config.ai_wallpapers_enabled and self._has_ai_image_key():
                    async with self._ai_lock:
                        ai_fallback = await self._generate_and_stage_ai_wallpaper(
                            theme,
                            solar_phase=solar_phase,
                            effective_is_dark=effective_is_dark,
                            solar_state=solar_state,
                            taste=taste,
                            prompt_terms=prompt_terms,
                            boost_tags=boost_tags,
                            avoid_tags=avoid_tags,
                            vis_pref=vis_pref,
                            recent_sources=recent_sources,
                            allow_relaxed_luma=True,
                            mood_target=mood_target,
                        )
                    if ai_fallback is not None:
                        self.db.link_wallpaper_theme(
                            ai_fallback["id"],
                            theme["id"],
                            solar_phase,
                            ai_fallback["base_score"],
                        )
                        added += 1

            return len(ready_existing) + added

    async def _stage_pool_candidates(
        self,
        scored_cands: list[tuple[float, Candidate]],
        *,
        limit: int,
        solar_phase: str,
        effective_is_dark: bool,
        strict_luma: bool,
        exclude_seen: bool,
        solar_state: SolarState,
        prompt_terms: list[str],
        boost_tags: list[str],
        avoid_tags: list[str],
        vis_pref: Any,
        recent_sources: list[str],
        mood_target: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Download, analyze, filter, and store candidate wallpapers before theme linking."""
        assert self.session is not None
        staged: list[dict[str, Any]] = []
        for _pre_score, cand in scored_cands:
            if len(staged) >= limit:
                break
            ext = _guess_extension(cand.url_full)
            filename = _safe_filename(cand.source, cand.external_id, ext)
            dest_path = self.paths.wallpapers_cache_dir / filename
            downloaded = await self.providers.download_image(
                self.session, cand.url_full, dest_path, candidate=cand
            )
            if downloaded is None:
                continue

            try:
                feats = analyze_image(downloaded)
            except Exception:
                downloaded.unlink(missing_ok=True)
                continue

            if feats.width < 1280 or feats.height < 720:
                downloaded.unlink(missing_ok=True)
                continue
            if strict_luma and not luma_matches_solar(
                feats.mean_luma, feats.p90_luma, solar_phase, effective_is_dark
            ):
                downloaded.unlink(missing_ok=True)
                continue
            if self.db.is_phash_banned(feats.phash, max_hamming=6):
                downloaded.unlink(missing_ok=True)
                continue
            if exclude_seen and self.db.is_phash_seen(feats.phash, max_hamming=8):
                downloaded.unlink(missing_ok=True)
                continue

            base_score = score_candidate(
                feats,
                tags=cand.tags,
                title=cand.title,
                source=cand.source,
                target_luma_range=solar_state.target_luma_range,
                display_w=self.display_w,
                display_h=self.display_h,
                prompt_terms=prompt_terms,
                boost_tags=boost_tags,
                avoid_tags=avoid_tags,
                visual_pref=vis_pref,
                recent_sources=recent_sources,
                mood_target=mood_target,
            )
            palette_meta = {
                "dominant_hue_deg": feats.dominant_hue_deg,
                "accent_hue_deg": feats.accent_hue_deg,
                "accent_chroma": feats.accent_chroma,
                "swatches_hex": feats.swatches_hex,
                "p90_luma": feats.p90_luma,
            }
            wp = self.db.upsert_wallpaper(
                source=cand.source,
                external_id=cand.external_id,
                url_full=cand.url_full,
                url_thumb=cand.url_thumb,
                title=cand.title,
                author=cand.author,
                author_url=cand.author_url,
                source_url=cand.source_url,
                license_name=cand.license_name,
                width=feats.width,
                height=feats.height,
                phash=feats.phash,
                local_path=str(downloaded),
                mean_luma=feats.mean_luma,
                saturation=feats.saturation,
                busyness=feats.busyness,
                dominant_hue=feats.dominant_hue_deg,
                palette=palette_meta,
                tags=cand.tags,
            )
            staged.append(
                {
                    "id": int(wp["id"]),
                    "wp": wp,
                    "local_path": str(downloaded),
                    "title": cand.title,
                    "source": cand.source,
                    "base_score": base_score,
                }
            )
        return staged

    async def _prescore_candidate(
        self,
        cand: Candidate,
        target_luma_range: tuple[float, float],
        *,
        prompt_terms: list[str],
        boost_tags: list[str],
        avoid_tags: list[str],
        vis_pref: Any,
        recent_sources: list[str],
        exclude_seen: bool,
        solar_phase: str = "day",
        is_dark: bool = False,
        strict_luma: bool = True,
        mood_target: dict[str, Any] | None = None,
    ) -> float | None:
        if self.session is None:
            return None
        thumb_url = cand.url_thumb or cand.url_full
        if thumb_url.startswith("file://"):
            thumb_file = Path(thumb_url.removeprefix("file://"))
            cleanup_thumb = False
        else:
            ext = _guess_extension(thumb_url)
            thumb_file = self.paths.thumbs_cache_dir / _safe_filename(
                cand.source, cand.external_id, ext
            )
            cleanup_thumb = True
            if not thumb_file.exists():
                res = await self.providers.download_image(
                    self.session, thumb_url, thumb_file
                )
                if res is None:
                    # Still allow candidate with neutral estimated luma if thumb failed
                    return 0.8

        try:
            feats = analyze_image(thumb_file)
            if self.db.is_phash_banned(feats.phash, max_hamming=6):
                return None
            if exclude_seen and self.db.is_phash_seen(feats.phash, max_hamming=8):
                return None
            if strict_luma and cand.source != "local" and not luma_matches_solar(
                feats.mean_luma, feats.p90_luma, solar_phase, is_dark
            ):
                return None
            # Preserve known full width/height from metadata during pre-scoring
            full_feats = ImageFeatures(
                width=cand.width or feats.width,
                height=cand.height or feats.height,
                phash=feats.phash,
                mean_luma=feats.mean_luma,
                p90_luma=feats.p90_luma,
                saturation=feats.saturation,
                busyness=feats.busyness,
                dominant_hue_deg=feats.dominant_hue_deg,
                accent_hue_deg=feats.accent_hue_deg,
                accent_chroma=feats.accent_chroma,
                swatches_hex=feats.swatches_hex,
            )
            return score_candidate(
                full_feats,
                tags=cand.tags,
                title=cand.title,
                source=cand.source,
                target_luma_range=target_luma_range,
                display_w=self.display_w,
                display_h=self.display_h,
                prompt_terms=prompt_terms,
                boost_tags=boost_tags,
                avoid_tags=avoid_tags,
                visual_pref=vis_pref,
                recent_sources=recent_sources,
                mood_target=mood_target,
            )
        except Exception:
            return 0.6
        finally:
            if cleanup_thumb and thumb_file.exists():
                thumb_file.unlink(missing_ok=True)

    def _resolve_wallpaper_file(self, wp: dict[str, Any]) -> Path | None:
        for key in ("favorite_path", "local_path"):
            raw = wp.get(key)
            if raw:
                p = Path(raw)
                if p.exists() and p.is_file():
                    return p
        return None

    async def _ensure_wallpaper_file(self, wp: dict[str, Any]) -> Path | None:
        existing = self._resolve_wallpaper_file(wp)
        if existing is not None:
            return existing
        if self.session is None or not wp.get("url_full"):
            return None
        ext = _guess_extension(str(wp["url_full"]))
        filename = _safe_filename(wp["source"], wp["external_id"], ext)
        target = (
            self.paths.favorites_dir / filename
            if wp.get("status") == "favorite"
            else self.paths.wallpapers_cache_dir / filename
        )
        downloaded = await self.providers.download_image(
            self.session, str(wp["url_full"]), target
        )
        if downloaded is not None:
            self.db.update_wallpaper_analysis(wp["id"], local_path=str(downloaded))
        return downloaded

    # ---- Wallpaper & Palette Application ----

    async def next_by_user(self, *, skipped_early: bool = False) -> dict[str, Any]:
        """The Next button: you asked for a change, so an overdue light/dark switch comes too."""
        if self._gate.due_at is not None:
            self._gate.commit(time.time())
            self._save_gate()
        return await self.rotate_now(skipped_early=skipped_early)

    async def rotate_now(
        self, *, skipped_early: bool = False, gentle: bool = False
    ) -> dict[str, Any]:
        """Select and smoothly apply the next wallpaper + staggered adaptive color theme.

        ``gentle`` marks a switch nobody asked for: in continuous mode its colours ease in
        over minutes instead of seconds.
        """
        async with self._apply_lock:
            now = time.time()
            theme = self.db.get_active_theme()
            solar_state = self._effective_solar_state(theme, now=now)
            mood_target, _ = self._active_music_context(theme)

            decision = self._consume_queued_next(theme, solar_state)
            if decision is None:
                decision = select_next_wallpaper(
                    self.db,
                    theme,
                    solar_state,
                    self.config,
                    now=now,
                    rng=self.rng,
                    allow_luma_fallback=False,
                    mood_target=mood_target,
                )
            if decision.wallpaper is None and theme["kind"] != "favorites":
                await self.ensure_pool(
                    theme,
                    solar_state.phase,
                    target=max(2, self.config.prefetch_target),
                    target_is_dark=solar_state.is_dark,
                )
                decision = select_next_wallpaper(
                    self.db,
                    theme,
                    solar_state,
                    self.config,
                    now=now,
                    rng=self.rng,
                    allow_luma_fallback=True,
                    mood_target=mood_target,
                )

            if decision.wallpaper is None:
                msg = (
                    "No favorites saved yet — thumbs-up a wallpaper first!"
                    if theme["kind"] == "favorites"
                    else f"No matching wallpapers found for '{theme['name']}'."
                )
                self._last_error = msg
                self.emit_state_changed()
                return {"ok": False, "error": msg, "state": self.build_state_payload()}

            return await self._apply_selected_wallpaper(
                decision.wallpaper,
                theme,
                solar_state,
                reason=decision.reason,
                was_replay=decision.was_replay,
                skipped_early=skipped_early,
                now=now,
                gentle=gentle,
            )

    def _consume_queued_next(
        self, theme: dict[str, Any], solar_state: SolarState
    ) -> SelectionDecision | None:
        """Take the pre-picked wallpaper if it is still valid for this theme and light."""
        queued, ctx = self._queued_next_decision, self._queued_next_context
        self._invalidate_queued_next()
        if queued is None or queued.wallpaper is None or ctx is None:
            return None
        if ctx != (int(theme["id"]), solar_state.phase, solar_state.is_dark):
            return None
        fresh = self.db.get_wallpaper(int(queued.wallpaper["id"]))
        if fresh is None or fresh.get("status") == "banned":
            return None
        current = self.db.get_current_wallpaper()
        if current is not None and int(current["id"]) == int(fresh["id"]):
            return None
        return dc_replace(queued, wallpaper=fresh)

    async def apply_wallpaper_by_id(self, wallpaper_id: int) -> dict[str, Any]:
        """Smoothly apply a specific wallpaper picked from the chat curator."""
        self._invalidate_queued_next()
        async with self._apply_lock:
            wp = self.db.get_wallpaper(int(wallpaper_id))
            if wp is None or wp.get("status") == "banned":
                return {
                    "ok": False,
                    "error": f"Wallpaper #{wallpaper_id} is unavailable.",
                    "state": self.build_state_payload(),
                }
            now = time.time()
            theme = self.db.get_active_theme()
            solar_state = self._effective_solar_state(theme, now=now)
            return await self._apply_selected_wallpaper(
                wp,
                theme,
                solar_state,
                reason="curator_pick",
                was_replay=False,
                skipped_early=False,
                now=now,
            )

    def _features_for_wallpaper(self, wp: dict[str, Any], file_path: Path) -> ImageFeatures:
        """Stored features for a wallpaper, analysing (and saving) them when missing."""
        if wp.get("mean_luma") is None or not wp.get("palette"):
            feats = analyze_image(file_path)
            palette_meta = {
                "dominant_hue_deg": feats.dominant_hue_deg,
                "accent_hue_deg": feats.accent_hue_deg,
                "accent_chroma": feats.accent_chroma,
                "swatches_hex": feats.swatches_hex,
                "p90_luma": feats.p90_luma,
            }
            self.db.update_wallpaper_analysis(
                wp["id"],
                phash=feats.phash,
                mean_luma=feats.mean_luma,
                saturation=feats.saturation,
                busyness=feats.busyness,
                dominant_hue=feats.dominant_hue_deg,
                palette=palette_meta,
                width=feats.width,
                height=feats.height,
            )
        else:
            feats = features_from_dict(
                {
                    **(wp.get("palette") or {}),
                    "mean_luma": wp.get("mean_luma"),
                    "saturation": wp.get("saturation"),
                    "busyness": wp.get("busyness"),
                    "dominant_hue_deg": wp.get("dominant_hue"),
                },
                width=int(wp.get("width") or 0),
                height=int(wp.get("height") or 0),
                phash=int(wp.get("phash") or 0),
            )
        return feats

    async def _apply_selected_wallpaper(
        self,
        wp: dict[str, Any],
        theme: dict[str, Any],
        solar_state: SolarState,
        *,
        reason: str,
        was_replay: bool,
        skipped_early: bool,
        now: float,
        gentle: bool = False,
    ) -> dict[str, Any]:
        file_path = await self._ensure_wallpaper_file(wp)
        if file_path is None:
            self._last_error = f"Could not load file for wallpaper {wp['id']}"
            self.emit_state_changed()
            return {"ok": False, "error": self._last_error, "state": self.build_state_payload()}

        feats = self._features_for_wallpaper(wp, file_path)

        prev_palette = self._resolve_previous_palette()
        self._cancel_theme_transition()

        # Pre-compute palette tokens so UI/status shows accent immediately during fade
        _, mood_bias = self._active_music_context(theme)
        palette = generate_palette(
            feats,
            is_dark=solar_state.is_dark,
            tint_strength=self.config.tint_strength,
            mood_bias=mood_bias,
        )
        merged_palette = dict(wp.get("palette") or {})
        merged_palette["accent_hex"] = palette.accent_hex
        merged_palette["window_bg_hex"] = palette.window_bg_hex
        merged_palette["swatches_hex"] = palette.swatches_hex
        self.db.update_wallpaper_analysis(wp["id"], palette=merged_palette)

        await snapshot_original_desktop_if_needed(self.paths)
        plugin_used = await apply_wallpaper(
            file_path,
            fade_duration_ms=FADE_MS if self._flip_fade else self.config.fade_duration_ms,
            use_custom_plugin=self.config.use_custom_fade_plugin,
            paths=self.paths,
        )

        self.db.record_show(
            wp["id"],
            theme["id"],
            solar_state.phase,
            was_replay=was_replay,
            skipped_early=skipped_early,
            now=now,
        )
        self._last_error = ""
        self._last_solar_phase = solar_state.phase
        self._last_solar_is_dark = solar_state.is_dark
        self._solar_deferred = False
        self._next_rotation_at = now + self.config.interval_minutes * 60.0
        self.emit_state_changed()

        effective_mode = self._effective_drift_mode()
        use_drift = bool(
            effective_mode in ("fast", "continuous")
            and prev_palette is not None
            and prev_palette.is_dark == palette.is_dark
            and self.config.theme_drift_seconds >= 5
            and palette_distance(prev_palette, palette) >= 4.0
        )
        if use_drift:
            assert prev_palette is not None
            # Phase A: converge on the wallpaper that is now showing (continuous mode then
            # carries on toward the predicted next one, see _start_theme_drift).
            self._start_theme_drift(
                palette,
                solar_state,
                wp,
                file_path,
                prev_palette,
                continue_to_next=effective_mode == "continuous",
                long_drift_s=(
                    self._catchup_drift_seconds()
                    if gentle and effective_mode == "continuous"
                    else None
                ),
            )
        else:
            # Wait for wallpaper crossfade to finish before single-step/polarity scheme switch
            delay = (
                min(self.config.fade_duration_ms, 2500) / 1000.0 + 0.15
                if plugin_used == "io.aura.fade"
                else 1.35
            )
            await asyncio.sleep(0.0 if self._flip_fade else delay)
            await self._apply_palette_object(
                palette,
                solar_state,
                wp,
                file_path,
                prev_palette=prev_palette,
                animate=False,
            )
            if effective_mode == "continuous":
                self._start_continuous_drift_to_next(palette, solar_state, int(wp["id"]))
        self._prefetch_event.set()
        self.emit_state_changed()
        return {
            "ok": True,
            "reason": reason,
            "was_replay": was_replay,
            "plugin": plugin_used,
            "accent": palette.accent_hex,
            "state": self.build_state_payload(),
        }

    def _cancel_theme_transition(self) -> None:
        self._theme_transition_gen += 1
        task = self._theme_transition_task
        if task is not None and not task.done():
            task.cancel()
        self._theme_transition_task = None

    def _start_theme_drift(
        self,
        palette: AdaptivePalette,
        solar_state: SolarState,
        wp: dict[str, Any],
        file_path: Path,
        prev_palette: AdaptivePalette,
        *,
        continue_to_next: bool = False,
        long_drift_s: float | None = None,
    ) -> None:
        self._cancel_theme_transition()

        async def _runner() -> None:
            try:
                gen_before = self._theme_transition_gen
                await self._apply_palette_object(
                    palette,
                    solar_state,
                    wp,
                    file_path,
                    prev_palette=prev_palette,
                    animate=True,
                    each_step=True,
                    long_drift_s=long_drift_s,
                )
                # _apply_palette_object bumps the generation exactly once; any other value
                # means a newer apply/cancel superseded this drift.
                if (
                    continue_to_next
                    and self._theme_transition_gen == gen_before + 1
                    and not self._stop_event.is_set()
                ):
                    await self._continuous_drift_to_next(palette, solar_state, int(wp["id"]))
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                LOG.warning("Background ambient theme drift failed: %s", exc)
            finally:
                if self._theme_transition_task is asyncio.current_task():
                    self._theme_transition_task = None

        self._register_transition_task(asyncio.create_task(_runner()))

    def _register_transition_task(self, task: asyncio.Task[Any]) -> None:
        self._theme_transition_task = task
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _record_drift_step(self, step_slot: str, step_pal: AdaptivePalette) -> None:
        """Remember what is on screen mid-drift (never touches the wallpaper's stored palette)."""
        self._last_applied_palette = step_pal
        self.db.set_meta("active_scheme_slot", step_slot)
        self.db.set_meta("last_applied_is_dark", "1" if step_pal.is_dark else "0")

    def _start_continuous_drift_to_next(
        self,
        from_palette: AdaptivePalette,
        solar_state: SolarState,
        current_wp_id: int | None,
    ) -> None:
        """Phase B: ease toward the next wallpaper's palette in the background."""
        if (
            self.config.theme_drift_mode != "continuous"
            or self.is_paused()
            or self.config.interval_minutes < 2
        ):
            return
        self._cancel_theme_transition()

        async def _runner() -> None:
            try:
                await self._continuous_drift_to_next(from_palette, solar_state, current_wp_id)
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                LOG.warning("Continuous theme drift failed: %s", exc)
            finally:
                if self._theme_transition_task is asyncio.current_task():
                    self._theme_transition_task = None

        self._register_transition_task(asyncio.create_task(_runner()))

    async def _continuous_drift_to_next(
        self,
        from_palette: AdaptivePalette,
        solar_state: SolarState,
        current_wp_id: int | None,
    ) -> None:
        """Slowly drift `from_palette` toward the predicted next wallpaper until it rotates."""
        cfg = self.config
        if (
            cfg.theme_drift_mode != "continuous"
            or not cfg.smooth_theme_transition
            or self.is_paused()
            or cfg.interval_minutes < 2
            or self._stop_event.is_set()
        ):
            return
        # Never drift into a light/dark flip: that is a crisp, separate switch.
        if (
            solar_state.next_transition_at is not None
            and solar_state.next_transition_at <= self._next_rotation_at + 10.0
        ):
            return
        if self._next_rotation_at - time.time() - 5.0 < 30.0:
            return

        start_gen = self._theme_transition_gen
        next_palette = await self._peek_and_prepare_next_palette(
            self.db.get_active_theme(), solar_state, time.time(), current_wp_id
        )
        if self._theme_transition_gen != start_gen or self._stop_event.is_set():
            return  # superseded while the next wallpaper was being fetched
        if (
            next_palette is None
            or next_palette.is_dark != from_palette.is_dark
            or palette_distance(from_palette, next_palette) < 4.0
        ):
            return
        duration_s = self._next_rotation_at - time.time() - 5.0
        if duration_s < 30.0:
            return

        self._theme_transition_gen += 1
        my_gen = self._theme_transition_gen
        await apply_color_scheme_transition(
            from_palette,
            next_palette,
            drift_seconds=duration_s,
            smooth=True,
            dark_base=cfg.dark_base_scheme,
            light_base=cfg.light_base_scheme,
            slot=self.db.get_meta("active_scheme_slot", "A"),
            sync_gtk4_accent=cfg.sync_gtk4_accent,
            sync_alacritty=cfg.sync_alacritty,
            sync_konsole=cfg.sync_konsole,
            sync_externals_each_step=True,
            min_step_interval_s=self._drift_step_seconds(),
            brave_min_interval_s=float(cfg.brave_drift_step_seconds),
            min_delta=2.0,
            paths=self.paths,
            cancel_check=lambda: self._theme_transition_gen != my_gen or self._stop_event.is_set(),
            on_step=self._record_drift_step,
            **self._external_sync_kwargs(),
        )

    async def _peek_and_prepare_next_palette(
        self,
        theme: dict[str, Any],
        solar_state: SolarState,
        now: float,
        current_wp_id: int | None,
    ) -> AdaptivePalette | None:
        """Pre-pick the next wallpaper (kept for rotate_now) and return its palette."""
        mood_target, mood_bias = self._active_music_context(theme)
        decision = select_next_wallpaper(
            self.db,
            theme,
            solar_state,
            self.config,
            now=now,
            rng=self.rng,
            allow_luma_fallback=False,
            mood_target=mood_target,
        )
        if decision.wallpaper is None or decision.wallpaper["id"] == current_wp_id:
            return None
        wp = decision.wallpaper
        file_path = await self._ensure_wallpaper_file(wp)
        if file_path is None:
            return None
        feats = self._features_for_wallpaper(wp, file_path)
        self._queued_next_decision = decision
        self._queued_next_context = (int(theme["id"]), solar_state.phase, solar_state.is_dark)
        return generate_palette(
            feats,
            is_dark=solar_state.is_dark,
            tint_strength=self.config.tint_strength,
            mood_bias=mood_bias,
        )

    def _resolve_previous_palette(self) -> AdaptivePalette | None:
        if self._last_applied_palette is not None:
            return self._last_applied_palette
        prev_wp = self.db.get_current_wallpaper()
        if prev_wp is None:
            return None
        prev_pal_meta = prev_wp.get("palette") or {}
        if prev_wp.get("mean_luma") is None and not prev_pal_meta:
            return None
        prev_feats = features_from_dict(
            {
                **prev_pal_meta,
                "mean_luma": prev_wp.get("mean_luma"),
                "saturation": prev_wp.get("saturation"),
                "busyness": prev_wp.get("busyness"),
                "dominant_hue_deg": prev_wp.get("dominant_hue"),
            },
            width=int(prev_wp.get("width") or 0),
            height=int(prev_wp.get("height") or 0),
            phash=int(prev_wp.get("phash") or 0),
        )
        inferred_dark = self._infer_applied_is_dark(prev_wp)
        active_theme = self.db.get_active_theme()
        if inferred_dark is None:
            inferred_dark = self._effective_solar_state(active_theme).is_dark
        _, mood_bias = self._active_music_context(active_theme)
        try:
            return generate_palette(
                prev_feats,
                is_dark=inferred_dark,
                tint_strength=self.config.tint_strength,
                mood_bias=mood_bias,
            )
        except Exception:
            return None

    async def _apply_palette_object(
        self,
        palette: AdaptivePalette,
        solar_state: SolarState,
        wp: dict[str, Any],
        file_path: Path,
        *,
        prev_palette: AdaptivePalette | None = None,
        animate: bool = False,
        each_step: bool = False,
        long_drift_s: float | None = None,
    ) -> AdaptivePalette:
        slot = self.db.get_meta("active_scheme_slot", "A")
        self._theme_transition_gen += 1
        my_gen = self._theme_transition_gen
        if animate:
            long_drift: dict[str, Any] = {}
            if long_drift_s is not None:
                long_drift = {
                    "min_step_interval_s": self._drift_step_seconds(),
                    "brave_min_interval_s": float(self.config.brave_drift_step_seconds),
                    "min_delta": 2.0,
                }
            new_slot = await apply_color_scheme_transition(
                prev_palette,
                palette,
                drift_seconds=float(long_drift_s or self.config.theme_drift_seconds),
                **long_drift,
                smooth=self.config.smooth_theme_transition,
                dark_base=self.config.dark_base_scheme,
                light_base=self.config.light_base_scheme,
                slot=slot,
                sync_gtk4_accent=self.config.sync_gtk4_accent,
                sync_alacritty=self.config.sync_alacritty,
                sync_konsole=self.config.sync_konsole,
                sync_externals_each_step=each_step,
                paths=self.paths,
                cancel_check=lambda: self._theme_transition_gen != my_gen or self._stop_event.is_set(),
                on_step=self._record_drift_step,
                **self._external_sync_kwargs(),
            )
            if self._theme_transition_gen != my_gen or self._stop_event.is_set():
                return self._last_applied_palette or palette
        else:
            external = self._external_sync_kwargs()
            if self._flip_fade:
                # T3 starts its fade now; KDE can only snap, so it changes halfway through.
                if external["sync_t3"]:
                    write_t3_theme(
                        self._soften_palette(palette),
                        self.paths.t3_themes_dir,
                        transition_ms=FADE_MS,
                        flip=True,
                    )
                    external["sync_t3"] = False
                await asyncio.sleep(FADE_MS / 2000.0)
            new_slot = await apply_color_scheme(
                palette,
                dark_base=self.config.dark_base_scheme,
                light_base=self.config.light_base_scheme,
                slot=slot,
                sync_gtk4_accent=self.config.sync_gtk4_accent,
                sync_alacritty=self.config.sync_alacritty,
                sync_konsole=self.config.sync_konsole,
                paths=self.paths,
                **external,
            )
        self._last_applied_palette = palette
        self.db.set_meta("active_scheme_slot", new_slot)
        self.db.set_meta("last_applied_is_dark", "1" if palette.is_dark else "0")

        merged_palette = dict(wp.get("palette") or {})
        merged_palette["accent_hex"] = palette.accent_hex
        merged_palette["window_bg_hex"] = palette.window_bg_hex
        merged_palette["swatches_hex"] = palette.swatches_hex
        self.db.update_wallpaper_analysis(wp["id"], palette=merged_palette)

        theme = self.db.get_active_theme()
        hook_payload = {
            "wallpaper_id": wp["id"],
            "theme_id": theme["id"],  # aura-boot follows theme changes, not every wallpaper change
            "theme_name": theme.get("name") or "",
            "path": str(file_path),
            "is_dark": solar_state.is_dark,
            "solar_phase": solar_state.phase,
            "accent_hex": palette.accent_hex,
            "window_bg_hex": palette.window_bg_hex,
            "swatches_hex": palette.swatches_hex,
        }
        self._spawn_bg(asyncio.to_thread(run_user_hooks, self.paths.hooks_dir, hook_payload))
        return palette

    async def _apply_palette_for_features(
        self,
        feats: ImageFeatures,
        solar_state: SolarState,
        wp: dict[str, Any],
        file_path: Path,
        *,
        mood_bias: dict[str, Any] | None = None,
    ) -> AdaptivePalette:
        if mood_bias is None:
            _, mood_bias = self._active_music_context(self.db.get_active_theme())
        palette = generate_palette(
            feats,
            is_dark=solar_state.is_dark,
            tint_strength=self.config.tint_strength,
            mood_bias=mood_bias,
        )
        return await self._apply_palette_object(palette, solar_state, wp, file_path)

    async def _reapply_current_palette(self) -> None:
        wp = self.db.get_current_wallpaper()
        if wp is None:
            return
        file_path = self._resolve_wallpaper_file(wp)
        if file_path is None:
            return
        self._cancel_theme_transition()
        feats = features_from_dict(
            {
                **(wp.get("palette") or {}),
                "mean_luma": wp.get("mean_luma"),
                "saturation": wp.get("saturation"),
                "busyness": wp.get("busyness"),
                "dominant_hue_deg": wp.get("dominant_hue"),
            },
            width=int(wp.get("width") or 0),
            height=int(wp.get("height") or 0),
            phash=int(wp.get("phash") or 0),
        )
        theme = self.db.get_active_theme()
        solar_state = self._effective_solar_state(theme)
        _, mood_bias = self._active_music_context(theme)
        palette = await self._apply_palette_for_features(
            feats, solar_state, wp, file_path, mood_bias=mood_bias
        )
        if self._effective_drift_mode() == "continuous":
            self._start_continuous_drift_to_next(palette, solar_state, int(wp["id"]))
        self.emit_state_changed()

    def _infer_applied_is_dark(self, current_wp: dict[str, Any] | None) -> bool | None:
        meta = self.db.get_meta("last_applied_is_dark", "")
        if meta in ("0", "1"):
            return meta == "1"
        if current_wp is not None:
            win_bg = str((current_wp.get("palette") or {}).get("window_bg_hex") or "").strip()
            if len(win_bg) == 7 and win_bg.startswith("#"):
                try:
                    r = int(win_bg[1:3], 16) / 255.0
                    g = int(win_bg[3:5], 16) / 255.0
                    b = int(win_bg[5:7], 16) / 255.0
                    luma = 0.2126 * r + 0.7152 * g + 0.0722 * b
                    return luma < 0.45
                except ValueError:
                    pass
        return None

    async def _sync_solar_state_if_mismatched(self) -> None:
        current_wp = self.db.get_current_wallpaper()
        if current_wp is None:
            return
        now = time.time()
        solar_state = self._effective_solar_state(self.db.get_active_theme(), now=now)
        applied_is_dark = self._infer_applied_is_dark(current_wp)
        theme_mismatch = applied_is_dark is None or applied_is_dark != solar_state.is_dark
        wp_mismatch = not luma_matches_solar(
            current_wp.get("mean_luma"),
            (current_wp.get("palette") or {}).get("p90_luma"),
            solar_state.phase,
            solar_state.is_dark,
        )
        if not theme_mismatch and not wp_mismatch:
            return

        LOG.info(
            "Syncing startup solar state (theme_mismatch=%s, wp_mismatch=%s -> phase=%s dark=%s)",
            theme_mismatch,
            wp_mismatch,
            solar_state.phase,
            solar_state.is_dark,
        )
        self._last_solar_phase = solar_state.phase
        self._last_solar_is_dark = solar_state.is_dark
        self._solar_deferred = False
        if wp_mismatch and not self.is_paused(now):
            await self.rotate_now(skipped_early=False, gentle=True)
        else:
            await self._reapply_current_palette()
        self._spawn_bg(self._delayed_color_reapply())

    # ---- User Commands (Vote, Theme, Settings) ----

    async def handle_vote(self, vote: int, reason: str) -> dict[str, Any]:
        wp = self.db.get_current_wallpaper()
        if wp is None:
            return {"ok": False, "error": "No active wallpaper"}
        theme = self.db.get_active_theme()
        solar_state = self.solar.current_state(solar_mode=self.config.solar_mode)

        if vote > 0:
            fav_path_str = wp.get("favorite_path")
            src_file = self._resolve_wallpaper_file(wp)
            if not fav_path_str and src_file is not None:
                dest = self.paths.favorites_dir / _safe_filename(
                    wp["source"], wp["external_id"], src_file.suffix or ".jpg"
                )
                if src_file.resolve() != dest.resolve():
                    shutil.copy2(src_file, dest)
                fav_path_str = str(dest)

            counted, new_upvotes = self.db.record_upvote(
                wp["id"],
                theme["id"],
                solar_state.phase,
                reason=reason,
                favorite_path=fav_path_str,
            )
            self._learn_from_vote(int(wp["id"]), 1, theme, reason)
            self.emit_state_changed()
            return {
                "ok": True,
                "vote": 1,
                "counted": counted,
                "upvotes": new_upvotes,
                "state": self.build_state_payload(),
            }

        # Never show -> permanent ban + fade to the next one. The files are parked for a few
        # seconds so the applet can offer Undo, and deleted once that window closes.
        self._finalize_pending_ban()  # an earlier ban can no longer be undone
        self._invalidate_queued_next()
        self.db.record_downvote(wp["id"], theme["id"], solar_state.phase, reason=reason)
        pending = {
            "wallpaper_id": int(wp["id"]),
            "status": wp.get("status"),
            "local_path": wp.get("local_path"),
            "favorite_path": wp.get("favorite_path"),
            "theme_id": theme["id"],
            "reason": reason,
            "files": self._park_files(int(wp["id"]), [wp.get("local_path"), wp.get("favorite_path")]),
            "expires_at": time.time() + UNDO_BAN_SECONDS + _UNDO_BAN_GRACE_SECONDS,
        }
        self._pending_ban = pending
        self._spawn_bg(self._expire_pending_ban(pending))
        self._learn_from_vote(int(wp["id"]), -1, theme, reason)
        next_res = await self.rotate_now(skipped_early=True)
        return {
            "ok": True,
            "vote": -1,
            "banned_id": wp["id"],
            "undo_seconds": UNDO_BAN_SECONDS,
            **next_res,
        }

    # ---- "Never show" Undo ----

    def _pending_delete_dir(self) -> Path:
        return self.paths.data_dir / "pending-delete"

    def _park_files(self, wallpaper_id: int, raw_paths: list[str | None]) -> list[tuple[str, str]]:
        """Move a banned wallpaper's files aside; returns (original, parked) pairs."""
        parked: list[tuple[str, str]] = []
        for raw_p in dict.fromkeys(p for p in raw_paths if p):
            src = Path(raw_p)
            if not src.exists():
                continue
            dest = self._pending_delete_dir() / f"{wallpaper_id}-{len(parked)}-{src.name}"
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dest))
                parked.append((str(src), str(dest)))
            except OSError:
                src.unlink(missing_ok=True)  # cannot park it: delete now, as before
        return parked

    def _finalize_pending_ban(self) -> None:
        """Make the last ban permanent: delete its parked files."""
        pending, self._pending_ban = self._pending_ban, None
        if pending:
            for _original, parked in pending["files"]:
                Path(parked).unlink(missing_ok=True)

    async def _expire_pending_ban(self, pending: dict[str, Any]) -> None:
        await asyncio.sleep(max(0.0, pending["expires_at"] - time.time()))
        if self._pending_ban is pending:
            self._finalize_pending_ban()

    async def handle_undo_ban(self, wallpaper_id: int) -> dict[str, Any]:
        """Reverse the last "Never show" while its Undo window is open and show it again."""
        pending = self._pending_ban
        if (
            pending is None
            or pending["wallpaper_id"] != int(wallpaper_id)
            or time.time() > pending["expires_at"]
        ):
            return {"ok": False, "error": "Too late to undo.", "state": self.build_state_payload()}
        self._pending_ban = None
        restored: set[str] = set()
        for original, parked in pending["files"]:
            try:
                Path(original).parent.mkdir(parents=True, exist_ok=True)
                shutil.move(parked, original)
                restored.add(original)
            except OSError:
                LOG.warning("Undo could not restore %s", original)
        self.db.undo_downvote(
            int(wallpaper_id),
            status=pending["status"],
            local_path=pending["local_path"] if pending["local_path"] in restored else None,
            favorite_path=pending["favorite_path"] if pending["favorite_path"] in restored else None,
        )
        theme = self.db.get_theme(pending["theme_id"]) or self.db.get_active_theme()
        self._update_taste_after_vote(theme, pending["reason"])
        res = await self.apply_wallpaper_by_id(int(wallpaper_id))
        return {**res, "undone": int(wallpaper_id)}

    def _learn_from_vote(self, wallpaper_id: int, vote: int, theme: dict[str, Any], reason: str) -> None:
        """A plain vote is learned at once. A vote with a "Why?" note first decides where the note
        belongs (this theme, every theme, or both) and only then updates the taste profiles.
        A vote on an AI wallpaper also becomes an example for the art director."""
        wp = self.db.get_wallpaper(wallpaper_id)
        if wp is not None and wp.get("source") == "ai_gen" and wp.get("gen_prompt"):
            custom = theme.get("kind") == "custom"
            self.db.record_ai_example(
                scene=str(wp["gen_prompt"]),
                vote=vote,
                note=reason,
                theme_id=int(theme["id"]) if custom else None,
                theme_name=str(theme.get("name") or "") if custom else "",
                wallpaper_id=wallpaper_id,
            )
        if not reason.strip():
            self._update_taste_after_vote(theme, reason)
            return
        self._spawn_bg(self._learn_from_note(wallpaper_id, vote, theme, reason))

    async def _learn_from_note(
        self, wallpaper_id: int, vote: int, theme: dict[str, Any], reason: str
    ) -> str:
        scope = classify_feedback_scope(reason, theme)
        if (
            theme.get("kind") == "custom"
            and self.session is not None
            and self.llm.resolve_backend()[0] != "none"
        ):
            try:
                scope = await classify_feedback_scope_llm(
                    self.session,
                    self.llm,
                    reason=reason,
                    theme_name=str(theme.get("name") or ""),
                    theme_prompt=str(theme.get("prompt") or ""),
                ) or scope
            except Exception as exc:  # the quick guess is good enough
                LOG.debug("Note scope classification failed: %s", exc)
        self.db.set_feedback_scope(wallpaper_id, vote, scope)
        self._last_note = {"scope": scope, "theme": str(theme.get("name") or ""), "at": time.time()}
        self._update_taste_after_vote(theme, reason)
        self.emit_state_changed()
        return scope

    def _update_taste_after_vote(self, theme: dict[str, Any], reason: str) -> None:
        if theme["kind"] == "custom":
            events = self.db.get_recent_feedback(theme["id"], limit=40)
            det = distill_taste_profile_deterministic(theme.get("taste_profile"), events)
            self.db.update_theme_taste(theme["id"], det)
            self.db.update_theme_queries(
                theme["id"], build_deterministic_queries(theme["prompt"], det)
            )
        global_events = self.db.get_recent_feedback(None, limit=50)
        global_det = distill_taste_profile_deterministic(self.db.get_global_taste(), global_events)
        self.db.set_global_taste(global_det)

        if reason.strip() and self.config.ollama_enabled and self.session is not None:
            self._spawn_bg(self._async_refine_taste(theme["id"] if theme["kind"] == "custom" else None))

    async def _async_refine_taste(self, theme_id: int | None) -> None:
        if self.session is None:
            return
        if theme_id is not None:
            theme = self.db.get_theme(theme_id)
            if theme is not None:
                events = self.db.get_recent_feedback(theme_id, limit=40)
                refined = await distill_taste_profile_ollama(
                    self.session, theme.get("taste_profile"), events, self.config, llm=self.llm
                )
                self.db.update_theme_taste(theme_id, refined)
                expanded = await expand_theme_queries_ollama(
                    self.session, theme["prompt"], refined, self.config, llm=self.llm
                )
                self.db.update_theme_queries(theme_id, expanded)
        global_events = self.db.get_recent_feedback(None, limit=50)
        global_refined = await distill_taste_profile_ollama(
            self.session, self.db.get_global_taste(), global_events, self.config, llm=self.llm
        )
        self.db.set_global_taste(global_refined)

    async def handle_set_theme(self, prompt_or_slug: str) -> dict[str, Any]:
        self._music_event_gen += 1
        self._invalidate_queued_next()
        theme, created_new = self.db.create_or_activate_theme(prompt_or_slug)
        self.music.wake()
        llm_ready = self.llm.resolve_backend()[0] != "none"
        if theme["kind"] == "music":
            mood_target, _ = self._active_music_context(theme)
            if mood_target:
                self.db.update_theme_queries(
                    theme["id"], build_music_queries(mood_target, theme.get("taste_profile"))
                )
        elif theme["kind"] == "custom" and (created_new or not theme.get("queries", {}).get("day")):
            det_q = build_deterministic_queries(theme["prompt"], theme.get("taste_profile"))
            self.db.update_theme_queries(theme["id"], det_q)
            if llm_ready and self.session is not None:
                self._spawn_bg(self._async_expand_theme(theme["id"]))
        elif theme["kind"] == "discover" and llm_ready and self.session is not None:
            self._spawn_bg(self._async_expand_discover(theme["id"]))
        if created_new:
            self._spawn_bg(self._refresh_theme_card(theme["id"], rewrite_brief=False))

        self.emit_state_changed()
        self._prefetch_event.set()
        res = await self.rotate_now(skipped_early=False)
        return {"created": created_new, **res}

    # ---- Live Music Event & Theme Handlers ----

    async def _on_music_event(self, decision: MusicDecision) -> None:
        """Respond to MusicTracker state changes, subtle OKLCH tint shifts, and wallpaper shifts."""
        self.emit_state_changed()
        if decision.kind not in ("tint_drift", "wallpaper_shift"):
            return
        self._music_event_gen += 1
        my_gen = self._music_event_gen
        allowed, _ = await self._music_event_allowed()
        if not allowed:
            return

        async with self._music_lock:
            if my_gen != self._music_event_gen:
                return
            allowed, theme = await self._music_event_allowed()
            if not allowed or theme is None:
                return
            target_theme_id = int(theme["id"])
            if decision.kind == "tint_drift":
                if self._apply_lock.locked():
                    return
                drift_args: tuple[
                    AdaptivePalette, SolarState, dict[str, Any], Path, AdaptivePalette
                ] | None = None
                effective_mode = self._effective_drift_mode()
                async with self._apply_lock:
                    if my_gen != self._music_event_gen:
                        return
                    allowed_inner, theme_inner = await self._music_event_allowed()
                    if (
                        not allowed_inner
                        or theme_inner is None
                        or int(theme_inner["id"]) != target_theme_id
                    ):
                        return
                    wp = self.db.get_current_wallpaper()
                    if wp is None:
                        return
                    file_path = self._resolve_wallpaper_file(wp)
                    if file_path is None:
                        return
                    feats = self._features_for_wallpaper(wp, file_path)
                    solar_state = self._effective_solar_state(theme_inner)
                    _, mood_bias = self._active_music_context(theme_inner)
                    new_pal = generate_palette(
                        feats,
                        is_dark=solar_state.is_dark,
                        tint_strength=self.config.tint_strength,
                        mood_bias=mood_bias,
                    )
                    prev_pal = self._resolve_previous_palette()
                    if (
                        prev_pal is not None
                        and prev_pal.is_dark == new_pal.is_dark
                        and palette_distance(prev_pal, new_pal) < 2.0
                    ):
                        return
                    self._cancel_theme_transition()
                    use_anim = bool(
                        effective_mode != "off"
                        and prev_pal is not None
                        and prev_pal.is_dark == new_pal.is_dark
                        and self.config.theme_drift_seconds >= 5
                    )
                    if use_anim:
                        assert prev_pal is not None
                        drift_args = (new_pal, solar_state, wp, file_path, prev_pal)
                    else:
                        await self._apply_palette_object(
                            new_pal,
                            solar_state,
                            wp,
                            file_path,
                            prev_palette=prev_pal,
                            animate=False,
                        )
                        if effective_mode == "continuous":
                            self._start_continuous_drift_to_next(
                                new_pal, solar_state, int(wp["id"])
                            )
                if drift_args is not None and my_gen == self._music_event_gen and not self.is_paused():
                    pal_arg, sol_arg, wp_arg, path_arg, prev_arg = drift_args
                    self._start_theme_drift(
                        pal_arg,
                        sol_arg,
                        wp_arg,
                        path_arg,
                        prev_arg,
                        continue_to_next=(effective_mode == "continuous"),
                    )
                self.emit_state_changed()
                return

            # wallpaper_shift
            mood_dict = decision.mood.to_dict() if decision.mood is not None else self.music.current_mood_dict()
            if mood_dict:
                base_prompt = "" if theme["kind"] == "music" else str(theme.get("prompt") or "")
                new_q = build_music_queries(
                    mood_dict,
                    theme.get("taste_profile"),
                    base_prompt=base_prompt,
                )
                if theme["kind"] == "music":
                    self.db.update_theme_queries(theme["id"], new_q)
                    theme = self.db.get_theme(theme["id"]) or theme
            self._invalidate_queued_next()
            solar_state = self._effective_solar_state(theme)
            ready = self._ready_queued_candidates(
                theme["id"],
                solar_state.phase,
                solar_state.is_dark,
                require_unseen=True,
                limit=20,
            )
            has_mood_match = False
            if mood_dict and ready:
                for cand_wp in ready[:10]:
                    cand_feats = features_from_dict(
                        {
                            **(cand_wp.get("palette") or {}),
                            "mean_luma": cand_wp.get("mean_luma"),
                            "saturation": cand_wp.get("saturation"),
                            "busyness": cand_wp.get("busyness"),
                            "dominant_hue_deg": cand_wp.get("dominant_hue"),
                        },
                        width=int(cand_wp.get("width") or 0),
                        height=int(cand_wp.get("height") or 0),
                        phash=int(cand_wp.get("phash") or 0),
                    )
                    if (
                        music_mood_score(
                            cand_feats,
                            tags=cand_wp.get("tags") or [],
                            title=str(cand_wp.get("title") or ""),
                            mood_target=mood_dict,
                        )
                        >= 0.12
                    ):
                        has_mood_match = True
                        break
            if len(ready) < 2 or (mood_dict and not has_mood_match):
                await self.ensure_pool(
                    theme,
                    solar_state.phase,
                    target=max(2, self.config.prefetch_target),
                    target_is_dark=solar_state.is_dark,
                )
            if my_gen != self._music_event_gen:
                return
            allowed2, theme2 = await self._music_event_allowed()
            if not allowed2 or theme2 is None or int(theme2["id"]) != target_theme_id:
                return
            await self.rotate_now(skipped_early=False)

    async def handle_save_music_theme(
        self,
        *,
        name: str = "",
        mode: str = "snapshot",
        react_to_music: bool | None = None,
        activate: bool = True,
    ) -> dict[str, Any]:
        """Save the active music mood & chat lens as a standalone Aura theme."""
        active_theme = self.db.get_active_theme()
        m_state = self.music.get_state_payload()
        live_mood = self.music.current_mood_dict()
        active_mcfg = self._theme_music_cfg(active_theme)
        saved_mood = (
            dict(active_mcfg["mood_profile"])
            if isinstance(active_mcfg.get("mood_profile"), dict)
            else None
        )
        mood = live_mood or saved_mood
        if not mood:
            return {
                "ok": False,
                "error": "Nothing is playing right now — play music first or paste a Spotify link.",
                "state": self.build_state_payload(),
            }

        norm_mode = "linked" if str(mode or "").strip().lower() == "linked" else "snapshot"
        react_flag = (norm_mode == "linked") if react_to_music is None else bool(react_to_music)
        track = m_state.get("track") or {}
        ctx = m_state.get("playlist_context") or {}

        chosen_name = (
            " ".join(str(name or "").split()).strip()
            or str(mood.get("label") or "").strip()
            or str(ctx.get("name") or "").strip()
            or str(track.get("album") or "").strip()
            or str(track.get("title") or "").strip()
            or "Music Vibe"
        )
        taste = (
            dict(active_theme.get("taste_profile") or {})
            if active_theme["kind"] in ("custom", "music")
            else {}
        )
        motifs = [str(m).strip() for m in (mood.get("visual_motifs") or []) if str(m).strip()]
        prompt_parts = list(motifs[:3])
        if active_theme["kind"] == "custom" and active_theme.get("prompt"):
            prompt_parts.append(str(active_theme["prompt"]))
        if not prompt_parts and mood.get("texture"):
            prompt_parts.append(str(mood["texture"]))
        prompt_text = ", ".join(dict.fromkeys(p for p in prompt_parts if p)) or chosen_name
        queries = build_music_queries(mood, taste, base_prompt=prompt_text)

        overrides = dict(active_mcfg.get("mood_overrides") or {})
        music_cfg = {
            "mode": norm_mode,
            "react_to_music": react_flag,
            "source_type": str(track.get("content_kind") or ("playlist" if ctx.get("uri") else "live_music")),
            "source_uri": str(ctx.get("uri") or track.get("url") or ""),
            "source_name": str(ctx.get("name") or track.get("title") or ""),
            "override_solar": bool(overrides.get("override_solar", False)),
            "mood_profile": dict(mood),
            "mood_overrides": overrides,
        }

        mood_label = str(mood.get("label") or chosen_name)
        src_desc = str(track.get("title") or ctx.get("name") or "live music")
        if track.get("artist") and track.get("title"):
            src_desc = f"{track['title']} by {track['artist']}"
        desc_suffix = "Follows live music." if react_flag else "Saved mood snapshot."
        description = f"{mood_label} scenes inspired by {src_desc}. {desc_suffix}"

        created = self.db.create_music_saved_theme(
            name=chosen_name,
            prompt=prompt_text,
            queries=queries,
            taste_profile=taste,
            music_cfg=music_cfg,
            description=description,
            description_source="ai",
            activate=activate,
        )
        self._music_event_gen += 1
        self._invalidate_queued_next()
        if activate:
            self.music.wake()
        if self.session is not None and self.llm.resolve_backend()[0] != "none":
            self._spawn_bg(self._refresh_theme_card(created["id"], rewrite_brief=False))
        self.emit_state_changed()
        self._prefetch_event.set()
        return {"ok": True, "theme": created, "state": self.build_state_payload()}

    async def handle_music_ignore(
        self,
        *,
        match_kind: str = "",
        match_value: str = "",
        label: str = "",
    ) -> dict[str, Any]:
        """Ignore either an explicit source rule or whatever music/media item is active now."""
        if match_kind and match_value:
            try:
                rule = self.db.add_ignored_music_source(match_kind, match_value, label or match_value)
            except ValueError as exc:
                return {"ok": False, "error": str(exc), "state": self.build_state_payload()}
            self.music.on_config_updated(self.config)
            self.emit_state_changed()
            return {"ok": True, "ignored": rule, "state": self.build_state_payload()}

        res = self.music.ignore_current()
        if not res.get("ok"):
            return {
                "ok": False,
                "error": str(res.get("error") or "Nothing is playing to ignore."),
                "state": self.build_state_payload(),
            }
        self.emit_state_changed()
        return {"ok": True, "ignored": res["ignored"], "state": self.build_state_payload()}

    async def handle_music_unignore(self, ignore_id: int) -> dict[str, Any]:
        """Remove an ignored music source rule by ID."""
        removed = self.music.unignore(int(ignore_id))
        self.emit_state_changed()
        return {"ok": bool(removed), "state": self.build_state_payload()}

    async def handle_music_react(
        self,
        *,
        slug: str = "",
        react_to_music: bool = True,
        override_solar: bool | None = None,
    ) -> dict[str, Any]:
        """Toggle live music reactivity on a custom saved theme."""
        theme = self.db.get_theme(slug.strip()) if slug.strip() else self.db.get_active_theme()
        if theme is None or theme["kind"] != "custom":
            return {
                "ok": False,
                "error": "Choose one of your saved themes to toggle live music reactivity.",
                "state": self.build_state_payload(),
            }
        music_cfg = self._theme_music_cfg(theme)
        music_cfg["react_to_music"] = bool(react_to_music)
        if override_solar is not None:
            music_cfg["override_solar"] = bool(override_solar)
            cur_ovr = dict(music_cfg.get("mood_overrides") or {})
            if override_solar:
                cur_ovr["override_solar"] = True
            else:
                cur_ovr.pop("override_solar", None)
            music_cfg["mood_overrides"] = cur_ovr
        if not music_cfg.get("mode"):
            music_cfg["mode"] = "linked" if react_to_music else "snapshot"
        self._music_event_gen += 1
        self.db.update_theme_music(theme["id"], music_cfg)
        self.music.wake()
        self._invalidate_queued_next()
        active = self.db.get_active_theme()
        if active["id"] == theme["id"]:
            await self._reapply_current_palette()
        else:
            self.emit_state_changed()
        self._prefetch_event.set()
        return {"ok": True, "state": self.build_state_payload()}

    async def handle_music_seed(
        self,
        *,
        source: str = "current",
        url: str = "",
        name: str = "",
        mode: str = "snapshot",
    ) -> dict[str, Any]:
        """Seed and activate a new theme from a Spotify URL or the currently playing music."""
        norm_mode = "linked" if str(mode or "").strip().lower() == "linked" else "snapshot"
        if source == "current" and not url.strip():
            res = await self.handle_save_music_theme(
                name=name,
                mode=norm_mode,
                react_to_music=(norm_mode == "linked"),
                activate=True,
            )
            if res.get("ok"):
                self._spawn_bg(self.rotate_now(skipped_early=False))
            return res

        link = url.strip()
        if not link:
            return {
                "ok": False,
                "error": "Enter a Spotify playlist, album, or track link.",
                "state": self.build_state_payload(),
            }
        if self.session is None:
            async with aiohttp.ClientSession() as tmp_sess:
                seeded = await self.music.seed_from_spotify_url(tmp_sess, link)
        else:
            seeded = await self.music.seed_from_spotify_url(self.session, link)
        if not seeded.get("ok"):
            return {
                "ok": False,
                "error": str(seeded.get("error") or "Could not load Spotify metadata."),
                "state": self.build_state_payload(),
            }
        mood = seeded["mood"]
        chosen_name = " ".join(str(name or "").split()).strip() or str(seeded.get("title") or "Spotify Vibe")
        motifs = [str(m).strip() for m in (mood.get("visual_motifs") or []) if str(m).strip()]
        prompt_text = ", ".join(motifs[:4]) or str(mood.get("texture") or chosen_name)
        music_cfg = {
            "mode": norm_mode,
            "react_to_music": (norm_mode == "linked"),
            "source_type": str(seeded.get("source_type") or "playlist"),
            "source_uri": str(seeded.get("uri") or link),
            "source_name": str(seeded.get("title") or chosen_name),
            "override_solar": False,
            "mood_profile": dict(mood),
            "mood_overrides": {},
        }
        subtitle = str(seeded.get("subtitle") or "").strip()
        mood_label = str(mood.get("label") or chosen_name)
        desc = f"{mood_label} scenes from {seeded.get('title') or chosen_name}" + (
            f" ({subtitle})." if subtitle else "."
        )
        created = self.db.create_music_saved_theme(
            name=chosen_name,
            prompt=prompt_text,
            queries=seeded["queries"],
            taste_profile={},
            music_cfg=music_cfg,
            description=desc,
            description_source="ai",
            activate=True,
        )
        self._music_event_gen += 1
        self._invalidate_queued_next()
        self.music.wake()
        self.emit_state_changed()
        self._prefetch_event.set()
        rot = await self.rotate_now(skipped_early=False)
        return {"ok": True, "theme": created, "rotated": rot.get("ok", False), "state": self.build_state_payload()}

    async def handle_steer(self, instruction: str) -> dict[str, Any]:
        """Refine queries & taste for the active theme without changing the theme itself."""
        cleaned = instruction.strip()
        if not cleaned:
            return {"ok": False, "error": "Enter a steering note first.", "state": self.build_state_payload()}
        self._invalidate_queued_next()

        theme = self.db.get_active_theme()
        if theme["kind"] == "favorites":
            return {
                "ok": False,
                "error": "Favorites only cycles liked wallpapers — switch to a custom or Discover theme to steer.",
                "state": self.build_state_payload(),
            }

        if theme["kind"] == "discover":
            updated_taste = apply_steer_deterministic(self.db.get_global_taste(), cleaned)
            self.db.set_global_taste(updated_taste)
            base_prompt = "new wallpapers inspired by user favorites"
            favs = self.db.get_all_favorites()
            fav_ctx = [str(f.get("title") or "") for f in favs[:8]]
            fallback_queries = build_discover_queries(
                favs, self.db.get_recent_feedback(None, 40), updated_taste
            )
        else:
            updated_taste = apply_steer_deterministic(theme.get("taste_profile"), cleaned)
            self.db.update_theme_taste(theme["id"], updated_taste)
            base_prompt = theme["prompt"]
            fav_ctx = None
            fallback_queries = build_deterministic_queries(base_prompt, updated_taste)

        self.db.clear_theme_queue(theme["id"], keep_ai=theme["kind"] == "custom")
        queries = fallback_queries
        if self.llm.resolve_backend()[0] != "none" and self.session is not None:
            try:
                queries = await asyncio.wait_for(
                    expand_theme_queries_ollama(
                        self.session,
                        base_prompt,
                        updated_taste,
                        self.config,
                        favorite_context=fav_ctx,
                        llm=self.llm,
                    ),
                    timeout=14.0,
                )
            except Exception as exc:
                LOG.debug("Steer LLM query expansion fallback used (%s)", exc)
                queries = fallback_queries

        self.db.update_theme_queries(theme["id"], queries)
        self._spawn_bg(self._refresh_theme_card(theme["id"], rewrite_brief=True))
        self.emit_state_changed()
        self._prefetch_event.set()
        res = await self.rotate_now(skipped_early=False)
        return {"steered": cleaned, **res}

    async def handle_clear_steer(self, note: str = "") -> dict[str, Any]:
        """Remove one or all active steering notes for the active theme."""
        self._invalidate_queued_next()
        theme = self.db.get_active_theme()
        if theme["kind"] == "favorites":
            return {"ok": False, "error": "Favorites has no steering notes.", "state": self.build_state_payload()}

        llm_ready = self.llm.resolve_backend()[0] != "none"
        if theme["kind"] == "discover":
            updated_taste = remove_steer_deterministic(self.db.get_global_taste(), note)
            self.db.set_global_taste(updated_taste)
            queries = build_discover_queries(
                self.db.get_all_favorites(), self.db.get_recent_feedback(None, 40), updated_taste
            )
            self.db.update_theme_queries(theme["id"], queries)
            if llm_ready and self.session is not None:
                self._spawn_bg(self._async_expand_discover(theme["id"]))
        else:
            updated_taste = remove_steer_deterministic(theme.get("taste_profile"), note)
            self.db.update_theme_taste(theme["id"], updated_taste)
            queries = build_deterministic_queries(theme["prompt"], updated_taste)
            self.db.update_theme_queries(theme["id"], queries)
            if llm_ready and self.session is not None:
                self._spawn_bg(self._async_expand_theme(theme["id"]))
            self._spawn_bg(self._refresh_theme_card(theme["id"], rewrite_brief=True))

        self.db.clear_theme_queue(theme["id"], keep_ai=theme["kind"] == "custom")
        self.db.reset_search_page(theme["id"])
        self.emit_state_changed()
        self._prefetch_event.set()
        return {"ok": True, "state": self.build_state_payload()}

    def _select_chat_picks(
        self, pool: list[dict[str, Any]], *, limit: int = 4
    ) -> list[dict[str, Any]]:
        """Choose up to `limit` locally available candidates, maximizing source diversity."""
        ready: list[tuple[dict[str, Any], Path]] = []
        seen_ids: set[int] = set()
        for wp in pool:
            wp_id = int(wp["id"])
            if wp_id in seen_ids or wp.get("status") == "banned":
                continue
            p = self._resolve_wallpaper_file(wp)
            if p is None or not p.exists():
                continue
            seen_ids.add(wp_id)
            ready.append((wp, p))

        chosen: list[tuple[dict[str, Any], Path]] = []
        used_sources: set[str] = set()
        for wp, p in ready:
            src = str(wp.get("source") or "")
            if src not in used_sources:
                used_sources.add(src)
                chosen.append((wp, p))
                if len(chosen) >= limit:
                    break
        for wp, p in ready:
            if len(chosen) >= limit:
                break
            if all(int(c["id"]) != int(wp["id"]) for c, _ in chosen):
                chosen.append((wp, p))

        return [
            {
                "id": int(wp["id"]),
                "title": str(wp.get("title") or f"Wallpaper #{wp['id']}")[:64],
                "source": str(wp.get("source") or ""),
                "local_path": str(p),
                "thumb_url": f"http://127.0.0.1:{self.config.api_port}/api/thumb/{int(wp['id'])}",
                "width": int(wp.get("width") or 0),
                "height": int(wp.get("height") or 0),
            }
            for wp, p in chosen
        ]

    def handle_get_chat(self, limit: int = 30) -> dict[str, Any]:
        """Return persistent chat history for the active theme."""
        theme = self.db.get_active_theme()
        return {
            "ok": True,
            "theme_id": theme["id"],
            "messages": self.db.get_chat_messages(theme["id"], limit=limit),
            "llm": self.llm.status(),
        }

    def handle_clear_chat(self) -> dict[str, Any]:
        """Clear chat history for the active theme."""
        theme = self.db.get_active_theme()
        deleted = self.db.clear_chat_messages(theme["id"])
        self.emit_state_changed()
        return {"ok": True, "deleted": deleted, "theme_id": theme["id"], "messages": []}

    async def handle_chat(self, message: str) -> dict[str, Any]:
        """Handle a live conversational curator turn and return assistant reply + 2x2 pick grid."""
        cleaned = " ".join(message.split())
        if not cleaned:
            return {"ok": False, "error": "Enter a message first."}

        theme = self.db.get_active_theme()
        solar_state = self.solar.current_state(solar_mode=self.config.solar_mode)
        history_before = self.db.get_chat_messages(theme["id"], limit=16)
        user_msg_row = self.db.add_chat_message(theme["id"], "user", cleaned)

        current_wp = self.db.get_current_wallpaper()
        current_jpeg: bytes | None = None
        if current_wp is not None:
            curr_path = self._resolve_wallpaper_file(current_wp)
            if curr_path is not None and curr_path.exists():
                current_jpeg = await asyncio.to_thread(
                    encode_single_thumbnail, curr_path, max_dim=512
                )

        taste = (
            self.db.get_global_taste()
            if theme["kind"] == "discover"
            else dict(theme.get("taste_profile") or {})
        )
        queries = dict(theme.get("queries") or {})
        music_reactive_turn = bool(self.config.music_enabled and self._is_music_reactive(theme))
        music_state_now = self.music.get_state_payload() if music_reactive_turn else None
        music_cfg_now = self._theme_music_cfg(theme) if music_reactive_turn else None

        if self.session is None:
            # Offline/test safety if session isn't started yet
            async with aiohttp.ClientSession() as temp_sess:
                curated = await run_curator_turn(
                    self.llm,
                    temp_sess,
                    user_message=cleaned,
                    theme=theme,
                    taste=taste,
                    queries=queries,
                    current_wp=current_wp,
                    current_image_jpeg=current_jpeg,
                    solar_phase=solar_state.phase,
                    is_dark=solar_state.is_dark,
                    chat_history=history_before,
                    ai_wallpapers_enabled=self.config.ai_wallpapers_enabled,
                    music_state=music_state_now,
                    music_config=music_cfg_now,
                )
        else:
            curated = await run_curator_turn(
                self.llm,
                self.session,
                user_message=cleaned,
                theme=theme,
                taste=taste,
                queries=queries,
                current_wp=current_wp,
                current_image_jpeg=current_jpeg,
                solar_phase=solar_state.phase,
                is_dark=solar_state.is_dark,
                chat_history=history_before,
                ai_wallpapers_enabled=self.config.ai_wallpapers_enabled,
                music_state=music_state_now,
                music_config=music_cfg_now,
            )

        if curated.get("ban_current") and current_wp is not None:
            await self.handle_vote(-1, cleaned)
        elif curated.get("favorite_current") and current_wp is not None:
            await self.handle_vote(1, cleaned)

        if music_reactive_turn and curated.get("ignore_current_source"):
            ign_res = await self.handle_music_ignore()
            if not ign_res.get("ok") and ign_res.get("error"):
                curated["reply"] = f"{curated['reply']} ({ign_res['error']})"

        music_overrides = curated.get("music_overrides") if music_reactive_turn else None
        music_bias_changed = False
        if isinstance(music_overrides, dict) and music_overrides and theme["kind"] in ("music", "custom"):
            m_cfg = self._theme_music_cfg(theme)
            cur_ovr = dict(m_cfg.get("mood_overrides") or {})
            for k, v in music_overrides.items():
                if k == "shift_sensitivity":
                    level: str | None = None
                    if isinstance(v, str) and v.strip().lower() in VALID_MUSIC_SENSITIVITIES:
                        level = v.strip().lower()
                    elif isinstance(v, (int, float)) and not isinstance(v, bool):
                        num = float(v)
                        if num <= 0.35:
                            level = "calm"
                        elif num >= 0.70:
                            level = "reactive"
                        else:
                            level = "smooth"
                    if level is not None:
                        self.config.music_shift_sensitivity = level
                        save_config(self.config, self.paths.config_file)
                        self.music.on_config_updated(self.config)
                        cur_ovr["shift_sensitivity"] = level
                elif k == "override_solar":
                    m_cfg["override_solar"] = bool(v)
                    cur_ovr["override_solar"] = bool(v)
                    music_bias_changed = True
                elif v is not None:
                    cur_ovr[k] = v
                    music_bias_changed = True
            m_cfg["mood_overrides"] = cur_ovr
            self.db.update_theme_music(theme["id"], m_cfg)
            theme = self.db.get_theme(theme["id"]) or theme

        if theme["kind"] != "favorites":
            base_taste = {} if curated.get("reset_filters") else dict(taste)
            if curated.get("reset_filters"):
                base_taste["steering_notes"] = []
                base_taste["likes"] = []
                base_taste["dislikes"] = []
                self.db.reset_search_page(theme["id"])
            else:
                notes = list(base_taste.get("steering_notes") or [])
                if curated["action"] != "none" and cleaned not in notes:
                    notes = (notes + [cleaned[:120]])[-6:]
                base_taste["steering_notes"] = notes

            base_taste["aesthetic_rubric"] = curated["aesthetic_rubric"]
            base_taste["subject_boosts"] = curated["subject_boosts"]
            base_taste["avoid_subjects"] = curated["avoid_subjects"]
            base_taste["boost_tags"] = curated["subject_boosts"]
            base_taste["avoid_tags"] = curated["avoid_subjects"]

            if theme["kind"] == "discover":
                self.db.set_global_taste(base_taste)
            else:
                self.db.update_theme_taste(theme["id"], base_taste)

            new_queries = {
                "day": curated["search_queries"]["day"],
                "twilight": curated["search_queries"]["twilight"],
                "night": curated["search_queries"]["night"],
                "negative": curated["avoid_subjects"],
            }
            self.db.update_theme_queries(theme["id"], new_queries)
            theme = self.db.get_theme(theme["id"]) or theme
            if theme["kind"] == "custom" and (curated["action"] != "none" or curated.get("reset_filters")):
                # The chat changed the theme's direction: rewrite its brief and description.
                self._spawn_bg(self._refresh_theme_card(theme["id"], rewrite_brief=True))

        if music_bias_changed and curated["action"] not in ("refresh_picks", "broaden_search"):
            self._invalidate_queued_next()
            await self._reapply_current_palette()

        picks: list[dict[str, Any]] = []
        if curated["action"] in ("refresh_picks", "broaden_search"):
            if theme["kind"] == "favorites":
                pool = self.db.get_all_favorites()
                luma_matched = [
                    wp
                    for wp in pool
                    if luma_matches_solar(
                        wp.get("mean_luma"),
                        (wp.get("palette") or {}).get("p90_luma"),
                        solar_state.phase,
                        solar_state.is_dark,
                    )
                ]
                picks = self._select_chat_picks(luma_matched or pool, limit=4)
            else:
                explicit_ai_req = bool(_AI_GEN_REQUEST_RE.search(cleaned))
                self.db.clear_theme_queue(theme["id"], keep_ai=theme["kind"] == "custom")
                if curated["action"] == "broaden_search" and not curated.get("reset_filters"):
                    self.db.bump_search_page(theme["id"], solar_state.phase)
                await self.ensure_pool(
                    theme,
                    solar_state.phase,
                    target=4,
                    force_ai=explicit_ai_req,
                )
                pool = self.db.get_queued_candidates(
                    theme["id"], solar_state.phase, require_unseen=False, limit=16
                )
                luma_matched = [
                    wp
                    for wp in pool
                    if (self.config.ai_wallpapers_enabled or wp.get("source") != "ai_gen")
                    and luma_matches_solar(
                        wp.get("mean_luma"),
                        (wp.get("palette") or {}).get("p90_luma"),
                        solar_state.phase,
                        solar_state.is_dark,
                    )
                ]
                if explicit_ai_req and self.config.ai_wallpapers_enabled:
                    luma_matched.sort(
                        key=lambda wp: 0 if wp.get("source") == "ai_gen" else 1
                    )
                picks = self._select_chat_picks(luma_matched, limit=4)
                if (
                    explicit_ai_req
                    and self.config.ai_wallpapers_enabled
                    and self._last_ai_error
                    and not any(p.get("source") == "ai_gen" for p in picks)
                    and self._last_ai_error not in curated["reply"]
                ):
                    curated["reply"] = f"{curated['reply']} ({self._last_ai_error})"

        saved_theme_obj: dict[str, Any] | None = None
        save_name = str(curated.get("save_theme_name") or "").strip() if music_reactive_turn else ""
        if save_name:
            save_mode = str(curated.get("save_theme_mode") or "snapshot").strip().lower()
            save_res = await self.handle_save_music_theme(
                name=save_name,
                mode=save_mode,
                react_to_music=(save_mode == "linked"),
                activate=True,
            )
            if save_res.get("ok") and save_res.get("theme"):
                saved_theme_obj = save_res["theme"]
            elif save_res.get("error"):
                curated["reply"] = str(save_res["error"])

        assistant_row = self.db.add_chat_message(
            theme["id"],
            "assistant",
            curated["reply"],
            picks=picks,
            action=curated["action"],
            provider=curated["provider"],
        )
        reply_theme_id = theme["id"]
        if saved_theme_obj is not None and int(saved_theme_obj["id"]) != int(theme["id"]):
            assistant_row = self.db.add_chat_message(
                saved_theme_obj["id"],
                "assistant",
                curated["reply"],
                picks=picks,
                action=curated["action"],
                provider=curated["provider"],
            )
            reply_theme_id = saved_theme_obj["id"]

        self.emit_state_changed()
        self._prefetch_event.set()
        result_payload: dict[str, Any] = {
            "ok": True,
            "user_message": user_msg_row,
            "message": assistant_row,
            "picks": picks,
            "messages": self.db.get_chat_messages(reply_theme_id, limit=30),
            "state": self.build_state_payload(),
        }
        if saved_theme_obj is not None:
            result_payload["saved_theme"] = saved_theme_obj
        return result_payload

    async def handle_edit_theme(
        self, slug: str, *, name: str | None = None, description: str | None = None
    ) -> dict[str, Any]:
        """Rename a custom theme and/or set its description. An empty description hands it back to
        the AI; a written one is kept and counts as direction for the theme's brief."""
        theme = self.db.get_theme(slug.strip()) if slug.strip() else None
        if theme is None or theme["kind"] != "custom":
            return {"ok": False, "error": "Only your own themes can be renamed or described.",
                    "state": self.build_state_payload()}
        if name is not None and " ".join(name.split()) != theme["name"]:
            error = self.db.rename_theme(theme["id"], name)
            if error:
                return {"ok": False, "error": error, "state": self.build_state_payload()}
        if description is not None:
            text = " ".join(description.split())
            current = theme.get("description") or ""
            if text != current:  # unchanged (even an AI-written one) stays as it is
                # Written: theirs from now on. Emptied: the AI writes a fresh one.
                self.db.set_theme_description(theme["id"], text, "user" if text else "")
                self._spawn_bg(self._refresh_theme_card(theme["id"], rewrite_brief=True))
        self.emit_state_changed()
        return {"ok": True, "state": self.build_state_payload()}

    async def _refresh_theme_card(self, theme_id: int, *, rewrite_brief: bool) -> bool:
        """Rewrite a custom theme's brief (from its chat) and, unless the user wrote it, its
        description (aura/theme_card.py). False when no model answered."""
        if self.session is None:
            return False
        lock = self._card_locks.setdefault(int(theme_id), asyncio.Lock())
        async with lock:
            theme = self.db.get_theme(int(theme_id))
            if theme is None or theme["kind"] != "custom":
                return False
            inputs = card_inputs(theme, self.db.get_chat_messages(theme["id"], limit=100))
            direction_key = f"theme_direction_{theme['id']}"
            inputs["direction"] = self.db.get_meta(direction_key)
            try:
                card = await write_theme_card(self.llm, self.session, inputs, rewrite_brief=rewrite_brief)
            except Exception as exc:  # noqa: BLE001 - a card is never worth failing a request over
                LOG.warning("Theme card for %s not written: %s", theme["name"], exc)
                return False
            if card is None:
                return False
            if rewrite_brief and card["brief"] and card["brief"] != theme["prompt"]:
                LOG.info("Theme %s now shows: %s (was: %s)", theme["name"], card["brief"], theme["prompt"])
                self.db.set_theme_prompt(theme["id"], card["brief"])
            fresh = self.db.get_theme(theme["id"]) or theme
            if fresh.get("description_source") != "user" and card["description"]:
                self.db.set_theme_description(theme["id"], card["description"], "ai")
            if card.get("direction"):
                self.db.set_meta(direction_key, card["direction"])
            self.emit_state_changed()
            if rewrite_brief:
                self._spawn_bg(self._revet_queued_ai(theme["id"]))
            return True

    async def _revet_queued_ai(self, theme_id: int) -> None:
        """After steering, keep the unshown AI pictures that still fit the new brief. A picture that
        no longer fits is only taken off this theme's queue; its file stays."""
        theme = self.db.get_theme(theme_id)
        if theme is None or self.session is None or not self.llm.status().get("vision_enabled"):
            return
        taste = theme.get("taste_profile") or {}
        kept = dropped = 0
        for phase in ("dawn", "day", "dusk", "night"):
            queued = self.db.get_queued_candidates(theme_id, phase, require_unseen=True, limit=80)
            items = [wp for wp in queued if wp.get("source") == "ai_gen"]
            for start in range(0, len(items), 4):
                batch = items[start : start + 4]
                scores = await vet_candidates_batch(
                    self.llm,
                    self.session,
                    batch,
                    theme_prompt=theme["prompt"],
                    aesthetic_rubric=list(taste.get("aesthetic_rubric") or []),
                    avoid_subjects=list(taste.get("avoid_subjects") or taste.get("avoid_tags") or []),
                    solar_phase=phase,
                    is_dark=phase in ("dusk", "night"),
                )
                for wp in batch:
                    _fit, reject, reason = scores.get(wp["id"], (0.5, False, ""))
                    if reject:
                        self.db.unlink_wallpaper_theme(wp["id"], theme_id, phase)
                        LOG.info("Queued AI wallpaper #%d no longer fits: %s", wp["id"], reason)
                        dropped += 1
                    else:
                        kept += 1
        LOG.info("Re-checked queued AI wallpapers for %s: %d kept, %d dropped", theme["name"], kept, dropped)
        if dropped:
            self._invalidate_queued_next()
            self._prefetch_event.set()
            self.emit_state_changed()

    async def _backfill_theme_cards(self) -> None:
        """Write a card for each custom theme that has no description yet (themes made before
        cards existed): the brief from its chat and notes when it has any."""
        await asyncio.sleep(20.0)  # let startup's own LLM calls go first
        for theme in self.db.list_themes():
            if self._stop_event.is_set():
                return
            if theme["kind"] != "custom":
                continue
            summarized = bool(self.db.get_meta(f"theme_direction_{theme['id']}"))
            has_direction = bool((theme.get("taste_profile") or {}).get("steering_notes")) or bool(
                self.db.get_chat_messages(theme["id"], limit=1)
            )
            if theme.get("description_source") and (summarized or not has_direction):
                continue
            # A theme that only lacks the summary keeps its brief and its queue.
            await self._refresh_theme_card(
                theme["id"], rewrite_brief=has_direction and not theme.get("description_source")
            )

    async def _async_expand_theme(self, theme_id: int) -> None:
        if self.session is None:
            return
        theme = self.db.get_theme(theme_id)
        if theme is None:
            return
        expanded = await expand_theme_queries_ollama(
            self.session,
            theme["prompt"],
            theme.get("taste_profile"),
            self.config,
            llm=self.llm,
        )
        self.db.update_theme_queries(theme_id, expanded)
        self._prefetch_event.set()

    async def _async_expand_discover(self, theme_id: int) -> None:
        if self.session is None:
            return
        favs = self.db.get_all_favorites()
        if not favs:
            return
        ctx = [str(f.get("title") or "") for f in favs[:8]] + [
            str(t) for f in favs[:6] for t in (f.get("tags") or [])[:3]
        ]
        expanded = await expand_theme_queries_ollama(
            self.session,
            "new wallpapers inspired by user favorites",
            self.db.get_global_taste(),
            self.config,
            favorite_context=[c for c in ctx if c],
            llm=self.llm,
        )
        self.db.update_theme_queries(theme_id, expanded)
        self._prefetch_event.set()

    async def handle_set_solar_mode(self, mode: str) -> dict[str, Any]:
        if mode not in ("auto", "light", "dark"):
            return {"ok": False, "error": f"Invalid solar mode: {mode}"}
        self.config.solar_mode = mode
        self._invalidate_queued_next()
        save_config(self.config, self.paths.config_file)
        solar_state = self._effective_solar_state(self.db.get_active_theme())
        self._last_solar_phase = solar_state.phase
        self._last_solar_is_dark = solar_state.is_dark
        self._solar_deferred = False
        current_wp = self.db.get_current_wallpaper()
        wp_mismatch = current_wp is not None and not luma_matches_solar(
            current_wp.get("mean_luma"),
            (current_wp.get("palette") or {}).get("p90_luma"),
            solar_state.phase,
            solar_state.is_dark,
        )
        rotated_ok = False
        if wp_mismatch and self.db.get_active_theme()["kind"] != "favorites":
            res = await self.rotate_now(skipped_early=False)
            rotated_ok = bool(res.get("ok"))
        if not rotated_ok:
            await self._reapply_current_palette()
        self._wake_event.set()
        return {"ok": True, "state": self.build_state_payload()}

    async def handle_set_tint_strength(self, strength: str) -> dict[str, Any]:
        if strength not in ("off", "subtle", "balanced"):
            return {"ok": False, "error": f"Invalid tint strength: {strength}"}
        self.config.tint_strength = strength
        self._invalidate_queued_next()
        save_config(self.config, self.paths.config_file)
        await self._reapply_current_palette()
        return {"ok": True, "state": self.build_state_payload()}

    async def handle_set_drift_mode(self, mode: str) -> dict[str, Any]:
        """Switch colour drift between off, fast (one 20s drift) and continuous (predictive)."""
        if mode not in VALID_DRIFT_MODES:
            return {
                "ok": False,
                "error": f"Invalid drift mode: {mode} (use {', '.join(VALID_DRIFT_MODES)})",
            }
        self.config.apply_patch({"theme_drift_mode": mode})
        save_config(self.config, self.paths.config_file)
        self._cancel_theme_transition()
        await self._reapply_current_palette()
        self.emit_state_changed()
        return {"ok": True, "state": self.build_state_payload()}

    def handle_set_paused(self, minutes: int) -> dict[str, Any]:
        self._music_event_gen += 1
        if minutes == 0:
            self.db.set_meta("paused_until", "0")
            if not self._stop_event.is_set():
                try:
                    asyncio.get_running_loop()
                    self._spawn_bg(self._sync_solar_state_if_mismatched())
                except RuntimeError:
                    pass
        elif minutes < 0:
            self.db.set_meta("paused_until", "-1")
        else:
            self.db.set_meta("paused_until", str(time.time() + minutes * 60.0))
        self.emit_state_changed()
        self._wake_event.set()
        return {"ok": True, "state": self.build_state_payload()}

    def handle_get_favorites(self) -> dict[str, Any]:
        """Return saved (favorited) wallpapers enriched with file paths, themes, and phases."""
        saved = self.db.get_saved_wallpapers()
        items: list[dict[str, Any]] = []
        for wp in saved:
            resolved = self._resolve_wallpaper_file(wp)
            items.append(
                {
                    "id": int(wp["id"]),
                    "title": str(wp.get("title") or f"Wallpaper #{wp['id']}"),
                    "author": str(wp.get("author") or ""),
                    "source": str(wp.get("source") or ""),
                    "source_url": str(wp.get("source_url") or ""),
                    "license": str(wp.get("license") or ""),
                    "width": int(wp.get("width") or 0),
                    "height": int(wp.get("height") or 0),
                    "upvotes": int(wp.get("upvotes") or 1),
                    "mean_luma": wp.get("mean_luma"),
                    "path": str(resolved) if resolved is not None else "",
                    "thumb_url": f"http://127.0.0.1:{self.config.api_port}/api/thumb/{int(wp['id'])}",
                    "palette": wp.get("palette") or {},
                    "themes": list(wp.get("themes") or []),
                    "phases": list(wp.get("phases") or []),
                    "saved_at": wp.get("last_upvoted_at") or wp.get("created_at"),
                }
            )
        return {"ok": True, "favorites": items, "count": len(items)}

    def handle_get_hidden(self) -> dict[str, Any]:
        """Wallpapers marked "Never show" (their files are gone, so thumbnails come from the source)."""
        items = [
            {
                "id": int(row["id"]),
                "title": str(row.get("title") or f"Wallpaper #{row['id']}"),
                "source": str(row.get("source") or ""),
                "source_url": str(row.get("source_url") or ""),
                "thumb_url": str(row.get("url_thumb") or ""),
                "width": int(row.get("width") or 0),
                "height": int(row.get("height") or 0),
                "hidden_at": row.get("hidden_at"),
                "reason": str(row.get("reason") or ""),
            }
            for row in self.db.get_hidden_wallpapers()
        ]
        return {"ok": True, "hidden": items, "count": len(items)}

    async def handle_unhide(self, wallpaper_id: int) -> dict[str, Any]:
        """Allow a hidden wallpaper again and re-learn the taste profile without that vote."""
        ok = self.db.unhide_wallpaper(int(wallpaper_id))
        if ok:
            if self._pending_ban and self._pending_ban["wallpaper_id"] == int(wallpaper_id):
                self._finalize_pending_ban()  # the Undo window no longer applies
            self._update_taste_after_vote(self.db.get_active_theme(), "")
            self.emit_state_changed()
        return {**self.handle_get_hidden(), "ok": ok}

    def handle_unfavorite(self, wallpaper_id: int) -> dict[str, Any]:
        """Remove a saved wallpaper from Favorites without banning it."""
        removed = self.db.remove_favorite(int(wallpaper_id))
        if removed is None:
            return {
                "ok": False,
                "error": f"Saved wallpaper #{wallpaper_id} not found.",
                "favorites": self.handle_get_favorites()["favorites"],
                "state": self.build_state_payload(),
            }

        fav_raw = removed.get("favorite_path")
        if fav_raw:
            try:
                fav_p = Path(str(fav_raw)).resolve()
                loc_raw = removed.get("local_path")
                loc_p = Path(str(loc_raw)).resolve() if loc_raw else None
                fav_dir = self.paths.favorites_dir.resolve()
                if (
                    fav_p.is_relative_to(fav_dir)
                    and fav_p != loc_p
                    and fav_p.exists()
                    and fav_p.is_file()
                ):
                    fav_p.unlink(missing_ok=True)
            except Exception as exc:
                LOG.debug("Failed unlinking unfavorited copy %s: %s", fav_raw, exc)

        self.emit_state_changed()
        return {
            "ok": True,
            "removed_id": int(wallpaper_id),
            "favorites": self.handle_get_favorites()["favorites"],
            "state": self.build_state_payload(),
        }

    async def handle_update_config(self, patch_json: str) -> dict[str, Any]:
        patch = json.loads(patch_json)
        if not isinstance(patch, dict):
            return {"ok": False, "error": "Expected JSON object"}
        old_interval = self.config.interval_minutes
        old_sync = {
            name: bool(getattr(self.config, name))
            for name in (
                "sync_gtk4_accent",
                "sync_alacritty",
                "sync_brave",
                "sync_t3",
                "sync_obsidian",
            )
        }
        old_vault_dir = self._obsidian_vault_dir()
        self.config.apply_patch(patch)
        save_config(self.config, self.paths.config_file)
        self._invalidate_queued_next()
        turned_off = {
            name for name, was_on in old_sync.items() if was_on and not getattr(self.config, name)
        }
        if turned_off:
            # Stop any running drift first so it cannot rewrite what is being reverted.
            self._cancel_theme_transition()
            await self._revert_external_syncs(turned_off, old_vault_dir)
        if self.config.interval_minutes != old_interval:
            now = time.time()
            last_hist = self.db.get_last_history_entry()
            if last_hist and last_hist.get("shown_at"):
                elapsed = max(0.0, now - float(last_hist["shown_at"]))
                remaining = max(5.0, self.config.interval_minutes * 60.0 - elapsed)
                self._next_rotation_at = now + remaining
            else:
                self._next_rotation_at = now + self.config.interval_minutes * 60.0
        self._music_event_gen += 1
        self.providers.refresh_config(self.config)
        self.music.on_config_updated(self.config)
        self.solar.fallback_lat = self.config.fallback_lat
        self.solar.fallback_lon = self.config.fallback_lon
        self._ai_backoff_until = 0.0
        if not self.config.ai_wallpapers_enabled:
            self._clear_ai_error_state()
        await self._reapply_current_palette()
        self.emit_state_changed()
        self._wake_event.set()
        self._prefetch_event.set()
        return {"ok": True, "config": self.config.to_dict(), "state": self.build_state_payload()}

    async def _revert_external_syncs(self, turned_off: set[str], vault_dir: Path) -> None:
        """Undo the files of every sync target that was just switched off."""
        try:
            if "sync_gtk4_accent" in turned_off:
                remove_gtk4_accent_import(self.paths.gtk4_dir)
            if "sync_alacritty" in turned_off:
                clear_alacritty_theme(self.paths.alacritty_theme_file)
            if "sync_brave" in turned_off and clear_brave_policy(self.paths.brave_policy_file):
                await refresh_brave_policy()
            if "sync_t3" in turned_off:
                remove_t3_theme(self.paths.t3_themes_dir)
            if "sync_obsidian" in turned_off:
                remove_obsidian_snippet(vault_dir)
        except Exception as exc:
            LOG.warning("Reverting app theme sync failed: %s", exc)

    def cleanup_cache(self) -> int:
        """Enforce cache_max_mb via LRU eviction without deleting favorites or active image."""
        limit_bytes = self.config.cache_max_mb * 1024 * 1024
        cache_dir = self.paths.wallpapers_cache_dir
        if not cache_dir.exists():
            return 0
        total_bytes = sum(
            f.stat().st_size for f in cache_dir.iterdir() if f.is_file()
        )
        if total_bytes <= limit_bytes:
            return 0

        current_wp = self.db.get_current_wallpaper()
        current_id = current_wp["id"] if current_wp else None
        evicted = 0
        for row in self.db.get_cached_wallpapers_for_eviction(exclude_id=current_id):
            if total_bytes <= limit_bytes:
                break
            p = Path(row["local_path"])
            if p.exists() and p.is_file():
                try:
                    sz = p.stat().st_size
                    p.unlink()
                    total_bytes -= sz
                    evicted += 1
                except OSError:
                    continue
            self.db.clear_local_path(int(row["id"]))
        return evicted


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    daemon = AuraDaemon()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    for sig in (posix_signal.SIGINT, posix_signal.SIGTERM):
        loop.add_signal_handler(sig, daemon.request_stop)

    try:
        loop.run_until_complete(daemon.run_forever())
    finally:
        loop.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
