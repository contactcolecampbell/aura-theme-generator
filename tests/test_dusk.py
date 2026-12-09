"""The light/dark switch waits for a good moment, and colours soften on both sides of it."""

from __future__ import annotations

import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aura import daemon as daemon_mod
from aura.dusk import BUSY_CAP_S, GRACE_S, LEAD_S, SETTLE_S, PolarityGate, soften
from aura.imaging import ImageFeatures
from aura.palette import generate_palette, rgb255_to_oklch
from aura.solar import PHASE_LUMA_RANGES, SolarState

SUNSET = 1_000_000.0


def _evening_gate(now: float) -> PolarityGate:
    """A gate showing light, having seen the sun still up with sunset ahead."""
    gate = PolarityGate()
    gate.observe(now, False, SUNSET)
    return gate


class TestPolarityGate(unittest.TestCase):
    def test_nothing_happens_long_before_sunset(self) -> None:
        gate = _evening_gate(SUNSET - LEAD_S - 60)
        self.assertIsNone(gate.target(SUNSET - LEAD_S - 60))
        self.assertFalse(gate.should_switch(SUNSET - LEAD_S - 60, "away"))

    def test_quiet_moment_just_before_sunset_switches_early_and_stays(self) -> None:
        now = SUNSET - 300
        gate = _evening_gate(now)
        self.assertFalse(gate.should_switch(now, "active"))
        self.assertTrue(gate.should_switch(now, "idle"))
        self.assertTrue(gate.commit(now))
        gate.observe(now + 10, False, SUNSET)  # sun still up
        self.assertTrue(gate.applied_dark)
        self.assertIsNone(gate.target(now + 10))
        gate.observe(SUNSET + 1, True, SUNSET + 40_000)
        self.assertTrue(gate.applied_dark)
        self.assertIsNone(gate.target(SUNSET + 1))

    def test_active_use_holds_for_the_grace_period(self) -> None:
        gate = _evening_gate(SUNSET - 60)
        gate.observe(SUNSET + 5, True, SUNSET + 40_000)
        self.assertFalse(gate.applied_dark)
        self.assertFalse(gate.should_switch(SUNSET + GRACE_S - 1, "active"))
        self.assertTrue(gate.should_switch(SUNSET + GRACE_S, "active"))
        self.assertFalse(gate.should_switch(SUNSET + GRACE_S, "busy"))
        self.assertTrue(gate.should_switch(SUNSET + BUSY_CAP_S, "busy"))
        self.assertFalse(gate.should_switch(SUNSET + 10 * BUSY_CAP_S, "game"))
        self.assertTrue(gate.should_switch(SUNSET + 5, "video"))

    def test_sleeping_through_sunset_is_overdue_on_wake(self) -> None:
        gate = _evening_gate(SUNSET - 3600)
        woke = SUNSET + 3 * 3600
        gate.observe(woke, True, SUNSET + 40_000)
        self.assertTrue(gate.should_switch(woke, "active"))

    def test_softening_ramps_in_holds_and_settles(self) -> None:
        gate = _evening_gate(SUNSET - LEAD_S)
        self.assertAlmostEqual(gate.soften_amount(SUNSET - LEAD_S), 0.0)
        self.assertAlmostEqual(gate.soften_amount(SUNSET - LEAD_S / 2), 0.5)
        gate.observe(SUNSET + 60, True, SUNSET + 40_000)
        self.assertEqual(gate.soften_amount(SUNSET + 60), 1.0)
        gate.commit(SUNSET + 60)
        self.assertEqual(gate.soften_amount(SUNSET + 60), 1.0)
        self.assertAlmostEqual(gate.soften_amount(SUNSET + 60 + SETTLE_S / 2), 0.5)
        self.assertEqual(gate.soften_amount(SUNSET + 60 + SETTLE_S), 0.0)

    def test_state_survives_a_restart(self) -> None:
        gate = _evening_gate(SUNSET - 60)
        self.assertEqual(PolarityGate.from_json(gate.to_json()), gate)
        self.assertEqual(PolarityGate.from_json("not json"), PolarityGate())

    def test_soften_moves_backgrounds_toward_the_other_side(self) -> None:
        feats = ImageFeatures(mean_luma=0.3, saturation=0.4, busyness=0.3,
                              dominant_hue_deg=80.0, accent_hue_deg=80.0, accent_chroma=0.1,
                              swatches_hex=["#806000"], p90_luma=0.6, width=100, height=60, phash=1)
        for is_dark, sign in ((False, -1), (True, 1)):
            palette = generate_palette(feats, is_dark=is_dark)
            soft = soften(palette, 1.0)
            before = rgb255_to_oklch(palette.window_bg)[0]
            after = rgb255_to_oklch(soft.window_bg)[0]
            self.assertGreater((after - before) * sign, 0.05)
            self.assertEqual(soft.accent_bg, palette.accent_bg)
            self.assertIs(soften(palette, 0.0), palette)


