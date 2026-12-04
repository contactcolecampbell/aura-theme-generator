"""SQLite state store for Aura themes, wallpapers, feedback, bans, and history."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from aura.paths import ensure_dirs, get_paths
from aura.theme_card import clean_name

MASK64 = (1 << 64) - 1
SIGN64 = 1 << 63


def to_signed_int64(val: int) -> int:
    """Convert an unsigned 64-bit integer to signed 64-bit for SQLite INTEGER."""
    masked = val & MASK64
    return masked - (1 << 64) if masked >= SIGN64 else masked


def to_unsigned_int64(val: int) -> int:
    """Convert a signed SQLite 64-bit integer back to unsigned 64-bit."""
    return val & MASK64


def hamming_distance64(a: int, b: int) -> int:
    """Compute bit-level Hamming distance between two 64-bit perceptual hashes."""
    return ((a ^ b) & MASK64).bit_count()


def slugify(text: str) -> str:
    """Create a URL/CLI-safe theme slug from an arbitrary prompt string."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return slug[:48] or "custom-theme"


class AuraDB:
    """Thread-safe/single-writer SQLite persistence layer for Aura."""

    def __init__(self, db_path: Path | None = None) -> None:
        paths = ensure_dirs()
        self.db_path = db_path or paths.db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self._init_schema()
        self._seed_defaults()

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        self.conn.close()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS themes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slug TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('custom', 'favorites', 'discover', 'music')),
                prompt TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 0,
                queries_json TEXT NOT NULL DEFAULT '{}',
                taste_profile_json TEXT NOT NULL DEFAULT '{}',
                description TEXT NOT NULL DEFAULT '',
                description_source TEXT NOT NULL DEFAULT '',
                music_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS wallpapers (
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
                palette_json TEXT NOT NULL DEFAULT '{}',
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

            CREATE INDEX IF NOT EXISTS idx_wallpapers_status ON wallpapers(status);
            CREATE INDEX IF NOT EXISTS idx_wallpapers_phash ON wallpapers(phash);

            CREATE TABLE IF NOT EXISTS wallpaper_themes (
                wallpaper_id INTEGER NOT NULL REFERENCES wallpapers(id) ON DELETE CASCADE,
                theme_id INTEGER NOT NULL REFERENCES themes(id) ON DELETE CASCADE,
                solar_phase TEXT NOT NULL CHECK(solar_phase IN ('dawn', 'day', 'dusk', 'night')),
                match_score REAL NOT NULL DEFAULT 0.0,
                PRIMARY KEY (wallpaper_id, theme_id, solar_phase)
            );

            CREATE INDEX IF NOT EXISTS idx_wt_theme_phase
                ON wallpaper_themes(theme_id, solar_phase, match_score DESC);

            CREATE TABLE IF NOT EXISTS feedback_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                wallpaper_id INTEGER NOT NULL REFERENCES wallpapers(id) ON DELETE CASCADE,
                theme_id INTEGER REFERENCES themes(id) ON DELETE SET NULL,
                vote INTEGER NOT NULL CHECK(vote IN (1, -1)),
                reason_text TEXT NOT NULL DEFAULT '',
                solar_phase TEXT NOT NULL,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS history_log (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                wallpaper_id INTEGER NOT NULL REFERENCES wallpapers(id) ON DELETE CASCADE,
                theme_id INTEGER REFERENCES themes(id) ON DELETE SET NULL,
                solar_phase TEXT NOT NULL,
                was_replay INTEGER NOT NULL DEFAULT 0,
                shown_at REAL NOT NULL,
                skipped_early INTEGER NOT NULL DEFAULT 0
            );

            CREATE INDEX IF NOT EXISTS idx_history_shown_at ON history_log(shown_at);

            CREATE TABLE IF NOT EXISTS banned_phashes (
                phash INTEGER PRIMARY KEY,
                wallpaper_id INTEGER,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                theme_id INTEGER REFERENCES themes(id) ON DELETE CASCADE,
                role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
                text TEXT NOT NULL,
                picks_json TEXT NOT NULL DEFAULT '[]',
                action TEXT NOT NULL DEFAULT 'none',
                provider TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_chat_theme_id
                ON chat_messages(theme_id, id DESC);

            -- Verdicts on AI wallpapers' scenes, shown to the art director as examples.
            CREATE TABLE IF NOT EXISTS ai_examples (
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

            CREATE TABLE IF NOT EXISTS track_mood_cache (
                cache_key TEXT PRIMARY KEY,
                source TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                artist TEXT NOT NULL DEFAULT '',
                album TEXT NOT NULL DEFAULT '',
                is_music INTEGER NOT NULL DEFAULT 0,
                content_kind TEXT NOT NULL DEFAULT '',
                confidence REAL NOT NULL DEFAULT 0.0,
                mood_json TEXT NOT NULL DEFAULT '{}',
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS ignored_music_sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_kind TEXT NOT NULL CHECK(match_kind IN ('channel', 'artist', 'domain', 'player', 'title')),
                match_value TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                UNIQUE(match_kind, match_value)
            );
            """
        )
        # Where a "Why?" note applies: 'theme', 'global' or 'both' (added after release 1).
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(feedback_events)")}
        if "scope" not in columns:
            self.conn.execute(
                "ALTER TABLE feedback_events ADD COLUMN scope TEXT NOT NULL DEFAULT 'both'"
            )
        # A theme's description for the user, and who wrote it: 'ai', 'user' or '' (none yet).
        theme_columns = {row[1] for row in self.conn.execute("PRAGMA table_info(themes)")}
        if "description" not in theme_columns:
            self.conn.execute("ALTER TABLE themes ADD COLUMN description TEXT NOT NULL DEFAULT ''")
        if "description_source" not in theme_columns:
            self.conn.execute(
                "ALTER TABLE themes ADD COLUMN description_source TEXT NOT NULL DEFAULT ''"
            )
        if "music_json" not in theme_columns:
            self.conn.execute(
                "ALTER TABLE themes ADD COLUMN music_json TEXT NOT NULL DEFAULT '{}'"
            )
        self.conn.commit()

        row = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'themes'"
        ).fetchone()
        theme_ddl = str(row["sql"] or "") if row else ""
        if "'music'" not in theme_ddl:
            self.conn.commit()
            self.conn.execute("PRAGMA foreign_keys = OFF")
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                self.conn.execute(
                    """
                    CREATE TABLE themes_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        slug TEXT UNIQUE NOT NULL,
                        name TEXT NOT NULL,
                        kind TEXT NOT NULL CHECK(kind IN ('custom', 'favorites', 'discover', 'music')),
                        prompt TEXT NOT NULL,
                        is_active INTEGER NOT NULL DEFAULT 0,
                        queries_json TEXT NOT NULL DEFAULT '{}',
                        taste_profile_json TEXT NOT NULL DEFAULT '{}',
                        description TEXT NOT NULL DEFAULT '',
                        description_source TEXT NOT NULL DEFAULT '',
                        music_json TEXT NOT NULL DEFAULT '{}',
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    )
                    """
                )
                self.conn.execute(
                    """
                    INSERT INTO themes_new (
                        id, slug, name, kind, prompt, is_active,
                        queries_json, taste_profile_json,
                        description, description_source, music_json,
                        created_at, updated_at
                    )
                    SELECT
                        id, slug, name, kind, prompt, is_active,
                        queries_json, taste_profile_json,
                        description, description_source, music_json,
                        created_at, updated_at
                    FROM themes
                    """
                )
                self.conn.execute("DROP TABLE themes")
                self.conn.execute("ALTER TABLE themes_new RENAME TO themes")
                fk_errors = [
                    row
                    for row in self.conn.execute("PRAGMA foreign_key_check").fetchall()
                    if len(row) >= 3 and (str(row[0]) == "themes" or str(row[2]) == "themes")
                ]
                if fk_errors:
                    raise sqlite3.IntegrityError(
                        f"Foreign key check failed after themes migration: {len(fk_errors)} violations"
                    )
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
            finally:
                self.conn.execute("PRAGMA foreign_keys = ON")
        # The scene an AI wallpaper was generated from (added with the art director).
        wp_columns = {row[1] for row in self.conn.execute("PRAGMA table_info(wallpapers)")}
        if "gen_prompt" not in wp_columns:
            self.conn.execute(
                "ALTER TABLE wallpapers ADD COLUMN gen_prompt TEXT NOT NULL DEFAULT ''"
            )
        # The image model that drew an AI wallpaper (local model key or cloud model name).
        if "gen_model" not in wp_columns:
            self.conn.execute(
                "ALTER TABLE wallpapers ADD COLUMN gen_model TEXT NOT NULL DEFAULT ''"
            )
        # 'overnight' for AI wallpapers drawn by the overnight batch (aura/overnight.py), else ''.
        if "gen_batch" not in wp_columns:
            self.conn.execute(
                "ALTER TABLE wallpapers ADD COLUMN gen_batch TEXT NOT NULL DEFAULT ''"
            )
        self.conn.commit()

    def _seed_defaults(self) -> None:
        now = time.time()
        with self.conn:
            has_music_kind = (
                self.conn.execute("SELECT 1 FROM themes WHERE kind = 'music' LIMIT 1").fetchone()
                is not None
            )
            if not has_music_kind:
                clash = self.conn.execute(
                    "SELECT id FROM themes WHERE slug = 'music' AND kind != 'music' LIMIT 1"
                ).fetchone()
                if clash is not None:
                    alt_slug = "music-custom"
                    suffix = 2
                    while (
                        self.conn.execute(
                            "SELECT 1 FROM themes WHERE slug = ? LIMIT 1", (alt_slug,)
                        ).fetchone()
                        is not None
                    ):
                        alt_slug = f"music-custom-{suffix}"
                        suffix += 1
                    self.conn.execute(
                        "UPDATE themes SET slug = ? WHERE id = ?",
                        (alt_slug, int(clash[0])),
                    )
            for slug, name, kind, prompt in (
                (
                    "favorites",
                    "Favorites",
                    "favorites",
                    "Cycle only favorited wallpapers",
                ),
                (
                    "discover",
                    "Discover",
                    "discover",
                    "All new wallpapers inspired by your favorites",
                ),
                (
                    "music",
                    "Live Music",
                    "music",
                    "Atmospheric scenes shifting with your live music",
                ),
            ):
                self.conn.execute(
                    """
                    INSERT OR IGNORE INTO themes
                        (slug, name, kind, prompt, is_active, queries_json, taste_profile_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 0, '{}', '{}', ?, ?)
                    """,
                    (slug, name, kind, prompt, now, now),
                )

            active_row = self.conn.execute(
                "SELECT id FROM themes WHERE is_active = 1 LIMIT 1"
            ).fetchone()
            if active_row is None:
                existing_mountains = self.conn.execute(
                    "SELECT id FROM themes WHERE slug = 'mountains'"
                ).fetchone()
                if existing_mountains is None:
                    self.conn.execute(
                        """
                        INSERT INTO themes
                            (slug, name, kind, prompt, is_active, queries_json, taste_profile_json, created_at, updated_at)
                        VALUES (?, ?, 'custom', ?, 1, '{}', '{}', ?, ?)
                        """,
                        (
                            "mountains",
                            "Mountains",
                            "alpine mountains",
                            now,
                            now,
                        ),
                    )
                else:
                    self.conn.execute(
                        "UPDATE themes SET is_active = 1 WHERE id = ?",
                        (existing_mountains["id"],),
                    )

            for key, default_val in (
                ("current_seq", "0"),
                ("current_wallpaper_id", ""),
                ("paused_until", "0"),
                ("active_scheme_slot", "A"),
                ("global_taste_json", "{}"),
            ):
                self.conn.execute(
                    "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
                    (key, default_val),
                )

    # ---- Meta helpers ----

    def get_meta(self, key: str, default: str = "") -> str:
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return str(row["value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    def get_current_seq(self) -> int:
        val = self.get_meta("current_seq", "0")
        try:
            return int(val)
        except ValueError:
            return 0

    def get_current_wallpaper(self) -> dict[str, Any] | None:
        raw_id = self.get_meta("current_wallpaper_id", "")
        if not raw_id:
            return None
        try:
            wp_id = int(raw_id)
        except ValueError:
            return None
        return self.get_wallpaper(wp_id)

    def get_global_taste(self) -> dict[str, Any]:
        raw = self.get_meta("global_taste_json", "{}")
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}

    def set_global_taste(self, profile: dict[str, Any]) -> None:
        self.set_meta("global_taste_json", json.dumps(profile))

    # ---- Theme management ----

    @staticmethod
    def _row_to_theme(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        d["is_active"] = bool(d["is_active"])
        try:
            d["queries"] = json.loads(d.pop("queries_json") or "{}")
        except json.JSONDecodeError:
            d["queries"] = {}
        try:
            d["taste_profile"] = json.loads(d.pop("taste_profile_json") or "{}")
        except json.JSONDecodeError:
            d["taste_profile"] = {}
        try:
            parsed_music = json.loads(d.pop("music_json", "{}") or "{}")
            d["music"] = parsed_music if isinstance(parsed_music, dict) else {}
        except json.JSONDecodeError:
            d["music"] = {}
        return d

    def get_active_theme(self) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM themes WHERE is_active = 1 LIMIT 1"
        ).fetchone()
        if row is None:
            row = self.conn.execute(
                "SELECT * FROM themes ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if row is not None:
                with self.conn:
                    self.conn.execute(
                        "UPDATE themes SET is_active = 1 WHERE id = ?", (row["id"],)
                    )
        theme = self._row_to_theme(row)
        assert theme is not None
        return theme

    def get_theme(self, identifier: int | str) -> dict[str, Any] | None:
        if isinstance(identifier, int):
            row = self.conn.execute(
                "SELECT * FROM themes WHERE id = ?", (identifier,)
            ).fetchone()
        else:
            key = identifier.strip()
            slug_key = slugify(key)
            row = self.conn.execute(
                """
                SELECT * FROM themes
                WHERE lower(slug) = lower(?) OR lower(name) = lower(?) OR lower(slug) = lower(?)
                ORDER BY
                    CASE
                        WHEN lower(slug) = lower(?) THEN 0
                        WHEN lower(slug) = lower(?) THEN 1
                        ELSE 2
                    END,
                    id ASC
                LIMIT 1
                """,
                (key, key, slug_key, key, slug_key),
            ).fetchone()
        return self._row_to_theme(row)

    def list_themes(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM themes
            ORDER BY
                CASE kind WHEN 'favorites' THEN 0 WHEN 'discover' THEN 1 WHEN 'music' THEN 2 ELSE 3 END,
                updated_at DESC
            """
        ).fetchall()
        return [self._row_to_theme(r) for r in rows if r is not None]

    def create_or_activate_theme(
        self,
        prompt_or_slug: str,
        *,
        queries: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Activate an existing theme or create a new custom theme from a prompt.

        Returns (theme_dict, created_new).
        """
        ts = now if now is not None else time.time()
        cleaned = prompt_or_slug.strip()
        if not cleaned:
            return self.get_active_theme(), False

        existing = self.get_theme(cleaned)
        if existing is not None:
            with self.conn:
                self.conn.execute("UPDATE themes SET is_active = 0")
                self.conn.execute(
                    "UPDATE themes SET is_active = 1, updated_at = ? WHERE id = ?",
                    (ts, existing["id"]),
                )
            refreshed = self.get_theme(existing["id"])
            assert refreshed is not None
            return refreshed, False

        base_slug = slugify(cleaned)
        slug = base_slug
        suffix = 2
        while (
            self.conn.execute(
                "SELECT 1 FROM themes WHERE slug = ?", (slug,)
            ).fetchone()
            is not None
        ):
            slug = f"{base_slug[:42]}-{suffix}"
            suffix += 1

        display_name = clean_name(cleaned)  # the name is a label; the brief starts from it

        with self.conn:
            self.conn.execute("UPDATE themes SET is_active = 0")
            cur = self.conn.execute(
                """
                INSERT INTO themes
                    (slug, name, kind, prompt, is_active, queries_json, taste_profile_json, created_at, updated_at)
                VALUES (?, ?, 'custom', ?, 1, ?, '{}', ?, ?)
                """,
                (
                    slug,
                    display_name,
                    cleaned,
                    json.dumps(queries or {}),
                    ts,
                    ts,
                ),
            )
            new_id = int(cur.lastrowid)
        created = self.get_theme(new_id)
        assert created is not None
        return created, True

    def activate_theme_by_slug_or_id(
        self, identifier: int | str, *, now: float | None = None
    ) -> dict[str, Any] | None:
        theme = self.get_theme(identifier)
        if theme is None:
            return None
        ts = now if now is not None else time.time()
        with self.conn:
            self.conn.execute("UPDATE themes SET is_active = 0")
            self.conn.execute(
                "UPDATE themes SET is_active = 1, updated_at = ? WHERE id = ?",
                (ts, theme["id"]),
            )
        return self.get_theme(theme["id"])

    def rename_theme(self, theme_id: int, name: str) -> str:
        """Rename a custom theme; the slug stays, so nothing else changes. Returns an error, or ''."""
        theme = self.get_theme(int(theme_id))
        if theme is None or theme["kind"] != "custom":
            return "Only your own themes can be renamed."
        cleaned = clean_name(name)
        if not cleaned:
            return "Enter a name first."
        clash = self.get_theme(cleaned)
        if clash is not None and clash["id"] != theme["id"]:
            return f"There is already a theme called {clash['name']}."
        with self.conn:
            self.conn.execute(
                "UPDATE themes SET name = ?, updated_at = ? WHERE id = ?",
                (cleaned, time.time(), theme["id"]),
            )
        return ""

    def set_theme_description(self, theme_id: int, description: str, source: str) -> None:
        """source: 'user' (kept until they clear it), 'ai', or '' (none; the AI writes one)."""
        text = " ".join(str(description or "").split())[:240]
        with self.conn:
            self.conn.execute(
                "UPDATE themes SET description = ?, description_source = ? WHERE id = ?",
                (text, source if text else "", int(theme_id)),
            )

    def set_theme_prompt(self, theme_id: int, prompt: str) -> None:
        """Replace a theme's brief (what it shows), written from its chat (aura/theme_card.py)."""
        text = " ".join(str(prompt or "").split())[:140]
        if text:
            with self.conn:
                self.conn.execute("UPDATE themes SET prompt = ? WHERE id = ?", (text, int(theme_id)))

    def update_theme_queries(
        self, theme_id: int, queries: dict[str, Any], *, now: float | None = None
    ) -> None:
        ts = now if now is not None else time.time()
        with self.conn:
            self.conn.execute(
                "UPDATE themes SET queries_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(queries), ts, theme_id),
            )

    def update_theme_taste(
        self, theme_id: int, taste_profile: dict[str, Any], *, now: float | None = None
    ) -> None:
        ts = now if now is not None else time.time()
        with self.conn:
            self.conn.execute(
                "UPDATE themes SET taste_profile_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(taste_profile), ts, theme_id),
            )

    def update_theme_music(
        self, theme_id: int, music_cfg: dict[str, Any], *, now: float | None = None
    ) -> None:
        ts = now if now is not None else time.time()
        payload = music_cfg if isinstance(music_cfg, dict) else {}
        with self.conn:
            self.conn.execute(
                "UPDATE themes SET music_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(payload), ts, int(theme_id)),
            )

    def create_music_saved_theme(
        self,
        *,
        name: str,
        prompt: str,
        queries: dict[str, Any],
        taste_profile: dict[str, Any],
        music_cfg: dict[str, Any],
        description: str = "",
        description_source: str = "ai",
        activate: bool = True,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Create a saved custom theme seeded from music mood and steering rules."""
        ts = now if now is not None else time.time()
        base_display = clean_name(name) or "Music Vibe"
        display_name = base_display
        name_suffix = 2
        while (
            self.conn.execute(
                "SELECT 1 FROM themes WHERE lower(name) = lower(?)", (display_name,)
            ).fetchone()
            is not None
        ):
            suffix_str = f" {name_suffix}"
            display_name = f"{base_display[: max(1, 40 - len(suffix_str))].rstrip()}{suffix_str}"
            name_suffix += 1

        base_slug = slugify(display_name)
        slug = base_slug
        slug_suffix = 2
        while (
            self.conn.execute(
                "SELECT 1 FROM themes WHERE slug = ?", (slug,)
            ).fetchone()
            is not None
        ):
            slug = f"{base_slug[:42]}-{slug_suffix}"
            slug_suffix += 1

        clean_prompt = " ".join(str(prompt or "").split())[:140] or display_name
        clean_desc = " ".join(str(description or "").split())[:240]
        clean_desc_src = description_source if (clean_desc and description_source in ("ai", "user")) else ""

        with self.conn:
            if activate:
                self.conn.execute("UPDATE themes SET is_active = 0")
            cur = self.conn.execute(
                """
                INSERT INTO themes (
                    slug, name, kind, prompt, is_active,
                    queries_json, taste_profile_json,
                    description, description_source, music_json,
                    created_at, updated_at
                )
                VALUES (?, ?, 'custom', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    slug,
                    display_name,
                    clean_prompt,
                    1 if activate else 0,
                    json.dumps(queries or {}),
                    json.dumps(taste_profile or {}),
                    clean_desc,
                    clean_desc_src,
                    json.dumps(music_cfg or {}),
                    ts,
                    ts,
                ),
            )
            new_id = int(cur.lastrowid)
        created = self.get_theme(new_id)
        assert created is not None
        return created

    def delete_custom_theme(self, identifier: int | str) -> bool:
        theme = self.get_theme(identifier)
        if theme is None or theme["kind"] != "custom":
            return False
        was_active = theme["is_active"]
        with self.conn:
            self.conn.execute("DELETE FROM themes WHERE id = ?", (theme["id"],))
            if was_active:
                fallback = self.conn.execute(
                    "SELECT id FROM themes WHERE kind = 'custom' ORDER BY updated_at DESC LIMIT 1"
                ).fetchone()
                if fallback is None:
                    fallback = self.conn.execute(
                        "SELECT id FROM themes WHERE slug = 'discover' LIMIT 1"
                    ).fetchone()
                if fallback is not None:
                    self.conn.execute(
                        "UPDATE themes SET is_active = 1 WHERE id = ?", (fallback["id"],)
                    )
        return True

    # ---- Wallpaper & Ban checks ----

    @staticmethod
    def _row_to_wallpaper(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        try:
            d["palette"] = json.loads(d.pop("palette_json") or "{}")
        except json.JSONDecodeError:
            d["palette"] = {}
        try:
            d["tags"] = json.loads(d.pop("tags_json") or "[]")
        except json.JSONDecodeError:
            d["tags"] = []
        return d

    def get_wallpaper(self, wallpaper_id: int) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM wallpapers WHERE id = ?", (wallpaper_id,)
        ).fetchone()
        return self._row_to_wallpaper(row)

    def get_wallpaper_by_external(
        self, source: str, external_id: str
    ) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM wallpapers WHERE source = ? AND external_id = ?",
            (source, external_id),
        ).fetchone()
        return self._row_to_wallpaper(row)

    def is_external_banned(self, source: str, external_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM wallpapers WHERE source = ? AND external_id = ? AND status = 'banned'",
            (source, external_id),
        ).fetchone()
        return row is not None

    def is_external_seen(self, source: str, external_id: str) -> bool:
        row = self.conn.execute(
            """
            SELECT 1 FROM wallpapers
            WHERE source = ? AND external_id = ?
              AND (show_count > 0 OR status IN ('shown', 'favorite', 'banned'))
            """,
            (source, external_id),
        ).fetchone()
        return row is not None

    def is_phash_banned(self, phash: int | None, max_hamming: int = 6) -> bool:
        if phash is None:
            return False
        target = to_unsigned_int64(phash)
        rows = self.conn.execute("SELECT phash FROM banned_phashes").fetchall()
        for row in rows:
            if hamming_distance64(target, to_unsigned_int64(row["phash"])) <= max_hamming:
                return True
        return False

    def is_phash_seen(self, phash: int | None, max_hamming: int = 8) -> bool:
        if phash is None:
            return False
        target = to_unsigned_int64(phash)
        rows = self.conn.execute(
            """
            SELECT phash FROM wallpapers
            WHERE phash IS NOT NULL
              AND (show_count > 0 OR status IN ('shown', 'favorite', 'banned'))
            """
        ).fetchall()
        for row in rows:
            if hamming_distance64(target, to_unsigned_int64(row["phash"])) <= max_hamming:
                return True
        return False

    def upsert_wallpaper(
        self,
        *,
        source: str,
        external_id: str,
        url_full: str,
        url_thumb: str = "",
        title: str = "",
        author: str = "",
        author_url: str = "",
        source_url: str = "",
        license_name: str = "",
        width: int = 0,
        height: int = 0,
        phash: int | None = None,
        local_path: str | None = None,
        mean_luma: float | None = None,
        saturation: float | None = None,
        busyness: float | None = None,
        dominant_hue: float | None = None,
        palette: dict[str, Any] | None = None,
        tags: list[str] | None = None,
        gen_prompt: str = "",
        gen_model: str = "",
        gen_batch: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Insert or update a wallpaper without overwriting existing status/upvotes/bans."""
        ts = now if now is not None else time.time()
        signed_phash = to_signed_int64(phash) if phash is not None else None
        palette_json = json.dumps(palette or {})
        tags_json = json.dumps([str(t) for t in (tags or [])])

        with self.conn:
            existing = self.conn.execute(
                "SELECT id FROM wallpapers WHERE source = ? AND external_id = ?",
                (source, external_id),
            ).fetchone()
            if existing is None:
                cur = self.conn.execute(
                    """
                    INSERT INTO wallpapers (
                        source, external_id, phash, title, author, author_url, source_url,
                        license, url_full, url_thumb, width, height, local_path,
                        mean_luma, saturation, busyness, dominant_hue,
                        palette_json, tags_json, gen_prompt, gen_model, gen_batch, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?)
                    """,
                    (
                        source,
                        external_id,
                        signed_phash,
                        title,
                        author,
                        author_url,
                        source_url,
                        license_name,
                        url_full,
                        url_thumb,
                        width,
                        height,
                        local_path,
                        mean_luma,
                        saturation,
                        busyness,
                        dominant_hue,
                        palette_json,
                        tags_json,
                        gen_prompt,
                        gen_model,
                        gen_batch,
                        ts,
                    ),
                )
                wp_id = int(cur.lastrowid)
            else:
                wp_id = int(existing["id"])
                self.conn.execute(
                    """
                    UPDATE wallpapers SET
                        phash = COALESCE(?, phash),
                        title = CASE WHEN ? != '' THEN ? ELSE title END,
                        author = CASE WHEN ? != '' THEN ? ELSE author END,
                        author_url = CASE WHEN ? != '' THEN ? ELSE author_url END,
                        source_url = CASE WHEN ? != '' THEN ? ELSE source_url END,
                        license = CASE WHEN ? != '' THEN ? ELSE license END,
                        url_full = CASE WHEN ? != '' THEN ? ELSE url_full END,
                        url_thumb = CASE WHEN ? != '' THEN ? ELSE url_thumb END,
                        width = CASE WHEN ? > 0 THEN ? ELSE width END,
                        height = CASE WHEN ? > 0 THEN ? ELSE height END,
                        local_path = COALESCE(?, local_path),
                        mean_luma = COALESCE(?, mean_luma),
                        saturation = COALESCE(?, saturation),
                        busyness = COALESCE(?, busyness),
                        dominant_hue = COALESCE(?, dominant_hue),
                        palette_json = CASE WHEN ? != '{}' THEN ? ELSE palette_json END,
                        tags_json = CASE WHEN ? != '[]' THEN ? ELSE tags_json END,
                        gen_prompt = CASE WHEN ? != '' THEN ? ELSE gen_prompt END,
                        gen_model = CASE WHEN ? != '' THEN ? ELSE gen_model END,
                        gen_batch = CASE WHEN ? != '' THEN ? ELSE gen_batch END
                    WHERE id = ?
                    """,
                    (
                        signed_phash,
                        title, title,
                        author, author,
                        author_url, author_url,
                        source_url, source_url,
                        license_name, license_name,
                        url_full, url_full,
                        url_thumb, url_thumb,
                        width, width,
                        height, height,
                        local_path,
                        mean_luma,
                        saturation,
                        busyness,
                        dominant_hue,
                        palette_json, palette_json,
                        tags_json, tags_json,
                        gen_prompt, gen_prompt,
                        gen_model, gen_model,
                        gen_batch, gen_batch,
                        wp_id,
                    ),
                )
        wp = self.get_wallpaper(wp_id)
        assert wp is not None
        return wp

    def update_wallpaper_analysis(
        self,
        wallpaper_id: int,
        *,
        local_path: str | None = None,
        phash: int | None = None,
        mean_luma: float | None = None,
        saturation: float | None = None,
        busyness: float | None = None,
        dominant_hue: float | None = None,
        palette: dict[str, Any] | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> None:
        signed_phash = to_signed_int64(phash) if phash is not None else None
        palette_json = json.dumps(palette) if palette is not None else None
        with self.conn:
            self.conn.execute(
                """
                UPDATE wallpapers SET
                    local_path = COALESCE(?, local_path),
                    phash = COALESCE(?, phash),
                    mean_luma = COALESCE(?, mean_luma),
                    saturation = COALESCE(?, saturation),
                    busyness = COALESCE(?, busyness),
                    dominant_hue = COALESCE(?, dominant_hue),
                    palette_json = COALESCE(?, palette_json),
                    width = COALESCE(?, width),
                    height = COALESCE(?, height)
                WHERE id = ?
                """,
                (
                    local_path,
                    signed_phash,
                    mean_luma,
                    saturation,
                    busyness,
                    dominant_hue,
                    palette_json,
                    width,
                    height,
                    wallpaper_id,
                ),
            )

    def clear_local_path(self, wallpaper_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE wallpapers SET local_path = NULL WHERE id = ?",
                (wallpaper_id,),
            )

    def link_wallpaper_theme(
        self,
        wallpaper_id: int,
        theme_id: int,
        solar_phase: str,
        match_score: float,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO wallpaper_themes (wallpaper_id, theme_id, solar_phase, match_score)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(wallpaper_id, theme_id, solar_phase)
                DO UPDATE SET match_score = excluded.match_score
                """,
                (wallpaper_id, theme_id, solar_phase, float(match_score)),
            )

    # ---- Show / Feedback transactions ----

    def record_show(
        self,
        wallpaper_id: int,
        theme_id: int | None,
        solar_phase: str,
        *,
        was_replay: bool = False,
        skipped_early: bool = False,
        now: float | None = None,
    ) -> int:
        ts = now if now is not None else time.time()
        with self.conn:
            cur = self.conn.execute(
                """
                INSERT INTO history_log (wallpaper_id, theme_id, solar_phase, was_replay, shown_at, skipped_early)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    wallpaper_id,
                    theme_id,
                    solar_phase,
                    1 if was_replay else 0,
                    ts,
                    1 if skipped_early else 0,
                ),
            )
            seq = int(cur.lastrowid)
            self.conn.execute(
                """
                UPDATE wallpapers SET
                    status = CASE WHEN status = 'queued' THEN 'shown' ELSE status END,
                    show_count = show_count + 1,
                    last_shown_at = ?,
                    last_shown_seq = ?
                WHERE id = ?
                """,
                (ts, seq, wallpaper_id),
            )
            self.conn.execute(
                "INSERT INTO meta (key, value) VALUES ('current_seq', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(seq),),
            )
            self.conn.execute(
                "INSERT INTO meta (key, value) VALUES ('current_wallpaper_id', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(wallpaper_id),),
            )
        return seq

    def record_upvote(
        self,
        wallpaper_id: int,
        theme_id: int | None,
        solar_phase: str,
        *,
        reason: str = "",
        favorite_path: str | None = None,
        current_seq: int | None = None,
        now: float | None = None,
    ) -> tuple[bool, int]:
        """Record a thumbs-up vote.

        Enforces at most one counted upvote per appearance (last_upvoted_seq != seq).
        If the user votes again during the same appearance solely to attach a written
        reason, saves the reason without inflating upvotes.
        """
        ts = now if now is not None else time.time()
        cleaned_reason = reason.strip()
        seq = current_seq if current_seq is not None else self.get_current_seq()

        with self.conn:
            row = self.conn.execute(
                "SELECT upvotes, last_upvoted_seq, status, favorite_path FROM wallpapers WHERE id = ?",
                (wallpaper_id,),
            ).fetchone()
            if row is None:
                return False, 0

            if row["status"] == "banned":
                return False, int(row["upvotes"])

            already_voted_this_seq = (
                row["last_upvoted_seq"] is not None
                and int(row["last_upvoted_seq"]) == seq
                and seq > 0
            )
            if already_voted_this_seq:
                if cleaned_reason:
                    last_fb = self.conn.execute(
                        """
                        SELECT id FROM feedback_events
                        WHERE wallpaper_id = ? AND vote = 1
                        ORDER BY id DESC LIMIT 1
                        """,
                        (wallpaper_id,),
                    ).fetchone()
                    if last_fb is not None:
                        self.conn.execute(
                            "UPDATE feedback_events SET reason_text = ? WHERE id = ?",
                            (cleaned_reason, last_fb["id"]),
                        )
                    else:
                        self.conn.execute(
                            """
                            INSERT INTO feedback_events (wallpaper_id, theme_id, vote, reason_text, solar_phase, created_at)
                            VALUES (?, ?, 1, ?, ?, ?)
                            """,
                            (wallpaper_id, theme_id, cleaned_reason, solar_phase, ts),
                        )
                if favorite_path and not row["favorite_path"]:
                    self.conn.execute(
                        "UPDATE wallpapers SET favorite_path = ? WHERE id = ?",
                        (favorite_path, wallpaper_id),
                    )
                return False, int(row["upvotes"])

            new_upvotes = int(row["upvotes"]) + 1
            self.conn.execute(
                """
                UPDATE wallpapers SET
                    status = 'favorite',
                    upvotes = ?,
                    favorite_path = COALESCE(?, favorite_path),
                    last_upvoted_seq = ?,
                    last_upvoted_at = ?
                WHERE id = ?
                """,
                (new_upvotes, favorite_path, seq, ts, wallpaper_id),
            )
            self.conn.execute(
                """
                INSERT INTO feedback_events (wallpaper_id, theme_id, vote, reason_text, solar_phase, created_at)
                VALUES (?, ?, 1, ?, ?, ?)
                """,
                (wallpaper_id, theme_id, cleaned_reason, solar_phase, ts),
            )
        return True, new_upvotes

    def record_downvote(
        self,
        wallpaper_id: int,
        theme_id: int | None,
        solar_phase: str,
        *,
        reason: str = "",
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Permanently ban a wallpaper and its perceptual hash across all themes."""
        ts = now if now is not None else time.time()
        cleaned_reason = reason.strip()
        wp = self.get_wallpaper(wallpaper_id)
        if wp is None:
            return None

        with self.conn:
            self.conn.execute(
                """
                UPDATE wallpapers SET
                    status = 'banned',
                    local_path = NULL,
                    favorite_path = NULL
                WHERE id = ?
                """,
                (wallpaper_id,),
            )
            if wp["phash"] is not None:
                self.conn.execute(
                    """
                    INSERT OR IGNORE INTO banned_phashes (phash, wallpaper_id, created_at)
                    VALUES (?, ?, ?)
                    """,
                    (to_signed_int64(int(wp["phash"])), wallpaper_id, ts),
                )
            self.conn.execute(
                """
                INSERT INTO feedback_events (wallpaper_id, theme_id, vote, reason_text, solar_phase, created_at)
                VALUES (?, ?, -1, ?, ?, ?)
                """,
                (wallpaper_id, theme_id, cleaned_reason, solar_phase, ts),
            )
        return wp

    def undo_downvote(
        self,
        wallpaper_id: int,
        *,
        status: str | None,
        local_path: str | None,
        favorite_path: str | None,
    ) -> bool:
        """Reverse record_downvote(): restore the row, lift its hash ban and drop the vote."""
        restored_status = status if status in ("queued", "shown", "favorite") else "shown"
        with self.conn:
            cur = self.conn.execute(
                """
                UPDATE wallpapers SET status = ?, local_path = ?, favorite_path = ?
                WHERE id = ? AND status = 'banned'
                """,
                (restored_status, local_path, favorite_path, wallpaper_id),
            )
            if not cur.rowcount:
                return False
            self.conn.execute("DELETE FROM banned_phashes WHERE wallpaper_id = ?", (wallpaper_id,))
            self.conn.execute(
                """
                DELETE FROM feedback_events WHERE id = (
                    SELECT id FROM feedback_events
                    WHERE wallpaper_id = ? AND vote = -1
                    ORDER BY created_at DESC, id DESC LIMIT 1
                )
                """,
                (wallpaper_id,),
            )
            self.conn.execute(
                "DELETE FROM ai_examples WHERE wallpaper_id = ? AND vote = -1", (wallpaper_id,)
            )
        return True

    def set_feedback_scope(self, wallpaper_id: int, vote: int, scope: str) -> bool:
        """Set where the latest note on this wallpaper's vote applies: 'theme', 'global' or 'both'."""
        if scope not in ("theme", "global", "both"):
            scope = "both"
        with self.conn:
            cur = self.conn.execute(
                """
                UPDATE feedback_events SET scope = ? WHERE id = (
                    SELECT id FROM feedback_events WHERE wallpaper_id = ? AND vote = ?
                    ORDER BY created_at DESC, id DESC LIMIT 1
                )
                """,
                (scope, wallpaper_id, vote),
            )
        return bool(cur.rowcount)

    def get_hidden_wallpapers(self, limit: int = 200) -> list[dict[str, Any]]:
        """Wallpapers marked "Never show", most recently hidden first, with when and why."""
        rows = self.conn.execute(
            """
            SELECT w.id, w.source, w.title, w.source_url, w.url_thumb, w.width, w.height,
                   (SELECT MAX(f.created_at) FROM feedback_events f
                     WHERE f.wallpaper_id = w.id AND f.vote = -1) AS hidden_at,
                   (SELECT f.reason_text FROM feedback_events f
                     WHERE f.wallpaper_id = w.id AND f.vote = -1
                     ORDER BY f.created_at DESC, f.id DESC LIMIT 1) AS reason
            FROM wallpapers w
            WHERE w.status = 'banned'
            ORDER BY hidden_at DESC NULLS LAST, w.id DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
        return [dict(row) for row in rows]

    def unhide_wallpaper(self, wallpaper_id: int) -> bool:
        """Lift a "Never show" for good: it can be shown again and no longer counts against it."""
        with self.conn:
            cur = self.conn.execute(
                "UPDATE wallpapers SET status = 'shown' WHERE id = ? AND status = 'banned'",
                (wallpaper_id,),
            )
            if not cur.rowcount:
                return False
            self.conn.execute("DELETE FROM banned_phashes WHERE wallpaper_id = ?", (wallpaper_id,))
            self.conn.execute(
                "DELETE FROM feedback_events WHERE wallpaper_id = ? AND vote = -1", (wallpaper_id,)
            )
            self.conn.execute(
                "DELETE FROM ai_examples WHERE wallpaper_id = ? AND vote = -1", (wallpaper_id,)
            )
        return True

    # ---- AI art direction examples ----

    def record_ai_example(
        self,
        *,
        scene: str,
        vote: int,
        note: str = "",
        theme_id: int | None = None,
        theme_name: str = "",
        wallpaper_id: int | None = None,
        source: str = "vote",
        now: float | None = None,
    ) -> None:
        """Remember a verdict on an AI wallpaper's scene. One row per wallpaper: a later vote or
        note on the same wallpaper replaces it."""
        clean_scene = " ".join(str(scene or "").split())
        if not clean_scene or vote not in (1, -1):
            return
        clean_note = " ".join(str(note or "").split())
        ts = now if now is not None else time.time()
        with self.conn:
            row = None
            if wallpaper_id is not None:
                row = self.conn.execute(
                    "SELECT id, vote, note FROM ai_examples WHERE wallpaper_id = ?", (wallpaper_id,)
                ).fetchone()
            if row is not None:
                kept_note = clean_note if (clean_note or int(row["vote"]) != vote) else row["note"]
                self.conn.execute(
                    """
                    UPDATE ai_examples SET vote = ?, note = ?, scene = ?,
                        theme_id = COALESCE(?, theme_id),
                        theme_name = CASE WHEN ? != '' THEN ? ELSE theme_name END,
                        created_at = ?
                    WHERE id = ?
                    """,
                    (vote, kept_note, clean_scene, theme_id, theme_name, theme_name, ts, row["id"]),
                )
                return
            self.conn.execute(
                """
                INSERT INTO ai_examples
                    (wallpaper_id, theme_id, theme_name, scene, vote, note, source, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (wallpaper_id, theme_id, theme_name, clean_scene, vote, clean_note, source, ts),
            )

    def get_ai_examples(self, limit: int = 60) -> list[dict[str, Any]]:
        """Newest verdicts first; theme_name is the theme's current name when it still exists."""
        rows = self.conn.execute(
            """
            SELECT e.id, e.wallpaper_id, e.theme_id, COALESCE(t.name, e.theme_name) AS theme_name,
                   e.scene, e.vote, e.note, e.source, e.created_at
            FROM ai_examples e LEFT JOIN themes t ON t.id = e.theme_id
            ORDER BY e.created_at DESC, e.id DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_recent_ai_scenes(self, theme_id: int, limit: int = 4) -> list[str]:
        """Scenes of this theme's latest AI wallpapers, so the next one can be different."""
        rows = self.conn.execute(
            """
            SELECT w.gen_prompt FROM wallpapers w
            WHERE w.source = 'ai_gen' AND w.gen_prompt != ''
              AND w.id IN (SELECT wallpaper_id FROM wallpaper_themes WHERE theme_id = ?)
            ORDER BY w.created_at DESC, w.id DESC
            LIMIT ?
            """,
            (theme_id, int(limit)),
        ).fetchall()
        return [str(r["gen_prompt"]) for r in rows]

    # ---- Query helpers for recommender & UI ----


    def get_model_votes(self, models: Sequence[str]) -> list[dict[str, Any]]:
        """Current verdicts on AI wallpapers these models drew: +1 while still saved, -1 after Never show.

        The latest vote on each wallpaper counts, in the theme and time of day it was cast in.
        """
        if not models:
            return []
        marks = ",".join("?" for _ in models)
        rows = self.conn.execute(
            f"""
            SELECT w.gen_model AS model, w.gen_prompt AS scene, w.status,
                   f.vote, f.theme_id, f.solar_phase AS phase
            FROM wallpapers w
            JOIN feedback_events f ON f.id = (
                SELECT e.id FROM feedback_events e WHERE e.wallpaper_id = w.id
                ORDER BY e.created_at DESC, e.id DESC LIMIT 1
            )
            WHERE w.source = 'ai_gen' AND w.gen_model IN ({marks})
            """,
            tuple(models),
        ).fetchall()
        return [
            {
                "model": str(r["model"]),
                "vote": int(r["vote"]),
                "theme_id": r["theme_id"],
                "phase": str(r["phase"] or ""),
                "scene": str(r["scene"] or ""),
            }
            for r in rows
            if int(r["vote"]) < 0 or r["status"] == "favorite"  # an un-saved picture no longer counts
        ]

    def get_model_usage(self, models: Sequence[str]) -> dict[str, dict[str, float]]:
        """How many AI wallpapers each model drew and when it last drew one."""
        if not models:
            return {}
        marks = ",".join("?" for _ in models)
        rows = self.conn.execute(
            f"""
            SELECT gen_model, COUNT(*) AS made, MAX(created_at) AS last
            FROM wallpapers WHERE source = 'ai_gen' AND gen_model IN ({marks})
            GROUP BY gen_model
            """,
            tuple(models),
        ).fetchall()
        return {str(r["gen_model"]): {"made": int(r["made"]), "last": float(r["last"])} for r in rows}
    def unlink_wallpaper_theme(self, wallpaper_id: int, theme_id: int, solar_phase: str) -> None:
        with self.conn:
            self.conn.execute(
                "DELETE FROM wallpaper_themes WHERE wallpaper_id = ? AND theme_id = ? AND solar_phase = ?",
                (wallpaper_id, theme_id, solar_phase),
            )

    def clear_theme_queue(self, theme_id: int, *, keep_ai: bool = False) -> int:
        """Delete unshown queued links for a theme so steered searches fetch fresh results.
        `keep_ai` leaves AI pictures linked: they cost GPU time and are re-checked instead."""
        ai_clause = "AND source != 'ai_gen'" if keep_ai else ""
        with self.conn:
            cur = self.conn.execute(
                f"""
                DELETE FROM wallpaper_themes
                WHERE theme_id = ?
                  AND wallpaper_id IN (SELECT id FROM wallpapers WHERE status = 'queued' {ai_clause})
                """,
                (theme_id,),
            )
            return int(cur.rowcount or 0)

    def get_queued_candidates(
        self,
        theme_id: int,
        solar_phase: str,
        *,
        require_unseen: bool = False,
        limit: int = 80,
    ) -> list[dict[str, Any]]:
        unseen_clause = (
            "AND w.show_count = 0 AND w.status = 'queued'"
            if require_unseen
            else "AND w.status = 'queued'"
        )
        rows = self.conn.execute(
            f"""
            SELECT w.*, wt.match_score, wt.solar_phase AS matched_phase
            FROM wallpapers w
            JOIN wallpaper_themes wt ON wt.wallpaper_id = w.id
            WHERE wt.theme_id = ?
              AND wt.solar_phase = ?
              {unseen_clause}
            ORDER BY wt.match_score DESC, w.created_at DESC
            LIMIT ?
            """,
            (theme_id, solar_phase, limit),
        ).fetchall()
        results = []
        for r in rows:
            item = self._row_to_wallpaper(r)
            if item is not None:
                results.append(item)
        return results

    def get_all_favorites(self, theme_id: int | None = None) -> list[dict[str, Any]]:
        if theme_id is None:
            rows = self.conn.execute(
                """
                SELECT w.*
                FROM wallpapers w
                WHERE w.status = 'favorite'
                ORDER BY w.upvotes DESC, COALESCE(w.last_shown_at, 0) ASC
                """
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT DISTINCT w.*
                FROM wallpapers w
                JOIN wallpaper_themes wt ON wt.wallpaper_id = w.id
                WHERE w.status = 'favorite'
                  AND wt.theme_id = ?
                ORDER BY w.upvotes DESC, COALESCE(w.last_shown_at, 0) ASC
                """,
                (theme_id,),
            ).fetchall()
        return [wp for r in rows if (wp := self._row_to_wallpaper(r)) is not None]

    def get_favorite_phases(self, wallpaper_id: int) -> set[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT solar_phase FROM wallpaper_themes WHERE wallpaper_id = ?",
            (wallpaper_id,),
        ).fetchall()
        return {str(r["solar_phase"]) for r in rows}

    def get_saved_wallpapers(self) -> list[dict[str, Any]]:
        """Return all saved (favorited) wallpapers newest-saved first with theme & phase tags."""
        rows = self.conn.execute(
            """
            SELECT w.*
            FROM wallpapers w
            WHERE w.status = 'favorite'
            ORDER BY COALESCE(w.last_upvoted_at, w.created_at) DESC, w.upvotes DESC, w.id DESC
            """
        ).fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            wp = self._row_to_wallpaper(r)
            if wp is None:
                continue
            wp_id = int(wp["id"])
            theme_rows = self.conn.execute(
                """
                SELECT DISTINCT t.slug, t.name
                FROM themes t
                WHERE t.kind != 'favorites'
                  AND (
                      t.id IN (SELECT wt.theme_id FROM wallpaper_themes wt WHERE wt.wallpaper_id = ?)
                      OR t.id IN (
                          SELECT fe.theme_id FROM feedback_events fe
                          WHERE fe.wallpaper_id = ? AND fe.vote = 1 AND fe.theme_id IS NOT NULL
                      )
                      OR t.id IN (
                          SELECT hl.theme_id FROM history_log hl
                          WHERE hl.wallpaper_id = ? AND hl.theme_id IS NOT NULL
                      )
                  )
                ORDER BY t.name COLLATE NOCASE ASC
                """,
                (wp_id, wp_id, wp_id),
            ).fetchall()
            wp["themes"] = [
                {"slug": str(tr["slug"]), "name": str(tr["name"])} for tr in theme_rows
            ]
            wp["phases"] = sorted(self.get_favorite_phases(wp_id))
            items.append(wp)
        return items

    def remove_favorite(self, wallpaper_id: int) -> dict[str, Any] | None:
        """Remove a wallpaper from Saved without banning it."""
        wp = self.get_wallpaper(int(wallpaper_id))
        if wp is None or wp.get("status") != "favorite":
            return None
        with self.conn:
            self.conn.execute(
                """
                UPDATE wallpapers SET
                    status = 'shown',
                    upvotes = 0,
                    favorite_path = NULL,
                    last_upvoted_at = NULL,
                    last_upvoted_seq = NULL
                WHERE id = ?
                """,
                (int(wallpaper_id),),
            )
        return wp

    def get_recent_history(self, limit: int = 30) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT h.seq, h.wallpaper_id, h.theme_id, h.solar_phase, h.was_replay,
                   h.shown_at, h.skipped_early,
                   w.title, w.author, w.source, w.status, w.upvotes,
                   t.name AS theme_name, t.slug AS theme_slug
            FROM history_log h
            LEFT JOIN wallpapers w ON w.id = h.wallpaper_id
            LEFT JOIN themes t ON t.id = h.theme_id
            ORDER BY h.seq DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_last_history_entry(self) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM history_log ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None

    def get_latest_theme_activity_ts(self, theme_id: int) -> float | None:
        """Return the latest Unix epoch timestamp across chat messages and feedback for a theme."""
        chat_row = self.conn.execute(
            "SELECT MAX(created_at) AS ts FROM chat_messages WHERE theme_id = ?",
            (theme_id,),
        ).fetchone()
        fb_row = self.conn.execute(
            "SELECT MAX(created_at) AS ts FROM feedback_events WHERE theme_id = ? OR scope = 'global'",
            (theme_id,),
        ).fetchone()
        stamps: list[float] = []
        for row in (chat_row, fb_row):
            if row is None or row["ts"] is None:
                continue
            try:
                val = float(row["ts"])
                if val > 0:
                    stamps.append(val)
            except (TypeError, ValueError):
                continue
        return max(stamps) if stamps else None

    def get_recent_feedback_with_prompts(
        self, theme_id: int, limit: int = 24
    ) -> list[dict[str, Any]]:
        """Return recent theme/global feedback enriched with wallpaper metadata and AI gen prompts."""
        rows = self.conn.execute(
            """
            SELECT f.id, f.wallpaper_id, f.theme_id, f.vote, f.reason_text,
                   f.solar_phase, f.created_at, f.scope,
                   w.source, w.title, w.gen_prompt, w.gen_model
            FROM feedback_events f
            LEFT JOIN wallpapers w ON w.id = f.wallpaper_id
            WHERE f.theme_id = ? OR f.scope = 'global'
            ORDER BY f.id DESC
            LIMIT ?
            """,
            (theme_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_recent_feedback(
        self, theme_id: int | None = None, limit: int = 40
    ) -> list[dict[str, Any]]:
        """Recent votes for one theme (theme_id) or for the global taste (None).

        A note only reaches the profiles its scope covers: theme-only notes are blanked for the
        global taste and global-only notes for the theme's taste. The votes themselves still count.
        """
        if theme_id is not None:
            rows = self.conn.execute(
                """
                SELECT f.id, f.wallpaper_id, f.theme_id, f.vote, CASE WHEN f.scope = 'global' THEN '' ELSE f.reason_text END AS reason_text, f.solar_phase, f.created_at, f.scope,
                       w.mean_luma, w.saturation, w.busyness, w.dominant_hue,
                       w.tags_json, w.title, w.source
                FROM feedback_events f
                JOIN wallpapers w ON w.id = f.wallpaper_id
                WHERE f.theme_id = ?
                ORDER BY f.created_at DESC
                LIMIT ?
                """,
                (theme_id, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT f.id, f.wallpaper_id, f.theme_id, f.vote, CASE WHEN f.scope = 'theme' THEN '' ELSE f.reason_text END AS reason_text, f.solar_phase, f.created_at, f.scope,
                       w.mean_luma, w.saturation, w.busyness, w.dominant_hue,
                       w.tags_json, w.title, w.source
                FROM feedback_events f
                JOIN wallpapers w ON w.id = f.wallpaper_id
                ORDER BY f.created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            try:
                d["tags"] = json.loads(d.pop("tags_json") or "[]")
            except json.JSONDecodeError:
                d["tags"] = []
            items.append(d)
        return items

    def get_feedback_visual_samples(self, theme_id: int | None = None) -> list[dict[str, Any]]:
        """Return visual feature vectors for upvoted/downvoted wallpapers."""
        if theme_id is not None:
            rows = self.conn.execute(
                """
                SELECT DISTINCT w.id, w.status, w.upvotes, w.mean_luma, w.saturation,
                       w.busyness, w.dominant_hue, w.tags_json, f.vote
                FROM feedback_events f
                JOIN wallpapers w ON w.id = f.wallpaper_id
                WHERE f.theme_id = ? AND w.mean_luma IS NOT NULL
                """,
                (theme_id,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT DISTINCT w.id, w.status, w.upvotes, w.mean_luma, w.saturation,
                       w.busyness, w.dominant_hue, w.tags_json, f.vote
                FROM feedback_events f
                JOIN wallpapers w ON w.id = f.wallpaper_id
                WHERE w.mean_luma IS NOT NULL
                """
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["tags"] = json.loads(d.pop("tags_json") or "[]")
            except json.JSONDecodeError:
                d["tags"] = []
            out.append(d)
        return out

    def get_cached_wallpapers_for_eviction(self, exclude_id: int | None = None) -> list[dict[str, Any]]:
        """List non-favorite cached wallpapers ordered oldest-shown first for LRU cleanup."""
        rows = self.conn.execute(
            """
            SELECT id, local_path, last_shown_at, created_at
            FROM wallpapers
            WHERE local_path IS NOT NULL
              AND status != 'favorite'
              AND (? IS NULL OR id != ?)
            ORDER BY (source = 'ai_gen' AND status = 'queued' AND show_count = 0) ASC,
                     COALESCE(last_shown_at, created_at) ASC
            """,
            (exclude_id, exclude_id),
        ).fetchall()
        return [dict(r) for r in rows]

    def count_ai_batch_since(self, batch: str, since: float) -> int:
        """AI wallpapers drawn by `batch` (e.g. 'overnight') since `since`, kept or not."""
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM wallpapers WHERE source = 'ai_gen' AND gen_batch = ? AND created_at >= ?",
            (batch, float(since)),
        ).fetchone()
        return int(row["c"]) if row else 0

    def count_rejected_ai_batch_since(self, batch: str, since: float) -> int:
        """AI wallpapers drawn by `batch` since `since` that were rejected (status='banned')."""
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM wallpapers WHERE source = 'ai_gen' AND gen_batch = ? AND created_at >= ? AND status = 'banned'",
            (batch, float(since)),
        ).fetchone()
        return int(row["c"]) if row else 0

    def count_unseen_ai_batch(self, batch: str) -> int:
        """AI wallpapers drawn by `batch` that are still queued and unseen."""
        row = self.conn.execute(
            """
            SELECT COUNT(*) AS c FROM wallpapers
            WHERE source = 'ai_gen' AND gen_batch = ? AND status = 'queued' AND show_count = 0
            """,
            (batch,),
        ).fetchone()
        return int(row["c"]) if row else 0

    def get_cycling_history(self, since: float, before: float) -> list[dict[str, Any]]:
        """Return historical wallpaper show events in `[since, before)` for overnight prediction."""
        rows = self.conn.execute(
            """
            SELECT h.shown_at, h.solar_phase, h.was_replay, h.skipped_early,
                   w.source, COALESCE(t.kind, 'custom') AS theme_kind
            FROM history_log h
            JOIN wallpapers w ON w.id = h.wallpaper_id
            LEFT JOIN themes t ON t.id = h.theme_id
            WHERE h.shown_at >= ? AND h.shown_at < ?
            ORDER BY h.shown_at ASC
            """,
            (float(since), float(before)),
        ).fetchall()
        return [dict(r) for r in rows]

    def queued_ai_by_phase(self, theme_id: int) -> dict[str, int]:
        """Unseen queued AI wallpapers with cached files for a theme, per solar phase."""
        rows = self.conn.execute(
            """
            SELECT wt.solar_phase AS phase, COUNT(*) AS c
            FROM wallpapers w
            JOIN wallpaper_themes wt ON wt.wallpaper_id = w.id
            WHERE wt.theme_id = ?
              AND w.source = 'ai_gen'
              AND w.status = 'queued'
              AND w.show_count = 0
              AND w.local_path IS NOT NULL
              AND w.local_path != ''
            GROUP BY wt.solar_phase
            """,
            (int(theme_id),),
        ).fetchall()
        return {str(r["phase"]): int(r["c"]) for r in rows}

    def count_favorites(self) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM wallpapers WHERE status = 'favorite'"
        ).fetchone()
        return int(row["c"]) if row else 0

    def add_chat_message(
        self,
        theme_id: int | None,
        role: str,
        text: str,
        *,
        picks: list[dict[str, Any]] | None = None,
        action: str = "none",
        provider: str = "",
    ) -> dict[str, Any]:
        """Persist one chat transcript message and optional 2x2 pick cards."""
        now = time.time()
        picks_payload = picks if isinstance(picks, list) else []
        picks_json = json.dumps(picks_payload)
        cur = self.conn.execute(
            """
            INSERT INTO chat_messages(theme_id, role, text, picks_json, action, provider, created_at)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            """,
            (theme_id, role, text, picks_json, action, provider, now),
        )
        self.conn.commit()
        return {
            "id": int(cur.lastrowid),
            "theme_id": theme_id,
            "role": role,
            "text": text,
            "picks": picks_payload,
            "action": action,
            "provider": provider,
            "created_at": now,
        }

    def get_chat_messages(
        self, theme_id: int | None = None, limit: int = 30
    ) -> list[dict[str, Any]]:
        """Return chat messages ordered oldest-to-newest for UI rendering."""
        lim = max(1, min(100, int(limit)))
        if theme_id is not None:
            rows = self.conn.execute(
                """
                SELECT id, theme_id, role, text, picks_json, action, provider, created_at
                FROM chat_messages
                WHERE theme_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (theme_id, lim),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT id, theme_id, role, text, picks_json, action, provider, created_at
                FROM chat_messages
                ORDER BY id DESC
                LIMIT ?
                """,
                (lim,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in reversed(rows):
            d = dict(row)
            try:
                d["picks"] = json.loads(d.pop("picks_json") or "[]")
            except json.JSONDecodeError:
                d["picks"] = []
            out.append(d)
        return out

    def clear_chat_messages(self, theme_id: int | None = None) -> int:
        """Delete chat messages for a theme (or all chat history when theme_id is None)."""
        if theme_id is not None:
            cur = self.conn.execute("DELETE FROM chat_messages WHERE theme_id = ?", (theme_id,))
        else:
            cur = self.conn.execute("DELETE FROM chat_messages")
        self.conn.commit()
        return int(cur.rowcount)

    def get_search_page(self, theme_id: int, phase: str) -> int:
        """Read persisted provider pagination cursor for `(theme_id, phase)`."""
        key = f"search_page:{int(theme_id)}:{phase}"
        val = self.get_meta(key, "1")
        try:
            return max(1, int(val or "1"))
        except ValueError:
            return 1

    def bump_search_page(self, theme_id: int, phase: str, max_page: int = 8) -> int:
        """Advance and persist the search page cursor `(1..max_page)`."""
        curr = self.get_search_page(theme_id, phase)
        nxt = (curr % max(1, max_page)) + 1
        self.set_meta(f"search_page:{int(theme_id)}:{phase}", str(nxt))
        return nxt

    def reset_search_page(self, theme_id: int) -> None:
        """Reset all phase page cursors for a theme back to page 1."""
        self.conn.execute(
            "DELETE FROM meta WHERE key LIKE ?",
            (f"search_page:{int(theme_id)}:%",),
        )
        self.conn.commit()

    def set_wallpaper_rejected(self, wp_id: int) -> None:
        """Mark an external candidate as rejected/banned without banning similar hashes."""
        self.conn.execute(
            "UPDATE wallpapers SET status = 'banned' WHERE id = ?",
            (int(wp_id),),
        )
        self.conn.commit()

    # ---- Music mood cache & ignored sources ----

    def get_track_mood_cache(self, cache_key: str) -> dict[str, Any] | None:
        """Return cached music classification & mood payload for `cache_key`, if present."""
        key = str(cache_key or "").strip()
        if not key:
            return None
        row = self.conn.execute(
            "SELECT * FROM track_mood_cache WHERE cache_key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["is_music"] = bool(d.get("is_music"))
        d["confidence"] = float(d.get("confidence") or 0.0)
        d["updated_at"] = float(d.get("updated_at") or 0.0)
        try:
            mood = json.loads(d.pop("mood_json") or "{}")
            d["mood"] = mood if isinstance(mood, dict) else {}
        except json.JSONDecodeError:
            d["mood"] = {}
        return d

    def upsert_track_mood_cache(
        self,
        cache_key: str,
        *,
        source: str,
        title: str,
        artist: str,
        album: str,
        is_music: bool,
        content_kind: str,
        confidence: float,
        mood: dict[str, Any],
        now: float | None = None,
    ) -> None:
        """Insert or update cached music classification and mood vector."""
        key = str(cache_key or "").strip()
        if not key:
            return
        ts = now if now is not None else time.time()
        cutoff = ts - 30.0 * 86400.0
        with self.conn:
            self.conn.execute(
                "DELETE FROM track_mood_cache WHERE updated_at < ?",
                (cutoff,),
            )
            self.conn.execute(
                """
                INSERT INTO track_mood_cache (
                    cache_key, source, title, artist, album,
                    is_music, content_kind, confidence, mood_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    source = excluded.source,
                    title = excluded.title,
                    artist = excluded.artist,
                    album = excluded.album,
                    is_music = excluded.is_music,
                    content_kind = excluded.content_kind,
                    confidence = excluded.confidence,
                    mood_json = excluded.mood_json,
                    updated_at = excluded.updated_at
                """,
                (
                    key,
                    str(source or ""),
                    str(title or ""),
                    str(artist or ""),
                    str(album or ""),
                    1 if is_music else 0,
                    str(content_kind or ""),
                    float(confidence),
                    json.dumps(mood if isinstance(mood, dict) else {}),
                    ts,
                ),
            )

    def list_ignored_music_sources(self) -> list[dict[str, Any]]:
        """List user-ignored non-music sources newest first."""
        rows = self.conn.execute(
            "SELECT * FROM ignored_music_sources ORDER BY created_at DESC, id DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def add_ignored_music_source(
        self,
        match_kind: str,
        match_value: str,
        label: str = "",
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Add or update an ignored music source rule."""
        kind = str(match_kind or "").strip().lower()
        if kind not in ("channel", "artist", "domain", "player", "title"):
            raise ValueError(f"Unsupported match_kind: {match_kind!r}")
        val = " ".join(str(match_value or "").split()).strip().lower()
        if not val:
            raise ValueError("match_value must not be empty")
        clean_label = " ".join(str(label or "").split()).strip()[:120] or val
        ts = now if now is not None else time.time()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO ignored_music_sources (match_kind, match_value, label, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(match_kind, match_value) DO UPDATE SET
                    label = CASE WHEN excluded.label != '' THEN excluded.label ELSE ignored_music_sources.label END
                """,
                (kind, val, clean_label, ts),
            )
        row = self.conn.execute(
            "SELECT * FROM ignored_music_sources WHERE match_kind = ? AND match_value = ?",
            (kind, val),
        ).fetchone()
        assert row is not None
        return dict(row)

    def remove_ignored_music_source(self, ignore_id: int) -> bool:
        """Delete an ignored music source rule by ID."""
        with self.conn:
            cur = self.conn.execute(
                "DELETE FROM ignored_music_sources WHERE id = ?", (int(ignore_id),)
            )
        return int(cur.rowcount) > 0

    def is_music_source_ignored(
        self,
        *,
        player: str = "",
        domain: str = "",
        channel: str = "",
        artist: str = "",
        title: str = "",
    ) -> bool:
        """Check whether a track/player matches any ignored music source rule."""
        raw_domain = " ".join(str(domain or "").split()).strip().lower()
        norm = {
            "player": " ".join(str(player or "").split()).strip().lower(),
            "domain": raw_domain.removeprefix("www."),
            "channel": " ".join(str(channel or "").split()).strip().lower(),
            "artist": " ".join(str(artist or "").split()).strip().lower(),
            "title": " ".join(str(title or "").split()).strip().lower(),
        }
        if not any(norm.values()) and not raw_domain:
            return False

        rows = self.conn.execute(
            "SELECT match_kind, match_value FROM ignored_music_sources"
        ).fetchall()
        for row in rows:
            kind = str(row["match_kind"])
            val = str(row["match_value"] or "").strip().lower()
            if not val:
                continue
            if kind == "domain":
                dom = raw_domain or norm["domain"]
                if dom and (dom == val or dom.endswith("." + val) or norm["domain"] == val):
                    return True
            elif kind == "channel":
                if norm["channel"] == val or (norm["artist"] and norm["artist"] == val):
                    return True
            elif kind == "artist":
                if norm["artist"] == val or (norm["channel"] and norm["channel"] == val):
                    return True
            elif norm.get(kind) == val:
                return True
        return False
