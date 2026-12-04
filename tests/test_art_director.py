"""Tests for AI wallpaper art direction, its examples, and reading wishes in "Why?" notes."""

from __future__ import annotations

import asyncio
import os
import random
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from aura.art_director import (
    FLYING_SHARE,
    FLYING_TOUCH_MODEL,
    HOUSE_RULES,
    TOUCH_FLYING,
    TOUCH_GROUNDED,
    TOUCH_OFF,
    TOUCH_ON,
    Scene,
    build_request,
    direct_scene,
    drawn_flying_touch,
    pick_flying_touch,
    select_examples,
    wants_flying_touch,
    wants_imaginative_touch,
)
from aura.daemon import AuraDaemon
from aura.db import AuraDB
from aura.intelligence import distill_taste_profile_deterministic, note_wishes
from aura.paths import get_paths

SCENE = (
    "A narrow Tokyo side street at night in steady rain, red paper lanterns glowing over wet "
    "stone, a figure with a clear umbrella far down the lane, 35mm on Cinestill 800T."
)


class FakeLLM:
    """Answers chat_json with queued replies and records what it was asked."""

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    def resolve_backend(self) -> tuple[str, str, str | None]:
        return ("gemini", "fake", "key")

    async def chat_json(self, session: Any, **kwargs: Any) -> tuple[Any, str]:
        self.calls.append(kwargs)
        return (self.replies.pop(0) if self.replies else None), "gemini"


def _ex(theme: str, vote: int, scene: str, theme_id: int | None = None, note: str = "") -> dict[str, Any]:
    return {"theme_name": theme, "theme_id": theme_id, "vote": vote, "scene": scene, "note": note}


class TestImagination(unittest.TestCase):
    def test_odds_follow_the_setting(self) -> None:
        rng = random.Random(7)
        self.assertFalse(any(wants_imaginative_touch("never", rng) for _ in range(200)))
        sometimes = sum(wants_imaginative_touch("sometimes", rng) for _ in range(2000)) / 2000
        often = sum(wants_imaginative_touch("often", rng) for _ in range(2000)) / 2000
        self.assertAlmostEqual(sometimes, 0.33, delta=0.05)
        self.assertAlmostEqual(often, 0.66, delta=0.05)


class TestRequest(unittest.TestCase):
    def test_examples_put_this_theme_first_then_mix_loved_and_rejected(self) -> None:
        examples = [
            _ex("Ocean", -1, "whale in clouds"),
            _ex("Tokyo Streets", 1, "lantern street", theme_id=33),
            _ex("Desert", 1, "derelict hull"),
            _ex("Coast", -1, "galaxy beam"),
            _ex("tokyo streets", -1, "koi in the air"),
        ]
        picked = select_examples(examples, theme_id=33, theme_name="Tokyo Streets", limit=4)
        self.assertEqual([p["scene"] for p in picked[:2]], ["lantern street", "koi in the air"])
        self.assertEqual({p["vote"] for p in picked[2:]}, {1, -1})

    def test_request_carries_rules_phase_taste_examples_and_variety(self) -> None:
        system, user = build_request(
            theme_name="Tokyo Streets",
            theme_prompt="tokyo streets",
            theme_kind="custom",
            solar_phase="night",
            is_dark=True,
            theme_taste={"likes": ["narrow alleyways"], "avoid_subjects": ["distant skylines"]},
            global_taste={"aesthetic_rubric": ["high technical quality"]},
            examples=[_ex("Ocean", -1, "A humpback whale breaches out of a sea of clouds", note="whale is out of place")],
            recent_scenes=["A rainy alley with red neon"],
            favorite_titles=[],
            imaginative=True,
        )
        self.assertIn("Never: animals or creatures outside their real habitat", system)
        self.assertIn(TOUCH_ON, system)
        self.assertIn("Night: a low-key dark exposure", user)
        self.assertIn("narrow alleyways", user)
        self.assertIn("distant skylines", user)
        self.assertIn("high technical quality", user)
        self.assertIn('REJECTED [Ocean] A humpback whale breaches out of a sea of clouds (their note: "whale is out of place")', user)
        self.assertIn("make this one clearly different", user)
        plain, _ = build_request(
            theme_name="Tokyo Streets", theme_prompt="tokyo streets", theme_kind="custom",
            solar_phase="day", is_dark=False, theme_taste={}, global_taste={}, examples=[],
            recent_scenes=[], favorite_titles=[], imaginative=False,
        )
        self.assertIn(TOUCH_OFF, plain)


