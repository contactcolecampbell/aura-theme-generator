"""Theme name, brief and description (Cole, 2026-12-04): the name is only a label and creates the
theme, the brief comes from the chat, renaming is allowed, and the AI writes a description unless
the user wrote one."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

from aura.art_director import _taste_lines
from aura.daemon import AuraDaemon
from aura.db import AuraDB
from aura.paths import get_paths
from aura.theme_card import card_inputs, clean_name, write_theme_card
from tests.test_art_director import FakeLLM
from tests.test_overnight import _env


class CardLLM(FakeLLM):
    def status(self) -> dict[str, Any]:
        return {}


class NoLLM(FakeLLM):
    def resolve_backend(self) -> tuple[str, str, str | None]:
        return ("none", "", None)


class TestNames(unittest.TestCase):
    def test_names_are_labels(self) -> None:
        self.assertEqual(clean_name("skiing the alps"), "Skiing The Alps")
        self.assertEqual(clean_name("  Tokyo   by Night "), "Tokyo by Night")  # typed casing is kept
        self.assertEqual(len(clean_name("x" * 90)), 40)

    def test_create_rename_and_describe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            db = AuraDB(get_paths().db_path)
            theme, created = db.create_or_activate_theme("cozy cabins")
            self.assertTrue(created)
            self.assertEqual((theme["name"], theme["prompt"], theme["slug"]), ("Cozy Cabins", "cozy cabins", "cozy-cabins"))
            self.assertEqual((theme["description"], theme["description_source"]), ("", ""))

            self.assertEqual(db.rename_theme(theme["id"], "Winter Hideaways"), "")
            renamed = db.get_theme(theme["id"])
            self.assertEqual((renamed["name"], renamed["slug"], renamed["prompt"]),
                             ("Winter Hideaways", "cozy-cabins", "cozy cabins"))  # only the label changes
            other, _ = db.create_or_activate_theme("tokyo streets")
            self.assertIn("already a theme", db.rename_theme(other["id"], "winter hideaways"))
            self.assertIn("own themes", db.rename_theme(db.get_theme("discover")["id"], "Explore"))
            self.assertEqual(db.rename_theme(other["id"], "   "), "Enter a name first.")

            db.set_theme_description(theme["id"], "Log cabins in deep snow at dusk.", "ai")
            self.assertEqual(db.get_theme(theme["id"])["description_source"], "ai")
            db.set_theme_description(theme["id"], "", "user")  # emptied: nobody's
            self.assertEqual(db.get_theme(theme["id"])["description_source"], "")
            db.set_theme_prompt(theme["id"], "log cabins in deep snow at dusk")
            self.assertEqual(db.get_theme(theme["id"])["prompt"], "log cabins in deep snow at dusk")
            db.conn.close()


THEME = {"name": "Tokyo Streets", "prompt": "tokyo streets", "description": "", "description_source": "",
         "taste_profile": {"steering_notes": ["shift the theme toward northern snowy hokkaido and sapporo"]}}
CHAT = [{"role": "user", "text": "more snow please"}, {"role": "assistant", "text": "Sure!"},
        {"role": "user", "text": "shift the theme toward northern snowy hokkaido and sapporo"}]


class TestCardWriter(unittest.TestCase):
    def test_brief_comes_from_the_chat(self) -> None:
        llm = FakeLLM({"brief": "snowy Sapporo and Hokkaido backstreets at night",
                       "description": "Snowy backstreets of Sapporo and Hokkaido after dark, lit by izakaya lanterns."})
        inputs = card_inputs(THEME, CHAT)
        self.assertEqual(inputs["chat"], ["more snow please", "shift the theme toward northern snowy hokkaido and sapporo"])
        card = asyncio.run(write_theme_card(llm, MagicMock(), inputs, rewrite_brief=True))
        self.assertEqual(card["brief"], "snowy Sapporo and Hokkaido backstreets at night")
        self.assertTrue(card["description"].startswith("Snowy backstreets"))
        sent = llm.calls[0]["messages"][0]["content"]
        self.assertIn('Theme name: "Tokyo Streets"', sent)
        self.assertIn("- more snow please", sent)
        self.assertIn("only a label", llm.calls[0]["system_prompt"])

    def test_new_theme_keeps_its_brief_and_bad_answers_change_nothing(self) -> None:
        llm = FakeLLM({"brief": "something else entirely", "description": "Neon alleys."})
        card = asyncio.run(write_theme_card(llm, MagicMock(), card_inputs(THEME, []), rewrite_brief=False))
        self.assertEqual(card["brief"], "tokyo streets")
        self.assertIn("Keep the current brief", llm.calls[0]["messages"][0]["content"])
        one_word = FakeLLM({"brief": "Tokyo", "description": ""})
        card = asyncio.run(write_theme_card(one_word, MagicMock(), card_inputs(THEME, []), rewrite_brief=True))
        self.assertEqual(card["brief"], "tokyo streets")
        self.assertIsNone(asyncio.run(write_theme_card(FakeLLM(None), MagicMock(), card_inputs(THEME, []), rewrite_brief=True)))
        self.assertIsNone(asyncio.run(write_theme_card(NoLLM(), MagicMock(), card_inputs(THEME, []), rewrite_brief=True)))

    def test_description_reads_under_the_name(self) -> None:
        llm = FakeLLM({"brief": "snowy Sapporo streets and alleys", "description": "This theme displays snowy alleys."})
        card = asyncio.run(write_theme_card(llm, MagicMock(), card_inputs(THEME, []), rewrite_brief=True))
        self.assertEqual(card["description"], "Snowy alleys.")
        rules = llm.calls[0]["system_prompt"]
        self.assertIn("Never mention time of day", rules)
        self.assertIn("(the 25% stays out)", rules)

    def test_a_users_description_is_their_direction(self) -> None:
        mine = dict(THEME, description="Quiet snowy towns in northern Japan", description_source="user")
        inputs = card_inputs(mine, [])
        self.assertEqual(inputs["user_description"], "Quiet snowy towns in northern Japan")
        self.assertEqual(card_inputs(dict(mine, description_source="ai"), [])["user_description"], "")
        llm = FakeLLM({"brief": "quiet snowy towns in northern Japan", "description": "x"})
        asyncio.run(write_theme_card(llm, MagicMock(), inputs, rewrite_brief=True))
        self.assertIn("their direction", llm.calls[0]["messages"][0]["content"])


class TestDirection(unittest.TestCase):
    def test_summary_reaches_the_scene_writer(self) -> None:
        text = "\n".join(_taste_lines({"direction": "Monorails only sometimes.", "steering_notes": ["a1", "b2", "c3"]}, {}))
        self.assertIn("Monorails only sometimes.", text)
        self.assertNotIn("a1", text)
        self.assertIn("c3", text)


class TestDaemonCards(unittest.TestCase):
    def _run(self, daemon: AuraDaemon, llm: Any, coro_fn: Any) -> Any:
        async def go() -> Any:
            out = await coro_fn()
            for task in list(daemon._bg_tasks):
                await task
            return out
        with patch.object(daemon, "llm", llm), patch.object(daemon, "emit_state_changed"):
            return asyncio.run(go())

    def test_edit_and_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon = AuraDaemon(get_paths())
            daemon.session = MagicMock()
            theme, _ = daemon.db.create_or_activate_theme("tokyo streets")
            daemon.db.add_chat_message(theme["id"], "user", "shift toward snowy sapporo")
            llm = CardLLM({"brief": "snowy Sapporo backstreets at night", "description": "Snowy Sapporo backstreets."})
            self.assertTrue(self._run(daemon, llm, lambda: daemon._refresh_theme_card(theme["id"], rewrite_brief=True)))
            t = daemon.db.get_theme(theme["id"])
            self.assertEqual((t["prompt"], t["description"], t["description_source"]),
                             ("snowy Sapporo backstreets at night", "Snowy Sapporo backstreets.", "ai"))

            # Saving the form unchanged keeps the AI's description the AI's.
            llm = CardLLM()
            res = self._run(daemon, llm, lambda: daemon.handle_edit_theme(
                "tokyo-streets", name="Tokyo Streets", description="Snowy Sapporo backstreets."))
            self.assertTrue(res["ok"])
            self.assertEqual(daemon.db.get_theme(theme["id"])["description_source"], "ai")
            self.assertEqual(llm.calls, [])

            # Rename and write their own description: kept, and it rewrites the brief.
            llm = CardLLM({"brief": "quiet snowy towns of northern Japan", "description": "AI words"})
            res = self._run(daemon, llm, lambda: daemon.handle_edit_theme(
                "tokyo-streets", name="Northern Japan", description="Quiet snowy towns of northern Japan"))
            t = daemon.db.get_theme(theme["id"])
            self.assertEqual((t["name"], t["slug"]), ("Northern Japan", "tokyo-streets"))
            self.assertEqual((t["description"], t["description_source"]), ("Quiet snowy towns of northern Japan", "user"))
            self.assertEqual(t["prompt"], "quiet snowy towns of northern Japan")
            names = [x["name"] for x in res["state"]["themes"]]
            self.assertIn("Northern Japan", names)
            self.assertEqual(res["state"]["active_theme"]["description_source"], "user")

            # Emptied: the AI writes one again.
            llm = CardLLM({"brief": "quiet snowy towns of northern Japan", "description": "Snowy northern towns."})
            self._run(daemon, llm, lambda: daemon.handle_edit_theme("tokyo-streets", description=""))
            t = daemon.db.get_theme(theme["id"])
            self.assertEqual((t["description"], t["description_source"]), ("Snowy northern towns.", "ai"))

            res = self._run(daemon, CardLLM(), lambda: daemon.handle_edit_theme("discover", name="Explore"))
            self.assertFalse(res["ok"])
            daemon.db.conn.close()


if __name__ == "__main__":
    unittest.main()
