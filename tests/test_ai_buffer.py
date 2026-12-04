"""At least 4 AI wallpapers stay ready for the active theme's current light (Cole, 2026-12-04:
"in case they get flipped through rapidly"), drawn apart from photo fetching, which carries on."""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
import unittest
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from aura.ai_image import GenerationResult
from aura.config import AuraConfig
from aura.daemon import AuraDaemon
from aura.paths import get_paths
from tests.test_overnight import _env, _FakeGenerator, _scene


class TestAiBuffer(unittest.TestCase):
    def _daemon(self) -> AuraDaemon:
        daemon = AuraDaemon(get_paths())
        daemon.session = MagicMock()
        daemon.display_w, daemon.display_h = 2560, 1600
        daemon.config.ai_wallpapers_enabled = True
        daemon.config.local_ai_enabled = False
        return daemon

    def _run(self, daemon: AuraDaemon, gen: _FakeGenerator, coro_fn: Any) -> Any:
        with patch("aura.daemon.generate_ai_wallpaper_detailed", new=gen), \
                patch("aura.daemon.vet_candidates_batch", new=AsyncMock(return_value={})), \
                patch.object(daemon, "_has_ai_image_key", return_value=True), \
                patch.object(daemon, "_direct_ai_scene", new=AsyncMock(side_effect=_scene)), \
                patch.object(daemon.llm, "status", return_value={"vision_enabled": False}), \
                patch.object(daemon.llm, "_get_key", return_value="cloud-key"):
            return asyncio.run(coro_fn())

    def _ready_ai(self, daemon: AuraDaemon, theme: dict[str, Any], phase: str = "day") -> int:
        ready = daemon._ready_queued_candidates(theme["id"], phase, phase == "night")
        return sum(1 for wp in ready if wp.get("source") == "ai_gen")

    def test_tops_up_to_four_one_draw_at_a_time(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon = self._daemon()
            theme = daemon.db.get_active_theme()
            want = daemon._ai_ready_want()
            self.assertEqual(want, 4)
            gen = _FakeGenerator()

            async def fill() -> list[bool]:
                more = []
                for _ in range(6):
                    daemon._last_ai_gen_at = 0.0  # skip the 30 s gap between draws
                    more.append(await daemon._top_up_ai(theme, "day", want=want, target_is_dark=False))
                return more

            more = self._run(daemon, gen, fill)
            self.assertEqual(more, [True, True, True, False, False, False])
            self.assertEqual(len(gen.calls), 4)  # nothing drawn once four are ready
            self.assertEqual(self._ready_ai(daemon, theme), 4)
            self.assertEqual(gen.calls[0]["gemini_api_key"], "cloud-key")  # daytime draws may use the cloud
            self.assertEqual(daemon._ai_fail_streak, 0)
            daemon._last_error = daemon._last_ai_error = "Gemini: quota · Local model: waiting"
            daemon._clear_ai_error_state()  # what a successful draw does
            self.assertEqual(daemon._last_error, "")

    def test_rejected_pictures_and_busy_waits_do_not_back_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon = self._daemon()
            theme = daemon.db.get_active_theme()

            async def once() -> bool:
                daemon._last_ai_gen_at = 0.0
                return await daemon._top_up_ai(theme, "day", want=4, target_is_dark=False)

            daemon._ai_fail_streak = 3
            with patch.object(daemon, "_vet_and_queue", new=AsyncMock(return_value=0)):
                self._run(daemon, _FakeGenerator(), once)
            self.assertEqual(daemon._ai_gap(), 30.0)

            self._run(daemon, _FakeGenerator(fail="Local model: waiting: the GPU is busy"), once)
            self.assertEqual(daemon._ai_gap(), 30.0)

    def test_steering_keeps_ai_pictures_that_still_fit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon = self._daemon()
            theme = daemon.db.get_active_theme()

            async def draw_two() -> None:
                for _ in range(2):
                    daemon._last_ai_gen_at = 0.0
                    await daemon._top_up_ai(theme, "day", want=4, target_is_dark=False)

            self._run(daemon, _FakeGenerator(), draw_two)
            daemon.db.clear_theme_queue(theme["id"], keep_ai=True)
            self.assertEqual(self._ready_ai(daemon, theme), 2)
            first = daemon.db.get_queued_candidates(theme["id"], "day")[0]["id"]
            verdicts = AsyncMock(return_value={first: (0.1, True, "a train")})
            with patch("aura.daemon.vet_candidates_batch", new=verdicts), \
                    patch.object(daemon.llm, "status", return_value={"vision_enabled": True}):
                asyncio.run(daemon._revet_queued_ai(theme["id"]))
            self.assertEqual(self._ready_ai(daemon, theme), 1)

    def test_waits_between_draws_and_backs_off_after_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon = self._daemon()
            theme = daemon.db.get_active_theme()
            self.assertEqual(daemon._ai_gap(), 30.0)
            gen = _FakeGenerator(fail="Local model: skipped on battery power")

            async def twice() -> tuple[bool, bool]:
                first = await daemon._top_up_ai(theme, "day", want=4, target_is_dark=False)
                second = await daemon._top_up_ai(theme, "day", want=4, target_is_dark=False)
                return first, second

            self.assertEqual(self._run(daemon, gen, twice), (True, True))
            self.assertEqual(len(gen.calls), 1)  # the second call waits out the gap instead of drawing
            self.assertEqual(daemon._ai_fail_streak, 1)
            self.assertEqual(daemon._ai_gap(), 60.0)
            self.assertEqual(daemon._last_error, "")  # a background top-up puts up no banner
            self.assertIn("battery", daemon._last_ai_error)
            daemon._ai_fail_streak = 9
            self.assertEqual(daemon._ai_gap(), 900.0)

            # A quota stops top-ups until the backoff ends.
            daemon._ai_fail_streak, daemon._last_ai_gen_at = 0, 0.0
            daemon._ai_backoff_until = time.time() + 900.0
            self.assertFalse(self._run(daemon, gen, lambda: daemon._top_up_ai(theme, "day", want=4)))
            self.assertEqual(len(gen.calls), 1)

    def test_cloud_quota_does_not_hold_back_the_local_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon = self._daemon()
            theme = daemon.db.get_active_theme()

            async def quota_call(session: Any, **kw: Any) -> GenerationResult:
                return GenerationResult(image=None, quota_exceeded=True,
                                        error="Gemini: quota · Local model: waiting: the computer is busy")

            daemon.config.local_ai_enabled = True
            self._run(daemon, quota_call, lambda: daemon._top_up_ai(theme, "day", want=4, target_is_dark=False))
            self.assertEqual(daemon._ai_backoff_until, 0.0)  # the local model tries again after the gap
            daemon.config.local_ai_enabled = False
            daemon._last_ai_gen_at = 0.0
            self._run(daemon, quota_call, lambda: daemon._top_up_ai(theme, "day", want=4, target_is_dark=False))
            self.assertGreater(daemon._ai_backoff_until, time.time())  # cloud only: pause everything

    def test_waits_for_a_busy_computer_without_writing_a_scene(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon = self._daemon()
            daemon.config.local_ai_enabled = True
            theme = daemon.db.get_active_theme()
            gen = _FakeGenerator()
            daemon._ai_cooldowns = {name: time.time() + 1800 for name in ("gemini", "openai", "cloudflare")}
            with patch.object(daemon, "_cloudflare_token", return_value="cf-token"), \
                    patch("aura.daemon.is_on_ac_power", return_value=True), \
                    patch("aura.daemon.local_idle_reason", new=AsyncMock(return_value="the GPU is busy")):
                more = self._run(daemon, gen, lambda: daemon._top_up_ai(theme, "day", want=4, target_is_dark=False))
            self.assertTrue(more)
            self.assertEqual(gen.calls, [])
            self.assertEqual(daemon._ai_fail_streak, 0)  # busy is not a failure
            with patch.object(daemon, "_cloudflare_token", return_value="cf-token"), \
                    patch("aura.daemon.is_on_ac_power", return_value=False):
                daemon._last_ai_gen_at = 0.0
                self.assertFalse(self._run(daemon, gen, lambda: daemon._top_up_ai(theme, "day", want=4)))
            # A cloud generator that is not resting still gets its turn whatever the computer is doing.
            daemon._ai_cooldowns = {}
            daemon._last_ai_gen_at = 0.0
            with patch("aura.daemon.local_idle_reason", new=AsyncMock(return_value="the GPU is busy")):
                self._run(daemon, gen, lambda: daemon._top_up_ai(theme, "day", want=4, target_is_dark=False))
            self.assertEqual(len(gen.calls), 1)

    def test_one_draw_at_a_time_and_nothing_when_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon = self._daemon()
            theme = daemon.db.get_active_theme()
            gen = _FakeGenerator()

            async def while_drawing() -> bool:
                async with daemon._ai_lock:  # a chat request or the overnight batch is drawing
                    return await daemon._top_up_ai(theme, "day", want=4, target_is_dark=False)

            self.assertTrue(self._run(daemon, gen, while_drawing))
            self.assertEqual(gen.calls, [])

            daemon.config.ai_wallpapers_enabled = False
            self.assertEqual(daemon._ai_ready_want(), 0)
            self.assertFalse(self._run(daemon, gen, lambda: daemon._top_up_ai(theme, "day", want=4)))
            daemon.config.ai_wallpapers_enabled = True
            daemon.config.ai_wallpaper_ratio = 0.0
            self.assertEqual(daemon._ai_ready_want(), 0)
            self.assertEqual(gen.calls, [])

    def test_extra_ai_never_stops_photo_fetching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon = self._daemon()  # prefetch_target 5, ratio 0.35: AI's share of a pool of 5 is 2
            self.assertEqual(daemon._ai_share(5), 2)
            ai, photo = {"source": "ai_gen"}, {"source": "unsplash"}
            self.assertEqual(daemon._pool_fill([ai] * 4 + [photo], 5), 3)  # still fetches 2 photos
            self.assertEqual(daemon._pool_fill([ai] * 4 + [photo] * 3, 5), 5)
            self.assertEqual(daemon._pool_fill([photo] * 5, 5), 5)  # no AI ready: photos fill it as before
            self.assertEqual(daemon._pool_fill([ai] * 2, 2), 2)  # upcoming light pre-warm, unchanged

    def test_config_bounds(self) -> None:
        self.assertEqual(AuraConfig().ai_ready_min, 4)
        self.assertEqual(AuraConfig().apply_patch({"ai_ready_min": 40}).ai_ready_min, 12)
        self.assertEqual(AuraConfig().apply_patch({"ai_ready_min": -1}).ai_ready_min, 0)


if __name__ == "__main__":
    unittest.main()