class TestDirectScene(unittest.TestCase):
    def _direct(self, llm: FakeLLM, **kwargs: Any):  # noqa: ANN202
        args = dict(theme_name="Tokyo Streets", theme_prompt="tokyo streets", solar_phase="night", is_dark=True)
        args.update(kwargs)
        return asyncio.run(direct_scene(None, llm, **args))  # type: ignore[arg-type]

    def test_scene_becomes_a_full_prompt_with_title(self) -> None:
        llm = FakeLLM({"scene": SCENE, "title": "Lantern lane in the rain"})
        scene = self._direct(llm, imaginative=True)
        assert scene is not None
        self.assertEqual(scene.scene, SCENE)
        self.assertEqual(scene.title, "AI: Lantern lane in the rain")
        self.assertTrue(scene.prompt.startswith(SCENE))
        self.assertIn("low-key dark exposure", scene.prompt)
        self.assertIn("no text overlays", scene.prompt)
        self.assertTrue(scene.imaginative)
        self.assertEqual(llm.calls[0]["keep_alive"], "0s")

    def test_forbidden_subject_is_rewritten_once_then_given_up(self) -> None:
        planet = {"scene": SCENE + " A ringed planet hangs over the rooftops.", "title": "x"}
        llm = FakeLLM(planet, {"scene": SCENE, "title": "Second try"})
        scene = self._direct(llm)
        assert scene is not None
        self.assertEqual(scene.title, "AI: Second try")
        self.assertIn("breaks rule 8", llm.calls[1]["messages"][-1]["content"])
        self.assertIsNone(self._direct(FakeLLM(planet, planet)))

    def test_drones_and_air_cars_are_rewritten(self) -> None:
        # Cole, 2026-12-03: too many drones; flying things should blend into the scene. Image models
        # draw "drone" as a quadcopter whatever shape the scene asks for, and air-cars drew badly.
        for extra in (
            " A sleek teardrop-shaped observation drone hovers above the lanterns.",
            " A delivery quadcopter crosses the lane.",
            " A small craft with four rotors hangs overhead.",
            " An air-taxi with quiet propellers glides past.",
            " A slim air taxi drifts between the rooftops.",
            " An eVTOL shuttle lifts off a helipad.",
            " A small flying saucer glides over the ridge.",
            # Air-cars the art director wrote on its own (2026-12-03).
            " In the distance, a sleek, wingless flying craft glides silently between the towers.",
            " A distant, smooth-hulled air-car with faint teal running lights drifts over the rooftops.",
            " A hover-car idles above the crossing.",
        ):
            for flying in ("", "lanterns"):  # even when a flying touch was asked for
                llm = FakeLLM({"scene": SCENE + extra, "title": "x"}, {"scene": SCENE, "title": "Second try"})
                scene = self._direct(llm, imaginative=bool(flying), flying=flying)
                assert scene is not None, extra
                self.assertEqual(scene.scene, SCENE)
                self.assertIn("breaks rule 7", llm.calls[1]["messages"][-1]["content"])
        air_car = SCENE + " Far above, a sleek air-car with a smooth glass canopy glides between the towers."
        self.assertEqual(self._direct(FakeLLM({"scene": air_car, "title": "x"}), theme_name="Flying Cars", theme_prompt="flying cars").scene, air_car)
        drone = {"scene": SCENE + " A racing drone banks through the gate.", "title": "x"}
        self.assertIsNotNone(self._direct(FakeLLM(drone), theme_name="Drone Racing", theme_prompt="drone racing"))
        for fine in (  # everyday words the checks must leave alone
            " The cold air carries the smell of ramen and a cup rests on its saucer.",
            " Behind them a craft beer bar glows and the night sky carries a faint haze.",
            " A few paper lanterns drift at roof height, glowing softly in the rain.",
        ):
            llm = FakeLLM({"scene": SCENE + fine, "title": "x"})
            self.assertEqual(self._direct(llm).scene, SCENE + fine)
            self.assertEqual(len(llm.calls), 1)
        system, _ = build_request(
            theme_name="Tokyo Streets", theme_prompt="tokyo streets", theme_kind="custom",
            solar_phase="night", is_dark=True, theme_taste={}, global_taste={}, examples=[],
            recent_scenes=[], favorite_titles=[], imaginative=True,
        )
        self.assertIn("Never a drone or quadcopter", system)
        self.assertIn("No flying craft unless the theme is about them or the next paragraph asks for one", system)
        self.assertIn("No spotlights or searchlights", system)
        self.assertIn(TOUCH_GROUNDED, system)  # no flying touch when asked directly
        # Described in the rules, flying things turned up in scenes that had not asked for one.
        for words in ("air-car", "smooth-hulled", "airship", "hot-air", "rescue air-car", "delivery drones", "lantern, drone"):
            self.assertNotIn(words, system)

    def test_flying_touches_are_the_ones_cole_liked(self) -> None:
        # Verdicts on the 2026-12-04 renders: street lanterns great; hot-air balloons and lantern
        # balloons in the Alps "too perfect against a very rough and weathering atmosphere"; alpine
        # airships great but slightly out of place; kites, gliders and aerostats out; air-cars bad.
        self.assertEqual(set(TOUCH_FLYING), {"lanterns", "airship"})
        text = " ".join(TOUCH_FLYING.values()).lower()
        for gone in ("kite", "glider", "aerostat", "air-car", "drone", "craft", "beam", "balloon"):
            self.assertNotIn(gone, text)
        lanterns, airship = TOUCH_FLYING["lanterns"], TOUCH_FLYING["airship"]
        self.assertIn("Set the scene down in a town or city's streets, alleys, markets or harbor", lanterns)
        self.assertIn("never in the mountains or open country", lanterns)
        self.assertNotIn("airship", lanterns)  # one thing per instruction: given both, it mixed them up
        self.assertNotIn("lantern", airship)
        self.assertIn("faded, stained grey canvas", airship)  # "patched" came out as quilt squares (flying-live4)
        self.assertIn("as long as a row of houses", airship)  # "small" came out toy-sized beside the mast
        self.assertIn("never down in a narrow street, alley or courtyard", airship)  # it put one at roof height there
        # flying-live3: drifting far off over the Alps, every airship was "out of place. There needs
        # to be a purpose for anything being in frame ... docked at a mast or something like that".
        self.assertIn("moored by its nose to the top of a tall, rust-streaked steel lattice mooring mast", airship)
        self.assertIn("Never an airship flying free across the sky", airship)
        # flying-live5: perspective, light and scale were off and the airship had become the subject;
        # flying things "should be placed only as relevant to the photo and don't need to be in
        # every render".
        self.assertIn("The place is the subject and the airship a supporting detail in the background", airship)
        self.assertIn("lit only by the scene's own light", airship)
        self.assertIn("same eye level and lens as the rest of the photograph", airship)
        for touch in (lanterns, airship):
            self.assertIn("Use it only if the place you picture has a natural spot for it", touch)
        self.assertEqual(FLYING_SHARE, 0.15)
        self.assertNotIn("far off", airship)
        self.assertIn("never clean or brand-new against a rough scene", TOUCH_ON)  # every touch
        self.assertIn("It has a purpose there that the frame shows", TOUCH_ON)
        self.assertIn("Everything in the frame has a reason to be where it is.", HOUSE_RULES)
        self.assertEqual(FLYING_TOUCH_MODEL, "krea2-turbo")
        self.assertEqual(drawn_flying_touch("Far off, a slender airship drifts over the ridge."), "airship")
        self.assertEqual(drawn_flying_touch("A few paper lanterns drift at roof height."), "lanterns")
        self.assertEqual(drawn_flying_touch("Red paper lanterns hang under the eaves."), "")

    def test_flying_touch_suits_the_theme_and_comes_after_dark(self) -> None:
        rng = random.Random(3)
        self.assertAlmostEqual(sum(wants_flying_touch(rng) for _ in range(4000)) / 4000, FLYING_SHARE, delta=0.03)
        self.assertEqual(pick_flying_touch("Tokyo Streets tokyo streets"), "lanterns")
        self.assertEqual(pick_flying_touch("Skiing The Alps skiing the alps"), "airship")
        # Only where the theme's places call for one: none for a theme that is both or neither.
        self.assertEqual(pick_flying_touch("Christmas christmas lights, snow and warmth"), "")
        self.assertEqual(pick_flying_touch("Cyberpunk Landscapes neon city landscapes"), "")
        args: dict[str, Any] = dict(
            theme_name="Tokyo Streets", theme_prompt="tokyo streets", theme_kind="custom", solar_phase="night",
            is_dark=True, theme_taste={}, global_taste={}, examples=[], recent_scenes=[], favorite_titles=[],
        )
        lanterns, _ = build_request(imaginative=True, flying="lanterns", **args)
        grounded, _ = build_request(imaginative=True, flying="", **args)
        plain, _ = build_request(imaginative=False, flying="lanterns", **args)
        by_day, _ = build_request(imaginative=True, flying="airship", **dict(args, solar_phase="day", is_dark=False))
        self.assertIn(TOUCH_FLYING["lanterns"], lanterns)
        self.assertNotIn(TOUCH_GROUNDED, lanterns)
        self.assertIn(TOUCH_GROUNDED, grounded)
        self.assertIn(TOUCH_OFF, plain)
        self.assertNotIn(TOUCH_FLYING["lanterns"], plain)
        self.assertIn(TOUCH_GROUNDED, by_day)  # by day the airship looked pasted on
        airship = SCENE + " Far off, a slender airship drifts high over the city in the rain."
        alps = dict(theme_name="Skiing The Alps", theme_prompt="skiing the alps")
        llm = FakeLLM({"scene": airship, "title": "x"})
        self.assertEqual(self._direct(llm, imaginative=True, flying=True, **alps).flying, "airship")
        self.assertIn(TOUCH_FLYING["airship"], llm.calls[0]["system_prompt"])
        tokyo = FakeLLM({"scene": SCENE + " A few paper lanterns drift at roof height.", "title": "x"})
        self.assertEqual(self._direct(tokyo, imaginative=True, flying=True).flying, "lanterns")
        self.assertIn(TOUCH_FLYING["lanterns"], tokyo.calls[0]["system_prompt"])
        day = FakeLLM({"scene": airship, "title": "x"})
        self.assertEqual(self._direct(day, imaginative=True, flying=True, solar_phase="day", is_dark=False).flying, "")
        self.assertEqual(self._direct(FakeLLM({"scene": airship, "title": "x"}), imaginative=False, flying=True).flying, "")
        self.assertEqual(self._direct(FakeLLM({"scene": airship, "title": "x"}), imaginative=True, flying="balloons").flying, "")
        # A moored airship's mast in a narrow alley (flying-live4 #9) is written again.
        alley = {"scene": SCENE + " A mooring mast rises from the snowy alley, an airship moored to it.", "title": "x"}
        roof = {"scene": SCENE + " Above the rooftops an airship is moored to a mast.", "title": "x"}
        llm = FakeLLM(alley, roof)
        self.assertEqual(self._direct(llm, imaginative=True, flying="airship").scene, roof["scene"])
        self.assertIn('cannot stand there ("alley")', llm.calls[1]["messages"][-1]["content"])
        llm = FakeLLM(alley)  # lanterns may drift down any alley
        self.assertEqual(self._direct(llm, imaginative=True, flying="lanterns").scene, alley["scene"])
        self.assertEqual(len(llm.calls), 1)

    def test_daemon_rolls_flying_touches_and_sends_them_to_krea(self) -> None:
        async def go() -> tuple[list[dict[str, Any]], dict[str, Any]]:
            with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "AURA_CONFIG_DIR": f"{tmp}/cfg", "AURA_DATA_DIR": f"{tmp}/data",
                "AURA_CACHE_DIR": f"{tmp}/cache", "AURA_COLOR_SCHEMES_DIR": f"{tmp}/schemes",
            }):
                daemon = AuraDaemon(get_paths())
                daemon.session = object()  # type: ignore[assignment]
                fake = AsyncMock(return_value=Scene("p", "s", "AI: t", True, "gemini"))
                theme = daemon.db.get_active_theme()
                out: dict[str, Any] = {}
                with patch("aura.daemon.direct_scene", new=fake), patch.object(
                    daemon.llm, "resolve_backend", return_value=("gemini", "m", "k")
                ):
                    with patch.object(daemon, "_flying_touch_drawable", return_value=False):
                        for _ in range(40):  # Krea 2 cannot draw it now: no flying touch is rolled
                            await daemon._direct_ai_scene(theme, solar_phase="night", is_dark=True, taste={}, imaginative=True)
                    with patch.object(daemon, "_flying_touch_drawable", return_value=True):
                        for phase, dark, touch in (("day", False, True), ("night", True, False), ("night", True, True)):
                            for _ in range(60):
                                await daemon._direct_ai_scene(theme, solar_phase=phase, is_dark=dark, taste={}, imaginative=touch)
                        await daemon._direct_ai_scene(theme, solar_phase="night", is_dark=True, taste={}, flying="airship")
                        await daemon._direct_ai_scene(theme, solar_phase="day", is_dark=False, taste={}, flying=True)
                daemon.config.local_ai_model = "auto"
                daemon.config.local_ai_enabled = True
                with patch("aura.daemon.local_model_status", return_value={"installed": True}), patch(
                    "aura.daemon.free_ram_gb", return_value=13.0  # Krea 2 needs 14.5 GB free
                ):
                    out["plain"] = daemon._resolve_local_model(theme, "night", "a snowy street")
                    # Routed to Krea 2 anyway: the render waits for the RAM, ERNIE would drop it.
                    out["airship"] = daemon._resolve_local_model(theme, "night", "a snowy ridge", "airship")
                    out["drawable_without_room"] = daemon._flying_touch_drawable()
                with patch("aura.daemon.local_model_status", return_value={"installed": True}), patch(
                    "aura.daemon.free_ram_gb", return_value=30.0
                ):
                    out["drawable"] = daemon._flying_touch_drawable()
                    daemon.config.local_ai_model = "ernie-image-turbo"
                    out["drawable_on_ernie"] = daemon._flying_touch_drawable()
                daemon.db.close()
                return [c.kwargs for c in fake.await_args_list], out

        calls, out = asyncio.run(go())
        no_krea, calls = calls[:40], calls[40:]
        self.assertFalse(any(c["flying"] for c in no_krea))
        day_touch, night_plain, night_touch = calls[:60], calls[60:120], calls[120:180]
        forced_night, forced_day = calls[180], calls[181]
        self.assertFalse(any(c["flying"] for c in day_touch))  # after dark only
        self.assertFalse(any(c["flying"] for c in night_plain))
        self.assertTrue(0 < sum(c["flying"] for c in night_touch) < 60)
        self.assertEqual((forced_night["flying"], forced_night["imaginative"]), ("airship", True))
        self.assertFalse(forced_day["flying"])
        self.assertEqual(out["airship"][0], "krea2-turbo")
        self.assertIn("flying touches (airship)", out["airship"][1])
        self.assertNotIn("flying", out["plain"][1])
        self.assertEqual(out["plain"][0], "ernie-image-turbo")  # the chooser's own RAM check still applies
        self.assertEqual((out["drawable"], out["drawable_without_room"], out["drawable_on_ernie"]), (True, False, False))

    def test_theme_can_ask_for_a_forbidden_word_and_bad_replies_fall_back(self) -> None:
        planet = {"scene": SCENE + " A huge planet hangs over the rooftops.", "title": "x"}
        self.assertIsNotNone(self._direct(FakeLLM(planet), theme_name="Planets", theme_prompt="planet rise"))
        self.assertIsNone(self._direct(FakeLLM(None)))
        self.assertIsNone(self._direct(FakeLLM({"scene": "too short"})))


