"""The local API answers programs on this computer and refuses web pages."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

from aura.daemon import AuraDaemon, _host_name
from aura.paths import get_paths

# What a browser sends when a page on another site talks to the API.
EVIL = "https://evil.example"
FROM_A_PAGE = {"Origin": EVIL, "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "no-cors"}


class HostNames(unittest.TestCase):
    def test_name_part_of_a_host_header(self) -> None:
        self.assertEqual(_host_name("127.0.0.1:49731"), "127.0.0.1")
        self.assertEqual(_host_name("LocalHost"), "localhost")
        self.assertEqual(_host_name("[::1]:49731"), "[::1]")
        self.assertEqual(_host_name("evil.example:49731"), "evil.example")
        self.assertEqual(_host_name(""), "")


class WebPagesAreRefused(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {
            "AURA_CONFIG_DIR": str(Path(tmp.name) / "cfg"),
            "AURA_DATA_DIR": str(Path(tmp.name) / "data"),
            "AURA_CACHE_DIR": str(Path(tmp.name) / "cache"),
            "AURA_COLOR_SCHEMES_DIR": str(Path(tmp.name) / "schemes"),
        }
        for patcher in (
            patch.dict(os.environ, env),
            patch("aura.plasma.is_display_off", return_value=False),
            patch("aura.plasma.is_session_locked", new=AsyncMock(return_value=False)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.daemon = AuraDaemon(get_paths())
        self.daemon.secrets._allow_keyring = False
        self.daemon.secrets._cache.clear()
        self.addCleanup(self.daemon.db.close)
        for name in ("_reapply_current_palette",):
            patcher = patch.object(self.daemon, name, new=AsyncMock())
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(TestServer(self.daemon.build_http_app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.own = f"http://127.0.0.1:{self.client.port}"

    async def test_programs_get_through(self) -> None:
        # the widget, the command line, curl: no browser headers at all
        self.assertEqual((await self.client.get("/api/state")).status, 200)
        resp = await self.client.post("/api/config", json={"interval_minutes": 20})
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.daemon.config.interval_minutes, 20)
        async with self.client.ws_connect("/ws") as ws:
            self.assertIn("active_theme", await ws.receive_json())

    async def test_a_page_cannot_change_settings_or_keys(self) -> None:
        before = self.daemon.config.interval_minutes
        # the form a page can send without the browser asking the server first
        resp = await self.client.post(
            "/api/config", data='{"interval_minutes": 1}',
            headers={**FROM_A_PAGE, "Content-Type": "text/plain"},
        )
        self.assertEqual(resp.status, 403)
        self.assertIn("not web pages", (await resp.json())["error"])
        self.assertEqual(self.daemon.config.interval_minutes, before)
        with patch.object(self.daemon.secrets, "set_key") as set_key:
            resp = await self.client.post(
                "/api/key", data='{"provider": "gemini", "key": "stolen"}',
                headers={**FROM_A_PAGE, "Content-Type": "text/plain"},
            )
            self.assertEqual(resp.status, 403)
            set_key.assert_not_called()

    async def test_each_browser_sign_is_enough_on_its_own(self) -> None:
        cases = {
            "origin only (older browsers)": {"Origin": EVIL},
            "sandboxed page": {"Origin": "null"},
            "another site, by Sec-Fetch-Site": {"Sec-Fetch-Site": "cross-site"},
            "another port on this computer": {"Origin": "http://localhost:3000", "Sec-Fetch-Site": "same-site"},
            "a domain pointed at 127.0.0.1": {"Host": "evil.example:49731"},
            "a missing host": {"Host": ""},
        }
        for name, headers in cases.items():
            with self.subTest(name):
                self.assertEqual((await self.client.post("/api/next", headers=headers)).status, 403)
                self.assertEqual((await self.client.get("/api/state", headers=headers)).status, 403)

    async def test_a_page_cannot_listen_on_the_websocket(self) -> None:
        with self.assertRaises(aiohttp.WSServerHandshakeError) as caught:
            async with self.client.ws_connect("/ws", headers={"Origin": EVIL}):
                pass
        self.assertEqual(caught.exception.status, 403)

    async def test_looking_at_it_in_a_browser_and_other_loopback_names_still_work(self) -> None:
        typed_in = {"Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "navigate"}
        self.assertEqual((await self.client.get("/api/state", headers=typed_in)).status, 200)
        for host in (f"localhost:{self.client.port}", f"[::1]:{self.client.port}"):
            self.assertEqual((await self.client.get("/api/state", headers={"Host": host})).status, 200)
        same = {"Origin": self.own, "Sec-Fetch-Site": "same-origin"}
        self.assertEqual((await self.client.get("/api/state", headers=same)).status, 200)

    async def test_spotify_sign_in_may_land_from_spotifys_site(self) -> None:
        landing = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"}
        resp = await self.client.get("/api/music/spotify/callback?error=access_denied", headers=landing)
        self.assertEqual(resp.status, 400)  # reached the handler, which reports Spotify's error
        self.assertIn("Spotify sign-in failed", await resp.text())
        # only as a page landing: nothing can be posted there, and the Host rule still holds
        self.assertEqual((await self.client.post("/api/music/spotify/callback", headers=landing)).status, 403)
        rebound = {**landing, "Host": "evil.example"}
        self.assertEqual((await self.client.get("/api/music/spotify/callback", headers=rebound)).status, 403)

    async def test_refusals_are_logged_once_per_kind(self) -> None:
        from aura import daemon as daemon_module

        daemon_module._REFUSALS_LOGGED.clear()
        with self.assertLogs("aurad", level="WARNING") as logged:
            for _ in range(3):
                await self.client.post("/api/next", headers={"Origin": EVIL})
        self.assertEqual(len([line for line in logged.output if "Refused" in line]), 1)
        self.assertIn(EVIL, logged.output[0])


if __name__ == "__main__":
    unittest.main()
