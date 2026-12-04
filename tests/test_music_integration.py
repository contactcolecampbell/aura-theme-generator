"""Integration tests for Aura's daemon music routes, chat actions, event handling, and CLI."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp
from PIL import Image

from aura import cli
from aura.daemon import AuraDaemon
from aura.music import MoodVector, MusicDecision, TrackInfo
from aura.paths import get_paths


class _MemorySecrets:
    """In-memory replacement for SecretStore so tests never touch system keyrings."""

    def __init__(self, allow_keyring: bool = True) -> None:
        self._allow_keyring = allow_keyring
        self._data: dict[str, str] = {}

    def get_key(self, provider: str) -> str | None:
        return self._data.get(provider)

    def set_key(self, provider: str, value: str) -> bool:
        self._data[provider] = value
        return True

    def delete_key(self, provider: str) -> bool:
        return self._data.pop(provider, None) is not None

    def configured_providers(self, names: tuple[str, ...] | None = None) -> dict[str, bool]:
        if names is None:
            return {k: bool(v) for k, v in self._data.items()}
        return {name: bool(self._data.get(name)) for name in names}


def _sample_track() -> TrackInfo:
    return TrackInfo(
        player_name="spotify",
        bus_name="org.mpris.MediaPlayer2.spotify",
        source_tier="music_app",
        title="Midnight City",
        artist="M83",
        album="Hurry Up, We're Dreaming",
        url="https://open.spotify.com/track/6GyFP1nfCDB8lbD2bG0Hq9",
        track_id="spotify:track:6GyFP1nfCDB8lbD2bG0Hq9",
        length_s=243.0,
        content_kind="music",
        confidence=0.98,
    )


def _sample_mood() -> MoodVector:
    return MoodVector(
        label="nocturnal synth",
        energy=0.78,
        valence=0.52,
        warmth=0.38,
        hue_bias_deg=-24.0,
        texture="neon twilight cityscape",
        visual_motifs=["neon cityscape", "wet asphalt reflection", "purple dusk sky"],
        keywords=["synthwave", "neon", "night"],
    )


class TestDaemonMusicIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        env = {
            "AURA_CONFIG_DIR": str(root / "cfg"),
            "AURA_DATA_DIR": str(root / "data"),
            "AURA_CACHE_DIR": str(root / "cache"),
            "AURA_COLOR_SCHEMES_DIR": str(root / "schemes"),
            "XDG_CONFIG_HOME": str(root / "xdg_cfg"),
            "XDG_DATA_HOME": str(root / "xdg_data"),
            "XDG_CACHE_HOME": str(root / "xdg_cache"),
        }
        self._env_patch = patch.dict(os.environ, env)
        self._sec_patch = patch("aura.daemon.SecretStore", _MemorySecrets)
        self._env_patch.start()
        self._sec_patch.start()
        self.daemon = AuraDaemon(get_paths())
        music_theme = self.daemon.db.get_theme("music")
        assert music_theme is not None
        self.daemon.db.update_theme_taste(
            music_theme["id"],
            {**(music_theme.get("taste_profile") or {}), "steering_notes": ["moody neon rain"]},
        )
        self.port = await self.daemon.start_http_api("127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.port}"
        self.client = aiohttp.ClientSession()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        for task in list(self.daemon._bg_tasks):
            task.cancel()
        if self.daemon._http_runner is not None:
            await self.daemon._http_runner.cleanup()
        self.daemon.db.close()
        self._sec_patch.stop()
        self._env_patch.stop()
        self.tmp.cleanup()

    def _seed_live_track(self) -> None:
        track = _sample_track()
        mood = _sample_mood()
        self.daemon.music._track = track
        self.daemon.music._display = track
        self.daemon.music._mood = mood
        self.daemon.music._status = "listening"
        self.daemon.music._source_tier = track.source_tier
        self.daemon.music._player_name = track.player_name
        self.daemon.music._player_bus = track.bus_name

    async def test_state_and_music_routes_lifecycle(self) -> None:
        self._seed_live_track()
        self.daemon.db.activate_theme_by_slug_or_id("music")

        async with self.client.get(f"{self.base}/api/state") as r:
            self.assertEqual(r.status, 200)
            state = await r.json()
        slugs = {t["slug"]: t for t in state.get("themes") or []}
        self.assertIn("music", slugs)
        self.assertEqual(slugs["music"]["name"], "Live Music")
        self.assertIn("music", state)
        self.assertEqual(state["music"]["status"], "listening")

        async with self.client.get(f"{self.base}/api/music/state") as r:
            self.assertEqual(r.status, 200)
            mstate = await r.json()
        for key in (
            "enabled",
            "status",
            "track",
            "mood",
            "dsp",
            "ignored_sources",
            "spotify_connected",
            "spotify_client_id_set",
        ):
            self.assertIn(key, mstate)
        self.assertEqual(mstate["track"]["title"], "Midnight City")

        # Save active music vibe as a named linked custom theme.
        with patch.object(self.daemon, "_reapply_current_palette", new=AsyncMock()):
            async with self.client.post(
                f"{self.base}/api/music/save_theme",
                json={"name": "Synth Nights", "mode": "linked", "react_to_music": True},
            ) as r:
                self.assertEqual(r.status, 200)
                saved_body = await r.json()
        self.assertTrue(saved_body["ok"])
        saved = saved_body["theme"]
        self.assertEqual(saved["kind"], "custom")
        self.assertEqual(saved["name"], "Synth Nights")
        self.assertTrue(saved["music"]["react_to_music"])
        self.assertEqual(saved["music"]["mood_profile"]["label"], "nocturnal synth")
        steers = (saved.get("taste_profile") or {}).get("steering_notes") or []
        self.assertIn("moody neon rain", steers)

        # Toggle music reactivity on custom theme vs built-in theme.
        with patch.object(self.daemon, "_reapply_current_palette", new=AsyncMock()):
            async with self.client.post(
                f"{self.base}/api/music/react",
                json={"slug": saved["slug"], "react_to_music": False, "override_solar": True},
            ) as r:
                self.assertEqual(r.status, 200)
                react_body = await r.json()
        self.assertTrue(react_body["ok"])
        updated = self.daemon.db.get_theme(saved["slug"])
        assert updated is not None
        self.assertFalse(updated["music"]["react_to_music"])
        self.assertTrue(updated["music"]["override_solar"])

        async with self.client.post(
            f"{self.base}/api/music/react",
            json={"slug": "discover", "react_to_music": True},
        ) as r:
            self.assertEqual(r.status, 200)
            bad_react = await r.json()
        self.assertFalse(bad_react["ok"])

        # Ignore current source and remove ignore rule via HTTP.
        async with self.client.post(f"{self.base}/api/music/ignore", json={}) as r:
            self.assertEqual(r.status, 200)
            ign_body = await r.json()
        self.assertTrue(ign_body["ok"])
        ign_id = int(ign_body["ignored"]["id"])
        self.assertTrue(
            any(row["id"] == ign_id for row in self.daemon.db.list_ignored_music_sources())
        )

        async with self.client.post(f"{self.base}/api/music/unignore", json={"id": ign_id}) as r:
            self.assertEqual(r.status, 200)
            unign_body = await r.json()
        self.assertTrue(unign_body["ok"])
        self.assertEqual(self.daemon.db.list_ignored_music_sources(), [])

        # Seed a new theme from Spotify URL (mocking tracker metadata/mood lookup).
        fake_seed = {
            "ok": True,
            "title": "Late Night Lo-Fi",
            "subtitle": "Editorial Playlist",
            "art_url": "",
            "mood": {
                "label": "warm cassette study",
                "energy": 0.35,
                "valence": 0.55,
                "warmth": 0.80,
                "hue_bias_deg": 28.0,
                "texture": "cozy desk lamp rain",
                "visual_motifs": ["cozy warm lamp", "rainy window study"],
                "keywords": ["lofi", "warm", "rain"],
            },
            "queries": {
                "day": "warm sunlit study plants",
                "night": "cozy desk lamp rain",
                "twilight": "amber window twilight",
            },
        }
        with patch.object(
            self.daemon.music,
            "seed_from_spotify_url",
            new=AsyncMock(return_value=fake_seed),
        ), patch.object(
            self.daemon, "_reapply_current_palette", new=AsyncMock()
        ), patch.object(
            self.daemon, "rotate_now", new=AsyncMock(return_value={"ok": True})
        ):
            async with self.client.post(
                f"{self.base}/api/music/seed",
                json={
                    "source": "spotify_url",
                    "url": "https://open.spotify.com/playlist/37i9dQZF1DX8Uebhn9wzrS",
                    "name": "Warm Study",
                    "mode": "snapshot",
                },
            ) as r:
                self.assertEqual(r.status, 200)
                seed_body = await r.json()
        self.assertTrue(seed_body["ok"])
        self.assertEqual(seed_body["theme"]["name"], "Warm Study")
        self.assertEqual(self.daemon.db.get_active_theme()["slug"], seed_body["theme"]["slug"])

    async def test_spotify_oauth_routes(self) -> None:
        # Missing client ID fails cleanly.
        async with self.client.post(f"{self.base}/api/music/spotify/auth_start", json={}) as r:
            self.assertEqual(r.status, 200)
            missing = await r.json()
        self.assertFalse(missing["ok"])

        # Configure client ID via /api/config then start OAuth flow.
        with patch.object(self.daemon, "_reapply_current_palette", new=AsyncMock()):
            async with self.client.post(
                f"{self.base}/api/config",
                json={"spotify_client_id": "abc123clientid456"},
            ) as r:
                self.assertEqual(r.status, 200)
                cfg_res = await r.json()
        self.assertTrue(cfg_res["ok"])

        async with self.client.post(f"{self.base}/api/music/spotify/auth_start", json={}) as r:
            self.assertEqual(r.status, 200)
            started = await r.json()
        self.assertTrue(started["ok"])
        self.assertIn("accounts.spotify.com/authorize", started["auth_url"])

        async def _fake_exchange(_sess: object, code: str, _state: str) -> dict[str, object]:
            assert code == "test_code"
            self.daemon.music.spotify.secrets.set_key(
                "spotify_tokens",
                json.dumps({"access_token": "tok", "refresh_token": "ref", "expires_at": 9999999999}),
            )
            return {"ok": True}

        with patch.object(
            self.daemon.music.spotify,
            "exchange_code",
            new=AsyncMock(side_effect=_fake_exchange),
        ):
            async with self.client.get(
                f"{self.base}/api/music/spotify/callback?code=test_code&state=s1"
            ) as r:
                self.assertEqual(r.status, 200)
                html_text = await r.text()
        self.assertIn("Spotify", html_text)
        self.assertTrue(self.daemon.music.spotify.is_connected())

        async with self.client.post(f"{self.base}/api/music/spotify/disconnect", json={}) as r:
            self.assertEqual(r.status, 200)
            disc = await r.json()
        self.assertTrue(disc["ok"])
        self.assertFalse(disc["state"]["music"]["spotify_connected"])

    async def test_chat_music_steering_save_and_ignore(self) -> None:
        self._seed_live_track()
        self.daemon.db.activate_theme_by_slug_or_id("music")

        # 1) Music override via chat ("warmer").
        turn_override = {
            "reply": "Shifted the music vibe slightly warmer.",
            "action": "steer",
            "provider": "test",
            "model": "mock",
            "aesthetic_rubric": "warm nocturnal cityscape",
            "subject_boosts": ["neon", "warm light"],
            "avoid_subjects": ["text"],
            "search_queries": {
                "day": "warm sunlit neon city",
                "twilight": "warm purple dusk skyline",
                "night": "warm neon cityscape rain",
            },
            "music_overrides": {"warmth_bias": 0.4},
            "save_theme_name": None,
            "save_theme_mode": None,
            "ignore_current_source": False,
            "picks": [],
        }
        with patch("aura.daemon.run_curator_turn", new=AsyncMock(return_value=turn_override)), patch.object(
            self.daemon, "_reapply_current_palette", new=AsyncMock()
        ):
            async with self.client.post(
                f"{self.base}/api/chat",
                json={"message": "make it warmer"},
            ) as r:
                self.assertEqual(r.status, 200)
                res1 = await r.json()
        self.assertTrue(res1["ok"])
        music_theme = self.daemon.db.get_theme("music")
        assert music_theme is not None
        self.assertAlmostEqual(float(music_theme["music"]["mood_overrides"]["warmth_bias"]), 0.4)

        # 2) Save theme via chat.
        turn_save = {
            "reply": "Saved Midnight Synth.",
            "action": "none",
            "provider": "test",
            "model": "mock",
            "aesthetic_rubric": "",
            "subject_boosts": [],
            "avoid_subjects": [],
            "search_queries": {"day": "", "twilight": "", "night": ""},
            "music_overrides": {},
            "save_theme_name": "Midnight Synth",
            "save_theme_mode": "linked",
            "ignore_current_source": False,
            "picks": [],
        }
        with patch("aura.daemon.run_curator_turn", new=AsyncMock(return_value=turn_save)), patch.object(
            self.daemon, "_reapply_current_palette", new=AsyncMock()
        ):
            async with self.client.post(
                f"{self.base}/api/chat",
                json={"message": "save this vibe as Midnight Synth"},
            ) as r:
                self.assertEqual(r.status, 200)
                res2 = await r.json()
        self.assertTrue(res2["ok"])
        active = self.daemon.db.get_active_theme()
        self.assertEqual(active["name"], "Midnight Synth")
        self.assertTrue(active["music"]["react_to_music"])
        chat_rows = self.daemon.db.get_chat_messages(active["id"], limit=10)
        self.assertTrue(any("Saved Midnight Synth." in row["text"] for row in chat_rows))

        # 3) Ignore source via chat.
        self._seed_live_track()
        turn_ignore = {
            "reply": "Stopped following that source.",
            "action": "none",
            "provider": "test",
            "model": "mock",
            "aesthetic_rubric": "",
            "subject_boosts": [],
            "avoid_subjects": [],
            "search_queries": {"day": "", "twilight": "", "night": ""},
            "music_overrides": {},
            "save_theme_name": None,
            "save_theme_mode": None,
            "ignore_current_source": True,
            "picks": [],
        }
        with patch("aura.daemon.run_curator_turn", new=AsyncMock(return_value=turn_ignore)):
            async with self.client.post(
                f"{self.base}/api/chat",
                json={"message": "this isn't music"},
            ) as r:
                self.assertEqual(r.status, 200)
                res3 = await r.json()
        self.assertTrue(res3["ok"])
        self.assertGreaterEqual(len(self.daemon.db.list_ignored_music_sources()), 1)

    async def test_on_music_event_tint_drift_and_wallpaper_shift(self) -> None:
        self._seed_live_track()
        self.daemon.db.activate_theme_by_slug_or_id("music")
        music_theme = self.daemon.db.get_active_theme()

        img_path = self.daemon.paths.wallpapers_cache_dir / "test_wp.png"
        img_path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 64), (24, 48, 96)).save(img_path)
        wp = self.daemon.db.upsert_wallpaper(
            source="openverse",
            external_id="ov-music-1",
            url_full="https://example.com/wp.png",
            local_path=str(img_path),
            width=1920,
            height=1080,
            phash=0x123456789ABCDEF0,
        )
        self.daemon.db.record_show(wp["id"], music_theme["id"], "night")

        with patch.object(
            self.daemon, "_resolve_previous_palette", return_value=None
        ), patch.object(
            self.daemon, "_apply_palette_object", new=AsyncMock()
        ) as apply_pal, patch.object(
            self.daemon, "rotate_now", new=AsyncMock(return_value={"ok": True})
        ) as rot_mock, patch(
            "aura.daemon.is_fullscreen_or_inhibited", new=AsyncMock(return_value=False)
        ), patch(
            "aura.daemon.is_low_battery", return_value=False
        ):
            await self.daemon._on_music_event(
                MusicDecision(kind="tint_drift", reason="subtle mood shift", mood=_sample_mood())
            )
            apply_pal.assert_awaited_once()
            rot_mock.assert_not_awaited()

            # Add two ready candidates so wallpaper_shift rotates without network fetches.
            for idx in (1, 2):
                cand_path = self.daemon.paths.wallpapers_cache_dir / f"cand_{idx}.png"
                Image.new("RGB", (64, 64), (30 * idx, 10, 80)).save(cand_path)
                cand = self.daemon.db.upsert_wallpaper(
                    source="openverse",
                    external_id=f"ov-cand-{idx}",
                    url_full=f"https://example.com/cand_{idx}.png",
                    local_path=str(cand_path),
                    mean_luma=0.25,
                    saturation=0.55,
                    dominant_hue=275.0,
                    busyness=0.25,
                    palette={"dominant_hex": "#281464"},
                    tags=["neon", "synthwave"],
                    title="Neon Skyline",
                    width=1920,
                    height=1080,
                    phash=0x1111111111111110 + idx,
                )
                self.daemon.db.link_wallpaper_theme(cand["id"], music_theme["id"], "night", 0.9)

            with patch.object(self.daemon, "ensure_pool", new=AsyncMock()):
                await self.daemon._on_music_event(
                    MusicDecision(
                        kind="wallpaper_shift",
                        reason="big vibe change",
                        mood=_sample_mood(),
                    )
                )
            rot_mock.assert_awaited_once_with(skipped_early=False)

            # Paused or music_enabled=False skips wallpaper_shift.
            rot_mock.reset_mock()
            self.daemon.config.music_enabled = False
            await self.daemon._on_music_event(
                MusicDecision(kind="wallpaper_shift", reason="disabled", mood=_sample_mood())
            )
            rot_mock.assert_not_awaited()

            self.daemon.config.music_enabled = True
            self.daemon.db.set_meta("paused_until", "-1")
            await self.daemon._on_music_event(
                MusicDecision(kind="wallpaper_shift", reason="paused", mood=_sample_mood())
            )
            rot_mock.assert_not_awaited()


class TestCliMusic(unittest.TestCase):
    def test_music_parser_subcommands(self) -> None:
        p = cli.build_parser()
        self.assertEqual(p.parse_args(["music"]).music_cmd, None)
        self.assertEqual(p.parse_args(["music", "status"]).music_cmd, "status")

        save_args = p.parse_args(["music", "save", "Midnight", "Synth", "--linked"])
        self.assertEqual(save_args.music_cmd, "save")
        self.assertEqual(save_args.name, ["Midnight", "Synth"])
        self.assertTrue(save_args.linked)

        self.assertEqual(p.parse_args(["music", "ignore"]).music_cmd, "ignore")
        self.assertEqual(p.parse_args(["music", "unignore", "7"]).id, 7)
        self.assertEqual(p.parse_args(["music", "react", "on"]).state, "on")
        self.assertEqual(p.parse_args(["music", "sensitivity", "reactive"]).level, "reactive")

        seed_args = p.parse_args(
            ["music", "seed", "https://open.spotify.com/playlist/xyz", "Chill", "--linked"]
        )
        self.assertEqual(seed_args.url, "https://open.spotify.com/playlist/xyz")
        self.assertEqual(seed_args.name, ["Chill"])
        self.assertTrue(seed_args.linked)

    def test_print_status_music_line_visibility(self) -> None:
        base_state = {
            "active_theme": {"name": "Discover", "kind": "discover", "slug": "discover", "music": {}},
            "solar": {"phase": "night", "is_dark": True, "mode": "auto", "next_transition_label": "6h"},
            "tint_strength": 0.4,
            "next_rotation_at": 0,
            "music": {"enabled": True, "active": False, "status": "idle"},
        }
        buf_idle = io.StringIO()
        with redirect_stdout(buf_idle):
            cli._print_status(base_state)
        self.assertNotIn("Music:", buf_idle.getvalue())

        active_state = {
            **base_state,
            "active_theme": {"name": "Live Music", "kind": "music", "slug": "music", "music": {}},
            "music": {
                "enabled": True,
                "active": True,
                "status": "listening",
                "player_name": "spotify",
                "track": {"title": "Midnight City", "artist": "M83"},
                "mood": {"label": "nocturnal synth"},
            },
        }
        buf_active = io.StringIO()
        with redirect_stdout(buf_active):
            cli._print_status(active_state)
        self.assertIn("Music:", buf_active.getvalue())
        self.assertIn("Midnight City - M83", buf_active.getvalue())

    def test_main_music_status_calls_daemon(self) -> None:
        fake_music_state = {
            "enabled": True,
            "active": True,
            "status": "listening",
            "player_name": "spotify",
            "track": {"title": "Time", "artist": "Pink Floyd", "album": "DSOTM", "content_kind": "music", "confidence": 0.99},
            "playlist_context": {"type": "album", "name": "Dark Side of the Moon"},
            "mood": {"label": "cosmic rock", "energy": 0.65, "valence": 0.45, "warmth": 0.50, "hue_bias_deg": -10.0},
            "dsp": {"active": True, "rms_energy": 0.4, "brightness": 0.6},
            "spotify_connected": True,
            "spotify_client_id_set": True,
            "ignored_sources": [],
            "sensitivity": "smooth",
        }
        buf = io.StringIO()
        with patch("aura.cli._call_daemon", new=AsyncMock(return_value=fake_music_state)) as call_mock:
            with redirect_stdout(buf):
                rc = cli.main(["music", "status"])
        self.assertEqual(rc, 0)
        call_mock.assert_awaited_once_with("get_music_state")
        out = buf.getvalue()
        self.assertIn("Time - Pink Floyd", out)
        self.assertIn("cosmic rock", out)

    def test_music_status_handles_none_hue(self) -> None:
        fake_music_state = {
            "enabled": True,
            "active": True,
            "status": "listening",
            "player_name": "youtube",
            "track": {"title": "Ambient Study", "artist": "Lofi", "content_kind": "music", "confidence": 0.9},
            "playlist_context": {},
            "mood": {"label": "calm study", "energy": 0.3, "valence": 0.5, "warmth": 0.6, "hue_bias_deg": None},
            "dsp": {"active": False, "rms_energy": None, "brightness": None},
            "spotify_connected": False,
            "spotify_client_id_set": False,
            "ignored_sources": [],
            "sensitivity": "smooth",
        }
        buf = io.StringIO()
        with patch("aura.cli._call_daemon", new=AsyncMock(return_value=fake_music_state)):
            with redirect_stdout(buf):
                rc = cli.main(["music", "status"])
        self.assertEqual(rc, 0)
        self.assertIn("calm study", buf.getvalue())
        self.assertNotIn("hue=", buf.getvalue())


class TestReviewRegressions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        env = {
            "AURA_CONFIG_DIR": str(root / "cfg"),
            "AURA_DATA_DIR": str(root / "data"),
            "AURA_CACHE_DIR": str(root / "cache"),
            "AURA_COLOR_SCHEMES_DIR": str(root / "schemes"),
            "XDG_CONFIG_HOME": str(root / "xdg_cfg"),
            "XDG_DATA_HOME": str(root / "xdg_data"),
            "XDG_CACHE_HOME": str(root / "xdg_cache"),
        }
        self._env_patch = patch.dict(os.environ, env)
        self._sec_patch = patch("aura.daemon.SecretStore", _MemorySecrets)
        self._env_patch.start()
        self._sec_patch.start()
        self.daemon = AuraDaemon(get_paths())
        self.port = await self.daemon.start_http_api("127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.port}"
        self.client = aiohttp.ClientSession()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        for task in list(self.daemon._bg_tasks):
            task.cancel()
        if self.daemon._http_runner is not None:
            await self.daemon._http_runner.cleanup()
        self.daemon.db.close()
        self._sec_patch.stop()
        self._env_patch.stop()
        self.tmp.cleanup()

    async def test_non_music_theme_chat_ignores_music_phrases(self) -> None:
        lakes, _ = self.daemon.db.create_or_activate_theme("alpine lakes")
        self.daemon.music._track = _sample_track()
        self.daemon.music._display = _sample_track()
        self.daemon.music._mood = _sample_mood()

        with patch.object(self.daemon, "_reapply_current_palette", new=AsyncMock()), patch.object(
            self.daemon.llm, "resolve_backend", return_value=("none", "", None)
        ):
            for text in ("warmer", "calm misty lakes", "save as favorite"):
                async with self.client.post(f"{self.base}/api/chat", json={"message": text}) as r:
                    self.assertEqual(r.status, 200)
                    body = await r.json()
                self.assertTrue(body["ok"])
                self.assertNotIn("Nothing is playing", body["message"]["text"])
                self.assertNotIn("shift more slowly", body["message"]["text"])

        refreshed = self.daemon.db.get_theme(lakes["id"])
        assert refreshed is not None
        self.assertEqual(refreshed.get("music") or {}, {})
        self.assertEqual(self.daemon.db.get_active_theme()["id"], lakes["id"])

    async def test_chat_sensitivity_and_album_art_weight_and_react_override(self) -> None:
        self.daemon.db.activate_theme_by_slug_or_id("music")
        with patch.object(self.daemon, "_reapply_current_palette", new=AsyncMock()), patch.object(
            self.daemon.llm, "resolve_backend", return_value=("none", "", None)
        ):
            async with self.client.post(f"{self.base}/api/chat", json={"message": "shift faster"}) as r:
                self.assertEqual(r.status, 200)
        self.assertEqual(self.daemon.config.music_shift_sensitivity, "reactive")

        # album_art_weight <= 0.1 drops hue_bias_deg from mood_bias
        self.daemon.music._mood = _sample_mood()
        custom = self.daemon.db.create_music_saved_theme(
            name="React Test",
            prompt="neon",
            queries={"day": ["neon"], "twilight": ["neon"], "night": ["neon"]},
            taste_profile={},
            music_cfg={
                "react_to_music": True,
                "override_solar": True,
                "mood_overrides": {"override_solar": True, "album_art_weight": 0.05},
            },
            activate=True,
        )
        _, bias = self.daemon._active_music_context(custom)
        assert bias is not None
        self.assertNotIn("hue_bias_deg", bias)

        # handle_music_react(override_solar=False) clears mood_overrides.override_solar too
        with patch.object(self.daemon, "_reapply_current_palette", new=AsyncMock()):
            async with self.client.post(
                f"{self.base}/api/music/react",
                json={"slug": custom["slug"], "override_solar": False},
            ) as r:
                self.assertEqual(r.status, 200)
                body = await r.json()
        self.assertTrue(body["ok"])
        updated = self.daemon.db.get_theme(custom["slug"])
        assert updated is not None
        self.assertTrue(updated["music"]["react_to_music"])
        self.assertFalse(updated["music"]["override_solar"])
        self.assertNotIn("override_solar", updated["music"].get("mood_overrides") or {})

        # Non-object JSON bodies return HTTP 400
        async with self.client.post(f"{self.base}/api/music/react", json=["bad"]) as r:
            self.assertEqual(r.status, 400)
        async with self.client.post(f"{self.base}/api/music/unignore", json=["bad"]) as r:
            self.assertEqual(r.status, 400)

    async def test_solar_override_does_not_loop_rotate(self) -> None:
        self.daemon.db.activate_theme_by_slug_or_id("music")
        self.daemon.music._mood = MoodVector(
            label="bright sunny pop", energy=0.9, valence=0.95, warmth=0.8
        )
        self.daemon.config.music_override_solar = True
        self.daemon.config.solar_mode = "auto"

        base_night = self.daemon.solar.current_state(solar_mode="auto", now=0.0)
        from dataclasses import replace as dc_replace

        forced_night = dc_replace(base_night, phase="night", is_dark=True)
        with patch.object(self.daemon.solar, "current_state", return_value=forced_night):
            eff = self.daemon._effective_solar_state(self.daemon.db.get_active_theme(), now=100.0)
            self.assertFalse(eff.is_dark)
            self.daemon._last_solar_phase = eff.phase
            self.daemon._last_solar_is_dark = eff.is_dark
            # Scheduler tick sees the same effective solar state -> zero dark_changed / phase_changed loop
            eff2 = self.daemon._effective_solar_state(self.daemon.db.get_active_theme(), now=400.0)
            self.assertEqual(eff2.phase, self.daemon._last_solar_phase)
            self.assertEqual(eff2.is_dark, self.daemon._last_solar_is_dark)

    async def test_tint_drift_nonblocking_and_wallpaper_shift_aborts_on_pause(self) -> None:
        self.daemon.db.activate_theme_by_slug_or_id("music")
        music_theme = self.daemon.db.get_active_theme()
        self.daemon.music._track = _sample_track()
        self.daemon.music._display = _sample_track()
        self.daemon.music._mood = _sample_mood()

        img_path = self.daemon.paths.wallpapers_cache_dir / "drift_wp.png"
        img_path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 64), (24, 48, 96)).save(img_path)
        wp = self.daemon.db.upsert_wallpaper(
            source="openverse",
            external_id="ov-drift-1",
            url_full="https://example.com/drift_wp.png",
            local_path=str(img_path),
            width=1920,
            height=1080,
            phash=0x123456789ABCDEF1,
        )
        self.daemon.db.record_show(wp["id"], music_theme["id"], "night")

        with patch.object(self.daemon, "_resolve_previous_palette") as prev_mock, patch.object(
            self.daemon, "_start_theme_drift"
        ) as drift_mock, patch.object(
            self.daemon, "rotate_now", new=AsyncMock(return_value={"ok": True})
        ) as rot_mock, patch(
            "aura.daemon.is_fullscreen_or_inhibited", new=AsyncMock(return_value=False)
        ), patch(
            "aura.daemon.is_low_battery", return_value=False
        ):
            from aura.palette import generate_palette
            from aura.imaging import analyze_image

            prev_pal = generate_palette(analyze_image(img_path), is_dark=False, tint_strength="balanced")
            prev_mock.return_value = prev_pal
            self.daemon.config.solar_mode = "light"
            self.daemon.config.theme_drift_mode = "fast"
            self.daemon.config.theme_drift_seconds = 20

            await self.daemon._on_music_event(
                MusicDecision(kind="tint_drift", reason="mood shift", mood=_sample_mood())
            )
            self.assertFalse(self.daemon._apply_lock.locked())
            drift_mock.assert_called_once()

            async def _pause_during_pool(*_args, **_kwargs) -> None:
                self.daemon.handle_set_paused(10)

            with patch.object(self.daemon, "ensure_pool", new=AsyncMock(side_effect=_pause_during_pool)):
                await self.daemon._on_music_event(
                    MusicDecision(kind="wallpaper_shift", reason="genre shift", mood=_sample_mood())
                )
            rot_mock.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
