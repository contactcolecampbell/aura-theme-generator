"""Unit tests for solar phase evaluation, org.kde.NightTime decoding, and NOAA fallback."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from aura.solar import (
    SolarPeriod,
    _parse_iso6709_coords,
    compute_noaa_schedule,
    evaluate_solar_state,
    is_dummy_nighttime_schedule,
    parse_nighttime_schedule,
)


class _DummyVariant:
    def __init__(self, value):
        self.value = value


class TestSolar(unittest.TestCase):
    def test_parse_nighttime_schedule(self) -> None:
        # Matches verified org.kde.NightTime D-Bus wire payload
        raw = (
            "dynamic",
            _DummyVariant(
                [
                    (1795968000000, 1795946400000, 1795948200000, 1795989600000, 1795991400000),
                    (1796054400000, 1796032800000, 1796034600000, 1796076000000, 1796077800000),
                ]
            ),
        )
        periods = parse_nighttime_schedule(raw)
        self.assertEqual(len(periods), 2)
        self.assertEqual(periods[0].morning_start_ms, 1795946400000)

    def test_four_solar_phases_and_dark_light_switches(self) -> None:
        p0 = SolarPeriod(
            noon_ms=1_000_000_000,
            morning_start_ms=1_000_000_000 - 6 * 3600 * 1000,
            morning_end_ms=1_000_000_000 - 5 * 3600 * 1000,
            evening_start_ms=1_000_000_000 + 5 * 3600 * 1000,
            evening_end_ms=1_000_000_000 + 6 * 3600 * 1000,
        )
        p1 = SolarPeriod(
            noon_ms=p0.noon_ms + 24 * 3600 * 1000,
            morning_start_ms=p0.morning_start_ms + 24 * 3600 * 1000,
            morning_end_ms=p0.morning_end_ms + 24 * 3600 * 1000,
            evening_start_ms=p0.evening_start_ms + 24 * 3600 * 1000,
            evening_end_ms=p0.evening_end_ms + 24 * 3600 * 1000,
        )

        # Early dawn (before sunrise midpoint) -> dawn + dark
        s_dawn_early = evaluate_solar_state(
            [p0, p1], now=(p0.morning_start_ms + 10 * 60 * 1000) / 1000.0
        )
        self.assertEqual(s_dawn_early.phase, "dawn")
        self.assertTrue(s_dawn_early.is_dark)

        # Late dawn (after sunrise midpoint) -> dawn + light
        s_dawn_late = evaluate_solar_state(
            [p0, p1], now=(p0.morning_end_ms - 10 * 60 * 1000) / 1000.0
        )
        self.assertEqual(s_dawn_late.phase, "dawn")
        self.assertFalse(s_dawn_late.is_dark)

        # Noon -> day + light
        s_day = evaluate_solar_state([p0, p1], now=p0.noon_ms / 1000.0)
        self.assertEqual(s_day.phase, "day")
        self.assertFalse(s_day.is_dark)
        self.assertAlmostEqual(s_day.next_transition_at, p0.sunset_switch_s)

        # Late dusk -> dusk + dark
        s_dusk = evaluate_solar_state(
            [p0, p1], now=(p0.evening_end_ms - 10 * 60 * 1000) / 1000.0
        )
        self.assertEqual(s_dusk.phase, "dusk")
        self.assertTrue(s_dusk.is_dark)

        # Night -> night + dark, next transition points to next sunrise
        s_night = evaluate_solar_state(
            [p0, p1], now=(p0.evening_end_ms + 3600 * 1000) / 1000.0
        )
        self.assertEqual(s_night.phase, "night")
        self.assertTrue(s_night.is_dark)
        self.assertAlmostEqual(s_night.next_transition_at, p1.sunrise_switch_s)

        # Manual overrides
        self.assertFalse(evaluate_solar_state([p0, p1], solar_mode="light").is_dark)
        self.assertTrue(evaluate_solar_state([p0, p1], solar_mode="dark").is_dark)

    def test_noaa_fallback_schedule(self) -> None:
        dt = datetime(2026, 6, 21, 12, 0, tzinfo=timezone.utc)
        periods = compute_noaa_schedule(43.65, -79.38, ref_dt=dt, days=2)
        self.assertEqual(len(periods), 3)
        for p in periods:
            self.assertLess(p.morning_start_ms, p.morning_end_ms)
            self.assertLess(p.morning_end_ms, p.evening_start_ms)
            self.assertLess(p.evening_start_ms, p.evening_end_ms)
        self.assertFalse(is_dummy_nighttime_schedule(periods))

    def test_dummy_nighttime_schedule_and_iso6709_coords(self) -> None:
        self.assertEqual(_parse_iso6709_coords("+4439-06336"), (44.65, -63.6))
        self.assertIsNone(_parse_iso6709_coords("invalid"))

        # Simulate unconfigured knighttimed 06:00/18:00 local schedule across 3 days
        base_local = datetime(2026, 12, 2, 0, 0).astimezone()
        dummy_periods = []
        for day_off in range(3):
            day = base_local.replace(day=base_local.day + day_off)
            noon = day.replace(hour=12, minute=0, second=0)
            morn_s = day.replace(hour=6, minute=0, second=0)
            morn_e = day.replace(hour=6, minute=30, second=0)
            eve_s = day.replace(hour=18, minute=0, second=0)
            eve_e = day.replace(hour=18, minute=30, second=0)
            dummy_periods.append(
                SolarPeriod(
                    noon_ms=int(noon.timestamp() * 1000),
                    morning_start_ms=int(morn_s.timestamp() * 1000),
                    morning_end_ms=int(morn_e.timestamp() * 1000),
                    evening_start_ms=int(eve_s.timestamp() * 1000),
                    evening_end_ms=int(eve_e.timestamp() * 1000),
                )
            )
        self.assertTrue(is_dummy_nighttime_schedule(dummy_periods))


if __name__ == "__main__":
    unittest.main()
