"""Unit tests for Aura music DB migration, tables, helpers, and AuraConfig music fields."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from aura.config import AuraConfig, load_config, save_config
from aura.db import AuraDB


def _create_legacy_db(path: Path, *, include_description_cols: bool = True) -> None:
    """Create a pre-music Aura SQLite database with legacy CHECK constraint and linked rows."""
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA foreign_keys = ON;")
    desc_cols = (
        "description TEXT NOT NULL DEFAULT '', description_source TEXT NOT NULL DEFAULT '',"
        if include_description_cols
        else ""
    )
    conn.executescript(
        f"""
        CREATE TABLE themes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('custom', 'favorites', 'discover')),
            prompt TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 0,
            queries_json TEXT NOT NULL DEFAULT '{{}}',
            taste_profile_json TEXT NOT NULL DEFAULT '{{}}',
            {desc_cols}
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );

        CREATE TABLE wallpapers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            external_id TEXT NOT NULL,
            phash INTEGER,
            title TEXT DEFAULT '',
            author TEXT DEFAULT '',
            author_url TEXT DEFAULT '',
            source_url TEXT DEFAULT '',
            license TEXT DEFAULT '',
            url_full TEXT NOT NULL,
            url_thumb TEXT DEFAULT '',
            width INTEGER DEFAULT 0,
            height INTEGER DEFAULT 0,
            local_path TEXT,
            favorite_path TEXT,
            mean_luma REAL,
            saturation REAL,
            busyness REAL,
            dominant_hue REAL,
            palette_json TEXT NOT NULL DEFAULT '{{}}',
            tags_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'queued'
                CHECK(status IN ('queued', 'shown', 'favorite', 'banned')),
            upvotes INTEGER NOT NULL DEFAULT 0,
            show_count INTEGER NOT NULL DEFAULT 0,
            last_shown_at REAL,
            last_shown_seq INTEGER,
            last_upvoted_seq INTEGER,
            last_upvoted_at REAL,
            created_at REAL NOT NULL,
            UNIQUE(source, external_id)
        );

        CREATE TABLE wallpaper_themes (
            wallpaper_id INTEGER NOT NULL REFERENCES wallpapers(id) ON DELETE CASCADE,
            theme_id INTEGER NOT NULL REFERENCES themes(id) ON DELETE CASCADE,
            solar_phase TEXT NOT NULL CHECK(solar_phase IN ('dawn', 'day', 'dusk', 'night')),
            match_score REAL NOT NULL DEFAULT 0.0,
            PRIMARY KEY (wallpaper_id, theme_id, solar_phase)
        );

        CREATE TABLE feedback_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            wallpaper_id INTEGER NOT NULL REFERENCES wallpapers(id) ON DELETE CASCADE,
            theme_id INTEGER REFERENCES themes(id) ON DELETE SET NULL,
            vote INTEGER NOT NULL CHECK(vote IN (1, -1)),
            reason_text TEXT NOT NULL DEFAULT '',
            solar_phase TEXT NOT NULL,
            created_at REAL NOT NULL
        );

        CREATE TABLE history_log (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            wallpaper_id INTEGER NOT NULL REFERENCES wallpapers(id) ON DELETE CASCADE,
            theme_id INTEGER REFERENCES themes(id) ON DELETE SET NULL,
            solar_phase TEXT NOT NULL,
            was_replay INTEGER NOT NULL DEFAULT 0,
            shown_at REAL NOT NULL,
            skipped_early INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE banned_phashes (
            phash INTEGER PRIMARY KEY,
            wallpaper_id INTEGER,
            created_at REAL NOT NULL
        );

        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE chat_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            theme_id INTEGER REFERENCES themes(id) ON DELETE CASCADE,
            role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
            text TEXT NOT NULL,
            picks_json TEXT NOT NULL DEFAULT '[]',
            action TEXT NOT NULL DEFAULT 'none',
            provider TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        );

        CREATE TABLE ai_examples (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            wallpaper_id INTEGER UNIQUE REFERENCES wallpapers(id) ON DELETE CASCADE,
            theme_id INTEGER REFERENCES themes(id) ON DELETE SET NULL,
            theme_name TEXT NOT NULL DEFAULT '',
            scene TEXT NOT NULL,
            vote INTEGER NOT NULL CHECK(vote IN (1, -1)),
            note TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT 'vote',
            created_at REAL NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO themes (id, slug, name, kind, prompt, is_active, created_at, updated_at) "
        "VALUES (1, 'favorites', 'Favorites', 'favorites', 'Cycle only favorited wallpapers', 0, 100.0, 100.0)"
    )
    conn.execute(
        "INSERT INTO themes (id, slug, name, kind, prompt, is_active, created_at, updated_at) "
        "VALUES (2, 'discover', 'Discover', 'discover', 'All new wallpapers', 0, 100.0, 100.0)"
    )
    conn.execute(
        "INSERT INTO themes (id, slug, name, kind, prompt, is_active, created_at, updated_at) "
        "VALUES (7, 'tokyo-rain', 'Tokyo Rain', 'custom', 'rainy tokyo streets', 1, 200.0, 300.0)"
    )
    conn.execute(
        "INSERT INTO wallpapers (id, source, external_id, url_full, title, status, created_at) "
        "VALUES (11, 'unsplash', 'u11', 'https://example.com/11.jpg', 'Wet Alley', 'favorite', 250.0)"
    )
    conn.execute(
        "INSERT INTO wallpaper_themes (wallpaper_id, theme_id, solar_phase, match_score) "
        "VALUES (11, 7, 'night', 1.8)"
    )
    conn.execute(
        "INSERT INTO feedback_events (wallpaper_id, theme_id, vote, reason_text, solar_phase, created_at) "
        "VALUES (11, 7, 1, 'great neon puddles', 'night', 260.0)"
    )
    conn.execute(
        "INSERT INTO history_log (wallpaper_id, theme_id, solar_phase, shown_at) "
        "VALUES (11, 7, 'night', 260.0)"
    )
    conn.execute(
        "INSERT INTO chat_messages (theme_id, role, text, created_at) "
        "VALUES (7, 'user', 'more wet asphalt reflections', 270.0)"
    )
    conn.execute(
        "INSERT INTO ai_examples (wallpaper_id, theme_id, theme_name, scene, vote, note, created_at) "
        "VALUES (11, 7, 'Tokyo Rain', 'rain-wet alley in Tokyo', 1, 'moody glow', 280.0)"
    )
    conn.commit()
    conn.close()