def _sun(is_dark: bool, next_flip: float) -> SolarState:
    phase = "dusk"
    return SolarState(
        phase=phase, is_dark=is_dark, target_luma_range=PHASE_LUMA_RANGES[phase],
        next_transition_at=next_flip, next_transition_label="", source="test",
    )


class TestDaemonSwitch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.env = patch.dict(os.environ, {
            "AURA_CONFIG_DIR": str(root / "config"), "AURA_DATA_DIR": str(root / "data"),
            "AURA_CACHE_DIR": str(root / "cache"), "HOME": str(root),
        })
        self.env.start()
        self.daemon = daemon_mod.AuraDaemon()
        self.daemon.config.solar_mode = "auto"
        self.now = SUNSET - 60
        self.clock = patch.object(daemon_mod.time, "time", lambda: self.now)
        self.clock.start()
        self.sun = _sun(False, SUNSET)
        self.daemon.solar.current_state = lambda **_: self.sun
        self.daemon.rotate_now = AsyncMock(return_value={"ok": True})
        self.daemon._refresh_softening = AsyncMock()
        self.daemon._idle_watch.start = lambda: None

    async def asyncTearDown(self) -> None:
        self.clock.stop()
        self.daemon.db.close()
        self.env.stop()
        self.tmp.cleanup()

    async def test_holds_light_after_sunset_until_idle(self) -> None:
        self.daemon._current_moment = AsyncMock(return_value="active")
        await self.daemon._dusk_step()
        self.now, self.sun = SUNSET + 120, _sun(True, SUNSET + 40_000)
        await self.daemon._dusk_step()
        self.assertFalse(self.daemon._effective_solar_state().is_dark)
        self.daemon.rotate_now.assert_not_awaited()

        self.daemon._current_moment = AsyncMock(return_value="idle")
        await self.daemon._dusk_step()
        self.assertTrue(self.daemon._effective_solar_state().is_dark)
        self.assertTrue(self.daemon._last_solar_is_dark)
        self.daemon.rotate_now.assert_awaited_once_with(skipped_early=False, gentle=True)
        self.assertFalse(self.daemon._flip_fade)

    async def test_next_brings_an_overdue_switch_but_other_rotations_do_not(self) -> None:
        self.daemon._effective_solar_state()
        self.now, self.sun = SUNSET + 120, _sun(True, SUNSET + 40_000)
        self.assertFalse(self.daemon._effective_solar_state().is_dark)
        await self.daemon.next_by_user()
        self.assertTrue(self.daemon._effective_solar_state().is_dark)

    async def test_flip_starts_t3_fade_before_kde_changes(self) -> None:
        calls = []
        async def fake_sleep(seconds: float) -> None:
            calls.append(("wait", seconds))
        async def fake_apply(palette, **kwargs):
            calls.append(("kde", kwargs["sync_t3"]))
            return "B"
        self.daemon.config.sync_t3 = True
        self.daemon._flip_fade = True
        feats = ImageFeatures(mean_luma=0.1, saturation=0.4, busyness=0.3, dominant_hue_deg=80.0,
                              accent_hue_deg=80.0, accent_chroma=0.1, swatches_hex=["#806000"],
                              p90_luma=0.3, width=100, height=60, phash=1)
        with patch.object(daemon_mod, "write_t3_theme",
                          lambda *a, **k: calls.append(("t3", k["flip"], k["transition_ms"]))), \
             patch.object(daemon_mod, "apply_color_scheme", fake_apply), \
             patch.object(daemon_mod.asyncio, "sleep", fake_sleep), \
             patch.object(self.daemon.db, "update_wallpaper_analysis"):
            await self.daemon._apply_palette_object(
                generate_palette(feats, is_dark=True), self.sun, {"id": 1}, Path("/x.jpg"))
        self.assertEqual(calls[:3], [("t3", True, 15000), ("wait", 7.5), ("kde", False)])

    async def test_manual_mode_applies_at_once(self) -> None:
        self.daemon._effective_solar_state()
        self.daemon.config.solar_mode = "dark"
        self.sun = _sun(True, SUNSET + 40_000)
        self.assertTrue(self.daemon._effective_solar_state().is_dark)
        self.daemon.config.solar_mode = "auto"
        self.assertTrue(self.daemon._effective_solar_state().is_dark)


if __name__ == "__main__":
    unittest.main()
