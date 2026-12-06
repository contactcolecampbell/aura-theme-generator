"""Tests for the overnight batch: full-size AI wallpapers drawn while nobody uses the computer."""

from __future__ import annotations

import asyncio
import json
import os
import random
import tempfile
import time
import unittest
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image

from aura.ai_image import (
    GeneratedImage,
    GenerationResult,
    _generate_via_local,
    generation_size,
    local_generation_command,
    local_render_mp,
)
from aura.art_director import Scene
from aura.cli import _overnight_line, main as cli_main
from aura.config import AuraConfig
from aura.daemon import AuraDaemon
from aura.db import AuraDB
from aura.overnight import (
    NIGHTSHIFT_STATE_MAX_AGE_S,
    OVERNIGHT_BATCH,
    NightshiftSchedule,
    allocate_phase_targets,
    cycle_day_for_timestamp,
    format_minute_hhmm,
    in_minute_window,
    in_window,
    pick_phase,
    pick_phase_for_targets,
    predict_overnight_plan,
    read_nightshift_schedule,
    weighted_quantile,
    window_hours,
    window_hours_minutes,
    window_start,
    window_start_minutes,
)
from aura.paths import get_paths
from tests.test_image_generators import _fake_sd_cli, _install, _power_tree

KREA, ERNIE, ZIMAGE = "krea2-turbo", "ernie-image-turbo", "z-image-turbo"
# sRGB channel range per phase, so a fake render passes that phase's brightness check.
_PHASE_SRGB = {"day": (150, 230), "night": (4, 40), "dawn": (60, 120), "dusk": (60, 120)}


def _at(hour: int, minute: int = 0, day: int = 4) -> datetime:
    return datetime(2026, 12, day, hour, minute)


class TestWindow(unittest.TestCase):
    def test_window_with_and_without_midnight(self) -> None:
        self.assertFalse(in_window(_at(0, 59), 1, 6))
        self.assertTrue(in_window(_at(1), 1, 6))
        self.assertTrue(in_window(_at(5, 59), 1, 6))
        self.assertFalse(in_window(_at(6), 1, 6))
        self.assertTrue(in_window(_at(22), 22, 6))
        self.assertTrue(in_window(_at(3), 22, 6))
        self.assertFalse(in_window(_at(12), 22, 6))
        self.assertFalse(in_window(_at(6), 22, 6))
        self.assertFalse(in_window(_at(3), 4, 4))  # same hour: off

    def test_window_start_is_the_last_one_that_began(self) -> None:
        self.assertEqual(window_start(_at(3), 1), _at(1))
        self.assertEqual(window_start(_at(14), 1), _at(1))  # the afternoon looks back at last night
        self.assertEqual(window_start(_at(0, 30), 22), _at(22, day=3))
        self.assertEqual(window_start(_at(23), 22), _at(22))

    def test_phases_fill_in_proportion_to_screen_time(self) -> None:
        self.assertEqual(pick_phase({}), "day")
        self.assertEqual(pick_phase({"day": 1}), "night")
        self.assertEqual(pick_phase({"day": 1, "night": 1}), "day")
        self.assertEqual(pick_phase({"day": 4, "night": 4}), "dusk")
        self.assertEqual(pick_phase({"day": 4, "night": 4, "dusk": 1}), "dawn")

    def test_config_bounds(self) -> None:
        cfg = AuraConfig().apply_patch({"overnight_ai_count": 50, "overnight_start_hour": 25, "overnight_end_hour": -1})
        self.assertEqual((cfg.overnight_ai_mode, cfg.overnight_ai_count, cfg.overnight_start_hour, cfg.overnight_end_hour), ("fixed", 24, 1, 23))
        off_cfg = AuraConfig().apply_patch({"overnight_ai_count": -3})
        self.assertEqual((off_cfg.overnight_ai_mode, off_cfg.overnight_ai_count), ("off", 0))
        restored = off_cfg.apply_patch({"overnight_ai_mode": "fixed"})
        self.assertEqual((restored.overnight_ai_mode, restored.overnight_ai_count), ("fixed", 4))
        auto_cfg = restored.apply_patch({"overnight_ai_mode": "invalid"})
        self.assertEqual(auto_cfg.overnight_ai_mode, "auto")
        defaults = AuraConfig()
        self.assertEqual((defaults.overnight_ai_mode, defaults.overnight_ai_count, defaults.overnight_start_hour, defaults.overnight_end_hour), ("auto", 4, 1, 6))


class TestFullSizeLocalRenders(unittest.TestCase):
    def test_render_size_per_model(self) -> None:
        screen = 2560 * 1600 / 1_000_000
        self.assertEqual(generation_size(2560, 1600, megapixels=local_render_mp(KREA, 2560, 1600, screen)), (2560, 1600))
        for key in (ERNIE, ZIMAGE):  # they repeat objects above 2 MP
            self.assertEqual(generation_size(2560, 1600, megapixels=local_render_mp(key, 2560, 1600, screen)), (1792, 1120))
        self.assertEqual(local_render_mp(KREA, 2560, 1600), 2.0)  # daytime renders stay quick
        w, h = generation_size(1920, 1080, megapixels=local_render_mp(KREA, 1920, 1080, 8.0))
        self.assertLessEqual(abs(w - 1920), 16)  # never more than the screen shows
        self.assertLessEqual(abs(h - 1080), 16)
        self.assertEqual(local_render_mp(KREA, 1280, 720, 0.9), 1.0)

    def test_large_renders_decode_in_tiles(self) -> None:
        args: dict[str, Any] = dict(sd_binary=Path("/x/sd-cli"), model_dir=Path("/m"), prompt="p",
                                    out_png=Path("/o.png"), seed=1, model_key=KREA)
        self.assertNotIn("--vae-tiling", local_generation_command(width=1792, height=1120, **args))
        self.assertIn("--vae-tiling", local_generation_command(width=2560, height=1600, **args))

    def test_sd_cli_gets_the_full_size(self) -> None:
        async def go() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                models = root / "models"
                _install(models, KREA)
                _install(models, ERNIE)
                binary = _fake_sd_cli(root / "bin" / "sd-cli")
                (root / "cache").mkdir()
                kwargs: dict[str, Any] = dict(
                    sd_binary=binary, model_dir=models, prompt="a valley", cache_dir=root / "cache",
                    display_w=2560, display_h=1600, power_dir=_power_tree(root / "ps", "1"),
                    megapixels=4.096,
                )
                with patch("aura.ai_image.local_idle_reason", new=AsyncMock(return_value=None)):
                    krea = await _generate_via_local(model_key=KREA, **kwargs)
                    ernie = await _generate_via_local(model_key=ERNIE, **kwargs)
                    quick = await _generate_via_local(model_key=KREA, **{**kwargs, "megapixels": None})
                self.assertEqual((krea.image.width, krea.image.height), (2560, 1600), krea.error)
                self.assertEqual((ernie.image.width, ernie.image.height), (1792, 1120), ernie.error)
                self.assertEqual((quick.image.width, quick.image.height), (1792, 1120), quick.error)

        asyncio.run(go())