class TestMusicDBMigrationAndHelpers(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_legacy_db_migration_preserves_rows_and_fks(self) -> None:
        for has_desc in (True, False):
            db_path = self.tmp_path / f"legacy_{has_desc}.db"
            _create_legacy_db(db_path, include_description_cols=has_desc)

            db = AuraDB(db_path)
            try:
                fk_issues = db.conn.execute("PRAGMA foreign_key_check").fetchall()
                self.assertEqual(fk_issues, [])

                # Original custom theme & active status preserved
                active = db.get_active_theme()
                self.assertEqual(active["id"], 7)
                self.assertEqual(active["slug"], "tokyo-rain")
                self.assertEqual(active["music"], {})

                # Built-in music theme seeded & protected
                music_theme = db.get_theme("music")
                self.assertIsNotNone(music_theme)
                assert music_theme is not None
                self.assertEqual(music_theme["kind"], "music")
                self.assertEqual(music_theme["name"], "Live Music")
                self.assertFalse(db.delete_custom_theme("music"))

                # Sort order: favorites -> discover -> music -> custom
                kinds = [t["kind"] for t in db.list_themes()]
                self.assertEqual(kinds, ["favorites", "discover", "music", "custom"])

                # Linked rows intact
                self.assertEqual(len(db.get_chat_messages(7)), 1)
                self.assertEqual(len(db.get_recent_feedback(7)), 1)
                self.assertEqual(len(db.get_recent_history(10)), 1)
                self.assertEqual(len(db.get_ai_examples(10)), 1)

                # New row gets id > max existing id
                created, is_new = db.create_or_activate_theme("alpine dusk")
                self.assertTrue(is_new)
                self.assertGreater(created["id"], 7)
            finally:
                db.close()

    def test_music_saved_theme_cache_and_ignored_sources(self) -> None:
        db = AuraDB(self.tmp_path / "fresh.db")
        try:
            music_theme = db.get_theme("music")
            assert music_theme is not None
            db.update_theme_music(
                music_theme["id"],
                {"mood_overrides": {"warmth_bias": 0.15}},
                now=1000.0,
            )
            refreshed = db.get_theme("music")
            assert refreshed is not None
            self.assertEqual(refreshed["music"]["mood_overrides"]["warmth_bias"], 0.15)

            saved1 = db.create_music_saved_theme(
                name="Midnight Tokyo Drive",
                prompt="rainy Tokyo streets neon night",
                queries={"day": ["tokyo street"], "twilight": ["tokyo dusk"], "night": ["rainy tokyo night"]},
                taste_profile={"subject_boosts": ["rainy city"], "avoid_subjects": ["forests"]},
                music_cfg={"mode": "snapshot", "react_to_music": False, "mood_profile": {"label": "Nostalgic"}},
                description="Rain-soaked Tokyo nights tuned to late-night synthwave.",
                description_source="ai",
                activate=True,
                now=1005.0,
            )
            self.assertEqual(saved1["kind"], "custom")
            self.assertTrue(saved1["is_active"])
            self.assertEqual(saved1["music"]["mode"], "snapshot")
            self.assertEqual(saved1["taste_profile"]["subject_boosts"], ["rainy city"])

            # Duplicate display name disambiguates cleanly
            saved2 = db.create_music_saved_theme(
                name="Midnight Tokyo Drive",
                prompt="rainy Tokyo streets",
                queries={},
                taste_profile={},
                music_cfg={"mode": "linked", "react_to_music": True},
                activate=False,
                now=1010.0,
            )
            self.assertNotEqual(saved1["slug"], saved2["slug"])
            self.assertNotEqual(saved1["name"], saved2["name"])
            self.assertEqual(db.get_active_theme()["id"], saved1["id"])

            # Track mood cache round-trip
            db.upsert_track_mood_cache(
                "spotify:track:123",
                source="spotify",
                title="Resonance",
                artist="HOME",
                album="Odyssey",
                is_music=True,
                content_kind="music_track",
                confidence=0.98,
                mood={"label": "Nostalgic Synth", "energy": 0.42, "valence": 0.58, "warmth": 0.66},
                now=1200.0,
            )
            cached = db.get_track_mood_cache("spotify:track:123")
            self.assertIsNotNone(cached)
            assert cached is not None
            self.assertTrue(cached["is_music"])
            self.assertAlmostEqual(cached["confidence"], 0.98)
            self.assertEqual(cached["mood"]["label"], "Nostalgic Synth")

            # Ignored music sources matching & removal
            ig_ch = db.add_ignored_music_source("channel", "Tech Talks Daily", "Tech Talks Daily", now=1300.0)
            ig_dom = db.add_ignored_music_source("domain", "weeb.fm", "weeb.fm", now=1301.0)
            self.assertEqual(len(db.list_ignored_music_sources()), 2)
            self.assertTrue(db.is_music_source_ignored(channel="tech talks daily"))
            self.assertTrue(db.is_music_source_ignored(artist="Tech Talks Daily"))
            self.assertTrue(db.is_music_source_ignored(domain="www.weeb.fm"))
            self.assertTrue(db.is_music_source_ignored(domain="sub.weeb.fm"))
            self.assertFalse(db.is_music_source_ignored(domain="spotify.com", artist="HOME"))

            self.assertTrue(db.remove_ignored_music_source(ig_ch["id"]))
            self.assertFalse(db.is_music_source_ignored(channel="Tech Talks Daily"))
            self.assertTrue(db.remove_ignored_music_source(ig_dom["id"]))
            self.assertEqual(db.list_ignored_music_sources(), [])

            # Upsert prunes track_mood_cache entries older than 30 days.
            db.upsert_track_mood_cache(
                "old:track:1",
                source="spotify",
                title="Old",
                artist="A",
                album="B",
                is_music=False,
                content_kind="podcast",
                confidence=0.95,
                mood={},
                now=100.0,
            )
            db.upsert_track_mood_cache(
                "fresh:track:2",
                source="spotify",
                title="Fresh",
                artist="A",
                album="B",
                is_music=True,
                content_kind="music_track",
                confidence=0.95,
                mood={"label": "bright"},
                now=100.0 + 31.0 * 86400.0,
            )
            self.assertIsNone(db.conn.execute("SELECT 1 FROM track_mood_cache WHERE cache_key = 'old:track:1'").fetchone())
            self.assertIsNotNone(db.conn.execute("SELECT 1 FROM track_mood_cache WHERE cache_key = 'fresh:track:2'").fetchone())
        finally:
            db.close()

    def test_legacy_custom_music_slug_relocated_before_seed(self) -> None:
        db_path = self.tmp_path / "legacy_slug_clash.db"
        _create_legacy_db(db_path, include_description_cols=True)
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            """
            INSERT INTO themes (id, slug, name, kind, prompt, is_active, queries_json, taste_profile_json, created_at, updated_at)
            VALUES (9, 'music', 'Music', 'custom', 'music', 1, '{}', '{}', 1.0, 1.0)
            """
        )
        conn.commit()
        conn.close()

        db = AuraDB(db_path)
        try:
            live = db.get_theme("music")
            assert live is not None
            self.assertEqual(live["kind"], "music")
            self.assertEqual(live["name"], "Live Music")
            relocated = db.get_theme(9)
            assert relocated is not None
            self.assertEqual(relocated["slug"], "music-custom")
            self.assertEqual(relocated["kind"], "custom")
            self.assertTrue(relocated["is_active"])
        finally:
            db.close()

    def test_config_music_normalization_and_toml_roundtrip(self) -> None:
        cfg_path = self.tmp_path / "config.toml"
        cfg = AuraConfig()
        cfg.apply_patch(
            {
                "music_enabled": False,
                "music_sources_youtube": False,
                "music_shift_sensitivity": "REACTIVE",
                "music_settle_seconds": 2,
                "music_pause_grace_minutes": 999,
                "music_override_solar": True,
                "spotify_client_id": "abc-123_XYZ!",
            }
        )
        self.assertFalse(cfg.music_enabled)
        self.assertFalse(cfg.music_sources_youtube)
        self.assertEqual(cfg.music_shift_sensitivity, "reactive")
        self.assertEqual(cfg.music_settle_seconds, 5)
        self.assertEqual(cfg.music_pause_grace_minutes, 120)
        self.assertTrue(cfg.music_override_solar)
        self.assertEqual(cfg.spotify_client_id, "abc123XYZ")

        cfg.apply_patch({"music_shift_sensitivity": "bogus"})
        self.assertEqual(cfg.music_shift_sensitivity, "smooth")

        save_config(cfg, cfg_path)
        reloaded = load_config(cfg_path)
        self.assertEqual(reloaded.music_enabled, False)
        self.assertEqual(reloaded.music_sources_youtube, False)
        self.assertEqual(reloaded.music_settle_seconds, 5)
        self.assertEqual(reloaded.music_pause_grace_minutes, 120)
        self.assertEqual(reloaded.music_override_solar, True)
        self.assertEqual(reloaded.spotify_client_id, "abc123XYZ")

    def test_migration_ignores_unrelated_wallpaper_fk_orphans(self) -> None:
        db_path = self.tmp_path / "legacy_unrelated_orphan.db"
        _create_legacy_db(db_path, include_description_cols=True)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = OFF;")
        conn.execute(
            """
            INSERT INTO themes (id, slug, name, kind, prompt, is_active, queries_json, taste_profile_json, created_at, updated_at)
            VALUES (8, 'alpine', 'Alpine', 'custom', 'alpine peaks', 1, '{}', '{}', 1.0, 1.0)
            """
        )
        conn.execute(
            """
            INSERT INTO wallpaper_themes (wallpaper_id, theme_id, solar_phase, match_score)
            VALUES (9999, 8, 'day', 0.8)
            """
        )
        conn.commit()
        conn.close()

        db = AuraDB(db_path)
        try:
            self.assertIsNotNone(db.get_theme("music"))
            alpine = db.get_theme("alpine")
            assert alpine is not None
            self.assertTrue(alpine["is_active"])
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
