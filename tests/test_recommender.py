"""Unit tests for replay math, cooldown floors, Favorites theme, Discover theme, and bans."""

from __future__ import annotations

import random
import tempfile
import unittest
from pathlib import Path

from aura.config import AuraConfig
from aura.db import AuraDB
from aura.recommender import (
    compute_favorite_weight,
    compute_replay_probability,
    select_next_wallpaper,
)
from aura.solar import SolarState


class TestRecommender(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = AuraDB(Path(self.tmp.name) / "state.db")
        self.cfg = AuraConfig()
        self.day_state = SolarState(
            phase="day",
            is_dark=False,
            target_luma_range=(0.38, 0.88),
            next_transition_at=None,
            next_transition_label="Sunset 18:00",
            source="test",
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_replay_probability_and_upvote_weights(self) -> None:
        self.assertEqual(compute_replay_probability(0, p_max=0.35, k=6.0), 0.0)
        for n in (1, 3, 6, 15, 50, 200):
            p = compute_replay_probability(n, p_max=0.35, k=6.0)
            self.assertGreater(p, 0.0)
            self.assertLessEqual(p, 0.35)

        w1 = compute_favorite_weight(1, 200.0)
        w2 = compute_favorite_weight(2, 200.0)
        w5 = compute_favorite_weight(5, 200.0)
        w20 = compute_favorite_weight(20, 200.0)
        self.assertLess(w1, w2)
        self.assertLess(w2, w5)
        self.assertLess(w5, w20)
        # Sublinear: 20 upvotes is less than 4x 1 upvote
        self.assertLess(w20 / w1, 4.0)

        # Under 48h cooldown floor -> weight is strictly 0.0 when cooldown enforced
        self.assertEqual(compute_favorite_weight(10, 47.9, enforce_cooldown=True), 0.0)

    def test_custom_theme_enforces_hard_cooldown_and_no_back_to_back_replays(self) -> None:
        theme = self.db.get_active_theme()
        now = 1_000_000.0

        # Create a favorite shown recently (only 5h ago, seq gap 2)
        fav = self.db.upsert_wallpaper(
            source="wallhaven", external_id="fav1", url_full="https://x/f1.jpg", mean_luma=0.6
        )
        self.db.link_wallpaper_theme(fav["id"], theme["id"], "day", 1.5)
        seq_f = self.db.record_show(fav["id"], theme["id"], "day", now=now - 5 * 3600)
        self.db.record_upvote(fav["id"], theme["id"], "day", current_seq=seq_f, now=now - 5 * 3600)

        # Create fresh queued wallpaper
        fresh = self.db.upsert_wallpaper(
            source="wallhaven", external_id="fresh1", url_full="https://x/q1.jpg", mean_luma=0.6
        )
        self.db.link_wallpaper_theme(fresh["id"], theme["id"], "day", 1.2)

        # Must pick fresh because fav is inside 48h & 18-seq cooldown
        dec = select_next_wallpaper(self.db, theme, self.day_state, self.cfg, now=now, rng=random.Random(1))
        self.assertFalse(dec.was_replay)
        self.assertEqual(dec.wallpaper["id"], fresh["id"])

        # Advance 20 shows & 72h -> fav becomes eligible, and with enough repeats over rng seeds can replay
        for i in range(20):
            other = self.db.upsert_wallpaper(
                source="openverse", external_id=f"pad{i}", url_full=f"https://x/p{i}.jpg"
            )
            self.db.record_show(other["id"], theme["id"], "day", now=now + i)

        future = now + 72 * 3600
        # Ensure fresh candidate exists and previous show was NOT a replay
        fresh2 = self.db.upsert_wallpaper(
            source="openverse", external_id="fresh2", url_full="https://x/q2.jpg", mean_luma=0.6
        )
        self.db.link_wallpaper_theme(fresh2["id"], theme["id"], "day", 1.2)

        replays = 0
        for seed in range(200):
            d = select_next_wallpaper(self.db, theme, self.day_state, self.cfg, now=future, rng=random.Random(seed))
            if d.was_replay:
                replays += 1
                self.assertEqual(d.wallpaper["id"], fav["id"])
        self.assertGreater(replays, 0)
        self.assertLess(replays, 45)  # bounded <= p_max (~5% for N=1)

        # Now mark last history entry as a replay -> back-to-back replay must be blocked
        self.db.record_show(fav["id"], theme["id"], "day", was_replay=True, now=future)
        # Re-age fav in history? Actually fav now has recent last_shown_at too; test with second eligible fav
        fav2 = self.db.upsert_wallpaper(
            source="wallhaven", external_id="fav2", url_full="https://x/f2.jpg", mean_luma=0.6
        )
        self.db.link_wallpaper_theme(fav2["id"], theme["id"], "day", 1.5)
        seq_f2 = self.db.record_show(fav2["id"], theme["id"], "day", now=now - 10)
        self.db.record_upvote(fav2["id"], theme["id"], "day", current_seq=seq_f2, now=now - 10)
        # Last history entry is still a replay? Insert replay as latest entry:
        self.db.record_show(fav["id"], theme["id"], "day", was_replay=True, now=future + 10)
        dec_no_b2b = select_next_wallpaper(
            self.db, theme, self.day_state, self.cfg, now=future + 20, rng=random.Random(0)
        )
        self.assertFalse(dec_no_b2b.was_replay)
        self.assertEqual(dec_no_b2b.wallpaper["id"], fresh2["id"])

    def test_favorites_theme_cycles_only_favorites(self) -> None:
        fav_theme = self.db.activate_theme_by_slug_or_id("favorites")
        assert fav_theme is not None
        now = 1_000_000.0

        # With 0 favorites -> returns None ('no_favorites')
        empty_dec = select_next_wallpaper(self.db, fav_theme, self.day_state, self.cfg, now=now)
        self.assertIsNone(empty_dec.wallpaper)
        self.assertEqual(empty_dec.reason, "no_favorites")

        # Add 1 queued non-favorite and 2 favorites across other themes
        custom = self.db.get_theme("mountains")
        assert custom is not None
        non_fav = self.db.upsert_wallpaper(
            source="wallhaven", external_id="nf", url_full="https://x/nf.jpg", mean_luma=0.6
        )
        self.db.link_wallpaper_theme(non_fav["id"], custom["id"], "day", 2.0)

        fav1 = self.db.upsert_wallpaper(
            source="wallhaven", external_id="f1", url_full="https://x/f1.jpg", mean_luma=0.6
        )
        fav2 = self.db.upsert_wallpaper(
            source="openverse", external_id="f2", url_full="https://x/f2.jpg", mean_luma=0.55
        )
        self.db.link_wallpaper_theme(fav1["id"], custom["id"], "day", 1.0)
        self.db.link_wallpaper_theme(fav2["id"], custom["id"], "day", 1.0)

        s1 = self.db.record_show(fav1["id"], custom["id"], "day", now=now - 100)
        self.db.record_upvote(fav1["id"], custom["id"], "day", current_seq=s1, now=now - 100)
        s2 = self.db.record_show(fav2["id"], custom["id"], "day", now=now - 50)
        self.db.record_upvote(fav2["id"], custom["id"], "day", current_seq=s2, now=now - 50)

        for seed in range(20):
            dec = select_next_wallpaper(
                self.db, fav_theme, self.day_state, self.cfg, now=now, rng=random.Random(seed)
            )
            self.assertIsNotNone(dec.wallpaper)
            self.assertEqual(dec.wallpaper["status"], "favorite")
            self.assertNotEqual(dec.wallpaper["id"], non_fav["id"])

    def test_discover_theme_never_replays_seen_or_banned(self) -> None:
        discover = self.db.activate_theme_by_slug_or_id("discover")
        assert discover is not None
        now = 1_000_000.0

        # Seed a favorite + a previously shown wallpaper + a banned wallpaper
        fav = self.db.upsert_wallpaper(
            source="wallhaven",
            external_id="fav_a",
            url_full="https://x/fa.jpg",
            phash=0x1111222233334444,
            mean_luma=0.6,
            tags=["alpine", "mist"],
        )
        s1 = self.db.record_show(fav["id"], discover["id"], "day", now=now - 500)
        self.db.record_upvote(fav["id"], discover["id"], "day", current_seq=s1, now=now - 500)
        # Even if mistakenly linked to discover, fav must never be picked by Discover
        self.db.link_wallpaper_theme(fav["id"], discover["id"], "day", 9.9)

        banned = self.db.upsert_wallpaper(
            source="wallhaven",
            external_id="ban_b",
            url_full="https://x/bb.jpg",
            phash=0x8888777766665555,
            mean_luma=0.6,
        )
        self.db.record_downvote(banned["id"], discover["id"], "day", reason="bad")
        self.db.link_wallpaper_theme(banned["id"], discover["id"], "day", 9.9)

        # Near-duplicate pHash of fav -> must also be excluded from Discover!
        near_dup_queued = self.db.upsert_wallpaper(
            source="openverse",
            external_id="dup_c",
            url_full="https://x/dc.jpg",
            phash=0x1111222233334445,  # Hamming 1 from fav!
            mean_luma=0.6,
        )
        self.db.link_wallpaper_theme(near_dup_queued["id"], discover["id"], "day", 5.0)

        # Genuinely new candidate aligned with favorite tags
        brand_new = self.db.upsert_wallpaper(
            source="openverse",
            external_id="new_d",
            url_full="https://x/nd.jpg",
            phash=0xF0E0D0C0B0A09080,
            mean_luma=0.58,
            width=2560,
            height=1600,
            tags=["alpine", "mist", "glacier"],
            title="Misty alpine valley",
        )
        self.db.link_wallpaper_theme(brand_new["id"], discover["id"], "day", 1.5)

        dec = select_next_wallpaper(
            self.db, discover, self.day_state, self.cfg, now=now, rng=random.Random(3)
        )
        self.assertIsNotNone(dec.wallpaper)
        self.assertFalse(dec.was_replay)
        self.assertEqual(dec.wallpaper["id"], brand_new["id"])

    def test_night_day_strict_luma_filtering(self) -> None:
        theme = self.db.get_active_theme()
        now = 1_000_000.0
        night_state = SolarState(
            phase="night",
            is_dark=True,
            target_luma_range=(0.008, 0.14),
            next_transition_at=None,
            next_transition_label="Sunrise 07:30",
            source="test",
        )
        bright_day = self.db.upsert_wallpaper(
            source="wikimedia",
            external_id="day1",
            url_full="https://x/day1.jpg",
            mean_luma=0.35,
            palette={"p90_luma": 0.60},
        )
        dark_night = self.db.upsert_wallpaper(
            source="wallhaven",
            external_id="night1",
            url_full="https://x/night1.jpg",
            mean_luma=0.06,
            palette={"p90_luma": 0.16},
        )
        # Even if bright_day was erroneously linked with a higher score to night,
        # night mode must skip it and select dark_night.
        self.db.link_wallpaper_theme(bright_day["id"], theme["id"], "night", 9.5)
        self.db.link_wallpaper_theme(dark_night["id"], theme["id"], "night", 1.2)
        self.db.link_wallpaper_theme(bright_day["id"], theme["id"], "day", 1.2)
        self.db.link_wallpaper_theme(dark_night["id"], theme["id"], "day", 9.5)

        dec_night = select_next_wallpaper(
            self.db, theme, night_state, self.cfg, now=now, rng=random.Random(0)
        )
        self.assertIsNotNone(dec_night.wallpaper)
        self.assertEqual(dec_night.wallpaper["id"], dark_night["id"])

        dec_day = select_next_wallpaper(
            self.db, theme, self.day_state, self.cfg, now=now, rng=random.Random(0)
        )
        self.assertIsNotNone(dec_day.wallpaper)
        self.assertEqual(dec_day.wallpaper["id"], bright_day["id"])

    def test_twilight_prefers_dusk_and_falls_back_gracefully(self) -> None:
        theme = self.db.get_active_theme()
        now = 1_000_000.0
        dusk_state = SolarState(
            phase="dusk",
            is_dark=False,
            target_luma_range=(0.03, 0.28),
            next_transition_at=None,
            next_transition_label="Dark 17:00",
            source="test",
        )
        night_state = SolarState(
            phase="night",
            is_dark=True,
            target_luma_range=(0.008, 0.14),
            next_transition_at=None,
            next_transition_label="Sunrise 07:30",
            source="test",
        )
        sunset_wp = self.db.upsert_wallpaper(
            source="unsplash",
            external_id="dusk_1",
            url_full="https://x/dusk1.jpg",
            mean_luma=0.14,
            palette={"p90_luma": 0.28},
        )
        self.db.link_wallpaper_theme(sunset_wp["id"], theme["id"], "dusk", 1.5)

        dec_dusk = select_next_wallpaper(
            self.db, theme, dusk_state, self.cfg, now=now, rng=random.Random(0)
        )
        self.assertIsNotNone(dec_dusk.wallpaper)
        self.assertEqual(dec_dusk.wallpaper["id"], sunset_wp["id"])

        # Clear and leave only a brighter day photo; allow_luma_fallback=False returns None (prompts fetch),
        # while allow_luma_fallback=True selects closest available rather than starving the theme
        self.db.clear_theme_queue(theme["id"])
        bright_only = self.db.upsert_wallpaper(
            source="unsplash",
            external_id="day_only",
            url_full="https://x/day_only.jpg",
            mean_luma=0.35,
            palette={"p90_luma": 0.60},
        )
        self.db.link_wallpaper_theme(bright_only["id"], theme["id"], "day", 1.2)
        strict_empty = select_next_wallpaper(
            self.db, theme, night_state, self.cfg, now=now, allow_luma_fallback=False
        )
        self.assertIsNone(strict_empty.wallpaper)

        graceful = select_next_wallpaper(
            self.db, theme, night_state, self.cfg, now=now, allow_luma_fallback=True
        )
        self.assertIsNotNone(graceful.wallpaper)
        self.assertEqual(graceful.wallpaper["id"], bright_only["id"])
        self.assertEqual(graceful.reason, "theme_fallback")

    def _mix_case(self, ratio: float, shown: list[str], *, photos: int = 3, ais: int = 3) -> list[bool]:
        """Select repeatedly from a pool of queued photos and AI wallpapers after `shown` history."""
        theme = self.db.get_active_theme()
        self.cfg.ai_wallpapers_enabled = True
        self.cfg.ai_wallpaper_ratio = ratio
        now = 1_000_000.0
        for i, src in enumerate(shown):
            wp = self.db.upsert_wallpaper(
                source=src, external_id=f"old{i}", url_full=f"https://x/o{i}.jpg", mean_luma=0.6
            )
            self.db.record_show(wp["id"], theme["id"], "day", now=now - 3600 + i)
        for kind, count in (("unsplash", photos), ("ai_gen", ais)):
            for i in range(count):
                wp = self.db.upsert_wallpaper(
                    source=kind, external_id=f"{kind}{i}", url_full=f"https://x/{kind}{i}.jpg", mean_luma=0.6
                )
                # AI scores higher, so only the cap keeps photos in the rotation.
                self.db.link_wallpaper_theme(wp["id"], theme["id"], "day", 2.0 if kind == "ai_gen" else 1.0)
        picks: list[bool] = []
        for seed in range(photos + ais):
            dec = select_next_wallpaper(
                self.db, theme, self.day_state, self.cfg, now=now, rng=random.Random(seed)
            )
            if dec.wallpaper is None:
                break
            picks.append(dec.wallpaper["source"] == "ai_gen")
            self.db.record_show(dec.wallpaper["id"], theme["id"], "day", now=now + len(picks))
        return picks

    def test_ai_ratio_caps_share_of_shown_wallpapers(self) -> None:
        picks = self._mix_case(0.25, [], photos=6, ais=3)[:6]  # the 6 photos last this long
        self.assertEqual(len(picks), 6)
        self.assertGreaterEqual(sum(picks), 1)  # AI is not starved either
        for n in range(1, len(picks) + 1):
            self.assertLessEqual(sum(picks[:n]) / n, 0.25 + 1e-9)

    def test_ai_ratio_zero_shows_photos_first_and_hundred_removes_limit(self) -> None:
        self.assertFalse(any(self._mix_case(0.0, [])[:3]))
        self.tearDown()
        self.setUp()
        picks = self._mix_case(1.0, ["ai_gen"] * 20)
        self.assertTrue(picks[0])  # no cap: the higher-scoring AI wallpaper wins

    def test_ai_ratio_still_shows_ai_when_no_photo_is_left(self) -> None:
        picks = self._mix_case(0.0, [], photos=0, ais=2)
        self.assertEqual(picks, [True, True])


if __name__ == "__main__":
    unittest.main()
