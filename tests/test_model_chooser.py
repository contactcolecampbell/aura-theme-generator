"""Tests for picking a heavier local model per scene from Cole's votes (aura.model_chooser)."""

from __future__ import annotations

import asyncio
import os
import random
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image

from aura.ai_image import GeneratedImage, GenerationResult
from aura.art_director import Scene
from aura.daemon import AuraDaemon
from aura.db import AuraDB
from aura.model_chooser import (
    MIN_EVIDENCE,
    ModelVote,
    choose_model,
    model_stats,
    style_tags,
    vote_weight,
)
from aura.paths import get_paths

KREA, ERNIE = "krea2-turbo", "ernie-image-turbo"
TOKYO, ALPS = 33, 8
ALLEY = "A narrow Tokyo alley at night in the rain, neon signs, a delivery scooter, people with umbrellas."
SLOPE = "A sunny Alpine powder bowl, a timber chalet, a chairlift and fresh ski tracks in the snow."


def _votes(model: str, vote: int, n: int, theme: int, phase: str, scene: str) -> list[ModelVote]:
    return [ModelVote(model, vote, theme, phase, scene) for _ in range(n)]


def _share(model: str, n: int = 400, **kwargs: Any) -> float:
    rng = random.Random(11)
    picks = [choose_model([KREA, ERNIE], rng=rng, last_used={}, **kwargs).model for _ in range(n)]
    return picks.count(model) / n


class TestStyleAndWeights(unittest.TestCase):
    def test_style_tags_group_subjects(self) -> None:
        self.assertTrue({"city", "neon", "water", "machines", "people"} <= style_tags(ALLEY))
        self.assertTrue({"snow", "landscape", "machines"} <= style_tags(SLOPE))
        self.assertEqual(style_tags(""), frozenset())

    def test_alike_scenes_weigh_more(self) -> None:
        tags = style_tags(ALLEY)
        same = vote_weight(ModelVote(KREA, 1, TOKYO, "night", ALLEY), theme_id=TOKYO, phase="night", tags=tags)
        other = vote_weight(ModelVote(KREA, 1, ALPS, "day", SLOPE), theme_id=TOKYO, phase="night", tags=tags)
        self.assertAlmostEqual(same, 1.0)
        self.assertLess(other, 0.25)
        self.assertGreater(other, 0.0)


class TestChooseModel(unittest.TestCase):
    def test_takes_turns_until_votes_add_up(self) -> None:
        kwargs: dict[str, Any] = dict(theme_id=TOKYO, phase="night", scene=ALLEY, votes=[], rng=random.Random(1))
        first = choose_model([KREA, ERNIE], last_used={}, **kwargs)
        self.assertEqual(first.model, KREA)  # neither drew yet: registry order
        self.assertFalse(first.learning)
        self.assertIn("taking turns", first.reason)
        self.assertEqual(choose_model([KREA, ERNIE], last_used={KREA: 10.0}, **kwargs).model, ERNIE)
        self.assertEqual(choose_model([KREA, ERNIE], last_used={KREA: 10.0, ERNIE: 20.0}, **kwargs).model, KREA)
        one_vote = _votes(KREA, 1, 1, TOKYO, "night", ALLEY)
        self.assertLess(sum(s.evidence for s in model_stats([KREA, ERNIE], one_vote, theme_id=TOKYO, phase="night", scene=ALLEY).values()), MIN_EVIDENCE)
        self.assertFalse(choose_model([KREA, ERNIE], last_used={}, **{**kwargs, "votes": one_vote}).learning)

    def test_learns_a_different_favourite_per_kind_of_scene(self) -> None:
        votes = [
            *_votes(KREA, 1, 3, TOKYO, "night", ALLEY),
            *_votes(ERNIE, -1, 3, TOKYO, "night", ALLEY),
            *_votes(ERNIE, 1, 3, ALPS, "day", SLOPE),
            *_votes(KREA, -1, 3, ALPS, "day", SLOPE),
        ]
        self.assertGreater(_share(KREA, theme_id=TOKYO, phase="night", scene=ALLEY, votes=votes), 0.85)
        self.assertGreater(_share(ERNIE, theme_id=ALPS, phase="day", scene=SLOPE, votes=votes), 0.85)
        choice = choose_model(
            [KREA, ERNIE], theme_id=TOKYO, phase="night", scene=ALLEY, votes=votes,
            last_used={}, rng=random.Random(3), labels={KREA: "Krea 2", ERNIE: "ERNIE"},
        )
        self.assertTrue(choice.learning)
        self.assertTrue(choice.reason.startswith("liked for scenes like this: Krea 2"))
        self.assertGreater(choice.stats[KREA].like_rate, choice.stats[ERNIE].like_rate)

    def test_a_mild_preference_still_gives_the_other_model_turns(self) -> None:
        votes = [
            *_votes(KREA, 1, 2, TOKYO, "night", ALLEY),
            *_votes(KREA, -1, 1, TOKYO, "night", ALLEY),
            *_votes(ERNIE, 1, 1, TOKYO, "night", ALLEY),
            *_votes(ERNIE, -1, 2, TOKYO, "night", ALLEY),
        ]
        krea = _share(KREA, theme_id=TOKYO, phase="night", scene=ALLEY, votes=votes)
        self.assertGreater(krea, 0.55)
        self.assertLess(krea, 0.9)

    def test_single_or_no_candidate(self) -> None:
        only = choose_model(
            [ERNIE], theme_id=None, phase="", scene="", votes=[], last_used={}, rng=random.Random(),
            labels={ERNIE: "ERNIE"},
        )
        self.assertEqual((only.model, only.reason), (ERNIE, "only ERNIE is downloaded"))
        with self.assertRaises(ValueError):
            choose_model([], theme_id=None, phase="", scene="", votes=[], last_used={}, rng=random.Random())


