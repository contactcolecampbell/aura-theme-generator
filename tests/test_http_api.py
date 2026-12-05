"""Unit tests for AuraDaemon loopback HTTP + WebSocket UI API."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp

from aura.daemon import AuraDaemon
from aura.paths import get_paths


class TestDaemonHttpApi(unittest.TestCase):

    def setUp(self) -> None:
        # Keep the host's real lock screen and DPMS state out of these tests.
        for patcher in (
            patch("aura.plasma.is_display_off", return_value=False),
            patch("aura.plasma.is_session_locked", new=AsyncMock(return_value=False)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
    def test_loopback_http_endpoints_and_websocket(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                env_patch = {
                    "AURA_CONFIG_DIR": str(Path(tmp) / "cfg"),
                    "AURA_DATA_DIR": str(Path(tmp) / "data"),
                    "AURA_CACHE_DIR": str(Path(tmp) / "cache"),
                    "AURA_COLOR_SCHEMES_DIR": str(Path(tmp) / "schemes"),
                }
                with patch.dict(os.environ, env_patch):
                    paths = get_paths()
                    daemon = AuraDaemon(paths)
                    daemon.secrets._allow_keyring = False
                    daemon.secrets._cache.clear()
                    # Avoid modifying live KDE desktop during unit test
                    with patch.object(
                        daemon, "_reapply_current_palette", new=AsyncMock()
                    ), patch.object(
                        daemon, "rotate_now", new=AsyncMock(return_value={"ok": True})
                    ):
                        port = await daemon.start_http_api("127.0.0.1", 0)
                        try:
                            async with aiohttp.ClientSession() as sess:
                                async with sess.get(f"http://127.0.0.1:{port}/api/state") as r:
                                    self.assertEqual(r.status, 200)
                                    st = await r.json()
                                    self.assertEqual(st["active_theme"]["slug"], "mountains")

                                async with sess.get(f"http://127.0.0.1:{port}/api/config") as r:
                                    self.assertEqual(r.status, 200)
                                    cfg = await r.json()
                                    self.assertIn("api_port", cfg)
                                    self.assertEqual(cfg["interval_minutes"], 15)

                                async with sess.post(
                                    f"http://127.0.0.1:{port}/api/config",
                                    json={"interval_minutes": 40},
                                ) as r:
                                    self.assertEqual(r.status, 200)
                                    cfg_40 = await r.json()
                                    self.assertEqual(cfg_40["config"]["interval_minutes"], 40)
                                    self.assertGreater(
                                        cfg_40["state"]["next_rotation_at"],
                                        daemon._next_rotation_at - 5.0,
                                    )

                                async with sess.post(
                                    f"http://127.0.0.1:{port}/api/config",
                                    json={"interval_minutes": 15},
                                ) as r:
                                    self.assertEqual(r.status, 200)
                                    cfg_15 = await r.json()
                                    self.assertEqual(cfg_15["config"]["interval_minutes"], 15)
                                    self.assertEqual(cfg_15["state"]["interval_minutes"], 15)
                                    self.assertLessEqual(
                                        cfg_15["state"]["next_rotation_at"] - __import__("time").time(),
                                        15 * 60.0 + 5.0,
                                    )

                                async with sess.get(f"http://127.0.0.1:{port}/api/providers") as r:
                                    self.assertEqual(r.status, 200)
                                    provs = await r.json()
                                    self.assertTrue(len(provs["providers"]) >= 5)

                                async with sess.post(
                                    f"http://127.0.0.1:{port}/api/tint",
                                    json={"strength": "balanced"},
                                ) as r:
                                    self.assertEqual(r.status, 200)
                                    res = await r.json()
                                    self.assertTrue(res["ok"])
                                    self.assertEqual(res["state"]["tint_strength"], "balanced")

                                async with sess.post(
                                    f"http://127.0.0.1:{port}/api/steer",
                                    json={"instruction": "more snow peaks, no vintage drawings"},
                                ) as r:
                                    self.assertEqual(r.status, 200)
                                    steer_res = await r.json()
                                    self.assertEqual(steer_res["steered"], "more snow peaks, no vintage drawings")

                                async with sess.get(f"http://127.0.0.1:{port}/api/state") as r:
                                    st2 = await r.json()
                                    self.assertEqual(st2["active_theme"]["slug"], "mountains")
                                    self.assertEqual(
                                        st2["active_theme"]["steering_notes"],
                                        ["more snow peaks, no vintage drawings"],
                                    )

                                async with sess.post(
                                    f"http://127.0.0.1:{port}/api/clear_steer",
                                    json={"note": ""},
                                ) as r:
                                    self.assertEqual(r.status, 200)
                                    clr_res = await r.json()
                                    self.assertTrue(clr_res["ok"])
                                    self.assertEqual(clr_res["state"]["active_theme"]["steering_notes"], [])

                                async with sess.ws_connect(f"http://127.0.0.1:{port}/ws") as ws:
                                    msg = await ws.receive_json(timeout=2.0)
                                    self.assertEqual(msg["tint_strength"], "balanced")

                                # LLM status endpoint
                                async with sess.get(f"http://127.0.0.1:{port}/api/llm_status") as r:
                                    self.assertEqual(r.status, 200)
                                    llm_st = await r.json()
                                    self.assertIn("configured_provider", llm_st)
                                    self.assertIn("llm_keys", llm_st)

                                # Local wallpaper fixture for chat picks, thumb serving, and apply_wallpaper
                                from PIL import Image

                                pic_dir = Path(tmp) / "pics"
                                pic_dir.mkdir(parents=True, exist_ok=True)
                                Image.new("RGB", (2560, 1600), (20, 35, 65)).save(
                                    pic_dir / "mountains_night.jpg"
                                )
                                Image.new("RGB", (2560, 1600), (75, 115, 150)).save(
                                    pic_dir / "mountains_twilight.jpg"
                                )
                                Image.new("RGB", (2560, 1600), (150, 185, 220)).save(
                                    pic_dir / "mountains_alpine.jpg"
                                )
                                daemon.config.local_wallpaper_dirs = [str(pic_dir)]
                                daemon.config.enabled_providers = ["local"]
                                daemon.config.ollama_enabled = False
                                daemon.providers.refresh_config(daemon.config)
                                daemon.session = sess

                                async with sess.post(
                                    f"http://127.0.0.1:{port}/api/chat",
                                    json={"message": "Show me 4 fresh mountain picks"},
                                ) as r:
                                    self.assertEqual(r.status, 200)
                                    chat_res = await r.json()
                                    self.assertTrue(chat_res["ok"])
                                    self.assertGreaterEqual(len(chat_res["picks"]), 1)
                                    pick_id = chat_res["picks"][0]["id"]

                                async with sess.get(f"http://127.0.0.1:{port}/api/chat?limit=10") as r:
                                    self.assertEqual(r.status, 200)
                                    chat_hist = await r.json()
                                    self.assertEqual(len(chat_hist["messages"]), 2)

                                async with sess.get(f"http://127.0.0.1:{port}/api/thumb/{pick_id}") as r:
                                    self.assertEqual(r.status, 200)
                                    data = await r.read()
                                    self.assertGreater(len(data), 100)

                                with patch(
                                    "aura.daemon.apply_wallpaper",
                                    new=AsyncMock(return_value="io.aura.fade"),
                                ), patch(
                                    "aura.daemon.snapshot_original_desktop_if_needed",
                                    new=AsyncMock(),
                                ), patch.object(
                                    daemon, "_apply_palette_object", new=AsyncMock()
                                ):
                                    async with sess.post(
                                        f"http://127.0.0.1:{port}/api/apply_wallpaper",
                                        json={"id": pick_id},
                                    ) as r:
                                        self.assertEqual(r.status, 200)
                                        app_res = await r.json()
                                        self.assertTrue(app_res["ok"])
                                        self.assertEqual(app_res["state"]["current_wallpaper"]["id"], pick_id)

                                async with sess.post(
                                    f"http://127.0.0.1:{port}/api/vote",
                                    json={"vote": 1, "reason": "nice ridge"},
                                ) as r:
                                    self.assertEqual(r.status, 200)
                                    vote_res = await r.json()
                                    self.assertTrue(vote_res["ok"])
                                    self.assertEqual(vote_res["state"]["favorites_count"], 1)

                                async with sess.get(f"http://127.0.0.1:{port}/api/favorites") as r:
                                    self.assertEqual(r.status, 200)
                                    favs_res = await r.json()
                                    self.assertTrue(favs_res["ok"])
                                    self.assertEqual(favs_res["count"], 1)
                                    self.assertEqual(favs_res["favorites"][0]["id"], pick_id)
                                    self.assertTrue(Path(favs_res["favorites"][0]["path"]).exists())
                                    self.assertIn("Mountains", [t["name"] for t in favs_res["favorites"][0]["themes"]])

                                saved_fav_file = Path(favs_res["favorites"][0]["path"])
                                async with sess.post(
                                    f"http://127.0.0.1:{port}/api/unfavorite",
                                    json={"id": pick_id},
                                ) as r:
                                    self.assertEqual(r.status, 200)
                                    unfav_res = await r.json()
                                    self.assertTrue(unfav_res["ok"])
                                    self.assertEqual(unfav_res["favorites"], [])
                                    self.assertEqual(unfav_res["state"]["favorites_count"], 0)
                                    self.assertFalse(saved_fav_file.exists())
                                    wp_after = daemon.db.get_wallpaper(pick_id)
                                    assert wp_after is not None
                                    self.assertEqual(wp_after["status"], "shown")

                                async with sess.post(f"http://127.0.0.1:{port}/api/chat/clear") as r:
                                    self.assertEqual(r.status, 200)
                                    clr_chat = await r.json()
                                    self.assertTrue(clr_chat["ok"])
                                    self.assertEqual(clr_chat["messages"], [])
                        finally:
                            for ws in list(daemon._ws_clients):
                                await ws.close()
                            if daemon._http_runner is not None:
                                await daemon._http_runner.cleanup()
                            daemon.db.close()

        asyncio.run(_run())

    def test_solar_transition_triggers_immediate_rotation_before_hour(self) -> None:
        from aura.solar import SolarState

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                env_patch = {
                    "AURA_CONFIG_DIR": str(Path(tmp) / "cfg"),
                    "AURA_DATA_DIR": str(Path(tmp) / "data"),
                    "AURA_CACHE_DIR": str(Path(tmp) / "cache"),
                    "AURA_COLOR_SCHEMES_DIR": str(Path(tmp) / "schemes"),
                }
                with patch.dict(os.environ, env_patch):
                    daemon = AuraDaemon(get_paths())
                    daemon.secrets._allow_keyring = False
                    daemon._last_solar_is_dark = False
                    # Next hourly rotation is 50 minutes away, yet sunset just flipped is_dark -> True
                    daemon._next_rotation_at = 9_999_999_999.0

                    night_state = SolarState(
                        phase="night",
                        is_dark=True,
                        target_luma_range=(0.008, 0.14),
                        next_transition_at=None,
                        next_transition_label="Sunrise 07:30",
                        source="test",
                    )

                    async def _fake_rotate(*, skipped_early: bool = False, gentle: bool = False):
                        daemon._stop_event.set()
                        daemon._wake_event.set()
                        return {"ok": False}

                    try:
                        with patch.object(
                            daemon.solar, "current_state", return_value=night_state
                        ), patch.object(
                            daemon, "rotate_now", side_effect=_fake_rotate
                        ) as mock_rotate, patch.object(
                            daemon, "_reapply_current_palette", new=AsyncMock()
                        ) as mock_reapply:
                            await asyncio.wait_for(daemon._scheduler_loop(), timeout=2.0)
                            mock_rotate.assert_awaited_once_with(skipped_early=False, gentle=True)
                            mock_reapply.assert_awaited_once()
                    finally:
                        for t in list(daemon._bg_tasks):
                            t.cancel()
                        if daemon._bg_tasks:
                            await asyncio.gather(*daemon._bg_tasks, return_exceptions=True)
                        daemon.db.close()

        asyncio.run(_run())

    def test_phase_entry_dusk_rotates_before_is_dark_flips(self) -> None:
        from aura.solar import SolarState

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                env_patch = {
                    "AURA_CONFIG_DIR": str(Path(tmp) / "cfg"),
                    "AURA_DATA_DIR": str(Path(tmp) / "data"),
                    "AURA_CACHE_DIR": str(Path(tmp) / "cache"),
                    "AURA_COLOR_SCHEMES_DIR": str(Path(tmp) / "schemes"),
                }
                with patch.dict(os.environ, env_patch):
                    daemon = AuraDaemon(get_paths())
                    daemon.secrets._allow_keyring = False
                    daemon._last_solar_phase = "day"
                    daemon._last_solar_is_dark = False
                    daemon._next_rotation_at = 9_999_999_999.0

                    # Entering light half of dusk (sunset starting): phase changed even though is_dark is still False
                    dusk_state = SolarState(
                        phase="dusk",
                        is_dark=False,
                        target_luma_range=(0.03, 0.28),
                        next_transition_at=None,
                        next_transition_label="Dark 16:50",
                        source="test",
                    )

                    async def _fake_rotate(*, skipped_early: bool = False, gentle: bool = False):
                        daemon._stop_event.set()
                        daemon._wake_event.set()
                        return {"ok": True}

                    try:
                        with patch.object(
                            daemon.solar, "current_state", return_value=dusk_state
                        ), patch.object(
                            daemon, "rotate_now", side_effect=_fake_rotate
                        ) as mock_rotate, patch.object(
                            daemon, "_reapply_current_palette", new=AsyncMock()
                        ):
                            await asyncio.wait_for(daemon._scheduler_loop(), timeout=2.0)
                            mock_rotate.assert_awaited_once_with(skipped_early=False, gentle=True)
                    finally:
                        for t in list(daemon._bg_tasks):
                            t.cancel()
                        if daemon._bg_tasks:
                            await asyncio.gather(*daemon._bg_tasks, return_exceptions=True)
                        daemon.db.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
