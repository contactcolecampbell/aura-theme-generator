"""Tests for learning "Why?" notes per theme, globally, or both."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aura.daemon import AuraDaemon
from aura.db import AuraDB
from aura.intelligence import classify_feedback_scope, classify_feedback_scope_llm
from aura.paths import get_paths

SKIING = {"kind": "custom", "name": "Skiing The Alps", "prompt": "skiing the alps"}


class TestHeuristic(unittest.TestCase):
    def test_subject_notes_stay_with_the_theme(self) -> None:
        self.assertEqual(classify_feedback_scope("more snow peaks", SKIING), "theme")
        self.assertEqual(classify_feedback_scope("love the chairlifts", SKIING), "theme")

    def test_quality_notes_go_global(self) -> None:
        self.assertEqual(classify_feedback_scope("too cluttered, not a technically good photo", SKIING), "global")
        self.assertEqual(classify_feedback_scope("No people please", SKIING), "global")
        self.assertEqual(classify_feedback_scope("too dark", SKIING), "global")

    def test_mixed_notes_go_to_both(self) -> None:
        self.assertEqual(classify_feedback_scope("blurry, but more powder skiing", SKIING), "both")

    def test_meta_themes_have_no_own_taste(self) -> None:
        self.assertEqual(classify_feedback_scope("more snow peaks", {"kind": "favorites"}), "global")
        self.assertEqual(classify_feedback_scope("", SKIING), "both")


class TestScopedFeedback(unittest.TestCase):
    def test_notes_only_reach_their_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AuraDB(Path(tmp) / "state.db")
            theme = db.get_active_theme()
            notes = {"theme": "more snow peaks", "global": "too cluttered", "both": "blurry powder"}
            for i, (scope, note) in enumerate(notes.items()):
                wp = db.upsert_wallpaper(source="openverse", external_id=f"n{i}", url_full=f"https://o/{i}.jpg")
                db.record_downvote(wp["id"], theme["id"], "day", reason=note, now=100.0 + i)
                self.assertTrue(db.set_feedback_scope(wp["id"], -1, scope))
            theme_reasons = {e["reason_text"] for e in db.get_recent_feedback(theme["id"])}
            global_reasons = {e["reason_text"] for e in db.get_recent_feedback(None)}
            self.assertEqual(theme_reasons, {"more snow peaks", "blurry powder", ""})
            self.assertEqual(global_reasons, {"too cluttered", "blurry powder", ""})
            # Votes still count everywhere; only the note text is scoped.
            self.assertEqual(len(db.get_recent_feedback(None)), 3)
            db.close()

    def test_scope_column_added_to_existing_database(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.db"
            db = AuraDB(path)
            db.conn.execute("ALTER TABLE feedback_events DROP COLUMN scope")
            db.conn.commit()
            db.close()
            db = AuraDB(path)  # reopening migrates
            cols = {row[1] for row in db.conn.execute("PRAGMA table_info(feedback_events)")}
            self.assertIn("scope", cols)
            db.close()


class TestDaemonLearning(unittest.TestCase):
    def _daemon(self, tmp: str) -> AuraDaemon:
        env = {
            "AURA_CONFIG_DIR": str(Path(tmp) / "cfg"),
            "AURA_DATA_DIR": str(Path(tmp) / "data"),
            "AURA_CACHE_DIR": str(Path(tmp) / "cache"),
            "AURA_COLOR_SCHEMES_DIR": str(Path(tmp) / "schemes"),
        }
        with patch.dict(os.environ, env):
            return AuraDaemon(get_paths())

    def test_note_scope_is_stored_before_learning(self) -> None:
        async def go() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                daemon = self._daemon(tmp)
                theme = daemon.db.get_active_theme()
                wp = daemon.db.upsert_wallpaper(source="openverse", external_id="d1", url_full="https://o/d1.jpg")
                daemon.db.record_upvote(wp["id"], theme["id"], "day", reason="too cluttered")
                with patch.object(daemon, "_update_taste_after_vote") as learn:
                    scope = await daemon._learn_from_note(wp["id"], 1, theme, "too cluttered")
                    learn.assert_called_once()
                self.assertEqual(scope, "global")
                row = daemon.db.conn.execute(
                    "SELECT scope FROM feedback_events WHERE wallpaper_id = ?", (wp["id"],)
                ).fetchone()
                self.assertEqual(row[0], "global")
                self.assertEqual(daemon._last_note["scope"], "global")
                self.assertEqual(daemon.build_state_payload()["last_note"]["scope"], "global")
                daemon.db.close()

        asyncio.run(go())

    def test_llm_decision_wins_over_the_quick_guess(self) -> None:
        async def go() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                daemon = self._daemon(tmp)
                theme = {**daemon.db.get_active_theme(), "kind": "custom"}
                wp = daemon.db.upsert_wallpaper(source="openverse", external_id="d2", url_full="https://o/d2.jpg")
                daemon.db.record_upvote(wp["id"], theme["id"], "day", reason="moody neon alleys")
                daemon.session = object()  # only needs to be non-None here
                with patch.object(daemon.llm, "resolve_backend", return_value=("gemini", "m", "k")), patch(
                    "aura.daemon.classify_feedback_scope_llm", new=AsyncMock(return_value="theme")
                ), patch.object(daemon, "_update_taste_after_vote"):
                    scope = await daemon._learn_from_note(wp["id"], 1, theme, "moody neon alleys")
                self.assertEqual(scope, "theme")  # heuristic alone would say "both"
                daemon.session = None
                daemon.db.close()

        asyncio.run(go())

    def test_llm_helper_parses_reply(self) -> None:
        async def go() -> None:
            llm = AsyncMock()
            llm.chat_json = AsyncMock(return_value=({"scope": "Both"}, "gemini"))
            got = await classify_feedback_scope_llm(None, llm, reason="x", theme_name="t", theme_prompt="p")
            self.assertEqual(got, "both")
            llm.chat_json = AsyncMock(return_value=({"scope": "elsewhere"}, "gemini"))
            self.assertIsNone(await classify_feedback_scope_llm(None, llm, reason="x", theme_name="t", theme_prompt="p"))

        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