class TestModelVotesDB(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = AuraDB(Path(self.tmp.name) / "state.db")
        self.theme = self.db.get_active_theme()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _ai(self, ext: str, model: str, now: float) -> int:
        wp = self.db.upsert_wallpaper(
            source="ai_gen", external_id=ext, url_full="", gen_prompt=ALLEY, gen_model=model, now=now
        )
        return int(wp["id"])

    def test_current_verdicts_and_usage(self) -> None:
        liked, hidden, unsaved = self._ai("a", KREA, 1.0), self._ai("b", ERNIE, 2.0), self._ai("c", KREA, 3.0)
        self._ai("d", ERNIE, 4.0)  # drawn, no vote
        other = self.db.upsert_wallpaper(source="wallhaven", external_id="w", url_full="https://x/y.jpg")
        tid = self.theme["id"]
        self.db.record_upvote(liked, tid, "night", favorite_path="/tmp/a.jpg", now=5.0)
        self.db.record_downvote(hidden, tid, "day", reason="cliffs look weird")
        self.db.record_upvote(unsaved, tid, "night", favorite_path="/tmp/c.jpg", now=6.0)
        self.db.remove_favorite(unsaved)  # un-saving takes the like back
        self.db.record_upvote(int(other["id"]), tid, "night", favorite_path="/tmp/w.jpg", now=7.0)

        votes = sorted(self.db.get_model_votes([KREA, ERNIE]), key=lambda v: v["model"])
        self.assertEqual(
            [(v["model"], v["vote"], v["phase"], v["theme_id"]) for v in votes],
            [(ERNIE, -1, "day", tid), (KREA, 1, "night", tid)],
        )
        self.assertEqual(votes[1]["scene"], ALLEY)
        self.assertEqual(self.db.get_model_votes([]), [])
        self.assertEqual(self.db.get_wallpaper(liked)["gen_model"], KREA)

        usage = self.db.get_model_usage([KREA, ERNIE, "z-image-turbo"])
        self.assertEqual(usage[KREA], {"made": 2, "last": 3.0})
        self.assertEqual(usage[ERNIE], {"made": 2, "last": 4.0})
        self.assertNotIn("z-image-turbo", usage)

        self.assertTrue(self.db.undo_downvote(hidden, status="queued", local_path=None, favorite_path=None))
        self.assertEqual([v["model"] for v in self.db.get_model_votes([KREA, ERNIE])], [KREA])


def _env(tmp: str) -> dict[str, str]:
    return {
        "AURA_CONFIG_DIR": str(Path(tmp) / "cfg"),
        "AURA_DATA_DIR": str(Path(tmp) / "data"),
        "AURA_CACHE_DIR": str(Path(tmp) / "cache"),
        "AURA_COLOR_SCHEMES_DIR": str(Path(tmp) / "schemes"),
    }


def _installed(_dir: Path, _bin: Path, key: str = "") -> dict[str, Any]:
    return {"installed": True, "missing": [], "model": key, "label": key, "weight": "heavy"}


class TestDaemonAutoModel(unittest.TestCase):
    def test_auto_resolves_to_a_heavy_model_that_fits_in_free_ram(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
            daemon = AuraDaemon(get_paths())
            daemon.config.local_ai_model = "auto"
            theme = daemon.db.get_active_theme()
            with patch("aura.daemon.local_model_status", side_effect=_installed):
                with patch("aura.daemon.free_ram_gb", return_value=64.0):
                    key, reason = daemon._resolve_local_model(theme, "night", ALLEY)
                    self.assertEqual((key, reason), (KREA, "taking turns until your votes say more"))
                with patch("aura.daemon.free_ram_gb", return_value=13.0):  # Krea needs 14.5, ERNIE 12.5
                    key, reason = daemon._resolve_local_model(theme, "night", ALLEY)
                    self.assertEqual(key, ERNIE)
                    self.assertTrue(reason.endswith("ERNIE fits in the free RAM"))
            daemon.config.local_ai_model = KREA
            self.assertEqual(daemon._resolve_local_model(theme, "night", ALLEY), (KREA, ""))
            status = daemon.image_generation_status()
            auto = [m for m in status["local_models"] if m["key"] == "auto"]
            self.assertEqual(auto[0]["label"], "Alternate Krea 2 and ERNIE")
            self.assertEqual(status["model_votes"][KREA], {"made": 0, "liked": 0, "disliked": 0})
            daemon.db.close()

    def test_generated_wallpaper_remembers_its_model_and_models_alternate(self) -> None:
        async def go() -> None:
            with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _env(tmp)):
                daemon = AuraDaemon(get_paths())
                daemon.config.local_ai_model = "auto"
                daemon.config.ai_wallpapers_enabled = True
                daemon.config.local_ai_enabled = True
                daemon.session = MagicMock()
                theme = daemon.db.get_active_theme()
                used: list[str] = []

                async def fake_generate(_session: Any, **kwargs: Any) -> GenerationResult:
                    key = kwargs["local_model_key"]
                    used.append(key)
                    path = daemon.paths.wallpapers_cache_dir / f"ai_gen_{len(used)}.jpg"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    Image.new("RGB", (64, 40), (20 * len(used), 30, 60)).save(path)
                    return GenerationResult(
                        image=GeneratedImage(path, "local", key, f"x{len(used)}", 64, 40)
                    )

                scene = Scene(prompt=ALLEY, scene=ALLEY, title="AI: Alley", imaginative=False, provider="gemini")
                with patch("aura.daemon.local_model_status", side_effect=_installed), patch(
                    "aura.daemon.free_ram_gb", return_value=64.0
                ), patch("aura.daemon.generate_ai_wallpaper_detailed", side_effect=fake_generate), patch.object(
                    daemon, "_has_ai_image_key", return_value=True
                ), patch.object(daemon, "_direct_ai_scene", new=AsyncMock(return_value=scene)), patch.object(
                    daemon.llm, "_get_key", return_value=None
                ), patch.object(daemon, "_cloudflare_token", return_value=None):
                    solar = daemon.solar.current_state(solar_mode=daemon.config.solar_mode)
                    for _ in range(3):
                        item = await daemon._generate_and_stage_ai_wallpaper(
                            theme, solar_phase="night", effective_is_dark=True, solar_state=solar,
                            taste={}, prompt_terms=[], boost_tags=[], avoid_tags=[], vis_pref=None,
                            recent_sources=[], allow_relaxed_luma=True,
                        )
                        assert item is not None
                        self.assertEqual(daemon.db.get_wallpaper(item["id"])["gen_model"], used[-1])
                self.assertEqual(used, [KREA, ERNIE, KREA])
                daemon.db.close()

        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