class TestOvernightQueries(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = AuraDB(Path(self.tmp.name) / "state.db")
        self.theme_id = int(self.db.get_active_theme()["id"])

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _wp(self, ext: str, *, source: str = "ai_gen", batch: str = "", now: float = 100.0) -> int:
        path = Path(self.tmp.name) / f"{ext}.jpg"
        path.write_bytes(b"x")
        wp = self.db.upsert_wallpaper(
            source=source, external_id=ext, url_full="", local_path=str(path),
            gen_model=KREA if source == "ai_gen" else "", gen_batch=batch, now=now,
        )
        return int(wp["id"])

    def test_batch_counts_and_queue_per_phase(self) -> None:
        a = self._wp("a", batch=OVERNIGHT_BATCH, now=1000.0)
        b = self._wp("b", batch=OVERNIGHT_BATCH, now=2000.0)
        c = self._wp("c", batch=OVERNIGHT_BATCH, now=3000.0)
        d = self._wp("d", now=3000.0)  # drawn in the day
        self._wp("e", source="unsplash", now=3000.0)
        self.assertEqual(self.db.get_wallpaper(a)["gen_batch"], OVERNIGHT_BATCH)
        self.db.upsert_wallpaper(source="ai_gen", external_id="a", url_full="")  # a re-stage keeps the batch
        self.assertEqual(self.db.get_wallpaper(a)["gen_batch"], OVERNIGHT_BATCH)
        for wp_id, phase in ((a, "day"), (b, "night"), (c, "night"), (d, "night")):
            self.db.link_wallpaper_theme(wp_id, self.theme_id, phase, 1.0)
        self.assertEqual(self.db.count_ai_batch_since(OVERNIGHT_BATCH, 1500.0), 2)
        self.assertEqual(self.db.queued_ai_by_phase(self.theme_id), {"day": 1, "night": 3})

        self.db.record_show(b, self.theme_id, "night")
        self.db.set_wallpaper_rejected(c)
        self.assertEqual(self.db.count_unseen_ai_batch(OVERNIGHT_BATCH), 1)
        self.assertEqual(self.db.count_ai_batch_since(OVERNIGHT_BATCH, 1500.0), 2)  # shown or not
        self.assertEqual(self.db.queued_ai_by_phase(self.theme_id), {"day": 1, "night": 1})

    def test_unseen_ai_wallpapers_are_evicted_last(self) -> None:
        unseen_ai = self._wp("old-ai", now=100.0)
        stock = self._wp("stock", source="unsplash", now=200.0)
        shown_ai = self._wp("shown-ai", now=150.0)
        self.db.record_show(shown_ai, self.theme_id, "day", now=300.0)
        order = [r["id"] for r in self.db.get_cached_wallpapers_for_eviction()]
        self.assertEqual(order, [stock, shown_ai, unseen_ai])

    def test_cycling_history_rejected_count_and_evicted_queued_exclusion(self) -> None:
        w1 = self._wp("q1", batch=OVERNIGHT_BATCH, now=1000.0)
        w2 = self._wp("q2", batch=OVERNIGHT_BATCH, now=1200.0)
        w3 = self._wp("s1", source="unsplash", now=1300.0)
        for wp_id, phase in ((w1, "day"), (w2, "night"), (w3, "day")):
            self.db.link_wallpaper_theme(wp_id, self.theme_id, phase, 1.0)
        self.db.clear_local_path(w2)  # evicted from disk cache -> no longer queued/ready
        self.assertEqual(self.db.queued_ai_by_phase(self.theme_id), {"day": 1})

        self.db.set_wallpaper_rejected(w2)
        self.assertEqual(self.db.count_rejected_ai_batch_since(OVERNIGHT_BATCH, 900.0), 1)
        self.assertEqual(self.db.count_rejected_ai_batch_since(OVERNIGHT_BATCH, 1300.0), 0)

        self.db.record_show(w1, self.theme_id, "day", now=2000.0)
        self.db.record_show(w3, self.theme_id, "day", was_replay=True, skipped_early=True, now=2500.0)
        rows = self.db.get_cycling_history(1500.0, 3000.0)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["source"], "ai_gen")
        self.assertEqual(rows[0]["was_replay"], 0)
        self.assertEqual(rows[1]["source"], "unsplash")
        self.assertEqual(rows[1]["was_replay"], 1)
        self.assertEqual(rows[1]["theme_kind"], "custom")


def _scene(theme: dict[str, Any], *, solar_phase: str, is_dark: bool, taste: dict[str, Any]) -> Scene:
    return Scene(prompt=f"phase:{solar_phase}", scene=f"A {solar_phase} valley", title="Valley",
                 imaginative=False, provider="test")


