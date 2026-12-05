"""Unit and integration tests for Aura continuous drift, predictive peek, and sync toggles.

All tests run inside temporary directories with AURA_* overrides and mocks; real host files are
never modified.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp
from PIL import Image

from aura.cli import build_parser
from aura.config import AuraConfig
from aura.daemon import AuraDaemon
from aura.imaging import ImageFeatures
from aura.palette import generate_palette
from aura.paths import get_paths
from aura.plasma import apply_color_scheme_transition
from aura.solar import SolarState


def _make_palette(*, hue: float, is_dark: bool = True, strength: str = "balanced"):
    feats = ImageFeatures(
        width=2560,
        height=1600,
        phash=0,
        mean_luma=0.18 if is_dark else 0.72,
        p90_luma=0.40 if is_dark else 0.90,
        saturation=0.45,
        busyness=0.25,
        dominant_hue_deg=hue,
        accent_hue_deg=(hue + 15.0) % 360.0,
        accent_chroma=0.125,
        swatches_hex=["#1a2b3c"],
    )
    return generate_palette(feats, is_dark=is_dark, tint_strength=strength)


class _FakeLoop:
    """Controllable clock for deterministic transition throttling tests."""

    def __init__(self, start_time: float = 1000.0) -> None:
        self.now = start_time

    def time(self) -> float:
        return self.now


class TestConfigDriftNormalization(unittest.TestCase):
    def test_drift_mode_syncs_with_smooth_theme_transition_and_clamps(self) -> None:
        cfg = AuraConfig()
        self.assertEqual(cfg.theme_drift_mode, "fast")
        self.assertTrue(cfg.smooth_theme_transition)

        cfg.apply_patch({"theme_drift_mode": "off"})
        self.assertEqual(cfg.theme_drift_mode, "off")
        self.assertFalse(cfg.smooth_theme_transition)

        cfg.apply_patch({"theme_drift_mode": "continuous"})
        self.assertEqual(cfg.theme_drift_mode, "continuous")
        self.assertTrue(cfg.smooth_theme_transition)

        cfg.apply_patch({"smooth_theme_transition": False})
        self.assertEqual(cfg.theme_drift_mode, "off")
        self.assertFalse(cfg.smooth_theme_transition)

        cfg.apply_patch({"smooth_theme_transition": True})
        self.assertEqual(cfg.theme_drift_mode, "fast")

        cfg.apply_patch(
            {
                "continuous_drift_step_seconds": 3,
                "brave_drift_step_seconds": 999,
                "brave_theme_seed": "bogus",
                "theme_drift_mode": "invalid",
            }
        )
        self.assertEqual(cfg.continuous_drift_step_seconds, 10)
        self.assertEqual(cfg.brave_drift_step_seconds, 180)
        self.assertEqual(cfg.brave_theme_seed, "surface")
        self.assertEqual(cfg.theme_drift_mode, "fast")


class TestContinuousTransition(unittest.TestCase):

    def setUp(self) -> None:
        # Keep the host's real lock screen and DPMS state out of these tests.
        for patcher in (
            patch("aura.plasma.is_display_off", return_value=False),
            patch("aura.plasma.is_session_locked", new=AsyncMock(return_value=False)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
    def test_continuous_steps_and_sync_externals_each_step(self) -> None:
        p1 = _make_palette(hue=220.0, is_dark=True)
        p2 = _make_palette(hue=40.0, is_dark=True)
        calls: list[dict[str, object]] = []

        async def _fake_apply(pal, *, slot="A", sync_externals=True, refresh_brave=True, **kwargs):
            next_slot = "B" if slot == "A" else "A"
            calls.append(
                {
                    "slot": next_slot,
                    "sync_externals": sync_externals,
                    "refresh_brave": refresh_brave,
                    "accent_bg": pal.accent_bg,
                }
            )
            return next_slot

        fake_loop = _FakeLoop(1000.0)

        async def _fake_sleep(sec: float) -> None:
            fake_loop.now += sec

        with (
            patch("aura.plasma.apply_color_scheme", side_effect=_fake_apply),
            patch("aura.plasma.asyncio.sleep", side_effect=_fake_sleep),
            patch("aura.plasma.asyncio.get_running_loop", return_value=fake_loop),
            patch("aura.plasma.is_session_locked", new=AsyncMock(return_value=False)),
        ):
            asyncio.run(
                apply_color_scheme_transition(
                    p1,
                    p2,
                    drift_seconds=200.0,
                    smooth=True,
                    slot="A",
                    sync_externals_each_step=True,
                    min_step_interval_s=20.0,
                    brave_min_interval_s=50.0,
                    sync_brave=True,
                    brave_seed="accent",
                )
            )

        self.assertEqual(len(calls), 10)
        self.assertTrue(all(c["sync_externals"] for c in calls))
        refreshes = [i for i, c in enumerate(calls) if c["refresh_brave"]]
        self.assertLess(len(refreshes), len(calls))
        self.assertIn(0, refreshes)
        self.assertIn(9, refreshes)

    def test_min_delta_skips_small_intermediate_steps(self) -> None:
        p1 = _make_palette(hue=220.0, is_dark=True)
        p2 = _make_palette(hue=40.0, is_dark=True)
        calls: list[tuple[int, ...]] = []

        async def _fake_apply(pal, *, slot="A", **kwargs):
            calls.append(pal.accent_bg)
            return "B" if slot == "A" else "A"

        fake_loop = _FakeLoop(1000.0)

        async def _fake_sleep(sec: float) -> None:
            fake_loop.now += sec

        with (
            patch("aura.plasma.apply_color_scheme", side_effect=_fake_apply),
            patch("aura.plasma.asyncio.sleep", side_effect=_fake_sleep),
            patch("aura.plasma.asyncio.get_running_loop", return_value=fake_loop),
            patch("aura.plasma.is_session_locked", new=AsyncMock(return_value=False)),
        ):
            asyncio.run(
                apply_color_scheme_transition(
                    p1,
                    p2,
                    drift_seconds=200.0,
                    smooth=True,
                    slot="A",
                    sync_externals_each_step=True,
                    min_step_interval_s=20.0,
                    min_delta=25.0,
                )
            )

        self.assertLess(len(calls), 10)
        self.assertEqual(calls[-1], p2.accent_bg)

    def test_long_drift_skips_while_locked(self) -> None:
        p1 = _make_palette(hue=220.0, is_dark=True)
        p2 = _make_palette(hue=40.0, is_dark=True)
        calls: list[bool] = []

        async def _fake_apply(pal, *, slot="A", **kwargs):
            calls.append(True)
            return "B" if slot == "A" else "A"

        fake_loop = _FakeLoop(1000.0)

        async def _fake_sleep(sec: float) -> None:
            fake_loop.now += sec

        # Locked screen skips intermediate steps and only runs the final step
        with (
            patch("aura.plasma.apply_color_scheme", side_effect=_fake_apply),
            patch("aura.plasma.asyncio.sleep", side_effect=_fake_sleep),
            patch("aura.plasma.asyncio.get_running_loop", return_value=fake_loop),
            patch("aura.plasma.is_session_locked", new=AsyncMock(return_value=True)),
        ):
            asyncio.run(
                apply_color_scheme_transition(
                    p1,
                    p2,
                    drift_seconds=200.0,
                    smooth=True,
                    min_step_interval_s=20.0,
                )
            )
        self.assertEqual(len(calls), 1)


class TestSlowDriftPolicy(unittest.TestCase):
    """Colours only move quickly when the user asked for a change."""

    def _drift_calls(self, *, gentle: bool, on_ac: bool, mode: str = "continuous"):
        """Rotate blue -> amber and return the kwargs of the first colour transition."""

        async def _run() -> dict[str, object]:
            with tempfile.TemporaryDirectory() as tmp:
                env = TestDaemonPredictiveAndHttp()._env_for_tmp(tmp)
                with patch.dict(os.environ, env):
                    daemon = AuraDaemon(get_paths())
                    daemon.secrets._allow_keyring = False
                    try:
                        daemon.config.apply_patch({"theme_drift_mode": mode})
                        wp_file = Path(tmp) / "amber.jpg"
                        Image.new("RGB", (2560, 1600), (70, 42, 16)).save(wp_file)
                        wp = daemon.db.upsert_wallpaper(
                            source="local",
                            external_id="amber",
                            url_full=f"file://{wp_file}",
                            title="Amber",
                            width=2560,
                            height=1600,
                            local_path=str(wp_file),
                            mean_luma=0.16,
                            saturation=0.45,
                            busyness=0.2,
                            dominant_hue=35.0,
                            palette={"p90_luma": 0.25, "dominant_hue_deg": 35.0, "accent_hue_deg": 35.0, "accent_chroma": 0.12},
                        )
                        daemon._last_applied_palette = _make_palette(hue=220.0)
                        solar = SolarState(
                            phase="night",
                            is_dark=True,
                            target_luma_range=(0.01, 0.30),
                            next_transition_at=None,
                            next_transition_label="",
                            source="test",
                        )
                        transition = AsyncMock(return_value="B")
                        with (
                            patch("aura.daemon.apply_wallpaper", new=AsyncMock(return_value="io.aura.fade")),
                            patch("aura.daemon.snapshot_original_desktop_if_needed", new=AsyncMock()),
                            patch("aura.daemon.apply_color_scheme_transition", new=transition),
                            patch("aura.daemon.run_user_hooks"),
                            patch("aura.daemon.is_on_ac_power", return_value=on_ac),
                            patch.object(daemon, "_continuous_drift_to_next", new=AsyncMock()),
                        ):
                            await daemon._apply_selected_wallpaper(
                                wp,
                                daemon.db.get_active_theme(),
                                solar,
                                reason="test",
                                was_replay=False,
                                skipped_early=False,
                                now=1000.0,
                                gentle=gentle,
                            )
                            assert daemon._theme_transition_task is not None
                            await daemon._theme_transition_task
                        return dict(transition.await_args_list[0].kwargs)
                    finally:
                        daemon.db.close()

        return asyncio.run(_run())

    def test_automatic_switch_eases_in_over_minutes(self) -> None:
        kwargs = self._drift_calls(gentle=True, on_ac=True)
        self.assertEqual(kwargs["drift_seconds"], 300.0)
        self.assertEqual(kwargs["min_step_interval_s"], 20.0)

    def test_battery_keeps_the_slow_drift_with_fewer_steps(self) -> None:
        kwargs = self._drift_calls(gentle=True, on_ac=False)
        self.assertEqual(kwargs["drift_seconds"], 300.0)
        self.assertEqual(kwargs["min_step_interval_s"], 30.0)

    def test_requested_switch_stays_quick(self) -> None:
        kwargs = self._drift_calls(gentle=False, on_ac=False)
        self.assertEqual(kwargs["drift_seconds"], 20.0)
        self.assertNotIn("min_step_interval_s", kwargs)

    def test_fast_mode_is_unchanged(self) -> None:
        kwargs = self._drift_calls(gentle=True, on_ac=True, mode="fast")
        self.assertEqual(kwargs["drift_seconds"], 20.0)


class TestDaemonPredictiveAndHttp(unittest.TestCase):
    def _env_for_tmp(self, tmp: str) -> dict[str, str]:
        root = Path(tmp)
        return {
            "AURA_CONFIG_DIR": str(root / "cfg"),
            "AURA_DATA_DIR": str(root / "data"),
            "AURA_CACHE_DIR": str(root / "cache"),
            "AURA_COLOR_SCHEMES_DIR": str(root / "schemes"),
            "AURA_GTK4_DIR": str(root / "gtk4"),
            "AURA_KONSOLE_DIR": str(root / "konsole"),
            "AURA_BRAVE_POLICY_FILE": str(root / "brave" / "aura-theme.json"),
            "AURA_T3_THEMES_DIR": str(root / "t3" / "themes"),
            "AURA_OBSIDIAN_VAULT_DIR": str(root / "vault"),
        }

    def test_predictive_peek_consume_and_invalidation(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                env = self._env_for_tmp(tmp)
                pic_dir = Path(tmp) / "pics"
                pic_dir.mkdir(parents=True, exist_ok=True)
                wp1_file = pic_dir / "wp_blue.jpg"
                wp2_file = pic_dir / "wp_amber.jpg"
                Image.new("RGB", (2560, 1600), (15, 35, 70)).save(wp1_file)
                Image.new("RGB", (2560, 1600), (70, 42, 16)).save(wp2_file)

                with patch.dict(os.environ, env):
                    daemon = AuraDaemon(get_paths())
                    daemon.secrets._allow_keyring = False
                    try:
                        theme = daemon.db.get_active_theme()
                        solar_night = SolarState(
                            phase="night",
                            is_dark=True,
                            target_luma_range=(0.01, 0.30),
                            next_transition_at=None,
                            next_transition_label="Sunrise 07:00",
                            source="test",
                        )
                        wp1 = daemon.db.upsert_wallpaper(
                            source="local",
                            external_id="blue-1",
                            url_full=f"file://{wp1_file}",
                            title="Blue Night",
                            width=2560,
                            height=1600,
                            local_path=str(wp1_file),
                            mean_luma=0.14,
                            saturation=0.45,
                            busyness=0.2,
                            dominant_hue=220.0,
                            palette={"p90_luma": 0.25, "dominant_hue_deg": 220.0, "accent_hue_deg": 215.0, "accent_chroma": 0.12},
                        )
                        wp2 = daemon.db.upsert_wallpaper(
                            source="local",
                            external_id="amber-2",
                            url_full=f"file://{wp2_file}",
                            title="Amber Night",
                            width=2560,
                            height=1600,
                            local_path=str(wp2_file),
                            mean_luma=0.16,
                            saturation=0.45,
                            busyness=0.2,
                            dominant_hue=35.0,
                            palette={"p90_luma": 0.25, "dominant_hue_deg": 35.0, "accent_hue_deg": 35.0, "accent_chroma": 0.12},
                        )
                        daemon.db.link_wallpaper_theme(wp1["id"], theme["id"], "night", 2.0)
                        daemon.db.link_wallpaper_theme(wp2["id"], theme["id"], "night", 2.5)
                        daemon.db.record_show(wp1["id"], theme["id"], "night")

                        pal = await daemon._peek_and_prepare_next_palette(
                            theme, solar_night, 1000.0, wp1["id"]
                        )
                        self.assertIsNotNone(pal)
                        self.assertIsNotNone(daemon._queued_next_decision)
                        assert daemon._queued_next_decision is not None
                        self.assertEqual(daemon._queued_next_decision.wallpaper["id"], wp2["id"])

                        # Context mismatch drops cached pick
                        wrong_solar = SolarState(
                            phase="day",
                            is_dark=False,
                            target_luma_range=(0.3, 0.9),
                            next_transition_at=None,
                            next_transition_label="",
                            source="test",
                        )
                        self.assertIsNone(daemon._consume_queued_next(theme, wrong_solar))
                        self.assertIsNone(daemon._queued_next_decision)

                        # Re-peek and verify valid consume returns wp2 and clears cache
                        await daemon._peek_and_prepare_next_palette(theme, solar_night, 1000.0, wp1["id"])
                        consumed = daemon._consume_queued_next(theme, solar_night)
                        self.assertIsNotNone(consumed)
                        assert consumed is not None
                        self.assertEqual(consumed.wallpaper["id"], wp2["id"])
                        self.assertIsNone(daemon._queued_next_decision)

                        # Banning invalidates peeked wallpaper
                        await daemon._peek_and_prepare_next_palette(theme, solar_night, 1000.0, wp1["id"])
                        daemon.db.record_downvote(wp2["id"], theme["id"], "night", reason="test")
                        self.assertIsNone(daemon._consume_queued_next(theme, solar_night))
                    finally:
                        daemon.db.close()

        asyncio.run(_run())

    def test_http_drift_state_and_toggle_off_reverts(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                env = self._env_for_tmp(tmp)
                root = Path(tmp)
                # Pre-populate temp targets so toggle-OFF clean reverts can be verified
                brave_policy = Path(env["AURA_BRAVE_POLICY_FILE"])
                brave_policy.parent.mkdir(parents=True, exist_ok=True)
                brave_policy.write_text(json.dumps({"BrowserThemeColor": "#112233"}), encoding="utf-8")

                t3_dir = Path(env["AURA_T3_THEMES_DIR"])
                t3_dir.mkdir(parents=True, exist_ok=True)
                (t3_dir / "aura.json").write_text('{"name":"Aura"}', encoding="utf-8")
                (t3_dir / "omarchy.json").write_text('{"name":"Omarchy"}', encoding="utf-8")

                vault = Path(env["AURA_OBSIDIAN_VAULT_DIR"])
                (vault / ".obsidian" / "snippets").mkdir(parents=True, exist_ok=True)
                (vault / ".obsidian" / "snippets" / "aura.css").write_text("body{}", encoding="utf-8")
                (vault / ".obsidian" / "appearance.json").write_text(
                    json.dumps({"showRibbon": True, "enabledCssSnippets": ["custom", "aura"]}),
                    encoding="utf-8",
                )

                gtk4_dir = Path(env["AURA_GTK4_DIR"])
                gtk4_dir.mkdir(parents=True, exist_ok=True)
                (gtk4_dir / "aura-accent.css").write_text("/* aura */", encoding="utf-8")
                (gtk4_dir / "gtk.css").write_text('@import url("aura-accent.css");\n', encoding="utf-8")

                with patch.dict(os.environ, env):
                    paths = get_paths()
                    daemon = AuraDaemon(paths)
                    daemon.secrets._allow_keyring = False
                    paths.alacritty_theme_file.parent.mkdir(parents=True, exist_ok=True)
                    paths.alacritty_theme_file.write_text('background = "#111111"\n', encoding="utf-8")
                    daemon.config.apply_patch(
                        {
                            "sync_brave": True,
                            "sync_t3": True,
                            "sync_obsidian": True,
                            "sync_alacritty": True,
                            "sync_gtk4_accent": True,
                            "obsidian_vault_path": str(vault),
                        }
                    )

                    with (
                        patch.object(daemon, "_reapply_current_palette", new=AsyncMock()),
                        patch("aura.daemon.refresh_brave_policy", new=AsyncMock(return_value=True)),
                    ):
                        port = await daemon.start_http_api("127.0.0.1", 0)
                        try:
                            async with aiohttp.ClientSession() as sess:
                                async with sess.get(f"http://127.0.0.1:{port}/api/state") as r:
                                    self.assertEqual(r.status, 200)
                                    st = await r.json()
                                    for key in (
                                        "theme_drift_mode",
                                        "sync_brave",
                                        "brave_theme_seed",
                                        "sync_t3",
                                        "sync_obsidian",
                                        "brave_policy",
                                    ):
                                        self.assertIn(key, st)
                                    self.assertTrue(st["brave_policy"]["writable"])

                                async with sess.post(
                                    f"http://127.0.0.1:{port}/api/drift",
                                    json={"mode": "continuous"},
                                ) as r:
                                    self.assertEqual(r.status, 200)
                                    res = await r.json()
                                    self.assertTrue(res["ok"])
                                    self.assertEqual(res["state"]["theme_drift_mode"], "continuous")
                                    self.assertTrue(res["state"]["smooth_theme_transition"])

                                async with sess.post(
                                    f"http://127.0.0.1:{port}/api/drift",
                                    json={"mode": "off"},
                                ) as r:
                                    res = await r.json()
                                    self.assertTrue(res["ok"])
                                    self.assertEqual(res["state"]["theme_drift_mode"], "off")
                                    self.assertFalse(res["state"]["smooth_theme_transition"])

                                async with sess.post(
                                    f"http://127.0.0.1:{port}/api/drift",
                                    json={"mode": "nonsense"},
                                ) as r:
                                    res = await r.json()
                                    self.assertFalse(res["ok"])

                                # Turn all syncs off via /api/config and verify clean reverts
                                async with sess.post(
                                    f"http://127.0.0.1:{port}/api/config",
                                    json={
                                        "sync_brave": False,
                                        "sync_t3": False,
                                        "sync_obsidian": False,
                                        "sync_alacritty": False,
                                        "sync_gtk4_accent": False,
                                    },
                                ) as r:
                                    self.assertEqual(r.status, 200)
                                    cfg_res = await r.json()
                                    self.assertTrue(cfg_res["ok"])

                            self.assertTrue(brave_policy.exists())
                            self.assertEqual(json.loads(brave_policy.read_text(encoding="utf-8")), {})
                            self.assertFalse((t3_dir / "aura.json").exists())
                            self.assertTrue((t3_dir / "omarchy.json").exists())
                            self.assertFalse((vault / ".obsidian" / "snippets" / "aura.css").exists())
                            obs_app = json.loads(
                                (vault / ".obsidian" / "appearance.json").read_text(encoding="utf-8")
                            )
                            self.assertTrue(obs_app["showRibbon"])
                            self.assertEqual(obs_app["enabledCssSnippets"], ["custom"])
                            self.assertIn("disabled", paths.alacritty_theme_file.read_text(encoding="utf-8"))
                            self.assertFalse((gtk4_dir / "aura-accent.css").exists())
                        finally:
                            await daemon.stop()

        asyncio.run(_run())


class TestCliParser(unittest.TestCase):
    def test_drift_and_sync_subcommands(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["drift", "continuous"])
        self.assertEqual(args.cmd, "drift")
        self.assertEqual(args.mode, "continuous")

        sync_args = parser.parse_args(["sync", "brave", "on", "--seed", "accent"])
        self.assertEqual(sync_args.cmd, "sync")
        self.assertEqual(sync_args.target, "brave")
        self.assertEqual(sync_args.state, "on")
        self.assertEqual(sync_args.seed, "accent")

        t3_args = parser.parse_args(["sync", "t3", "off"])
        self.assertEqual(t3_args.target, "t3")
        self.assertEqual(t3_args.state, "off")


if __name__ == "__main__":
    unittest.main()
