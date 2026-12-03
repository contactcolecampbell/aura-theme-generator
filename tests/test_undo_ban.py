"""Tests for undoing "Never show" (thumbs down) within its short Undo window."""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp

from aura.daemon import AuraDaemon
from aura.db import AuraDB
from aura.paths import get_paths

PHASH = 0x1122334455667788


class TestUndoDownvoteDB(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = AuraDB(Path(self.tmp.name) / "state.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_undo_restores_saved_wallpaper_and_lifts_bans(self) -> None:
        theme = self.db.get_active_theme()
        wp = self.db.upsert_wallpaper(
            source="openverse", external_id="ov1", url_full="https://example.com/a.jpg", phash=PHASH
        )
        seq = self.db.record_show(wp["id"], theme["id"], "night", now=100.0)
        self.db.record_upvote(wp["id"], theme["id"], "night", favorite_path="/tmp/fav.jpg", current_seq=seq)
        before = self.db.get_wallpaper(wp["id"])
        assert before is not None

        self.db.record_downvote(wp["id"], theme["id"], "night", reason="too busy")
        self.assertTrue(self.db.is_phash_banned(PHASH))
        self.assertTrue(self.db.is_external_banned("openverse", "ov1"))

        self.assertTrue(
            self.db.undo_downvote(
                wp["id"],
                status=before["status"],
                local_path=before["local_path"],
                favorite_path=before["favorite_path"],
            )
        )
        after = self.db.get_wallpaper(wp["id"])
        assert after is not None
        self.assertEqual(after["status"], "favorite")
        self.assertEqual(after["favorite_path"], "/tmp/fav.jpg")
        self.assertEqual(self.db.count_favorites(), 1)
        self.assertFalse(self.db.is_phash_banned(PHASH))
        self.assertFalse(self.db.is_external_banned("openverse", "ov1"))
        votes = self.db.conn.execute(
            "SELECT vote FROM feedback_events WHERE wallpaper_id = ? ORDER BY id", (wp["id"],)
        ).fetchall()
        self.assertEqual([row[0] for row in votes], [1])  # the upvote stays, the downvote is gone

        # A second undo has nothing to reverse.
        self.assertFalse(self.db.undo_downvote(wp["id"], status="favorite", local_path=None, favorite_path=None))


class TestUndoBanDaemon(unittest.TestCase):
    def test_never_show_parks_files_and_undo_restores_them(self) -> None:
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
                    image = daemon.paths.wallpapers_cache_dir / "openverse_ov2.jpg"
                    image.parent.mkdir(parents=True, exist_ok=True)
                    image.write_bytes(b"fake image")
                    theme = daemon.db.get_active_theme()
                    wp = daemon.db.upsert_wallpaper(
                        source="openverse",
                        external_id="ov2",
                        url_full="https://example.com/b.jpg",
                        phash=PHASH,
                        local_path=str(image),
                    )
                    daemon.db.record_show(wp["id"], theme["id"], "day")

                    with patch.object(
                        daemon, "rotate_now", new=AsyncMock(return_value={"ok": True})
                    ), patch.object(
                        daemon, "apply_wallpaper_by_id", new=AsyncMock(return_value={"ok": True})
                    ) as apply_mock:
                        res = await daemon.handle_vote(-1, "")
                        self.assertEqual(res["banned_id"], wp["id"])
                        self.assertEqual(res["undo_seconds"], 10.0)
                        self.assertFalse(image.exists())
                        parked = list(daemon._pending_delete_dir().iterdir())
                        self.assertEqual(len(parked), 1)
                        self.assertEqual(daemon.db.get_wallpaper(wp["id"])["status"], "banned")

                        res = await daemon.handle_undo_ban(wp["id"])
                        self.assertTrue(res["ok"])
                        self.assertEqual(res["undone"], wp["id"])
                        apply_mock.assert_awaited_once_with(wp["id"])
                        self.assertEqual(image.read_bytes(), b"fake image")
                        self.assertEqual(list(daemon._pending_delete_dir().iterdir()), [])
                        restored = daemon.db.get_wallpaper(wp["id"])
                        self.assertEqual(restored["status"], "shown")
                        self.assertEqual(restored["local_path"], str(image))
                        self.assertFalse(daemon.db.is_phash_banned(PHASH))

                        # Undo only works once, and only inside the window.
                        self.assertFalse((await daemon.handle_undo_ban(wp["id"]))["ok"])
                        daemon.db.record_show(wp["id"], theme["id"], "day")
                        await daemon.handle_vote(-1, "")
                        daemon._pending_ban["expires_at"] = time.time() - 1
                        self.assertFalse((await daemon.handle_undo_ban(wp["id"]))["ok"])
                        self.assertEqual(daemon.db.get_wallpaper(wp["id"])["status"], "banned")

                        # When the window closes the parked file is deleted for good.
                        daemon._finalize_pending_ban()
                        self.assertEqual(list(daemon._pending_delete_dir().iterdir()), [])
                        self.assertFalse(image.exists())

                    for task in list(daemon._bg_tasks):
                        task.cancel()
                    daemon.db.close()

        asyncio.run(_run())

    def test_undo_ban_http_route(self) -> None:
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
                    port = await daemon.start_http_api("127.0.0.1", 0)
                    try:
                        async with aiohttp.ClientSession() as sess:
                            async with sess.post(
                                f"http://127.0.0.1:{port}/api/undo_ban", json={"id": 12345}
                            ) as r:
                                self.assertEqual(r.status, 200)
                                body = await r.json()
                                self.assertFalse(body["ok"])
                                self.assertIn("state", body)
                    finally:
                        if daemon._http_runner is not None:
                            await daemon._http_runner.cleanup()
                        daemon.db.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