class TestExamplesDB(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = AuraDB(Path(self.tmp.name) / "state.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_one_row_per_wallpaper_newest_first_and_undo_removes_it(self) -> None:
        theme = self.db.get_active_theme()
        wp = self.db.upsert_wallpaper(
            source="ai_gen", external_id="a1", url_full="", phash=0x55, gen_prompt=SCENE
        )
        self.assertEqual(self.db.get_wallpaper(wp["id"])["gen_prompt"], SCENE)
        self.db.record_ai_example(scene="whale in clouds", vote=-1, note="out of place", source="review", now=1.0)
        self.db.record_ai_example(scene=SCENE, vote=1, wallpaper_id=wp["id"], theme_id=theme["id"], now=2.0)
        self.db.record_ai_example(scene=SCENE, vote=1, note="perfect", wallpaper_id=wp["id"], now=3.0)
        examples = self.db.get_ai_examples()
        self.assertEqual([e["vote"] for e in examples], [1, -1])
        self.assertEqual(examples[0]["note"], "perfect")
        self.assertEqual(examples[0]["theme_name"], theme["name"])

        self.db.record_downvote(wp["id"], theme["id"], "night", reason="too ai")
        self.db.record_ai_example(scene=SCENE, vote=-1, note="too ai", wallpaper_id=wp["id"], now=4.0)
        self.assertEqual(self.db.get_ai_examples()[0]["vote"], -1)
        self.assertTrue(self.db.undo_downvote(wp["id"], status="favorite", local_path=None, favorite_path=None))
        self.assertEqual([e["scene"] for e in self.db.get_ai_examples()], ["whale in clouds"])

    def test_recent_scenes_for_a_theme(self) -> None:
        theme = self.db.get_active_theme()
        for i in range(3):
            wp = self.db.upsert_wallpaper(
                source="ai_gen", external_id=f"r{i}", url_full="", gen_prompt=f"scene {i}", now=float(i)
            )
            self.db.link_wallpaper_theme(wp["id"], theme["id"], "night", 1.0)
        self.assertEqual(self.db.get_recent_ai_scenes(theme["id"], 2), ["scene 2", "scene 1"])


class TestVotesBecomeExamples(unittest.TestCase):
    def test_save_on_an_ai_wallpaper_records_its_scene(self) -> None:
        async def go() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                env = {
                    "AURA_CONFIG_DIR": str(Path(tmp) / "cfg"),
                    "AURA_DATA_DIR": str(Path(tmp) / "data"),
                    "AURA_CACHE_DIR": str(Path(tmp) / "cache"),
                    "AURA_COLOR_SCHEMES_DIR": str(Path(tmp) / "schemes"),
                }
                with patch.dict(os.environ, env):
                    daemon = AuraDaemon(get_paths())
                    image = daemon.paths.wallpapers_cache_dir / "ai_gen_x.jpg"
                    image.parent.mkdir(parents=True, exist_ok=True)
                    image.write_bytes(b"jpeg")
                    theme = daemon.db.get_active_theme()
                    wp = daemon.db.upsert_wallpaper(
                        source="ai_gen", external_id="x", url_full="", local_path=str(image), gen_prompt=SCENE
                    )
                    daemon.db.record_show(wp["id"], theme["id"], "night")
                    with patch.object(daemon, "_spawn_bg"):
                        await daemon.handle_vote(1, "")
                    examples = daemon.db.get_ai_examples()
                    self.assertEqual(len(examples), 1)
                    self.assertEqual((examples[0]["scene"], examples[0]["vote"]), (SCENE, 1))
                    daemon.db.close()

        asyncio.run(go())


class TestScenesEndpoint(unittest.TestCase):
    def test_malformed_json_is_a_400_not_a_crash(self) -> None:
        from aiohttp.test_utils import TestClient, TestServer

        async def go() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                env = {
                    "AURA_CONFIG_DIR": str(Path(tmp) / "cfg"),
                    "AURA_DATA_DIR": str(Path(tmp) / "data"),
                    "AURA_CACHE_DIR": str(Path(tmp) / "cache"),
                    "AURA_COLOR_SCHEMES_DIR": str(Path(tmp) / "schemes"),
                }
                with patch.dict(os.environ, env):
                    daemon = AuraDaemon(get_paths())
                    async with TestClient(TestServer(daemon.build_http_app())) as client:
                        resp = await client.post(
                            "/api/ai/scenes",
                            data='{"theme": "tokyo-streets", "imaginative": , "count": 1}',
                            headers={"Content-Type": "application/json"},
                        )
                        self.assertEqual(resp.status, 400)
                        self.assertIn("invalid JSON body", (await resp.json())["error"])
                    daemon.db.close()

        asyncio.run(go())


class TestNoteWishes(unittest.TestCase):
    def test_instead_of_on_a_never_show_is_a_wish(self) -> None:
        note = "focus more on tight streets and alleyways instead of wider more panoramic"
        self.assertEqual(
            note_wishes(note, -1),
            [("tight streets and alleyways", 1), ("wider more panoramic", -1)],
        )
        self.assertEqual(note_wishes("too cluttered", -1), [("too cluttered", -1)])
        self.assertEqual(note_wishes("more ski area photos", -1), [("ski area photos", 1)])
        self.assertEqual(note_wishes("less fog", 1), [("fog", -1)])

    def test_distiller_boosts_the_wish_and_avoids_the_rest(self) -> None:
        note = "focus more on tight streets and alleyways instead of wider more panoramic"
        out = distill_taste_profile_deterministic({}, [{"vote": -1, "reason_text": note}])
        self.assertIn("alleyways", out["boost_tags"])
        self.assertNotIn("alleyways", out["avoid_tags"])
        self.assertIn("panoramic", out["avoid_tags"])
        self.assertIn("tight streets and alleyways", out["likes"])


if __name__ == "__main__":
    unittest.main()
