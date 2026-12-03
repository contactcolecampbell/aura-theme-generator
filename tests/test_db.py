"""Unit tests for Aura SQLite state store, bans, upvote caps, and theme CRUD."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aura.db import AuraDB, hamming_distance64, to_signed_int64, to_unsigned_int64


class TestAuraDB(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = AuraDB(Path(self.tmp.name) / "state.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_seeded_themes_and_protection(self) -> None:
        themes = self.db.list_themes()
        slugs = {t["slug"] for t in themes}
        self.assertIn("favorites", slugs)
        self.assertIn("discover", slugs)
        self.assertIn("mountains", slugs)
        self.assertEqual(self.db.get_active_theme()["slug"], "mountains")

        # Built-in themes cannot be deleted
        self.assertFalse(self.db.delete_custom_theme("favorites"))
        self.assertFalse(self.db.delete_custom_theme("discover"))

        # Custom theme creation, activation, and deletion
        ski, created = self.db.create_or_activate_theme("alpine skiing")
        self.assertTrue(created)
        self.assertEqual(ski["kind"], "custom")
        self.assertTrue(ski["is_active"])
        self.assertEqual(self.db.get_active_theme()["slug"], ski["slug"])

        self.assertTrue(self.db.delete_custom_theme(ski["slug"]))
        self.assertIsNone(self.db.get_theme(ski["slug"]))

    def test_upvote_capped_to_one_per_appearance(self) -> None:
        theme = self.db.get_active_theme()
        wp = self.db.upsert_wallpaper(
            source="wallhaven",
            external_id="abc123",
            url_full="https://example.com/a.jpg",
            phash=0xF0F0F0F0F0F0F0F0,
            width=2560,
            height=1600,
        )
        seq1 = self.db.record_show(wp["id"], theme["id"], "day", now=1000.0)
        counted1, count1 = self.db.record_upvote(
            wp["id"], theme["id"], "day", reason="", favorite_path="/tmp/fav.jpg", current_seq=seq1, now=1001.0
        )
        self.assertTrue(counted1)
        self.assertEqual(count1, 1)

        # Second upvote during same appearance adds reason without inflating upvote count
        counted2, count2 = self.db.record_upvote(
            wp["id"],
            theme["id"],
            "day",
            reason="crisp alpine light",
            favorite_path="/tmp/fav.jpg",
            current_seq=seq1,
            now=1005.0,
        )
        self.assertFalse(counted2)
        self.assertEqual(count2, 1)
        events = self.db.get_recent_feedback(theme["id"])
        self.assertEqual(events[0]["reason_text"], "crisp alpine light")

        # Next appearance allows incrementing upvotes
        seq2 = self.db.record_show(wp["id"], theme["id"], "day", was_replay=True, now=200000.0)
        counted3, count3 = self.db.record_upvote(
            wp["id"], theme["id"], "day", reason="", current_seq=seq2, now=200010.0
        )
        self.assertTrue(counted3)
        self.assertEqual(count3, 2)

    def test_downvote_bans_id_and_phash_even_if_prior_favorite(self) -> None:
        theme = self.db.get_active_theme()
        raw_phash = 0xAABBCCDDEEFF0011
        wp = self.db.upsert_wallpaper(
            source="openverse",
            external_id="ov999",
            url_full="https://example.com/ov.jpg",
            phash=raw_phash,
        )
        seq = self.db.record_show(wp["id"], theme["id"], "night", now=100.0)
        self.db.record_upvote(
            wp["id"], theme["id"], "night", favorite_path="/tmp/x.jpg", current_seq=seq
        )
        self.assertEqual(self.db.count_favorites(), 1)

        self.db.record_downvote(wp["id"], theme["id"], "night", reason="too cluttered")
        refreshed = self.db.get_wallpaper(wp["id"])
        assert refreshed is not None
        self.assertEqual(refreshed["status"], "banned")
        self.assertIsNone(refreshed["favorite_path"])
        self.assertEqual(self.db.count_favorites(), 0)
        self.assertTrue(self.db.is_external_banned("openverse", "ov999"))

        # Exact and near-duplicate pHash (Hamming distance 3 <= 6) both banned
        near_phash = raw_phash ^ 0b1011
        self.assertEqual(hamming_distance64(raw_phash, near_phash), 3)
        self.assertTrue(self.db.is_phash_banned(raw_phash, max_hamming=6))
        self.assertTrue(self.db.is_phash_banned(near_phash, max_hamming=6))

        # Far pHash is not banned
        far_phash = raw_phash ^ 0xFFFFFFFF00000000
        self.assertFalse(self.db.is_phash_banned(far_phash, max_hamming=6))

        # Signed/unsigned int64 round-trip
        self.assertEqual(to_unsigned_int64(to_signed_int64(0xFFFFFFFFFFFFFFAA)), 0xFFFFFFFFFFFFFFAA)

    def test_clear_theme_queue_preserves_favorites_and_bans(self) -> None:
        theme = self.db.get_active_theme()
        q1 = self.db.upsert_wallpaper(source="wallhaven", external_id="q1", url_full="https://x/q1.jpg")
        fav = self.db.upsert_wallpaper(source="wallhaven", external_id="f1", url_full="https://x/f1.jpg")
        ban = self.db.upsert_wallpaper(source="wallhaven", external_id="b1", url_full="https://x/b1.jpg")

        self.db.link_wallpaper_theme(q1["id"], theme["id"], "night", 1.0)
        self.db.link_wallpaper_theme(fav["id"], theme["id"], "night", 1.0)
        self.db.link_wallpaper_theme(ban["id"], theme["id"], "night", 1.0)

        seq = self.db.record_show(fav["id"], theme["id"], "night")
        self.db.record_upvote(fav["id"], theme["id"], "night", current_seq=seq)
        self.db.record_downvote(ban["id"], theme["id"], "night")

        removed = self.db.clear_theme_queue(theme["id"])
        self.assertEqual(removed, 1)
        self.assertEqual(self.db.get_queued_candidates(theme["id"], "night"), [])
        self.assertEqual(self.db.count_favorites(), 1)
        self.assertTrue(self.db.is_external_banned("wallhaven", "b1"))

    def test_chat_messages_pagination_and_rejected(self) -> None:
        theme = self.db.get_active_theme()
        u = self.db.add_chat_message(theme["id"], "user", "more snow peaks")
        a = self.db.add_chat_message(
            theme["id"],
            "assistant",
            "Updated picks",
            picks=[{"id": 1, "title": "Alps", "source": "wallhaven"}],
            action="refresh_picks",
            provider="gemini",
        )
        self.assertEqual(u["role"], "user")
        self.assertEqual(a["provider"], "gemini")

        msgs = self.db.get_chat_messages(theme["id"], limit=10)
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[1]["picks"][0]["title"], "Alps")

        self.assertEqual(self.db.get_search_page(theme["id"], "day"), 1)
        self.assertEqual(self.db.bump_search_page(theme["id"], "day", max_page=3), 2)
        self.assertEqual(self.db.bump_search_page(theme["id"], "day", max_page=3), 3)
        self.assertEqual(self.db.bump_search_page(theme["id"], "day", max_page=3), 1)
        self.db.bump_search_page(theme["id"], "day", max_page=3)
        self.db.reset_search_page(theme["id"])
        self.assertEqual(self.db.get_search_page(theme["id"], "day"), 1)

        wp = self.db.upsert_wallpaper(
            source="wikimedia", external_id="rej1", url_full="https://x/rej.jpg", phash=0x12345678
        )
        self.db.set_wallpaper_rejected(wp["id"])
        self.assertTrue(self.db.is_external_banned("wikimedia", "rej1"))
        self.assertFalse(self.db.is_phash_banned(0x12345678, max_hamming=6))

        deleted = self.db.clear_chat_messages(theme["id"])
        self.assertEqual(deleted, 2)
        self.assertEqual(self.db.get_chat_messages(theme["id"]), [])

    def test_get_saved_wallpapers_and_remove_favorite(self) -> None:
        base_theme = self.db.get_active_theme()
        alpine_theme, _ = self.db.create_or_activate_theme("alpine sunrise")

        w1 = self.db.upsert_wallpaper(
            source="wallhaven",
            external_id="fav_w1",
            url_full="https://x/w1.jpg",
            title="Sunrise Ridge",
            phash=0x1111222233334444,
        )
        w2 = self.db.upsert_wallpaper(
            source="unsplash",
            external_id="fav_w2",
            url_full="https://x/w2.jpg",
            title="Night Cabin",
            phash=0x5555666677778888,
        )
        self.db.link_wallpaper_theme(w1["id"], base_theme["id"], "day", 1.5)
        self.db.link_wallpaper_theme(w1["id"], alpine_theme["id"], "night", 1.2)
        self.db.link_wallpaper_theme(w2["id"], alpine_theme["id"], "night", 1.8)

        self.db.record_upvote(
            w1["id"],
            base_theme["id"],
            "day",
            favorite_path="/tmp/fav_w1.jpg",
            now=1000.0,
        )
        self.db.record_upvote(
            w2["id"],
            alpine_theme["id"],
            "night",
            favorite_path="/tmp/fav_w2.jpg",
            now=2000.0,
        )

        saved = self.db.get_saved_wallpapers()
        self.assertEqual([w["id"] for w in saved], [w2["id"], w1["id"]])
        self.assertEqual([t["name"] for t in saved[1]["themes"]], ["Alpine Sunrise", "Mountains"])
        self.assertEqual(saved[1]["phases"], ["day", "night"])

        removed = self.db.remove_favorite(w1["id"])
        self.assertIsNotNone(removed)
        after = self.db.get_wallpaper(w1["id"])
        assert after is not None
        self.assertEqual(after["status"], "shown")
        self.assertEqual(after["upvotes"], 0)
        self.assertIsNone(after["favorite_path"])
        self.assertFalse(self.db.is_phash_banned(0x1111222233334444, max_hamming=6))
        self.assertEqual([w["id"] for w in self.db.get_saved_wallpapers()], [w2["id"]])


if __name__ == "__main__":
    unittest.main()