class _FakeGenerator:
    """Stands in for generate_ai_wallpaper_detailed: draws a phase-appropriate image at the size
    the local model would."""

    def __init__(self, *, fail: str = "", wrong_light: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail = fail
        self.wrong_light = wrong_light
        self.rng = random.Random(5)

    async def __call__(self, session: Any, **kw: Any) -> GenerationResult:
        self.calls.append(kw)
        if self.fail:
            return GenerationResult(image=None, error=self.fail)
        phase = kw["prompt"].split(":", 1)[1]
        if self.wrong_light:
            phase = "day" if phase == "night" else "night"
        lo, hi = _PHASE_SRGB[phase]
        key = kw["local_model_key"]
        w, h = generation_size(kw["display_w"], kw["display_h"],
                               megapixels=local_render_mp(key, kw["display_w"], kw["display_h"], kw["local_megapixels"]))
        blocks = Image.new("RGB", (8, 5))
        blocks.putdata([tuple(self.rng.randint(lo, hi) for _ in range(3)) for _ in range(40)])
        uid = uuid.uuid4().hex[:12]
        path = kw["cache_dir"] / f"ai_gen_{uid}.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        blocks.resize((w, h), Image.Resampling.BICUBIC).save(path, quality=90)
        return GenerationResult(image=GeneratedImage(path, "local", key, uid, w, h))


def _env(tmp: str) -> dict[str, str]:
    return {
        "AURA_CONFIG_DIR": str(Path(tmp) / "cfg"),
        "AURA_DATA_DIR": str(Path(tmp) / "data"),
        "AURA_CACHE_DIR": str(Path(tmp) / "cache"),
        "AURA_COLOR_SCHEMES_DIR": str(Path(tmp) / "schemes"),
        "XDG_RUNTIME_DIR": str(Path(tmp) / "runtime"),
    }


class TestOvernightBatch(unittest.TestCase):
    """The daemon side, with the clock inside a window that starts this hour (rows get real
    created_at times, so the window has to contain the real now)."""

    def _daemon(self, count: int = 3) -> tuple[AuraDaemon, float]:
        daemon = AuraDaemon(get_paths())
        daemon.session = MagicMock()
        daemon.display_w, daemon.display_h = 2560, 1600
        cfg = daemon.config
        cfg.ai_wallpapers_enabled = True
        cfg.local_ai_enabled = True
        cfg.local_ai_model = KREA
        cfg.overnight_ai_mode = "fixed"
        cfg.overnight_ai_count = count
        now = time.time()
        hour = datetime.fromtimestamp(now).hour
        cfg.overnight_start_hour, cfg.overnight_end_hour = hour, (hour + 2) % 24
        return daemon, now

    def _run(self, daemon: AuraDaemon, gen: _FakeGenerator, coro_fn: Any, *, locked: bool = True,
             plugged: bool = True, busy: str | None = None, vision: bool = False,
             vet: Any = None) -> Any:
        with patch("aura.daemon.generate_ai_wallpaper_detailed", new=gen), \
                patch("aura.daemon.is_session_locked", new=AsyncMock(return_value=locked)), \
                patch("aura.daemon.is_on_ac_power", return_value=plugged), \
                patch("aura.daemon.local_idle_reason", new=AsyncMock(return_value=busy)), \
                patch("aura.daemon.vet_candidates_batch", new=AsyncMock(side_effect=vet or (lambda *a, **k: {}))), \
                patch.object(daemon, "_has_ai_image_key", return_value=True), \
                patch.object(daemon, "_direct_ai_scene", new=AsyncMock(side_effect=_scene)), \
                patch.object(daemon.llm, "status", return_value={"vision_enabled": vision}), \
                patch.object(daemon.llm, "_get_key", return_value="cloud-key"), \
                patch.object(daemon, "_cloudflare_token", return_value="cf-token"):
            return asyncio.run(coro_fn())

    def test_draws_the_nights_count_full_size_and_local_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon, now = self._daemon(count=3)
            daemon.config.cloudflare_account_id = "acct"
            gen = _FakeGenerator()
            made = self._run(daemon, gen, lambda: daemon._overnight_tick(now))
            self.assertEqual(made, 3)
            for kw in gen.calls:  # cloud allowances are left for the day
                self.assertIsNone(kw["gemini_api_key"])
                self.assertIsNone(kw["openai_api_key"])
                self.assertIsNone(kw["cloudflare_account_id"])
                self.assertIsNone(kw["cloudflare_api_token"])
                self.assertAlmostEqual(kw["local_megapixels"], 4.096)
            theme_id = int(daemon.db.get_active_theme()["id"])
            self.assertEqual(daemon.db.queued_ai_by_phase(theme_id), {"day": 2, "night": 1})
            rows = daemon.db.conn.execute(
                "SELECT width, height, gen_batch, gen_model FROM wallpapers WHERE source = 'ai_gen'"
            ).fetchall()
            self.assertEqual([tuple(r) for r in rows], [(2560, 1600, OVERNIGHT_BATCH, KREA)] * 3)
            status = daemon._overnight_status(now)
            self.assertEqual((status["drawn_last_window"], status["waiting"], status["count"]), (3, 3, 3))
            self.assertEqual(self._run(daemon, gen, lambda: daemon._overnight_tick(now)), 0)  # done for the night
            self.assertEqual(len(gen.calls), 3)
            daemon.db.close()

    def test_waits_while_the_computer_is_in_use_on_battery_or_busy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon, now = self._daemon()
            gen = _FakeGenerator()
            tick = lambda: daemon._overnight_tick(now)  # noqa: E731
            self.assertEqual(self._run(daemon, gen, tick, locked=False), 0)
            self.assertEqual(self._run(daemon, gen, tick, plugged=False), 0)
            self.assertEqual(self._run(daemon, gen, tick, busy="waiting: the GPU is busy"), 0)
            self.assertEqual(gen.calls, [])
            self.assertEqual(daemon._overnight_attempts, {})  # waiting costs no tries
            daemon.db.close()

    def test_only_in_the_window_and_when_turned_on(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon, now = self._daemon()
            gen = _FakeGenerator()
            tick = lambda: daemon._overnight_tick(now)  # noqa: E731
            cfg = daemon.config
            start, end = cfg.overnight_start_hour, cfg.overnight_end_hour
            cfg.overnight_start_hour, cfg.overnight_end_hour = (start + 2) % 24, (start + 4) % 24
            self.assertEqual(self._run(daemon, gen, tick), 0)
            cfg.overnight_start_hour, cfg.overnight_end_hour = start, end
            for field, off in (("overnight_ai_mode", "off"), ("overnight_ai_count", 0), ("local_ai_enabled", False), ("ai_wallpapers_enabled", False)):
                saved = getattr(cfg, field)
                setattr(cfg, field, off)
                self.assertEqual(self._run(daemon, gen, tick), 0, field)
                setattr(cfg, field, saved)
            daemon.db.activate_theme_by_slug_or_id("favorites")
            self.assertEqual(self._run(daemon, gen, tick), 0)
            self.assertEqual(gen.calls, [])
            daemon.db.close()

    def test_failed_renders_stop_after_two_tries_per_wallpaper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon, now = self._daemon(count=1)
            gen = _FakeGenerator(fail="failed: CUDA error: out of memory")
            for _ in range(4):  # the prefetcher comes back every 15 minutes
                self.assertEqual(self._run(daemon, gen, lambda: daemon._overnight_tick(now)), 0)
            self.assertEqual(len(gen.calls), 2)
            self.assertEqual(daemon._last_ai_error, "")  # a night-time failure is not a daytime error
            daemon.db.close()

    def test_wrong_light_for_its_phase_is_discarded_as_a_try(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon, now = self._daemon(count=1)
            gen = _FakeGenerator(wrong_light=True)  # draws night when asked for day
            self.assertEqual(self._run(daemon, gen, lambda: daemon._overnight_tick(now)), 0)
            self.assertEqual(daemon._overnight_status(now)["drawn_last_window"], 0)
            self.assertEqual(list(daemon.paths.wallpapers_cache_dir.glob("ai_gen_*")), [])
            self.assertEqual(list(daemon._overnight_attempts.values()), [1])
            daemon.db.close()

    def test_vision_rejected_counts_toward_the_night(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon, now = self._daemon(count=1)
            gen = _FakeGenerator()

            async def reject(_llm: Any, _sess: Any, batch: list[dict[str, Any]], **_kw: Any) -> dict[int, Any]:
                return {item["id"]: (0.1, True, "off-theme") for item in batch}

            made = self._run(daemon, gen, lambda: daemon._overnight_tick(now), vision=True, vet=reject)
            self.assertEqual(made, 1)
            status = daemon._overnight_status(now)
            self.assertEqual((status["drawn_last_window"], status["waiting"]), (1, 0))
            self.assertEqual(daemon.db.queued_ai_by_phase(int(daemon.db.get_active_theme()["id"])), {})
            self.assertEqual(len(gen.calls), 1)
            daemon.db.close()


def _make_day_rows(
    base_win_start: datetime,
    days_ago: int,
    total: int,
    *,
    ai_count: int = 0,
    phases: list[str] | None = None,
    was_replay: bool = False,
    theme_kind: str = "custom",
) -> list[dict[str, Any]]:
    """Build synthetic cycling history rows inside the completed cycle day `days_ago` back."""
    day_end = base_win_start - timedelta(days=days_ago)
    day_start = day_end - timedelta(hours=24)
    rows: list[dict[str, Any]] = []
    phase_list = phases or ["day", "night"]
    for idx in range(total):
        ts = (day_start + timedelta(minutes=20 + idx * 10)).timestamp()
        rows.append(
            {
                "shown_at": ts,
                "solar_phase": phase_list[idx % len(phase_list)],
                "was_replay": 1 if was_replay else 0,
                "skipped_early": 0,
                "source": "ai_gen" if idx < ai_count else "unsplash",
                "theme_kind": theme_kind,
            }
        )
    return rows


class TestOvernightPrediction(unittest.TestCase):
    def test_helpers_window_hours_cycle_day_and_weighted_quantile(self) -> None:
        self.assertEqual(window_hours(1, 6), 5)
        self.assertEqual(window_hours(22, 6), 8)
        self.assertEqual(window_hours(4, 4), 0)

        self.assertEqual(cycle_day_for_timestamp(datetime(2026, 12, 4, 0, 30).timestamp(), 1), date(2026, 12, 3))
        self.assertEqual(cycle_day_for_timestamp(datetime(2026, 12, 4, 1, 30).timestamp(), 1), date(2026, 12, 4))
        self.assertEqual(cycle_day_for_timestamp(datetime(2026, 12, 4, 21, 30).timestamp(), 22), date(2026, 12, 3))
        self.assertEqual(cycle_day_for_timestamp(datetime(2026, 12, 4, 22, 30).timestamp(), 22), date(2026, 12, 4))

        self.assertEqual(weighted_quantile([], 0.7), 0.0)
        self.assertEqual(weighted_quantile([(10.0, 0.0), (20.0, -1.0)], 0.7), 0.0)
        self.assertEqual(weighted_quantile([(15.0, 2.0)], 0.7), 15.0)
        self.assertAlmostEqual(weighted_quantile([(10.0, 1.0), (20.0, 1.0)], 0.5), 15.0)
        self.assertAlmostEqual(weighted_quantile([(10.0, 1.0), (30.0, 3.0)], 0.7), 30.0)

        alloc = allocate_phase_targets(5, {"day": 0.5, "night": 0.5, "dusk": 0.0, "dawn": 0.0})
        self.assertEqual(sum(alloc.values()), 5)
        self.assertEqual((alloc["dusk"], alloc["dawn"]), (0, 0))
        self.assertEqual(
            pick_phase_for_targets({"day": 2, "night": 2}, {"day": 2, "night": 2, "dusk": 0, "dawn": 0}, {"day": 0.5, "night": 0.5}),
            None,
        )

    def test_cold_start_and_zero_ratio_or_window(self) -> None:
        now = _at(2, 0)
        plan = predict_overnight_plan([], now=now, start_hour=1, end_hour=6, ai_wallpaper_ratio=0.35)
        self.assertTrue(plan.used_fallback)
        self.assertEqual((plan.history_days, plan.target, plan.to_draw), (0, 4, 4))

        off_ratio = predict_overnight_plan([], now=now, start_hour=1, end_hour=6, ai_wallpaper_ratio=0.0)
        self.assertEqual((off_ratio.target, off_ratio.to_draw), (0, 0))

        off_hours = predict_overnight_plan([], now=now, start_hour=4, end_hour=4, ai_wallpaper_ratio=0.35)
        self.assertEqual((off_hours.target, off_hours.to_draw), (0, 0))

    def test_steady_history_and_outlier_robustness(self) -> None:
        now = _at(2, 0)
        win_start = window_start(now, 1)
        steady_rows: list[dict[str, Any]] = []
        for d in range(5):
            steady_rows.extend(_make_day_rows(win_start, d, 20, ai_count=7))
        plan = predict_overnight_plan(steady_rows, now=now, start_hour=1, end_hour=6, ai_wallpaper_ratio=0.35)
        self.assertFalse(plan.used_fallback)
        self.assertEqual(plan.history_days, 5)
        self.assertAlmostEqual(plan.predicted_daily_cycles, 20.0, places=2)
        self.assertEqual(plan.target, 7)

        # Adding one 1-show idle day and one 90-click binge day does not blow up or collapse prediction
        with_outliers = list(steady_rows)
        with_outliers.extend(_make_day_rows(win_start, 5, 1, ai_count=0))
        with_outliers.extend(_make_day_rows(win_start, 6, 90, ai_count=30))
        out_plan = predict_overnight_plan(with_outliers, now=now, start_hour=1, end_hour=6, ai_wallpaper_ratio=0.35)
        self.assertGreaterEqual(out_plan.target, 6)
        self.assertLessEqual(out_plan.target, 9)

    def test_empirical_bayes_ai_share_and_pre_ai_exclusion(self) -> None:
        now = _at(2, 0)
        win_start = window_start(now, 1)
        rows: list[dict[str, Any]] = []
        # Older days before AI existed (0 AI) must NOT dilute observed AI share
        for d in range(3, 6):
            rows.extend(_make_day_rows(win_start, d, 30, ai_count=0))
        # Recent 3 days with ~80% AI shown
        for d in range(3):
            rows.extend(_make_day_rows(win_start, d, 30, ai_count=24))
        plan = predict_overnight_plan(rows, now=now, start_hour=1, end_hour=6, ai_wallpaper_ratio=0.35)
        # Observed ~80% AI, but the ratio is the ceiling.
        self.assertEqual(plan.effective_ai_share, 0.35)
        high = predict_overnight_plan(rows, now=now, start_hour=1, end_hour=6, ai_wallpaper_ratio=0.9)
        self.assertGreater(high.effective_ai_share, 0.65)
        self.assertGreater(high.target, 18)

    def test_excludes_replays_favorites_and_in_progress_cycle_day(self) -> None:
        now = _at(14, 0)
        win_start = window_start(now, 1)
        rows = _make_day_rows(win_start, 0, 20, ai_count=7)
        # Replays, favorites, and shows after win_start (in-progress cycle day) must be ignored
        rows.extend(_make_day_rows(win_start, 1, 50, ai_count=25, was_replay=True))
        rows.extend(_make_day_rows(win_start, 2, 50, ai_count=25, theme_kind="favorites"))
        for idx in range(40):
            rows.append(
                {
                    "shown_at": (win_start + timedelta(minutes=10 + idx * 5)).timestamp(),
                    "solar_phase": "day",
                    "was_replay": 0,
                    "skipped_early": 0,
                    "source": "ai_gen",
                    "theme_kind": "custom",
                }
            )
        plan = predict_overnight_plan(rows, now=now, start_hour=1, end_hour=6, ai_wallpaper_ratio=0.35)
        self.assertEqual(plan.history_days, 1)
        self.assertEqual(plan.target, 7)

    def test_solar_mode_phase_deficits_rejections_and_caps(self) -> None:
        now = _at(2, 0)
        win_start = window_start(now, 1)
        rows = _make_day_rows(win_start, 0, 20, ai_count=7, phases=["day", "night"])

        dark_plan = predict_overnight_plan(
            rows, now=now, start_hour=1, end_hour=6, ai_wallpaper_ratio=0.35, solar_mode="dark"
        )
        self.assertEqual(dark_plan.phase_targets, {"day": 0, "night": 7, "dusk": 0, "dawn": 0})

        light_plan = predict_overnight_plan(
            rows, now=now, start_hour=1, end_hour=6, ai_wallpaper_ratio=0.35, solar_mode="light"
        )
        self.assertEqual(light_plan.phase_targets, {"day": 7, "night": 0, "dusk": 0, "dawn": 0})

        # Surplus queued night wallpapers do NOT satisfy day deficit
        auto_plan = predict_overnight_plan(
            rows,
            now=now,
            start_hour=1,
            end_hour=6,
            ai_wallpaper_ratio=0.35,
            queued_by_phase={"night": 10},
        )
        self.assertGreater(auto_plan.phase_deficits["day"], 0)
        self.assertEqual(auto_plan.phase_deficits["night"], 0)
        self.assertEqual(auto_plan.to_draw, sum(auto_plan.phase_deficits.values()))

        # Fully stocked queue yields 0 to draw
        stocked = predict_overnight_plan(
            rows,
            now=now,
            start_hour=1,
            end_hour=6,
            ai_wallpaper_ratio=0.35,
            queued_by_phase=auto_plan.phase_targets,
        )
        self.assertEqual((stocked.to_draw, stocked.already_queued), (0, stocked.target))

        # Rejected count reduces to_draw without going negative
        rejected_plan = predict_overnight_plan(
            rows,
            now=now,
            start_hour=1,
            end_hour=6,
            ai_wallpaper_ratio=0.35,
            rejected_since=99,
        )
        self.assertEqual(rejected_plan.to_draw, 0)

        # Window-hour cap (1h -> 12) and small cache_max_mb cap
        heavy_rows = _make_day_rows(win_start, 0, 120, ai_count=100)
        win_capped = predict_overnight_plan(
            heavy_rows, now=now, start_hour=1, end_hour=2, ai_wallpaper_ratio=0.35, cache_max_mb=5000
        )
        self.assertEqual(win_capped.cap, 12)
        self.assertEqual(win_capped.target, 12)

        cache_capped = predict_overnight_plan(
            heavy_rows, now=now, start_hour=1, end_hour=6, ai_wallpaper_ratio=0.35, cache_max_mb=50
        )
        self.assertEqual(cache_capped.cap, 11)
        self.assertEqual(cache_capped.target, 11)


class TestOvernightAutoDaemon(unittest.TestCase):
    def _daemon(self) -> tuple[AuraDaemon, float, datetime]:
        daemon = AuraDaemon(get_paths())
        daemon.session = MagicMock()
        daemon.display_w, daemon.display_h = 2560, 1600
        cfg = daemon.config
        cfg.ai_wallpapers_enabled = True
        cfg.local_ai_enabled = True
        cfg.local_ai_model = KREA
        cfg.overnight_ai_mode = "auto"
        now = time.time()
        local_now = datetime.fromtimestamp(now)
        hour = local_now.hour
        cfg.overnight_start_hour, cfg.overnight_end_hour = hour, (hour + 2) % 24
        return daemon, now, window_start(local_now, cfg.overnight_start_hour)

    def _seed_history(
        self,
        daemon: AuraDaemon,
        win_start: datetime,
        *,
        days: int = 3,
        per_day: int = 20,
        ai_per_day: int = 7,
    ) -> None:
        theme_id = int(daemon.db.get_active_theme()["id"])
        for d in range(days):
            day_end = win_start - timedelta(days=d)
            day_start = day_end - timedelta(hours=24)
            for idx in range(per_day):
                ts = (day_start + timedelta(minutes=15 + idx * 10)).timestamp()
                is_ai = idx < ai_per_day
                wp = daemon.db.upsert_wallpaper(
                    source="ai_gen" if is_ai else "unsplash",
                    external_id=f"hist-{d}-{idx}",
                    url_full="",
                    local_path=f"/tmp/hist-{d}-{idx}.jpg",
                    gen_model=KREA if is_ai else "",
                    now=ts,
                )
                phase = "day" if idx % 2 == 0 else "night"
                daemon.db.record_show(int(wp["id"]), theme_id, phase, now=ts)

    def _run(
        self,
        daemon: AuraDaemon,
        gen: _FakeGenerator,
        coro_fn: Any,
        *,
        vision: bool = False,
        vet: Any = None,
    ) -> Any:
        with patch("aura.daemon.generate_ai_wallpaper_detailed", new=gen), \
                patch("aura.daemon.is_session_locked", new=AsyncMock(return_value=True)), \
                patch("aura.daemon.is_on_ac_power", return_value=True), \
                patch("aura.daemon.local_idle_reason", new=AsyncMock(return_value=None)), \
                patch("aura.daemon.vet_candidates_batch", new=AsyncMock(side_effect=vet or (lambda *a, **k: {}))), \
                patch.object(daemon, "_has_ai_image_key", return_value=True), \
                patch.object(daemon, "_direct_ai_scene", new=AsyncMock(side_effect=_scene)), \
                patch.object(daemon.llm, "status", return_value={"vision_enabled": vision}), \
                patch.object(daemon.llm, "_get_key", return_value="cloud-key"), \
                patch.object(daemon, "_cloudflare_token", return_value="cf-token"):
            return asyncio.run(coro_fn())

    def test_auto_mode_predicts_draws_shortfall_and_stops_when_stocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon, now, win_start = self._daemon()
            self._seed_history(daemon, win_start, days=3, per_day=20, ai_per_day=7)
            status = daemon._overnight_status(now)
            self.assertEqual(status["mode"], "auto")
            pred = status["prediction"]
            self.assertEqual(pred["target"], 7)
            self.assertEqual(pred["to_draw"], 7)

            gen = _FakeGenerator()
            made = self._run(daemon, gen, lambda: daemon._overnight_tick(now))
            self.assertEqual(made, 7)
            self.assertEqual(len(gen.calls), 7)
            for kw in gen.calls:
                self.assertIsNone(kw["gemini_api_key"])
                self.assertAlmostEqual(kw["local_megapixels"], 4.096)

            after = daemon._overnight_status(now)
            self.assertEqual((after["drawn_last_window"], after["waiting"], after["prediction"]["to_draw"]), (7, 7, 0))
            self.assertEqual(self._run(daemon, gen, lambda: daemon._overnight_tick(now)), 0)
            self.assertEqual(len(gen.calls), 7)
            daemon.db.close()

    def test_auto_mode_skips_when_already_stocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon, now, win_start = self._daemon()
            self._seed_history(daemon, win_start, days=3, per_day=20, ai_per_day=7)
            theme_id = int(daemon.db.get_active_theme()["id"])
            plan = daemon._predict_overnight(now)
            for phase, cnt in plan.phase_targets.items():
                for i in range(cnt):
                    p = daemon.paths.wallpapers_cache_dir / f"pre-{phase}-{i}.jpg"
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(b"img")
                    wp = daemon.db.upsert_wallpaper(
                        source="ai_gen", external_id=f"pre-{phase}-{i}", url_full="", local_path=str(p), gen_model=KREA
                    )
                    daemon.db.link_wallpaper_theme(int(wp["id"]), theme_id, phase, 1.5)

            gen = _FakeGenerator()
            self.assertEqual(self._run(daemon, gen, lambda: daemon._overnight_tick(now)), 0)
            self.assertEqual(gen.calls, [])
            daemon.db.close()

    def test_auto_mode_vision_rejections_and_failure_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon, now, _win_start = self._daemon()
            # Cold start fallback target = 4; vision rejects every render so each counts toward shortfall
            gen = _FakeGenerator()

            async def reject(_llm: Any, _sess: Any, batch: list[dict[str, Any]], **_kw: Any) -> dict[int, Any]:
                return {item["id"]: (0.1, True, "off-theme") for item in batch}

            made = self._run(daemon, gen, lambda: daemon._overnight_tick(now), vision=True, vet=reject)
            self.assertEqual(made, 4)
            self.assertEqual(daemon._overnight_status(now)["prediction"]["to_draw"], 0)
            self.assertEqual(self._run(daemon, gen, lambda: daemon._overnight_tick(now), vision=True, vet=reject), 0)
            daemon.db.close()

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon, now, _win_start = self._daemon()
            fail_gen = _FakeGenerator(fail="failed: out of memory")
            for _ in range(8):
                self.assertEqual(self._run(daemon, fail_gen, lambda: daemon._overnight_tick(now)), 0)
            # max_attempts = min(2*4, 0 + max(2, min(6, 4))) = 4
            self.assertEqual(len(fail_gen.calls), 4)
            daemon.db.close()

    def test_auto_mode_solar_dark_draws_only_night(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon, now, win_start = self._daemon()
            daemon.config.solar_mode = "dark"
            self._seed_history(daemon, win_start, days=2, per_day=12, ai_per_day=4)
            gen = _FakeGenerator()
            made = self._run(daemon, gen, lambda: daemon._overnight_tick(now))
            self.assertGreater(made, 0)
            theme_id = int(daemon.db.get_active_theme()["id"])
            queued = daemon.db.queued_ai_by_phase(theme_id)
            self.assertEqual(set(queued), {"night"})
            self.assertEqual(queued["night"], made)
            daemon.db.close()

    def test_run_overnight_now_draws_unlocked_outside_window_and_respects_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon, now, win_start = self._daemon()
            # Move overnight window strictly outside current hour and unlock screen
            cur_hour = datetime.fromtimestamp(now).hour
            daemon.config.overnight_start_hour = (cur_hour + 3) % 24
            daemon.config.overnight_end_hour = (cur_hour + 6) % 24
            self._seed_history(daemon, window_start(datetime.fromtimestamp(now), daemon.config.overnight_start_hour), days=3, per_day=20, ai_per_day=7)

            gen = _FakeGenerator()
            with patch("aura.daemon.generate_ai_wallpaper_detailed", new=gen), \
                    patch("aura.daemon.is_session_locked", new=AsyncMock(return_value=False)), \
                    patch("aura.daemon.is_on_ac_power", return_value=False), \
                    patch("aura.daemon.local_idle_reason", new=AsyncMock(return_value=None)), \
                    patch("aura.daemon.vet_candidates_batch", new=AsyncMock(return_value={})), \
                    patch.object(daemon, "_has_ai_image_key", return_value=True), \
                    patch.object(daemon, "_direct_ai_scene", new=AsyncMock(side_effect=_scene)), \
                    patch.object(daemon.llm, "status", return_value={"vision_enabled": False}):
                battery_res = daemon.handle_run_overnight_now()
                self.assertFalse(battery_res["ok"])
                self.assertIn("AC power", battery_res["error"])

            async def run_now() -> tuple[dict[str, Any], int, dict[str, Any]]:
                start_res = daemon.handle_run_overnight_now()
                task = daemon._overnight_manual_task
                assert task is not None
                made_count = await task
                after_res = daemon.handle_run_overnight_now()
                return start_res, int(made_count), after_res

            with patch("aura.daemon.generate_ai_wallpaper_detailed", new=gen), \
                    patch("aura.daemon.is_session_locked", new=AsyncMock(return_value=False)), \
                    patch("aura.daemon.is_on_ac_power", return_value=True), \
                    patch("aura.daemon.local_idle_reason", new=AsyncMock(return_value=None)), \
                    patch("aura.daemon.vet_candidates_batch", new=AsyncMock(return_value={})), \
                    patch.object(daemon, "_has_ai_image_key", return_value=True), \
                    patch.object(daemon, "_direct_ai_scene", new=AsyncMock(side_effect=_scene)), \
                    patch.object(daemon.llm, "status", return_value={"vision_enabled": False}):
                start_res, made_count, after_res = asyncio.run(run_now())

            self.assertTrue(start_res["ok"])
            self.assertTrue(start_res["started"])
            self.assertTrue(start_res["overnight"]["running_now"])
            self.assertEqual(made_count, 7)
            self.assertEqual(len(gen.calls), 7)
            self.assertTrue(after_res["ok"])
            self.assertTrue(after_res.get("already_stocked"))
            self.assertFalse(after_res["overnight"]["running_now"])
            daemon.db.close()


class TestOvernightCli(unittest.TestCase):
    def test_overnight_line_formats(self) -> None:
        self.assertEqual(_overnight_line({"mode": "off", "count": 0}), "Overnight: off")
        fixed = _overnight_line(
            {"mode": "fixed", "count": 4, "start_hour": 1, "end_hour": 6, "drawn_last_window": 2, "waiting": 1}
        )
        self.assertIn("up to 4 full-size wallpapers a night, 01:00-06:00", fixed)
        self.assertIn("last run: 2 drawn, 1 not shown yet", fixed)

        auto_line = _overnight_line(
            {
                "mode": "auto",
                "count": 8,
                "start_hour": 1,
                "end_hour": 6,
                "drawn_last_window": 3,
                "waiting": 5,
                "prediction": {
                    "target": 8,
                    "to_draw": 3,
                    "already_queued": 5,
                    "history_days": 6,
                    "predicted_daily_cycles": 24.2,
                },
            }
        )
        self.assertIn("Overnight: auto — target 8 (~24 cycled/day over 6d; 5 queued, 3 to draw tonight)", auto_line)
        self.assertIn("01:00-06:00", auto_line)
        running_line = _overnight_line(
            {"mode": "auto", "count": 8, "start_hour": 1, "end_hour": 6, "running_now": True}
        )
        self.assertIn("[drawing now]", running_line)

        cold = _overnight_line(
            {
                "mode": "auto",
                "count": 4,
                "start_hour": 23,
                "end_hour": 5,
                "prediction": {"target": 4, "to_draw": 4, "already_queued": 0, "history_days": 0, "predicted_daily_cycles": 0.0},
            }
        )
        self.assertIn("no full day yet, using default", cold)

    def test_cli_overnight_subcommands_build_expected_patches(self) -> None:
        calls: list[tuple[str, tuple[Any, ...]]] = []

        async def fake_call(method: str, *args: Any) -> Any:
            calls.append((method, args))
            if method == "update_config":
                patch_dict = json.loads(args[0])
                return {"ok": True, "config": {"overnight_ai_mode": patch_dict.get("overnight_ai_mode", "auto"), "overnight_ai_count": patch_dict.get("overnight_ai_count", 4), "overnight_start_hour": patch_dict.get("overnight_start_hour", 1), "overnight_end_hour": patch_dict.get("overnight_end_hour", 6)}}
            if method == "get_provider_status":
                return {"image": {"overnight": {"mode": "auto", "count": 4, "start_hour": 1, "end_hour": 6}}}
            if method == "run_overnight_now":
                return {"ok": True, "started": True, "overnight": {"mode": "auto", "count": 4, "start_hour": 1, "end_hour": 6, "running_now": True}}
            return {}

        with patch("aura.cli._call_daemon", side_effect=fake_call):
            self.assertEqual(cli_main(["ai", "overnight", "auto", "1-6"]), 0)
            self.assertEqual(cli_main(["ai", "overnight", "off"]), 0)
            self.assertEqual(cli_main(["ai", "overnight", "6"]), 0)
            self.assertEqual(cli_main(["ai", "overnight", "now"]), 0)

        patches = [json.loads(args[0]) for m, args in calls if m == "update_config"]
        self.assertEqual(patches[0], {"overnight_ai_mode": "auto", "overnight_start_hour": 1, "overnight_end_hour": 6})
        self.assertEqual(patches[1], {"overnight_ai_mode": "off"})
        self.assertEqual(patches[2], {"overnight_ai_mode": "fixed", "overnight_ai_count": 6})
        self.assertIn(("run_overnight_now", ()), calls)


class TestNightshiftIntegration(unittest.TestCase):
    def _write_state(
        self,
        runtime_dir: Path,
        *,
        state: str = "IDLE",
        updated_at: float,
        start_min: int = 90,
        end_min: int = 390,
        version: Any = 1,
    ) -> Path:
        path = runtime_dir / "nightshift" / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "version": version,
                    "state": state,
                    "updated_at": updated_at,
                    "window_start_min": start_min,
                    "window_end_min": end_min,
                    "in_window": True,
                    "ac_online": True,
                    "locked": True,
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_minute_window_helpers(self) -> None:
        self.assertEqual(format_minute_hhmm(0), "00:00")
        self.assertEqual(format_minute_hhmm(90), "01:30")
        self.assertEqual(format_minute_hhmm(1439), "23:59")
        self.assertTrue(in_minute_window(_at(1, 30), 90, 390))
        self.assertFalse(in_minute_window(_at(1, 29), 90, 390))
        self.assertFalse(in_minute_window(_at(6, 30), 90, 390))
        self.assertTrue(in_minute_window(_at(23, 45), 1410, 330))
        self.assertTrue(in_minute_window(_at(2, 15), 1410, 330))
        self.assertFalse(in_minute_window(_at(5, 30), 1410, 330))
        self.assertFalse(in_minute_window(_at(3, 0), 120, 120))
        self.assertEqual(window_start_minutes(_at(2, 0), 90), _at(1, 30))
        self.assertEqual(window_start_minutes(_at(1, 0), 90), _at(1, 30, day=3))
        self.assertAlmostEqual(window_hours_minutes(90, 390), 5.0)
        self.assertAlmostEqual(window_hours_minutes(1350, 330), 7.0)
        self.assertEqual(window_hours_minutes(120, 120), 0.0)

    def test_read_nightshift_schedule_fresh_stale_and_malformed(self) -> None:
        now = 1_700_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            rt = Path(tmp) / "rt"
            # Missing file -> None
            self.assertIsNone(read_nightshift_schedule(rt / "nightshift" / "state.json", now=now))

            # Fresh OVERNIGHT_READY -> managed + overnight_ready=True
            p = self._write_state(rt, state="OVERNIGHT_READY", updated_at=now - 20.0, start_min=45, end_min=375)
            sched = read_nightshift_schedule(p, now=now)
            self.assertEqual(
                sched,
                NightshiftSchedule(start_min=45, end_min=375, state="OVERNIGHT_READY", overnight_ready=True, managed=True),
            )

            # Fresh IDLE -> managed + overnight_ready=False
            p = self._write_state(rt, state="IDLE", updated_at=now - 5.0, start_min=60, end_min=360)
            sched_idle = read_nightshift_schedule(p, now=now)
            self.assertIsNotNone(sched_idle)
            assert sched_idle is not None
            self.assertFalse(sched_idle.overnight_ready)

            # Stale (> 600s) -> None
            p = self._write_state(rt, state="RUNNING", updated_at=now - (NIGHTSHIFT_STATE_MAX_AGE_S + 1.0))
            self.assertIsNone(read_nightshift_schedule(p, now=now))

            # Wrong version -> None
            p = self._write_state(rt, state="RUNNING", updated_at=now - 5.0, version=2)
            self.assertIsNone(read_nightshift_schedule(p, now=now))

            # Out-of-range minutes -> None
            p = self._write_state(rt, state="RUNNING", updated_at=now - 5.0, start_min=1440)
            self.assertIsNone(read_nightshift_schedule(p, now=now))

            # Malformed JSON -> None
            p.write_text("{not-json", encoding="utf-8")
            self.assertIsNone(read_nightshift_schedule(p, now=now))

    def test_overnight_tick_defers_when_nightshift_fresh_and_falls_back_when_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon = AuraDaemon(get_paths())
            daemon.session = MagicMock()
            daemon.display_w, daemon.display_h = 2560, 1600
            cfg = daemon.config
            cfg.ai_wallpapers_enabled = True
            cfg.local_ai_enabled = True
            cfg.local_ai_model = KREA
            cfg.overnight_ai_mode = "fixed"
            cfg.overnight_ai_count = 2
            now = time.time()
            hour = datetime.fromtimestamp(now).hour
            cfg.overnight_start_hour, cfg.overnight_end_hour = hour, (hour + 2) % 24

            rt = Path(tmp) / "runtime"
            self._write_state(rt, state="OVERNIGHT_READY", updated_at=now - 10.0, start_min=75, end_min=405)

            # Status reports nightshift metadata
            status = daemon._overnight_status(now)
            self.assertEqual(
                status["nightshift"],
                {"managed": True, "start": "01:15", "end": "06:45", "state": "OVERNIGHT_READY", "overnight_ready": True},
            )
            self.assertFalse(status["running_managed"])

            gen = _FakeGenerator()
            with (
                patch("aura.daemon.generate_ai_wallpaper_detailed", new=gen),
                patch("aura.daemon.is_session_locked", new=AsyncMock(return_value=True)),
                patch("aura.daemon.is_on_ac_power", return_value=True),
                patch("aura.daemon.local_idle_reason", new=AsyncMock(return_value=None)),
                patch("aura.daemon.vet_candidates_batch", new=AsyncMock(return_value={})),
                patch.object(daemon, "_has_ai_image_key", return_value=True),
                patch.object(daemon, "_direct_ai_scene", new=AsyncMock(side_effect=_scene)),
                patch.object(daemon.llm, "status", return_value={"vision_enabled": False}),
            ):
                # Fresh nightshift state -> _overnight_tick defers (returns 0)
                self.assertEqual(asyncio.run(daemon._overnight_tick(now)), 0)
                self.assertEqual(gen.calls, [])

                # Stale nightshift state -> standalone fallback runs normally
                self._write_state(rt, state="OVERNIGHT_READY", updated_at=now - 700.0, start_min=75, end_min=405)
                self.assertNotIn("nightshift", daemon._overnight_status(now))
                made = asyncio.run(daemon._overnight_tick(now))
                self.assertEqual(made, 2)
                self.assertEqual(len(gen.calls), 2)
            daemon.db.close()

    def test_trigger_cancel_and_unlock_signal_do_not_burn_attempts_or_fail_streak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon = AuraDaemon(get_paths())
            daemon.session = MagicMock()
            daemon.display_w, daemon.display_h = 2560, 1600
            cfg = daemon.config
            cfg.ai_wallpapers_enabled = True
            cfg.local_ai_enabled = True
            cfg.local_ai_model = KREA
            cfg.overnight_ai_mode = "fixed"
            cfg.overnight_ai_count = 3
            now = time.time()
            hour = datetime.fromtimestamp(now).hour
            cfg.overnight_start_hour, cfg.overnight_end_hour = hour, (hour + 2) % 24

            async def run_scenarios() -> None:
                render_started = asyncio.Event()

                async def cancellable_gen(_session: Any, **kw: Any) -> GenerationResult:
                    cancel_ev: asyncio.Event | None = kw.get("cancel_event")
                    render_started.set()
                    assert cancel_ev is not None
                    await cancel_ev.wait()
                    return GenerationResult(image=None, error="cancelled: user returned", cancelled=True)

                with (
                    patch("aura.daemon.generate_ai_wallpaper_detailed", new=cancellable_gen),
                    patch("aura.daemon.is_session_locked", new=AsyncMock(return_value=False)),
                    patch("aura.daemon.is_on_ac_power", return_value=True),
                    patch("aura.daemon.local_idle_reason", new=AsyncMock(return_value=None)),
                    patch("aura.daemon.vet_candidates_batch", new=AsyncMock(return_value={})),
                    patch.object(daemon, "_has_ai_image_key", return_value=True),
                    patch.object(daemon, "_direct_ai_scene", new=AsyncMock(side_effect=_scene)),
                    patch.object(daemon.llm, "status", return_value={"vision_enabled": False}),
                ):
                    # 1. Trigger managed batch and cancel via ScreenSaver unlock signal
                    trig = daemon.handle_trigger_overnight()
                    self.assertTrue(trig["ok"])
                    self.assertTrue(trig["started"])
                    self.assertTrue(trig["overnight"]["running_managed"])
                    await asyncio.wait_for(render_started.wait(), timeout=5.0)
                    daemon._on_screensaver_active_changed(False)
                    self.assertTrue(daemon._overnight_cancel_event.is_set())
                    task = daemon._overnight_managed_task
                    assert task is not None
                    made = int(await asyncio.wait_for(task, timeout=5.0))
                    self.assertEqual(made, 0)
                    self.assertEqual(daemon._overnight_attempts, {})
                    self.assertEqual(daemon._ai_fail_streak, 0)

                    # 2. Explicit handle_cancel_overnight when idle returns cancelled=False
                    idle_cancel = daemon.handle_cancel_overnight()
                    self.assertEqual(idle_cancel, {"ok": True, "cancelled": False})

                    # 3. Explicit handle_cancel_overnight during active managed render returns cancelled=True
                    render_started.clear()
                    trig2 = daemon.handle_trigger_overnight()
                    self.assertTrue(trig2["ok"])
                    self.assertTrue(trig2["started"])
                    await asyncio.wait_for(render_started.wait(), timeout=5.0)
                    cancel_res = daemon.handle_cancel_overnight()
                    self.assertEqual(cancel_res, {"ok": True, "cancelled": True})
                    task2 = daemon._overnight_managed_task
                    if task2 is not None:
                        made2 = int(await asyncio.wait_for(task2, timeout=5.0))
                        self.assertEqual(made2, 0)
                    self.assertEqual(daemon._overnight_attempts, {})
                    self.assertEqual(daemon._ai_fail_streak, 0)

                    # 4. Screen unlock must NOT cancel user-initiated manual `run now` task
                    daemon._overnight_cancel_event.clear()
                    fake_manual = MagicMock()
                    fake_manual.done.return_value = False
                    daemon._overnight_manual_task = fake_manual
                    daemon._on_screensaver_active_changed(False)
                    self.assertFalse(daemon._overnight_cancel_event.is_set())
                    daemon._overnight_manual_task = None

                    # 5. HTTP endpoints /api/ai/overnight/trigger and /api/ai/overnight/cancel
                    import aiohttp

                    port = await daemon.start_http_api(host="127.0.0.1", port=0)
                    try:
                        render_started.clear()
                        async with aiohttp.ClientSession() as client:
                            async with client.post(
                                f"http://127.0.0.1:{port}/api/ai/overnight/trigger", json={}
                            ) as resp:
                                self.assertEqual(resp.status, 200)
                                data = await resp.json()
                                self.assertTrue(data["ok"])
                                self.assertTrue(data["started"])
                            await asyncio.wait_for(render_started.wait(), timeout=5.0)
                            async with client.post(
                                f"http://127.0.0.1:{port}/api/ai/overnight/cancel", json={}
                            ) as resp:
                                self.assertEqual(resp.status, 200)
                                cdata = await resp.json()
                                self.assertEqual(cdata, {"ok": True, "cancelled": True})
                            if daemon._overnight_managed_task is not None:
                                await asyncio.wait_for(daemon._overnight_managed_task, timeout=5.0)
                    finally:
                        if daemon._http_runner is not None:
                            await daemon._http_runner.cleanup()
                            daemon._http_runner = None

            asyncio.run(run_scenarios())
            daemon.db.close()


if __name__ == "__main__":
    unittest.main()
